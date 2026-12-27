#!/usr/bin/env python3
"""Read-only, fail-closed uplink evidence for the direct iCloud uploader."""
from contextlib import suppress
import json
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import connectivity_status


# One probe is the evidence helper (run by the worker) plus this admission call.
HELPER_TIMEOUT_SECONDS = 35
# The low-priority backup can spend five seconds waiting for CPU just to
# launch admit. Transfers stay stopped and admit still checks evidence age.
ADMIT_TIMEOUT_SECONDS = 10
PROBE_TIMEOUT_SECONDS = HELPER_TIMEOUT_SECONDS + ADMIT_TIMEOUT_SECONDS

# Refusals that mean the uplink could not be classified, never a verified
# metered verdict: shared/metered rules.unknown() and evidence.normalize()
# reasons, admission failures, and the worker's own helper failure. Cloud
# workers hold and re-probe these for a bounded grace; every other refusal
# (a metered or forced-metered verdict) defers at once. pi/tests/backup/
# test_icloud_uplink.py checks every producer's literals against this set.
UNKNOWN_UPLINK_REASONS = frozenset({
    'selected uplink identity is unknown',
    'selected uplink is not online',
    'stale uplink evidence',
    'incomplete default-policy evidence',
    'unrecognized Pi route or VPN route',
    'source-specific routing rules need review',
    'IPv6 routing is unverified or unsupported',
    'router is unreachable',
    'unrecognized selected uplink',
    'incomplete uplink evidence',
    'incomplete uplink evidence or invalid metering policy',
    'metering admission is unavailable',
    'cannot verify current uplinks',
})
# rules.dendelion_verdict joins several evidence.normalize() reasons with this.
REASON_SEPARATOR = '; '


def uplink_unknown(reason):
    """True when every part of an admission refusal says 'could not tell'."""
    parts = reason.split(REASON_SEPARATOR) if isinstance(reason, str) else []
    return bool(parts) and all(part in UNKNOWN_UPLINK_REASONS for part in parts)


def decide(evidence, consumer_id='pi.icloud_backup', command=subprocess.run):
    # Keep long-lived flat cloud workers outside immutable package releases.
    # Only the short-lived admission CLI imports the shared metering policy.
    try:
        result = command(['/home/pi/scripts/vanpi-metered', 'admit', consumer_id],
                         input=json.dumps(evidence), capture_output=True, text=True,
                         timeout=ADMIT_TIMEOUT_SECONDS)
        payload = json.loads(result.stdout)
        if (result.returncode or not isinstance(payload, dict)
                or type(payload.get('allowed')) is not bool or not isinstance(payload.get('reason'), str)):
            raise ValueError('invalid admission response')
        return payload['allowed'], payload['reason']
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        return False, 'metering admission is unavailable'


ROUTER_IDENTITIES = r'''
set -e
/sbin/uci -q show mwan3 | /bin/sed -n 's/^mwan3\.\([^.=]*\)=rule$/RULE \1/p'
for iface in clientwan lifiwan starwan; do
    state=$(/bin/ubus call network.interface.$iface status 2>/dev/null) || {
        printf 'UP %s false\n' "$iface"; continue;
    }
    up=$(printf '%s' "$state" | /usr/bin/jsonfilter -e '@.up') || up=false
    printf 'UP %s %s\n' "$iface" "$up"
    if [ "$up" = true ]; then
        dev=$(printf '%s' "$state" | /usr/bin/jsonfilter -e '@.l3_device') || continue
        case "$dev" in ''|*[!a-zA-Z0-9_.:-]*) continue;; esac
        info=$(/bin/ubus -S call iwinfo info "{\"device\":\"$dev\"}") || continue
        printf 'RADIO %s %s\n' "$iface" "$info"
    fi
done
'''

ROUTER_ROUTES = ("printf '__VAN_DASH_DEFAULT_POLICY__='; "
                 "/sbin/uci -q get mwan3.default_rule_v4.use_policy; "
                 "/usr/sbin/mwan3 policies")


