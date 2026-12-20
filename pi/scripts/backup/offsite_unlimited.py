"""Positive evidence for the pinned offsite uplink, never a metering override.

The dashboard parsers deliberately tolerate partial reports. Here a skipped row
could be a second uplink. Parse the complete reports inside the frozen collector;
return just the evidence needed by the worker and the live metering CLI.
"""
from contextlib import contextmanager
from enum import Enum
import ipaddress
import json
import math
import re
import time

from offsite_config import REMOTE_CONSUMER

ROUTER_FLAG = '--offsite-unlimited'
ANTENNA_FLAG = '--offsite-unlimited-antenna'
MAX_AGE = 30  # Match the live metering evidence TTL; include subsequent guards too.
MWAN = {'wan', 'clientwan', 'lifiwan'}
DEVICES = MWAN | {'loopback', 'lan', 'starwan'}
STATIONS = {'clientwan', 'lifiwan', 'starwan'}
POLICY = 'balanced'
RULE = 'default_rule_v4'
MEMBER = {'name': 'clientwan', 'percent': 100}
HEADER = '__OFFSITE_ROUTER__'
PROBE_ERROR = 'uplink inspection failed'
PAUSED_RETRY_ONLY = 'paused_retry_only'
# A second collector diagnostic line; it carries only the closed vocabulary below.
EVIDENCE_DETAIL_PREFIX = 'offsite: clientwan evidence: '


class ProbeReason(str, Enum):
    CLIENTWAN_DISCONNECTING = 'clientwan-disconnecting'
    CLIENTWAN_OFFLINE = 'clientwan-offline'
    POLICY_REJECTED = 'policy-rejected'
    LOCAL_ROUTE_FAILED = 'local-route-failed'
    ROUTER_SSH_TIMEOUT = 'router-ssh-timeout'
    ROUTER_SSH_FAILED = 'router-ssh-failed'
    REMOTE_QUERY_FAILED = 'remote-query-failed'


POLICY_CHECK_PREFIX = 'offsite: router policy check failed: '


class PolicyCheck(str, Enum):
    ROUTER_OUTPUT = 'router-output'
    SECTIONS = 'sections'
    DEFAULT_RULE = 'default-rule'
    LAST_RESORT = 'last-resort'
    RULE_SET = 'rule-set'
    IPV4_POLICY = 'ipv4-policy'
    IPV6_POLICY = 'ipv6-policy'
    TRACKERS = 'trackers'
    DEVICES = 'devices'
    INTERFACE_STATUS = 'interface-status'
    LIFIWAN_UP = 'lifiwan-up'
    STARWAN_UP = 'starwan-up'
    WAN_NOT_TRACKED_OFFLINE = 'wan-not-tracked-offline'
    RADIO_IDENTITY = 'radio-identity'


class Radio(str, Enum):
    """What the clientwan station rows showed, by field name only: never an SSID or MAC."""
    ASSOCIATED = 'associated'
    LINK_DOWN = 'link-down'  # netifd reports the interface down; there is no radio row
    ZERO_BSSID = 'zero-bssid'
    NO_SSID_CARRIER_DOWN = 'no-ssid-carrier-down'
    # No SSID while netifd's carrier is on or unreadable: identity not established.
    NO_SSID_CARRIER_UP = 'no-ssid-carrier-up'
    NO_SSID_CARRIER_UNKNOWN = 'no-ssid-carrier-unknown'
    # Rejected rows, named by the field that failed:
    BAD_ROWS = 'bad-rows'
    BAD_DEVICE = 'bad-device'
    BAD_JSON = 'bad-json'
    BAD_MODE = 'bad-mode'
    BAD_BSSID = 'bad-bssid'
    BAD_SSID = 'bad-ssid'


LINK_DOWN_RADIOS = frozenset({Radio.LINK_DOWN, Radio.ZERO_BSSID, Radio.NO_SSID_CARRIER_DOWN})
# A reassociating station can report no SSID while netifd's carrier is still (or
# already) on. With no SSID there is nothing to approve, so these refuse like the
# link-down shapes (clientwan-offline, retried only while a verified payload is
# paused) and never admit; an SSID that is present but not the pin stays final.
NO_IDENTITY_RADIOS = frozenset({Radio.NO_SSID_CARRIER_UP, Radio.NO_SSID_CARRIER_UNKNOWN})
OFFLINE_RADIOS = LINK_DOWN_RADIOS | NO_IDENTITY_RADIOS
_TRANSITIONAL = ('connecting', 'disconnecting')
TRACKER_STATES = ('online', 'offline', 'disabled', *_TRANSITIONAL)


