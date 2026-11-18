"""Exercise explicit retirement without touching host units or GPU modules."""

import contextlib
import copy
import importlib.util
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / 'roles' / 'edpm_accel_drivers'
SPEC = importlib.util.spec_from_file_location(
    'accel_retirement', ROLE / 'files/retirement.py')
retirement = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(retirement)


class InjectorRetirementTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = pathlib.Path(temporary.name)
        for constant in ('ROOT', 'POLICIES', 'SYSTEMD', 'VENDOR_SYSTEMD',
                         'PERMISSIONS', 'MODULES', 'PCI_DEVICES',
                         'DRM_DEBUGFS', 'MDEV_DEVICES'):
            path = self.directory / constant.lower()
            if constant != 'ROOT':
                path.mkdir()
            patch = mock.patch.object(retirement, constant, path)
            patch.start()
            self.addCleanup(patch.stop)
        boot = self.directory / 'boot_id'
        boot.write_text('first-boot')
        patch = mock.patch.object(retirement, 'BOOT_ID', boot)
        patch.start()
        self.addCleanup(patch.stop)
        self.unit = 'accel_driver_nvidia_gpu'
        self.vendor = 'nvidia_gpu'
        self.image = 'sha256:' + 'a' * 64
        self.quadlets = self.directory / 'quadlets'
        self.staged = self.directory / 'staged'
        self.quadlets.mkdir()
        self.staged.mkdir()
        self.source = self.quadlets / ('edpm_' + self.unit + '.container')
        self.source.write_text(
            '[Unit]\nDescription=Accelerator driver enablement (EDPM)\n'
            '[Container]\nLabel=managed_by=edpm_ansible\n')
        self.policy = {
            'injector_module': 'nvidia',
            'injector': {
                'unit_name': self.unit, 'vendor': self.vendor,
                'image': self.image, 'module_version': '570.1',
                'required_modules': ['nvidia_uvm'],
                'state_file': str(retirement.POLICIES / (
                    self.unit + '-loaded.json')),
            },
        }
        self.policy_path = retirement.POLICIES / (self.unit + '-policy.json')
        self.policy_path.write_text(json.dumps(self.policy))
        self.request = {
            'target': {'unit_name': self.unit, 'vendor': self.vendor},
            'services': {'accel-drivers': {'containers': [self.unit,
                                                          'healthy_amd']}},
            'quadlet_dir': str(self.quadlets),
            'staging_dir': str(self.staged),
        }
        self.container = {
            'Image': self.image,
            'Config': {'Labels': {'managed_by': 'edpm_ansible'}},
        }
        self.active = True
        self.commands = []
        self.nvidia_output = ''
        self.amd_profiles = []
        self.domains = {}
        patch = mock.patch.object(retirement, 'run', autospec=True,
                                  side_effect=self.run_command)
        self.run_mock = patch.start()
        self.addCleanup(patch.stop)

    def run_command(self, arguments, allowed=(0,)):
        self.commands.append(arguments)
        output = ''
        code = 0
        if arguments[:3] == ['podman', 'container', 'exists']:
            code = 0 if self.container is not None else 1
        elif arguments[:3] == ['podman', 'container', 'inspect']:
            output = json.dumps([self.container])
        elif arguments[:2] == ['systemctl', 'show']:
            if '--property=LoadState' in arguments:
                output = 'loaded' if self.source.exists() else 'not-found'
            elif '--property=FragmentPath' in arguments:
                output = ('/run/systemd/generator/edpm_' + self.unit
                          + '.service')
            elif '--property=Description' in arguments:
                output = 'Accelerator driver enablement (EDPM)'
            else:
                output = 'active' if self.active else 'inactive'
        elif arguments[:2] == ['systemctl', 'stop']:
            self.active = False
        elif arguments[-3:] == ['nvidia-smi', '-q', '-x']:
            output = self.nvidia_output
        elif retirement.AMD_WORKLOAD_QUERY in arguments:
            output = json.dumps(self.amd_profiles)
        elif arguments[0] == 'virsh':
            self.assertEqual(
                ['virsh', '--readonly', '--connect', 'qemu:///system'],
                arguments[:4])
            if arguments[4:] == ['list', '--uuid']:
                output = '\n'.join(sorted(self.domains))
            else:
                self.assertEqual('dumpxml', arguments[4])
                output = self.domains[arguments[5]]
        self.assertIn(code, allowed)
        return subprocess.CompletedProcess(arguments, code, output, '')

    def checkpoint(self):
        return retirement.read_json(retirement.record_path(
            self.vendor, self.unit))

    def inhibit(self, unit=None):
        stem = 'edpm_' + (unit or self.unit)
        inhibitor = self.quadlets / (stem + '.container.d') / (
            '99-edpm-accel-failure.conf')
        permission = retirement.PERMISSIONS / (stem + '.allow')
        inhibitor.parent.mkdir(exist_ok=True)
        inhibitor.write_text('[Unit]\nConditionPathExists=' + str(permission)
                             + '\n[Install]\nWantedBy=\n')
        permission.write_text('Current boot remains permitted.\n')
        return inhibitor, permission

    def retire(self):
        record = retirement.prepare(self.request)
        retirement.remove_unit(record)
        self.container = None
        return retirement.finish(record)

    def reboot(self):
        retirement.BOOT_ID.write_text('second-boot')

    def load(self, module, version='570.1'):
        path = retirement.MODULES / module
        path.mkdir(exist_ok=True)
        (path / 'version').write_text(version)

    def replacement(self, module='nvidia'):
        specification = copy.deepcopy(self.policy)
        specification['injector_module'] = module
        specification['injector']['image'] = 'sha256:' + 'b' * 64
        return specification

    def service_request(self):
        return self.request | {
            'supply': 'container-injected',
            'vendors': [self.vendor],
            'services': {'accel-drivers': {'containers': [self.unit]}},
        }

    def test_unchanged_vendor_keeps_loaded_driver_and_service(self):
        self.load('nvidia')
        self.assertEqual([self.unit], retirement.check_services(
            self.service_request()))
        self.assertTrue(self.active)
        self.assertTrue((retirement.MODULES / 'nvidia').exists())
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_vendor_removal_and_supply_change_require_retirement(self):
        for changes in ({'vendors': []}, {'supply': 'image'}):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(retirement.RetirementError,
                                            'Use cleanup'):
                    retirement.check_services(self.service_request() | changes)
                self.assertTrue(self.active)
                self.assertTrue(self.source.exists())
                self.assertFalse(retirement.ROOT.exists())

    def test_fixed_unit_cannot_be_claimed_by_another_vendor(self):
        self.policy['injector']['vendor'] = 'amd_gpu'
        self.policy_path.write_text(json.dumps(self.policy))
        with self.assertRaisesRegex(retirement.RetirementError,
                                    'fixed vendor identity'):
            retirement.check_services(self.service_request())
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_invalid_vendor_key_preserves_services(self):
        request = self.service_request() | {'vendors': ['../nvidia_gpu']}
        with self.assertRaisesRegex(retirement.RetirementError,
                                    'resource name'):
            retirement.check_services(request)
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_service_check_preserves_foreign_units(self):
        self.source.write_text('[Unit]\nDescription=Administrator service\n')
        with self.assertRaisesRegex(retirement.RetirementError, 'foreign'):
            retirement.check_services(self.service_request())
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())

    def test_distinct_vendors_keep_separate_fixed_units(self):
        peer_unit = 'accel_driver_amd_gpu'
        peer_policy = copy.deepcopy(self.policy)
        peer_policy['injector'].update(unit_name=peer_unit, vendor='amd_gpu')
        peer_policy['injector_module'] = 'amdgpu'
        peer_path = retirement.POLICIES / (peer_unit + '-policy.json')
        peer_path.write_text(json.dumps(peer_policy))
        request = self.service_request()
        request['vendors'].append('amd_gpu')
        request['services']['accel-drivers']['containers'].append(peer_unit)
        self.assertEqual(sorted([self.unit, peer_unit]),
                         retirement.check_services(request))
        self.assertTrue(self.active)
        self.assertTrue(peer_path.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_service_check_cli_is_read_only_in_check_mode(self):
        output = io.StringIO()
        arguments = ['retirement.py', '--action', 'check-services',
                     '--dry-run', '--request-json',
                     json.dumps(self.service_request())]
        with mock.patch.object(sys, 'argv', arguments):
            with contextlib.redirect_stdout(output):
                self.assertFalse(retirement.main())
        self.assertEqual(
            [self.unit], json.loads(output.getvalue())['retirement'])
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_prepare_records_primary_companions_and_original_boot(self):
        record = retirement.prepare(self.request)
        self.assertEqual(['nvidia', 'nvidia_uvm'], record['modules'])
        self.assertEqual('first-boot', record['boot_id'])
        self.assertEqual('teardown', self.checkpoint()['phase'])
        self.assertTrue(self.source.exists())
        self.assertTrue(self.active)
        self.assertFalse(any(command[:2] == ['systemctl', 'stop']
                             for command in self.commands))

    def test_unregistered_injector_is_not_claimed(self):
        self.request['services'] = {}
        with self.assertRaisesRegex(retirement.RetirementError, 'registry'):
            retirement.prepare(self.request)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_other_service_ownership_is_preserved(self):
        self.request['services']['nova'] = {'containers': [self.unit]}
        with self.assertRaisesRegex(retirement.RetirementError, 'belongs'):
            retirement.prepare(self.request)
        self.assertTrue(self.active)

    def test_mismatched_vendor_is_rejected_before_checkpoint(self):
        self.request['target']['vendor'] = 'amd_gpu'
        with self.assertRaisesRegex(retirement.RetirementError, 'vendor'):
            retirement.prepare(self.request)
        self.assertFalse(retirement.ROOT.exists())

    def test_missing_policy_cannot_establish_module_identity(self):
        self.policy_path.unlink()
        with self.assertRaisesRegex(retirement.RetirementError, 'identity'):
            retirement.prepare(self.request)

    def test_foreign_quadlet_is_preserved(self):
        self.source.write_text('# Description=Accelerator driver enablement '
                               '(EDPM)\nLabel=managed_by=edpm_ansible\n')
        with self.assertRaisesRegex(retirement.RetirementError, 'foreign'):
            retirement.prepare(self.request)
        self.assertTrue(self.active)

    def test_symlink_target_is_preserved(self):
        self.source.unlink()
        self.source.symlink_to(self.policy_path)
        with self.assertRaisesRegex(retirement.RetirementError, 'symlink'):
            retirement.prepare(self.request)
        self.assertTrue(self.source.is_symlink())

    def test_foreign_container_is_preserved(self):
        self.container['Config']['Labels']['managed_by'] = 'administrator'
        with self.assertRaisesRegex(retirement.RetirementError, 'ownership'):
            retirement.prepare(self.request)
        self.assertTrue(self.active)

    def test_missing_container_does_not_leave_boot_source(self):
        self.container = None
        record = self.retire()
        self.assertFalse(self.source.exists())
        self.assertFalse(self.policy_path.exists())
        self.assertEqual('retired', record['phase'])
        self.assertIn(['systemctl', 'daemon-reload'], self.commands)

    def test_removal_preserves_peer_sources_and_admin_dropins(self):
        peer = self.quadlets / 'edpm_healthy_amd.container'
        peer.write_text('peer')
        inhibitor, permission = self.inhibit()
        peer_inhibitor, peer_permission = self.inhibit('healthy_amd')
        peer_state = {path: path.read_bytes()
                      for path in (peer_inhibitor, peer_permission)}
        administrator = inhibitor.parent / '20-administrator.conf'
        administrator.write_text('[Service]\nTimeoutStartSec=1000\n')
        for attempt in ('initial', 'retry'):
            with self.subTest(attempt=attempt):
                self.retire()
                self.assertEqual('peer', peer.read_text())
                self.assertTrue(administrator.exists())
                self.assertFalse(inhibitor.exists())
                self.assertFalse(permission.exists())
                self.assertFalse(self.source.exists())
                self.assertFalse(self.active)
                self.assertEqual('retired', self.checkpoint()['phase'])
                for path, contents in peer_state.items():
                    self.assertEqual(contents, path.read_bytes())
        stopped = [command for command in self.commands
                   if command[:2] == ['systemctl', 'stop']]
        self.assertEqual([['systemctl', 'stop',
                           'edpm_' + self.unit + '.service']],
                         stopped)

    def test_failed_stop_keeps_checkpoint_and_files(self):
        inhibitor, permission = self.inhibit()
        inhibition = {path: path.read_bytes()
                      for path in (inhibitor, permission)}
        record = retirement.prepare(self.request)

        def fail_stop(arguments, allowed=(0,)):
            if arguments[:2] == ['systemctl', 'stop']:
                raise retirement.RetirementError('stop')
            return self.run_command(arguments, allowed)

        self.run_mock.side_effect = fail_stop
        with self.assertRaises(retirement.RetirementError):
            retirement.remove_unit(record)
        self.assertEqual('teardown', self.checkpoint()['phase'])
        self.assertTrue(self.source.exists())
        for path, contents in inhibition.items():
            self.assertEqual(contents, path.read_bytes())

    def test_finish_requires_container_and_unit_removal(self):
        inhibitor, permission = self.inhibit()
        record = retirement.prepare(self.request)
        with self.assertRaisesRegex(retirement.RetirementError, 'files'):
            retirement.finish(record)
        self.assertTrue(inhibitor.exists())
        self.assertTrue(permission.exists())
        retirement.remove_unit(record)
        with self.assertRaisesRegex(retirement.RetirementError, 'container'):
            retirement.finish(record)
        self.assertTrue(permission.exists())
        self.assertEqual('teardown', self.checkpoint()['phase'])

    def test_foreign_runtime_unit_is_never_stopped(self):
        record = retirement.prepare(self.request)
        original = self.run_command

        def shadowed(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if '--property=FragmentPath' in arguments:
                result.stdout = '/run/systemd/system/edpm_old_nvidia.service'
            return result

        self.run_mock.side_effect = shadowed
        with self.assertRaisesRegex(retirement.RetirementError, 'foreign'):
            retirement.remove_unit(record)
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())

    def test_cached_unit_with_foreign_description_is_never_stopped(self):
        record = retirement.prepare(self.request)
        original = self.run_command

        def foreign(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if '--property=Description' in arguments:
                result.stdout = 'Administrator-owned service'
            return result

        self.run_mock.side_effect = foreign
        with self.assertRaisesRegex(retirement.RetirementError, 'foreign'):
            retirement.remove_unit(record)
        self.assertTrue(self.active)

    def test_retry_preserves_original_boot_after_policy_deletion(self):
        self.retire()
        shutil.rmtree(retirement.POLICIES)
        self.reboot()
        record = retirement.prepare(self.request)
        self.assertEqual('first-boot', record['boot_id'])
        self.assertEqual(['nvidia', 'nvidia_uvm'], record['modules'])

    def test_check_mode_preparation_never_creates_checkpoint(self):
        retirement.prepare(self.request, dry_run=True)
        self.assertFalse(retirement.ROOT.exists())
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())

    def test_same_boot_blocks_replacement_after_registry_removal(self):
        self.retire()
        self.request['services'] = {}
        with self.assertRaisesRegex(retirement.RetirementError, 'reboot'):
            retirement.check(self.replacement())

    def test_reboot_does_not_hide_incomplete_teardown(self):
        retirement.prepare(self.request)
        self.reboot()
        with self.assertRaisesRegex(retirement.RetirementError, 'incomplete'):
            retirement.verify()

    def test_old_companion_module_blocks_replacement(self):
        self.retire()
        self.reboot()
        self.load('nvidia_uvm')
        with self.assertRaisesRegex(retirement.RetirementError, 'nvidia_uvm'):
            retirement.check(self.replacement())

    def test_changed_module_family_does_not_hide_loaded_old_module(self):
        self.retire()
        self.reboot()
        self.load('nvidia')
        with self.assertRaisesRegex(retirement.RetirementError, 'nvidia'):
            retirement.check(self.replacement('replacement_gpu'))

    def test_loaded_new_family_blocks_replacement(self):
        self.retire()
        self.reboot()
        self.load('replacement_gpu')
        with self.assertRaisesRegex(retirement.RetirementError,
                                    'replacement_gpu'):
            retirement.check(self.replacement('replacement_gpu'))

    def test_omission_without_replacement_still_requires_reboot(self):
        self.retire()
        with self.assertRaisesRegex(retirement.RetirementError, 'reboot'):
            retirement.verify()
        self.reboot()
        retirement.verify()
        self.assertEqual('verified', self.checkpoint()['phase'])

    def test_verified_record_still_guards_later_replacement(self):
        self.retire()
        self.reboot()
        retirement.verify()
        self.load('nvidia')
        with self.assertRaises(retirement.RetirementError):
            retirement.check(self.replacement())

    def test_vendor_failure_does_not_block_peer_startup(self):
        retirement.prepare(self.request)
        peer = self.replacement()
        peer['injector']['vendor'] = 'amd_gpu'
        self.assertEqual([], retirement.check(peer, authorize=True))

    def test_second_reboot_does_not_forget_retired_module(self):
        self.retire()
        self.reboot()
        retirement.verify()
        retirement.BOOT_ID.write_text('third-boot')
        self.load('nvidia')
        with self.assertRaises(retirement.RetirementError):
            retirement.check(self.replacement())

    def test_successful_replacement_consumes_absence_authorization(self):
        self.retire()
        self.reboot()
        specification = self.replacement()
        retirement.check(specification, authorize=True)
        identity = retirement.replacement_identity(specification)
        self.assertEqual(identity, self.checkpoint()['authorization'])
        self.load('nvidia')
        pathlib.Path(specification['injector']['state_file']).write_text(
            json.dumps(identity))
        retirement.complete(specification)
        self.assertEqual('replaced', self.checkpoint()['phase'])
        retirement.check(specification)

    def test_ready_file_without_absence_authorization_is_insufficient(self):
        self.retire()
        self.reboot()
        specification = self.replacement()
        self.load('nvidia')
        pathlib.Path(specification['injector']['state_file']).write_text(
            json.dumps(retirement.replacement_identity(specification)))
        with self.assertRaisesRegex(retirement.RetirementError,
                                    'authorization'):
            retirement.complete(specification)

    def test_unrelated_first_start_needs_no_retirement_state(self):
        self.assertEqual([], retirement.complete(self.replacement()))
        self.assertFalse(retirement.ROOT.exists())

    def test_non_directory_checkpoint_store_fails_closed(self):
        retirement.ROOT.write_text('damaged')
        with self.assertRaisesRegex(retirement.RetirementError, 'directory'):
            retirement.check(self.replacement())

    def test_non_directory_vendor_store_fails_closed(self):
        retirement.ROOT.mkdir()
        (retirement.ROOT / self.vendor).write_text('damaged')
        with self.assertRaisesRegex(retirement.RetirementError, 'directory'):
            retirement.check(self.replacement())

    def probe_record(self, vendor='nvidia_gpu'):
        unit = 'accel_driver_' + vendor
        if unit != self.unit:
            source = self.quadlets / ('edpm_' + unit + '.container')
            self.source.replace(source)
            self.source = source
            self.policy_path.unlink()
            self.policy_path = retirement.POLICIES / (unit + '-policy.json')
            self.unit = unit
        self.vendor = vendor
        module = 'nvidia' if vendor == 'nvidia_gpu' else 'amdgpu'
        self.policy['injector_module'] = module
        self.policy['injector']['vendor'] = vendor
        self.policy['injector']['unit_name'] = unit
        self.policy['injector']['required_modules'] = []
        self.request['target']['vendor'] = vendor
        self.request['target']['unit_name'] = unit
        self.request['services']['accel-drivers']['containers'] = [unit]
        self.policy_path.write_text(json.dumps(self.policy))
        record = retirement.prepare(self.request, dry_run=True)
        self.load(module)
        self.add_gpu(vendor=vendor)
        self.nvidia_output = self.nvidia_report()
        self.amd_profiles = [
            {'bdf': '0000:01:00.0', 'mode': 'BAREMETAL', 'pids': []}]
        self.commands.clear()
        return record

    def add_gpu(self, address='0000:01:00.0', vendor='nvidia_gpu'):
        device = retirement.PCI_DEVICES / address
        device.mkdir()
        driver = 'nvidia' if vendor == 'nvidia_gpu' else 'amdgpu'
        (device / 'vendor').write_text(
            '0x10de' if vendor == 'nvidia_gpu' else '0x1002')
        (device / 'class').write_text('0x030200')
        (device / 'driver_override').write_text('(null)\n')
        (device / 'sriov_numvfs').write_text('0')
        driver_path = self.directory / 'drivers' / driver
        driver_path.mkdir(parents=True, exist_ok=True)
        if not (driver_path / 'module').is_symlink():
            (driver_path / 'module').symlink_to(retirement.MODULES / driver)
        (device / 'driver').symlink_to(driver_path)
        if vendor == 'amd_gpu':
            minor = str(len(list(retirement.DRM_DEBUGFS.iterdir())))
            card = device / 'drm' / ('card' + minor)
            card.mkdir(parents=True)
            (card / 'dev').write_text('226:' + minor)
            clients = retirement.DRM_DEBUGFS / minor
            clients.mkdir()
            (clients / 'clients').write_text(
                'command tgid dev master a uid magic\n')
        return device

    def nvidia_report(self, modes=('None',), host_mode='N/A', processes=None):
        gpus = ''.join(
            f'<gpu><pci><pci_bus_id>00000000:{index:02x}:00.0'
            '</pci_bus_id></pci><gpu_virtualization_mode>'
            f'<virtualization_mode>{mode}</virtualization_mode>'
            f'<host_vgpu_mode>{host_mode}</host_vgpu_mode>'
            '</gpu_virtualization_mode><processes>'
            + ''.join(f'<process_info><pid>{pid}</pid>'
                      f'<type>{process_type}</type></process_info>'
                      for pid, process_type in
                      (processes or {}).get(index, ()))
            + '</processes></gpu>'
            for index, mode in enumerate(modes, 1))
        return (f'<nvidia_smi_log><attached_gpus>{len(modes)}</attached_gpus>'
                + gpus + '</nvidia_smi_log>')

    def assert_profile_refused(self, record):
        with self.assertRaises(retirement.RetirementProfileError):
            retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())
        self.assertFalse(any(command[:2] == ['systemctl', 'stop']
                             for command in self.commands))

    def add_domain(self, hostdev='', identity=None):
        identity = identity or '11111111-1111-4111-8111-111111111111'
        self.domains[identity] = (
            f'<domain type="kvm" id="1"><uuid>{identity}</uuid>'
            f'<name>gpu-guest</name><devices>{hostdev}</devices></domain>')
        return identity

    def pci_hostdev(self, address='0000:01:00.0'):
        domain, bus, slot_function = address.split(':')
        slot, function = slot_function.split('.')
        return (f'<hostdev mode="subsystem" type="pci"><source>'
                f'<address domain="0x{domain}" bus="0x{bus}" '
                f'slot="0x{slot}" function="0x{function}"/>'
                '</source></hostdev>')

    def bind_vfio(self, address='0000:01:00.0', variant=False):
        driver_name = 'vendor_variant' if variant else 'vfio-pci'
        module_name = driver_name.replace('-', '_')
        self.load(module_name)
        driver = self.directory / 'drivers' / driver_name
        driver.mkdir()
        (driver / 'module').symlink_to(retirement.MODULES / module_name)
        device = retirement.PCI_DEVICES / address
        (device / 'driver').unlink()
        (device / 'driver').symlink_to(driver)
        (device / 'driver_override').write_text(driver_name + '\n')
        if variant:
            (device / 'vfio-dev').mkdir()

    def assert_guest_busy(self, record):
        with self.assertRaises(retirement.GuestWorkloadError):
            retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())
        self.assertFalse(any(command[:2] == ['systemctl', 'stop']
                             for command in self.commands))

    def test_absent_modules_skip_gpu_tools_but_inspect_guests(self):
        record = retirement.prepare(self.request, dry_run=True)
        self.commands.clear()
        self.assertEqual({'pids': [], 'source': 'modules-absent'},
                         retirement.workloads(record))
        self.assertTrue(self.commands)
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))
        self.assertFalse(retirement.ROOT.exists())

    def test_idle_running_injector_needs_no_acknowledgement(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        self.assertEqual({'pids': [], 'source': 'container'},
                         retirement.workloads(record))
        query = ['nvidia-smi', '-q', '-x']
        self.assertIn(['podman', 'exec', self.unit, *query], self.commands)
        self.assertNotIn(query, self.commands)
        self.assertFalse(retirement.ROOT.exists())

    def test_busy_injector_does_not_fall_back_to_an_idle_host(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        original = self.run_command

        def busy(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if arguments[-3:] == ['nvidia-smi', '-q', '-x']:
                result.stdout = self.nvidia_report(
                    processes={1: [(4321, 'C'), (1234, 'C')]})
            return result

        self.run_mock.side_effect = busy
        self.assertEqual({'pids': ['1234', '4321'], 'source': 'container'},
                         retirement.workloads(record))
        self.assertFalse(any(command[0] == 'nvidia-smi'
                             for command in self.commands))
        self.assertTrue(self.source.exists())
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_failed_container_probe_uses_host_tools(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        original = self.run_command

        def fallback(arguments, allowed=(0,)):
            if arguments[:2] == ['podman', 'exec']:
                raise retirement.RetirementError('container tool unavailable')
            return original(arguments, allowed)

        self.run_mock.side_effect = fallback
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))

    def test_failed_probes_preserve_unit_and_checkpoint_state(self):
        record = self.probe_record()
        original = self.run_command

        def unavailable(arguments, allowed=(0,)):
            if 'nvidia-smi' in arguments:
                raise retirement.RetirementError('cannot inspect processes')
            return original(arguments, allowed)

        self.run_mock.side_effect = unavailable
        with self.assertRaises(retirement.WorkloadInspectionError):
            retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_every_nvidia_process_type_blocks_idle(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        for process_type in ('C', 'G', 'C+G', 'M', 'M+C', 'O', 'future'):
            with self.subTest(process_type=process_type):
                self.nvidia_output = self.nvidia_report(
                    processes={1: [(4321, process_type)]})
                self.assertEqual({'pids': ['4321'], 'source': 'container'},
                                 retirement.workloads(record))
                self.assertTrue(self.active)
                self.assertTrue(self.source.exists())
                self.assertFalse(retirement.ROOT.exists())
                self.assertNotIn(['nvidia-smi', '-q', '-x'], self.commands)

    def test_graphics_on_second_gpu_prevents_idle(self):
        record = self.probe_record()
        self.add_gpu('0000:02:00.0')
        self.nvidia_output = self.nvidia_report(
            modes=('None', 'None'), processes={2: [(4321, 'G')]})
        self.assertEqual({'pids': ['4321'], 'source': 'host'},
                         retirement.workloads(record))

    def test_every_nvidia_gpu_needs_explicit_process_evidence(self):
        record = self.probe_record()
        self.add_gpu('0000:02:00.0')
        report = self.nvidia_report(modes=('None', 'None'))
        self.nvidia_output = ''.join(
            report.rsplit('<processes></processes>', 1))
        self.assert_profile_refused(record)

    def test_missing_or_malformed_process_tables_never_mean_idle(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        valid = self.nvidia_output
        tables = (
            '', '<processes/><processes/>', '<processes>N/A</processes>',
            '<processes>Unidentified processes found</processes>',
            '<processes><error>unsupported</error></processes>',
            '<processes supported="false"/>',
            '<processes><process_info><type>G</type></process_info>'
            '</processes>',
            '<processes><process_info><pid>42</pid><pid>73</pid>'
            '</process_info></processes>',
            '<processes><process_info><pid>42</pid></process_info>'
            'N/A</processes>',
        )
        for table in tables:
            with self.subTest(table=table):
                self.nvidia_output = valid.replace(
                    '<processes></processes>', table)
                self.assert_profile_refused(record)
                self.assertNotIn(['nvidia-smi', '-q', '-x'], self.commands)

    def test_invalid_process_pids_never_mean_idle(self):
        record = self.probe_record()
        for pid in ('', 'N/A', '0', '-1', '4.2', '42\n73'):
            with self.subTest(pid=pid):
                self.nvidia_output = self.nvidia_report(
                    processes={1: [(pid, 'G')]})
                self.assert_profile_refused(record)

    def test_duplicate_clients_return_one_busy_pid(self):
        record = self.probe_record()
        self.nvidia_output = self.nvidia_report(
            processes={1: [(42, 'C'), (42, 'G')]})
        self.assertEqual({'pids': ['42'], 'source': 'host'},
                         retirement.workloads(record))

    def test_exited_container_with_loaded_module_still_requires_probe(self):
        record = self.probe_record()
        self.container = None
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))
        self.assertIn(['nvidia-smi', '-q', '-x'], self.commands)

    def test_amd_process_probe_preserves_multi_vendor_support(self):
        record = self.probe_record('amd_gpu')
        self.amd_profiles[0]['pids'] = [42, 73]
        self.assertEqual({'pids': ['42', '73'], 'source': 'host'},
                         retirement.workloads(record))
        self.assertFalse(any('nvidia-smi' in command
                             for command in self.commands))

    def test_amd_graphics_clients_block_empty_compute_results(self):
        record = self.probe_record('amd_gpu')
        self.container['State'] = {'Running': True}
        clients = retirement.DRM_DEBUGFS / '0/clients'
        clients.write_text('command tgid dev master a uid magic\n'
                           'Xorg 42 0 y y 0 0\n'
                           'render client 73 128 n n 1000 0\n')
        self.assertEqual({'pids': ['42', '73'], 'source': 'container'},
                         retirement.workloads(record))
        self.assertFalse(any(command[0] == 'python3'
                             for command in self.commands))
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_amd_checks_drm_clients_on_every_physical_gpu(self):
        record = self.probe_record('amd_gpu')
        self.add_gpu('0000:02:00.0', vendor='amd_gpu')
        self.amd_profiles.append(
            {'bdf': '0000:02:00.0', 'mode': 'BAREMETAL', 'pids': []})
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))
        (retirement.DRM_DEBUGFS / '1/clients').write_text(
            'command tgid dev master a uid magic\n'
            'compositor 73 129 n n 1000 0\n')
        self.assertEqual({'pids': ['73'], 'source': 'host'},
                         retirement.workloads(record))

    def test_amd_checks_every_primary_minor_for_partitioned_gpu(self):
        record = self.probe_record('amd_gpu')
        card = retirement.PCI_DEVICES / '0000:01:00.0/drm/card1'
        card.mkdir()
        (card / 'dev').write_text('226:1')
        clients = retirement.DRM_DEBUGFS / '1'
        clients.mkdir()
        (clients / 'clients').write_text(
            'command tgid dev master a uid magic\n'
            'renderer 73 129 n n 1000 0\n')
        self.assertEqual({'pids': ['73'], 'source': 'host'},
                         retirement.workloads(record))

    def test_amd_unverifiable_graphics_evidence_cannot_fall_back(self):
        record = self.probe_record('amd_gpu')
        self.container['State'] = {'Running': True}
        clients = retirement.DRM_DEBUGFS / '0/clients'
        header = clients.read_text()
        for output in ('', 'N/A\n', 'command pid\n',
                       header + '<unknown> 0 128 n n 0 0\n',
                       header + 'compositor 73\n'):
            with self.subTest(output=output):
                clients.write_text(output)
                with self.assertRaises(retirement.WorkloadInspectionError):
                    retirement.workloads(record)
        clients.unlink()
        with self.assertRaises(retirement.WorkloadInspectionError):
            retirement.workloads(record)
        self.assertFalse(any(command[0] == 'python3'
                             for command in self.commands))
        self.assertTrue(self.active)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_amd_unreadable_graphics_evidence_refuses(self):
        record = self.probe_record('amd_gpu')
        clients = retirement.DRM_DEBUGFS / '0/clients'
        read_text = pathlib.Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == clients:
                raise PermissionError('Cannot inspect GPU clients')
            return read_text(path, *args, **kwargs)

        with mock.patch.object(pathlib.Path, 'read_text', autospec=True,
                               side_effect=unreadable):
            with self.assertRaises(retirement.WorkloadInspectionError):
                retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_amd_missing_or_invalid_drm_device_refuses(self):
        record = self.probe_record('amd_gpu')
        device = retirement.PCI_DEVICES / '0000:01:00.0/drm/card0/dev'
        for identity in ('', '226:N/A', '1:0'):
            with self.subTest(identity=identity):
                device.write_text(identity)
                with self.assertRaises(retirement.WorkloadInspectionError):
                    retirement.workloads(record)
        device.unlink()
        with self.assertRaises(retirement.WorkloadInspectionError):
            retirement.workloads(record)
        device.parent.rmdir()
        with self.assertRaises(retirement.WorkloadInspectionError):
            retirement.workloads(record)

    def test_amd_python_probe_checks_every_gpu_and_closes_library(self):
        api = types.SimpleNamespace(
            amdsmi_init=mock.Mock(), amdsmi_shut_down=mock.Mock(),
            amdsmi_get_processor_handles=mock.Mock(return_value=[1, 2]),
            amdsmi_get_gpu_device_bdf=mock.Mock(
                side_effect=['0000:01:00.0', '0000:02:00.0']),
            amdsmi_get_gpu_virtualization_mode=mock.Mock(
                return_value={
                    'mode': types.SimpleNamespace(name='BAREMETAL')}),
            amdsmi_get_gpu_process_list=mock.Mock(
                side_effect=[[{'pid': 42}], []]))
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {'amdsmi': api}):
            with contextlib.redirect_stdout(output):
                exec(retirement.AMD_WORKLOAD_QUERY, {})
        self.assertEqual([
            {'bdf': '0000:01:00.0', 'mode': 'BAREMETAL', 'pids': [42]},
            {'bdf': '0000:02:00.0', 'mode': 'BAREMETAL', 'pids': []},
        ], json.loads(output.getvalue()))
        self.assertEqual([mock.call(1), mock.call(2)],
                         api.amdsmi_get_gpu_process_list.call_args_list)
        api.amdsmi_shut_down.assert_called_once_with()

    def test_vgpu_modes_refuse_even_with_no_compute_pids(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        for mode in ('Host VGPU', 'VGPU', 'Pass Through', 'N/A', ''):
            with self.subTest(mode=mode):
                self.commands.clear()
                self.nvidia_output = self.nvidia_report(modes=(mode,))
                self.assert_profile_refused(record)
                self.assertNotIn(['nvidia-smi', '-q', '-x'], self.commands)

    def test_host_vgpu_mode_is_not_native_even_with_none_mode(self):
        record = self.probe_record()
        self.nvidia_output = self.nvidia_report(host_mode='SR-IOV')
        self.assert_profile_refused(record)

    def test_mixed_native_and_vgpu_inventory_refuses(self):
        record = self.probe_record()
        self.add_gpu('0000:02:00.0')
        self.nvidia_output = self.nvidia_report(modes=('None', 'Host VGPU'))
        self.assert_profile_refused(record)

    def test_multiple_native_gpus_require_complete_probe_coverage(self):
        record = self.probe_record()
        self.add_gpu('0000:02:00.0')
        self.assert_profile_refused(record)
        self.nvidia_output = self.nvidia_report(modes=('None', 'None'))
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))

    def test_nvidia_missing_malformed_and_duplicate_profiles_refuse(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        valid = self.nvidia_output
        samples = [
            '', '<nvidia_smi_log>', self.nvidia_report(modes=()),
            valid.replace('<virtualization_mode>None</virtualization_mode>',
                          ''),
            valid.replace('<host_vgpu_mode>N/A</host_vgpu_mode>', ''),
            valid.replace('00000000:01:00.0', '00000000:09:00.0'),
            valid.replace('<attached_gpus>1', '<attached_gpus>2'),
            self.nvidia_report(modes=('None', 'None')).replace(
                '00000000:02:00.0', '00000000:01:00.0'),
        ]
        for output in samples:
            with self.subTest(output=output):
                self.nvidia_output = output
                self.assert_profile_refused(record)
                self.assertNotIn(['nvidia-smi', '-q', '-x'], self.commands)

    def test_loaded_vgpu_checks_guest_assignments_without_gpu_tools(self):
        record = self.probe_record()
        self.load('nvidia_vgpu_vfio')
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))

    def test_vgpu_companion_identity_selects_live_domain_check(self):
        record = self.probe_record()
        record['modules'].append('nvidia_vgpu_vfio')
        self.assertFalse((retirement.MODULES / 'nvidia_vgpu_vfio').exists())
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)

    def test_loaded_vgpu_companion_cannot_take_module_absence_shortcut(self):
        record = self.probe_record()
        shutil.rmtree(retirement.MODULES / 'nvidia')
        self.load('nvidia_vgpu_vfio')
        with self.assertRaises(retirement.RetirementProfileError):
            retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())
        self.assertEqual([], self.commands)

    def test_exited_vgpu_injector_still_checks_guest_assignments(self):
        record = self.probe_record()
        self.load('nvidia_vgpu_vfio')
        self.container = None
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)
        self.assertTrue(self.source.exists())
        self.assertFalse(retirement.ROOT.exists())

    def test_amd_gim_uses_live_domain_check(self):
        record = self.probe_record('amd_gpu')
        self.load('gim')
        record['modules'].append('gim')
        driver = self.directory / 'drivers/gim'
        driver.mkdir()
        (driver / 'module').symlink_to(retirement.MODULES / 'gim')
        binding = retirement.PCI_DEVICES / '0000:01:00.0/driver'
        binding.unlink()
        binding.symlink_to(driver)
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)

    def test_loaded_gim_does_not_hide_native_amd_gpu_clients(self):
        record = self.probe_record('amd_gpu')
        self.load('gim')
        self.amd_profiles[0]['pids'] = [42]
        self.assertEqual({'pids': ['42'], 'source': 'host'},
                         retirement.workloads(record))

    def test_amd_mediated_capability_needs_no_native_cli(self):
        record = self.probe_record('amd_gpu')
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        (device / 'mdev_supported_types').mkdir()
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))

    def test_peer_vgpu_module_does_not_refuse_native_nvidia_retirement(self):
        record = self.probe_record()
        self.load('gim')
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))

    def test_fabric_module_refuses_without_consumer_contract(self):
        record = self.probe_record()
        self.load('nvidia_nvswitch')
        self.assert_profile_refused(record)
        self.assertEqual([], self.commands)

    def test_guest_device_configuration_refuses_before_tools(self):
        record = self.probe_record()
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        for entry in ('physfn', 'virtfn0', 'mdev_supported_types'):
            with self.subTest(entry=entry):
                (device / entry).symlink_to('/nonexistent')
                self.assert_profile_refused(record)
                self.assertEqual([], self.commands)
                (device / entry).unlink()
        for count in ('1', '8', 'N/A', ''):
            with self.subTest(count=count):
                (device / 'sriov_numvfs').write_text(count)
                self.assert_profile_refused(record)

    def test_vfio_unbound_and_missing_native_module_ownership_refuse(self):
        record = self.probe_record()
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        (device / 'driver').unlink()
        self.assert_profile_refused(record)
        foreign = self.directory / 'drivers/vfio-pci'
        foreign.mkdir()
        (device / 'driver').symlink_to(foreign)
        self.assert_profile_refused(record)
        (device / 'driver').unlink()
        (device / 'driver').symlink_to(self.directory / 'drivers/nvidia')
        (self.directory / 'drivers/nvidia/module').unlink()
        self.assert_profile_refused(record)

    def test_native_driver_accepts_unset_and_matching_override(self):
        record = self.probe_record()
        (retirement.PCI_DEVICES / '0000:01:00.0/nvidia').mkdir()
        override = retirement.PCI_DEVICES / '0000:01:00.0/driver_override'
        for value in ('\n', '(null)\n', 'nvidia\n'):
            with self.subTest(override=value):
                override.write_text(value)
                self.assertEqual({'pids': [], 'source': 'host'},
                                 retirement.workloads(record))

    def test_shared_loaded_vfio_modules_do_not_block_native_compute(self):
        record = self.probe_record('amd_gpu')
        for module in ('vfio', 'vfio_pci', 'vfio_pci_core',
                       'nvgrace_gpu_vfio_pci', 'nvidia_vgpu_vfio'):
            self.load(module)
        (retirement.PCI_DEVICES / '0000:01:00.0/driver_override').write_text(
            'amdgpu\n')
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))

    def test_same_vendor_pci_variant_binding_refuses_before_tools(self):
        record = self.probe_record()
        device = self.add_gpu('0000:02:00.0')
        for driver in ('vfio-pci', 'nvgrace_gpu_vfio_pci', 'vendor_variant'):
            with self.subTest(driver=driver):
                module = driver.replace('-', '_')
                self.load(module)
                driver_path = self.directory / 'drivers' / driver
                driver_path.mkdir()
                (driver_path / 'module').symlink_to(
                    retirement.MODULES / module)
                (device / 'driver').unlink()
                (device / 'driver').symlink_to(driver_path)
                self.assert_profile_refused(record)
                self.assertEqual([], self.commands)

    def test_native_driver_name_with_variant_module_refuses(self):
        record = self.probe_record()
        self.load('vendor_variant')
        binding = self.directory / 'drivers/nvidia/module'
        binding.unlink()
        binding.symlink_to(retirement.MODULES / 'vendor_variant')
        self.assert_profile_refused(record)
        self.assertEqual([], self.commands)

    def test_conflicting_override_refuses_while_native_driver_is_bound(self):
        record = self.probe_record()
        override = retirement.PCI_DEVICES / '0000:01:00.0/driver_override'
        for value in ('vfio-pci\n', 'nvgrace_gpu_vfio_pci\n', 'none\n',
                      'unknown\n', 'nvidia \n', 'nvidia\nother\n'):
            with self.subTest(override=value):
                override.write_text(value)
                self.assert_profile_refused(record)
                self.assertEqual([], self.commands)

    def test_missing_or_unreadable_override_refuses(self):
        record = self.probe_record()
        override = retirement.PCI_DEVICES / '0000:01:00.0/driver_override'
        read_text = pathlib.Path.read_text

        def unreadable(path, *args, **kwargs):
            if path == override:
                raise PermissionError('Cannot read driver override')
            return read_text(path, *args, **kwargs)

        with mock.patch.object(pathlib.Path, 'read_text', autospec=True,
                               side_effect=unreadable):
            self.assert_profile_refused(record)
        override.unlink()
        self.assert_profile_refused(record)
        self.assertEqual([], self.commands)

    def test_per_device_vfio_interface_selects_guest_inspection(self):
        record = self.probe_record('amd_gpu')
        interface = retirement.PCI_DEVICES / '0000:01:00.0/vfio-dev'
        interface.mkdir()
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        (interface / 'vfio0').mkdir()
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))

    def test_pci_variant_vgpu_controls_select_guest_inspection(self):
        record = self.probe_record()
        controls = retirement.PCI_DEVICES / '0000:01:00.0/nvidia'
        controls.mkdir()
        for attribute, values in (
                ('current_vgpu_type', ('0\n', '560\n')),
                ('creatable_vgpu_types', ('', '560\n')),
                ('vgpu_params', ('', 'frame_rate_limiter=0\n'))):
            for value in values:
                with self.subTest(attribute=attribute, value=value):
                    (controls / attribute).write_text(value)
                    self.assertEqual({'pids': [], 'source': 'libvirt'},
                                     retirement.workloads(record))
                    self.add_domain(self.pci_hostdev())
                    self.assert_guest_busy(record)
                    self.domains.clear()
                    self.assertTrue(all(command[0] == 'virsh'
                                        for command in self.commands))
            (controls / attribute).unlink()

    def test_invalid_pci_variant_vgpu_type_refuses(self):
        record = self.probe_record()
        controls = retirement.PCI_DEVICES / '0000:01:00.0/nvidia'
        controls.mkdir()
        (controls / 'current_vgpu_type').write_text('invalid')
        self.assert_profile_refused(record)

    def test_vfio_passthrough_needs_no_gpu_cli(self):
        record = self.probe_record()
        self.bind_vfio()
        self.nvidia_output = 'GPU CLI unavailable under VFIO'
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)

    def test_vendor_specific_vfio_interface_uses_same_guest_contract(self):
        record = self.probe_record()
        self.bind_vfio(variant=True)
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)

    def test_absent_native_module_cannot_hide_vfio_guest(self):
        record = self.probe_record()
        self.bind_vfio()
        shutil.rmtree(retirement.MODULES / 'nvidia')
        identity = self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))
        del self.domains[identity]
        self.assertEqual({'pids': [], 'source': 'modules-absent'},
                         retirement.workloads(record))

    def test_loaded_mediated_profile_uses_live_domain_inspection(self):
        record = self.probe_record()
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        (device / 'mdev_supported_types').mkdir()
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))
        self.add_domain(self.pci_hostdev())
        self.assert_guest_busy(record)

    def test_absent_modules_still_check_mediated_guest_physical_gpu(self):
        record = self.probe_record()
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        (device / 'mdev_supported_types').mkdir()
        mediated = '22222222-2222-4222-8222-222222222222'
        (device / mediated).mkdir()
        (retirement.MDEV_DEVICES / mediated).symlink_to(device / mediated)
        shutil.rmtree(retirement.MODULES / 'nvidia')
        self.add_domain('<hostdev type="mdev" model="vfio-pci"><source>'
                        f'<address uuid="{mediated}"/></source></hostdev>')
        self.assert_guest_busy(record)
        self.domains.clear()
        self.assertEqual({'pids': [], 'source': 'modules-absent'},
                         retirement.workloads(record))
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))

    def test_guest_vf_is_matched_to_parent_gpu(self):
        record = self.probe_record()
        parent = retirement.PCI_DEVICES / '0000:01:00.0'
        child = self.add_gpu('0000:01:00.1')
        (parent / 'virtfn0').symlink_to(child)
        (parent / 'sriov_numvfs').write_text('1')
        (child / 'physfn').symlink_to(parent)
        self.add_domain(self.pci_hostdev('0000:01:00.1'))
        self.assert_guest_busy(record)
        self.domains.clear()
        self.assertEqual({'pids': [], 'source': 'libvirt'},
                         retirement.workloads(record))

    def test_iommu_group_companion_assignment_blocks_retirement(self):
        record = self.probe_record()
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        peer = self.add_gpu('0000:02:00.0', vendor='amd_gpu')
        (peer / 'class').write_text('0x020000')
        group = self.directory / 'iommu_group'
        (group / 'devices').mkdir(parents=True)
        for member in (device, peer):
            (member / 'iommu_group').symlink_to(group)
            (group / 'devices' / member.name).symlink_to(member)
        self.add_domain(self.pci_hostdev(peer.name))
        self.assert_guest_busy(record)

    def test_other_vendor_domain_does_not_block_native_vendor(self):
        record = self.probe_record()
        peer = self.add_gpu('0000:02:00.0', vendor='amd_gpu')
        self.add_domain(self.pci_hostdev(peer.name))
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))

    def test_hostdev_interface_source_not_guest_pci_address_is_matched(self):
        record = self.probe_record()
        interface = self.pci_hostdev().replace(
            '<hostdev mode="subsystem" type="pci">',
            '<interface type="hostdev">').replace(
                '</hostdev>', '<address type="pci" domain="0x0000" '
                'bus="0x09" slot="0x00" function="0x0"/></interface>')
        self.add_domain(interface)
        self.assert_guest_busy(record)

    def test_all_active_domains_are_checked_without_state_filtering(self):
        record = self.probe_record()
        self.add_domain()
        self.add_domain(self.pci_hostdev(),
                        '33333333-3333-4333-8333-333333333333')
        self.assert_guest_busy(record)
        inspected = [command[-1] for command in self.commands
                     if 'dumpxml' in command]
        self.assertEqual(sorted(self.domains), inspected)

    def test_failed_libvirt_query_blocks_even_with_modules_absent(self):
        record = retirement.prepare(self.request, dry_run=True)
        original = self.run_command

        def unavailable(arguments, allowed=(0,)):
            if arguments[0] == 'virsh':
                raise retirement.RetirementError('libvirt unavailable')
            return original(arguments, allowed)

        self.run_mock.side_effect = unavailable
        with self.assertRaises(retirement.WorkloadInspectionError):
            retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_incomplete_live_domain_xml_cannot_authorize_retirement(self):
        record = self.probe_record()
        identity = self.add_domain()
        valid = self.domains[identity]
        outputs = ('', '<domain>', valid.replace('id="1"', 'id="-1"'),
                   valid.replace(identity, 'not-a-uuid'),
                   valid.replace(f'<uuid>{identity}</uuid>', '<uuid/>'),
                   valid.replace(identity,
                                 '33333333-3333-4333-8333-333333333333'),
                   valid.replace('<devices></devices>', ''),
                   valid.replace('<devices>', '<devices><hostdev/>'),
                   valid.replace('<devices>', '<devices><hostdev type="pci">'
                                 '<source><address/></source></hostdev>'))
        for output in outputs:
            with self.subTest(output=output):
                self.domains[identity] = output
                with self.assertRaises(retirement.WorkloadInspectionError):
                    retirement.workloads(record)
                self.assertTrue(self.active)
                self.assertFalse(retirement.ROOT.exists())

    def test_unresolvable_mdev_does_not_mean_unassigned(self):
        record = self.probe_record()
        self.add_domain('<hostdev type="mdev"><source><address '
                        'uuid="22222222-2222-4222-8222-222222222222"/>'
                        '</source></hostdev>')
        with self.assertRaises(retirement.WorkloadInspectionError):
            retirement.workloads(record)

    def test_invalid_and_duplicate_active_domain_lists_refuse(self):
        record = self.probe_record()
        original = self.run_command
        identity = '11111111-1111-4111-8111-111111111111'
        for output in ('unknown', identity + '\n' + identity):
            with self.subTest(output=output):
                def invalid(arguments, allowed=(0,)):
                    result = original(arguments, allowed)
                    if arguments[-2:] == ['list', '--uuid']:
                        result.stdout = output
                    return result

                self.run_mock.side_effect = invalid
                with self.assertRaises(retirement.WorkloadInspectionError):
                    retirement.workloads(record)
                self.assertFalse(retirement.ROOT.exists())

    def test_custom_qemu_device_arguments_are_outside_nova_contract(self):
        record = self.probe_record()
        identity = self.add_domain()
        self.domains[identity] = self.domains[identity].replace(
            '</domain>', '<qemu:commandline xmlns:qemu="'
            'http://libvirt.org/schemas/domain/qemu/1.0">'
            '<qemu:arg value="-device"/>'
            '<qemu:arg value="vfio-pci,host=01:00.0"/>'
            '</qemu:commandline></domain>')
        with self.assertRaisesRegex(retirement.WorkloadInspectionError,
                                    'custom QEMU'):
            retirement.workloads(record)
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_changed_guest_binding_after_domain_check_refuses(self):
        record = self.probe_record()
        self.bind_vfio()
        original = self.run_command

        def changing(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if arguments[0] == 'virsh':
                override = retirement.PCI_DEVICES / (
                    '0000:01:00.0/driver_override')
                override.write_text('(null)\n')
            return result

        self.run_mock.side_effect = changing
        with self.assertRaisesRegex(retirement.RetirementProfileError,
                                    'ownership changed'):
            retirement.workloads(record)
        self.assertFalse(retirement.ROOT.exists())

    def test_domain_list_change_during_inspection_refuses(self):
        record = self.probe_record()
        original = self.run_command
        queries = []

        def changing(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if arguments[-2:] == ['list', '--uuid']:
                queries.append(arguments)
                if len(queries) == 2:
                    result.stdout = '11111111-1111-4111-8111-111111111111'
            return result

        self.run_mock.side_effect = changing
        with self.assertRaisesRegex(retirement.WorkloadInspectionError,
                                    'changed'):
            retirement.workloads(record)

    def test_hotplug_between_idle_snapshots_cannot_authorize_retirement(self):
        record = self.probe_record()
        identity = self.add_domain()
        original = self.run_command
        inspected = []

        def hotplug(arguments, allowed=(0,)):
            if 'dumpxml' in arguments:
                inspected.append(arguments)
                if len(inspected) == 2:
                    self.add_domain(self.pci_hostdev(), identity)
            return original(arguments, allowed)

        self.run_mock.side_effect = hotplug
        self.assert_guest_busy(record)

    def test_unreadable_pci_variant_control_directory_refuses(self):
        record = self.probe_record()
        controls = retirement.PCI_DEVICES / '0000:01:00.0/nvidia'
        controls.symlink_to(self.directory / 'unavailable')
        self.assert_profile_refused(record)
        self.assertEqual([], self.commands)

    def test_missing_and_unreadable_device_inventory_refuse(self):
        record = self.probe_record()
        device = retirement.PCI_DEVICES / '0000:01:00.0'
        (device / 'vendor').unlink()
        self.assert_profile_refused(record)
        shutil.rmtree(device)
        self.assert_profile_refused(record)
        retirement.PCI_DEVICES.rmdir()
        self.assert_profile_refused(record)

    def test_other_vendor_guest_profile_does_not_block_native_vendor(self):
        record = self.probe_record()
        device = self.add_gpu('0000:02:00.0', vendor='amd_gpu')
        (device / 'driver').unlink()
        (device / 'physfn').symlink_to('/nonexistent')
        (device / 'driver_override').write_text('vfio-pci\n')
        (device / 'vfio-dev').mkdir()
        self.assertEqual({'pids': [], 'source': 'host'},
                         retirement.workloads(record))

    def test_guest_identity_with_all_modules_absent_skips_profiles(self):
        self.policy['injector']['required_modules'] = ['nvidia_vgpu_vfio']
        self.policy_path.write_text(json.dumps(self.policy))
        record = retirement.prepare(self.request, dry_run=True)
        self.commands.clear()
        self.assertEqual({'pids': [], 'source': 'modules-absent'},
                         retirement.workloads(record))
        self.assertTrue(self.commands)
        self.assertTrue(all(command[0] == 'virsh'
                            for command in self.commands))
        self.load('nvidia_vgpu_vfio')
        self.assert_profile_refused(record)

    def test_amd_guest_and_unknown_modes_refuse_without_fallback(self):
        record = self.probe_record('amd_gpu')
        self.container['State'] = {'Running': True}
        for mode in ('HOST', 'GUEST', 'PASSTHROUGH', 'UNKNOWN', ''):
            with self.subTest(mode=mode):
                self.amd_profiles[0]['mode'] = mode
                self.assert_profile_refused(record)
                self.assertFalse(any(command[0] == 'python3'
                                     for command in self.commands))

    def test_amd_missing_duplicate_or_unknown_devices_refuse(self):
        record = self.probe_record('amd_gpu')
        valid = self.amd_profiles[0]
        samples = [[], [valid, valid], [{}], ['unknown'],
                   [dict(valid, bdf='0000:09:00.0')],
                   [dict(valid, pids='42')], [dict(valid, pids=['N/A'])]]
        for profiles in samples:
            with self.subTest(profiles=profiles):
                self.amd_profiles = profiles
                self.assert_profile_refused(record)

    def test_amd_native_partitions_check_all_enumerated_processes(self):
        record = self.probe_record('amd_gpu')
        self.amd_profiles.append(
            {'bdf': '0000:01:00.1', 'mode': 'BAREMETAL', 'pids': [73]})
        self.assertEqual({'pids': ['73'], 'source': 'host'},
                         retirement.workloads(record))
        self.add_gpu('0000:01:00.1', vendor='amd_gpu')
        (retirement.PCI_DEVICES / '0000:01:00.1/physfn').symlink_to(
            retirement.PCI_DEVICES / '0000:01:00.0')
        self.assert_profile_refused(record)

    def test_amd_script_identifies_mixed_profiles_before_process_queries(self):
        api = types.SimpleNamespace(
            amdsmi_init=mock.Mock(), amdsmi_shut_down=mock.Mock(),
            amdsmi_get_processor_handles=mock.Mock(return_value=[1, 2]),
            amdsmi_get_gpu_device_bdf=mock.Mock(
                side_effect=['0000:01:00.0', '0000:02:00.0']),
            amdsmi_get_gpu_virtualization_mode=mock.Mock(side_effect=[
                {'mode': types.SimpleNamespace(name='BAREMETAL')},
                {'mode': types.SimpleNamespace(name='HOST')},
            ]),
            amdsmi_get_gpu_process_list=mock.Mock())
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {'amdsmi': api}):
            with contextlib.redirect_stdout(output):
                exec(retirement.AMD_WORKLOAD_QUERY, {})
        self.assertEqual('HOST', json.loads(output.getvalue())[1]['mode'])
        api.amdsmi_get_gpu_process_list.assert_not_called()
        api.amdsmi_shut_down.assert_called_once_with()

    def test_amd_refusal_survives_uninspectable_remaining_devices(self):
        api = types.SimpleNamespace(
            amdsmi_init=mock.Mock(), amdsmi_shut_down=mock.Mock(),
            amdsmi_get_processor_handles=mock.Mock(return_value=[1, 2]),
            amdsmi_get_gpu_device_bdf=mock.Mock(side_effect=RuntimeError),
            amdsmi_get_gpu_virtualization_mode=mock.Mock(side_effect=[
                {'mode': types.SimpleNamespace(name='HOST')}, RuntimeError]),
            amdsmi_get_gpu_process_list=mock.Mock())
        output = io.StringIO()
        with mock.patch.dict(sys.modules, {'amdsmi': api}):
            with contextlib.redirect_stdout(output):
                exec(retirement.AMD_WORKLOAD_QUERY, {})
        self.assertEqual([{'mode': 'HOST', 'pids': []}],
                         json.loads(output.getvalue()))
        with self.assertRaisesRegex(retirement.RetirementProfileError, 'HOST'):
            retirement.native_pids(output.getvalue(), 'amd_gpu',
                                   {'0000:01:00.0'})
        api.amdsmi_get_gpu_device_bdf.assert_not_called()
        api.amdsmi_get_gpu_process_list.assert_not_called()
        api.amdsmi_shut_down.assert_called_once_with()

    def test_partial_busy_output_cannot_fall_back_to_idle_host(self):
        record = self.probe_record()
        self.container['State'] = {'Running': True}
        original = self.run_command

        def partial(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if arguments[-3:] == ['nvidia-smi', '-q', '-x']:
                result.stdout = self.nvidia_report(
                    processes={1: [(42, 'G'), ('N/A', 'C')]})
            return result

        self.run_mock.side_effect = partial
        self.assert_profile_refused(record)
        self.assertFalse(any(command[0] == 'nvidia-smi'
                             for command in self.commands))

    def test_unknown_vendor_or_supplied_module_refuses(self):
        record = self.probe_record()
        record['vendor'] = 'unknown'
        record['unit_name'] = 'accel_driver_unknown'
        self.assert_profile_refused(record)
        record['vendor'] = 'nvidia_gpu'
        record['unit_name'] = self.unit
        record['modules'] = ['unknown']
        self.load('unknown')
        self.assert_profile_refused(record)

    def test_refusal_preserves_existing_checkpoint_and_boot_state(self):
        record = self.probe_record()
        retirement.save_record(record)
        checkpoint = retirement.record_path(self.vendor, self.unit)
        before = checkpoint.read_bytes()
        permission = retirement.PERMISSIONS / ('edpm_' + self.unit + '.allow')
        permission.write_text('unchanged')
        inhibitor = self.source.with_suffix('.container.d') / (
            '99-edpm-accel-failure.conf')
        inhibitor.parent.mkdir()
        inhibitor.write_text('[Unit]\nConditionPathExists=/keep-existing\n')
        inhibitor_before = inhibitor.read_bytes()
        registry_before = copy.deepcopy(self.request['services'])
        container_before = copy.deepcopy(self.container)
        source_before = self.source.read_bytes()
        self.nvidia_output = self.nvidia_report(modes=('Host VGPU',))
        arguments = ['retirement.py', '--action', 'workloads',
                     '--request-json', json.dumps(record)]
        for boot_id in ('first-boot', 'second-boot'):
            with self.subTest(boot_id=boot_id):
                retirement.BOOT_ID.write_text(boot_id)
                output = io.StringIO()
                with mock.patch.object(sys, 'argv', arguments):
                    with contextlib.redirect_stdout(output):
                        self.assertTrue(retirement.main())
                report = json.loads(output.getvalue())
                self.assertIn('NVIDIA guest or unknown profile',
                              report['errors'][0])
                self.assertEqual(['nvidia'], report['loaded_modules'])
                self.assertIn('cannot override', report['hint'])
                self.assertEqual(before, checkpoint.read_bytes())
                self.assertEqual('unchanged', permission.read_text())
                self.assertEqual(inhibitor_before, inhibitor.read_bytes())
                self.assertEqual(source_before, self.source.read_bytes())
                self.assertEqual(registry_before, self.request['services'])
                self.assertEqual(container_before, self.container)
                self.assertTrue(self.active)
                self.assertFalse(any(command[0] == 'systemctl'
                                     for command in self.commands))

    def test_guest_failure_reports_vm_removal_and_loaded_identity(self):
        record = self.probe_record()
        record['modules'].append('nvidia_vgpu_vfio')
        self.load('nvidia_vgpu_vfio')
        identity = self.add_domain(self.pci_hostdev())
        arguments = ['retirement.py', '--action', 'workloads',
                     '--request-json', json.dumps(record)]
        for busy in (True, False):
            with self.subTest(busy=busy):
                if not busy:
                    self.domains.clear()
                output = io.StringIO()
                with mock.patch.object(sys, 'argv', arguments):
                    with contextlib.redirect_stdout(output):
                        self.assertEqual(busy, retirement.main())
                report = json.loads(output.getvalue())
                self.assertEqual(['nvidia', 'nvidia_vgpu_vfio'],
                                 report['loaded_modules'])
                if busy:
                    self.assertIn(identity, report['errors'][0])
                    self.assertIn('Migrate or remove the Nova server VMs',
                                  report['hint'])
                    self.assertIn('then retry only cleanup', report['hint'])
                    self.assertIn('Preserve the retirement targets',
                                  report['hint'])
                else:
                    self.assertEqual('libvirt', report['retirement']['source'])
                self.assertTrue(self.active)
                self.assertFalse(retirement.ROOT.exists())

    def test_absent_module_guest_failure_reports_no_loaded_identity(self):
        record = self.probe_record()
        shutil.rmtree(retirement.MODULES / 'nvidia')
        self.add_domain(self.pci_hostdev())
        output = io.StringIO()
        arguments = ['retirement.py', '--action', 'workloads',
                     '--request-json', json.dumps(record)]
        with mock.patch.object(sys, 'argv', arguments):
            with contextlib.redirect_stdout(output):
                self.assertTrue(retirement.main())
        self.assertEqual([], json.loads(output.getvalue())['loaded_modules'])
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_unrecorded_vgpu_module_cannot_authorize_boot_inhibition(self):
        record = self.probe_record()
        shutil.rmtree(retirement.MODULES / 'nvidia')
        self.load('nvidia_vgpu_vfio')
        output = io.StringIO()
        arguments = ['retirement.py', '--action', 'workloads',
                     '--request-json', json.dumps(record)]
        with mock.patch.object(sys, 'argv', arguments):
            with contextlib.redirect_stdout(output):
                self.assertTrue(retirement.main())
        self.assertEqual([], json.loads(output.getvalue())['loaded_modules'])
        self.assertTrue(self.active)
        self.assertFalse(retirement.ROOT.exists())

    def test_changed_device_ownership_after_probe_refuses(self):
        record = self.probe_record()
        original = self.run_command

        def changed(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if arguments[-3:] == ['nvidia-smi', '-q', '-x']:
                (retirement.PCI_DEVICES / '0000:01:00.0/driver').unlink()
            return result

        self.run_mock.side_effect = changed
        self.assert_profile_refused(record)

    def test_pci_variant_evidence_appearing_during_probe_refuses(self):
        record = self.probe_record()
        original = self.run_command
        device = retirement.PCI_DEVICES / '0000:01:00.0'

        def changed(arguments, allowed=(0,)):
            result = original(arguments, allowed)
            if arguments[-3:] == ['nvidia-smi', '-q', '-x']:
                controls = device / 'nvidia'
                controls.mkdir()
                (controls / 'current_vgpu_type').write_text('0\n')
            return result

        self.run_mock.side_effect = changed
        self.assert_profile_refused(record)

    def test_amd_no_devices_is_unknown_rather_than_idle(self):
        api = types.SimpleNamespace(
            amdsmi_init=mock.Mock(), amdsmi_shut_down=mock.Mock(),
            amdsmi_get_processor_handles=mock.Mock(return_value=[]))
        with mock.patch.dict(sys.modules, {'amdsmi': api}):
            with self.assertRaisesRegex(RuntimeError, 'no GPUs'):
                exec(retirement.AMD_WORKLOAD_QUERY, {})
        api.amdsmi_shut_down.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