ORDINARY_ROUTER_QUERY = ROUTER_ROUTES + '\n' + ROUTER_IDENTITIES
RUNUSER = '/usr/sbin/runuser'
SSH_STOP_POLL_SECONDS = 0.2
SSH_STOP_GRACE_SECONDS = 0.25


def terminate_ssh_group(child):
    # Only signal while Popen still owns the unreaped leader. Do not poll or
    # wait between signals, even if TERM has already made the leader exit.
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if child.returncode is not None:
            return
        with suppress(ProcessLookupError):
            os.killpg(child.pid, sig)
        if sig == signal.SIGTERM:
            time.sleep(SSH_STOP_GRACE_SECONDS)
    child.wait()


def wait_for_ssh(child, args, timeout, stopped):
    deadline = time.monotonic() + timeout
    while True:
        if stopped():
            raise InterruptedError('uplink SSH stopped')
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(args, timeout)
        try:
            return child.communicate(timeout=min(remaining, SSH_STOP_POLL_SECONDS))
        except subprocess.TimeoutExpired:
            pass  # Check the stop flag while the child is in its own session.


def run_delegated_ssh(args, timeout):
    stopping = False

    def stop(_signum, _frame):
        # Do not raise during Popen: a signal can arrive just after it forks.
        nonlocal stopping
        stopping = True

    previous = {sig: signal.signal(sig, stop) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        # runuser forks SSH in this same process group. Neither child needs
        # the collector's root environment or backup lock descriptors. If the
        # collector cannot handle TERM, the outer group's KILL cannot reach SSH.
        with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              encoding='utf-8', errors='replace',
                              close_fds=True, start_new_session=True,
                              env={'PATH': '/usr/bin:/bin', 'LC_ALL': 'C'}) as child:
            try:
                stdout, stderr = wait_for_ssh(child, args, timeout, lambda: stopping)
            except BaseException:
                terminate_ssh_group(child)
                raise
            if stopping:
                raise InterruptedError('uplink SSH stopped')
            return subprocess.CompletedProcess(args, child.returncode, stdout, stderr)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def run_probe_command(args, timeout):
    if args[0] == RUNUSER:
        return run_delegated_ssh(args, timeout)
    return connectivity_status.run_command(args, timeout=timeout)


def ssh_evidence_command(command, as_pi, prefix):
    if not as_pi:
        return command

    def run(args, timeout):
        result = command(args, timeout=timeout)
        if result.returncode == 0 and '\ufffd' in result.stdout:
            # Ignore a damaged leading banner, but never admit a lossy SSID,
            # route member or rule (two damaged SSIDs could compare equal).
            lines = result.stdout.splitlines(keepends=True)
            for index, line in enumerate(lines):
                if line.lstrip().startswith(prefix):
                    evidence = ''.join(lines[index:])
                    if '\ufffd' not in evidence:
                        return subprocess.CompletedProcess(args, 0, evidence, result.stderr)
                    break
            raise ValueError('undecodable uplink evidence')
        return result

    return run


def antenna_identity(as_pi):
    identity = connectivity_status.UBNT_IDENTITY
    if not as_pi:
        return identity
    configured = os.environ.get('CONNECTIVITY_UBNT_IDENTITY')
    if configured is not None:
        return configured  # OpenSSH resolves a tilde as pi; preserve explicit absolute paths.
    # connectivity_status already expanded the default against root's home at import time.
    return '~/' + Path(identity).relative_to(Path.home()).as_posix()


def probe_ssh_args(target, identity=None, *, as_pi=False):
    args = connectivity_status._ssh_args(target, identity)
    if as_pi:
        # Never create or trust a multiplexing socket in pi's home from root.
        return [RUNUSER, '-u', 'pi', '--', '/usr/bin/ssh', '-S', 'none', *args[1:-1], '--', args[-1]]
    # Reuse the authenticated LAN connection, never the probe result. Slow
    # antenna key exchange otherwise suspends cloud traffic on every check.
    directory = Path.home() / '.vanpi-icloud-uplink'
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('unsafe uplink connection directory')
    return args[:-1] + ['-o', 'ControlMaster=auto', '-o', 'ControlPersist=30s',
                       '-o', 'ControlPath=' + str(directory / '%C'), args[-1]]