def evidence_detail(link_up, tracker, radio):
    return f'link={"up" if link_up else "down"} tracker={tracker} radio={radio.value}'


def parse_evidence_detail(line):
    """Return a collector detail line unchanged only if it is built from the closed vocabulary."""
    match = re.fullmatch(re.escape(EVIDENCE_DETAIL_PREFIX) + r'link=(up|down) tracker=([a-z]+) radio=([a-z-]+)', line)
    require(match is not None and match[2] in TRACKER_STATES)
    Radio(match[3])
    return line


class ProbeRefused(ValueError):
    def __init__(self, reason: ProbeReason, check=None, *, paused_retry_only=False, detail=None):
        super().__init__(reason.value)
        self.reason = reason
        self.check = check
        self.paused_retry_only = paused_retry_only
        self.detail = detail


class RadioRejected(ValueError):
    def __init__(self, radio: Radio):
        super().__init__(radio.value)
        self.radio = radio


@contextmanager
def policy_check(check, describe=None):
    """describe(radio) names the clientwan evidence once it is parsed; radio is set only by RadioRejected."""
    try:
        yield
    except (ValueError, OverflowError, RecursionError) as exc:
        detail = describe(getattr(exc, 'radio', None)) if describe else None
        raise ProbeRefused(ProbeReason.POLICY_REJECTED, check, detail=detail) from None


# Capture each command separately under -e: a failed uci/ubus call must not
# turn into an empty rule list or an apparently disconnected standby.
ROUTER_QUERY = r'''
set -e
printf '%s\n' '__OFFSITE_ROUTER__'
/sbin/uci -q get mwan3.default_rule_v4.use_policy
/sbin/uci -q get mwan3.balanced.last_resort
config=$(/sbin/uci -q show mwan3)
printf '%s\n' "$config" | /bin/sed -n '/^mwan3\.[^.]*=rule$/p'
printf '%s\n' '__POLICIES__'
/usr/sbin/mwan3 policies
printf '%s\n' '__INTERFACES__'
/usr/sbin/mwan3 interfaces
printf '%s\n' '__DEVICES__'
/bin/ubus list 'network.interface.*'
printf '%s\n' '__STATES__'
for iface in wan lifiwan starwan clientwan; do
    state=$(/bin/ubus -S call network.interface.$iface status)
    printf '%s %s\n' "$iface" "$state"
done
# With no station there may be no device to query; the parser still requires
# explicit down evidence and never admits a report without a verified radio.
up=$(printf '%s' "$state" | /usr/bin/jsonfilter -e '@.up')
[ "$up" != false ] || exit 0
dev=$(printf '%s' "$state" | /usr/bin/jsonfilter -e '@.l3_device')
case "$dev" in ''|*[!a-zA-Z0-9_.:-]*) exit 1;; esac
printf 'RADIO %s ' "$dev"
/bin/ubus -S call iwinfo info "{\"device\":\"$dev\"}"
# netifd's carrier is the kernel's association state. Only a missing SSID reads it,
# so an unavailable device record prints null and never stops an admitted report.
printf 'DEVICE %s ' "$dev"
/bin/ubus -S call network.device status "{\"name\":\"$dev\"}" || printf 'null\n'
'''
_DURATION = r'[0-9]+h:[0-5][0-9]m:[0-5][0-9]s'
_INTERFACE = re.compile(
    rf"interface (\w+) is (online|offline|disabled|{'|'.join(_TRANSITIONAL)})"
    rf'(?: ({_DURATION}, uptime {_DURATION}))?'
    rf' and tracking is (active|paused)(?: \((online {_DURATION}, uptime {_DURATION}|[1-9]|[12][0-9]|3[01])\))?',
    re.ASCII)
_MEMBER = re.compile(r'(\w+) \((100|[0-9]{1,2})(?:\.([0-9]+))?%\)', re.ASCII)


def require(condition):
    if not condition:
        raise ValueError('Incomplete or ambiguous unlimited uplink evidence')


def unique_object(pairs):
    # The staging reader has its own duplicate-key check but is deliberately
    # outside the frozen offsite closure.
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def strict_json(text):
    require('�' not in text)
    return json.loads(text, object_pairs_hook=unique_object, parse_constant=lambda _: require(False))


