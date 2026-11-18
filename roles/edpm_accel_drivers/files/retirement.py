"""Retire owned injectors and guard replacements across maintenance boots."""

import argparse
import json
import os
import pathlib
import re
import subprocess
import tempfile
import uuid
import xml.etree.ElementTree as element_tree


ROOT = pathlib.Path('/var/lib/edpm-config/accel-driver-retirements')
POLICIES = pathlib.Path('/var/lib/openstack/accel-drivers')
SYSTEMD = pathlib.Path('/etc/systemd/system')
VENDOR_SYSTEMD = pathlib.Path('/usr/lib/systemd/system')
PERMISSIONS = pathlib.Path('/run/edpm-accel-drivers')
MODULES = pathlib.Path('/sys/module')
VGPU_MODULES = {'nvidia_gpu': 'nvidia_vgpu_vfio', 'amd_gpu': 'gim'}
PCI_DEVICES = pathlib.Path('/sys/bus/pci/devices')
MDEV_DEVICES = pathlib.Path('/sys/bus/mdev/devices')
DRM_DEBUGFS = pathlib.Path('/sys/kernel/debug/dri')
BOOT_ID = pathlib.Path('/proc/sys/kernel/random/boot_id')
HINT = ('Keep the NodeSet in maintenance with Nova scheduling disabled and '
        'new instance/GPU operations blocked. Run cleanup; drain reported '
        'GPU consumers. '
        'Reboot with the old injector retired, then rerun cleanup before '
        'deploying a replacement.')
AMD_WORKLOAD_QUERY = '''import amdsmi
import json
amdsmi.amdsmi_init()
try:
    devices = amdsmi.amdsmi_get_processor_handles()
    if not devices:
        raise RuntimeError('AMD workload inspection found no GPUs')
    profiles = []
    for device in devices:
        mode = amdsmi.amdsmi_get_gpu_virtualization_mode(device)['mode'].name
        profile = {'mode': mode, 'pids': []}
        profiles.append(profile)
        if mode != 'BAREMETAL':
            break
        profile['bdf'] = amdsmi.amdsmi_get_gpu_device_bdf(device)
    if all(profile['mode'] == 'BAREMETAL' for profile in profiles):
        for device, profile in zip(devices, profiles):
            profile['pids'] = [
                process['pid']
                for process in amdsmi.amdsmi_get_gpu_process_list(device)
            ]
    print(json.dumps(profiles))
finally:
    amdsmi.amdsmi_shut_down()
'''


class RetirementError(ValueError):
    """Retirement ownership or maintenance evidence is incomplete."""


class WorkloadInspectionError(RetirementError):
    """A failed workload probe cannot authorize destructive retirement."""

    hint = ('Restore read-only local GPU/libvirt workload inspection and '
            'retry cleanup. Keep the injector running until idle GPU state '
            'can be established; no drain confirmation flag is required.')


class RetirementProfileError(WorkloadInspectionError):
    """Native process queries cannot prove guest or unknown profiles idle."""

    hint = ('Preserve this injector. Fabric dependencies, mixed ownership '
            'or unknown profiles require correction by their service owner. '
            'Empty process output and drain acknowledgement cannot override '
            'this refusal.')


class GuestWorkloadError(WorkloadInspectionError):
    """An active local domain still owns an affected accelerator."""

    hint = ('Keep the NodeSet in maintenance with Nova scheduling disabled '
            'and new instance operations blocked. Migrate or remove the Nova '
            'server VMs using this injector, identified by the reported '
            'domain UUIDs. If next-boot inhibition was applied, keep it in '
            'place, drain and reboot the hosts, then retry only cleanup. '
            'Preserve the retirement targets and deploy accel-drivers only '
            'after retirement completes. Follow any further cleanup reboot '
            'request; do not clear the inhibitor manually.')


def name(value):
    if not isinstance(value, str) or not re.fullmatch(
            r'[a-zA-Z0-9][a-zA-Z0-9_-]*', value):
        raise RetirementError('Invalid retirement resource name')
    return value


def injector_unit(vendor):
    return 'accel_driver_' + name(vendor)


def module_names(values):
    if not isinstance(values, list) or not values:
        raise RetirementError('Missing supplied module identity')
    return sorted({name(value).replace('-', '_') for value in values})


def image_id(value):
    if not isinstance(value, str) or not re.fullmatch(
            r'(sha256:)?[a-f0-9]{64}', value):
        raise RetirementError('Missing immutable injector image identity')
    return 'sha256:' + value.removeprefix('sha256:')


def safe_path(path):
    path = pathlib.Path(path)
    if not path.is_absolute() or '..' in path.parts:
        raise RetirementError('Unsafe retirement path: ' + str(path))
    for parent in (path, *path.parents):
        if parent.is_symlink():
            raise RetirementError('Preserve symlink: ' + str(parent))
    return path


