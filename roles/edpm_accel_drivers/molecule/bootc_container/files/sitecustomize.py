"""Expose synthetic sysfs only to the disposable injector's policy process."""

import os
import pathlib
import subprocess
import sys


unit = os.environ.get('EDPM_ACCEL_TEST_UNIT', '')
if unit and pathlib.Path(sys.argv[0]).name == unit + '-policy.py':
    original_exists = pathlib.Path.exists
    original_read_text = pathlib.Path.read_text

    def module_version():
        result = subprocess.run(
            ['podman', 'exec', unit, 'cat', '/run/edpm-driver-ready'],
            capture_output=True, text=True, timeout=10, check=False)
        if result.returncode:
            raise FileNotFoundError('Synthetic module is absent')
        return result.stdout

    def module_exists(path):
        if str(path) == '/sys/module/nvidia':
            try:
                module_version()
                return True
            except FileNotFoundError:
                return False
        return original_exists(path)

    def read_module(path, *arguments, **keywords):
        if str(path) == '/sys/module/nvidia/version':
            return module_version()
        return original_read_text(path, *arguments, **keywords)

    pathlib.Path.exists = module_exists
    pathlib.Path.read_text = read_module