def check_interfaces(lines):
    require(lines and lines[0] == 'Interface status:')
    states = {}
    for line in lines[1:]:
        match = _INTERFACE.fullmatch(line)
        if match is None:
            raise ValueError('Invalid offsite interface state')
        name, state, legacy_time, tracking, detail = match.groups()
        require(name not in states and not (detail and legacy_time))
        states[name] = state
        if name == 'clientwan':
            if state == 'online':
                require(tracking == 'active' and (legacy_time or (detail and detail.startswith('online '))))
            elif state in _TRANSITIONAL:
                require(tracking == 'active' and not legacy_time and (not detail or detail.isdecimal()))
            elif state == 'disabled':
                # mwan3track stops tracking when it writes disabled; router_evidence
                # also requires netifd's link down before treating it as evidence.
                require(tracking == 'paused' and not legacy_time and (not detail or detail.isdecimal()))
            else:
                require(state == 'offline' and (not detail or detail.isdecimal()))
        else:
            require(state in ('offline', 'disabled') and (not detail or detail.isdecimal()))
    require(states.keys() == MWAN)
    return states


def check_policies(lines, *, degraded_clientwan=False):
    # A truncated/malformed member must never disappear from the active policy.
    policies = {}
    current = None
    reduced = False
    for line in lines:
        if re.fullmatch(r'[A-Za-z0-9_]+:', line):
            current = line[:-1]
            require(current not in policies)
            policies[current] = []
            continue
        require(current is not None)
        rows = policies[current]
        if line in ('unreachable', 'blackhole', 'default'):
            require(not rows)
            rows.append(line)
            continue
        match = _MEMBER.fullmatch(line)
        if match is None:
            raise ValueError('Invalid offsite policy member')
        name, percent, fraction = match.groups()
        require(name in MWAN and name not in rows and all(row in MWAN for row in rows))
        if percent == '100':
            require(not fraction or not fraction.strip('0'))
        if current == POLICY and percent != '100':
            require(degraded_clientwan and name == MEMBER['name']
                    and (len(percent) == 1 or not percent.startswith('0')))
            reduced = True
        rows.append(name)
    require(all(rows or (degraded_clientwan and name == POLICY) for name, rows in policies.items()))
    return policies.get(POLICY), reduced


def interface_statuses(rows):
    require(len(rows) in (4, 6))
    statuses = {}
    for name, line in zip(('wan', 'lifiwan', 'starwan', 'clientwan'), rows):
        key, value = line.split(' ', 1)
        require(key == name)
        record = strict_json(value)
        require(isinstance(record, dict) and type(record.get('up')) is bool)
        statuses[name] = record
    return statuses


def station_row(row, prefix, link):
    name, device, value = row.split(' ', 2)
    require(name == prefix and device == link.get('l3_device'))
    require(re.fullmatch(r'[a-zA-Z0-9_.:-]{1,50}', device))
    return value


def station_carrier(record):
    """netifd's carrier for the station device, or None when its record is unavailable."""
    if isinstance(record, dict) and record.get('present') is True and type(record.get('carrier')) is bool:
        return record['carrier']
    return None


def clientwan_radio(rows, link, mac_address):
    """Return the verified SSID (or None) and the Radio shape; RadioRejected names a failed field."""
    if not link['up']:
        if len(rows) != 4:  # The query only omits the station rows after explicit link down.
            raise RadioRejected(Radio.BAD_ROWS)
        return None, Radio.LINK_DOWN
    field = Radio.BAD_ROWS
    try:
        require(len(rows) == 6)
        field = Radio.BAD_DEVICE
        radio_value = station_row(rows[4], 'RADIO', link)
        device_value = station_row(rows[5], 'DEVICE', link)
        field = Radio.BAD_JSON
        radio, carrier = strict_json(radio_value), station_carrier(strict_json(device_value))
        require(isinstance(radio, dict))
        field = Radio.BAD_MODE
        require(radio.get('mode') == 'Client')
        field = Radio.BAD_BSSID
        ssid, bssid = radio.get('ssid'), radio.get('bssid')
        require(isinstance(bssid, str) and mac_address.fullmatch(bssid)
                and bssid.lower() != 'ff:ff:ff:ff:ff:ff')
        if bssid == '00:00:00:00:00:00':
            # Older iwinfo: a disassociated station need not report an SSID.
            if 'ssid' not in radio or ssid == '':
                return ssid, Radio.ZERO_BSSID
            field = Radio.BAD_SSID
            require(isinstance(ssid, str) and 1 <= len(ssid.encode()) <= 32 and ssid.isprintable())
            return ssid, Radio.ZERO_BSSID
        if 'ssid' not in radio:
            # Current iwinfo reports the station's own address as its BSSID, so only
            # the SSID shows association: rpcd omits it when no BSS is associated.
            # A missing SSID is link-down evidence only with netifd's carrier off;
            # otherwise the identity is simply not established (NO_IDENTITY_RADIOS).
            if carrier is False:
                return None, Radio.NO_SSID_CARRIER_DOWN
            return None, Radio.NO_SSID_CARRIER_UNKNOWN if carrier is None else Radio.NO_SSID_CARRIER_UP
        field = Radio.BAD_SSID
        require(isinstance(ssid, str) and 1 <= len(ssid.encode()) <= 32 and ssid.isprintable())
        return ssid, Radio.ASSOCIATED
    except RadioRejected:
        raise
    except (ValueError, OverflowError, RecursionError):
        raise RadioRejected(field) from None