def read_json(path, optional=False):
    path = safe_path(path)
    try:
        value = json.loads(path.read_text())
    except FileNotFoundError:
        if optional:
            return None
        raise
    if not isinstance(value, dict):
        raise RetirementError('Invalid object in ' + str(path))
    return value


def save_record(record):
    destination = record_path(record['vendor'], record['unit_name'])
    safe_path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', dir=destination.parent, delete=False) as output:
            temporary = pathlib.Path(output.name)
            json.dump(record, output, sort_keys=True)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
        descriptor = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def record_path(vendor, unit):
    return ROOT / name(vendor) / (name(unit) + '.json')


def validate_record(record):
    if record.get('version') != 1 or record.get('phase') not in (
            'teardown', 'retired', 'verified', 'replaced'):
        raise RetirementError('Invalid retirement checkpoint')
    if record['unit_name'] != injector_unit(record['vendor']):
        raise RetirementError(
            'Injector name differs from its fixed vendor identity')
    module_names(record['modules'])
    image_id(record['image_id'])
    if not record.get('boot_id'):
        raise RetirementError('Missing retirement boot identity')
    return record


def records(vendors=None):
    safe_path(ROOT)
    if not ROOT.exists():
        return []
    if not ROOT.is_dir():
        raise RetirementError('Retirement checkpoint root is not a directory')
    directories = ([ROOT / name(vendor) for vendor in vendors]
                   if vendors is not None else sorted(ROOT.iterdir()))
    result = []
    for directory in directories:
        safe_path(directory)
        if not directory.exists():
            continue
        if not directory.is_dir():
            raise RetirementError('Retirement vendor path is not a directory')
        name(directory.name)
        for path in sorted(directory.glob('*.json')):
            record = validate_record(read_json(path))
            if path != record_path(record['vendor'], record['unit_name']):
                raise RetirementError('Checkpoint path differs from identity')
            result.append(record)
    return result


def run(arguments, allowed=(0,)):
    result = subprocess.run(arguments, check=False, capture_output=True,
                            text=True)
    if result.returncode not in allowed:
        raise RetirementError('Command failed: ' + ' '.join(arguments)
                              + ': ' + result.stderr.strip())
    return result


def container_info(unit):
    result = run(['podman', 'container', 'exists', unit], (0, 1))
    if result.returncode == 1:
        return None
    return json.loads(run(['podman', 'container', 'inspect', unit]).stdout)[0]


def verify_container(record):
    container = container_info(record['unit_name'])
    if container is not None and (
            container.get('Config', {}).get('Labels', {}).get('managed_by')
            != 'edpm_ansible'
            or image_id(container.get('Image')) not in record['images']):
        raise RetirementError('Injector container ownership changed')


def pci_address(value):
    if not isinstance(value, str) or not re.fullmatch(
            r'[0-9a-fA-F]{4,8}:[0-9a-fA-F]{2}:[01][0-9a-fA-F]\.[0-7]',
            value):
        raise RetirementProfileError('Unverifiable GPU PCI address')
    domain, bus, slot = value.lower().split(':')
    if int(domain, 16) > 0xffff:
        raise RetirementProfileError('Unverifiable GPU PCI domain')
    return f'{int(domain, 16):04x}:{bus}:{slot}'


def vendor_devices(record):
    vendors = {'nvidia_gpu': 0x10de, 'amd_gpu': 0x1002}
    if record['vendor'] not in vendors:
        raise RetirementProfileError('Unknown retirement vendor profile')
    devices = set()
    try:
        for device in PCI_DEVICES.iterdir():
            if int((device / 'vendor').read_text().strip(), 16) != (
                    vendors[record['vendor']]):
                continue
            if int((device / 'class').read_text().strip(), 16) >> 16 in (
                    0x03, 0x12):
                devices.add(pci_address(device.name))
    except (OSError, ValueError) as error:
        raise RetirementProfileError(
            'Cannot inspect retiring GPU inventory: ' + str(error)) from error
    return devices


def pci_relations(address):
    related = set()
    ancestors = set()
    while address not in ancestors:
        ancestors.add(address)
        device = (PCI_DEVICES / address).resolve(strict=True)
        related.add(address)
        group = device / 'iommu_group'
        if group.exists() or group.is_symlink():
            members = list((group / 'devices').iterdir())
            if not members:
                raise WorkloadInspectionError('Empty PCI IOMMU group')
            for member in members:
                member_address = pci_address(member.name)
                if member.resolve(strict=True) != (
                        PCI_DEVICES / member_address).resolve(strict=True):
                    raise WorkloadInspectionError(
                        'Inconsistent PCI IOMMU group member')
                related.add(member_address)
            if address not in {member.name for member in members}:
                raise WorkloadInspectionError('Incomplete PCI IOMMU group')
        parent = device / 'physfn'
        if not (parent.exists() or parent.is_symlink()):
            return related
        parent_device = parent.resolve(strict=True)
        address = pci_address(parent_device.name)
        if parent_device != (PCI_DEVICES / address).resolve(strict=True):
            raise WorkloadInspectionError('Inconsistent PCI VF parent')
    raise WorkloadInspectionError('Cyclic PCI VF parent relationship')


