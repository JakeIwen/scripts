"""Exercise the timer's installed entry point and both guarded deployment profiles."""
import configparser
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

from offsite_config import FROZEN_IMPLEMENTATION


PI = Path(__file__).resolve().parents[2]
BACKUP = PI / 'scripts/backup'
UNIT = 'vanpi-offsite-auto'
COMMAND = '/home/pi/scripts/backup/'


def unit(suffix, directory=PI / 'services'):
    config = configparser.ConfigParser(strict=False, interpolation=None)
    with (directory / f'{UNIT}.{suffix}').open() as stream:
        config.read_file(stream)
    return config


class OffsiteUnitTests(unittest.TestCase):
    def test_timer_rearms_even_if_first_start_is_skipped_and_uses_one_service(self):
        timer = unit('timer')
        self.assertEqual(timer['Timer']['OnBootSec'], '5min')
        self.assertEqual(timer['Timer']['OnUnitInactiveSec'], '1min')
        self.assertEqual(timer['Timer']['AccuracySec'], '5s')
        self.assertEqual(timer['Timer']['OnCalendar'], 'hourly')
        self.assertEqual(timer['Timer']['Unit'], UNIT + '.service')
        self.assertEqual(timer['Install']['WantedBy'], 'timers.target')
        service = unit('service')['Service']
        self.assertEqual(service['Type'], 'exec')
        self.assertEqual(service['ExecStart'], COMMAND + 'offsite_backup.sh scheduled --remote')
        self.assertEqual(service.get('Restart', 'no'), 'no')
        self.assertNotIn('SuccessExitStatus', service)
        self.assertEqual(service['RuntimeDirectory'], UNIT.removesuffix('-auto'))
        self.assertEqual(service['RuntimeDirectoryMode'], '0700')
        self.assertEqual(service['RuntimeDirectoryPreserve'], 'yes')
        self.assertEqual(service['KillMode'], 'mixed')
        self.assertEqual(service['TimeoutStopSec'], '120s')
        self.assertEqual(service['RuntimeMaxSec'], '48h')

    def test_actual_condition_maps_only_explicit_refusal_to_skip(self):
        condition = unit('service')['Service']['ExecCondition']
        self.assertEqual(condition, COMMAND + 'offsite_ready.sh')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wrapper = root / Path(condition).name
            wrapper.write_text((BACKUP / wrapper.name).read_text().replace(
                '/run/vanpi-offsite/next-check', str(root / 'next-check')))
            launcher = root / 'offsite_backup.sh'
            launcher.write_text('#!/bin/bash\n[[ $# == 1 && $1 == schedule-condition ]] || exit 42\nexit "$OUTCOME"\n')
            launcher.chmod(0o700)
            for code, expected in [(0, 0), (75, 1), (1, 255), (2, 255), (137, 255), (255, 255), (None, 255)]:
                with self.subTest(code=code):
                    if code is None:
                        launcher.unlink()
                    result = subprocess.run(['/bin/bash', '-e', str(wrapper)], cwd=root.parent,
                                            env={'OUTCOME': str(code)}, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, expected, result.stderr)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Pi Bash provides the builtin epoch formatter')
    def test_stamp_gate_starts_no_launcher_until_valid_floor_is_due(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            stamp = root / 'next-check'
            wrapper = root / 'offsite_ready.sh'
            # Exercise the production Bash gate without needing root or /run.
            wrapper.write_text((BACKUP / wrapper.name).read_text()
                               .replace('/run/vanpi-offsite/next-check', str(stamp))
                               .replace('EUID == 0', f'EUID == {os.geteuid()}'))
            launcher = root / 'offsite_backup.sh'
            launcher.write_text('#!/bin/bash\nprintf "%s\\n" "$1"\nexit 75\n')
            launcher.chmod(0o700)
            now = int(time.time())
            soon = str(now + 600).encode()
            for data, skipped in ((None, False), (soon + b'\n', True), (b'00' + soon, True),
                                  (str(now - 5).encode(), False), (str(now + 1200).encode(), False),
                                  (b'0' * 15 + soon, False), (b'+' + soon, False), (b'\x00' + soon, False),
                                  (soon + b'\n\n', False), (soon + b'\n33', False), (b'$(false)', False),
                                  ('１２３'.encode(), False)):
                with self.subTest(data=data):
                    if data is not None:
                        stamp.write_bytes(data)
                    result = subprocess.run(['/bin/bash', str(wrapper)], capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 1, result.stderr)
                    self.assertEqual(result.stdout, b'' if skipped else b'schedule-condition\n')
            target = root / 'foreign'
            target.write_bytes(soon)
            stamp.unlink()
            stamp.symlink_to(target)
            result = subprocess.run(['/bin/bash', str(wrapper)], capture_output=True, timeout=10)
            self.assertEqual(result.stdout, b'schedule-condition\n')

    def test_both_profiles_use_reviewed_predecessors_and_keep_live_adapters_out_of_snapshot(self):
        frozen = {'offsite_schedule.py', 'offsite_schedule_state.py', 'offsite_unlimited.py'}
        live = {'offsite_ready.sh', 'offsite_watchdog.py'}
        self.assertEqual({name for name in frozen | live if 'backup/' + name in FROZEN_IMPLEMENTATION}, frozen)
        for profile in ('pi', 'tm'):
            result = subprocess.run(['/bin/bash', '-c', '. "$1"; local_backup_plan "$2"', 'plan',
                                     str(BACKUP / 'backup_deploy_plan.sh'), profile],
                                    text=True, capture_output=True, check=True)
            rows = [line.split('|') for line in result.stdout.splitlines()]
            for name in frozen | live:
                self.assertIn(['pi/scripts/backup/' + name, COMMAND + name, 'revision', 'pi:pi', '750', 'new'], rows)
            for name in (UNIT + '.timer', UNIT + '.service'):
                self.assertIn(['pi/services/' + name, '/etc/systemd/system/' + name,
                               'revision', 'root:root', '644', 'new'], rows)

    @unittest.skipUnless(sys.platform.startswith('linux'), 'unit verification requires Linux systemd-analyze')
    def test_staged_units_verify_before_first_install_without_live_scripts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ('services/' + UNIT + '.service', 'services/' + UNIT + '.timer',
                         'scripts/backup/offsite_ready.sh', 'scripts/backup/offsite_backup.sh'):
                target = root / 'pi' / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(PI / name, target)
            result = subprocess.run(['/bin/bash', '-c', '. "$1"; local_backup_verify_offsite_units "$2" /usr/bin/systemd-analyze',
                                     'verify', str(PI / 'backup_local_deploy.sh'), directory],
                                    text=True, capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            for key in ('ExecCondition', 'ExecStart'):
                executable = unit('service', root / 'verify-offsite')['Service'][key].split()[0]
                self.assertEqual(Path(executable).parent, root / 'pi/scripts/backup')
                self.assertTrue(os.access(executable, os.X_OK))