def router_evidence(output, mac_address):
    with policy_check(PolicyCheck.SECTIONS):
        require('�' not in output)
        lines = [line.strip(' \t') for line in output.split('\n') if line.strip(' \t')]
        markers = ('__POLICIES__', 'Current ipv4 policies:', 'Current ipv6 policies:',
                   '__INTERFACES__', '__DEVICES__', '__STATES__')
        require(all(lines.count(marker) == 1 for marker in markers))
        start, v4, v6, interfaces, devices, states = map(lines.index, markers)
        require(3 <= start and start + 1 == v4 < v6 < interfaces < devices < states)
        require(lines[0] == HEADER)
    with policy_check(PolicyCheck.DEFAULT_RULE):
        require(lines[1] == POLICY)
    with policy_check(PolicyCheck.LAST_RESORT):
        require(lines[2] == 'unreachable')
    with policy_check(PolicyCheck.RULE_SET):
        require(lines[3:start] == [f'mwan3.{RULE}=rule'])
    with policy_check(PolicyCheck.IPV6_POLICY):
        ipv6_members, _ = check_policies(lines[v6 + 1:interfaces])
        require(ipv6_members == ['unreachable'])
    with policy_check(PolicyCheck.TRACKERS):
        tracker = check_interfaces(lines[interfaces + 1:devices])
    with policy_check(PolicyCheck.DEVICES):
        require(sorted(lines[devices + 1:states]) == sorted('network.interface.' + name for name in DEVICES))
    rows = lines[states + 1:]
    with policy_check(PolicyCheck.INTERFACE_STATUS):
        statuses = interface_statuses(rows)
    with policy_check(PolicyCheck.LIFIWAN_UP):
        require(not statuses['lifiwan']['up'])
    with policy_check(PolicyCheck.STARWAN_UP):
        require(not statuses['starwan']['up'])
    wan_up, wan_state = statuses['wan']['up'], tracker['wan']
    # A disabled tracker says nothing about an up WAN. Only an explicit
    # offline result plus the antenna's own AP evidence can disqualify it.
    with policy_check(PolicyCheck.WAN_NOT_TRACKED_OFFLINE):
        require(not wan_up or wan_state == 'offline')
    link_up, clientwan_state = statuses['clientwan']['up'], tracker['clientwan']

    def describe(radio):
        return None if radio is None else evidence_detail(link_up, clientwan_state, radio)

    with policy_check(PolicyCheck.RADIO_IDENTITY, describe):
        ssid, radio = clientwan_radio(rows, statuses['clientwan'], mac_address)
    with policy_check(PolicyCheck.TRACKERS, lambda _: describe(radio)):
        # mwan3track writes disabled after an ifdown, or when it finds the interface
        # down at start; with the link still up that state is not evidence of either.
        require(clientwan_state != 'disabled' or not link_up)
    offline = radio in OFFLINE_RADIOS or clientwan_state in ('offline', 'disabled')
    transitional = clientwan_state in _TRANSITIONAL
    degraded = offline or transitional
    with policy_check(PolicyCheck.IPV4_POLICY, lambda _: describe(radio)):
        # The named policy can temporarily hold no route (empty or unreachable),
        # or only a reduced clientwan share. A missing policy or any alternate
        # member, even at zero share, isn't evidence of this transient shape.
        members, reduced = check_policies(lines[v4 + 1:v6], degraded_clientwan=degraded)
        require(members == [MEMBER['name']] or (degraded and members in ([], ['unreachable'])))
    if offline:
        raise ProbeRefused(ProbeReason.CLIENTWAN_OFFLINE, detail=describe(radio))
    if transitional:
        # Only the original transition shapes can get the immediate idle retry.
        legacy = (members == [MEMBER['name']] and not reduced
                  or clientwan_state == 'connecting' and members == ['unreachable'])
        raise ProbeRefused(ProbeReason.CLIENTWAN_DISCONNECTING, paused_retry_only=not legacy,
                           detail=describe(radio))
    return {'router': {'reachable': True, 'default_policy': POLICY, 'route_members': [MEMBER.copy()]},
            'wireless_uplinks': {'clientwan': {'up': True, 'ssid_verified': ssid},
                                 'lifiwan': {'up': False}, 'starwan': {'up': False}},
            'rule_names': [RULE], 'offsite': {'wan_up': wan_up, 'wan_state': wan_state}}


