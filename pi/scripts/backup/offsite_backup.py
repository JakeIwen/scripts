#!/usr/bin/env python3
"""Seed and verify encrypted local offsite drives. Run via offsite_backup.sh."""
import argparse
import json
import os
import re
import sys

from offsite_config import SMB_DEFAULT_PORT, Config
from offsite_dashboard import dashboard, rates, status
from offsite_locks import admit, operation_policy
from offsite_prepare import prepare
from offsite_repository import Commands, Interrupted, LocalRepository
from offsite_run import Backup
import offsite_snapshot


def parser(cfg):
    root = argparse.ArgumentParser(description=__doc__)
    sub = root.add_subparsers(dest='command', required=True)
    disk = sub.add_parser('prepare-disk', help='erase a confirmed USB disk and initialize one repository')
    disk.add_argument('--device', required=True)
    disk.add_argument('--label', required=True)
    disk.add_argument('--priority', required=True, type=int)
    disk.add_argument('--erase-confirm', help='exact serial; omission prints the layout and refuses erasure')
    # No abbreviations here: the launcher freezes rclone only when it sees the exact --remote.
    backup = sub.add_parser('backup', help='snapshot sources into a known local repository', allow_abbrev=False)
    backup.add_argument('--label', required=True)
    backup.add_argument('--only', action='append', choices=tuple(cfg.sources()),
                        help='repeat to select several sources; default is all four')
    check = sub.add_parser('check', help='check a known local repository', allow_abbrev=False)
    check.add_argument('--label', required=True)
    check.add_argument('--read-data-subset', help='restic subset such as 5%%, 1/10, or 10G')
    for command in (backup, check):
        command.add_argument('--remote', action='store_true', help='use the registered remote target of remote.json over Tailscale')
    receipts = sub.add_parser('receipts', help='list validated encrypted remote completion receipts')
    receipts.add_argument('--label', required=True)
    restore = sub.add_parser('restore-test', allow_abbrev=False,
                             help='restore one remote path using a completion receipt and verify bytes')
    for command in (restore, check):
        command.add_argument('--smb-parallel', action='store_true',
                             help='try more simultaneous SMB reads for a verified restore or remote data subset; '
                                  'requires extra memory')
    restore.add_argument('--label', required=True)
    restore.add_argument('--receipt', required=True)
    restore.add_argument('--path', required=True)
    restore.add_argument('--target', required=True, help='absolute path to a separate empty directory')
    reset = sub.add_parser('tm-stage-reset', allow_abbrev=False,
                           help='discard only the dedicated local staging snapshots and disable staging')
    reset.add_argument('--confirm', required=True, help='exact private staging nonce; target must be paused')
    shared_folder(sub)
    sub.add_parser('schedule-ready', help='read-only automatic backup preflight')
    sub.add_parser('schedule-condition', help='systemd-only backup preflight and next-check stamp')
    scheduled = sub.add_parser('scheduled', allow_abbrev=False, help='attempt one eligible scheduled source')
    scheduled.add_argument('--remote', action='store_true', required=True)
    sub.add_parser('status', help='print the current/last run as JSON; does not take the backup lock')
    sub.add_parser('dashboard', help='print status, per-source history and verification evidence; read-only')
    rate = sub.add_parser('rates', help='print per-minute logical processing rates; read-only')
    rate.add_argument('source', choices=tuple(cfg.sources()))
    for name in ('pause', 'resume', 'resume-run'):
        control = sub.add_parser(name, help='manual remote backup control (resume-run is the admitted worker)')
        control.add_argument('--remote', action='store_true', required=True)
        control.add_argument('--label', required=True)
        control.add_argument('--revision', required=True)
    source_control_parser(sub)
    return root


