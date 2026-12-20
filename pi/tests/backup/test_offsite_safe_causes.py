"""Failure causes that reach status, history, evidence and ntfy are fixed forms, never command text.

restic's output names source files (status current_files, error items and
messages); Python filesystem errors name files too. Scripted children stand in
for restic and other commands, so restic's real wording is not claimed here,
except by the opt-in real-restic case at the end (the Linux lane runs it), which
checks the error-event shape the category match relies on.
"""
from contextlib import redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import tracemalloc
import unittest
from unittest.mock import patch

from backup_locks import LockBusy, LockClass
from offsite_config import MAX_CAUSE
from offsite_locks import BUSY_CAUSES
from offsite_remote import ADMISSION_REFUSAL
from offsite_repository import (NOT_JSON, CommandFailed, Commands, Interrupted, LocalRepository,
                                RepositoryLocked, line_category, parse_line, persisted_cause)
from offsite_run import Backup
import offsite_schedule as schedule
import offsite_schedule_state as state
from pi.tests.backup.offsite_fixtures import BOOTSTRAP, OffsiteFixture, command_double
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture

SENTINEL = 'zq-private-name'
RESTIC = os.environ.get('OFFSITE_RESTIC')
# Prints CAUSE_LINES (a JSON list), then CAUSE_TAIL without a newline, then exits CAUSE_EXIT.
SCRIPTED_CHILD = '''
import json, os, sys
sys.stdout.reconfigure(encoding='utf-8')  # cases write raw non-ASCII file names
out = sys.stdout
for text in json.loads(os.environ.get('CAUSE_LINES', '[]')):
    out.write(text + '\\n')
count = int(os.environ.get('CAUSE_REPEAT', '0'))
if count:
    line = os.environ['CAUSE_REPEAT_LINE'] + '\\n'
    for _ in range(count):
        out.write(line)
out.write(os.environ.get('CAUSE_TAIL', ''))
out.flush()
raise SystemExit(int(os.environ.get('CAUSE_EXIT', '1')))
'''


def private(name):
    return f'/mnt/EXFAT512/{SENTINEL}-{name}/notes.txt'


def status_line(name):
    return json.dumps({'message_type': 'status', 'percent_done': 0.5, 'bytes_done': 1, 'total_bytes': 2,
                       'current_files': [private(name) + ': input/output error']})


def error_event(name, errno_text):
    return json.dumps({'message_type': 'error', 'error': {'message': f'read {private(name)}: {errno_text}'},
                       'during': 'archival', 'item': private(name)})


def exit_error(message, code=1):
    # restic 0.19.1's final message with --json (cmd/restic/main.go:136-150), on stderr.
    return json.dumps({'message_type': 'exit_error', 'code': code, 'message': message})


def restore_header(target):
    # restic 0.19.1's restore header (cmd/restic/cmd_restore.go:246) with data.Snapshot's String.
    return f'restoring snapshot 1a2b3c4d of [/mnt/EXFAT512] at 2026-12-19 22:00:00 +0000 UTC by root@vanpi to {target}'


class QuietGuard:
    """Stands in for the schedule guard so a run neither prints per line nor notifies."""
    @staticmethod
    def stop_cause():
        return None

    @staticmethod
    def observe(event):
        pass


class ScriptedCase(unittest.TestCase):
    def setUp(self):
        self.f = OffsiteFixture()
        self.addCleanup(self.f.close)
        double = str(command_double(SCRIPTED_CHILD))
        self.cfg = replace(self.f.cfg, commands={**self.f.cfg.commands, 'restic': double, 'smbstatus': double})
        self.commands = Commands(self.cfg, self.f.locks())

    def execute(self, name='restic', lines=(), *, exit_code=1, tail='', repeat=None, **kwargs):
        environment = {**self.f.env, 'CAUSE_LINES': json.dumps(list(lines)), 'CAUSE_EXIT': str(exit_code),
                       'CAUSE_TAIL': tail}
        if repeat:
            environment.update(CAUSE_REPEAT=str(repeat[0]), CAUSE_REPEAT_LINE=repeat[1])
        with patch.dict(os.environ, environment, clear=True):
            return self.commands.execute(name, accept=(0,), **kwargs)

    def failure(self, *args, **kwargs):
        with self.assertRaises(CommandFailed) as caught:
            self.execute(*args, **kwargs)
        return caught.exception