def antenna_evidence(output):
    # An ESSID is arbitrary text: only the driver's own AP field is evidence.
    require('�' not in output and len(re.findall(r'(?m)^ath0\s', output)) == 1)
    require(output.count('Access Point:') == 1)
    require(re.search(r'(?m)^[ \t]+(?:Mode:Managed[ \t]+(?:Frequency:[0-9.]+ GHz[ \t]+)?)?'
                      r'Access Point:[ \t]+(?:Not-Associated|00:00:00:00:00:00)[ \t]*$', output))
    return {'unassociated': True}


def check_evidence(evidence, pin):
    require(isinstance(evidence, dict) and evidence.get('ipv6_defaults') == [] and evidence.get('ubnt') == {})
    require(evidence.get('rule_names') == [RULE])
    router = evidence['router']
    require(router['reachable'] is True and router['default_policy'] == POLICY
            and router['route_members'] == [MEMBER])
    stations = evidence['wireless_uplinks']
    require(stations.keys() == STATIONS and stations['clientwan']['up'] is True
            and stations['clientwan']['ssid_verified'] == pin and stations['lifiwan']['up'] is False
            and stations['starwan']['up'] is False)
    extra = evidence['offsite']
    require(type(extra['wan_up']) is bool and extra['wan_state'] in ('offline', 'disabled'))
    require(not extra['wan_up'] or extra['wan_state'] == 'offline')
    return extra['wan_up']


def check_policy(status, pin, evidence):
    # Ignore the cached host verdict, including its list of current permissions.
    # Admission is fresh; this additional check rejects even unused overrides.
    config, policy = status['config'], status['policy']
    for row in (config, policy):
        require(type(row['schema']) is int and row['schema'] == 1)
    metered = config['metered_ssids']
    require(isinstance(metered, list) and all(isinstance(name, str) and name.isprintable()
            and 1 <= len(name.encode()) <= 32 for name in metered))
    require(len(set(metered)) == len(metered) and pin not in metered)
    require(policy['mode']['value'] == 'auto')
    approvals, exempt = policy['approvals'], policy['exempt']
    require(isinstance(approvals, dict) and isinstance(exempt, list) and all(isinstance(key, str) for key in exempt))
    require(REMOTE_CONSUMER not in approvals and REMOTE_CONSUMER not in exempt)
    route = evidence['local_route']
    require(route['dev'] in ('eth0', 'wlan0') and route['gateway'] == config['home_network']['gateway'])
    require(isinstance(route['gateway'], str) and isinstance(route['prefsrc'], str))
    ipaddress.IPv4Address(route['gateway'])
    require(ipaddress.IPv4Address(route['prefsrc']).is_private)


def check_fresh(evidence, started):
    at = evidence['checked_at']
    require(type(at) in (int, float) and math.isfinite(at) and 0 <= time.time() - at <= MAX_AGE)
    require(0 <= time.monotonic() - started <= MAX_AGE)


def check_peer_ips(status):
    # The legacy status predicate accepts strings via substring membership.
    # Never carry that compatibility behavior into an unattended transfer.
    for peer in status['Peer'].values():
        addresses = peer['TailscaleIPs']
        require(isinstance(addresses, list) and len(addresses) == len(set(addresses)))
        for address in addresses:
            require(isinstance(address, str))
            ipaddress.ip_address(address)
