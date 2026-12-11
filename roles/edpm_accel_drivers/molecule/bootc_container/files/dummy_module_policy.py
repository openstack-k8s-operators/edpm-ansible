"""Provide synthetic loaded-module metadata only for the dummy service."""

import importlib.util
import json
import pathlib
import sys


helper_path = pathlib.Path(sys.argv[1])
sys.argv = sys.argv[1:]
policy_path = pathlib.Path(sys.argv[sys.argv.index('--spec-file') + 1])
specification = json.loads(policy_path.read_text())
module_spec = importlib.util.spec_from_file_location(
    'module_policy', helper_path)
helper = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(helper)


def dummy_loaded_module(name):
    if name != specification['injector_module']:
        raise ValueError('Unexpected dummy module')
    return helper.run_command([
        'podman', 'exec', specification['injector']['unit_name'],
        'cat', '/run/edpm-driver-ready']).strip()


helper.loaded_module = dummy_loaded_module
raise SystemExit(helper.main())