def guest_profile(record, devices):
    """Recognize guest-only vGPU and passthrough under the Nova contract."""
    vgpu_module = VGPU_MODULES[record['vendor']]
    vgpu = (record['vendor'] == 'nvidia_gpu'
            and (vgpu_module in record['modules']
                 or (MODULES / vgpu_module).exists()))
    if record['vendor'] == 'nvidia_gpu' and (
            MODULES / 'nvidia_nvswitch').exists():
        raise RetirementProfileError('Fabric driver remains loaded')
    modes = set()
    states = []
    try:
        for address in devices:
            device = PCI_DEVICES / address
            driver = (device / 'driver').resolve(strict=True)
            module = (driver / 'module').resolve(strict=True)
            entries = {entry.name for entry in device.iterdir()}
            settings = []
            guest = (vgpu or 'vfio-dev' in entries or driver.name == 'vfio-pci'
                     or record['vendor'] == 'amd_gpu' and module.name == 'gim')
            for entry in entries:
                if entry == 'physfn' or re.fullmatch(r'virtfn[0-9]+', entry):
                    relation = (device / entry).resolve(strict=True)
                    if relation != (PCI_DEVICES / pci_address(
                            relation.name)).resolve(strict=True):
                        raise RetirementProfileError('Invalid VF topology')
                    guest = True
            if 'mdev_supported_types' in entries:
                list((device / 'mdev_supported_types').iterdir())
                guest = True
            if record['vendor'] == 'nvidia_gpu' and 'nvidia' in entries:
                controls = device / 'nvidia'
                for control in controls.iterdir():
                    if control.name in ('current_vgpu_type',
                                        'creatable_vgpu_types', 'vgpu_params'):
                        value = control.read_text().strip()
                        settings.append((control.name, value))
                        if (control.name == 'current_vgpu_type'
                                and not value.isdecimal()):
                            raise RetirementProfileError(
                                'Unverifiable PCI-variant vGPU type')
                        guest = True
            if 'sriov_numvfs' in entries:
                count = (device / 'sriov_numvfs').read_text().strip()
                if not count.isdecimal():
                    raise RetirementProfileError('Unverifiable VF count')
                children = [entry for entry in entries
                            if re.fullmatch(r'virtfn[0-9]+', entry)]
                if int(count) != len(children):
                    raise RetirementProfileError('Incomplete VF topology')
            if guest:
                override = (device / 'driver_override').read_text()
                override = override.removesuffix('\n')
                if override not in ('', '(null)', driver.name):
                    raise RetirementProfileError(
                        address + ': conflicting PCI driver override')
                native = {'nvidia_gpu': 'nvidia', 'amd_gpu': 'amdgpu'}[
                    record['vendor']]
                if (module.parent != MODULES or not (
                        driver.name == native and module.name == native
                        or driver.name == 'vfio-pci'
                        and module.name == 'vfio_pci'
                        or 'vfio-dev' in entries
                        or module.name in record['modules'])):
                    raise RetirementProfileError(
                        'Unverifiable guest driver ownership')
                states.append((address, str(driver), str(module), override,
                               tuple(sorted(entries)), tuple(sorted(settings)),
                               tuple(sorted(pci_relations(address)))))
            modes.add(guest)
    except (OSError, ValueError) as error:
        raise RetirementProfileError(
            'Cannot establish GPU ownership: ' + str(error)) from error
    if len(modes) > 1:
        raise RetirementProfileError('Mixed native and guest GPU profiles')
    return tuple(sorted(states)) if modes == {True} else ()


def xml_pci_address(address):
    parts = []
    for field, maximum in (('domain', 0xffff), ('bus', 0xff),
                           ('slot', 0x1f), ('function', 7)):
        value = address.get(field, '')
        if not re.fullmatch(r'(0x)?[0-9a-fA-F]+', value):
            raise WorkloadInspectionError('Invalid hostdev PCI address')
        number = int(value, 16)
        if number > maximum:
            raise WorkloadInspectionError('Hostdev PCI address out of range')
        parts.append(number)
    return f'{parts[0]:04x}:{parts[1]:02x}:{parts[2]:02x}.{parts[3]}'


def active_domains():
    output = run(['virsh', '--readonly', '--connect', 'qemu:///system',
                  'list', '--uuid']).stdout
    domains = [str(uuid.UUID(value)) for value in output.split()]
    if len(domains) != len(set(domains)):
        raise WorkloadInspectionError('Duplicate active domain identity')
    return sorted(domains)