def local_routes(command, wall_clock, decode):
    evidence = {'checked_at': wall_clock(), 'ubnt': {}}
    route = command(['/usr/bin/ip', '-j', '-4', 'route', 'get', '1.1.1.1'], timeout=5)
    route.check_returncode()
    routes = decode(route.stdout)
    if not isinstance(routes, list) or len(routes) != 1 or not isinstance(routes[0], dict):
        raise ValueError('ambiguous local route')
    evidence['local_route'] = routes[0]
    ipv6 = command(['/usr/bin/ip', '-j', '-6', 'route', 'show', 'default'], timeout=5)
    ipv6.check_returncode()
    evidence['ipv6_defaults'] = decode(ipv6.stdout)
    return evidence


def collect_offsite(flag, command=run_probe_command, wall_clock=time.time):
    import offsite_unlimited as strict
    if os.geteuid() != 0:
        raise ValueError('offsite probes require the transfer identity')
    if flag == strict.RESTORE_FLAG:
        # Preserve ordinary admission; distinguish only the inner router deadline,
        # which otherwise exits before the worker can observe its outer timeout.
        try:
            return collect(command, wall_clock)
        except subprocess.TimeoutExpired as exc:
            if exc.cmd and exc.cmd[0] == RUNUSER and exc.cmd[-1] == ORDINARY_ROUTER_QUERY:
                raise strict.ProbeRefused(strict.ProbeReason.ROUTER_SSH_TIMEOUT) from None
            raise
    if flag in (strict.ANTENNA_FLAG, strict.ANTENNA_MEMBER_FLAG):
        selected = flag == strict.ANTENNA_MEMBER_FLAG
        antenna = ssh_evidence_command(command, True, 'ath0 ')
        query = strict.ANTENNA_MEMBER_QUERY if selected else connectivity_status.UBNT_ASSOCIATION_COMMAND
        args = probe_ssh_args(connectivity_status.UBNT_TARGET, antenna_identity(True), as_pi=True)
        try:
            result = antenna(args + [query], timeout=8)
            result.check_returncode()
        except subprocess.TimeoutExpired:
            raise strict.ProbeRefused(strict.ProbeReason.ANTENNA_SSH_TIMEOUT) from None
        except (OSError, subprocess.CalledProcessError):
            raise strict.ProbeRefused(strict.ProbeReason.ANTENNA_SSH_FAILED) from None
        return strict.antenna_evidence(result.stdout, connectivity_status.MAC_ADDRESS, selected=selected)
    if flag not in (strict.ROUTER_FLAG, strict.WINDOW_ROUTER_FLAG):
        raise ValueError('unknown probe')
    try:
        evidence = local_routes(command, wall_clock, strict.strict_json)
    except (OSError, ValueError, subprocess.SubprocessError):
        raise strict.ProbeRefused(strict.ProbeReason.LOCAL_ROUTE_FAILED) from None
    evidence.update(collect_offsite_router(command, strict, allow_online_wan=flag == strict.WINDOW_ROUTER_FLAG))
    return evidence


def collect_offsite_router(command, strict, *, allow_online_wan=False):
    router = ssh_evidence_command(command, True, strict.HEADER)
    try:
        result = router(probe_ssh_args(connectivity_status.ROUTER_TARGET, as_pi=True)
                        + [strict.ROUTER_QUERY], timeout=10)
    except subprocess.TimeoutExpired:
        raise strict.ProbeRefused(strict.ProbeReason.ROUTER_SSH_TIMEOUT) from None
    except OSError:
        raise strict.ProbeRefused(strict.ProbeReason.ROUTER_SSH_FAILED) from None
    except ValueError:
        raise strict.ProbeRefused(strict.ProbeReason.POLICY_REJECTED, strict.PolicyCheck.ROUTER_OUTPUT) from None
    if result.returncode:
        # SSH itself reports 255. The query prints its marker before any
        # fallible lookup, so an early runuser failure is not a query error.
        if result.returncode != 255 and strict.HEADER in result.stdout.splitlines():
            raise strict.ProbeRefused(strict.ProbeReason.REMOTE_QUERY_FAILED)
        raise strict.ProbeRefused(strict.ProbeReason.ROUTER_SSH_FAILED)
    return strict.router_evidence(result.stdout, connectivity_status.MAC_ADDRESS, allow_online_wan=allow_online_wan)