def source_control_parser(sub):
    from offsite_control import INDEFINITE, PAUSE_MINUTES, SourceAction
    from offsite_schedule_state import ORDER
    command = sub.add_parser(
        'source-control', allow_abbrev=False, help='edit scheduled remote source intent (never launches a worker)',
        description='Pause cancels the source request; resume clears its hold and request. Run Now waits for '
                    'the next eligible scheduled attempt and verified receipt. Pausing a selected singleton '
                    'stops it cooperatively; a worker frozen before source controls records the old target '
                    'pause cause and normal failure backoff.')
    command.add_argument('--remote', action='store_true', required=True)
    for flag in ('--label', '--revision', '--source-revision'):
        command.add_argument(flag, required=True)
    command.add_argument('--source', required=True, choices=ORDER)
    command.add_argument('--action', required=True, choices=tuple(SourceAction))
    command.add_argument('--minutes', choices=(INDEFINITE, *map(str, PAUSE_MINUTES)),
                         help='required for pause only')


def shared_folder(sub):
    """Shared-folder (kind smb) setup; see OFFSITE.md "Shared-folder target (no NAS admin)"."""
    configure = sub.add_parser('configure-smb', help='write remote.json for a DSM shared folder; the password is '
                               'read from the terminal, or one line on stdin, never an argument')
    worker = sub.add_parser('configure-smb-run', help='the admitted worker configure-smb starts; password on stdin')
    for command in (configure, worker):
        command.add_argument('--address', required=True, help="the NAS's Tailscale IPv4 address")
        command.add_argument('--share', required=True, help='the DSM shared folder, e.g. Jake_Share')
        command.add_argument('--path', required=True, help='repository folder inside the share, e.g. vanpi-restic')
        command.add_argument('--user', required=True, help='the DSM user')
        command.add_argument('--port', type=int, default=SMB_DEFAULT_PORT)
    init = sub.add_parser('init-remote', help='create the shared-folder repository and register a label for it')
    init.add_argument('--label', required=True)
    init.add_argument('--priority', required=True, type=int)
    init.add_argument('--adopt', metavar='REPO_ID',
                      help='skip init; register the existing repository only if its decrypted id is REPO_ID')


def repository(cfg, args, commands):
    parallel = getattr(args, 'smb_parallel', False)
    if parallel and args.command == 'check' and not (args.remote and args.read_data_subset):
        raise ValueError('--smb-parallel requires check --remote --read-data-subset or restore-test')
    if getattr(args, 'remote', False) or args.command in ('receipts', 'restore-test'):
        from offsite_remote import RemoteRepository
        return RemoteRepository(cfg, commands, args.label, parallel_reads=parallel,
                                restore_test=args.command == 'restore-test')
    return LocalRepository(cfg, commands, args.label)


def retained_capture(repo, selected):
    from backup_locks import TIME_MACHINE
    from offsite_tm_state import pending_for
    return TIME_MACHINE in selected and pending_for(repo.cfg, repo.label)