def domain_snapshot(scope):
    domains = active_domains()
    snapshot = {}
    busy = []
    for identity in domains:
        output = run(['virsh', '--readonly', '--connect', 'qemu:///system',
                      'dumpxml', identity]).stdout
        domain = element_tree.fromstring(output)
        identifiers = domain.findall('uuid')
        if (domain.tag != 'domain' or domain.get('type') not in ('kvm', 'qemu')
                or not re.fullmatch(r'[1-9][0-9]*', domain.get('id', ''))
                or len(identifiers) != 1
                or str(uuid.UUID(identifiers[0].text)) != identity
                or len(domain.findall('devices')) != 1):
            raise WorkloadInspectionError('Incomplete active domain XML')
        custom_arguments = domain.find(
            '{http://libvirt.org/schemas/domain/qemu/1.0}commandline')
        if custom_arguments is not None:
            raise WorkloadInspectionError('Unsupported custom QEMU arguments')
        devices = domain.findall('./devices/hostdev') + domain.findall(
            "./devices/interface[@type='hostdev']")
        assignments = []
        for device in devices:
            kind = ('pci' if device.tag == 'interface'
                    else device.get('type'))
            if kind in ('usb', 'scsi', 'scsi_host'):
                continue
            addresses = device.findall('source/address')
            if len(addresses) != 1 or kind not in ('pci', 'mdev'):
                raise WorkloadInspectionError('Unsupported hostdev mapping')
            if kind == 'pci':
                source = xml_pci_address(addresses[0])
                address = source
            else:
                source = str(uuid.UUID(addresses[0].get('uuid', '')))
                mediated = (MDEV_DEVICES / source).resolve(strict=True)
                if mediated.name != source:
                    raise WorkloadInspectionError('Inconsistent mdev identity')
                parent = mediated.parent
                address = pci_address(parent.name)
                if parent != (PCI_DEVICES / address).resolve(strict=True):
                    raise WorkloadInspectionError('Unverifiable mdev parent')
            related = pci_relations(address)
            assignments.append((kind, source, tuple(sorted(related))))
            if scope.intersection(related):
                busy.append(identity)
        if len(assignments) != len(set(assignments)):
            raise WorkloadInspectionError('Duplicate hostdev assignment')
        snapshot[identity] = (domain.get('id'), sorted(assignments))
    if active_domains() != domains:
        raise WorkloadInspectionError(
            'Active domains changed during inspection')
    if busy:
        raise GuestWorkloadError(
            'GPU workloads in use by active domains: '
            + ', '.join(sorted(set(busy))))
    return snapshot


def require_no_guest_assignments(devices):
    try:
        scope = set()
        for device in devices:
            scope.update(pci_relations(device))
        if domain_snapshot(scope) != domain_snapshot(scope):
            raise WorkloadInspectionError(
                'Domain assignments changed during inspection')
        current = set()
        for device in devices:
            current.update(pci_relations(device))
        if scope != current:
            raise WorkloadInspectionError(
                'GPU topology changed during guest inspection')
    except GuestWorkloadError:
        raise
    except (OSError, ValueError, AttributeError, TypeError,
            element_tree.ParseError) as error:
        raise WorkloadInspectionError(
            'Cannot verify active guest assignments: ' + str(error)) from error


def native_devices(record):
    """Require local device ownership compatible with native compute only."""
    profiles = {
        'nvidia_gpu': (0x10de, 'nvidia',
                       ('nvidia_vgpu_vfio', 'nvidia_nvswitch')),
        'amd_gpu': (0x1002, 'amdgpu', ()),
    }
    if record['vendor'] not in profiles:
        raise RetirementProfileError('Unknown retirement vendor profile')
    vendor_id, driver, excluded = profiles[record['vendor']]
    if driver not in record['modules']:
        raise RetirementProfileError('Unknown supplied driver profile')
    for module in excluded:
        if (MODULES / module).exists():
            raise RetirementProfileError(
                'Guest/fabric driver remains loaded: ' + module)
    devices = set()
    try:
        for device in PCI_DEVICES.iterdir():
            if int((device / 'vendor').read_text().strip(), 16) != vendor_id:
                continue
            if int((device / 'class').read_text().strip(), 16) >> 16 not in (
                    0x03, 0x12):
                continue
            address = pci_address(device.name)
            bound_driver = (device / 'driver').resolve(strict=True)
            bound_module = (bound_driver / 'module').resolve(strict=True)
            if (bound_driver.name != driver
                    or bound_module != MODULES / driver):
                raise RetirementProfileError(
                    address + ': non-native PCI binding: '
                    + bound_driver.name + ' (' + bound_module.name + ')')
            entries = {entry.name for entry in device.iterdir()}
            override = (device / 'driver_override').read_text().removesuffix(
                '\n')
            if override not in ('', '(null)', driver):
                raise RetirementProfileError(
                    address + ': conflicting PCI driver override: '
                    + repr(override))
            if 'vfio-dev' in entries:
                raise RetirementProfileError(
                    address + ': device exposes a VFIO interface')
            if driver == 'nvidia' and 'nvidia' in entries:
                controls = {entry.name for entry in
                            (device / 'nvidia').iterdir()}
                if controls & {'creatable_vgpu_types', 'current_vgpu_type',
                               'vgpu_params'}:
                    raise RetirementProfileError(
                        address + ': device exposes PCI-variant vGPU controls')
            if ('physfn' in entries or 'mdev_supported_types' in entries
                    or any(entry.startswith('virtfn') for entry in entries)):
                raise RetirementProfileError(
                    address + ': guest-capable device configuration')
            if 'sriov_numvfs' in entries:
                count = (device / 'sriov_numvfs').read_text().strip()
                if not count.isdecimal() or int(count) != 0:
                    raise RetirementProfileError(
                        address + ': SR-IOV profile is not native compute')
            devices.add(address)
    except (OSError, ValueError) as error:
        raise RetirementProfileError(
            'Cannot establish native GPU ownership: ' + str(error)) from error
    if not devices:
        raise RetirementProfileError('No native GPUs found for loaded driver')
    return devices


