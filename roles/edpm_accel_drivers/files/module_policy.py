"""Validate accelerator policy and record successfully started injectors."""

import argparse
import json
import os
import pathlib
import re
import shlex
import subprocess
import tempfile


BLACKLIST_ARGS = (
    'module_blacklist', 'modprobe.blacklist', 'rd.driver.blacklist')
MODULE_NAME = re.compile(r'^[a-zA-Z0-9_]+$')
HINT = ('Align denylist_modules with edpm_kernel_args and reboot. '
        'module_blacklist=<modules> avoids baking blacklist files; '
        'rd.driver.blacklist plus modprobe.blacklist only prevent autoload.')
DRIVER_IDENTITY_FIELDS = (
    'boot_id', 'kernel', 'module', 'version', 'image_id', 'unit_name')
RUNTIME_TOOLS = (
    'nvidia-smi', '/usr/bin/nvidia-smi', '/usr/lib/nvidia/sriov-manage',
    '/usr/bin/test')
IMAGE_CONTRACT_LABEL = 'io.openstack.edpm.accel-drivers'


class PolicyError(ValueError):
    """Policy or read-only inspection could not be validated."""

    hint = HINT


class InjectorError(PolicyError):
    """The loaded driver cannot safely be adopted or replaced."""

    hint = ('Drain workloads, inhibit the old injector and GPU consumers, '
            'then reboot. Deploy the matching injector with its module absent '
            'before returning consumers to service; no live replacement.')


class KernelError(PolicyError):
    """The injector does not match the kernel that actually booted."""

    hint = ('Reboot staged deployments first, '
            'then deploy a matching injector. '
            'The injected driver remains unavailable until kernels match.')


class UserspaceError(InjectorError):
    """Neither runtime namespace supplies compatible user-space tools."""

    hint = ('Supply matching user-space tools in the injector or host image, '
            'then retry. User-space selection is automatic.')


class ContractError(InjectorError):
    """The image does not declare a compatible native loader contract."""

    hint = ('Supply an image with a valid version-1 ' + IMAGE_CONTRACT_LABEL
            + ' label matching the enabled vendor module. The image producer '
            'owns the native loader and daemon readiness commands.')


def inspect_image_contract(image, expected_module, vendor):
    """Validate image-owned loader metadata before executing its entrypoint."""
    if not isinstance(image, dict):
        raise ContractError('Invalid image inspection metadata')
    configuration = image.get('Config') or {}
    if not isinstance(configuration, dict):
        raise ContractError('Invalid native image configuration')
    labels = image.get('Labels') or configuration.get('Labels') or {}
    if not isinstance(labels, dict):
        raise ContractError('Invalid image label metadata')
    try:
        contract = json.loads(labels[IMAGE_CONTRACT_LABEL])
    except (KeyError, TypeError, ValueError) as error:
        raise ContractError(
            'Missing or invalid injector image contract') from error
    fields = {'version', 'module', 'module_root', 'readiness',
              'required_modules', 'userspace_check', 'mount_targets'}
    if (not isinstance(contract, dict) or set(contract) - fields
            or type(contract.get('version')) is not int
            or contract['version'] != 1):
        raise ContractError('Unsupported injector contract version or fields')
    try:
        name = module_name(contract.get('module'), normalize=False)
    except PolicyError as error:
        raise ContractError('Invalid image-owned primary module') from error
    if name != expected_module:
        raise ContractError('Injector module ' + name
                            + ' differs from expected vendor module '
                            + expected_module)
    root = contract.get('module_root')
    if (not isinstance(root, str)
            or not re.fullmatch(r'/[a-zA-Z0-9_./+-]*', root)
            or '..' in root.split('/')):
        raise ContractError('Invalid image-owned module root')
    result = {'version': 1, 'module': name, 'module_root': root}
    for field in ('readiness', 'userspace_check'):
        command = contract.get(field, [])
        if (not isinstance(command, list)
                or any(not isinstance(value, str) or not value
                       or any(character in value for character in '\x00\n\r')
                       for value in command)
                or (command and not command[0].startswith('/'))):
            raise ContractError('Invalid image-owned ' + field + ' argv')
        result[field] = command
    if not result['readiness']:
        raise ContractError('Image-owned readiness command is required')
    if vendor != 'nvidia_gpu' and not result['userspace_check']:
        raise ContractError('Non-NVIDIA images require a user-space probe')
    required = contract.get('required_modules', [])
    if not isinstance(required, list):
        raise ContractError('required_modules must be a list')
    try:
        result['required_modules'] = sorted(
            {module_name(value) for value in required})
    except PolicyError as error:
        raise ContractError('Invalid image-owned required modules') from error
    targets = contract.get('mount_targets', [])
    if (not isinstance(targets, list)
            or any(not isinstance(value, str)
                   or not re.fullmatch(r'/[a-zA-Z0-9_./+-]+', value)
                   or '..' in value.split('/') for value in targets)):
        raise ContractError('Invalid image-owned mount targets')
    result['mount_targets'] = targets
    commands = []
    for field in ('Entrypoint', 'Cmd'):
        command = configuration.get(field) or []
        if (not isinstance(command, list)
                or any(not isinstance(value, str) or not value
                       for value in command)):
            raise ContractError('Invalid native image command metadata')
        commands.extend(command)
    if not commands:
        raise ContractError('The image must provide a native command')
    for target in targets:
        if any(command.startswith('/')
               and (command == target
                    or command.startswith(target.rstrip('/') + '/'))
               for command in commands):
            raise ContractError(
                'A mount target would replace the native loader')
    return {'errors': [], 'contract': result}


