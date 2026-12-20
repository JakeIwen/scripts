"""Disposable SMB command doubles and a private clock for the scheduled entry point."""
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import replace
import fcntl
import io
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import backup_priority
import backup_settings
from offsite_backup import main
from offsite_control import control_path, read_control, save_control
from offsite_remote import remote_commands
from offsite_repository import Commands, durable_json
import offsite_schedule as schedule
import offsite_schedule_state as state
from pi.tests.backup.offsite_remote_fixtures import SmbFixture
from pi.tests.backup.offsite_unlimited_fixtures import GuardCommands, PIN


class Clock:
    def __init__(self):
        self.wall = 1_760_000_000
        self.elapsed = 0
        self.hour = 13

    def time(self):
        return self.wall

    def monotonic(self):
        return self.elapsed

    def localtime(self):
        return SimpleNamespace(tm_hour=self.hour)

    def advance(self, seconds):
        self.wall += seconds
        self.elapsed += seconds


class ScheduledCase(unittest.TestCase):
    def setUp(self):
        self.f = f = SmbFixture()
        self.addCleanup(f.close)
        prepared = f.prepare_replayed()
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        f.sources()
        self.cfg = f.cfg
        self.enterContext(patch.dict(os.environ, f.env))
        self.enterContext(patch('offsite_repository.block_device_number', return_value=f.cfg.mount_root.stat().st_dev))
        self.clock = Clock()
        for module in (schedule, state):
            self.enterContext(patch.object(module, 'time', self.clock))
        self.stamp = f.root / 'next-check'
        self.enterContext(patch.object(schedule, 'NEXT_CHECK', self.stamp))
        self.synchronized = f.root / 'synchronized'
        self.synchronized.touch()
        self.enterContext(patch.object(schedule, 'SYNCHRONIZED', self.synchronized))
        self.priority = f.root / 'priority'
        self.priority.mkdir(mode=0o700)
        self.enterContext(patch.object(backup_priority, 'DIRECTORY', self.priority))
        self.jobs = {k: replace(job, directory=f.root / k.value) for k, job in backup_priority.JOBS.items()}
        for job in self.jobs.values():
            job.directory.mkdir(mode=0o700)
        self.enterContext(patch.object(backup_priority, 'JOBS', self.jobs))
        self.window = {'disk.start': 3, 'disk.end': 9}
        self.enterContext(patch.object(backup_settings, 'effective', return_value=self.window))
        self.opt = {'schema': 1, 'label': f.label, 'repo_id': f.marker()['repo_id'], 'enabled': True,
                    'enabled_at': self.clock.time(), 'ssid': PIN}
        durable_json(f.cfg.state / state.SCHEDULE, self.opt)
        self.control_path = control_path(self.cfg, f.label)
        save_control(self.cfg, {'schema': 1, 'label': f.label, 'repo_id': self.opt['repo_id'],
                                'paused': False, 'sources': list(f.cfg.sources())})
        self.ledger = f.cfg.state / state.PROGRESS
        self.probes = GuardCommands(f)
        self.on_command = None
        self.calls = []
        execute = Commands.run

        def run(commands, name, *args, **kwargs):
            self.calls.append((name, args))
            if self.on_command:
                self.on_command(commands, name, args)
            if name in remote_commands():
                commands.allowed()
                return self.probes.run(name, *args, **kwargs)
            return execute(commands, name, *args, **kwargs)

        self.enterContext(patch.object(Commands, 'run', run))
        # This process already holds the fixture job lock. The launcher, real descriptor
        # admission and snapshot-only import path have separate subprocess coverage.
        self.enterContext(patch('offsite_backup.admit', side_effect=lambda cfg, prepare: f.locks()))

    @contextmanager
    def idle(self):
        fcntl.flock(self.f.job_fd, fcntl.LOCK_UN)
        try:
            yield
        finally:
            fcntl.flock(self.f.job_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def cli(self, *args, expected=0):
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            rc = main(args, config=self.cfg)
        self.assertEqual(expected, rc, log.getvalue())
        self.assertNotIn(PIN, log.getvalue())
        self.assertNotIn(self.f.transport['password'], log.getvalue())
        return log.getvalue()

    def ready(self, expected=0):
        with self.idle():
            return self.cli('schedule-ready', expected=expected)

    def condition(self, expected=0):
        with self.idle():
            return self.cli('schedule-condition', expected=expected)

    def tick(self, expected=0):
        return self.cli('scheduled', '--remote', expected=expected)

    def progress(self):
        return state.load_progress(self.cfg, self.opt)

    def only_due(self, name):
        progress = self.progress()
        for key, row in progress['sources'].items():
            if key != name:
                row.update(last_ok=self.clock.time(), receipt='e' * 64)
        state.save_progress(self.cfg, self.opt, progress)

    def control(self):
        return read_control(self.cfg, self.f.label)

    def pause(self):
        return save_control(self.cfg, self.control(), paused=True)

    def status(self):
        return json.loads((self.cfg.state / 'status.json').read_text())

    def named(self, name):
        return [args for command, args in self.calls if command == name]