class CategoryTests(ScriptedCase):
    def assert_cause(self, exc, expected):
        self.assertEqual(str(exc), expected)
        self.assertEqual(persisted_cause(exc), expected)
        self.assertNotIn(SENTINEL, str(exc))

    def both_modes(self, lines, expected, **kwargs):
        for streamed in (True, False):
            with self.subTest(streamed=streamed, lines=lines):
                line = (lambda text, event: None) if streamed else None
                self.assert_cause(self.failure(lines=lines, line=line, **kwargs), expected)

    def test_error_reported_only_as_a_json_event_keeps_its_category_in_either_case(self):
        for errno_text, category in (('input/output error', 'input-output-error'),
                                     ('Input/Output Error', 'input-output-error'),
                                     ('no space left on device', 'no-space'),
                                     ('NO SPACE LEFT ON DEVICE', 'no-space')):
            self.both_modes([status_line('a'), error_event('b', errno_text)], 'restic exited 1: ' + category)

    def test_error_reported_only_as_plain_text_keeps_its_category_in_either_case(self):
        self.both_modes([f'open {private("c")}: Input/output error'], 'restic exited 3: input-output-error',
                        exit_code=3)
        self.both_modes([f'write {private("c")}: No Space Left On Device  '], 'restic exited 3: no-space',
                        exit_code=3)

    def test_file_names_holding_the_words_set_no_category(self):
        named = f'/mnt/EXFAT512/{SENTINEL}/input/output error'
        lines = [
            # The item and the start of the message name a file; only the message's errno ending counts.
            json.dumps({'message_type': 'error', 'item': named + ': input/output error',
                        'error': {'message': f'lstat {named}/no space left on device: permission denied'}}),
            f'open {named}: no space left on device.txt: permission denied',
            json.dumps({'message_type': 'status', 'current_files': [named + ': no space left on device']}),
            json.dumps({'message_type': 'verbose_status', 'item': named + ': input/output error'}),
            json.dumps({'message_type': 'error', 'error': named + ': input/output error'}),
            json.dumps({'note': 'input/output error'}),
        ]
        self.both_modes(lines, 'restic exited 1')

    def test_both_categories_report_the_first_in_table_order(self):
        lines = [f'write {private("d")}: no space left on device', error_event('e', 'input/output error')]
        self.both_modes(lines, 'restic exited 1: input-output-error')

    def test_fatal_exit_error_event_keeps_its_category_in_either_case(self):
        for errno_text, category in (('input/output error', 'input-output-error'),
                                     ('no space left on device', 'no-space')):
            fatal = f'Fatal: unable to save snapshot: write {private("ee")}/data/ab/abcd: {errno_text}'
            # A non-fatal error's message is `%+v`: the cause's line first, then wrap texts and stack frames.
            detailed = (f'write {private("ef")}: {errno_text}\nSave\n'
                        'github.com/restic/restic/internal/backend/local.(*Local).Save\n'
                        '\t/restic/internal/backend/local/local.go:123')
            for message in (fatal, detailed):
                self.both_modes([status_line('ed'), exit_error(message)], 'restic exited 1: ' + category)

    def test_table_order_wins_between_an_error_event_and_an_exit_error_event(self):
        io_error, no_space = 'input/output error', 'no space left on device'
        for event_errno, exit_errno in ((no_space, io_error), (io_error, no_space)):
            lines = [error_event('eg', event_errno),
                     exit_error(f'Fatal: unable to save snapshot: write {private("eh")}: {exit_errno}')]
            self.both_modes(lines, 'restic exited 1: input-output-error')

    def test_restic_normal_lines_ending_in_a_path_set_no_category(self):
        target = f'/srv/{SENTINEL}: no space left on device'
        lines = [restore_header(target), f'verifying files in {target}',
                 f'created restic repository 0123456789 at {target}',
                 f'ignoring error for {private("ei")}: permission denied',
                 'Fatal: There were 1 errors']
        self.both_modes(lines, 'restic exited 1')
        # A diagnostic beside the header still counts.
        self.both_modes([restore_header(target), f'ignoring error for {private("em")}: write {private("em")}: '
                         'no space left on device'], 'restic exited 1: no-space')

    def test_line_separators_inside_a_file_name_are_not_record_boundaries(self):
        for separator in ('\u2028', '\x85'):
            name = f'{private("ej")}: input/output error{separator}tail'
            event = json.dumps({'message_type': 'error', 'item': name,
                                'error': {'message': f'open {name}: permission denied'}}, ensure_ascii=False)
            with self.subTest(separator=hex(ord(separator))):
                self.assertIn(separator, event)
                self.both_modes([event], 'restic exited 1')
                seen = []
                self.failure(lines=[event], line=lambda text, parsed: seen.append(parsed))
                self.assertEqual([parsed['item'] for parsed in seen], [name])

    def test_json_values_that_are_not_objects_set_nothing_and_fail_a_backup_as_before(self):
        self.assertIsNone(parse_line('null'))
        self.assertIs(parse_line('not json'), NOT_JSON)
        values = ['null', '5', json.dumps(f'{private("ek")}: input/output error'),
                  json.dumps([f'{private("el")}: no space left on device'])]
        self.both_modes(values, 'restic exited 1')
        self.commands.schedule_guard = QuietGuard()
        backup = Backup(LocalRepository(self.cfg, self.commands, self.f.label), ['borg'])
        for value in values:
            with self.subTest(value=value):
                backup.summary, backup.errors = None, 0
                with self.assertRaisesRegex(ValueError, 'Unexpected restic progress format'):
                    self.execute(lines=[value], exit_code=0, line=backup.progress)
                self.assertEqual((backup.summary, backup.errors, backup.state['bytes_done']), (None, 0, 0))

    def test_final_unterminated_line_is_classified_and_trimmed(self):
        seen = []
        exc = self.failure(tail='x' * 100_000 + f' {private("f")}: input/output error',
                           line=lambda text, event: seen.append(text))
        self.assert_cause(exc, 'restic exited 1: input-output-error')
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(len(exc.output), 65536)
        exc = self.failure(tail=status_line('g'), line=lambda text, event: None)
        self.assertNotIn(SENTINEL, exc.output)

    def test_streamed_json_messages_are_handed_on_but_never_retained(self):
        seen = []
        exc = self.failure(lines=[status_line('h'), error_event('i', 'permission denied'),
                                  f'plain {private("j")}'],
                           line=lambda text, event: seen.append((text, event)))
        self.assertEqual([event['message_type'] for _, event in seen[:2]], ['status', 'error'])
        self.assertIs(seen[2][1], NOT_JSON)
        self.assertEqual(json.loads(seen[0][0]), seen[0][1])
        self.assertNotIn(f'{SENTINEL}-h', exc.output)
        self.assertNotIn(f'{SENTINEL}-i', exc.output)
        self.assertIn(f'{SENTINEL}-j', exc.output)
        # A non-streamed command returns its output whole: callers parse it (tag, receipts).
        _, output = self.execute(lines=[status_line('k')], exit_code=0)
        self.assertEqual(output, status_line('k') + '\n')

    def test_lock_exit_on_a_remote_stays_repository_locked(self):
        with self.assertRaises(RepositoryLocked) as caught:
            self.execute(lines=['private lock owner ' + SENTINEL], exit_code=11,
                         rest_auth=('a' * 64, 'transport-secret-0123456789abcdef'))
        self.assertEqual(persisted_cause(caught.exception), 'restic:repository-locked')
        self.assert_cause(self.failure(lines=['private lock owner ' + SENTINEL], exit_code=11),
                          'restic exited 11')

    def test_other_commands_persist_only_their_exit_and_keep_raw_output_in_memory(self):
        names = '\n'.join(private(str(n)) for n in range(80))
        self.assertGreater(len(names), 3000)
        exc = self.failure('smbstatus', [names], exit_code=2)
        self.assertEqual(persisted_cause(exc), 'smbstatus exited 2')
        self.assertEqual(exc.output, names + '\n')
        # The in-memory message keeps its redacted tail for the CLI; it is never stored.
        self.assertTrue(str(exc).startswith('smbstatus exited 2: '))
        restic = self.failure(lines=[names], exit_code=1)
        self.assertEqual(restic.output, names + '\n')

    def test_one_hundred_thousand_error_events_keep_a_count_and_bounded_memory(self):
        self.commands.schedule_guard = QuietGuard()
        backup = Backup(LocalRepository(self.cfg, self.commands, self.f.label), ['borg'])
        event = error_event('l', 'input/output error')
        peaks = {}
        for count in (2_000, 100_000):
            backup.summary, backup.errors = None, 0
            tracemalloc.start()
            try:
                exc = self.failure(repeat=(count, event), line=backup.progress)
                peaks[count] = tracemalloc.get_traced_memory()[1]
            finally:
                tracemalloc.stop()
            self.assertEqual(backup.errors, count)
            self.assertEqual(str(exc), 'restic exited 1: input-output-error')
            self.assertEqual(exc.output, '')
        self.assertLess(peaks[100_000], peaks[2_000] + 2 * 1024 * 1024, peaks)


