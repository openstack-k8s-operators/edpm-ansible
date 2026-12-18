"""Replace kernel observations only in the disposable scenario helpers."""

import os
import pathlib
import sys


root = os.environ.get('EDPM_ACCEL_TEST_ROOT')
script = pathlib.Path(sys.argv[0]).name
if root and (script in ('module_policy.py', 'retirement.py',
                        'accel-driver-retirement.py')
             or script.endswith('-policy.py')):
    original_new = pathlib.Path.__new__
    original_init = pathlib.PurePath.__init__
    mappings = {
        '/sys/module': root + '/sys/module',
        '/sys/bus/pci/devices': root + '/sys/pci',
        '/sys/bus/mdev/devices': root + '/sys/mdev',
        '/proc/cmdline': root + '/cmdline',
        '/proc/sys/kernel/random/boot_id': root + '/boot-id',
    }

    def mapped(arguments):
        return tuple(mappings.get(str(value), value) for value in arguments)

    def fixture_new(cls, *arguments, **keywords):
        return original_new(cls, *mapped(arguments), **keywords)

    def fixture_init(self, *arguments):
        original_init(self, *mapped(arguments))

    pathlib.Path.__new__ = staticmethod(fixture_new)
    if sys.version_info >= (3, 12):
        pathlib.PurePath.__init__ = fixture_init
    kernel = os.environ.get('EDPM_ACCEL_TEST_KERNEL')
    if kernel:
        original_uname = os.uname

        def fixture_uname():
            values = list(original_uname())
            values[2] = kernel
            return os.uname_result(values)

        os.uname = fixture_uname
