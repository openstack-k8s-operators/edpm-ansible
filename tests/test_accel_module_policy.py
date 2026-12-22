"""Exercise booted module policy without loading modules or starting units."""

import copy
import importlib.util
import json
import pathlib
import subprocess
import sys
import tempfile
import types
import unittest
from unittest import mock


ROOT = pathlib.Path(__file__).resolve().parents[1]
MODULE = (ROOT / 'roles' / 'edpm_accel_drivers' / 'files'
          / 'module_policy.py')
module_spec = importlib.util.spec_from_file_location('module_policy', MODULE)
module_policy = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(module_policy)


class AcceleratorModulePolicyTest(unittest.TestCase):
    def setUp(self):
        absent = mock.patch.object(module_policy, 'loaded_module',
                                   return_value=None)
        absent.start()
        self.addCleanup(absent.stop)
        identity = mock.patch.object(module_policy, 'validate_loaded_identity',
                                     autospec=True,
                                     return_value={'loaded': False})
        identity.start()
        self.addCleanup(identity.stop)
        self.specification = {
            'vendors': [{'name': 'nvidia_gpu', 'module': 'nvidia',
                         'denylist_modules': ['nouveau']}],
            'kernel': 'test-kernel',
            'initramfs': '/image/initramfs.img',
        }

    def evaluate(self, command_line='module_blacklist=nouveau',
                 host_configuration='', **kwargs):
        return module_policy.evaluate(self.specification, command_line,
                                      host_configuration, **kwargs)

    def test_kernel_only_blacklist_needs_no_files(self):
        self.assertEqual([], self.evaluate()['errors'])

    def test_image_declared_companion_modules_join_required_policy(self):
        self.specification['injector_module'] = 'nvidia'
        self.specification['injector'] = {
            'required_modules': ['nvidia_nvswitch']}
        report = self.evaluate('module_blacklist=nouveau,nvidia_nvswitch')
        self.assertIn('nvidia_nvswitch', report['required_modules'])
        self.assertTrue(any('nvidia_nvswitch: unexpected policy' in error
                            for error in report['errors']))

    def test_paired_autoload_arguments_need_no_files(self):
        report = self.evaluate('modprobe.blacklist=nouveau '
                               'rd.driver.blacklist=nouveau')
        self.assertEqual([], report['errors'])

    def test_initramfs_only_blacklist_is_insufficient(self):
        report = self.evaluate('rd.driver.blacklist=nouveau')
        self.assertIn('missing running-host', report['errors'][0])

    def test_host_only_blacklist_is_insufficient_for_early_boot(self):
        report = self.evaluate('', 'blacklist nouveau')
        self.assertIn('missing initramfs', report['errors'][0])

    def test_existing_files_are_accepted_with_early_evidence(self):
        report = self.evaluate('', 'blacklist nouveau',
                               early_covered={'nouveau'})
        self.assertEqual([], report['errors'])

    def test_static_nvidia_passthrough_accepts_self_denylist(self):
        self.specification['vendors'][0]['denylist_modules'].append('nvidia')
        report = self.evaluate('module_blacklist=nouveau,nvidia')
        self.assertEqual([], report['errors'])
        self.assertEqual([], report['required_modules'])

    def test_expected_blacklist_without_trailing_newline(self):
        self.specification['vendors'][0]['denylist_modules'].append('nvidia')
        for configuration in ('blacklist nvidia', 'install nvidia /bin/false'):
            with self.subTest(configuration=configuration):
                report = self.evaluate(
                    'module_blacklist=nouveau rd.driver.blacklist=nvidia',
                    configuration)
                self.assertEqual([], report['errors'])

    def test_unexpected_blacklist_without_trailing_newline(self):
        for configuration in ('blacklist nvidia', 'install nvidia /bin/false'):
            with self.subTest(configuration=configuration):
                report = self.evaluate(host_configuration=configuration)
                self.assertIn('nvidia: unexpected policy', report['errors'][0])

    def test_amd_default_self_denylist(self):
        self.specification['vendors'] = [
            {'name': 'amd_gpu', 'module': 'amdgpu',
             'denylist_modules': ['amdgpu']}]
        self.assertEqual([], self.evaluate(
            'module_blacklist=amdgpu')['errors'])

    def test_all_declared_entries_are_checked(self):
        self.specification['vendors'][0]['denylist_modules'].append('other')
        self.assertIn('other: missing', self.evaluate()['errors'][0])

    def test_missing_nouveau_declaration_fails(self):
        self.specification['vendors'][0]['denylist_modules'] = []
        with self.assertRaisesRegex(module_policy.PolicyError, 'nouveau'):
            self.evaluate()

    def test_injector_cannot_bypass_declared_soft_blacklist(self):
        self.specification['injector_module'] = 'nvidia'
        self.specification['vendors'][0]['denylist_modules'].append('nvidia')
        report = self.evaluate('module_blacklist=nouveau '
                               'rd.driver.blacklist=nvidia '
                               'modprobe.blacklist=nvidia')
        self.assertIn('denylist_modules conflicts', report['errors'][0])

    def test_mig_cannot_use_a_denylisted_driver(self):
        self.specification['manage_mig'] = True
        self.specification['vendors'][0]['denylist_modules'].append('nvidia')
        report = self.evaluate('module_blacklist=nouveau,nvidia')
        self.assertIn('denylist_modules conflicts', report['errors'][0])

    def test_cross_vendor_policy_conflict(self):
        self.specification['vendors'].append(
            {'name': 'amd_gpu', 'module': 'amdgpu',
             'denylist_modules': ['nvidia']})
        report = self.evaluate('module_blacklist=nouveau,nvidia')
        self.assertIn('denylist_modules conflicts', report['errors'][0])

    def test_all_injected_primaries_remain_required_across_vendors(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu',
            'denylist_modules': ['amdgpu']})
        self.specification['injector_modules'] = ['nvidia', 'amdgpu']
        report = self.evaluate('module_blacklist=nouveau,amdgpu')
        self.assertIn('amdgpu', report['required_modules'])
        self.assertTrue(any('amdgpu: denylist_modules conflicts' in error
                            for error in report['errors']))
        self.specification['vendors'][1]['denylist_modules'] = []
        self.assertEqual([], self.evaluate()['errors'])

    def test_injected_primary_list_must_not_be_a_string(self):
        self.specification['injector_modules'] = 'nvidia,amdgpu'
        with self.assertRaisesRegex(module_policy.PolicyError,
                                    'must be a list'):
            self.evaluate()

    def test_companion_conflicts_with_another_vendor_denylist(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu',
            'denylist_modules': ['nvidia_nvswitch']})
        self.specification['injector_module'] = 'nvidia'
        self.specification['injector_modules'] = ['nvidia', 'amdgpu']
        self.specification['injector'] = {
            'required_modules': ['nvidia_nvswitch']}
        report = self.evaluate('module_blacklist=nouveau,nvidia_nvswitch')
        self.assertTrue(any('nvidia_nvswitch: denylist_modules conflicts'
                            in error for error in report['errors']))

    def test_container_policy_is_scoped_but_host_policy_is_shared(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu', 'denylist_modules': []})
        self.specification['injector_modules'] = ['nvidia', 'amdgpu']
        report = self.evaluate(injector_configuration='blacklist amdgpu',
                               injector_required={'nvidia'})
        self.assertEqual([], report['errors'])
        report = self.evaluate(host_configuration='blacklist amdgpu',
                               injector_required={'nvidia'})
        self.assertIn('amdgpu: unexpected policy', report['errors'][0])

    def test_nvidia_policy_ignores_unrelated_amd_suppression(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu',
            'denylist_modules': ['amdgpu']})
        self.specification['injector_modules'] = ['nvidia', 'amdgpu']
        self.specification['policy_vendor'] = 'nvidia_gpu'
        report = self.evaluate('module_blacklist=nouveau,amdgpu')
        self.assertEqual([], report['errors'])
        self.assertEqual(['nvidia'], report['required_modules'])
        self.assertEqual({'nvidia_gpu': ['nouveau']}, report['desired'])
        self.assertNotIn('amdgpu', report['sources'])
        self.specification['policy_vendor'] = 'amd_gpu'
        self.assertTrue(self.evaluate(
            'module_blacklist=nouveau,amdgpu')['errors'])

    def test_amd_policy_ignores_unrelated_nvidia_suppression(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu', 'denylist_modules': []})
        self.specification['injector_modules'] = ['nvidia', 'amdgpu']
        self.specification['policy_vendor'] = 'amd_gpu'
        report = self.evaluate('module_blacklist=nouveau,nvidia')
        self.assertEqual([], report['errors'])
        self.assertEqual(['amdgpu'], report['required_modules'])
        self.assertNotIn('nvidia', report['sources'])

    def test_scoped_policy_retains_cross_vendor_dependency_conflicts(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu',
            'denylist_modules': ['nvidia_nvswitch']})
        self.specification['policy_vendor'] = 'nvidia_gpu'
        report = self.evaluate(
            'module_blacklist=nouveau,nvidia_nvswitch',
            dependencies={'nvidia_nvswitch'})
        self.assertTrue(any('nvidia_nvswitch: denylist_modules conflicts'
                            in error for error in report['errors']))

    def test_shared_required_dependency_can_fail_both_scopes(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu', 'denylist_modules': []})
        for vendor in ('nvidia_gpu', 'amd_gpu'):
            self.specification['policy_vendor'] = vendor
            report = self.evaluate('module_blacklist=nouveau,drm',
                                   dependencies={'drm'})
            self.assertIn('drm: unexpected policy', report['errors'][0])

    def test_startup_inspection_requires_only_the_current_injector(self):
        self.specification['vendors'].append({
            'name': 'amd_gpu', 'module': 'amdgpu',
            'denylist_modules': ['amdgpu']})
        self.specification.update({
            'injector_modules': ['nvidia', 'amdgpu'],
            'injector_module': 'nvidia', 'inspect_artifacts': True,
            'injector': {'vendor': 'nvidia_gpu', 'image': 'sha256:test',
                         'module_root': '/opt'}})
        with mock.patch.object(module_policy.os, 'uname',
                               return_value=types.SimpleNamespace(
                                   release='test-kernel')):
            with mock.patch.object(
                    module_policy.pathlib.Path, 'read_text',
                    return_value='module_blacklist=nouveau,amdgpu'):
                with mock.patch.object(module_policy, 'run_command',
                                       return_value='') as command:
                    report = module_policy.inspect_policy(self.specification)
        self.assertEqual([], report['errors'])
        self.assertEqual('nvidia_gpu', report['policy_vendor'])
        self.assertEqual(['nvidia'], report['required_modules'])
        for invocation in command.call_args_list:
            self.assertNotIn('amdgpu', invocation.args[0])

    def test_scope_cannot_disagree_with_injector_identity(self):
        self.specification['policy_vendor'] = 'amd_gpu'
        self.specification['injector'] = {'vendor': 'nvidia_gpu'}
        with self.assertRaisesRegex(module_policy.PolicyError,
                                    'scope differs'):
            self.evaluate()

    def test_dependencies_use_only_the_current_injector_tree(self):
        for name, root in (('nvidia', '/opt/nvidia'), ('amdgpu', '/opt/amd')):
            with self.subTest(module=name):
                specification = self.specification | {
                    'injector_modules': ['nvidia', 'amdgpu'],
                    'injector_module': name,
                    'injector': {'image': name, 'module_root': root},
                }
                with mock.patch.object(module_policy, 'run_command',
                                       side_effect=['drm', '']) as command:
                    dependencies = module_policy.dependency_modules(
                        specification, {'nvidia', 'amdgpu'})
                self.assertEqual({name, 'drm'}, dependencies)
                for invocation in command.call_args_list:
                    arguments = invocation.args[0]
                    self.assertEqual(root,
                                     arguments[arguments.index('-b') + 1])
                    self.assertIn(arguments[-1], {name, 'drm'})

    def test_injector_dependencies_are_checked(self):
        report = self.evaluate('module_blacklist=nouveau,drm',
                               dependencies={'drm'})
        self.assertIn('drm: unexpected policy: module_blacklist',
                      report['errors'][0])

    def test_injector_configuration_is_checked_independently(self):
        report = self.evaluate(
            injector_configuration='install nvidia /usr/bin/false')
        self.assertIn('injector modprobe: disabling install override',
                      report['errors'][0])

    def test_arbitrary_install_override_is_not_proven_suppression(self):
        self.specification['vendors'][0]['denylist_modules'].append('nvidia')
        report = self.evaluate(
            host_configuration='install nvidia /usr/local/bin/load-driver')
        self.assertIn('missing running-host', report['errors'][0])
        self.assertIn('host modprobe: unverified install override',
                      report['sources']['nvidia'])

    def test_unknown_override_for_required_module_fails_closed(self):
        report = self.evaluate(
            host_configuration='install nvidia /usr/local/bin/load-driver')
        self.assertIn('unverified install override', report['errors'][0])

    def test_unrelated_modprobe_options_are_not_interpreted(self):
        report = self.evaluate(host_configuration='options other value="')
        self.assertEqual([], report['errors'])

    def test_early_only_policy_does_not_prohibit_late_injection(self):
        report = self.evaluate('module_blacklist=nouveau '
                               'rd.driver.blacklist=nvidia')
        self.assertEqual([], report['errors'])
        self.specification['require_early'] = True
        report = self.evaluate('module_blacklist=nouveau '
                               'rd.driver.blacklist=nvidia')
        self.assertIn('rd.driver.blacklist', report['errors'][0])

    def test_exact_tokens_and_filtered_report(self):
        report = self.evaluate('secret=redacted module_blacklist=nouveau '
                               'modprobe.blacklist=nvidia_drm '
                               'other.modprobe.blacklist=nvidia')
        self.assertEqual([], report['errors'])
        self.assertNotIn('redacted', json.dumps(report))

    def test_quoted_lists_and_canonical_names(self):
        parsed = module_policy.command_policy(
            'modprobe.blacklist="nvidia-drm,nouveau"')
        self.assertEqual(['nouveau', 'nvidia_drm'],
                         parsed['modprobe.blacklist'])
        with self.assertRaises(module_policy.PolicyError):
            module_policy.command_policy('module_blacklist=nvidia-drm')

    def test_conflicting_repeated_hard_arguments_fail(self):
        for command_line in (
                'module_blacklist=nvidia module_blacklist=',
                'module_blacklist= module_blacklist=nvidia',
                'module_blacklist=nvidia module_blacklist=nouveau'):
            with self.subTest(command_line=command_line):
                with self.assertRaisesRegex(module_policy.PolicyError,
                                            'repeated'):
                    module_policy.command_policy(command_line)

    def test_repeated_kmod_blacklists_accumulate(self):
        parsed = module_policy.command_policy(
            'modprobe.blacklist=nvidia modprobe.blacklist=nouveau')
        self.assertEqual(['nouveau', 'nvidia'], parsed['modprobe.blacklist'])

    def test_arguments_after_kernel_separator_are_not_policy(self):
        parsed = module_policy.command_policy('-- module_blacklist=nvidia')
        self.assertEqual([], parsed['module_blacklist'])

    def test_invalid_denylist_values_are_rejected(self):
        for denylist in ('nouveau', ['nouveau', 'nvidia;false'], [None]):
            with self.subTest(denylist=denylist):
                self.specification['vendors'][0]['denylist_modules'] = denylist
                with self.assertRaises(module_policy.PolicyError):
                    self.evaluate()

    def test_initramfs_module_absence_is_early_evidence(self):
        with mock.patch.object(module_policy, 'run_command',
                               return_value='usr/lib/modules/kernel/other.ko'):
            self.assertEqual({'nouveau'}, module_policy.early_policy(
                '/image/initramfs.img', {'nouveau'}))

    def test_present_initramfs_module_needs_embedded_policy(self):
        listing = ('usr/lib/modules/kernel/nouveau.ko.xz\n'
                   'etc/modprobe.d/blacklist.conf')
        with mock.patch.object(module_policy, 'run_command', side_effect=[
                listing, 'blacklist nouveau']):
            self.assertEqual({'nouveau'}, module_policy.early_policy(
                '/image/initramfs.img', {'nouveau'}))
        with mock.patch.object(module_policy, 'run_command',
                               return_value=listing.splitlines()[0]):
            self.assertEqual(set(), module_policy.early_policy(
                '/image/initramfs.img', {'nouveau'}))

    def test_dependency_closure_terminates_on_cycles(self):
        def dependencies(arguments):
            return {'nvidia': 'drm', 'drm': 'drm,nvidia'}[arguments[-1]]

        with mock.patch.object(module_policy, 'run_command',
                               side_effect=dependencies):
            self.assertEqual({'nvidia', 'drm'},
                             module_policy.dependency_modules(
                                 self.specification, {'nvidia'}))

    def test_container_inspection_is_unprivileged_and_readonly(self):
        command = module_policy.container_command(
            {'image': 'sha256:test', 'volumes': ['/source:/config:ro']},
            'modprobe')
        self.assertIn('--cap-drop=all', command)
        self.assertIn('--read-only', command)
        self.assertIn('--pull=never', command)
        self.assertIn('--entrypoint=modprobe', command)
        self.assertIn('/source:/config:ro', command)
        self.assertNotIn('--privileged', command)

    def test_startup_rechecks_policy_with_unchanged_kernel_and_image(self):
        specification = copy.deepcopy(self.specification)
        specification.update({
            'injector_module': 'nvidia', 'inspect_artifacts': True,
            'injector': {'image': 'sha256:unchanged', 'module_root': '/opt'}})
        with mock.patch.object(module_policy.os, 'uname',
                               return_value=types.SimpleNamespace(
                                   release='test-kernel')):
            with mock.patch.object(module_policy.pathlib.Path, 'read_text',
                                   return_value='module_blacklist=nouveau'):
                with mock.patch.object(module_policy, 'run_command',
                                       return_value=''):
                    self.assertEqual([], module_policy.inspect_policy(
                        specification)['errors'])
            with mock.patch.object(
                    module_policy.pathlib.Path, 'read_text',
                    return_value='module_blacklist=nouveau,nvidia'):
                with mock.patch.object(module_policy, 'run_command',
                                       return_value='') as command:
                    report = module_policy.inspect_policy(specification)
                    self.assertIn('nvidia: unexpected policy',
                                  report['errors'][0])
                    self.assertEqual('sha256:unchanged',
                                     report['injector_image'])
                    command.assert_called_once_with(
                        ['modprobe', '--showconfig'])

    def test_cli_reads_saved_policy_and_rejects_a_changed_kernel(self):
        specification = copy.deepcopy(self.specification)
        specification['kernel'] = 'deliberately-mismatched-kernel'
        specification['initramfs'] = ''
        with tempfile.TemporaryDirectory() as directory:
            policy_file = pathlib.Path(directory) / 'policy.json'
            policy_file.write_text(json.dumps(specification))
            process = subprocess.run(
                [sys.executable, '-B', str(MODULE),
                 '--spec-file', str(policy_file)],
                capture_output=True, text=True, check=False)
        report = json.loads(process.stdout)
        self.assertEqual(1, process.returncode, report)
        self.assertIn('Running kernel differs', report['errors'][0])

    def test_policy_failure_never_runs_the_native_loader(self):
        specification = copy.deepcopy(self.specification)
        specification['inspect_artifacts'] = True
        specification['injector_module'] = 'nvidia'
        specification['injector'] = {
            'image': 'sha256:test', 'module_root': '/opt'}
        responses = ['', 'install nvidia /bin/false', '']
        with mock.patch.object(module_policy.os, 'uname',
                               return_value=types.SimpleNamespace(
                                   release='test-kernel')):
            with mock.patch.object(module_policy.pathlib.Path, 'read_text',
                                   return_value='module_blacklist=nouveau'):
                with mock.patch.object(module_policy, 'run_command',
                                       side_effect=responses) as command:
                    report = module_policy.inspect_policy(specification)
        self.assertIn('injector modprobe', report['errors'][0])
        for invocation in command.call_args_list[1:]:
            arguments = invocation.args[0]
            self.assertNotIn('--privileged', arguments)
            self.assertTrue(any(argument.startswith('--entrypoint=')
                                for argument in arguments))


class ImageContractTest(unittest.TestCase):
    def setUp(self):
        self.contract = {
            'version': 1, 'module': 'nvidia', 'module_root': '/opt',
            'readiness': ['/usr/bin/driver-ready'],
        }

    def inspect(self, vendor='nvidia_gpu', expected='nvidia'):
        return module_policy.inspect_image_contract({
            'Config': {'Entrypoint': ['/usr/bin/driver-loader'], 'Cmd': [],
                       'Labels': {module_policy.IMAGE_CONTRACT_LABEL:
                                  json.dumps(self.contract)}}},
            expected, vendor)['contract']

    def test_contract_owns_loader_metadata_and_readiness(self):
        result = self.inspect()
        self.assertEqual('/opt', result['module_root'])
        self.assertEqual(['/usr/bin/driver-ready'], result['readiness'])
        self.assertEqual([], result['userspace_check'])

    def test_missing_contract_is_rejected(self):
        with self.assertRaises(module_policy.ContractError):
            module_policy.inspect_image_contract({}, 'nvidia', 'nvidia_gpu')

    def test_malformed_inspection_objects_fail_closed(self):
        for image in ([], {'Config': []}, {'Config': ['invalid']},
                      {'Labels': ['invalid']}):
            with self.subTest(image=image):
                with self.assertRaises(module_policy.ContractError):
                    module_policy.inspect_image_contract(
                        image, 'nvidia', 'nvidia_gpu')

    def test_module_mismatch_is_rejected_before_loading(self):
        with self.assertRaisesRegex(module_policy.ContractError, 'differs'):
            self.inspect(expected='amdgpu')

    def test_unknown_versions_and_fields_are_rejected(self):
        for change in ({'version': 2}, {'version': True},
                       {'unexpected': True}):
            with self.subTest(change=change):
                original = self.contract.copy()
                self.contract.update(change)
                with self.assertRaises(module_policy.ContractError):
                    self.inspect()
                self.contract = original

    def test_image_readiness_is_required_and_is_an_argv(self):
        for command in ([], 'driver-ready', ['relative'], [None],
                        ['/bin/true\n']):
            with self.subTest(command=command):
                self.contract['readiness'] = command
                with self.assertRaises(module_policy.ContractError):
                    self.inspect()

    def test_module_root_is_absolute_without_parent_traversal(self):
        for root in ('relative', '/opt/../usr', '/opt:ro'):
            with self.subTest(root=root):
                self.contract['module_root'] = root
                with self.assertRaises(module_policy.ContractError):
                    self.inspect()

    def test_other_vendors_require_image_declared_userspace_probe(self):
        with self.assertRaises(module_policy.ContractError):
            self.inspect(vendor='amd_gpu')
        self.contract['userspace_check'] = ['/usr/bin/vendor-userspace-ready']
        self.assertEqual(self.contract['userspace_check'],
                         self.inspect(vendor='amd_gpu')['userspace_check'])

    def test_mounts_cannot_replace_native_loader(self):
        for target in ('/usr', '/usr/bin/driver-loader'):
            with self.subTest(target=target):
                self.contract['mount_targets'] = [target]
                with self.assertRaises(module_policy.ContractError):
                    self.inspect()


class InjectorLifecycleTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.state = pathlib.Path(workspace.name) / 'loaded.json'
        self.identity = {
            'boot_id': 'current-boot', 'kernel': 'test-kernel',
            'module': 'nvidia', 'version': '1.0',
            'image_id': 'sha256:' + 'a' * 64, 'unit_name': 'accel_driver',
            'userspace_source': 'container',
        }
        self.specification = {
            'kernel': 'test-kernel', 'injector_module': 'nvidia',
            'injector': {
                'image': 'a' * 64, 'module_version': '1.0',
                'artifact_vermagic': 'test-kernel SMP',
                'state_file': str(self.state), 'unit_name': 'accel_driver',
                'vendor': 'nvidia_gpu',
                'userspace_check': [],
                'readiness': ['/usr/bin/driver-ready'],
            },
        }
        self.write_state()
        for attribute, value in (('boot_id', 'current-boot'),
                                 ('loaded_module', '1.0')):
            patcher = mock.patch.object(module_policy, attribute,
                                        return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        uname = mock.patch.object(
            module_policy.os, 'uname',
            return_value=types.SimpleNamespace(release='test-kernel'))
        uname.start()
        self.addCleanup(uname.stop)

    def write_state(self):
        self.state.write_text(json.dumps(self.identity))

    def inspect_output(self):
        return json.dumps([{'Image': 'a' * 64,
                            'State': {'Running': True}}])

    def test_same_resolved_identity_and_loaded_version_are_accepted(self):
        report = module_policy.validate_loaded_identity(self.specification)
        self.assertEqual(self.identity, report['identity'])

    def test_vendor_identity_and_digest_guards_are_independent(self):
        amd_state = self.state.with_name('amd-loaded.json')
        amd_identity = self.identity | {
            'module': 'amdgpu', 'version': '2.0',
            'image_id': 'sha256:' + 'b' * 64, 'unit_name': 'amd_driver'}
        amd_state.write_text(json.dumps(amd_identity))
        amd_specification = {
            'kernel': 'test-kernel', 'injector_module': 'amdgpu',
            'injector': self.specification['injector'] | {
                'image': 'b' * 64, 'module_version': '2.0',
                'state_file': str(amd_state), 'unit_name': 'amd_driver',
                'vendor': 'amd_gpu'},
        }
        module_policy.loaded_module.side_effect = {
            'nvidia': '1.0', 'amdgpu': '2.0'}.get
        self.assertEqual(amd_identity, module_policy.validate_loaded_identity(
            amd_specification)['identity'])
        self.assertEqual(self.identity, module_policy.validate_loaded_identity(
            self.specification)['identity'])
        amd_specification['injector']['image'] = 'c' * 64
        with self.assertRaisesRegex(module_policy.InjectorError,
                                    'already loaded'):
            module_policy.validate_loaded_identity(amd_specification)
        self.assertEqual(self.identity, module_policy.validate_loaded_identity(
            self.specification)['identity'])
        self.assertEqual(amd_identity, json.loads(amd_state.read_text()))

    def test_digest_change_rejected_for_both_userspace_sources(self):
        self.specification['injector']['image'] = 'b' * 64
        for source in ('container', 'host'):
            self.identity['userspace_source'] = source
            self.write_state()
            with self.subTest(source=source):
                with self.assertRaisesRegex(module_policy.InjectorError,
                                            'already loaded'):
                    module_policy.validate_loaded_identity(self.specification)
                self.assertEqual(self.identity,
                                 json.loads(self.state.read_text()))

    def test_changed_version_even_with_same_digest_is_rejected(self):
        self.specification['injector']['module_version'] = '2.0'
        with self.assertRaises(module_policy.InjectorError):
            module_policy.validate_loaded_identity(self.specification)

    def test_missing_or_corrupt_identity_does_not_adopt_loaded_module(self):
        for content in (None, 'invalid json', '[]'):
            with self.subTest(content=content):
                if content is None:
                    self.state.unlink(missing_ok=True)
                else:
                    self.state.write_text(content)
                with self.assertRaisesRegex(module_policy.InjectorError,
                                            'unknown'):
                    module_policy.validate_loaded_identity(self.specification)

    def test_previous_boot_identity_is_not_authoritative(self):
        self.identity['boot_id'] = 'previous-boot'
        self.write_state()
        with self.assertRaises(module_policy.InjectorError):
            module_policy.validate_loaded_identity(self.specification)

    def test_recorded_module_or_version_mismatch_is_rejected(self):
        for field in ('kernel', 'module', 'version', 'unit_name'):
            with self.subTest(field=field):
                previous = self.identity[field]
                self.identity[field] = 'other'
                self.write_state()
                with self.assertRaises(module_policy.InjectorError):
                    module_policy.validate_loaded_identity(self.specification)
                self.identity[field] = previous

    def test_absent_module_allows_update_after_maintenance_reboot(self):
        self.specification['injector']['image'] = 'b' * 64
        with mock.patch.object(module_policy, 'loaded_module',
                               return_value=None):
            report = module_policy.validate_loaded_identity(self.specification)
        self.assertEqual({'loaded': False}, report)

    def test_new_module_absence_does_not_hide_previous_loaded_module(self):
        self.specification['injector_module'] = 'amdgpu'
        self.specification['injector']['image'] = 'b' * 64
        module_policy.loaded_module.side_effect = (
            lambda name: '1.0' if name == 'nvidia' else None)
        with self.assertRaisesRegex(module_policy.InjectorError,
                                    'Previously injected module nvidia'):
            module_policy.validate_loaded_identity(self.specification)
        self.assertEqual(self.identity, json.loads(self.state.read_text()))

    def test_module_family_change_requires_the_previous_module_absent(self):
        self.specification['injector_module'] = 'amdgpu'
        self.specification['injector']['image'] = 'b' * 64
        module_policy.loaded_module.return_value = None
        self.assertEqual({'loaded': False},
                         module_policy.validate_loaded_identity(
                             self.specification))

    def test_corrupt_record_rejects_an_absent_requested_module(self):
        self.state.write_text('invalid')
        module_policy.loaded_module.return_value = None
        with self.assertRaises(module_policy.InjectorError):
            module_policy.validate_loaded_identity(self.specification)

    def test_old_policy_blocks_change_without_adopting_identity(self):
        self.state.unlink()
        previous_policy = self.state.with_name('policy.json')
        previous_policy.write_text(json.dumps({'injector_module': 'nvidia'}))
        self.specification['injector']['policy_file'] = str(previous_policy)
        self.specification['injector_module'] = 'amdgpu'
        module_policy.loaded_module.side_effect = (
            lambda name: '1.0' if name == 'nvidia' else None)
        with self.assertRaisesRegex(module_policy.InjectorError,
                                    'Previously injected module nvidia'):
            module_policy.validate_loaded_identity(self.specification)
        self.specification['injector_module'] = 'nvidia'
        with self.assertRaisesRegex(module_policy.InjectorError, 'unknown'):
            module_policy.validate_loaded_identity(self.specification)

    def test_old_policy_allows_fresh_load_with_modules_absent(self):
        self.state.unlink()
        previous_policy = self.state.with_name('policy.json')
        previous_policy.write_text(json.dumps({'injector_module': 'nvidia'}))
        self.specification['injector']['policy_file'] = str(previous_policy)
        self.specification['injector_module'] = 'amdgpu'
        module_policy.loaded_module.return_value = None
        self.assertEqual({'loaded': False},
                         module_policy.validate_loaded_identity(
                             self.specification))

    def test_image_daemon_failure_never_falls_back_to_host_userspace(self):
        responses = [self.inspect_output(),
                     module_policy.PolicyError('FM down')]
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses) as command:
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'daemon readiness failed'):
                module_policy.record_ready(self.specification)
        self.assertEqual(2, command.call_count)
        self.assertEqual(['podman', 'exec', 'accel_driver',
                          '/usr/bin/driver-ready'],
                         command.call_args_list[-1].args[0])

    def test_lifecycle_rejection_precedes_any_container_inspection(self):
        self.specification['injector']['image'] = 'b' * 64
        with mock.patch.object(module_policy, 'run_command') as command:
            with self.assertRaises(module_policy.InjectorError):
                module_policy.inspect_policy(self.specification)
        command.assert_not_called()

    def test_kernel_mismatch_reports_both_kernels(self):
        self.specification['injector']['artifact_vermagic'] = (
            'other-kernel SMP')
        with self.assertRaises(module_policy.KernelError) as raised:
            module_policy.inspect_policy(self.specification)
        self.assertIn('injector kernel other-kernel', str(raised.exception))
        self.assertIn('booted kernel test-kernel', str(raised.exception))

    def test_kernel_vermagic_release_token_and_empty_value(self):
        self.specification['injector']['artifact_vermagic'] = (
            ' \ttest-kernel\tSMP preempt mod_unload ')
        self.assertEqual('test-kernel', module_policy.validate_kernel(
            self.specification))
        self.specification['injector']['artifact_vermagic'] = ' \t '
        with self.assertRaisesRegex(module_policy.KernelError, '<empty>'):
            module_policy.validate_kernel(self.specification)

    def test_owned_readiness_checks_live_state_without_writes(self):
        previous = self.state.stat().st_mtime_ns
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=['', self.inspect_output(),
                                            '', '1.0\n']
                               ) as command:
            result = module_policy.check_ready(self.specification)
        self.assertEqual(self.identity, result['loaded_identity'])
        self.assertEqual(self.identity, json.loads(self.state.read_text()))
        self.assertEqual(previous, self.state.stat().st_mtime_ns)
        self.assertEqual([
            ['systemctl', 'is-active', '--quiet', 'edpm_accel_driver.service'],
            ['podman', 'container', 'inspect', 'accel_driver'],
            ['podman', 'exec', 'accel_driver', '/usr/bin/driver-ready'],
            ['podman', 'exec', 'accel_driver', 'nvidia-smi',
             '--query-gpu=driver_version', '--format=csv,noheader'],
        ], [invocation.args[0] for invocation in command.call_args_list])

    def test_owned_readiness_requires_the_module_still_loaded(self):
        module_policy.loaded_module.return_value = None
        with self.assertRaisesRegex(module_policy.InjectorError,
                                    'successfully loaded'):
            module_policy.check_ready(self.specification)

    def test_owned_readiness_rejects_missing_or_stale_identity(self):
        for invalid in (None, {'boot_id': 'previous-boot'},
                        {'unit_name': 'other'}, {'image_id': 'b' * 64},
                        {'version': '2.0'}):
            with self.subTest(invalid=invalid):
                if invalid is None:
                    self.state.unlink(missing_ok=True)
                else:
                    self.state.write_text(json.dumps(self.identity | invalid))
                with mock.patch.object(module_policy, 'run_command',
                                       autospec=True) as command:
                    with self.assertRaises(module_policy.InjectorError):
                        module_policy.check_ready(self.specification)
                command.assert_not_called()

    def test_owned_readiness_rejects_stopped_or_changed_container(self):
        for image, running in (('a' * 64, False), ('b' * 64, True)):
            with self.subTest(image=image, running=running):
                output = json.dumps([{'Image': image,
                                      'State': {'Running': running}}])
                with mock.patch.object(module_policy, 'run_command',
                                       autospec=True,
                                       side_effect=['', output]):
                    with self.assertRaises(module_policy.InjectorError):
                        module_policy.check_ready(self.specification)

    def test_owned_injector_readiness_rechecks_vendor_health(self):
        self.specification['injector']['userspace_check'] = [
            '/usr/bin/vendor-ready']
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=['', self.inspect_output(), '',
                                            '1.0\n', '']
                               ) as command:
            module_policy.check_ready(self.specification)
        self.assertEqual(['podman', 'exec', 'accel_driver',
                          '/usr/bin/vendor-ready'],
                         command.call_args_list[-1].args[0])
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=['', self.inspect_output(),
                                            '', '1.0\n',
                                            module_policy.PolicyError('bad'),
                                            '1.0\n',
                                            module_policy.PolicyError('bad')]):
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'No compatible user space'):
                module_policy.check_ready(self.specification)

    def test_owned_readiness_rejects_userspace_skew(self):
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=['', self.inspect_output(), '',
                                            '2.0\n', '2.0\n']):
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'does not match loaded module'):
                module_policy.check_ready(self.specification)

    def test_owned_readiness_requires_its_service_active(self):
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=module_policy.PolicyError(
                                   'inactive')
                               ) as command:
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'has not completed startup'):
                module_policy.check_ready(self.specification)
        command.assert_called_once_with([
            'systemctl', 'is-active', '--quiet', 'edpm_accel_driver.service'])

    def test_ready_records_actual_module_after_nvidia_userspace_check(self):
        with mock.patch.object(module_policy, 'run_command', side_effect=[
                self.inspect_output(), '', '1.0\n1.0\n']) as command:
            result = module_policy.record_ready(self.specification)
        self.assertEqual(self.identity, result['loaded_identity'])
        self.assertEqual(self.identity, json.loads(self.state.read_text()))
        self.assertEqual(0o600, self.state.stat().st_mode & 0o777)
        self.assertEqual(['podman', 'exec', 'accel_driver', 'nvidia-smi'],
                         command.call_args_list[-1].args[0][:4])

    def test_missing_container_userspace_automatically_uses_host(self):
        with mock.patch.object(module_policy, 'run_command', side_effect=[
                self.inspect_output(), '',
                module_policy.PolicyError('missing'),
                '1.0\n']) as command:
            report = module_policy.record_ready(self.specification)
        self.assertEqual('nvidia-smi', command.call_args_list[-1].args[0][0])
        self.assertEqual('host', report['loaded_identity']['userspace_source'])
        self.assertEqual('host', json.loads(self.state.read_text())[
            'userspace_source'])

    def test_incompatible_container_userspace_uses_compatible_host(self):
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=[self.inspect_output(), '',
                                            '2.0\n', '1.0\n']):
            report = module_policy.record_ready(self.specification)
        self.assertEqual('host', report['loaded_identity']['userspace_source'])

    def test_both_unavailable_candidates_report_both_reasons(self):
        self.state.unlink()
        responses = [self.inspect_output(), '',
                     module_policy.PolicyError('no NVML'),
                     module_policy.PolicyError('no CLI')]
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses):
            with self.assertRaises(module_policy.UserspaceError) as raised:
                module_policy.record_ready(self.specification)
        self.assertIn('container: no NVML', str(raised.exception))
        self.assertIn('host: no CLI', str(raised.exception))
        self.assertFalse(self.state.exists())

    def test_runtime_fallback_does_not_change_the_driver_identity(self):
        responses = ['', self.inspect_output(), '',
                     module_policy.PolicyError('missing'), '1.0\n']
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses):
            report = module_policy.check_ready(self.specification)
        self.assertEqual('host', report['loaded_identity']['userspace_source'])
        self.assertEqual(self.identity, json.loads(self.state.read_text()))

    def test_mig_startup_ignores_optional_runtime_tools(self):
        self.specification['manage_mig'] = True
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=[self.inspect_output(), '',
                                            '1.0\n']) as command:
            report = module_policy.record_ready(self.specification)
        self.assertEqual(self.identity, report['loaded_identity'])
        self.assertEqual(self.identity, json.loads(self.state.read_text()))
        self.assertEqual(['podman', 'exec', 'accel_driver', 'nvidia-smi',
                          '--query-gpu=driver_version', '--format=csv,noheader'],
                         command.call_args_list[-1].args[0])
        self.assertEqual(3, command.call_count)

    def test_mig_fallback_requires_one_complete_tool_set(self):
        self.specification['manage_mig'] = True
        responses = ['', self.inspect_output(), '', '1.0\n', '',
                     module_policy.PolicyError('no sriov'), '1.0\n', '', '']
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses) as command:
            report = module_policy.check_ready(
                self.specification, require_runtime_tools=True)
        self.assertEqual('host', report['loaded_identity']['userspace_source'])
        self.assertEqual(self.identity, json.loads(self.state.read_text()))
        self.assertEqual([
            ['/usr/bin/nvidia-smi', '--query-gpu=driver_version',
             '--format=csv,noheader'],
            ['/usr/bin/test', '-x', '/usr/bin/nvidia-smi'],
            ['/usr/bin/test', '-x', '/usr/lib/nvidia/sriov-manage'],
        ], [invocation.args[0] for invocation in command.call_args_list[-3:]])

    def test_mig_tools_cannot_be_mixed_between_candidates(self):
        self.specification['manage_mig'] = True
        responses = ['', self.inspect_output(), '', '1.0\n', '',
                     module_policy.PolicyError('no sriov'),
                     module_policy.PolicyError('no smi')]
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses):
            with self.assertRaises(module_policy.UserspaceError):
                module_policy.check_ready(
                    self.specification, require_runtime_tools=True)
        self.assertEqual(self.identity, json.loads(self.state.read_text()))

    def test_non_nvidia_custom_readiness_uses_host_fallback(self):
        self.specification['injector']['vendor'] = 'amd_gpu'
        self.specification['injector']['userspace_check'] = [
            '/usr/bin/vendor-ready']
        responses = [self.inspect_output(), '',
                     module_policy.PolicyError('missing'), '']
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses) as command:
            report = module_policy.record_ready(self.specification)
        self.assertEqual('host', report['loaded_identity']['userspace_source'])
        self.assertEqual(['/usr/bin/vendor-ready'],
                         command.call_args_list[-1].args[0])

    def test_exec_tool_uses_the_current_validated_source(self):
        for source in ('container', 'host'):
            with self.subTest(source=source):
                report = {'loaded_identity': self.identity | {
                    'userspace_source': source}}
                with mock.patch.object(module_policy, 'check_ready',
                                       autospec=True, return_value=report):
                    with mock.patch.object(module_policy.os, 'execvp',
                                           autospec=True) as execute:
                        module_policy.exec_tool(
                            self.specification, ['nvidia-smi', '-L'])
                expected = (['podman', 'exec', 'accel_driver']
                            if source == 'container' else [])
                expected += ['nvidia-smi', '-L']
                execute.assert_called_once_with(expected[0], expected)

    def test_exec_tool_preserves_readiness_failure(self):
        with mock.patch.object(module_policy, 'check_ready', autospec=True,
                               side_effect=module_policy.InjectorError('bad')):
            with mock.patch.object(module_policy.os, 'execvp',
                                   autospec=True) as execute:
                with self.assertRaises(module_policy.InjectorError):
                    module_policy.exec_tool(self.specification, ['nvidia-smi'])
        execute.assert_not_called()

    def test_mig_dispatch_uses_the_validated_nvidia_executable(self):
        self.specification['manage_mig'] = True
        report = {'loaded_identity': self.identity}
        with mock.patch.object(module_policy, 'check_ready', autospec=True,
                               return_value=report) as check:
            with mock.patch.object(module_policy.os, 'execvp',
                                   autospec=True) as execute:
                module_policy.exec_tool(
                    self.specification, ['nvidia-smi', '-L'])
        check.assert_called_once_with(self.specification,
                                      require_runtime_tools=True)
        execute.assert_called_once_with('podman', [
            'podman', 'exec', 'accel_driver', '/usr/bin/nvidia-smi', '-L'])

    def test_mig_dispatch_rejects_missing_tools_without_changing_identity(self):
        self.specification['manage_mig'] = True
        responses = ['', self.inspect_output(), '', '1.0\n', '',
                     module_policy.PolicyError('container has no sriov'),
                     '1.0\n', '', module_policy.PolicyError('host has no sriov')]
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=responses):
            with mock.patch.object(module_policy.os, 'execvp',
                                   autospec=True) as execute:
                with self.assertRaises(module_policy.UserspaceError):
                    module_policy.exec_tool(self.specification, [
                        '/usr/lib/nvidia/sriov-manage', '-e', '0000:01:00.0'])
        execute.assert_not_called()
        self.assertEqual(self.identity, json.loads(self.state.read_text()))

    def test_exec_tool_rejects_empty_or_unrelated_commands(self):
        for arguments in ([], ['/bin/sh', '-c', 'true']):
            with self.subTest(arguments=arguments):
                with mock.patch.object(module_policy, 'check_ready',
                                       autospec=True) as check:
                    with self.assertRaises(module_policy.UserspaceError):
                        module_policy.exec_tool(self.specification, arguments)
                check.assert_not_called()

    def test_old_module_cannot_pass_custom_healthcheck(self):
        self.specification['injector']['module_version'] = '2.0'
        self.specification['injector']['userspace_check'] = ['/usr/bin/true']
        with mock.patch.object(module_policy, 'run_command') as command:
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'loaded version is 1.0'):
                module_policy.record_ready(self.specification)
        command.assert_not_called()
        self.assertEqual(self.identity, json.loads(self.state.read_text()))

    def test_userspace_mismatch_does_not_publish_ready_identity(self):
        self.state.unlink()
        for response in ('2.0\n', ''):
            with self.subTest(response=response):
                with mock.patch.object(module_policy, 'run_command',
                                       side_effect=[self.inspect_output(), '',
                                                    response, response]):
                    with self.assertRaises(module_policy.InjectorError):
                        module_policy.record_ready(self.specification)
                self.assertFalse(self.state.exists())

    def test_wrong_container_image_cannot_be_recorded(self):
        output = json.dumps([{'Image': 'b' * 64,
                              'State': {'Running': True}}])
        with mock.patch.object(module_policy, 'run_command',
                               return_value=output):
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'container differs'):
                module_policy.record_ready(self.specification)

    def test_stopped_container_cannot_be_recorded(self):
        output = json.dumps([{'Image': 'a' * 64,
                              'State': {'Running': False}}])
        with mock.patch.object(module_policy, 'run_command',
                               return_value=output):
            with self.assertRaisesRegex(module_policy.InjectorError, 'exited'):
                module_policy.record_ready(self.specification)

    def test_missing_container_inspection_fails_closed(self):
        with mock.patch.object(
                module_policy, 'run_command', return_value='[]'):
            with self.assertRaisesRegex(module_policy.InjectorError,
                                        'Cannot inspect'):
                module_policy.record_ready(self.specification)

    def test_module_change_during_readiness_is_not_recorded(self):
        self.state.unlink()
        with mock.patch.object(module_policy, 'loaded_module',
                               side_effect=['1.0', '2.0']):
            with mock.patch.object(module_policy, 'run_command', side_effect=[
                    self.inspect_output(), '', '1.0\n']):
                with self.assertRaisesRegex(module_policy.InjectorError,
                                            'changed during readiness'):
                    module_policy.record_ready(self.specification)
        self.assertFalse(self.state.exists())

    def test_custom_vendor_readiness_still_records_loaded_version(self):
        self.specification['injector']['userspace_check'] = [
            '/usr/bin/vendor-ready']
        with mock.patch.object(module_policy, 'run_command',
                               side_effect=[self.inspect_output(), '',
                                            '1.0\n', '']
                               ) as command:
            module_policy.record_ready(self.specification)
        self.assertEqual(4, command.call_count)
        self.assertEqual(['podman', 'exec', 'accel_driver',
                          '/usr/bin/vendor-ready'],
                         command.call_args_list[-1].args[0])

    def test_custom_check_cannot_bypass_nvidia_version_validation(self):
        self.specification['injector']['userspace_check'] = ['/usr/bin/true']
        with mock.patch.object(module_policy, 'run_command', autospec=True,
                               side_effect=[self.inspect_output(), '',
                                            '2.0\n', '2.0\n']) as command:
            with self.assertRaises(module_policy.UserspaceError):
                module_policy.record_ready(self.specification)
        self.assertFalse(any('/bin/sh' in invocation.args[0]
                             for invocation in command.call_args_list))


if __name__ == '__main__':
    unittest.main()
