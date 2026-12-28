"""Identity-bound remote target; every network operation uses fresh cost admission.

remote.json's kind selects the transport: the REST receiver (auth bound to the
registered repository ID) or a plain shared folder through restic's rclone
backend (offsite_smb.py). SMB credentials name no repository, so an smb target
runs restic for nothing but `cat config` until verify() has matched the decrypted
config ID to the registration (plan review R5). The share could still be swapped
after that check; the docs record that residual race.
"""
from dataclasses import dataclass
from itertools import chain, repeat
import json
from pathlib import Path
import time
from typing import Optional

from offsite_config import LIVE_ROOT, METERED_CLI, REMOTE_CONFIG, REMOTE_CONSUMER, TRANSPORT_KINDS, TransportKind
from offsite_config import validate_transport
from offsite_repository import CommandFailed, CommandTimedOut, Interrupted, LocalRepository
from offsite_repository import _write_diagnostics, no_core_dumps, password, records, redacted
import offsite_smb
import offsite_unlimited as strict
from offsite_schedule_state import UploadWindow
from protected_json import read_protected_json

# The only restic commands a repository being registered (init-remote) may run.
REGISTERING_COMMANDS = (('init',), ('cat', 'config'))
VERIFY_COMMAND = ('cat', 'config')
ADMISSION_REFUSAL = ('Remote offsite admission denied or unknown; '
                     'retry explicitly after checking uplink and Tailscale')
COMMAND_ERRORS = {CommandFailed: 'exit', CommandTimedOut: 'timeout', OSError: 'os-error',
                  RuntimeError: 'other-command-error'}
ANTENNA_COMMAND_ERRORS = {strict.ProbeReason.ANTENNA_SSH_TIMEOUT: COMMAND_ERRORS[CommandTimedOut],
                          strict.ProbeReason.ANTENNA_SSH_FAILED: COMMAND_ERRORS[CommandFailed]}
# Only these refusals can retry without a stopped payload.
RETRYABLE_ADMISSION_FAILURES = frozenset({(None, COMMAND_ERRORS[CommandTimedOut]),
                                         ('uplink', 'stale-evidence'),
                                         ('uplink', strict.ProbeReason.CLIENTWAN_DISCONNECTING.value)})
METERED_READ_TIMEOUT = 6
ADMISSION_TIMEOUTS = {'uplink': 35, 'metered': METERED_READ_TIMEOUT,
                      'metered-status': METERED_READ_TIMEOUT, 'tailscale-status': 5,
                      'tailscale-ping': 10, 'route': 5, 'antenna': 12}
PAUSED_RETRY_TIMEOUTS = {**ADMISSION_TIMEOUTS, 'metered': 15, 'metered-status': 15,
                         'tailscale-status': 10, 'tailscale-ping': 12, 'route': 10, 'antenna': 15}
# A peer's Online flag is its session with Tailscale's coordination server, not the
# tunnel: a NAS can stay "offline" there for hours while it answers through the tunnel.
# One TSMP pong proves the WireGuard path to the address end to end. The CLI stops at
# the first pong, retries a try that times out (2 s each, three in all) and fails at
# once on any other error (no matching peer, backend not running): guards repeat
# every few seconds through a run, and one lost packet (about 1 in 130 on 2026-12-17)
# stopped an hour-long restore test.
PEER_PING_ARGS = ('ping', '-c', '3', '--until-direct=false', '--tsmp', '--timeout', '2s')
# This host's own Online flag is likewise its control session (tailscaled sets it from
# health.GetInPollNetMap: false while the map poll reconnects, until the first map
# response). It went false mid-run on 2026-12-17 with every tunnel ping answered and
# stopped the restore test again, so either flag listed false is settled by the ping.
CONTROL_SESSION_REASONS = frozenset({'peer-offline', 'self-offline', 'self-and-peer-offline'})
# A reassociating uplink can briefly lose its identity or online state. Wait only
# with a stopped, verified payload; a policy denial is not a link transition.
PAUSED_METERED_DENIALS = frozenset({'identity-unknown', 'uplink-offline'})
# Default routes can lag reassociation. This may continue a restore pause, never start one.
RESTORE_PAUSE_CONTINUATIONS = frozenset({'metered:incomplete-default-policy'})
# Give uplink transitions time to settle without extending the probe deadline.
PAUSED_RETRY_DELAYS = (5, 10)
PAUSED_RETRY_INTERVAL = 15
PAUSED_RETRY_WINDOW = 240
PAUSED_RETRY_SLICE = 1
# Exact public reasons from the live metering CLI and shared evaluator. Other text,
# including joined unsupported-evidence details, must stay out of diagnostics.
COST_HOLD = 'held on a metered or unknown network'
METERED_DENIAL_REASONS = {
    'stale uplink evidence': 'stale-evidence',
    'incomplete default-policy evidence': 'incomplete-default-policy',
    'selected uplink is not online': 'uplink-offline',
    'selected uplink identity is unknown': 'identity-unknown',
    COST_HOLD: 'policy-hold',
    'incomplete uplink evidence': 'incomplete-evidence',
    'incomplete uplink evidence or invalid metering policy': 'incomplete-evidence-or-invalid-policy',
    'router is unreachable': 'router-unreachable',
}