def require_device_coverage(addresses, devices, amd=False):
    observed = [pci_address(address) for address in addresses]
    if len(observed) != len(set(observed)) or not devices.issubset(observed):
        raise RetirementProfileError('Incomplete or duplicate GPU inventory')
    for address in observed:
        if address in devices:
            continue
        if (amd and address[:-1] + '0' in devices
                and not (PCI_DEVICES / address).exists()):
            continue
        raise RetirementProfileError('Unexpected GPU in probe: ' + address)


def require_nvidia_native(output, devices):
    try:
        report = element_tree.fromstring(output)
        gpus = report.findall('gpu')
        if (report.tag != 'nvidia_smi_log' or not gpus
                or int(report.findtext('attached_gpus', '')) != len(gpus)):
            raise RetirementProfileError('Incomplete NVIDIA GPU profile')
        require_device_coverage(
            [gpu.findtext('pci/pci_bus_id') for gpu in gpus], devices)
        for gpu in gpus:
            mode = gpu.findtext('gpu_virtualization_mode/virtualization_mode')
            host_mode = gpu.findtext('gpu_virtualization_mode/host_vgpu_mode')
            if mode != 'None' or host_mode not in ('None', 'N/A'):
                raise RetirementProfileError(
                    'NVIDIA guest or unknown profile: ' + str(mode)
                    + ', host vGPU mode: ' + str(host_mode))
    except (element_tree.ParseError, ValueError) as error:
        raise RetirementProfileError(
            'Cannot establish NVIDIA native profile: ' + str(error)) from error
    return gpus


def native_pids(output, vendor, devices):
    try:
        if vendor == 'amd_gpu':
            profiles = json.loads(output)
            if not isinstance(profiles, list) or not profiles:
                raise RetirementProfileError('Missing AMD GPU profiles')
            for profile in profiles:
                if profile['mode'] != 'BAREMETAL':
                    raise RetirementProfileError(
                        'AMD guest or unknown profile: '
                        + str(profile['mode']))
            require_device_coverage(
                [profile['bdf'] for profile in profiles], devices, amd=True)
            if any(not isinstance(profile['pids'], list)
                   for profile in profiles):
                raise WorkloadInspectionError('Invalid AMD process lists')
            pids = [pid for profile in profiles for pid in profile['pids']]
        else:
            pids = []
            for gpu in require_nvidia_native(output, devices):
                tables = gpu.findall('processes')
                if len(tables) != 1:
                    raise WorkloadInspectionError(
                        'Missing or duplicate NVIDIA process table')
                table = tables[0]
                if table.attrib or (table.text or '').strip():
                    raise WorkloadInspectionError(
                        'Unverifiable NVIDIA process table')
                for process in table:
                    if (process.tag != 'process_info'
                            or (process.text or '').strip()
                            or (process.tail or '').strip()
                            or len(process.findall('pid')) != 1):
                        raise WorkloadInspectionError(
                            'Unverifiable NVIDIA process entry')
                    pids.append(process.findtext('pid'))
        if any(not re.fullmatch(r'[1-9][0-9]*', str(pid)) for pid in pids):
            raise WorkloadInspectionError(
                'Unverifiable GPU process-list output')
        return sorted({str(pid) for pid in pids})
    except (ValueError, KeyError, TypeError) as error:
        raise RetirementProfileError(
            'Cannot verify native workload evidence: ' + str(error)) from error


