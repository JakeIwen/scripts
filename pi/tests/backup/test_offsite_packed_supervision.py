"""Supervise real restic output streams without a remote host or real backup data."""

import json
import os
import signal
import time
import tracemalloc
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import offsite_dashboard
import offsite_remote
import offsite_repository
import offsite_run
from offsite_config import REMOTE_CONSUMER, STOP_SECONDS, Result
from offsite_fixtures import command_double
from offsite_remote import RemoteRepository
from offsite_remote_fixtures import RemoteFixture
from offsite_repository import Commands, Interrupted, records
from offsite_run import Backup
from offsite_unlimited_fixtures import GuardCommands


SOURCE = 'exfat512'
BATCHES = 4
INTERRUPT_AT = 2
GUARD_PERIOD = 0.01
PEAK_SLACK = 512 * 1024  # Pipe chunk and subprocess allocation noise, not per-item storage.
DENIAL = 'held on a metered or unknown network'

# The alarm is a watchdog for a broken reader, including one that stops draining
# the pipe. The child can complete normally only after every batch is admitted.
STREAM_CHILD = '''
import json
import os
from pathlib import Path
import signal
import sys
import time

if sys.argv[-2:] == ['cat', 'config']:
    print(json.dumps({'id': os.environ['PACKED_REPO_ID']}))
    sys.exit(0)
if 'backup' not in sys.argv or '--json' not in sys.argv:
    sys.exit(99)

root = Path(os.environ['PACKED_STREAM_ROOT'])
count, batches = map(int, os.environ['PACKED_STREAM_SIZE'].split(':'))
signal.alarm(8)
(root / 'child.pid').write_text(str(os.getpid()))
item = {'message_type': 'verbose_status', 'action': 'new', 'data_size_in_repo': 7,
        'metadata_size_in_repo': 3, 'item': '/' + 'x' * 512}
for batch in range(1, batches + 1):
    for n in range(count):
        sys.stdout.write(json.dumps(dict(item, item=item['item'] + f'/{batch}/{n}')) + '\\n')
    print(json.dumps({'message_type': 'status', 'bytes_done': batch}), flush=True)
    gate = root / f'guard-{batch}'
    while not gate.exists():
        if os.environ['PACKED_STREAM_STOP_BATCH'] == str(batch):
            # Keep the pipe active after the parent gets TERM. There is no EOF
            # with which a broken reader could accidentally pass the stop test.
            print(json.dumps(item), flush=True)
        time.sleep(0.002)
(root / 'stream-complete').touch()
sys.exit(3)
'''


class StreamCommands(GuardCommands):
    def __init__(self, fixture, stream):
        # GuardCommands also serves the SMB fixture, which exposes the transport as an attribute.
        super().__init__(SimpleNamespace(cfg=fixture.cfg, locks=fixture.locks, label=fixture.label,
                                         transport=offsite_remote.transport_config(fixture.remote_config)))
        self.stream = stream

    def run(self, name, *args, **kwargs):
        if name not in ('uplink', 'metered', 'tailscale', 'route'):
            return Commands.run(self, name, *args, **kwargs)
        batch = self.stream.batch
        if name == 'metered' and args == ('admit', REMOTE_CONSUMER) and batch > len(self.stream.admitted):
            if batch == self.stream.deny_at:
                self.admit = {'allowed': False, 'reason': DENIAL}
        reply = super().run(name, *args, **kwargs)
        # Each new batch can be released only by a real in-flight guard reaching
        # the last external probe. Count batches, not duplicate admission checks.
        if name == 'route' and batch > len(self.stream.admitted):
            self.stream.admitted.append(batch)
            (self.stream.root / f'guard-{batch}').touch()
        return reply