def tailscale_status_reason(status: object, address: str) -> Optional[str]:
    """Classify decoded local status for a configured address; None permits admission to continue."""
    if not isinstance(status, dict) or not isinstance(status.get('BackendState'), str):
        return 'invalid-response'
    if status['BackendState'] != 'Running':
        return 'backend-not-running'
    own, peers = status.get('Self'), status.get('Peer', {})
    if not isinstance(own, dict) or type(own.get('Online')) is not bool:
        return 'invalid-response'
    if peers is None:  # Tailscale may encode an empty peer map as JSON null.
        return 'peer-missing'
    if not isinstance(peers, dict):
        return 'invalid-response'
    matches, peer_online = 0, None
    for row in peers.values():
        if not isinstance(row, dict):
            return 'invalid-response'
        ips = row.get('TailscaleIPs', [])
        # Keep the previous membership semantics, including for unexpected JSON containers.
        if not isinstance(ips, (list, str, dict)):
            return 'invalid-response'
        if address in ips:
            matches += 1
            peer_online = row.get('Online')
    if matches == 0:
        return 'peer-missing'
    if matches != 1:
        return 'peer-duplicate'
    if type(peer_online) is not bool:
        return 'invalid-response'
    if not own['Online']:
        return 'self-and-peer-offline' if not peer_online else 'self-offline'
    return None if peer_online else 'peer-offline'


def metered_refusal(verdict, unlimited, *, policy=None):
    allowed = verdict.get('allowed')
    if policy and policy.paid and not policy.selected_paid:
        # The controller evaluates selected routes only. A paid standby alone
        # must not produce a cost hold or override any other refusal.
        if allowed is True and verdict == {'allowed': True, 'reason': 'unmetered'}:
            return None
        if allowed is not False:
            return 'metered:invalid-response'
    if policy and policy.selected_paid:
        # cloud_permits returns unknown evidence BEFORE evaluating cost. Require
        # exactly its cost hold, never an approval or an unexpected positive vote.
        if allowed is False and verdict == {'allowed': False, 'reason': COST_HOLD}:
            return None
        if allowed is not False or verdict.get('reason') == COST_HOLD:
            return 'metered:invalid-response'
    reason = verdict.get('reason')
    if allowed is False:
        denial = METERED_DENIAL_REASONS.get(reason, 'denied') if isinstance(reason, str) else 'denied'
        refusal = f'metered:{denial}'
        return PausedRetryOnly(refusal) if denial in PAUSED_METERED_DENIALS else refusal
    if allowed is not True or (unlimited and reason != 'unmetered'):
        return 'metered:invalid-response'
    return None


def route_refusal(route, expected_address):
    if not isinstance(route, list) or len(route) != 1 or not isinstance(route[0], dict):
        return 'route:invalid-response'
    dev = route[0].get('dev')
    if dev != 'tailscale0':
        return 'route:wrong-device' if isinstance(dev, str) else 'route:invalid-response'
    if expected_address is not None and route[0].get('dst') != expected_address:
        return 'route:invalid-response'
    return None