def amd_client_pids(devices):
    """Inspect host DRM clients, including graphics omitted by AMD SMI."""
    pids = set()
    try:
        for address in sorted(devices):
            cards = [entry for entry in
                     (PCI_DEVICES / address / 'drm').iterdir()
                     if re.fullmatch(r'card[0-9]+', entry.name)]
            if not cards:
                raise WorkloadInspectionError(
                    'Missing AMD primary DRM device: ' + address)
            for card in cards:
                device_number = re.fullmatch(
                    r'226:([0-9]+)', (card / 'dev').read_text().strip())
                if device_number is None:
                    raise WorkloadInspectionError(
                        'Unverifiable AMD DRM device: ' + address)
                clients = DRM_DEBUGFS / device_number.group(1) / 'clients'
                lines = clients.read_text().splitlines()
                if (not lines or lines[0].split() not in (
                        ['command', 'tgid', 'dev', 'master', 'a', 'uid',
                         'magic'],
                        ['command', 'pid', 'dev', 'master', 'a', 'uid',
                         'magic'])):
                    raise WorkloadInspectionError(
                        'Unverifiable AMD DRM client table: ' + str(clients))
                for line in lines[1:]:
                    fields = line.rsplit(None, 6)
                    if (len(fields) != 7
                            or not re.fullmatch(r'[1-9][0-9]*', fields[1])
                            or fields[3] not in ('y', 'n')
                            or fields[4] not in ('y', 'n')
                            or any(not re.fullmatch(r'[0-9]+', fields[index])
                                   for index in (2, 5, 6))):
                        raise WorkloadInspectionError(
                            'Unverifiable AMD DRM client entry: '
                            + str(clients))
                    pids.add(fields[1])
    except (OSError, ValueError) as error:
        raise WorkloadInspectionError(
            'Cannot inspect all AMD GPU clients: ' + str(error)) from error
    return sorted(pids)


def loaded_modules(record):
    return sorted(module for module in record['modules']
                  if (MODULES / module).exists())


def workloads(record):
    """Check local guest assignments before native GPU process probes."""
    validate_record(record)
    devices = vendor_devices(record)
    loaded = bool(loaded_modules(record)
                  or (MODULES / VGPU_MODULES[record['vendor']]).exists())
    guest = guest_profile(record, devices) if loaded else False
    if loaded and not guest:
        native_devices(record)
    require_no_guest_assignments(devices)
    if vendor_devices(record) != devices:
        raise RetirementProfileError('GPU inventory changed during inspection')
    if not loaded:
        return {'pids': [], 'source': 'modules-absent'}
    if guest:
        if guest_profile(record, devices) != guest:
            raise RetirementProfileError('GPU ownership changed during probe')
        return {'pids': [], 'source': 'libvirt'}
    vendor = record['vendor']
    if vendor == 'nvidia_gpu':
        query = ['nvidia-smi', '-q', '-x']
    elif vendor == 'amd_gpu':
        query = ['python3', '-c', AMD_WORKLOAD_QUERY]
    else:
        raise WorkloadInspectionError(
            'No GPU workload probe for vendor ' + vendor)
    container = container_info(record['unit_name'])
    candidates = []
    if container is not None:
        verify_container(record)
        if container.get('State', {}).get('Running'):
            candidates.append(('container', [
                'podman', 'exec', record['unit_name']]))
    candidates.append(('host', []))
    errors = []
    for source, prefix in candidates:
        try:
            output = run(prefix + query).stdout
        except (OSError, ValueError) as error:
            errors.append(source + ': ' + str(error))
            continue
        pids = native_pids(output, vendor, devices)
        if vendor == 'amd_gpu' and not pids:
            pids = amd_client_pids(devices)
        if native_devices(record) != devices:
            raise RetirementProfileError('GPU inventory changed during probe')
        return {'pids': pids, 'source': source}
    raise WorkloadInspectionError('; '.join(errors))


def unit_paths(record):
    unit = 'edpm_' + name(record['unit_name'])
    quadlet = safe_path(record['quadlet_dir']) / (unit + '.container')
    staged = safe_path(record['staging_dir']) / (unit + '.container')
    return [quadlet, staged, SYSTEMD / (unit + '.service'),
            quadlet.with_suffix('.container.d') / '99-edpm-accel-failure.conf']


def verify_files(record):
    unit = 'edpm_' + record['unit_name'] + '.service'
    if ((VENDOR_SYSTEMD / unit).exists()
            or (VENDOR_SYSTEMD / unit).is_symlink()):
        raise RetirementError('Preserve image-owned static unit ' + unit)
    for path in unit_paths(record):
        safe_path(path)
        if not path.exists():
            continue
        if not path.is_file():
            raise RetirementError('Preserve nonregular file ' + str(path))
        if path.suffix in ('.container', '.service'):
            contents = path.read_text()
            if not re.search(
                    r'^Description=Accelerator driver enablement '
                    r'\(EDPM\)[ \t]*$', contents, re.MULTILINE):
                raise RetirementError('Preserve foreign unit ' + str(path))
            if path.suffix == '.container' and (
                    not re.search(r'^Label=managed_by=edpm_ansible[ \t]*$',
                                  contents, re.MULTILINE)):
                raise RetirementError('Missing Quadlet ownership label')