class Stream:
    def __init__(self, fixture, count, *, deny_at=None, stop_at=None):
        self.root = fixture.root
        self.batch = 0
        self.deny_at, self.stop_at = deny_at, stop_at
        self.stopped_at = None
        self.admitted = []
        self.status_saves = []
        self.history_saves = 0
        self.reader_clock = 100.0
        self.env = {**fixture.env,
                    'PACKED_REPO_ID': records(fixture.cfg)['repos'][fixture.label]['repo_id'],
                    'PACKED_STREAM_ROOT': str(self.root), 'PACKED_STREAM_SIZE': f'{count}:{BATCHES}',
                    'PACKED_STREAM_STOP_BATCH': str(stop_at)}
        child = fixture.bin / 'stream-restic'
        os.link(command_double(STREAM_CHILD), child)
        fixture.cfg.commands['restic'] = str(child)
        self.commands = StreamCommands(fixture, self)
        self.repo = RemoteRepository(fixture.cfg, self.commands, fixture.label)

    def save_status(self, path, state):
        batch = state['bytes_done']
        self.status_saves.append((batch, state.get('packed_bytes_finished_items'), state['last_result'] is not None))
        if len(self.status_saves) > BATCHES + 2:
            raise AssertionError('extra status.json save(s) while reading the stream')
        offsite_repository.durable_json(path, state)
        if batch <= self.batch:
            return
        self.batch = batch
        if batch == self.stop_at:
            # Freeze the reader clock at the previous guard's time. Otherwise
            # the guard's own allowed() could mask a missing stop check in _read.
            self.stopped_at = time.monotonic()
            os.kill(os.getpid(), signal.SIGTERM)
        else:
            self.reader_clock += 2 * GUARD_PERIOD

    def save_history(self, path, state):
        self.history_saves += 1
        offsite_repository.durable_json(path, state)

    def run(self, *, trace=False):
        with (patch.dict(os.environ, self.env), patch.object(offsite_remote, 'no_core_dumps'),
              patch.object(offsite_repository, 'GUARD_SECONDS', GUARD_PERIOD),
              patch.object(offsite_repository, 'time', SimpleNamespace(monotonic=lambda: self.reader_clock)),
              patch.object(offsite_run, 'durable_json', self.save_status),
              patch.object(offsite_dashboard, 'durable_json', self.save_history), self.commands.signals()):
            self.repo.verify()
            backup = Backup(self.repo, [SOURCE])
            if trace:
                tracemalloc.start()
            try:
                backup.run_source(SOURCE, backup.sources[SOURCE])
                return tracemalloc.get_traced_memory()[1] if trace else None
            finally:
                if trace:
                    tracemalloc.stop()


class PackedSupervisionTests(unittest.TestCase):
    def stream(self, count, **kwargs):
        fixture = RemoteFixture()
        self.addCleanup(fixture.close)
        prepared = fixture.prepare_replayed()
        self.assertEqual(prepared.returncode, 0, prepared.stderr)
        fixture.sources()
        return Stream(fixture, count, **kwargs)

    def assert_reaped(self, stream):
        pid = int((stream.root / 'child.pid').read_text())
        # A zombie also answers signal 0. Test that the PID is gone, not merely dead.
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_full_stream_keeps_admitting_and_saves_only_on_status_with_bounded_peak(self):
        peaks = []
        for count in (400, 4000):
            stream = self.stream(count)
            peaks.append(stream.run(trace=True))
            self.assertTrue((stream.root / 'stream-complete').exists(), stream.status_saves)
            self.assertEqual(stream.admitted, list(range(1, BATCHES + 1)))
            self.assert_reaped(stream)
            # One phase-start status save and one failed-outcome status save,
            # in addition to the status events. History is written just once.
            expected = [(0, None, False)]
            expected += [(batch, batch * count * 10, False) for batch in range(1, BATCHES + 1)]
            expected.append((BATCHES, BATCHES * count * 10, True))
            self.assertEqual(stream.status_saves, expected)
            self.assertEqual(stream.history_saves, 1)
            status = json.loads((stream.repo.cfg.state / 'status.json').read_text())
            self.assertEqual(status['last_result']['result'], Result.FAILED)
            self.assertEqual(status['last_result']['cause'], 'restic exited 3')
        self.assertLessEqual(peaks[1], peaks[0] + PEAK_SLACK, f'small and large peak bytes: {peaks}')

    def test_periodic_admission_refusal_stops_and_reaps_stream(self):
        stream = self.stream(400, deny_at=INTERRUPT_AT)
        with self.assertRaisesRegex(Interrupted, r'\[after-identity-verification:metered:policy-hold\]'):
            stream.run()
        self.assertEqual(stream.batch, INTERRUPT_AT)
        self.assertEqual(stream.admitted, [1])
        self.assertFalse((stream.root / 'stream-complete').exists())
        self.assert_reaped(stream)

    def test_sigterm_stops_and_reaps_before_stream_can_finish(self):
        stream = self.stream(400, stop_at=INTERRUPT_AT)
        with self.assertRaisesRegex(Interrupted, 'Stopped by SIGTERM'):
            stream.run()
        self.assertIsNotNone(stream.stopped_at)
        self.assertLess(time.monotonic() - stream.stopped_at, STOP_SECONDS / 2)
        self.assertEqual(stream.admitted, [1])
        self.assertFalse((stream.root / 'stream-complete').exists())
        self.assert_reaped(stream)


if __name__ == '__main__':
    unittest.main()
