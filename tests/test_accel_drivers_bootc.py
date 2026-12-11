"""Check accelerator task contracts without a privileged test host."""

import copy
import pathlib
import re
import shlex
import unittest

import jinja2
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[1]
ROLE = ROOT / 'roles' / 'edpm_accel_drivers'


def load_yaml(relative_path):
    with (ROLE / relative_path).open() as source:
        return yaml.safe_load(source)


def walk_tasks(tasks):
    for task in tasks:
        yield task
        for section in ('block', 'rescue', 'always'):
            yield from walk_tasks(task.get(section, []))


def task_named(relative_path, name):
    return next(task for task in walk_tasks(load_yaml(relative_path))
                if task.get('name') == name)


def as_bool(value):
    return value is True or str(value).lower() in ('true', 'yes', '1', 'on')


class AccelDriverContractTest(unittest.TestCase):
    def setUp(self):
        self.environment = jinja2.Environment(
            undefined=jinja2.StrictUndefined,
            keep_trailing_newline=True,
            trim_blocks=True,
        )
        self.environment.filters['bool'] = as_bool
        self.environment.filters['quote'] = shlex.quote
        self.environment.filters['combine'] = (
            lambda current, new, **kwargs: current | new)
        self.environment.filters['unique'] = (
            lambda values, **kwargs: list(dict.fromkeys(values)))
        self.environment.filters['difference'] = (
            lambda values, other: sorted(set(values) - set(other)))
        self.environment.filters['zip'] = zip
        self.environment.filters['regex_replace'] = (
            lambda value, pattern, replacement:
            re.sub(pattern, replacement, value))
        self.environment.tests['match'] = (
            lambda value, pattern: re.match(pattern, value) is not None)
        self.environment.tests['search'] = (
            lambda value, pattern: re.search(pattern, value) is not None)
        self.config = copy.deepcopy(
            load_yaml('defaults/main.yml')['edpm_accel_drivers'])
        self.config['driver_supply'] = 'container-injected'
        self.injector = self.config['vendors']['nvidia_gpu']['injector']
        self.config['vendors']['nvidia_gpu']['enabled'] = True
        self.injector['image'] = (
            'registry.example/driver@sha256:' + 'a' * 64)
        self.context = {
            'vendor_name': 'nvidia_gpu',
            '_edpm_accel_drivers_injector': self.injector,
            '_edpm_accel_drivers_config': self.config,
            '_edpm_accel_drivers_enabled_vendors': ['nvidia_gpu'],
            '_edpm_accel_drivers_supply': 'container-injected',
            '_edpm_accel_drivers_bootc': True,
            '_edpm_accel_drivers_uname': {'stdout': '6.12.0-test'},
            '_edpm_accel_drivers_image': {'Id': 'b' * 64},
            '_edpm_accel_drivers_module_info': {
                'filename': '/opt/lib/modules/6.12.0-test/extra/nvidia.ko',
                'version': '1.0',
                'vermagic': '6.12.0-test SMP preempt mod_unload',
                'sig_key': 'test-key',
            },
            '_edpm_accel_drivers_runtime_prefix': '',
            '_edpm_accel_drivers_expected_module': 'nvidia',
            '_edpm_accel_drivers_injector_contract': {
                'module': 'nvidia', 'module_root': '/opt',
                'mount_targets': ['/config'], 'required_modules': [],
                'readiness': ['/usr/bin/driver-ready'],
                'userspace_check': [],
            },
            '_edpm_accel_drivers_policy_path':
                '/var/lib/openstack/accel-drivers/'
                'accel_driver_nvidia_gpu-policy',
        }

    def assertions_pass(self, path, name, **context):
        task = task_named(path, name)
        values = self.context | context
        return all(self.environment.compile_expression(expression)(values)
                   for expression in task['ansible.builtin.assert']['that'])

    def declaration_passes(self):
        return self.assertions_pass(
            'tasks/prepare_injector.yml',
            'Validate the current vendor injector declaration')

    def module_passes(self):
        return self.assertions_pass(
            'tasks/validate_module.yml',
            'Validate module compatibility and signature metadata')

    def render_quadlet(self):
        template = self.environment.from_string(
            (ROLE / 'templates/quadlet/accel_driver.container.j2').read_text())
        return template.render(self.context)

    def test_platform_defaults_preserve_mutable_package_mode(self):
        default = load_yaml('defaults/main.yml')['edpm_accel_drivers'][
            'driver_supply']
        template = self.environment.from_string(default)
        self.assertEqual('package', template.render().strip())
        self.assertEqual('container-injected', template.render(
            ansible_local={'bootc': True}).strip())

    def test_supply_dispatch_never_depends_on_image_presence(self):
        expression = task_named(
            'tasks/setup_config.yml',
            'Select driver supply and reset validation results'
        )['ansible.builtin.set_fact']['_edpm_accel_drivers_supply']
        template = self.environment.from_string(expression)
        for supply in ('package', 'image', 'container-injected'):
            for image in ('', 'sha256:' + 'a' * 64):
                with self.subTest(supply=supply, image=image):
                    self.config['driver_supply'] = supply
                    self.injector['image'] = image
                    self.assertEqual(supply,
                                     template.render(self.context).strip())

    def test_source_validation_rejects_inactive_and_ambiguous_inputs(self):
        path = 'tasks/validate_sources.yml'
        for supply, bootc, expected in (
                ('package', False, True), ('package', True, False),
                ('image', False, False), ('image', True, True),
                ('container-injected', False, True),
                ('container-injected', True, True)):
            with self.subTest(supply=supply, bootc=bootc):
                self.assertEqual(expected, self.assertions_pass(
                    path,
                    'Require an explicit supply compatible with the host',
                    _edpm_accel_drivers_supply=supply,
                    _edpm_accel_drivers_bootc=bootc))
        self.assertFalse(self.assertions_pass(
            path, 'Reject an inactive injector declaration',
            _edpm_accel_drivers_supply='package',
            item={'key': 'nvidia_gpu',
                  'value': self.config['vendors']['nvidia_gpu']}))
        item = {'key': 'nvidia_gpu', 'value': {
            'repo': {'url': 'repo'}, 'custom_url': {'url': 'package.rpm'}}}
        self.assertFalse(self.assertions_pass(
            path, 'Require a single package installation source per '
            'enabled vendor', item=item))
        item['value']['custom_url']['url'] = ''
        self.assertTrue(self.assertions_pass(
            path, 'Require a single package installation source per '
            'enabled vendor', item=item))

    def test_prefixed_unit_names_are_rejected(self):
        self.injector['unit_name'] = 'edpm_accel_driver'
        self.assertFalse(self.declaration_passes())

    def test_staged_bootc_deployment_cannot_validate_the_running_root(self):
        self.context['_edpm_accel_drivers_status'] = {
            'booted': {'image': {'image': {'image': 'registry/os:latest'},
                                 'imageDigest': 'sha256:' + 'a' * 64}},
            'staged': None,
        }
        path = 'tasks/validate_bootc.yml'
        name = 'Require a booted image before validating its drivers'
        self.assertTrue(self.assertions_pass(path, name))
        self.context['_edpm_accel_drivers_status']['staged'] = {'image': {}}
        self.assertFalse(self.assertions_pass(path, name))

    def test_wrong_os_image_is_rejected(self):
        self.context['_edpm_accel_drivers_status'] = {
            'booted': {'image': {'image': {'image': 'registry/os:latest'},
                                 'imageDigest': 'sha256:' + 'a' * 64}},
            'staged': None,
        }
        self.config['bootc']['expected_image'] = 'registry/other:latest'
        self.assertFalse(self.assertions_pass(
            'tasks/validate_bootc.yml',
            'Require a booted image before validating its drivers'))

    def test_digest_identity_matches_a_booted_tagged_reference(self):
        self.context['_edpm_accel_drivers_status'] = {
            'booted': {'image': {
                'image': {'image': 'registry:5000/os:latest'},
                'imageDigest': 'sha256:' + 'a' * 64}},
            'staged': None,
        }
        self.config['bootc']['expected_image'] = (
            'registry:5000/os@sha256:' + 'a' * 64)
        self.assertTrue(self.assertions_pass(
            'tasks/validate_bootc.yml',
            'Require a booted image before validating its drivers'))

    def test_mounts_cannot_replace_the_validated_module_tree(self):
        self.context['_edpm_accel_drivers_container_modules'] = (
            '/opt/lib/modules')
        path = 'tasks/prepare_injector.yml'
        name = 'Require read-only explicit bind mounts'
        for mount in ('/host:/opt:ro', '/host:/opt/lib:ro',
                      '/host:/opt/lib/modules:ro',
                      '/host:/opt/lib/modules/kernel:ro',
                      '/host:/usr/lib/modules:ro', '/host:/config:rw'):
            with self.subTest(mount=mount):
                self.assertFalse(self.assertions_pass(path, name, item=mount))
        self.assertTrue(self.assertions_pass(
            path, name, item='/host/config:/config:ro'))

    def test_digest_and_local_image_ids_are_accepted(self):
        self.assertTrue(self.declaration_passes())
        self.injector['image'] = 'sha256:' + 'c' * 64
        self.assertTrue(self.declaration_passes())

    def test_missing_image_and_mutable_tags_are_rejected(self):
        for image in ('', 'registry.example/driver:latest',
                      'registry.example/driver@sha256:abc'):
            with self.subTest(image=image):
                self.injector['image'] = image
                self.assertFalse(self.declaration_passes())

    def test_development_tag_requires_explicit_non_strict_mode(self):
        self.injector['image'] = 'localhost/driver:test'
        self.config['bootc']['strict'] = False
        self.assertTrue(self.declaration_passes())

    def test_strict_accepts_pinned_injectors_without_supply_override(self):
        options = load_yaml('meta/argument_specs.yml')[
            'argument_specs']['main']['options']['edpm_accel_drivers'][
            'options']['bootc']['options']
        self.assertNotIn('allow_unsupported_driver_supply', options)
        self.assertNotIn('allow_unsupported_driver_supply',
                         self.config['bootc'])
        self.assertTrue(self.config['bootc']['strict'])
        self.assertTrue(self.declaration_passes())

    def test_non_strict_retains_required_driver_validation(self):
        self.config['bootc']['strict'] = False
        self.injector['image'] = 'localhost/driver:test'
        self.assertTrue(self.declaration_passes())
        self.config['vendors']['nvidia_gpu']['expected_driver_version'] = '1.0'
        metadata = self.context['_edpm_accel_drivers_module_info'].copy()
        for field, value in (('vermagic', 'other SMP'), ('sig_key', ''),
                             ('version', '2.0')):
            with self.subTest(field=field):
                self.context['_edpm_accel_drivers_module_info'] = (
                    metadata | {field: value})
                self.assertFalse(self.module_passes())

    def test_wrong_kernel_expectation_is_rejected(self):
        self.config['bootc']['expected_kernel'] = 'other'
        self.assertFalse(self.assertions_pass(
            'tasks/validate_bootc.yml', 'Validate the expected kernel'))

    def test_injector_declaration_accepts_multiple_enabled_vendors(self):
        self.context['_edpm_accel_drivers_enabled_vendors'].append('amd_gpu')
        self.assertTrue(self.declaration_passes())

    def test_all_vendor_preflights_precede_the_deployment_loop(self):
        block = task_named('tasks/deploy.yml',
                           'Validate and enable image-supplied accelerator '
                           'drivers')['block']
        imports = [task.get('ansible.builtin.include_tasks') for task in block]
        self.assertLess(imports.index('prepare_injector.yml'),
                        imports.index('injector.yml'))
        for filename in ('prepare_injector.yml', 'injector.yml',
                         'validate_image.yml'):
            task = block[imports.index(filename)]
            self.assertEqual('{{ _edpm_accel_drivers_enabled_vendors }}',
                             task['loop'])
            self.assertEqual('vendor_name', task['loop_control']['loop_var'])
        preflight = walk_tasks(load_yaml('tasks/prepare_injector.yml'))
        for task in preflight:
            for action in ('ansible.builtin.copy', 'ansible.builtin.file',
                           'ansible.builtin.include_role',
                           'ansible.builtin.systemd'):
                self.assertNotIn(action, task)

    def test_module_selection_uses_each_vendor_not_the_first(self):
        expression = task_named('tasks/prepare_injector.yml',
                                'Select the vendor module expectation')[
            'ansible.builtin.set_fact']['_edpm_accel_drivers_expected_module']
        self.context['_edpm_accel_drivers_enabled_vendors'] = [
            'nvidia_gpu', 'amd_gpu']
        for vendor, expected in (('nvidia_gpu', 'nvidia'),
                                 ('amd_gpu', 'amdgpu')):
            self.assertEqual(expected, self.environment.from_string(
                expression).render(self.context | {'vendor_name': vendor}))
        for filename in ('prepare_injector.yml', 'validate_bootc.yml'):
            self.assertNotIn('_edpm_accel_drivers_enabled_vendors | first',
                             (ROLE / 'tasks' / filename).read_text())

    def test_duplicate_injector_resources_are_rejected_before_preflight(self):
        context = {
            '_edpm_accel_drivers_enabled_vendors': ['nvidia_gpu', 'amd_gpu'],
            '_edpm_accel_drivers_injector_unit_names': ['nvidia', 'amd'],
            '_edpm_accel_drivers_injector_modules': ['nvidia', 'amdgpu'],
        }
        path = 'tasks/validate_sources.yml'
        name = 'Require distinct injector units and primary modules'
        self.assertTrue(self.assertions_pass(path, name, **context))
        for key in ('_edpm_accel_drivers_injector_unit_names',
                    '_edpm_accel_drivers_injector_modules'):
            self.assertFalse(self.assertions_pass(
                path, name, **(context | {key: ['same', 'same']})))

    def test_existing_injectors_are_compared_with_the_full_desired_set(self):
        context = {
            '_edpm_accel_drivers_previous_state': {'services': {
                'accel-drivers': {'containers': ['nvidia', 'amd']}}},
            '_edpm_accel_drivers_injector_unit_names': ['nvidia', 'amd'],
        }
        path = 'tasks/prepare_injector.yml'
        name = 'Require retirement of an old injector before renaming it'
        self.assertTrue(self.assertions_pass(path, name, **context))
        context['_edpm_accel_drivers_injector_unit_names'] = ['nvidia']
        self.assertFalse(self.assertions_pass(path, name, **context))
        context['_edpm_accel_drivers_injector_unit_names'] = [
            'nvidia', 'amd', 'additional']
        self.assertTrue(self.assertions_pass(path, name, **context))

    def test_driver_versions_are_checked_independently(self):
        for vendor, version in (('nvidia_gpu', '1.0'), ('amd_gpu', '2.0')):
            self.config['vendors'][vendor]['expected_driver_version'] = version
        for vendor, version in (('nvidia_gpu', '1.0'), ('amd_gpu', '2.0')):
            self.context['vendor_name'] = vendor
            self.context['_edpm_accel_drivers_module_info'][
                'version'] = version
            self.assertTrue(self.module_passes())
            self.context['_edpm_accel_drivers_module_info']['version'] = '3.0'
            self.assertFalse(self.module_passes())

    def test_mig_requires_nvidia_before_any_vendor_is_deployed(self):
        path = 'tasks/validate_sources.yml'
        name = 'Require NVIDIA participation for managed MIG and SR-IOV'
        self.config['features']['nvidia_mig']['manage'] = True
        self.assertFalse(self.assertions_pass(
            path, name, _edpm_accel_drivers_enabled_vendors=['amd_gpu']))
        self.assertTrue(self.assertions_pass(
            path, name,
            _edpm_accel_drivers_enabled_vendors=['nvidia_gpu', 'amd_gpu']))
        self.config['features']['nvidia_mig']['manage'] = False
        self.assertTrue(self.assertions_pass(
            path, name, _edpm_accel_drivers_enabled_vendors=['amd_gpu']))

    def test_vendor_policies_results_and_nvidia_runtime_are_isolated(self):
        self.config['features']['nvidia_mig']['manage'] = True
        self.context.update({
            '_edpm_accel_drivers_host_policy_spec': {
                'kernel': '6.12.0-test',
                'injector_modules': ['nvidia', 'amdgpu']},
            '_edpm_accel_drivers_prepared_injectors': {},
            '_edpm_accel_drivers_injector_results': {},
            '_edpm_accel_drivers_validation': {},
        })

        def evaluate_fact(filename, task_name, key):
            value = task_named(filename, task_name)[
                'ansible.builtin.set_fact'][key]
            return self.environment.compile_expression(value.strip()[2:-2])(
                self.context)

        for vendor, module, version, digest in (
                ('nvidia_gpu', 'nvidia', '1.0', 'b'),
                ('amd_gpu', 'amdgpu', '2.0', 'c')):
            injector = self.config['vendors'][vendor]['injector']
            injector['image'] = 'sha256:' + digest * 64
            self.context.update({
                'vendor_name': vendor,
                '_edpm_accel_drivers_injector': injector,
                '_edpm_accel_drivers_expected_module': module,
                '_edpm_accel_drivers_module': module,
                '_edpm_accel_drivers_image': {'Id': digest * 64},
                '_edpm_accel_drivers_injector_contract': {
                    'module': module, 'module_root': '/opt/' + module,
                    'required_modules': [], 'userspace_check': [],
                    'readiness': ['/usr/bin/ready']},
                '_edpm_accel_drivers_module_info': {
                    'version': version, 'vermagic': '6.12.0-test SMP'},
                '_edpm_accel_drivers_loaded_identity': {
                    'module': module, 'version': version,
                    'unit_name': injector['unit_name']},
            })
            policy = evaluate_fact(
                'tasks/prepare_injector.yml',
                'Include the resolved injector in the module policy contract',
                '_edpm_accel_drivers_policy_spec')
            self.context['_edpm_accel_drivers_policy_spec'] = policy
            self.context['_edpm_accel_drivers_policy_path'] = (
                policy['injector']['policy_file'].removesuffix('.json'))
            rendered = self.render_quadlet()
            self.assertIn('ContainerName=' + injector['unit_name'], rendered)
            self.assertIn('Image=' + digest * 64, rendered)
            self.assertIn('/sys/module/' + module + '/version', rendered)
            self.assertIn(self.context['_edpm_accel_drivers_policy_path'],
                          rendered)
            self.context['_edpm_accel_drivers_prepared_injectors'] = (
                evaluate_fact('tasks/prepare_injector.yml',
                              'Preserve the prepared vendor injector and '
                              'its policy evidence',
                              '_edpm_accel_drivers_prepared_injectors'))
            self.context['_edpm_accel_drivers_validation'] = evaluate_fact(
                'tasks/validate_module.yml',
                'Record validated module metadata',
                '_edpm_accel_drivers_validation')
            results = evaluate_fact(
                'tasks/injector.yml', 'Record this vendor injector and policy '
                'without replacing other results',
                '_edpm_accel_drivers_injector_results')
            self.context['_edpm_accel_drivers_injector_results'] = results
            runtime = task_named('tasks/injector.yml',
                                 'Select automatic NVIDIA runtime dispatch')
            if self.environment.compile_expression(runtime['when'])(
                    self.context):
                self.context['_edpm_accel_drivers_runtime_prefix'] = (
                    self.environment.from_string(runtime[
                        'ansible.builtin.set_fact'][
                            '_edpm_accel_drivers_runtime_prefix']).render(
                                self.context))
            self.assertEqual(vendor, policy['injector']['vendor'])
            self.assertEqual(module, policy['injector_module'])
            self.assertEqual('/opt/' + module,
                             policy['injector']['module_root'])
            self.assertEqual(vendor == 'nvidia_gpu', policy['manage_mig'])
        results = self.context['_edpm_accel_drivers_injector_results']
        self.assertEqual({'nvidia_gpu', 'amd_gpu'}, set(results))
        self.assertEqual('1.0', results['nvidia_gpu']['loaded_identity'][
            'version'])
        self.assertEqual('2.0',
                         results['amd_gpu']['loaded_identity']['version'])
        self.assertEqual({'nvidia', 'amdgpu'}, set(
            self.context['_edpm_accel_drivers_validation']))
        prepared = self.context['_edpm_accel_drivers_prepared_injectors']
        self.assertNotEqual(prepared['nvidia_gpu']['policy_path'],
                            prepared['amd_gpu']['policy_path'])
        self.assertNotEqual(
            prepared['nvidia_gpu']['policy']['injector']['state_file'],
            prepared['amd_gpu']['policy']['injector']['state_file'])
        selection = task_named('tasks/injector.yml',
                               'Select the prepared vendor injector without '
                               'reusing another vendor state')
        self.assertEqual({}, selection['ansible.builtin.set_fact'][
            '_edpm_accel_drivers_loaded_identity'])
        self.assertIn('accel_driver_nvidia_gpu-policy',
                      self.context['_edpm_accel_drivers_runtime_prefix'])
        self.context.update(index=0, geometry='1g.5gb')
        rendered = self.environment.from_string(
            (ROLE / 'templates/edpm_nvidia_mig_apply.service.j2').read_text()
        ).render(self.context)
        self.assertIn('Requires=edpm_accel_driver_nvidia_gpu.service',
                      rendered)
        self.assertNotIn('edpm_accel_driver_amd_gpu.service', rendered)
        report = task_named('tasks/report.yml',
                            'Build the accelerator artifact report')[
            'ansible.builtin.set_fact']['_edpm_accel_drivers_report']
        reported = self.environment.compile_expression(
            report['injectors'].strip()[2:-2])(self.context)
        self.assertEqual(results, reported)

    def test_native_append_preserves_all_units_without_retry_duplicates(self):
        deploy = task_named('tasks/injector.yml',
                            'Deploy the driver enablement service through '
                            'EDPM')
        self.assertTrue(deploy['vars']['edpm_container_state_append'])
        self.assertFalse(deploy['vars']['edpm_container_state_remove'])
        self.assertNotIn('edpm_container_track_state', deploy['vars'])
        self.assertEqual('accel-drivers', deploy['vars']['edpm_service_name'])
        state_path = (ROLE.parent / 'edpm_container_standalone'
                      / 'tasks/state_file_update.yml')
        state_tasks = yaml.safe_load(state_path.read_text())
        writer = next(task for task in state_tasks
                      if task['name'] == 'Update service in state data')
        expression = writer['ansible.builtin.set_fact']['_edpm_state_data']
        self.assertIn('unique(case_sensitive=true)', expression)
        self.environment.globals['lookup'] = lambda *args: 'test-time'
        evaluate = self.environment.compile_expression(
            expression.strip()[2:-2])
        state = {'services': {
            'accel-drivers': {'containers': ['nvidia_driver', 'amd_driver']},
            'nova': {'containers': ['nova_compute']}}}
        for container in ('nvidia_driver', 'amd_driver', 'nvidia_driver'):
            state = evaluate(
                _edpm_state_data=state,
                _edpm_state_service_name='accel-drivers',
                _edpm_container_names=[container],
                edpm_container_state_append=True)
            self.assertEqual(['nvidia_driver', 'amd_driver'],
                             state['services']['accel-drivers']['containers'])
            self.assertEqual(['nova_compute'],
                             state['services']['nova']['containers'])
        replacement = evaluate(
            _edpm_state_data=state,
            _edpm_state_service_name='accel-drivers',
            _edpm_container_names=['nvidia_driver'],
            edpm_container_state_append=False)
        self.assertEqual(['nvidia_driver'],
                         replacement['services']['accel-drivers'][
                             'containers'])
        partial = evaluate(
            _edpm_state_data={'services': {}},
            _edpm_state_service_name='accel-drivers',
            _edpm_container_names=['nvidia_driver'],
            edpm_container_state_append=True)
        retry = evaluate(
            _edpm_state_data=partial,
            _edpm_state_service_name='accel-drivers',
            _edpm_container_names=['nvidia_driver'],
            edpm_container_state_append=True)
        self.assertEqual(['nvidia_driver'],
                         retry['services']['accel-drivers']['containers'])
        completed = evaluate(
            _edpm_state_data=retry,
            _edpm_state_service_name='accel-drivers',
            _edpm_container_names=['amd_driver'],
            edpm_container_state_append=True)
        self.assertEqual(['nvidia_driver', 'amd_driver'],
                         completed['services']['accel-drivers']['containers'])
        case_sensitive = evaluate(
            _edpm_state_data={'services': {}},
            _edpm_state_service_name='accel-drivers',
            _edpm_container_names=['GPU', 'gpu', 'GPU'],
            edpm_container_state_append=True)
        self.assertEqual(['GPU', 'gpu'], case_sensitive['services'][
            'accel-drivers']['containers'])

    def test_image_policy_is_scoped_per_vendor_too(self):
        expression = task_named('tasks/validate_image.yml',
                                'Select this image vendor module policy')[
            'ansible.builtin.set_fact']['_edpm_accel_drivers_policy_spec']
        self.context['_edpm_accel_drivers_host_policy_spec'] = {
            'kernel': 'shared-kernel'}
        self.config['features']['nvidia_mig']['manage'] = True
        for vendor in ('nvidia_gpu', 'amd_gpu'):
            result = self.environment.compile_expression(
                expression.strip()[2:-2])(
                    self.context | {'vendor_name': vendor})
            self.assertEqual(vendor, result['policy_vendor'])
            self.assertEqual(vendor == 'nvidia_gpu', result['manage_mig'])
            self.assertTrue(result['inspect_artifacts'])

    def test_injector_cannot_require_a_baked_payload(self):
        self.config['bootc']['require_initramfs_payload'] = True
        self.assertFalse(self.declaration_passes())

    def test_valid_module_metadata(self):
        self.assertTrue(self.module_passes())

    def test_vermagic_compares_only_first_whitespace_separated_token(self):
        module = self.context['_edpm_accel_drivers_module_info']
        for vermagic in ('6.12.0-test',
                         '6.12.0-test SMP preempt mod_unload',
                         ' \t6.12.0-test\tSMP\tpreempt '):
            with self.subTest(vermagic=vermagic):
                module['vermagic'] = vermagic
                self.assertTrue(self.module_passes())
        for vermagic in ('', ' \t ', '6.12.0-other SMP'):
            with self.subTest(vermagic=vermagic):
                module['vermagic'] = vermagic
                self.assertFalse(self.module_passes())

    def test_no_enabled_vendors_fail_before_supply_validation(self):
        path = 'tasks/setup_config.yml'
        name = 'Require at least one vendor to be enabled'
        tasks = load_yaml(path)
        names = [task['name'] for task in tasks]
        self.assertLess(names.index(name), names.index(
            'Validate supply ownership and inactive declarations'))
        guard = task_named(path, name)
        self.assertIn('spec.services',
                      guard['ansible.builtin.assert']['fail_msg'])
        self.injector['image'] = ''
        for vendor in self.config['vendors'].values():
            vendor['enabled'] = False
        for supply in ('package', 'image', 'container-injected'):
            for bootc in (True, False):
                for strict in (True, False):
                    with self.subTest(supply=supply, bootc=bootc,
                                      strict=strict):
                        self.config['driver_supply'] = supply
                        self.config['bootc']['strict'] = strict
                        self.assertFalse(self.assertions_pass(
                            path, name, _edpm_accel_drivers_bootc=bootc,
                            _edpm_accel_drivers_enabled_vendors=[]))
        self.assertTrue(self.assertions_pass(path, name))

    def test_only_supported_image_supplies_are_accepted(self):
        options = load_yaml('meta/argument_specs.yml')[
            'argument_specs']['main']['options']['edpm_accel_drivers'][
            'options']
        self.assertEqual(['package', 'image', 'container-injected'],
                         options['driver_supply']['choices'])
        for supply, accepted in (('container-injected', True), ('image', True),
                                 ('unsupported', False)):
            with self.subTest(supply=supply):
                self.assertEqual(accepted, self.assertions_pass(
                    'tasks/validate_bootc.yml',
                    'Validate the selected accelerator supply',
                    _edpm_accel_drivers_supply=supply))

    def test_wrong_actual_vermagic_is_rejected(self):
        module = self.context['_edpm_accel_drivers_module_info']
        module['vermagic'] = 'other SMP'
        self.assertFalse(self.module_passes())

    def test_unsigned_module_is_rejected(self):
        self.context['_edpm_accel_drivers_module_info']['sig_key'] = ''
        self.assertFalse(self.module_passes())

    def test_driver_version_mismatch_is_rejected(self):
        self.config['vendors']['nvidia_gpu']['expected_driver_version'] = '2.0'
        self.assertFalse(self.module_passes())

    def test_metadata_cannot_inject_systemd_directives(self):
        self.context['_edpm_accel_drivers_module_info']['version'] = '1%v'
        self.assertFalse(self.module_passes())

    def test_native_entrypoint_without_kolla_configuration(self):
        rendered = self.render_quadlet()
        self.assertNotIn('Exec=', rendered)
        self.assertNotIn('kolla', rendered.lower())
        self.assertNotIn('config.json', rendered)
        self.assertIn('Image=' + 'b' * 64, rendered)
        self.assertIn('Pull=never', rendered)
        self.assertIn('# config_hash=', rendered)

    def test_quadlet_orders_consumers_after_health_readiness(self):
        rendered = self.render_quadlet()
        self.assertIn('Notify=healthy', rendered)
        self.assertIn('HealthOnFailure=kill', rendered)
        self.assertIn('Before=edpm_libvirt.target edpm_nova_compute.service',
                      rendered)
        self.assertNotIn('ExecStartPre=/usr/bin/test', rendered)
        self.assertIn('ExecStartPre=/usr/bin/python3 '
                      '/var/lib/openstack/accel-drivers/'
                      'accel_driver_nvidia_gpu-policy.py '
                      '--spec-file ', rendered)
        self.assertIn('ExecStartPost=/usr/bin/python3 ', rendered)
        self.assertIn('.json --record-ready', rendered)
        self.assertNotIn('Label=edpm_accel_policy=', rendered)
        self.assertIn('WantedBy=multi-user.target', rendered)
        self.assertIn('PodmanArgs=--privileged', rendered)

    def test_native_loader_and_readiness_remain_image_owned(self):
        rendered = self.render_quadlet()
        self.assertNotIn('Exec=', rendered)
        self.assertIn('HealthCmd=test -d /sys/module/nvidia', rendered)
        self.assertIn('--record-ready', rendered)

    def test_policy_only_changes_do_not_change_the_quadlet(self):
        original = self.render_quadlet()
        self.context['_edpm_accel_drivers_policy_spec'] = {
            'vendors': [{'denylist_modules': ['nouveau', 'other']}]}
        self.config['bootc']['expected_kernel'] = '6.12.0-test'
        self.assertEqual(original, self.render_quadlet())
        text = (ROLE / 'tasks/injector.yml').read_text()
        self.assertNotIn('_edpm_accel_drivers_policy_digest', text)

    def test_before_values_are_only_ordering_references(self):
        for consumer in ('edpm_nova_compute.service', 'edpm_libvirt.target'):
            self.assertTrue(self.assertions_pass(
                'tasks/prepare_injector.yml',
                'Validate ordering reference syntax',
                item=consumer))
        self.assertFalse(self.assertions_pass(
            'tasks/prepare_injector.yml', 'Validate ordering reference syntax',
            item='edpm_accel_driver_nvidia_gpu.service'))
        self.assertFalse((ROLE / 'tasks/consumer_units.yml').exists())
        for name in ('accel_driver_consumer.conf.j2',
                     'accel_driver_ready.service.j2'):
            self.assertFalse((ROLE / 'templates' / name).exists())
        tasks = list(walk_tasks(load_yaml('tasks/prepare_injector.yml')))
        self.assertFalse(any('ansible.builtin.systemd' in task
                             for task in tasks))
        text = (ROLE / 'tasks/injector.yml').read_text()
        self.assertNotIn('/etc/systemd/system/{{ item }}', text)
        self.assertNotIn('consumer_units.yml', text)
        references = [task for task in tasks
                      if '_edpm_accel_drivers_injector.before' in
                      str(task.get('loop', ''))]
        self.assertEqual(1, len(references))
        self.assertIn('ansible.builtin.assert', references[0])

    def test_injector_cannot_take_another_edpm_roles_container_name(self):
        name = self.injector['unit_name']
        self.assertFalse(self.assertions_pass(
            'tasks/prepare_injector.yml',
            'Require exclusive injector container-name ownership',
            item={'key': 'nova', 'value': {'containers': [name]}}))
        self.assertTrue(self.assertions_pass(
            'tasks/prepare_injector.yml',
            'Require exclusive injector container-name ownership',
            item={'key': 'nova', 'value': {'containers': ['nova_compute']}}))

    def test_static_units_cannot_be_shadowed_by_a_new_injector(self):
        self.assertFalse(self.assertions_pass(
            'tasks/prepare_injector.yml',
            'Preserve static units outside the injector Quadlet lifecycle',
            item={'stat': {'exists': True}}))

    def test_image_installers_are_rejected_on_mutable_injector_hosts(self):
        vendor = self.config['vendors']['nvidia_gpu']
        vendor['repo']['url'] = 'https://example.invalid/repo'
        self.assertFalse(self.assertions_pass(
            'tasks/validate_bootc.yml',
            'Reject package installer declarations for image-supplied drivers',
            item={'key': 'nvidia_gpu', 'value': vendor},
            _edpm_accel_drivers_bootc=False))
        task = task_named(
            'tasks/validate_bootc.yml',
            'Reject package installer declarations for image-supplied drivers')
        self.assertNotIn('_edpm_accel_drivers_bootc', str(task.get('when')))

    def test_readme_yaml_examples_use_the_public_configuration(self):
        page = ROOT / 'docs/source/roles/role-edpm_accel_drivers.rst'
        text = page.read_text()
        blocks = re.findall(r'^\.\. code-block:: yaml\n((?:\n|   .*\n)+)',
                            text, re.MULTILINE)
        self.assertGreater(len(blocks), 0)
        for block in blocks:
            example = yaml.safe_load('\n'.join(
                line[3:] if line.startswith('   ') else line
                for line in block.splitlines()))
            config = example.get('edpm_accel_drivers', {})
            if 'bootc' in config:
                self.assertIsInstance(config['bootc'], dict)
                self.assertNotIn('driver_supply', config['bootc'])
                self.assertNotIn('injector', config['bootc'])
                self.assertNotIn('expected_driver_version', config['bootc'])

    def test_loaded_guard_precedes_all_persistent_injector_changes(self):
        tasks = list(walk_tasks(load_yaml('tasks/injector.yml')))
        names = [task['name'] for task in tasks]
        guard = names.index(
            'Validate the injector module and dependency policy')
        for name in ('Install the read-only injector startup policy check',
                     'Save the validated injector startup policy',
                     'Deploy the driver enablement service through EDPM'):
            self.assertLess(guard, names.index(name))

    def test_saved_policy_carries_validated_startup_identity(self):
        self.context['_edpm_accel_drivers_host_policy_spec'] = {
            'kernel': 'test'}
        self.environment.filters['combine'] = (
            lambda current, new: current | new)
        value = task_named(
            'tasks/prepare_injector.yml',
            'Include the resolved injector in the module policy contract'
        )['ansible.builtin.set_fact']['_edpm_accel_drivers_policy_spec']
        result = self.environment.compile_expression(value.strip()[2:-2])(
            self.context)
        self.assertEqual('1.0', result['injector']['module_version'])
        self.assertEqual('6.12.0-test SMP preempt mod_unload',
                         result['injector']['artifact_vermagic'])
        self.assertEqual('b' * 64, result['injector']['image'])
        self.assertNotIn('provides_userspace', result['injector'])

    def test_empty_consumer_list_omits_ordering_directive(self):
        self.injector['before'] = []
        self.assertNotIn('Before=', self.render_quadlet())

    def test_mig_and_sriov_use_automatic_runtime_dispatch(self):
        task = task_named('tasks/injector.yml',
                          'Select automatic NVIDIA runtime dispatch')
        prefix = self.environment.from_string(task['ansible.builtin.set_fact'][
            '_edpm_accel_drivers_runtime_prefix']).render(self.context)
        self.assertEqual("vendor_name == 'nvidia_gpu'", task['when'])
        self.assertIn('--exec-tool', prefix)
        self.context.update({
            '_edpm_accel_drivers_runtime_prefix': prefix,
            'index': 0, 'idx': 0, 'geometry': '1g.5gb',
            'bdf': '0000:01:00.0', 'vf0_bdf': '0000:01:00.1',
        })
        for filename in ('edpm_nvidia_mig_apply.service.j2',
                         'edpm_nvidia_sriov_manage.service.j2'):
            with self.subTest(filename=filename):
                rendered = self.environment.from_string(
                    (ROLE / 'templates' / filename).read_text()
                ).render(self.context)
                self.assertIn('After=edpm_accel_driver_nvidia_gpu.service',
                              rendered)
                self.assertIn('Requires=edpm_accel_driver_nvidia_gpu.service',
                              rendered)
                self.assertIn(prefix, rendered)

    def test_initramfs_presence_is_optional_only_for_image_supply(self):
        path = 'tasks/validate_initramfs.yml'
        name = 'Enforce the declared initramfs driver supply'
        self.context['_edpm_accel_drivers_initramfs_modules'] = []
        self.assertTrue(self.assertions_pass(path, name))
        self.context['_edpm_accel_drivers_initramfs_modules'] = ['nvidia.ko']
        self.assertFalse(self.assertions_pass(path, name))
        self.context['_edpm_accel_drivers_supply'] = 'image'
        self.assertTrue(self.assertions_pass(path, name))
        self.config['bootc']['require_initramfs_payload'] = True
        self.context['_edpm_accel_drivers_initramfs_modules'] = []
        self.assertFalse(self.assertions_pass(path, name))

    def test_initramfs_comparison_fails_on_stale_or_unreadable_payload(self):
        path = 'tasks/validate_initramfs_module.yml'
        name = 'Require a consistent image and initramfs driver payload'
        self.context['_edpm_accel_drivers_runtime_sha256'] = {
            'rc': 0, 'stdout': 'abc /lib/modules/test/nvidia.ko'}
        self.context['_edpm_accel_drivers_initramfs_sha256'] = {
            'rc': 0, 'stdout': 'abc -'}
        self.assertTrue(self.assertions_pass(path, name))
        payload = self.context['_edpm_accel_drivers_initramfs_sha256']
        payload['stdout'] = 'def -'
        self.assertFalse(self.assertions_pass(path, name))
        self.context['_edpm_accel_drivers_initramfs_sha256'] = {
            'rc': 1, 'stdout': 'abc -'}
        self.assertFalse(self.assertions_pass(path, name))

    def test_module_policy_errors_fail_validation(self):
        self.context['_edpm_accel_drivers_policy_result'] = {'rc': 1}
        self.context['_edpm_accel_drivers_module_policy'] = {
            'errors': ['nvidia: unexpected policy: module_blacklist']}
        self.assertFalse(self.assertions_pass(
            'tasks/validate_policy.yml',
            'Require module policy to match the declared driver use'))
        self.context['_edpm_accel_drivers_policy_result'] = {'rc': 0}
        self.context['_edpm_accel_drivers_module_policy'] = {'errors': []}
        self.assertTrue(self.assertions_pass(
            'tasks/validate_policy.yml',
            'Require module policy to match the declared driver use'))

    def test_partial_rpm_query_failure_cannot_hide_dkms(self):
        self.context['_edpm_accel_drivers_build_managers'] = {
            'rc': 1,
            'stdout_lines': ['dkms', 'package akmods is not installed'],
        }
        self.assertFalse(self.assertions_pass(
            'tasks/validate_bootc.yml',
            'Enforce the RHOSO prebuilt driver policy'))

    def test_new_defaults_have_matching_argument_specs(self):
        options = load_yaml('meta/argument_specs.yml')[
            'argument_specs']['main']['options']['edpm_accel_drivers'][
            'options']['bootc']['options']
        defaults = load_yaml('defaults/main.yml')['edpm_accel_drivers']
        defaults = defaults['bootc']
        for key, value in defaults.items():
            with self.subTest(key=key):
                self.assertIn(key, options)
                if isinstance(value, dict):
                    for child, child_value in value.items():
                        self.assertEqual(child_value,
                                         options[key]['options'][child][
                                             'default'])
                else:
                    self.assertEqual(value, options[key]['default'])

    def test_loaded_checks_and_userspace_selection_have_no_user_knobs(self):
        options = load_yaml('meta/argument_specs.yml')[
            'argument_specs']['main']['options']['edpm_accel_drivers'][
            'options']
        bootc = options['bootc']['options']
        for name in ('enabled', 'driver_supply', 'require_loaded_driver',
                     'injector', 'expected_driver_version'):
            self.assertNotIn(name, bootc)
        for vendor_name in ('nvidia_gpu', 'amd_gpu'):
            vendor = options['vendors']['options'][vendor_name]['options']
            injector = vendor['injector']['options']
            for name in ('provides_userspace', 'userspace_source', 'module',
                         'module_root', 'expected_vermagic', 'command',
                         'healthcheck', 'fabricmanager'):
                self.assertNotIn(name, injector)
            defaults = self.config['vendors'][vendor_name]
            self.assertEqual(defaults['expected_driver_version'],
                             vendor['expected_driver_version']['default'])
            for name, value in defaults['injector'].items():
                if name != 'image':
                    self.assertEqual(value, injector[name]['default'])

    def test_molecule_uses_delegated_driver(self):
        scenario = load_yaml('molecule/bootc_container/molecule.yml')
        self.assertEqual('delegated', scenario['driver']['name'])
        self.assertFalse(scenario['driver']['options']['managed'])


if __name__ == '__main__':
    unittest.main()