def mutate(cfg, args, commands, policy):
    if args.command == 'configure-smb-run':
        # Config changes must not overlap a reader using the old registration.
        commands.locks.hold_policy_locks(policy)
        from offsite_remote_init import configure_from_pipe
        print(json.dumps(configure_from_pipe(cfg, args), sort_keys=True))
        return 0
    with commands.signals():
        commands.allowed()
        if args.command == 'prepare-disk':
            prepare(repository(cfg, args, commands), args.device, args.erase_confirm, args.priority)
            return 0
        commands.locks.hold_policy_locks(policy)
        if args.command == 'tm-stage-reset':
            from offsite_tm_state import reset
            reset(cfg, commands, args.confirm)
            return 0
        if args.command == 'init-remote':
            from offsite_remote_init import init_remote
            print(json.dumps(init_remote(cfg, commands, label=args.label, priority=args.priority, adopt=args.adopt),
                             sort_keys=True))
            return 0
        repo = repository(cfg, args, commands)
        if args.command in ('backup', 'resume-run'):
            from offsite_control import admit_backup, resume_backup
            if getattr(repo, 'remote', False):
                from offsite_schedule import bind_manual
                bind_manual(repo)
            if args.command == 'resume-run':
                from offsite_control import checked_plan
                # Validate retained state before unpausing. resume_backup rechecks
                # this same revision under the control lock after remote verification.
                pending = retained_capture(repo, checked_plan(cfg, repo.label, args.revision)['sources'])
                selected = resume_backup(repo, args.revision)
                if pending:
                    print('Hold released; staged Time Machine continues at the next eligible scheduled check.')
                    return 0
            else:
                selected = list(dict.fromkeys(args.only or cfg.sources()))
                if getattr(repo, 'remote', False):
                    if retained_capture(repo, selected):
                        raise RuntimeError('Time Machine has a staged transfer; use scheduled Run Now instead')
                    admit_backup(repo, selected)
            return Backup(repo, selected).run()
        elif args.command == 'check':
            subset = args.read_data_subset
            if subset and not re.fullmatch(r'(?:[1-9][0-9]*/[1-9][0-9]*|(?:[0-9]+(?:\.[0-9]+)?)(?:%|[kKMGT]))', subset):
                raise ValueError('Invalid --read-data-subset; use a percentage, n/t, or size')
            print(repo.check(subset), end='', flush=True)
        elif args.command == 'receipts':
            from offsite_receipts import list_receipts
            print(json.dumps(list_receipts(repo), sort_keys=True))
        elif args.command == 'restore-test':
            from offsite_receipts import restore_test
            print(restore_test(repo, args.receipt, args.path, args.target), end='', flush=True)
    return 0


def discard_snapshot(cfg, kind):
    # The run's last step; nothing imports from the snapshot after it. The next
    # run in this lane retries a snapshot left behind here.
    try:
        offsite_snapshot.remove(cfg.state, cfg.code_root, kind=kind)
    except (OSError, RuntimeError) as exc:
        print(f'offsite: could not remove code snapshot ({type(exc).__name__})', file=sys.stderr, flush=True)


def main(argv=None, *, config=None):
    args = None
    try:
        cfg = config or Config.from_environment()
        args = parser(cfg).parse_args(argv)
        if args.command in ('status', 'dashboard', 'rates'):
            if args.command != 'status' and os.geteuid() != cfg.owner:
                raise RuntimeError('Run offsite_backup.sh as root')
            value = (rates(cfg, args.source) if args.command == 'rates' else
                     dashboard(cfg) if args.command == 'dashboard' else status(cfg))
            print(json.dumps(value, sort_keys=True))
            return 0
        if args.command == 'source-control':
            from offsite_control import request_source_control
            value = request_source_control(cfg, args.label, args.revision, args.source_revision,
                                           args.source, args.action, args.minutes)
            print(json.dumps(value, sort_keys=True))
            return 0
        if args.command in ('pause', 'resume'):
            from offsite_control import request_control
            print(json.dumps(request_control(cfg, args.command, args.label, args.revision), sort_keys=True))
            return 0
        if args.command == 'configure-smb':
            from offsite_remote_init import start_configure
            return start_configure(cfg, args)
        if args.command in ('schedule-ready', 'schedule-condition'):
            from offsite_schedule import tick
            return tick(cfg, managed=args.command == 'schedule-condition')
        policy = operation_policy(args.command, getattr(args, 'remote', False))
        locks = admit(cfg, policy)
        try:
            if args.command == 'scheduled':
                from offsite_schedule import tick
                return tick(cfg, locks, policy=policy)
            return mutate(cfg, args, Commands(cfg, locks), policy)
        finally:
            locks.close_resources()
            if cfg.code_root is not None and policy.kind is not None:
                discard_snapshot(cfg, policy.kind)
    except (OSError, ValueError, RuntimeError, KeyError) as exc:
        if args and args.command in ('schedule-ready', 'schedule-condition', 'scheduled'):
            print(f'offsite: {args.command} could not record a handled outcome ({type(exc).__name__})',
                  file=sys.stderr, flush=True)
            return 1
        print(f'offsite: {exc}', file=sys.stderr, flush=True)
        return 143 if isinstance(exc, Interrupted) else 1


if __name__ == '__main__':
    raise SystemExit(main())