def remote_commands(code_root=None):
    # The uplink collector is frozen with the run; metering admission stays the live CLI.
    root = LIVE_ROOT if code_root is None else Path(code_root)
    return {
        'tailscale': '/usr/bin/tailscale',
        'uplink': str(root / 'backup' / 'icloud_uplink.py'),
        'metered': str(LIVE_ROOT / METERED_CLI),
        'route': '/usr/bin/ip',
    }


def transport_config(path):
    # The one reader of remote.json, which holds the DSM password for kind smb. Callers outside the
    # protected worker (the snapshot's needs_rclone, the dashboard's availability and control) reach
    # it with core dumps still enabled, so the guard lives here rather than at each caller.
    no_core_dumps()
    return validate_transport(read_protected_json(path, 'Unsafe offsite remote configuration'), kinds=TRANSPORT_KINDS)


@dataclass(frozen=True)
class PausedRetryOnly:
    """A refusal that can retry only with verified identity and a proven pause."""
    reason: str

    def __str__(self):
        return self.reason


def uplink_command_refusal(output, diagnostics):
    try:
        # Commands merges stderr into stdout. Accept and relay only the exact
        # collector diagnostic, never arbitrary command output or banners.
        check, detail = None, []
        if output.startswith(strict.POLICY_CHECK_PREFIX):
            line, _, output = output.partition('\n')
            check = strict.PolicyCheck(line.removeprefix(strict.POLICY_CHECK_PREFIX))
        if output.startswith(tuple(strict.EVIDENCE_PREFIXES.values())):
            line, _, output = output.partition('\n')
            detail.append(strict.parse_evidence_detail(line))
        payload = strict.strict_json(output)
        if isinstance(payload, dict) and payload.get('error') == strict.PROBE_ERROR:
            reason = strict.ProbeReason(payload.get('reason'))
            if reason in ANTENNA_COMMAND_ERRORS:
                raise ValueError('antenna reason from router probe')
            refusal = f'uplink:{reason.value}'
            if strict.PAUSED_RETRY_ONLY in payload:
                if (check is None and reason == strict.ProbeReason.CLIENTWAN_DISCONNECTING
                        and payload[strict.PAUSED_RETRY_ONLY] is True):
                    diagnostics.extend(detail)
                    return PausedRetryOnly(refusal)
            elif check is None:
                diagnostics.extend(detail)
                return strict_refusal(reason)
            elif reason == strict.ProbeReason.POLICY_REJECTED:
                diagnostics.append(strict.POLICY_CHECK_PREFIX + check.value)
                diagnostics.extend(detail)
                return refusal
    except (ValueError, RecursionError):
        pass
    return f'uplink:{COMMAND_ERRORS[CommandFailed]}'


def restore_probe_refusal(exc, started):
    # A restore must start over on failure. Only a collector-confirmed router
    # timeout can wait for fresh admission, and only with the payload stopped.
    fallback = f'uplink:{COMMAND_ERRORS[CommandFailed]}'
    if exc.name != 'uplink' or exc.returncode != 1:
        return fallback
    try:
        payload = strict.strict_json(exc.output)
        reason = strict.ProbeReason.ROUTER_SSH_TIMEOUT.value
        if (not isinstance(payload, dict) or payload.keys() != {'error', 'checked_at', 'reason'}
                or payload['error'] != strict.PROBE_ERROR or payload['reason'] != reason):
            return fallback
        strict.check_fresh(payload, started)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return fallback
    return PausedRetryOnly(f'uplink:{reason}')


def antenna_command_failure(exc):
    if isinstance(exc, CommandTimedOut):
        return COMMAND_ERRORS[CommandTimedOut]
    try:
        payload = strict.strict_json(exc.output)
        if payload.keys() == {'error', 'reason', 'checked_at'} and payload['error'] == strict.PROBE_ERROR:
            return ANTENNA_COMMAND_ERRORS.get(strict.ProbeReason(payload['reason']))
    except (ValueError, AttributeError, RecursionError):
        pass  # Only the fixed transport failures may yield to an already known outage.
    return None