class PersistedCauseTests(ScriptedCase):
    def test_filesystem_errors_keep_their_reason_never_their_file_names(self):
        for exc, expected in (
                (PermissionError(13, 'Permission denied', private('m')), 'PermissionError: Permission denied'),
                (OSError(18, 'Invalid cross-device link', private('n'), None, private('o')),
                 'OSError: Invalid cross-device link'),
                (FileNotFoundError(2, '', private('p')), 'FileNotFoundError: ENOENT'),
                (OSError('free text naming ' + private('q')), 'OSError'),
                (TimeoutError('offsite payload discovery deadline'), 'TimeoutError')):
            with self.subTest(exc=type(exc).__name__, expected=expected):
                self.assertEqual(persisted_cause(exc), expected)

    def test_two_name_filesystem_error_keeps_neither_name(self):
        exc = OSError(18, 'Invalid cross-device link', private('n'), None, private('o'))
        self.assertEqual((exc.filename, exc.filename2), (private('n'), private('o')))
        self.assertEqual(persisted_cause(exc), 'OSError: Invalid cross-device link')

    def test_busy_locks_keep_their_fixed_explanation(self):
        # A LockBusy text is a fixed template naming a registry lock, not a file a source holds.
        for cause in (BUSY_CAUSES[LockClass.CLOUD], BUSY_CAUSES[LockClass.JOB].format(name='borg')):
            self.assertEqual(persisted_cause(LockBusy(cause)), cause)

    def test_texts_over_the_limit_are_replaced_whole_after_any_label(self):
        long = RuntimeError('y' * 3000)
        self.assertEqual(persisted_cause(long), 'RuntimeError: detail withheld (too long)')
        near = RuntimeError('z' * (MAX_CAUSE - 10))
        self.assertEqual(persisted_cause(near), str(near))
        self.assertEqual(persisted_cause(near, 'Repository SMB sharing'),
                         'Repository SMB sharing: detail withheld (too long)')

    def test_release_and_cleanup_errors_are_labelled_fixed_forms(self):
        self.commands.schedule_guard = QuietGuard()
        backup = Backup(LocalRepository(self.cfg, self.commands, self.f.label), ['borg'])
        names = '\n'.join(private(str(n)) for n in range(80))

        def failing_helper():
            self.execute('smbstatus', [names], exit_code=2)

        def long_failure():
            raise RuntimeError('w' * 600)
        backup.release('bigboi', failing_helper)
        backup.release('movingparts', long_failure)
        self.assertEqual(backup.state['cleanup_errors'],
                         ['bigboi: smbstatus exited 2', 'movingparts: detail withheld (too long)'])