def image_identity(value):
    identity = value.removeprefix('sha256:') if isinstance(value, str) else ''
    if not re.fullmatch(r'[a-f0-9]{64}', identity):
        raise InjectorError('Cannot establish the resolved injector image ID')
    return 'sha256:' + identity


def boot_id():
    return pathlib.Path('/proc/sys/kernel/random/boot_id').read_text().strip()


def loaded_module(name):
    path = pathlib.Path('/sys/module') / module_name(name)
    if not path.exists():
        return None
    try:
        return (path / 'version').read_text().strip()
    except OSError as error:
        raise InjectorError('Cannot identify loaded module ' + name) from error


def validate_kernel(specification):
    kernel = os.uname().release
    expected = specification.get('injector', {}).get('artifact_vermagic', '')
    tokens = expected.split()
    expected = (tokens[0] if tokens else
                '<empty>' if expected else specification['kernel'])
    if kernel != specification['kernel'] or kernel != expected:
        raise KernelError(
            'Running kernel differs: injector kernel ' + expected
            + ', validated kernel ' + specification['kernel']
            + ', booted kernel ' + kernel)
    return kernel


def validate_loaded_identity(specification):
    injector = specification.get('injector', {})
    if not injector:
        return {}
    name = specification['injector_module']
    previous = None
    state_file = pathlib.Path(injector['state_file'])
    policy_file = injector.get('policy_file')
    try:
        previous = json.loads(state_file.read_text())
        previous_module = module_name(previous['module'])
        current = image_identity(previous.get('image_id'))
    except FileNotFoundError:
        previous_module, current = name, 'unknown'
        if policy_file:
            try:
                previous_policy = json.loads(pathlib.Path(
                    policy_file).read_text())
                previous_module = module_name(
                    previous_policy['injector_module'])
            except FileNotFoundError:
                pass
            except (OSError, ValueError, KeyError, TypeError) as error:
                raise InjectorError(
                    'Previous injector module policy is unknown') from error
    except (OSError, ValueError, KeyError, AttributeError, TypeError) as error:
        raise InjectorError(
            'Previous injector identity is unknown or invalid') from error
    previous_version = loaded_module(previous_module)
    requested = image_identity(injector['image'])
    if previous_module != name and previous_version is not None:
        raise InjectorError(
            'Previously injected module ' + previous_module
            + ' is already loaded (version ' + previous_version
            + ', recorded image ' + current + '); requested module ' + name
            + ', requested image ' + requested)
    version = (previous_version if previous_module == name else
               loaded_module(name))
    if version is None:
        return {'loaded': False}
    valid = bool(previous) and (
        previous.get('boot_id') == boot_id()
        and previous.get('kernel') == specification['kernel']
        and previous.get('module') == name
        and previous.get('unit_name') == injector['unit_name']
        and previous.get('version') == version)
    if (not valid or current != requested
            or version != injector['module_version']):
        raise InjectorError(
            name + ' is already loaded (version ' + version
            + ', recorded image ' + current + '); requested image ' + requested
            + '. A matching successful-start identity for this boot'
              ' is required')
    return {'loaded': True, 'identity': previous}