def prepare(request, dry_run=False):
    target = request['target']
    unit = name(target['unit_name'])
    if unit.startswith('edpm_'):
        raise RetirementError('Use the unprefixed injector unit_name')
    registered = request['services']
    for service, entry in registered.items():
        if service != 'accel-drivers' and unit in entry.get('containers', []):
            raise RetirementError('Injector name belongs to ' + service)
    policy = read_json(POLICIES / (unit + '-policy.json'), optional=True)
    previous = [record for record in records() if record['unit_name'] == unit]
    if len(previous) > 1:
        raise RetirementError('Ambiguous previous retirement identity')
    if previous and previous[0]['phase'] != 'replaced':
        record = previous[0]
    else:
        owned = registered.get('accel-drivers', {}).get('containers', [])
        if (unit not in owned
                or policy is None):
            if previous:
                return previous[0]
            raise RetirementError('No owned injector policy/registry identity')
        injector = policy['injector']
        if injector['unit_name'] != unit:
            raise RetirementError('Policy names a different injector')
        vendor = name(injector['vendor'])
        if unit != injector_unit(vendor):
            raise RetirementError(
                'Injector name differs from its fixed vendor identity')
        modules = [policy['injector_module'],
                   *injector.get('required_modules', [])]
        images = [image_id(injector['image'])]
        loaded = read_json(POLICIES / (unit + '-loaded.json'), optional=True)
        if loaded is not None:
            if loaded.get('unit_name') != unit:
                raise RetirementError('Loaded identity names another unit')
            modules.append(loaded['module'])
            images.append(image_id(loaded['image_id']))
        record = {
            'version': 1, 'vendor': vendor, 'unit_name': unit,
            'modules': module_names(modules), 'images': sorted(set(images)),
            'image_id': images[0], 'boot_id': BOOT_ID.read_text().strip(),
            'phase': 'teardown', 'quadlet_dir': request['quadlet_dir'],
            'staging_dir': request['staging_dir'],
        }
    if target.get('vendor', record['vendor']) != record['vendor']:
        raise RetirementError('Requested vendor differs from owned policy')
    verify_files(record)
    verify_container(record)
    if not dry_run:
        save_record(record)
    return record


def service_property(record, property_name):
    unit = 'edpm_' + record['unit_name'] + '.service'
    return run(['systemctl', 'show', unit,
                '--property=' + property_name, '--value'],
               (0, 1, 4)).stdout.strip()


def check_services(request):
    desired = {name(vendor): injector_unit(vendor)
               for vendor in request['vendors']}
    owned = set(request['services'].get(
        'accel-drivers', {}).get('containers', []))
    for unit in sorted(owned | set(desired.values())):
        policy = read_json(POLICIES / (name(unit) + '-policy.json'),
                           optional=True)
        if policy is not None:
            injector = policy['injector']
            if (injector['unit_name'] != unit
                    or injector_unit(injector['vendor']) != unit):
                raise RetirementError(
                    'Injector policy differs from its fixed vendor identity')
    for unit in sorted(owned):
        record = prepare(request | {'target': {'unit_name': unit}},
                         dry_run=True)
        if (request['supply'] != 'container-injected'
                or record['vendor'] not in desired):
            raise RetirementError(
                'An owned injector is absent from the requested supply/vendor '
                'set. Use cleanup before removing its vendor or changing '
                'driver supply: ' + unit)
    return sorted(owned)


def verify_unit_absent(record):
    if any(path.exists() for path in unit_paths(record)):
        raise RetirementError('Owned injector unit files remain')
    if service_property(record, 'LoadState') not in ('not-found', 'masked'):
        raise RetirementError('Injector can still be started')
    if service_property(record, 'ActiveState') not in ('inactive', 'failed'):
        raise RetirementError('Injector remains active')


def remove_unit(record):
    verify_files(record)
    verify_container(record)
    unit = 'edpm_' + record['unit_name'] + '.service'
    if service_property(record, 'LoadState') != 'not-found':
        fragments = {str(SYSTEMD / unit)} | {
            '/run/systemd/' + directory + '/' + unit
            for directory in (
                'generator', 'generator.early', 'generator.late')}
        if (service_property(record, 'FragmentPath') not in fragments
                or service_property(record, 'Description') != (
                    'Accelerator driver enablement (EDPM)')):
            raise RetirementError(
                'Preserve a foreign or transient loaded unit')
        run(['systemctl', 'stop', unit])
    if (SYSTEMD / unit).exists():
        run(['systemctl', 'disable', unit])
    for path in unit_paths(record):
        path.unlink(missing_ok=True)
    run(['systemctl', 'daemon-reload'])
    verify_unit_absent(record)
    return record


def finish(record):
    verify_unit_absent(record)
    if container_info(record['unit_name']) is not None:
        raise RetirementError('Retired injector container remains')
    unit = record['unit_name']
    paths = [POLICIES / (unit + suffix) for suffix in (
        '-policy.py', '-policy.json', '-loaded.json')]
    paths.append(PERMISSIONS / ('edpm_' + unit + '.allow'))
    for path in paths:
        safe_path(path)
    for path in paths:
        path.unlink(missing_ok=True)
    if record['phase'] == 'teardown':
        record['phase'] = 'retired'
        save_record(record)
    return record