class AdmissionCauseTests(ScriptedCase):
    """Admission refusals reach status byte for byte and classify as the scheduler always did."""

    def run_refused(self, exc):
        class Refusing(LocalRepository):
            def hold_target(self):
                return None

            def mount_source(self, label, on_mount=None):
                return False

            def verify(self):
                raise exc
        self.commands.stopped = None
        self.commands.schedule_guard = QuietGuard()
        backup = Backup(Refusing(self.cfg, self.commands, self.f.label), ['exfat512'])
        rc = backup.run()
        saved = json.loads((self.cfg.state / 'status.json').read_text())
        self.assertEqual(saved['cause'], backup.state['cause'])
        self.assertEqual(saved['last_result']['cause'], backup.state['cause'])
        self.assertLessEqual(len(saved['cause']), MAX_CAUSE)
        return rc, saved

    def test_every_tabled_refusal_is_kept_exactly_and_classifies_as_before(self):
        failures = (('uplink', 'invalid-response'), ('metered-status', 'invalid-response'), ('antenna', 'exit'))
        cases = [(pair, True) for pair in sorted(schedule.NETWORK_WAIT)] + [(pair, False) for pair in failures]
        for phase in ('before-identity-verification', 'after-identity-verification'):
            for (stage, reason), network in cases:
                cause = f'{ADMISSION_REFUSAL} [{phase}:{stage}:{reason}]'
                with self.subTest(cause=cause):
                    rc, saved = self.run_refused(Interrupted(cause))
                    self.assertEqual((rc, saved['result']), (143, 'interrupted'))
                    self.assertEqual(saved['cause'], cause)
                    with redirect_stdout(io.StringIO()):
                        outcome = schedule.Attempt.interrupted_outcome(saved['cause'])
                    self.assertEqual(outcome, state.Reason.NETWORK if network else state.Reason.FAILED)

    def test_long_exception_text_becomes_the_fixed_withheld_text(self):
        rc, saved = self.run_refused(RuntimeError('v' * 3000))
        self.assertEqual((rc, saved['cause']), (1, 'RuntimeError: detail withheld (too long)'))