@dataclass(frozen=True)
class UploadPolicy:
    """One admission pass, never cached across probes or paused retries."""
    metered: frozenset[str]
    window: UploadWindow | None
    paid: frozenset[str]
    selected_paid: bool

    @classmethod
    def check(cls, evidence, metered, standby, window):
        paid = strict.paid_starlink(evidence, metered) if window is not None else frozenset()
        strict.reject_metered(evidence, metered, standby, paid=paid)
        selected_paid = any(row['name'] in paid for row in evidence['router']['route_members'])
        return cls(metered, window, paid, selected_paid)

    def unchanged(self, status, evidence, read_window):
        # Ping and route can span edits; compare the FULL list even on a paid pass.
        current = strict.check_policy(status, evidence)
        if self.paid and read_window() != self.window:
            raise strict.ProbeRefused(strict.ProbeReason.METERED_UPLINK)
        strict.reject_metered(evidence, current, {}, paid=self.paid)
        return current == self.metered


def report_strict_refusal(exc, diagnostics):
    if exc.check is not None:
        diagnostics.append(strict.POLICY_CHECK_PREFIX + exc.check.value)
    if exc.detail is not None:
        diagnostics.append(exc.detail)
    return strict_refusal(exc.reason, paused_retry_only=exc.paused_retry_only)


def strict_refusal(reason, *, paused_retry_only=False):
    refusal = f'uplink:{reason.value}'
    if paused_retry_only or reason in (strict.ProbeReason.CLIENTWAN_OFFLINE, strict.ProbeReason.UPLINK_OFFLINE):
        return PausedRetryOnly(refusal)
    return refusal


def _retryable_admission(reason, *, allow_paused_only):
    if isinstance(reason, PausedRetryOnly):
        return allow_paused_only
    stage, _, failure = reason.partition(':')
    return {(None, failure), (stage, failure)} & RETRYABLE_ADMISSION_FAILURES


def _format_stages(stages):
    return ' '.join(f'{stage}={seconds:.3f}s' for stage, seconds in stages.items()) or 'none'


def _retry_diagnostic(phase, attempt, settled, paused, reason, stages):
    result = 'ok' if reason is None else f'{phase}:{reason}'
    return (f'offsite: admission retry attempt={attempt} settle={settled:.3f}s paused={paused:.3f}s '
            f'result={result} stages {_format_stages(stages)}')