def userspace_prefix(injector, source):
    """Return the command namespace for an observed user-space source."""
    if source == 'container':
        return ['podman', 'exec', injector['unit_name']]
    if source == 'host':
        return []
    raise UserspaceError('Unknown user-space source')


def select_userspace(specification, version, require_runtime_tools=False):
    """Select the first complete, compatible container or host candidate."""
    injector = specification['injector']
    failures = []
    for source in ('container', 'host'):
        prefix = userspace_prefix(injector, source)
        try:
            if injector['vendor'] == 'nvidia_gpu':
                executable = ('/usr/bin/nvidia-smi'
                              if require_runtime_tools else
                              'nvidia-smi')
                versions = run_command(prefix + [
                    executable, '--query-gpu=driver_version',
                    '--format=csv,noheader']).splitlines()
                if not versions or any(value.strip() != version
                                       for value in versions):
                    raise UserspaceError(
                        'NVIDIA user space does not match loaded module '
                        + version)
                if require_runtime_tools:
                    for tool in ('/usr/bin/nvidia-smi',
                                 '/usr/lib/nvidia/sriov-manage'):
                        run_command(prefix + ['/usr/bin/test', '-x', tool])
            elif not injector['userspace_check']:
                raise UserspaceError(
                    'A vendor user-space healthcheck is required')
            if injector['userspace_check']:
                run_command(prefix + injector['userspace_check'])
        except PolicyError as error:
            failures.append(source + ': ' + str(error))
            continue
        return source
    raise UserspaceError('No compatible user space; ' + '; '.join(failures))


def ready_identity(specification, require_runtime_tools=False):
    """Check the live module, container and user space without host modinfo."""
    kernel = validate_kernel(specification)
    injector = specification['injector']
    name = specification['injector_module']
    version = loaded_module(name)
    if version != injector['module_version']:
        raise InjectorError(
            'Ready injector requires ' + name + ' version '
            + injector['module_version'] + '; loaded version is '
            + (version if version is not None else 'absent'))
    try:
        container = json.loads(run_command([
            'podman', 'container', 'inspect', injector['unit_name']]))[0]
        running_image = container['Image']
        running = container['State']['Running']
    except (PolicyError, ValueError, KeyError, IndexError, TypeError) as error:
        raise InjectorError(
            'Cannot inspect the running injector for readiness') from error
    requested = image_identity(injector['image'])
    if image_identity(running_image) != requested:
        raise InjectorError('Running container differs from validated image')
    if not running:
        raise InjectorError('Injector exited before readiness was recorded')
    try:
        run_command(['podman', 'exec', injector['unit_name']]
                    + injector['readiness'])
    except PolicyError as error:
        raise InjectorError('Image-owned daemon readiness failed') from error
    source = select_userspace(specification, version, require_runtime_tools)
    if loaded_module(name) != version:
        raise InjectorError('Loaded driver changed during readiness checks')
    return {
        'boot_id': boot_id(), 'kernel': kernel, 'module': name,
        'version': version, 'image_id': requested,
        'unit_name': injector['unit_name'],
        'userspace_source': source,
    }