class PublishedCase(unittest.TestCase):
    """Through the CLI: what status.json, history.json, evidence, ntfy and the final state hold."""
    fixture = OffsiteFixture

    def setUp(self):
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        result = self.f.prepare_replayed()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.f.sources()

    def update(self, **values):
        self.f.reload()
        self.f.state.update(values)
        self.f.save()

    def assert_published(self, result, source, cause):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        final = result.stdout.splitlines()[-1]
        state = json.loads(final)
        self.assertEqual(state['sources'][source]['cause'], cause)
        self.assertEqual(state['last_result']['cause'], cause)
        notifications = [row for row in self.f.calls() if row[0] == 'notify']
        self.assertTrue(notifications)
        self.assertIn(cause, notifications[-1][2])
        history = (self.f.cfg.state / 'history.json').read_text()
        self.assertEqual(json.loads(history)[self.f.label][source]['latest']['cause'], cause)
        for text in (final, (self.f.cfg.state / 'status.json').read_text(), history,
                     json.dumps(notifications)):
            self.assertNotIn(SENTINEL, text)


class CaptureGateFailureTests(PublishedCase):
    # The local fixture: the remote one builds its own bootstrap and takes no injected code.
    def test_time_machine_lstat_error_is_published_without_its_file_name(self):
        injection = f'''
import offsite_samba
def denied(root):
    raise PermissionError(13, 'Permission denied', {private('u')!r})
offsite_samba.inventory = denied
'''
        code = BOOTSTRAP.replace('with context:', injection + '\nwith context:')
        result = self.f.run('backup', '--label', self.f.label, '--only', 'time-machine', code=code)
        self.assert_published(result, 'time-machine', 'PermissionError: Permission denied')


