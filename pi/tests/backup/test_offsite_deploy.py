"""Exercise the timer's installed entry point and both guarded deployment profiles."""
import configparser
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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
        self.assertEqual(timer['Timer']['OnUnitInactiveSec'], '15min')
        self.assertEqual(timer['Timer']['OnCalendar'], 'hourly')
        self.assertEqual(timer['Timer']['Unit'], UNIT + '.service')
        self.assertEqual(timer['Install']['WantedBy'], 'timers.target')
        service = unit('service')['Service']
        self.assertEqual(service['Type'], 'exec')
        self.assertEqual(service['ExecStart'], COMMAND + 'offsite_backup.sh scheduled --remote')
        self.assertEqual(service.get('Restart', 'no'), 'no')
        self.assertNotIn('SuccessExitStatus', service)
        self.assertEqual(service['KillMode'], 'mixed')
        self.assertEqual(service['TimeoutStopSec'], '120s')
        self.assertEqual(service['RuntimeMaxSec'], '48h')

    def test_actual_condition_maps_only_explicit_refusal_to_skip(self):
        condition = unit('service')['Service']['ExecCondition']
        self.assertEqual(condition, COMMAND + 'offsite_ready.sh')
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            wrapper = root / Path(condition).name
            shutil.copy2(BACKUP / wrapper.name, wrapper)
            launcher = root / 'offsite_backup.sh'
            launcher.write_text('#!/bin/bash\n[[ $# == 1 && $1 == schedule-ready ]] || exit 42\nexit "$OUTCOME"\n')
            launcher.chmod(0o700)
            for code, expected in [(0, 0), (75, 1), (1, 255), (2, 255), (137, 255), (255, 255), (None, 255)]:
                with self.subTest(code=code):
                    if code is None:
                        launcher.unlink()
                    result = subprocess.run(['/bin/bash', '-e', str(wrapper)], cwd=root.parent,
                                            env={'OUTCOME': str(code)}, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, expected, result.stderr)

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
