"""Check that bootc failure cleanup never disrupts the running injector."""

import base64
import pathlib
import re
import unittest

import jinja2
import yaml


ROOT = pathlib.Path(__file__).resolve().parents[1]
TASKS = ROOT / 'roles' / 'edpm_accel_drivers' / 'tasks'


def load_tasks(name):
    return yaml.safe_load((TASKS / name).read_text())


def walk_tasks(tasks):
    for task in tasks:
        yield task
        for section in ('block', 'rescue', 'always'):
            yield from walk_tasks(task.get(section, []))


def named(tasks, name):
    return next(task for task in walk_tasks(tasks) if task.get('name') == name)


def failure_boundaries(tasks, handlers=()):
    for task in tasks:
        yield task.get('name', '<unnamed task>'), handlers
        if 'block' in task:
            yield from failure_boundaries(
                task['block'], handlers + tuple(task.get('rescue', [])))
        for action in ('ansible.builtin.import_tasks',
                       'ansible.builtin.include_tasks'):
            filename = task.get(action)
            if isinstance(filename, str) and (TASKS / filename).is_file():
                yield from failure_boundaries(load_tasks(filename), handlers)


class AcceleratorFailureCleanupTest(unittest.TestCase):
    def setUp(self):
        self.environment = jinja2.Environment(
            undefined=jinja2.StrictUndefined, keep_trailing_newline=True)
        self.environment.filters['bool'] = bool
        self.environment.filters['from_yaml'] = yaml.safe_load
        self.environment.filters['unique'] = (
            lambda values: list(dict.fromkeys(values)))
        self.environment.filters['combine'] = (
            lambda current, new: current | new)
        self.environment.filters['b64decode'] = (
            lambda value: base64.b64decode(value).decode())
        self.environment.filters['basename'] = (
            lambda value: pathlib.Path(value).name)
        self.environment.tests['search'] = (
            lambda value, pattern: re.search(pattern, value) is not None)
        self.environment.tests['match'] = (
            lambda value, pattern: re.match(pattern, value) is not None)

    def conditions_pass(self, task, context):
        conditions = task['when']
        if isinstance(conditions, str):
            conditions = [conditions]
        return all(self.environment.compile_expression(condition)(context)
                   for condition in conditions)

    def test_entry_points_do_not_catch_ordinary_failures(self):
        main = load_tasks('main.yml')
        self.assertEqual('deploy.yml', main[-1][
            'ansible.builtin.import_tasks'])
        playbook = yaml.safe_load(
            (ROOT / 'playbooks/accel_drivers.yml').read_text())
        self.assertEqual('osp.edpm.edpm_accel_drivers',
                         playbook[0]['tasks'][-1][
                             'ansible.builtin.import_role']['name'])
        for tasks in (main, playbook[0]['tasks'], load_tasks('deploy.yml')):
            for task in walk_tasks(tasks):
                self.assertNotIn('rescue', task)
                self.assertNotEqual('failure_handler.yml',
                                    task.get('ansible.builtin.include_tasks'))

    def test_explicit_handler_cleanup_requires_bootc_outside_check_mode(self):
        task = named(load_tasks('failure_handler.yml'),
                     'Disable only subsequent boots of managed injectors')
        for bootc in (True, False):
            for check_mode in (True, False):
                with self.subTest(bootc=bootc, check_mode=check_mode):
                    context = {'ansible_local': {'bootc': bootc},
                               'ansible_check_mode': check_mode}
                    self.assertEqual(bootc and not check_mode,
                                     self.conditions_pass(task, context))
        self.assertFalse(self.conditions_pass(
            task, {'ansible_check_mode': False}))

    def test_no_vendor_rejection_is_an_ordinary_assertion(self):
        requirement = named(load_tasks('setup_config.yml'),
                            'Require at least one vendor to be enabled')
        self.assertNotIn('register', requirement)
        assertion = requirement['ansible.builtin.assert']
        context = {'_edpm_accel_drivers_enabled_vendors': []}
        self.assertFalse(all(self.environment.compile_expression(check)(
            context) for check in assertion['that']))
        self.assertIn('omit accel-drivers', assertion['fail_msg'])
        self.assertNotIn('reboot', assertion['fail_msg'])
        matches = [handlers for name, handlers in failure_boundaries(
            load_tasks('main.yml')) if name == requirement['name']]
        self.assertEqual([()], matches)

    def test_only_selected_driver_blocks_call_the_handler(self):
        expected = {
            'validate_bootc.yml': 'Validate shared host driver prerequisites',
            'prepare_injector.yml':
                'Validate the ownership-checked vendor injector',
            'injector.yml': 'Deploy and validate the owned vendor injector',
            'validate_image.yml': 'Validate image-owned vendor drivers',
        }
        observed = {}
        handler_calls = 0
        for filename in TASKS.glob('*.yml'):
            for task in walk_tasks(load_tasks(filename.name)):
                if task.get('ansible.builtin.include_tasks') == (
                        'failure_handler.yml'):
                    handler_calls += 1
                for rescue in task.get('rescue', []):
                    if rescue.get('ansible.builtin.include_tasks') == (
                            'failure_handler.yml'):
                        self.assertNotIn(filename.name, observed)
                        observed[filename.name] = task['name']
                        self.assertEqual(1, len(task['rescue']))
                        self.assertNotIn('when', rescue)
                        inputs = rescue['vars']
                        self.assertEqual(filename.name == 'validate_bootc.yml',
                                         inputs['_edpm_accel_drivers_failure_'
                                                'include_registered'])
                        self.assertIn('_edpm_accel_drivers_failure_targets',
                                      inputs)
        self.assertEqual(expected, observed)
        self.assertEqual(len(expected), handler_calls)

    def test_failure_handling_has_no_mutable_scope_or_handled_flags(self):
        filenames = list(TASKS.glob('*.yml'))
        filenames.append(ROOT / 'playbooks/accel_drivers.yml')
        for filename in filenames:
            with self.subTest(filename=filename.name):
                text = filename.read_text()
                for variable in ('_edpm_accel_drivers_failure_scope',
                                 '_edpm_accel_drivers_failure_vendor',
                                 '_edpm_accel_drivers_failure_handled',
                                 '_edpm_accel_drivers_missing_vendor_failure'):
                    self.assertNotIn(variable, text)
        for filename in TASKS.glob('*.yml'):
            for task in walk_tasks(load_tasks(filename.name)):
                facts = task.get('ansible.builtin.set_fact', {})
                self.assertNotIn('_edpm_accel_drivers_failure_targets', facts)
                self.assertNotIn(
                    '_edpm_accel_drivers_failure_include_registered', facts)

    def test_failure_cleanup_has_no_runtime_service_operations(self):
        allowed = {'ansible.builtin.set_fact', 'ansible.builtin.include_tasks',
                   'ansible.builtin.fail', 'ansible.builtin.assert',
                   'ansible.builtin.slurp', 'ansible.builtin.stat',
                   'ansible.builtin.file', 'ansible.builtin.copy'}
        for filename in ('failure_handler.yml', 'failure_cleanup.yml',
                         'disable_boot_unit.yml'):
            for task in walk_tasks(load_tasks(filename)):
                for action in task:
                    if action.startswith('ansible.builtin.'):
                        self.assertIn(action, allowed, task['name'])
        text = (TASKS / 'disable_boot_unit.yml').read_text()
        for action in ('state: stopped', 'state: restarted', 'masked:',
                       'daemon_reload:', 'systemctl', 'podman'):
            self.assertNotIn(action, text)

    def test_shared_host_call_explicitly_adds_registered_injectors(self):
        block = named(load_tasks('validate_bootc.yml'),
                      'Validate shared host driver prerequisites')
        inputs = block['rescue'][0]['vars']
        registry = {'services': {
            'accel-drivers': {'containers': ['old_nvidia', 'amd_driver']},
            'nova': {'containers': ['nova_compute']}}}
        task = named(load_tasks('failure_cleanup.yml'),
                     'Select known injector unit names for cleanup')
        expression = task['ansible.builtin.set_fact'][
            '_edpm_accel_drivers_failure_unit_names']
        for remembered, expected in (
                ({}, ['old_nvidia', 'amd_driver']),
                ({'amd_gpu': 'amd_driver', 'nvidia_gpu': 'new_nvidia'},
                 ['old_nvidia', 'amd_driver', 'new_nvidia'])):
            context = {
                '_edpm_accel_drivers_failure_injectors': remembered,
                '_edpm_accel_drivers_failure_include_registered':
                    inputs['_edpm_accel_drivers_failure_include_registered'],
                '_edpm_accel_drivers_failure_registry': {
                    'content': base64.b64encode(
                        yaml.safe_dump(registry).encode()).decode()},
            }
            targets = inputs['_edpm_accel_drivers_failure_targets']
            context['_edpm_accel_drivers_failure_targets'] = (
                self.environment.compile_expression(targets.strip()[2:-2])(
                    context))
            state = task['vars']['_edpm_accel_drivers_registered_state']
            context['_edpm_accel_drivers_registered_state'] = (
                self.environment.compile_expression(state.strip()[2:-2])(
                    context))
            self.assertEqual(expected, self.environment.compile_expression(
                expression.strip()[2:-2])(context))
        self.assertEqual([], self.environment.compile_expression(
            expression.strip()[2:-2])({}))

    def test_cleanup_does_not_scan_or_read_quadlet_contents(self):
        tasks = load_tasks('failure_cleanup.yml')
        for task in walk_tasks(tasks):
            self.assertNotIn('ansible.builtin.find', task)
        unit_tasks = list(walk_tasks(load_tasks('disable_boot_unit.yml')))
        for task in unit_tasks:
            self.assertNotIn('ansible.builtin.find', task)
            self.assertNotIn('ansible.builtin.slurp', task)
        self.assertEqual('{{ _edpm_accel_drivers_failure_unit_names }}',
                         tasks[-1]['loop'])
        self.assertNotIn('when', tasks[-1])
        self.assertFalse(named(unit_tasks,
                               'Inspect the known injector Quadlet directly')[
            'ansible.builtin.stat']['get_checksum'])

    def test_vendor_handler_calls_never_add_registry_peers(self):
        tasks = load_tasks('failure_cleanup.yml')
        target_task = named(tasks,
                            'Select known injector unit names for cleanup')
        expression = target_task['ansible.builtin.set_fact'][
            '_edpm_accel_drivers_failure_unit_names']
        evaluate = self.environment.compile_expression(
            expression.strip()[2:-2])
        for filename in ('prepare_injector.yml', 'injector.yml',
                         'validate_image.yml'):
            block = next(task for task in load_tasks(filename)
                         if 'rescue' in task)
            inputs = block['rescue'][0]['vars']
            for vendor, expected in (('nvidia_gpu', ['nvidia_driver']),
                                     ('amd_gpu', ['amd_driver']),
                                     ('unknown', [])):
                with self.subTest(filename=filename, vendor=vendor):
                    context = {
                        'vendor_name': vendor,
                        '_edpm_accel_drivers_failure_injectors': {
                            'nvidia_gpu': 'nvidia_driver',
                            'amd_gpu': 'amd_driver'},
                        '_edpm_accel_drivers_failure_include_registered':
                            inputs['_edpm_accel_drivers_failure_'
                                   'include_registered'],
                        '_edpm_accel_drivers_registered_state': {'services': {
                            'accel-drivers': {
                                'containers': ['other_driver']}}},
                    }
                    targets = inputs['_edpm_accel_drivers_failure_targets']
                    context['_edpm_accel_drivers_failure_targets'] = (
                        self.environment.compile_expression(
                            targets.strip()[2:-2])(context))
                    self.assertEqual(expected, evaluate(context))
                    for name in ('Inspect the EDPM deployment registry',
                                 'Read registered accelerator injector names'):
                        self.assertFalse(self.conditions_pass(
                            named(tasks, name), context))

    def test_reporting_and_runtime_failures_have_no_inhibition_handler(self):
        ordinary_tasks = [
            'Validate NVIDIA runtime tools before configuring MIG',
            'Require prebuilt NVIDIA runtime tools',
            'Configure MIG partitioning on NVIDIA GPU',
            'Collect GPU BDFs',
            'Record the successfully started injector identity',
            'Select automatic NVIDIA runtime dispatch',
            'Preserve the prepared vendor injector and its policy evidence',
            "Record the image module's owning RPM",
            'Retain this image vendor policy evidence',
        ]
        ordinary_tasks.extend(task['name']
                              for task in load_tasks('report.yml'))
        boundaries = list(failure_boundaries(load_tasks('main.yml')))
        for task_name in ordinary_tasks:
            with self.subTest(task=task_name):
                matches = [handlers for name, handlers in boundaries
                           if name == task_name]
                self.assertTrue(matches)
                self.assertTrue(all(not handlers for handlers in matches))

    def test_selected_checks_keep_explicit_cleanup_boundaries(self):
        protected = {
            'Identify the running kernel': True,
            'Enforce the RHOSO prebuilt driver policy': True,
            'Validate the current vendor injector declaration': False,
            'Require successful readiness of the owned injector': False,
            'Require RPM-owned module provenance': False,
        }
        boundaries = list(failure_boundaries(load_tasks('main.yml')))
        for task_name, registered in protected.items():
            with self.subTest(task=task_name):
                matches = [handlers for name, handlers in boundaries
                           if name == task_name]
                self.assertEqual(1, len(matches))
                self.assertEqual(1, len(matches[0]))
                self.assertEqual('failure_handler.yml', matches[0][0][
                    'ansible.builtin.include_tasks'])
                self.assertEqual(registered, matches[0][0]['vars'][
                    '_edpm_accel_drivers_failure_include_registered'])

    def test_new_ordinary_tasks_need_no_failure_scope_reset(self):
        tasks = load_tasks('injector.yml')
        tasks.append({'name': 'New unrelated work',
                      'ansible.builtin.fail': {'msg': 'ordinary failure'}})
        self.assertEqual(('New unrelated work', ()),
                         list(failure_boundaries(tasks))[-1])

    def test_runtime_tasks_never_call_the_inhibition_handler(self):
        for filename in TASKS.glob('*.yml'):
            if (filename.name.startswith('nvidia_mig')
                    or filename.name == 'runtime_preflight.yml'):
                with self.subTest(filename=filename.name):
                    self.assertNotIn('failure_handler', filename.read_text())

    def test_failure_message_requests_reboot_only_for_inhibited_units(self):
        message = load_tasks('failure_handler.yml')[-1][
            'ansible.builtin.fail']['msg']
        template = self.environment.from_string(message)
        context = {'_edpm_accel_drivers_failure_message': 'Invalid input',
                   '_edpm_accel_drivers_boot_disabled_units': [],
                   '_edpm_accel_drivers_cleanup_errors': []}
        self.assertIn('Invalid input', template.render(context))
        self.assertNotIn('reboot', template.render(context))
        context['_edpm_accel_drivers_boot_disabled_units'] = [
            'edpm_failed_amd.service']
        rendered = template.render(context)
        self.assertIn('edpm_failed_amd.service', rendered)
        self.assertIn('reboot', rendered)

    def test_only_the_ownership_map_is_reset_at_role_entry(self):
        reset = load_tasks('main.yml')[0]['ansible.builtin.set_fact']
        self.assertEqual({'_edpm_accel_drivers_failure_injectors': {}}, reset)

    def test_vendor_targets_are_remembered_only_after_ownership_checks(self):
        tasks = list(walk_tasks(load_tasks('prepare_injector.yml')))
        names = [task['name'] for task in tasks]
        remembered = 'Remember the ownership-checked vendor injector for '
        remembered += 'failure cleanup'
        for guard in ('Validate the current vendor injector unit name',
                      'Require exclusive injector container-name ownership',
                      'Preserve a Quadlet owned by another role',
                      'Preserve static units outside the injector '
                      'Quadlet lifecycle'):
            self.assertLess(names.index(guard), names.index(remembered))
        self.assertLess(names.index(remembered), names.index(
            'Validate the current vendor injector declaration'))
        expression = named(tasks, remembered)['ansible.builtin.set_fact'][
            '_edpm_accel_drivers_failure_injectors']
        context = {'_edpm_accel_drivers_failure_injectors': {}}
        for vendor, unit in (('nvidia_gpu', 'nvidia_driver'),
                             ('amd_gpu', 'amd_driver')):
            context.update(vendor_name=vendor,
                           _edpm_accel_drivers_injector={'unit_name': unit})
            context['_edpm_accel_drivers_failure_injectors'] = (
                self.environment.compile_expression(expression.strip()[2:-2])(
                    context))
        self.assertEqual({'nvidia_gpu': 'nvidia_driver',
                          'amd_gpu': 'amd_driver'},
                         context['_edpm_accel_drivers_failure_injectors'])

    def test_known_unit_names_are_path_safe_before_filesystem_access(self):
        tasks = load_tasks('disable_boot_unit.yml')[0]['block']
        self.assertEqual('Require a path-safe known injector name',
                         tasks[0]['name'])
        checks = tasks[0]['ansible.builtin.assert']['that']
        for unit, expected in (('accel_driver_nvidia_gpu', True),
                               ('custom-amd', True), ('../nova', False),
                               ('edpm_nova', False), ('nova.service', False),
                               ('driver\nOther=value', False), (None, False)):
            with self.subTest(unit=unit):
                context = {'_edpm_accel_drivers_failure_unit': unit}
                self.assertEqual(expected, all(
                    self.environment.compile_expression(check)(context)
                    for check in checks))

    def test_dropin_paths_are_derived_from_each_known_vendor_name(self):
        task = load_tasks('disable_boot_unit.yml')[0]
        copy_task = named(task['block'], 'Disable future boot activation '
                          'without touching the running unit')
        for unit in ('accel_driver_nvidia_gpu', 'custom_amd'):
            context = {'_edpm_accel_drivers_failure_unit': unit,
                       'edpm_container_standalone_quadlet_dir': '/quadlets'}
            for key, value in task['vars'].items():
                context[key] = self.environment.from_string(value).render(
                    context)
            target = self.environment.from_string(
                copy_task['ansible.builtin.copy']['dest']).render(context)
            self.assertEqual('/quadlets/edpm_' + unit
                             + '.container.d/99-edpm-accel-failure.conf',
                             target)
            content = self.environment.from_string(
                copy_task['ansible.builtin.copy']['content']).render(context)
            self.assertIn('/run/edpm-accel-drivers/edpm_' + unit + '.allow',
                          content)

    def test_missing_quadlets_are_skipped_and_symlinks_are_rejected(self):
        tasks = load_tasks('disable_boot_unit.yml')
        block = named(tasks, 'Inhibit future boots only when the known '
                      'injector exists')
        for exists in (True, False):
            context = {'_edpm_accel_drivers_failure_quadlet_stat': {
                'stat': {'exists': exists}}}
            self.assertEqual(exists, self.conditions_pass(block, context))
        regular = named(tasks, 'Require a regular known injector Quadlet')
        for stat, expected in (({'isreg': True, 'islnk': False}, True),
                               ({'isreg': False, 'islnk': True}, False),
                               ({'isreg': False}, False)):
            context = {'_edpm_accel_drivers_failure_quadlet_stat':
                       {'stat': stat}}
            self.assertEqual(expected, all(
                self.environment.compile_expression(check)(context)
                for check in regular['ansible.builtin.assert']['that']))

    def test_dropin_clears_boot_links_and_blocks_later_dependency_starts(self):
        tasks = load_tasks('disable_boot_unit.yml')
        task = named(tasks, 'Disable future boot activation without '
                     'touching the running unit')
        text = self.environment.from_string(
            task['ansible.builtin.copy']['content']).render(
                _edpm_accel_drivers_failure_stem='edpm_accel_driver')
        self.assertIn('WantedBy=\n', text)
        self.assertIn('RequiredBy=\n', text)
        self.assertIn('Alias=\n', text)
        self.assertIn('ConditionPathExists=/run/edpm-accel-drivers/'
                      'edpm_accel_driver.allow\n', text)
        self.assertNotIn('[Service]', text)

    def test_current_boot_permission_is_created_before_inhibition(self):
        tasks = list(walk_tasks(load_tasks('disable_boot_unit.yml')))
        names = [task['name'] for task in tasks]
        permission = names.index('Preserve current-boot starts when first '
                                 'inhibiting future boots')
        inhibition = names.index('Disable future boot activation without '
                                 'touching the running unit')
        self.assertLess(permission, inhibition)
        self.assertFalse(tasks[permission]['ansible.builtin.copy']['force'])

    def test_repeated_failure_does_not_reenable_an_inhibited_later_boot(self):
        task = named(load_tasks('disable_boot_unit.yml'),
                     'Preserve current-boot starts when first '
                     'inhibiting future boots')
        for exists in (True, False):
            context = {'_edpm_accel_drivers_failure_override': {
                'stat': {'exists': exists}}}
            self.assertEqual(not exists, self.conditions_pass(task, context))

    def test_original_failure_is_preserved_and_no_log_is_respected(self):
        task = load_tasks('failure_handler.yml')[0]
        message = task['ansible.builtin.set_fact'][
            '_edpm_accel_drivers_failure_message']
        template = self.environment.from_string(message)
        context = {'ansible_failed_task': {'name': 'Original task'},
                   'ansible_failed_result': {'msg': 'original failure'}}
        self.assertIn('original failure', template.render(context))
        context['ansible_failed_task']['no_log'] = True
        self.assertNotIn('original failure', template.render(context))
        self.assertIn('suppressed', template.render(context))

    def test_cleanup_failure_cannot_make_the_deployment_succeed(self):
        tasks = load_tasks('failure_handler.yml')
        cleanup = named(tasks, 'Disable only subsequent boots of managed '
                        'injectors')
        self.assertIn('rescue', cleanup)
        self.assertIn('ansible.builtin.fail', tasks[-1])
        self.assertIn('_edpm_accel_drivers_failure_message',
                      tasks[-1]['ansible.builtin.fail']['msg'])
        self.assertIn('rescue', load_tasks('disable_boot_unit.yml')[0])

    def test_retry_restores_only_after_validation_without_restarting(self):
        tasks = list(walk_tasks(load_tasks('injector.yml')))
        names = [task['name'] for task in tasks]
        restore = names.index(
            'Restore injector boot activation after successful validation')
        self.assertLess(names.index(
            'Validate the injector module and dependency policy'), restore)
        self.assertLess(restore, names.index(
            'Deploy the driver enablement service through EDPM'))
        restore_tasks = load_tasks('restore_boot_activation.yml')
        self.assertEqual({'daemon_reload': True},
                         restore_tasks[1]['ansible.builtin.systemd'])
        path = restore_tasks[0]['ansible.builtin.file']['path']
        self.assertTrue(path.endswith('/99-edpm-accel-failure.conf'))
        self.assertIn('/run/edpm-accel-drivers/',
                      restore_tasks[2]['ansible.builtin.file']['path'])


if __name__ == '__main__':
    unittest.main()
