"""Per-source snapshots, progress and final outcome publication."""
from contextlib import nullcontext
import json
import os
import re
import time

from backup_locks import LockBusy, LockClass, TIME_MACHINE
from offsite_config import BORG_REPOSITORY_LOCK, BORG_SOURCE, HOST, INCOMPLETE_TAG, Result, SCHEMA
from offsite_config import StatusRecord, TargetKind
from offsite_dashboard import rate_sampler, record_outcome
from offsite_repository import NOT_JSON, Interrupted, RepositoryLocked, durable_json, persisted_cause
from offsite_repository import private_directory
from offsite_samba import quiesced

# restic's verbose_status actions for an item it has finished; scan_finished and
# unknown actions are not items.
FINISHED_ITEM_ACTIONS = ('new', 'modified', 'unchanged')


def backup_arguments(name, source, *, verbose):
    args = ['backup', '--json', '--host', HOST, '--tag', name, '--tag', INCOMPLETE_TAG,
            '--one-file-system', '--compression', source.compression]
    if verbose:
        # The legacy reader needs finished-item lines for its packed bytes counter.
        args.insert(2, '--verbose=2')
    for exclude in source.excludes:
        args.extend(('--exclude', exclude))
    if source.ignore_inode:
        args.append('--ignore-inode')
    return args


class Deferred(Exception):
    """The Borg repository is busy now; retry the borg source after the others."""