class PublishedFailureTests(PublishedCase):
    fixture = RemoteFixture

    def test_failed_backup_publishes_no_restic_text_for_local_and_remote_runs(self):
        for remote in (False, True):
            with self.subTest(remote=remote):
                self.update(fail_restic='backup', failure_exit=3, failure_output=[
                    status_line('r'), error_event('s', 'input/output error'),
                    f'lstat {private("t")}: permission denied'])
                args = ['backup', '--label', self.f.label, '--only', 'exfat512', *(('--remote',) if remote else ())]
                self.assert_published(self.f.run(*args), 'exfat512', 'restic exited 3: input-output-error')

    def test_failed_remote_check_and_restore_test_record_evidence_without_paths(self):
        result = self.f.run('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        receipt = json.loads(result.stdout)['sources']['borg']['receipt']
        self.update(fail_restic='check', failure_exit=1,
                    failure_output=[f'error: load {private("v")}: input/output error', status_line('w')])
        result = self.f.run('check', '--remote', '--label', self.f.label)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        evidence = (self.f.cfg.state / 'remote-check.json').read_text()
        self.assertEqual(json.loads(evidence)['cause'], 'restic exited 1: input-output-error')
        self.assertNotIn(SENTINEL, evidence)

        target = self.f.root / 'restore-target'
        target.mkdir()
        self.update(fail_restic='restore', failure_exit=1,
                    failure_output=[f'ignoring error for {private("x")}: no space left on device'])
        include = str(self.f.cfg.borg / 'sample')
        result = self.f.run('restore-test', '--label', self.f.label, '--receipt', receipt,
                            '--path', include, '--target', str(target))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        evidence = json.loads((self.f.cfg.state / 'remote-restore-test.json').read_text())
        self.assertEqual(evidence['cause'], 'restic exited 1: no-space')
        self.assertEqual(evidence['include'], include)
        self.assertNotIn(SENTINEL, json.dumps(evidence))


@unittest.skipUnless(RESTIC, 'opt-in acceptance: set OFFSITE_RESTIC to the pinned restic binary (the Linux lane does)')
class ResticErrorShapeTests(unittest.TestCase):
    """restic 0.19.1 reports an unreadable file as an error event whose message ends with the errno text."""

    def test_unreadable_file_error_event_ends_with_its_errno_phrase(self):
        if os.geteuid() == 0:
            self.skipTest('root reads a mode-000 file, so no permission error can be provoked')
        self.assertIn('0.19.1', subprocess.check_output([RESTIC, 'version'], text=True))
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        source, home, password = root / 'src', root / 'home', root / 'password'
        source.mkdir()
        home.mkdir()
        password.write_text('test-password\n')
        (source / 'readable.txt').write_text('fine\n')
        unreadable = source / f'{SENTINEL} input-output error.txt'
        unreadable.write_text('secret\n')
        unreadable.chmod(0)
        self.addCleanup(unreadable.chmod, 0o600)
        env = {key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')}
        env.update(HOME=str(home), LC_ALL='C')
        base = [RESTIC, '--repo', str(root / 'repo'), '--password-file', str(password), '--no-cache']
        subprocess.run([*base, 'init'], env=env, check=True, capture_output=True, timeout=120)
        result = subprocess.run([*base, 'backup', '--json', '--', str(source)], env=env, capture_output=True,
                                text=True, timeout=120)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        lines = (result.stdout + result.stderr).splitlines()
        events = [event for event in map(parse_line, lines)
                  if isinstance(event, dict) and event.get('message_type') == 'error']
        self.assertTrue(events, lines)
        for event in events:
            self.assertIsInstance(event.get('item'), str, event)
            self.assertIn(unreadable.name, event['item'])
            message = event['error']['message']
            self.assertIsInstance(message, str)
            # `<op> <path>: <errno text>`: the errno phrase is the suffix after the path.
            head, _, errno_text = message.rpartition(': ')
            self.assertEqual(errno_text.strip().lower(), 'permission denied', message)
            self.assertIn(unreadable.name, head)
        # Permission denied is no category, and the path's own words set none either.
        self.assertEqual({line_category(text, parse_line(text)) for text in lines}, {None})


if __name__ == '__main__':
    unittest.main()