def collect(command=run_probe_command, wall_clock=time.time):
    # Backup admission needs fresh routing/association evidence, not dashboard
    # radio statistics or a reachability ping to an unused antenna.
    as_pi = os.geteuid() == 0
    evidence = local_routes(command, wall_clock, json.loads)
    router_command = ssh_evidence_command(command, as_pi, '__VAN_DASH_DEFAULT_POLICY__=')
    query = router_command(probe_ssh_args(connectivity_status.ROUTER_TARGET, as_pi=as_pi)
                           + [ORDINARY_ROUTER_QUERY], timeout=10)
    query.check_returncode()
    policy, members = connectivity_status.parse_mwan3_default_route(query.stdout)
    evidence['router'] = {'reachable': True, 'default_policy': policy, 'route_members': members}
    rules, uplinks = [], {}
    for line in query.stdout.splitlines():
        if line.startswith('RULE '):
            rules.append(line[5:])
        elif line.startswith(('UP ', 'RADIO ')):
            kind, name, value = line.split(' ', 2)
            uplink = uplinks.setdefault(name, {})
            if kind == 'UP':
                uplink['up'] = value == 'true'
            else:
                radio = json.loads(value)
                uplink.update({key: radio.get(key) for key in ('ssid', 'bssid', 'mode')})
    for uplink in uplinks.values():
        ssid = uplink.get('ssid')
        bssid = uplink.get('bssid', '')
        associated = (uplink.get('up') and uplink.get('mode') == 'Client'
                      and isinstance(bssid, str) and isinstance(ssid, str)
                      and connectivity_status.MAC_ADDRESS.fullmatch(bssid)
                      and bssid.lower() not in ('00:00:00:00:00:00', 'ff:ff:ff:ff:ff:ff'))
        uplink.update(ssid_configured=None, ssid_verified=ssid if associated else None,
                      starlink=connectivity_status.is_starlink_ssid(ssid))
    evidence['rule_names'] = sorted(rules)
    evidence['wireless_uplinks'] = uplinks
    if any(m['name'] == 'wan' and m['percent'] > 0 for m in members):
        association, radio = connectivity_status.collect_ubnt_association(
            ssh_evidence_command(command, as_pi, 'ath0 '),
            probe_ssh_args(connectivity_status.UBNT_TARGET, antenna_identity(as_pi), as_pi=as_pi),
            connectivity_status.UBNT_STATUS_COMMAND)
        association.check_returncode()
        evidence['ubnt'] = {'reachable': True, **radio,
                            **connectivity_status.verified_ubnt_identity(association.stdout),
                            'starlink': connectivity_status.is_starlink_ssid(radio['ssid'])}
    return evidence


def offsite_cli_evidence(flag):
    # Keep the ordinary cloud collector independent of the offsite loader.
    import offsite_unlimited as strict
    try:
        return collect_offsite(flag), 0
    except strict.ProbeRefused as exc:
        if exc.check is not None:
            print(strict.POLICY_CHECK_PREFIX + exc.check.value, file=sys.stderr, flush=True)
        if exc.detail is not None:
            print(exc.detail, file=sys.stderr, flush=True)
        evidence = {'error': strict.PROBE_ERROR, 'checked_at': time.time(), 'reason': exc.reason.value}
        if exc.paused_retry_only:
            evidence[strict.PAUSED_RETRY_ONLY] = True
        return evidence, 1


def main(argv):
    try:
        if len(argv) > 1:
            raise ValueError('unknown probe')
        evidence, code = offsite_cli_evidence(argv[0]) if argv else (collect(), 0)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, OverflowError, subprocess.SubprocessError):
        # Do not expose credentials, SSH output, SSIDs, or HTTP URLs in job logs.
        evidence, code = {'error': 'uplink inspection failed', 'checked_at': time.time()}, 1
    print(json.dumps(evidence))
    return code


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