class Backup:
    def __init__(self, repo, selected):
        self.repo, self.cfg, self.commands = repo, repo.cfg, repo.commands
        self.sources = {name: self.cfg.sources()[name] for name in selected}
        self.locks = self.commands.locks
        self.schedule_guard = self.commands.schedule_guard
        self.target_owned = False
        self.target_verified = False
        self.deferred_releases = []  # labels a stopping phase mounted; cleanup() releases them
        self.remote = getattr(repo, 'remote', False)
        # A wall-clock correction must not turn elapsed time into a rejected history entry.
        self.started_monotonic = time.monotonic()
        self.state: StatusRecord = {'schema': SCHEMA, 'pid': os.getpid(), 'label': repo.label,
                      'result': Result.RUNNING, 'source': None, 'bytes_done': 0,
                      'bytes_total': None, 'percent': None, 'rate': None, 'eta': None,
                      'started': time.time(), 'last_result': None, 'packed_bytes_finished_items': None,
                      'sources': {name: {'result': Result.NOT_RUN} for name in selected},
                      'target_kind': TargetKind.REMOTE if self.remote else TargetKind.LOCAL,
                      # Known once the repository configures its transport (R11).
                      'transport_kind': None}
        if self.remote and self.commands.remote_control is not None:
            self.state['control_revision'] = self.commands.remote_control.revision

    def save(self):
        self.state['updated'] = time.time()
        durable_json(self.cfg.state / 'status.json', self.state)

    def record_history(self, name, outcome):
        try:
            record_outcome(self.cfg, self.repo.label, name, outcome,
                           TargetKind.REMOTE if self.remote else TargetKind.LOCAL)
        except (OSError, ValueError, RuntimeError) as exc:
            self.state['history_error'] = persisted_cause(exc)

    def progress(self, text, event):
        # The reader parsed the raw line (redaction could corrupt JSON); print only redacted text.
        if event is NOT_JSON:
            if self.schedule_guard is None:
                print(self.repo.redact(text), flush=True)
            return
        if not isinstance(event, dict):
            raise ValueError('Unexpected restic progress format')
        kind = event.get('message_type')
        if kind == 'summary':
            self.summary = event
        elif kind == 'status':
            if self.schedule_guard is not None:
                self.commands.allowed()
                self.schedule_guard.observe(event)
            done, total = event.get('bytes_done', 0), event.get('total_bytes')
            elapsed = event.get('seconds_elapsed', 0)
            rate = done / elapsed if elapsed > 0 else None
            self.state.update(bytes_done=done, bytes_total=total,
                              percent=min(99.9, 100 * done / total) if total else None,
                              rate=rate, eta=max(0, total - done) / rate if total and rate else None)
            if self.sampler is not None:
                self.sampler.observe(self.cfg.state, done)
            self.save()
        elif kind == 'verbose_status' and 'tm_stage' not in self.state:
            self.count_finished_item(event)
        elif kind == 'error':
            # Only whether restic reported one matters; the reader keeps its category.
            self.errors += 1
            if self.schedule_guard is None:
                print(self.repo.redact(text), flush=True)

    def count_finished_item(self, event):
        """Add one finished item's packed bytes (data and metadata) to the source's total.

        Only the action and the two sizes are read, never `item` (a path). A scan
        event, an unknown action or a size that is not a non-negative int is skipped
        and does not start the count. Nothing is saved, printed or checked here: one
        such line arrives per file or directory, and the next status event's save
        carries the total.
        """
        if event.get('action') not in FINISHED_ITEM_ACTIONS:
            return
        sizes = (event.get('data_size_in_repo'), event.get('metadata_size_in_repo'))
        if all(type(size) is int and size >= 0 for size in sizes):
            total = self.state.get('packed_bytes_finished_items') or 0
            self.state['packed_bytes_finished_items'] = total + sum(sizes)

    def with_packed_total(self, outcome):
        """A non-success outcome plus the running source's packed total, once it counted an item."""
        packed = self.state.get('packed_bytes_finished_items')
        if packed is not None:
            outcome['packed_bytes_finished_items'] = packed
        return outcome

    def phase(self, name, source, wait):
        """One source under its own locks: disk shared, then Borg's repository.

        Locks precede mounting and the ignition re-check follows them, as for
        Borg and EXFAT. Release runs in reverse: close our descriptors, then let
        the helper unmount only what this phase mounted, and only when no other
        job holds the disk. A stopping run defers that release to cleanup(),
        which first closes every descriptor, the target's included: a drain
        waits only briefly for the target, and an unmount can stall.
        """
        self.summary, self.errors = None, 0
        staged = name == TIME_MACHINE and getattr(self.schedule_guard, 'staged', False)
        self.sampler = None if staged else rate_sampler(self.cfg, name)
        self.state.pop('tm_stage', None)
        self.state.update(source=name, bytes_done=0, bytes_total=None, percent=None, rate=None, eta=None,
                          packed_bytes_finished_items=None)
        if staged:
            # Publish the phase and counters together, never a transient direct check.
            from offsite_tm_stage import staged_snapshot
            return staged_snapshot(self, source)
        self.save()
        mounted, stopping = [], False
        try:
            # A stop that arrived since the last phase (during its release, say) takes no new lock.
            self.commands.allowed()
            if name == BORG_SOURCE and wait is not None:
                # The deferred wait holds no bigboi lock, so a finishing nightly
                # Borg can still unmount bigboi and a bigboi drain during the
                # wait does not stop this run. Disk locks never wait, so taking
                # the repository first cannot deadlock.
                self.hold_borg_repository(wait)
            self.locks.take(LockClass.DISK, source.label, exclusive=False)
            if name == BORG_SOURCE and wait is None:
                self.hold_borg_repository(wait)
            self.commands.allowed()
            self.repo.mount_source(source.label, on_mount=mounted.append)
            return self.snapshot(name, source)
        except Interrupted:
            stopping = True
            raise
        finally:
            self.locks.close(LockClass.DATA, BORG_REPOSITORY_LOCK)
            self.locks.close(LockClass.DISK, source.label)
            if stopping or self.commands.stop_cause():
                self.deferred_releases.extend(mounted)
            else:
                for label in mounted:
                    self.release(label)

    def hold_borg_repository(self, wait):
        try:
            self.locks.take(LockClass.DATA, BORG_REPOSITORY_LOCK, exclusive=True, wait=wait,
                            allowed=self.commands.allowed)
        except LockBusy:
            if wait is None:
                raise Deferred() from None
            waited = f'{wait / 3600:g} h' if wait >= 3600 else f'{wait:g} s'
            raise RuntimeError(f'Borg repository stayed busy for {waited} (another job holds '
                               'data-borg-repo); borg was not copied this run') from None

    def release(self, label, release=None):
        """Run one guarded release (default: the mount helper's for label) and record its outcome."""
        try:
            note = release() if release else self.repo.release(label)
        except (OSError, RuntimeError) as exc:
            self.state.setdefault('cleanup_errors', []).append(persisted_cause(exc, label))
            return
        if note:
            self.state.setdefault('cleanup_notes', []).append(note)

    def snapshot(self, name, source):
        mount = self.cfg.mount_root / source.label
        for path in source.paths:
            if not path.is_dir() or path.resolve() != path or not path.is_relative_to(mount):
                raise RuntimeError(f'Missing or unsafe source directory: {path}')
            actual = self.commands.run('findmnt', '-rn', '-T', path, '-o', 'SOURCE').strip()
            if actual != self.repo.exact_mount(source.label):
                raise RuntimeError(f'Source is on an unexpected nested filesystem: {path}')
        # The reader never retains JSON messages, so their paths stay out of failure text.
        args = backup_arguments(name, source, verbose=True)
        if name == TIME_MACHINE and self.schedule_guard is not None:
            self.schedule_guard.reserve_capture(self.commands, source.paths[0])
        context = quiesced(self.repo, source.paths[0]) if name == TIME_MACHINE else nullcontext(None)
        with context as source_guard:
            def guard():
                self.repo.exact_mount()
                self.repo.exact_mount(source.label)
                if source_guard:
                    source_guard()
            self.repo.restic(*args, '--', *source.paths, line=self.progress, guard=guard, timeout=None)
            guard()
            if self.errors or not self.summary or not re.fullmatch(r'[0-9a-f]{8,64}', self.summary.get('snapshot_id', '')):
                raise RuntimeError('Restic did not report a complete error-free snapshot')
        snapshot = self.summary['snapshot_id']
        completion = {}
        if self.remote:
            from offsite_receipts import complete
            completion = complete(self.repo, name, snapshot, self.summary)
            snapshot = completion['snapshot']
        else:
            # Local v1 can rewrite tags; append-only remote repositories cannot.
            tagged = self.repo.restic('tag', '--json', '--remove', INCOMPLETE_TAG, snapshot)
            changes = [json.loads(line) for line in tagged.splitlines() if line.strip()]
            changes = [row for row in changes if row.get('message_type') == 'changed']
            if (len(changes) != 1 or changes[0].get('old_snapshot_id') != snapshot or
                    not re.fullmatch(r'[0-9a-f]{64}', changes[0].get('new_snapshot_id', ''))):
                raise RuntimeError('Cannot identify the completed snapshot after tagging')
            snapshot = changes[0]['new_snapshot_id']
        total = self.summary.get('total_bytes_processed', self.state['bytes_done'])
        self.state.update(percent=100, eta=0, rate=None, bytes_done=total, bytes_total=total)
        return {'result': Result.OK, 'snapshot': snapshot, **completion,
                'logical_bytes_processed': total,
                'newly_added_packed_bytes': self.summary.get('data_added_packed')}

    def run_source(self, name, source, wait=None):
        """Snapshot one source; False when a busy Borg repository defers it."""
        started = time.monotonic()
        try:
            outcome = self.phase(name, source, wait)
        except Deferred:
            print(f'{name}: Borg repository is busy; deferred to the end of this run', flush=True)
            return False
        except (Interrupted, RepositoryLocked) as exc:
            result = Result.INTERRUPTED if isinstance(exc, Interrupted) else Result.FAILED
            self.state['sources'][name] = self.with_packed_total({
                'result': result, 'cause': persisted_cause(exc), 'duration_seconds': time.monotonic() - started})
            self.record_history(name, self.state['sources'][name])
            raise
        except (OSError, ValueError, RuntimeError) as exc:
            outcome = self.with_packed_total({'result': Result.FAILED, 'cause': persisted_cause(exc)})
        outcome['duration_seconds'] = time.monotonic() - started
        self.state['sources'][name] = outcome
        self.state['last_result'] = outcome
        self.record_history(name, outcome)
        self.save()
        return True

    def run_sources(self):
        wait = 0 if self.schedule_guard is not None else None
        deferred = [(name, source) for name, source in self.sources.items()
                    if not self.run_source(name, source, wait=wait)]
        for name, source in deferred:
            self.run_source(name, source, wait=self.cfg.borg_wait)
        self.state['result'] = (Result.OK if all(row['result'] == Result.OK for row in
                                               self.state['sources'].values())
                                and not self.state.get('cleanup_errors') else Result.FAILED)

    def cleanup(self):
        # Failed restic runs can leave packs too. Share while the verified target's
        # disk is still held, but never delay a stop/drain for a repository walk.
        if not self.remote and self.target_verified:
            try:
                self.commands.allowed()
                if self.state['result'] != Result.INTERRUPTED:
                    self.repo.share_for_smb()
            except Interrupted as exc:
                if self.state['result'] == Result.OK:
                    self.state.update(result=Result.INTERRUPTED, cause=persisted_cause(exc))
                else:
                    self.state.setdefault('cleanup_notes', []).append(
                        persisted_cause(exc, 'Repository SMB sharing skipped'))
            except Exception as exc:
                # Even an unexpected walk failure must release descriptors and publish status.
                self.state.setdefault('cleanup_errors', []).append(persisted_cause(exc, 'Repository SMB sharing'))
        # Every disk, data and slot descriptor closes before any release helper,
        # ntfy or other network call: the ordinary drain waits only briefly for
        # disk locks, and an unmount or a notification without uplink can stall.
        self.locks.close_resources()
        for label in self.deferred_releases:
            self.release(label)
        if self.target_owned or (self.target_verified and (
                self.state['result'] == Result.INTERRUPTED or self.commands.stop_cause())):
            self.release(self.repo.label, self.repo.unmount)
        if self.state.get('cleanup_errors') and self.state['result'] == Result.OK:
            self.state['result'] = Result.FAILED

    def notify(self):
        lines = [f"{name}: {row['result'].value}" + (f" — {row['cause']}" if 'cause' in row else '')
                 for name, row in self.state['sources'].items()]
        lines.extend(self.state.get('cleanup_errors', []))
        if self.state.get('cause'):
            lines.append(self.state['cause'])
        try:
            self.commands.run('notify', 'vanpi offsite ' + self.state['result'], '\n'.join(lines),
                              'default' if self.state['result'] == Result.OK else 'high', cleanup=True)
        except (OSError, RuntimeError) as exc:
            self.state['notification_error'] = persisted_cause(exc)
            if self.schedule_guard is None:
                print('Notification failed: ' + self.state['notification_error'], flush=True)
            else:
                print('Scheduled success recorded; notification failed', flush=True)

    def run(self):
        private_directory(self.cfg.state, self.cfg.owner)
        self.save()
        try:
            def own_target(label):
                self.target_owned = True
            self.repo.hold_target()
            self.commands.allowed()
            self.repo.mount_source(self.repo.label, on_mount=own_target)
            self.repo.verify()
            self.state['transport_kind'] = self.repo.transport_kind
            self.target_verified = True
            self.run_sources()
            # A stop seen only during the last source's release still interrupts
            # the run, so a pre-existing verified target is released below.
            self.commands.allowed()
        except (OSError, ValueError, RuntimeError) as exc:
            result = Result.INTERRUPTED if isinstance(exc, Interrupted) else Result.FAILED
            cause = persisted_cause(exc)
            outcome = {'result': result, 'cause': cause}
            source = self.state['source']
            # The total belongs to the source that was running; a source that already
            # succeeded reported its summary instead.
            if source is not None and self.state['sources'][source]['result'] != Result.OK:
                self.with_packed_total(outcome)
            self.state.update(result=result, cause=cause, last_result=outcome)
            # An exclusive lock can refuse identity verification before a source is selected.
            blocked = self.sources if source is None and isinstance(exc, RepositoryLocked) else (source,)
            for name in blocked:
                if name and self.state['sources'][name]['result'] == Result.NOT_RUN:
                    self.state['sources'][name] = outcome
                    self.record_history(name, outcome)
        finally:
            self.cleanup()
            self.state.update(finished=time.time(), rate=None, eta=None)
            self.state['duration_seconds'] = time.monotonic() - self.started_monotonic
            self.state['target_kind'] = TargetKind.REMOTE if self.remote else TargetKind.LOCAL
            self.state['transport_kind'] = self.repo.transport_kind
            self.state['progress_measure'] = 'logical source bytes, not network throughput'
            # The scheduler publishes a fixed journal result and notifies only after durable success.
            if self.schedule_guard is None:
                self.notify()
            self.save()
        if self.schedule_guard is None:
            print(json.dumps(self.state, sort_keys=True), flush=True)
        return 0 if self.state['result'] == Result.OK else (143 if self.state['result'] == Result.INTERRUPTED else 1)