def check_ready(specification, require_runtime_tools=False):
    """Verify only the owned injector before role-owned runtime operations."""
    validate_kernel(specification)
    loaded = validate_loaded_identity(specification)
    if not loaded.get('loaded'):
        raise InjectorError('Injector requires a successfully loaded driver')
    try:
        run_command(['systemctl', 'is-active', '--quiet',
                     'edpm_' + specification['injector']['unit_name']
                     + '.service'])
    except PolicyError as error:
        raise InjectorError(
            'Injector service has not completed startup') from error
    identity = ready_identity(specification, require_runtime_tools)
    if any(loaded['identity'].get(key) != identity[key]
           for key in DRIVER_IDENTITY_FIELDS):
        raise InjectorError(
            'Injector identity changed during readiness checks')
    return {'errors': [], 'loaded_identity': identity}


def exec_tool(specification, arguments):
    """Run a supported runtime tool in the freshly validated namespace."""
    if not arguments or arguments[0] not in RUNTIME_TOOLS:
        raise UserspaceError('Select a supported NVIDIA runtime tool')
    if arguments[0] == 'nvidia-smi' and specification.get('manage_mig'):
        arguments = ['/usr/bin/nvidia-smi', *arguments[1:]]
    identity = check_ready(
        specification, require_runtime_tools=bool(
            specification.get('manage_mig')))['loaded_identity']
    command = userspace_prefix(specification['injector'],
                               identity['userspace_source']) + arguments
    os.execvp(command[0], command)


def record_ready(specification):
    """Publish identity only after successful live readiness validation."""
    identity = ready_identity(specification)
    destination = pathlib.Path(specification['injector']['state_file'])
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
                mode='w', dir=destination.parent,
                prefix='.injector-loaded-', delete=False) as output:
            temporary = pathlib.Path(output.name)
            json.dump(identity, output, sort_keys=True)
            output.write('\n')
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return {'errors': [], 'loaded_identity': identity}


def module_name(value, normalize=True):
    if not isinstance(value, str):
        raise PolicyError('Module names must be strings')
    name = value.replace('-', '_') if normalize else value
    if not MODULE_NAME.fullmatch(name):
        raise PolicyError('Use canonical module names in module policy')
    return name


def command_policy(command_line):
    result = {argument: [] for argument in BLACKLIST_ARGS}
    hard_policy = None
    for token in shlex.split(command_line):
        if token == '--':
            break
        argument, separator, value = token.partition('=')
        if argument not in BLACKLIST_ARGS:
            continue
        if not separator:
            raise PolicyError('Missing value for ' + argument)
        modules = [module_name(name, argument != 'module_blacklist')
                   for name in value.split(',') if name]
        if argument == 'module_blacklist':
            if hard_policy is not None and hard_policy != set(modules):
                raise PolicyError(
                    'Conflicting repeated module_blacklist arguments')
            hard_policy = set(modules)
        result[argument] = sorted(set(result[argument] + modules))
    return result


def modprobe_policy(configuration):
    result = {}
    for line in configuration.splitlines():
        directive = line.split(None, 1)
        if not directive or directive[0] not in ('blacklist', 'install'):
            continue
        fields = shlex.split(line, comments=True)
        if len(fields) < 2:
            continue
        name = module_name(fields[1])
        entries = result.setdefault(name, [])
        if fields[0] == 'blacklist':
            entries.append('blacklist')
        elif (len(fields) == 3 and fields[2] in
              ('false', 'true', '/bin/false', '/bin/true',
               '/usr/bin/false', '/usr/bin/true')):
            entries.append('disabling install override')
        else:
            entries.append('unverified install override')
    return result


def policy_vendor(specification):
    injector_vendor = specification.get('injector', {}).get('vendor', '')
    scope = specification.get('policy_vendor', injector_vendor)
    if not isinstance(scope, str):
        raise PolicyError('Policy vendor must be a string')
    if injector_vendor and scope != injector_vendor:
        raise PolicyError('Policy scope differs from the injector vendor')
    return scope