class RemoteRepository(LocalRepository):
    remote = True

    def __init__(self, cfg, commands, label, *, registering=False, parallel_reads=False, restore_test=False):
        """registering=True: the label has no registration yet (init-remote), so only
        REGISTERING_COMMANDS run, with no marker check and no verify()."""
        super().__init__(cfg, commands, label)
        # Optional binaries are not consulted for any local v1 operation.
        for name, path in remote_commands(cfg.code_root).items():
            commands.cfg.commands.setdefault(name, path)
        self.registering = registering
        self.parallel_reads = parallel_reads
        self.restore_test = restore_test
        self.marker = self.transport = self.auth = self.rclone_env = self.transport_kind = None
        self.options, self.secrets, self.verified = (), (), False
        self.schedule = self.upload_window = None

    def require_unlimited(self, schedule, *, upload_window=None):
        """Pin this run, including manual resume, to its original private opt-in."""
        from offsite_schedule_state import validate_schedule
        expected = validate_schedule(schedule, time.time())
        if (self.registering or not expected['enabled'] or expected['label'] != self.label
                or (self.schedule is not None and self.schedule != expected)):
            raise Interrupted('Invalid offsite schedule binding')
        self.schedule = expected.copy()
        self.upload_window = upload_window  # Only scheduled workers and their readiness check opt in.

    def _schedule_matches(self):
        from offsite_schedule_state import load_schedule
        return (self.transport_kind == TransportKind.SMB and self.marker is not None and self.schedule is not None
                and self.marker['repo_id'] == self.schedule['repo_id'] and load_schedule(self.cfg) == self.schedule)

    def configure(self):
        no_core_dumps()  # before remote.json's password (SMB or transport) is read
        cfg = self.cfg
        if self.registering:
            self.marker = None
        else:
            self.marker = records(cfg)['repos'].get(self.label)
            if self.marker is None:
                raise ValueError('Remote target is not a registered seeded repository')
        transport = transport_config(cfg.state / REMOTE_CONFIG)
        kind = TransportKind(transport.get('kind', TransportKind.REST))
        if self.parallel_reads and kind != TransportKind.SMB:
            raise ValueError('--smb-parallel requires a shared-folder SMB target')
        secret = transport['password' if kind == TransportKind.SMB else 'transport_password']
        password(cfg)
        if secret == cfg.password.read_text().strip():
            raise ValueError('Transport password must not be the restic encryption password')
        if kind == TransportKind.SMB:
            self.configure_smb(transport)
        elif self.registering or self.marker is None:
            # A REST receiver authenticates as an already known repository ID.
            raise ValueError('Only a kind smb remote can be initialized from the Pi')
        else:
            self.path = 'rest:http://{}:{}/'.format(transport['address'], transport['port'])
            self.auth = (self.marker['repo_id'], transport['transport_password'])
            self.secrets = (transport['transport_password'],)
        self.transport_kind = kind
        self.transport = transport

    def configure_smb(self, transport):
        rclone = self.commands.cfg.commands['rclone']
        if self.commands.deadline is None:
            offsite_smb.check_rclone_version(rclone)
            obscured = offsite_smb.obscure(rclone, transport['password'])
        else:
            offsite_smb.check_rclone_version(rclone, run=self.commands.run_setup)
            obscured = offsite_smb.obscure(rclone, transport['password'], run=self.commands.run_setup)
        self.path = offsite_smb.restic_repository(transport)
        self.options = tuple(offsite_smb.restic_options(rclone))
        self.rclone_env = offsite_smb.rclone_environment(transport, obscured, {})
        self.secrets = (transport['password'], obscured)

    def network_guard(self):
        self.commands.allowed()
        phase = 'after-identity-verification' if self.verified else 'before-identity-verification'
        try:
            if self.transport is None:
                self.configure()
        except CommandTimedOut:
            self.commands.allowed()
            raise Interrupted(f'{ADMISSION_REFUSAL} [{phase}:transport:timeout]') from None
        started, stages, diagnostics = time.monotonic(), {}, []
        reason = self._bounded_admission_refusal(stages, diagnostics)
        if reason is None:
            return
        # A stop that lands while a check fails or times out is the real cause.
        self.commands.allowed()
        if self.commands.budget_left() and _retryable_admission(reason, allow_paused_only=self.verified):
            self._retry_admission(phase, reason, started, stages, diagnostics)
            return
        if diagnostics:
            _write_diagnostics(diagnostics)
        raise Interrupted(f'{ADMISSION_REFUSAL} [{phase}:{reason}]') from None

    def _retry_admission(self, phase, first_reason, started, stages, first_diagnostics=()):
        pause_start = time.monotonic()
        deadline = pause_start + PAUSED_RETRY_WINDOW
        # The first refusal's evidence detail says which link-down shape started the pause.
        diagnostics = [*first_diagnostics, f'offsite: admission retry starting [{phase}:{first_reason}] '
                       f'elapsed={pause_start - started:.3f}s stages {_format_stages(stages)}']
        attempt, reason = 0, first_reason
        try:
            with self.commands.pause_payload(diagnostics) as paused:
                confirmed_at = time.monotonic() if paused else None
                self.commands.allowed()
                if paused is None and _retryable_admission(reason, allow_paused_only=False):
                    stages = {}
                    attempt, reason = 1, self._bounded_admission_refusal(stages, diagnostics)
                    self.commands.allowed()
                    diagnostics.append(_retry_diagnostic(phase, attempt, 0, 0, reason, stages))
                elif paused:
                    attempt, reason = self._retry_paused(phase, reason, confirmed_at, deadline, diagnostics)
                # On failure the supervisor kills any members it stopped without continuing them.
                if reason is not None:
                    elapsed = 0 if confirmed_at is None else time.monotonic() - confirmed_at
                    diagnostics.append(f'offsite: admission retry gave up attempts={attempt} paused={elapsed:.3f}s '
                                       f'[{phase}:{reason}]')
                    raise Interrupted(f'{ADMISSION_REFUSAL} [{phase}:{reason}]') from None
            diagnostics.append(f'offsite: admission check retried after [{phase}:{first_reason}] (attempt {attempt})')
        finally:
            # No journal I/O before trying SIGSTOP or between fresh admission and SIGCONT.
            _write_diagnostics(diagnostics)

    def _retry_paused(self, phase, reason, confirmed_at, deadline, diagnostics):
        # Cap the probe subprocesses as well as the settle waits; a late pass cannot resume the payload.
        attempts = 0
        with self.commands.limit_probe_deadline(deadline) as deadline:
            for delay in chain(PAUSED_RETRY_DELAYS, repeat(PAUSED_RETRY_INTERVAL)):
                settle_start = time.monotonic()
                retryable = (_retryable_admission(reason, allow_paused_only=self.verified)
                             or (self.restore_test and self.verified and reason in RESTORE_PAUSE_CONTINUATIONS))
                if not retryable or not self._settle_paused(delay, deadline):
                    break
                settled = time.monotonic() - settle_start
                attempts += 1
                stages = {}
                refusal = self._admission_refusal(stages, diagnostics, PAUSED_RETRY_TIMEOUTS, require_fresh=True)
                self.commands.allowed()
                diagnostics.append(_retry_diagnostic(phase, attempts, settled, time.monotonic() - confirmed_at,
                                                     refusal, stages))
                if refusal is None:
                    if self.commands.budget_left():
                        return attempts, None
                    break
                reason = refusal
        return attempts, reason

    def _settle_paused(self, delay, deadline):
        settle_until = time.monotonic() + delay
        if settle_until >= deadline:
            return False
        while self.commands.budget_left():
            remaining = settle_until - time.monotonic()
            if remaining <= 0:
                return self.commands.budget_left()
            time.sleep(min(PAUSED_RETRY_SLICE, remaining))
            self.commands.allowed()
        return False

    def _bounded_admission_refusal(self, stages, diagnostics):
        if not self.commands.budget_left():
            return 'advisory:timeout'
        reason = self._admission_refusal(stages, diagnostics)
        if reason is None and not self.commands.budget_left():
            return 'advisory:timeout'
        return reason

    def _router_request(self):
        if self.schedule is None:
            return None, (strict.RESTORE_FLAG,) if self.restore_test else ()
        window = self.upload_window() if self.upload_window else None
        return window, (strict.WINDOW_ROUTER_FLAG if window is not None else strict.ROUTER_FLAG,)

    def _uplink_failure(self, exc, started, diagnostics):
        if self.schedule is not None:
            return uplink_command_refusal(exc.output, diagnostics)
        if self.restore_test:
            return restore_probe_refusal(exc, started)
        return f'uplink:{COMMAND_ERRORS[CommandFailed]}'

    def _admission_refusal(self, stages, diagnostics, timeouts=ADMISSION_TIMEOUTS, *, require_fresh=False):
        # Only fixed stage and reason tokens can reach stderr, status, history or notifications.
        stage, failure = 'transport', 'reread-failed'
        try:
            transport = self.transport
            if transport is None or transport_config(self.cfg.state / REMOTE_CONFIG) != transport:
                return 'transport:changed'
            # A repository being registered has no record to compare yet.
            stage = 'registration'
            if not self.registering and records(self.cfg)['repos'].get(self.label) != self.marker:
                return 'registration:changed'
            stage, failure = 'password', 'check-failed'
            password(self.cfg)
            unlimited = self.schedule is not None
            decode = strict.strict_json if unlimited else json.loads
            stage, failure = 'schedule', 'reread-failed'
            if unlimited and not self._schedule_matches():
                return 'schedule:changed'
            # Always use the frozen collector and the live admission CLI. No
            # cached verdict, even when a previous guard succeeded seconds ago.
            started = time.monotonic()
            stage, failure = 'uplink', None
            window, flags = self._router_request()
            raw = self._run_probe(stages, stage, timeouts, 'uplink', *flags)
            if unlimited:
                evidence, policy, reason = self._strict_uplink(raw, started, stages, diagnostics, timeouts, window)
                if reason is not None:
                    return reason
                raw = json.dumps(evidence)
            stage, failure = 'metered', None
            response = self._run_probe(stages, stage, timeouts, 'metered', 'admit', REMOTE_CONSUMER, input_text=raw)
            failure = 'invalid-response'
            reason = metered_refusal(decode(response), unlimited, policy=policy if unlimited else None)
            if reason:
                return reason
            stage, failure = 'tailscale-status', None
            response = self._run_probe(stages, stage, timeouts, 'tailscale', 'status', '--json')
            failure = 'invalid-response'
            status = decode(response)
            reason = tailscale_status_reason(status, transport['address'])
            if reason in CONTROL_SESSION_REASONS:
                stage, failure = 'tailscale-ping', None
                reason = self._peer_ping_refusal(stages, timeouts, transport['address'], reason)
                if reason is not None:
                    return reason
                stage, failure = 'tailscale-status', 'invalid-response'
            elif reason is not None:
                return f'tailscale-status:{reason}'
            if unlimited:
                strict.check_peer_ips(status)
            stage, failure = 'route', None
            response = self._run_probe(stages, stage, timeouts, 'route', '-j', '-4', 'route', 'get', transport['address'])
            failure = 'invalid-response'
            reason = route_refusal(decode(response), transport['address'] if unlimited else None)
            if reason:
                return reason
            if unlimited:
                stage, failure = 'metered-status', None
                response = self._run_probe(stages, stage, timeouts, 'metered', 'status', '--json')
                failure = 'invalid-response'
                if not policy.unchanged(decode(response), evidence, self.upload_window):
                    return 'metered-status:changed'
                stage, failure = 'schedule', 'reread-failed'
                if not self._schedule_matches() or records(self.cfg)['repos'].get(self.label) != self.marker:
                    return 'schedule:changed'
            if unlimited or require_fresh:
                stage, failure = 'uplink', 'stale-evidence'
                strict.check_fresh(evidence if unlimited else decode(raw), started)
            return None
        except Interrupted:
            raise
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError, OverflowError) as exc:
            if isinstance(exc, strict.ProbeRefused):
                return report_strict_refusal(exc, diagnostics)
            if failure is None and stage == 'uplink' and isinstance(exc, CommandFailed):
                return self._uplink_failure(exc, started, diagnostics)
            if failure is None:
                failure = next((reason for kind, reason in COMMAND_ERRORS.items() if isinstance(exc, kind)),
                               'invalid-response')
            return f'{stage}:{failure}'

    def _strict_uplink(self, raw, started, stages, diagnostics, timeouts, window):
        stage, failure = 'uplink', 'invalid-response'
        try:
            evidence = strict.strict_json(raw)
            names = strict.check_evidence(evidence, allow_online_wan=window is not None)
            stage, failure = 'uplink', 'stale-evidence'
            strict.check_fresh(evidence, started)
            strict.reject_starwan(evidence, names)
            stage, failure = 'metered-status', None
            response = self._run_probe(stages, stage, timeouts, 'metered', 'status', '--json')
            failure = 'invalid-response'
            metered = strict.check_policy(strict.strict_json(response), evidence)
            # A later probe can fail or age out; neither can undo a known denial.
            policy = UploadPolicy.check(evidence, metered, {}, window)
            standby = {}
            if evidence['offsite']['wan_up']:
                stage, failure = 'uplink', 'stale-evidence'
                strict.check_fresh(evidence, started)
                stage, failure = 'antenna', None
                selected = 'wan' in names
                online_standby = strict.online_standby(evidence, names)
                flag = strict.ANTENNA_MEMBER_FLAG if selected or online_standby else strict.ANTENNA_FLAG
                try:
                    response = self._run_probe(stages, stage, timeouts, 'uplink', flag)
                except (CommandFailed, CommandTimedOut) as exc:
                    failure = antenna_command_failure(exc)
                    if failure is not None and not selected:
                        strict.check_station_links(evidence, names)
                    if online_standby:
                        diagnostics.append('offsite: standby antenna probe failed')
                        raise strict.standby_refusal() from None
                    raise
                failure = 'invalid-response'
                try:
                    antenna = strict.strict_json(response)
                    if selected or online_standby:
                        strict.check_selected_antenna(antenna)
                        evidence['ubnt'] = antenna
                    else:
                        strict.check_standby_antenna(antenna)
                        standby = antenna
                except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                    if online_standby:
                        diagnostics.append('offsite: invalid standby antenna proof')
                        raise strict.standby_refusal() from None
                    raise
                policy = UploadPolicy.check(evidence, metered, standby, window)
            stage, failure = 'uplink', 'stale-evidence'
            strict.check_fresh(evidence, started)
            if not strict.check_links(evidence, names, standby, paid=policy.paid):
                return None, None, 'antenna:exit'
            return evidence, policy, None
        except Interrupted:
            raise
        except strict.ProbeRefused as exc:
            return None, None, report_strict_refusal(exc, diagnostics)
        except (OSError, ValueError, RuntimeError, TypeError, AttributeError, KeyError, OverflowError) as exc:
            if failure is None:
                failure = next((reason for kind, reason in COMMAND_ERRORS.items() if isinstance(exc, kind)),
                               'invalid-response')
            return None, None, f'{stage}:{failure}'

    def _peer_ping_refusal(self, stages, timeouts, address, reason):
        # A tunnel loss can clear before the control flags recover. Keep the original
        # status reason on a failed ping and allow fresh checks only while paused.
        try:
            self._run_probe(stages, 'tailscale-ping', timeouts, 'tailscale', *PEER_PING_ARGS, address)
        except CommandFailed:
            return PausedRetryOnly(f'tailscale-status:{reason}')
        return None

    def _run_probe(self, stages, stage, timeouts, name, *args, **kwargs):
        started = time.monotonic()
        try:
            return self.commands.run(name, *args, timeout=timeouts[stage], probe_priority=True, **kwargs)
        finally:
            stages[stage] = stages.get(stage, 0) + (time.monotonic() - started)

    def exact_mount(self, label=None, *, cleanup=False):
        if label is not None:
            return super().exact_mount(label, cleanup=cleanup)
        self.network_guard()
        return self.path

    def mount_source(self, label, on_mount=None):
        if label == self.label:
            return False
        return super().mount_source(label, on_mount=on_mount)

    def hold_target(self):
        # This is a network repository, never a local offsite disk.
        return None

    def unmount(self):
        return None

    def restic(self, *args, copy_stats=False, **kwargs):
        command = tuple(map(str, args))
        if self.registering and command not in REGISTERING_COMMANDS:
            raise RuntimeError('Registering a remote repository runs only restic init and cat config')
        source_guard = kwargs.pop('guard', None)
        def guard():
            self.network_guard()
            if source_guard:
                source_guard()
        guard()
        if (self.transport_kind == TransportKind.SMB and not self.registering and not self.verified
                and command != VERIFY_COMMAND):
            raise RuntimeError('Shared-folder repository identity must be verified before any other restic command')
        options = self.options
        if self.parallel_reads and self.verified and self.transport_kind == TransportKind.SMB:
            # Only the data command, never identity checks or encrypted receipt lookups.
            if ((command[:1] == ('restore',) and '--verify' in command)
                    or command[:2] == ('check', '--read-data-subset')):
                options = (*options, *offsite_smb.PARALLEL_READ_OPTIONS)
        if copy_stats:
            if (self.transport_kind != TransportKind.SMB or not self.verified or self.schedule is None
                    or command[:1] != ('copy',) or source_guard is None or kwargs.get('line') is None):
                raise RuntimeError('Transfer telemetry requires a guarded scheduled SMB copy')
            options = offsite_smb.restic_options(self.commands.cfg.commands['rclone'], copy_stats=True)
        result = self.commands.run('restic', '--repo', self.path, '--password-file',
                                   self.cfg.password, '--no-cache', *options, *args,
                                   rest_auth=self.auth, rclone_env=self.rclone_env, redact=self.secrets,
                                   guard=guard, **kwargs)
        guard()
        return result

    def redact(self, text):
        return redacted(text, self.secrets)

    def verify(self, *, guard=None, expected_chunker=None):
        if self.registering:
            raise RuntimeError('A repository being registered has no recorded identity to verify')
        password(self.cfg)
        options = {'guard': guard} if guard is not None else {}
        actual = json.loads(self.restic(*VERIFY_COMMAND, **options))
        if not isinstance(actual, dict) or self.marker is None or actual.get('id') != self.marker['repo_id']:
            raise RuntimeError('Unknown repository ID: remote decrypted config does not match registration')
        if expected_chunker is not None and actual.get('chunker_polynomial') != expected_chunker:
            raise RuntimeError('Remote repository chunker does not match staging repository')
        self.verified = True
        return self.marker

    def check(self, subset=None):
        from offsite_receipts import evidence_operation
        def operation():
            self.verify()
            options = ['--read-data-subset', subset] if subset else []
            return self.redact(self.restic('check', *options, timeout=None))
        return evidence_operation(self, 'check', operation, subset=subset)
