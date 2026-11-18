#!/usr/bin/python3
"""Supply synthetic metadata while preserving RPM and initramfs inspection."""

import json
import os
import pathlib
import sys


root = pathlib.Path(os.environ['EDPM_ACCEL_TEST_ROOT'])
kernel = os.environ['EDPM_ACCEL_TEST_KERNEL']
configuration = json.loads((root / 'metadata.json').read_text())
arguments = sys.argv[1:]
tool = pathlib.Path(sys.argv[0]).name
if tool == 'uname' and arguments == ['-r']:
    print(kernel)
elif tool == 'modprobe' and arguments == ['--showconfig']:
    print(configuration.get('modprobe', ''))
elif tool == 'modinfo':
    if configuration.get('missing'):
        print('Fixture module is absent', file=sys.stderr)
        raise SystemExit(1)
    field = arguments[arguments.index('-F') + 1]
    filename = ('unowned.ko' if configuration.get('unowned') else 'nvidia.ko')
    values = {
        'filename': f'/usr/lib/modules/{kernel}/extra/{filename}',
        'version': configuration.get('version', '1.0'),
        'vermagic': configuration.get('vermagic', kernel + ' SMP preempt'),
        'sig_key': configuration.get('signature', 'fixture-signature'),
        'depends': '',
    }
    print(values[field])
elif tool == 'rpm':
    if arguments == ['-q', '--qf', '%{NAME}\n', 'dkms', 'akmods']:
        if configuration.get('dkms'):
            print('dkms')
        else:
            raise SystemExit(1)
    else:
        os.execv('/usr/bin/rpm', ['rpm', *arguments])
elif tool == 'bootc' and arguments == ['status', '--json']:
    print(json.dumps({'status': {
        'staged': {} if configuration.get('staged') else None,
        'booted': {'image': {
            'image': {'image': 'localhost/edpm-image-molecule'},
            'imageDigest': 'sha256:' + 'a' * 64}},
    }}))
else:
    (root / 'unexpected-command').write_text(tool + ' ' + ' '.join(arguments))
    raise SystemExit(99)