def declared_policy(specification):
    desired = {}
    required = set()
    selected_modules = set()
    scope = policy_vendor(specification)
    for vendor in specification['vendors']:
        name = module_name(vendor['module'])
        denylist = vendor['denylist_modules']
        if not isinstance(denylist, list):
            raise PolicyError('denylist_modules must be a list')
        denied = {module_name(entry) for entry in denylist}
        desired[vendor['name']] = sorted(denied)
        if scope and vendor['name'] != scope:
            continue
        selected_modules.add(name)
        if vendor['name'] == 'nvidia_gpu' and 'nouveau' not in denied:
            raise PolicyError('NVIDIA denylist_modules must include nouveau')
        if name not in denied:
            required.add(name)
    if scope and scope not in desired:
        raise PolicyError('Unknown policy vendor ' + scope)
    injected = specification.get('injector_modules', [])
    if not isinstance(injected, list):
        raise PolicyError('injector_modules must be a list')
    required.update(module_name(name) for name in injected
                    if not scope or module_name(name) in selected_modules)
    if specification.get('injector_module'):
        required.add(module_name(specification['injector_module']))
        required.update(module_name(name) for name in
                        specification.get('injector', {}).get(
                            'required_modules', []))
    if (specification.get('manage_mig')
            and (not scope or scope == 'nvidia_gpu')):
        required.add('nvidia')
    return desired, required


def evaluate(specification, command_line, host_configuration,
             early_covered=(), injector_configuration='', dependencies=(),
             injector_required=None):
    arguments = command_policy(command_line)
    host = modprobe_policy(host_configuration)
    injector = modprobe_policy(injector_configuration)
    desired, required = declared_policy(specification)
    required.update(module_name(name) for name in dependencies)
    denied = {name for modules in desired.values() for name in modules}
    scope = policy_vendor(specification)
    own_denied = set(desired[scope]) if scope else denied
    errors = []
    evidence = {}
    for name in sorted(own_denied | required):
        container_entries = (injector.get(name, [])
                             if injector_required is None
                             or name in injector_required else [])
        sources = [argument for argument in BLACKLIST_ARGS
                   if name in arguments[argument]]
        sources += ['host modprobe: ' + entry for entry in host.get(name, [])]
        sources += ['injector modprobe: ' + entry
                    for entry in container_entries]
        if name in early_covered:
            sources.append('initramfs policy or module absent')
        evidence[name] = sources
        hard_blocked = name in arguments['module_blacklist']
        autoload_blocked = (
            name in arguments['modprobe.blacklist']
            or 'blacklist' in host.get(name, [])
            or 'disabling install override' in host.get(name, []))
        if name in denied:
            if name in required:
                errors.append(name + ': denylist_modules conflicts with '
                              'a required driver, dependency or feature')
            if not (hard_blocked or autoload_blocked):
                errors.append(name + ': missing running-host denylist policy')
            if (specification.get('initramfs') and not hard_blocked
                    and name not in arguments['rd.driver.blacklist']
                    and name not in early_covered):
                errors.append(name + ': missing initramfs denylist policy')
        elif (hard_blocked or autoload_blocked or host.get(name)
              or container_entries
              or (specification.get('require_early')
                  and name in arguments['rd.driver.blacklist'])):
            errors.append(name + ': unexpected policy: ' + ', '.join(sources))
    return {'errors': errors,
            'desired': {scope: desired[scope]} if scope else desired,
            'policy_vendor': scope, 'arguments': arguments,
            'required_modules': sorted(required), 'sources': evidence}