def require_absent(modules):
    loaded = [module for module in module_names(modules)
              if (MODULES / module).exists()]
    if loaded:
        raise RetirementError('Retired/replacement modules still loaded: '
                              + ', '.join(loaded))


def verify_reboot(record):
    if record['phase'] == 'teardown':
        raise RetirementError('Injector teardown is incomplete; rerun cleanup')
    if record['boot_id'] == BOOT_ID.read_text().strip():
        raise RetirementError('Retirement requires a maintenance reboot')
    require_absent(record['modules'])


def verify(dry_run=False):
    result = records()
    for record in result:
        if record['phase'] == 'replaced':
            continue
        verify_reboot(record)
        if record['phase'] != 'verified' and not dry_run:
            record['phase'] = 'verified'
            save_record(record)
    return result


def replacement_identity(specification):
    injector = specification['injector']
    if injector['unit_name'] != injector_unit(injector['vendor']):
        raise RetirementError(
            'Replacement differs from its fixed vendor identity')
    return {
        'boot_id': BOOT_ID.read_text().strip(),
        'unit_name': name(injector['unit_name']),
        'image_id': image_id(injector['image']),
        'module': name(specification['injector_module']).replace('-', '_'),
        'version': injector['module_version'],
        'modules': module_names([specification['injector_module'],
                                 *injector.get('required_modules', [])]),
    }


def check(specification, authorize=False):
    injector = specification.get('injector')
    vendors = ([injector['vendor']] if injector else
               [vendor if isinstance(vendor, str) else vendor['name']
                for vendor in specification['vendors']])
    result = records(vendors)
    for record in result:
        if record['phase'] == 'replaced':
            leftovers = set(record['modules']) - set(
                record['replacement']['modules'])
            if leftovers:
                require_absent(list(leftovers))
            continue
        verify_reboot(record)
        if injector:
            identity = replacement_identity(specification)
            require_absent(identity['modules'])
            if authorize:
                record['authorization'] = identity
                save_record(record)
    return result


def complete(specification):
    result = records([specification['injector']['vendor']])
    if not any(record['phase'] != 'replaced' for record in result):
        return result
    identity = replacement_identity(specification)
    loaded = read_json(pathlib.Path(
        specification['injector']['state_file']))
    for key in ('boot_id', 'unit_name', 'image_id', 'module', 'version'):
        if loaded.get(key) != identity[key]:
            raise RetirementError('Replacement lacks fresh loaded identity')
    if (MODULES / identity['module'] / 'version').read_text().strip() != (
            identity['version']):
        raise RetirementError('Replacement module version changed')
    for record in result:
        if record['phase'] == 'replaced':
            continue
        if record.get('authorization') != identity:
            raise RetirementError(
                'Replacement lacks absent-module authorization')
        leftovers = set(record['modules']) - set(identity['modules'])
        if leftovers:
            require_absent(list(leftovers))
        record['phase'] = 'replaced'
        record['replacement'] = identity
        save_record(record)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--action', required=True, choices=(
        'prepare', 'remove-unit', 'finish', 'verify', 'check',
        'authorize', 'complete', 'workloads', 'check-services'))
    source = parser.add_mutually_exclusive_group()
    source.add_argument('--request-json')
    source.add_argument('--spec-file')
    parser.add_argument('--dry-run', action='store_true')
    options = parser.parse_args()
    context = {}
    try:
        request = (json.loads(options.request_json)
                   if options.request_json is not None else
                   read_json(pathlib.Path(options.spec_file))
                   if options.spec_file else {})
        if options.dry_run and options.action not in (
                'prepare', 'verify', 'check', 'check-services'):
            raise RetirementError('This action cannot run in check mode')
        if options.action == 'prepare':
            result = prepare(request, options.dry_run)
        elif options.action == 'check-services':
            result = check_services(request)
        elif options.action == 'workloads':
            validate_record(request)
            context['loaded_modules'] = loaded_modules(request)
            result = workloads(request)
        elif options.action in ('remove-unit', 'finish'):
            record = validate_record(read_json(record_path(
                request['vendor'], request['unit_name'])))
            result = (remove_unit(record) if options.action == 'remove-unit'
                      else finish(record))
        elif options.action == 'verify':
            result = verify(options.dry_run)
        elif options.action in ('check', 'authorize'):
            result = check(request, options.action == 'authorize')
        else:
            result = complete(request)
        report = {'errors': [], 'retirement': result}
    except (OSError, ValueError, KeyError, TypeError, IndexError,
            AttributeError) as error:
        report = {'errors': [str(error)],
                  'hint': getattr(error, 'hint', HINT)}
    report.update(context)
    print(json.dumps(report, sort_keys=True))
    return bool(report['errors'])


if __name__ == '__main__':
    raise SystemExit(main())