def run_command(arguments):
    try:
        process = subprocess.run(arguments, capture_output=True, text=True,
                                 timeout=60, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise PolicyError('Cannot run ' + arguments[0]) from error
    if process.returncode:
        raise PolicyError(arguments[0] + ' inspection failed (rc='
                          + str(process.returncode) + ')')
    return process.stdout


def early_policy(image, modules):
    if not modules:
        return set()
    paths = [line.split()[-1].lstrip('./')
             for line in run_command(['lsinitrd', image]).splitlines()
             if line.split()]
    present = set()
    configuration = []
    for path in paths:
        match = re.search(r'/([^/]+)\.ko(?:\.(?:xz|gz|zst))?$', path)
        if match:
            present.add(module_name(match.group(1)))
        if re.fullmatch(r'(?:etc|usr/lib|lib)/modprobe\.d/[^/]+\.conf', path):
            configuration.append(run_command(['lsinitrd', '-f', path, image]))
    policy = modprobe_policy('\n'.join(configuration))
    return {name for name in modules if name not in present
            or 'blacklist' in policy.get(name, [])
            or 'disabling install override' in policy.get(name, [])}


def container_command(injector, executable):
    arguments = ['podman', 'run', '--rm', '--pull=never',
                 '--network=none', '--read-only',
                 '--cap-drop=all', '--security-opt=no-new-privileges',
                 '--entrypoint=' + executable]
    for volume in injector.get('volumes', []):
        arguments += ['--volume', volume]
    return arguments + [injector['image']]


def dependency_modules(specification, required):
    injector = specification.get('injector', {})
    pending = ([specification['injector_module'],
                *injector.get('required_modules', [])]
               if injector else list(required))
    found = set()
    while pending:
        name = pending.pop()
        if name in found:
            continue
        found.add(name)
        if injector:
            command = container_command(injector, 'modinfo')
            command += ['-b', injector['module_root']]
        else:
            command = ['modinfo']
        command += ['-k', specification['kernel'], '-F', 'depends', name]
        try:
            dependencies = run_command(command)
        except PolicyError as error:
            if not injector or name == specification.get('injector_module'):
                raise PolicyError(
                    'Cannot inspect dependencies of ' + name) from error
            dependencies = run_command([
                'modinfo', '-k', specification['kernel'],
                '-F', 'depends', name])
        pending.extend(module_name(entry.strip())
                       for entry in dependencies.strip().split(',') if entry)
    return found


def inspect_policy(specification):
    kernel = validate_kernel(specification)
    loaded = validate_loaded_identity(specification)
    command_line = pathlib.Path('/proc/cmdline').read_text()
    host_configuration = run_command(['modprobe', '--showconfig'])
    arguments = command_policy(command_line)
    desired, required = declared_policy(specification)
    denied = {name for modules in desired.values() for name in modules}
    scope = policy_vendor(specification)
    own_denied = set(desired[scope]) if scope else denied
    early_needed = own_denied - set(arguments['module_blacklist']) - set(
        arguments['rd.driver.blacklist'])
    early_covered = (early_policy(specification['initramfs'], early_needed)
                     if specification.get('initramfs') else set())
    report = evaluate(specification, command_line, host_configuration,
                      early_covered)
    if not report['errors'] and specification.get('inspect_artifacts'):
        injector = specification.get('injector', {})
        configuration = (run_command(container_command(injector, 'modprobe')
                                     + ['--showconfig']) if injector else '')
        dependencies = dependency_modules(specification, required)
        report = evaluate(specification, command_line, host_configuration,
                          early_covered, configuration, dependencies,
                          injector_required=dependencies if injector else None)
    report['kernel'] = kernel
    report['loaded_module'] = loaded
    report['injector_image'] = specification.get('injector', {}).get(
        'image', '')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument('--spec-json')
    source.add_argument('--spec-file')
    source.add_argument('--image-json')
    parser.add_argument('--module')
    parser.add_argument('--vendor')
    action = parser.add_mutually_exclusive_group()
    action.add_argument('--record-ready', action='store_true')
    action.add_argument('--check-ready', action='store_true')
    action.add_argument('--exec-tool', nargs=argparse.REMAINDER)
    options = parser.parse_args()
    try:
        if options.image_json is not None:
            report = inspect_image_contract(json.loads(options.image_json),
                                            options.module, options.vendor)
            print(json.dumps(report, sort_keys=True))
            return False
        specification = json.loads(
            options.spec_json if options.spec_json is not None else
            pathlib.Path(options.spec_file).read_text())
        if options.exec_tool is not None:
            return exec_tool(specification, options.exec_tool)
        if options.record_ready:
            report = record_ready(specification)
        elif options.check_ready:
            report = check_ready(specification)
        else:
            report = inspect_policy(specification)
    except (OSError, ValueError, KeyError, TypeError) as error:
        report = {'errors': [str(error)], 'hint': getattr(error, 'hint', HINT)}
    if report['errors']:
        report.setdefault('hint', HINT)
    print(json.dumps(report, sort_keys=True))
    return bool(report['errors'])


if __name__ == '__main__':
    raise SystemExit(main())
