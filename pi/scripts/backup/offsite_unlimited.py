"""Positive evidence for every usable offsite uplink, including paid upload windows.

The dashboard parsers deliberately tolerate partial reports. Here a skipped row
could be a second uplink. Parse the complete reports inside the frozen collector;
return just the evidence needed by the worker and the live metering CLI.
"""
from contextlib import contextmanager
from enum import Enum
from fractions import Fraction
import ipaddress
import json
import math
import re
import time

from offsite_config import REMOTE_CONSUMER

RESTORE_FLAG = '--offsite-restore'
ROUTER_FLAG = '--offsite-unlimited'
WINDOW_ROUTER_FLAG = '--offsite-upload-window'
ANTENNA_FLAG = '--offsite-unlimited-antenna'
ANTENNA_MEMBER_FLAG = '--offsite-unlimited-antenna-member'
MAX_AGE = 30  # Match the live metering evidence TTL; include subsequent guards too.
MWAN = {'wan', 'clientwan', 'lifiwan'}
DEVICES = MWAN | {'loopback', 'lan', 'starwan'}
STATION_ORDER = ('lifiwan', 'clientwan')
STATIONS = {*STATION_ORDER, 'starwan'}
POLICY = 'balanced'
RULE = 'default_rule_v4'
HEADER = '__OFFSITE_ROUTER__'
PROBE_ERROR = 'uplink inspection failed'
PAUSED_RETRY_ONLY = 'paused_retry_only'
# A second collector diagnostic line; it carries only the closed vocabulary below.
EVIDENCE_PREFIXES = {name: f'offsite: {name} evidence: ' for name in (*STATION_ORDER, 'wan')}
EVIDENCE_DETAIL_PREFIX = EVIDENCE_PREFIXES['clientwan']


class ProbeReason(str, Enum):
    CLIENTWAN_DISCONNECTING = 'clientwan-disconnecting'
    CLIENTWAN_OFFLINE = 'clientwan-offline'
    UPLINK_OFFLINE = 'uplink-offline'
    METERED_UPLINK = 'metered-uplink'
    POLICY_REJECTED = 'policy-rejected'
    LOCAL_ROUTE_FAILED = 'local-route-failed'
    ROUTER_SSH_TIMEOUT = 'router-ssh-timeout'
    ROUTER_SSH_FAILED = 'router-ssh-failed'
    REMOTE_QUERY_FAILED = 'remote-query-failed'
    ANTENNA_SSH_TIMEOUT = 'antenna-ssh-timeout'
    ANTENNA_SSH_FAILED = 'antenna-ssh-failed'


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
    STARWAN_MEMBER = 'starwan-member'
    WAN_NOT_TRACKED_OFFLINE = 'wan-not-tracked-offline'
    RADIO_IDENTITY = 'radio-identity'


class Radio(str, Enum):
    """What the radio rows showed, by field name only: never an SSID or MAC."""
    ASSOCIATED = 'associated'
    LINK_DOWN = 'link-down'  # netifd reports the interface down; there is no radio row
    ZERO_BSSID = 'zero-bssid'
    UNASSOCIATED = 'unassociated'  # selected antenna explicitly reports no associated AP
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
# paused) and never admit.
NO_IDENTITY_RADIOS = frozenset({Radio.NO_SSID_CARRIER_UP, Radio.NO_SSID_CARRIER_UNKNOWN})
OFFLINE_RADIOS = LINK_DOWN_RADIOS | NO_IDENTITY_RADIOS
_TRANSITIONAL = ('connecting', 'disconnecting')
TRACKER_STATES = ('online', 'offline', 'disabled', *_TRANSITIONAL)


def evidence_detail(link_up, tracker, radio):
    return f'link={"up" if link_up else "down"} tracker={tracker} radio={radio.value}'


def parse_evidence_detail(line):
    """Return a collector detail line unchanged only if it is built from the closed vocabulary."""
    prefix = next((prefix for prefix in EVIDENCE_PREFIXES.values() if line.startswith(prefix)), None)
    require(prefix is not None)
    match = re.fullmatch(r'link=(up|down) tracker=([a-z]+) radio=([a-z-]+)', line[len(prefix):])
    require(match is not None and match[2] in TRACKER_STATES)
    Radio(match[3])
    return line


def describe_radio(name, up, tracker, radio):
    return EVIDENCE_PREFIXES[name] + evidence_detail(up, tracker, radio)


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
    """describe(radio) names the interface evidence once it is parsed; radio is set only by RadioRejected."""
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
    case "$iface" in
        lifiwan) lifi_state=$state;;
        clientwan) client_state=$state;;
    esac
done
for state in "$lifi_state" "$client_state"; do
    up=$(printf '%s' "$state" | /usr/bin/jsonfilter -e '@.up')
    [ "$up" != false ] || continue
    dev=$(printf '%s' "$state" | /usr/bin/jsonfilter -e '@.l3_device')
    case "$dev" in ''|*[!a-zA-Z0-9_.:-]*) exit 1;; esac
    printf 'RADIO %s ' "$dev"
    /bin/ubus -S call iwinfo info "{\"device\":\"$dev\"}"
    # Only a missing SSID reads carrier; an unavailable device record is null.
    printf 'DEVICE %s ' "$dev"
    /bin/ubus -S call network.device status "{\"name\":\"$dev\"}" || printf 'null\n'
done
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
        if state == 'online':
            require(tracking == 'active' and (legacy_time or (detail and detail.startswith('online '))))
        elif state in _TRANSITIONAL:
            require(tracking == 'active' and not legacy_time and (not detail or detail.isdecimal()))
        elif state == 'disabled' and name == 'clientwan':
            # An up station with a disabled tracker is not valid selected evidence.
            require(tracking == 'paused' and not legacy_time and (not detail or detail.isdecimal()))
        else:
            require(state in ('offline', 'disabled') and (not detail or detail.isdecimal()))
    require(states.keys() == MWAN)
    return states


def check_policies(lines, *, ipv4=False, degraded_clientwan=False):
    # Require the complete policy: a skipped or zero-share row could hide an uplink.
    policies = {}
    current = None
    for line in lines:
        if re.fullmatch(r'[A-Za-z0-9_]+:', line):
            current = line[:-1]
            require(current not in policies)
            policies[current] = {}
            continue
        require(current is not None)
        rows = policies[current]
        if line in ('unreachable', 'blackhole', 'default'):
            require(not rows)
            policies[current] = line
            continue
        match = _MEMBER.fullmatch(line)
        require(match is not None and isinstance(rows, dict))
        name, percent, fraction = match.groups()
        allowed = MWAN | {'starwan'} if ipv4 and current == POLICY else MWAN
        require(name in allowed and name not in rows)
        share = Fraction(percent + ('.' + fraction if fraction else ''))
        require(share <= 100)
        if ipv4 and current == POLICY:
            require(not (len(percent) > 1 and percent.startswith('0')) and share > 0 and float(share) > 0)
        rows[name] = share
    require(all(rows or (degraded_clientwan and name == POLICY) for name, rows in policies.items()))
    members = policies.get(POLICY)
    if not ipv4:
        require(members == 'unreachable')
        return None
    if members == 'unreachable' or members == {}:
        require(degraded_clientwan)
        return [], members == 'unreachable'
    require(isinstance(members, dict))
    total = sum(members.values())
    require(total == 100 or (degraded_clientwan and members.keys() == {'clientwan'}))
    return [{'name': name, 'percent': int(share) if share.denominator == 1 else float(share)}
            for name, share in members.items()], False


def interface_statuses(rows):
    require(len(rows) in (4, 6, 8))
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


def printable_ssid(ssid):
    return isinstance(ssid, str) and 1 <= len(ssid.encode()) <= 32 and ssid.isprintable()


def station_radio(rows, link, mac_address):
    """Return the verified SSID (or None) and the Radio shape; RadioRejected names a failed field."""
    if not link['up']:
        return None, Radio.LINK_DOWN
    field = Radio.BAD_ROWS
    try:
        require(len(rows) == 2)
        field = Radio.BAD_DEVICE
        radio_value = station_row(rows[0], 'RADIO', link)
        device_value = station_row(rows[1], 'DEVICE', link)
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
            require(printable_ssid(ssid))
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
        require(printable_ssid(ssid))
        return ssid, Radio.ASSOCIATED
    except RadioRejected:
        raise
    except (ValueError, OverflowError, RecursionError):
        raise RadioRejected(field) from None


def check_wan_role(up, tracker, members, *, allow_online_wan):
    # An online standby is only a candidate: the worker must still prove the
    # paid antenna identity. Never trust a degraded/partial route for this.
    if not up or any(row['name'] == 'wan' for row in members) or tracker == 'offline':
        return
    with policy_check(PolicyCheck.WAN_NOT_TRACKED_OFFLINE):
        require(allow_online_wan and tracker == 'online' and
                math.isclose(math.fsum(row['percent'] for row in members), 100, rel_tol=0, abs_tol=1e-12))


def router_evidence(output, mac_address, *, allow_online_wan=False):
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
        check_policies(lines[v6 + 1:interfaces])
    with policy_check(PolicyCheck.TRACKERS):
        trackers = check_interfaces(lines[interfaces + 1:devices])
    with policy_check(PolicyCheck.DEVICES):
        require(sorted(lines[devices + 1:states]) == sorted('network.interface.' + name for name in DEVICES))
    rows = lines[states + 1:]
    with policy_check(PolicyCheck.INTERFACE_STATUS):
        statuses = interface_statuses(rows)
    stations, radios = wireless_evidence(rows[4:], statuses, trackers, mac_address)
    client = stations['clientwan']
    client_radio = radios['clientwan']
    degraded = client_radio in OFFLINE_RADIOS or trackers['clientwan'] != 'online'
    detail = describe_radio('clientwan', client['up'], trackers['clientwan'], client_radio)
    with policy_check(PolicyCheck.IPV4_POLICY, lambda _: detail):
        members, unreachable = check_policies(lines[v4 + 1:v6], ipv4=True, degraded_clientwan=degraded)
    names = {row['name'] for row in members}
    for name in STATION_ORDER:
        if name in names or (not names and name == 'clientwan'):
            with policy_check(PolicyCheck.TRACKERS, lambda _: describe_radio(
                    name, stations[name]['up'], trackers[name], radios[name])):
                require(trackers[name] != 'disabled' or not stations[name]['up'])
    wan_up, wan_state = statuses['wan']['up'], trackers['wan']
    check_wan_role(wan_up, wan_state, members, allow_online_wan=allow_online_wan)
    return {'router': {'reachable': True, 'default_policy': POLICY, 'route_members': members},
            'wireless_uplinks': stations, 'rule_names': [RULE],
            'offsite': {'wan_up': wan_up, 'trackers': trackers, 'unreachable': unreachable,
                        'radios': {name: radio.value for name, radio in radios.items()}}}


def wireless_evidence(rows, statuses, trackers, mac_address):
    stations, radios, devices = {'starwan': {'up': statuses['starwan']['up']}}, {}, set()
    for name in STATION_ORDER:
        link = statuses[name]
        up = link['up']
        describe = lambda radio: describe_radio(name, up, trackers[name], radio) if radio else None
        with policy_check(PolicyCheck.RADIO_IDENTITY, describe):
            ssid, radio = station_radio(rows[:2], link, mac_address)
            if up:
                device = link['l3_device']
                require(device not in devices)
                devices.add(device)
                rows = rows[2:]
        radios[name] = radio
        stations[name] = {'up': up, 'ssid_verified': ssid if radio == Radio.ASSOCIATED else None}
    if rows:
        name = STATION_ORDER[-1]
        with policy_check(PolicyCheck.RADIO_IDENTITY, lambda _: describe_radio(
                name, statuses[name]['up'], trackers[name], Radio.BAD_ROWS)):
            require(False)
    return stations, radios


ANTENNA_TARGET = '__OFFSITE_ANTENNA_TARGET__'
ANTENNA_END = '__OFFSITE_ANTENNA_END__'
# Unlike the dashboard probe, retain every configured target and fail if either read fails.
ANTENNA_MEMBER_QUERY = r'''set -e
/sbin/iwconfig ath0
printf '%s\n' '__OFFSITE_ANTENNA_TARGET__'
/usr/bin/awk '/^wpasupplicant\.profile\.1\.network\.1\.ssid=/{print substr($0, index($0, "=") + 1)}' /tmp/system.cfg
printf '%s\n' '__OFFSITE_ANTENNA_END__'
'''
_ATH0 = re.compile(r'^ath0[ \t]+[^\r\n]*?ESSID:"([^"\r\n]*)"[ \t]*$', re.MULTILINE)
_ATH0_AP = re.compile(r'^[ \t]+(?:Mode:Managed[ \t]+(?:Frequency:[0-9.]+ GHz[ \t]+)?)?'
                      r'Access Point:[ \t]+([^ \t\r\n]+)[ \t]*$', re.MULTILINE)
_UNASSOCIATED = {'Not-Associated', '00:00:00:00:00:00'}


def antenna_ap(output):
    # An ESSID is arbitrary text: only the driver's own AP field is evidence.
    require('�' not in output and len(re.findall(r'(?m)^ath0[ \t]', output)) == 1)
    require(len(re.findall('Access Point:', output, re.IGNORECASE)) == 1)
    ap = _ATH0_AP.search(output)
    require(ap is not None)
    return ap[1]


def antenna_driver_ssid(driver):
    require(len(re.findall('ESSID:', driver, re.IGNORECASE)) == 1)
    essid = _ATH0.search(driver)
    require(essid is not None and printable_ssid(essid[1]) and essid[1] != 'off/any')
    return essid[1]


def antenna_evidence(output, mac_address, *, selected=False):
    if not selected:
        ap = antenna_ap(output)
        if ap in _UNASSOCIATED:
            return {'unassociated': True}
        require(mac_address.fullmatch(ap) and ap.lower() != 'ff:ff:ff:ff:ff:ff')
        # This association can never admit standby WAN; the driver can only name a known denial.
        return {'ssid_observed': antenna_driver_ssid(output)}
    driver, separator, target = output.partition(f'\n{ANTENNA_TARGET}\n')
    target_lines = target.split('\n')
    require(separator and len(target_lines) == 3 and target_lines[1:] == [ANTENNA_END, ''])
    ssid = target_lines[0]
    require(printable_ssid(ssid) and ssid == antenna_driver_ssid(driver))
    ap = antenna_ap(driver)
    essid_end = _ATH0.search(driver).end()
    ap_start = _ATH0_AP.search(driver).start()
    require(essid_end < ap_start and all(not line or line.startswith((' ', '\t'))
                                       for line in driver[essid_end:ap_start].split('\n')))
    connected = ap not in _UNASSOCIATED
    require(not connected or (mac_address.fullmatch(ap) and ap.lower() != 'ff:ff:ff:ff:ff:ff'))
    return {'reachable': True, 'connected': connected, 'ssid_configured': ssid,
            'ssid_verified': ssid if connected else None}


def check_selected_antenna(antenna):
    require(antenna.keys() == {'reachable', 'connected', 'ssid_verified', 'ssid_configured'})
    require(antenna['reachable'] is True and type(antenna['connected']) is bool)
    ssid = antenna['ssid_configured']
    require(printable_ssid(ssid) and antenna['ssid_verified'] == (ssid if antenna['connected'] else None))


def check_standby_antenna(antenna):
    require((antenna.keys() == {'unassociated'} and antenna['unassociated'] is True)
            or (antenna.keys() == {'ssid_observed'} and printable_ssid(antenna['ssid_observed'])))


def check_evidence(evidence, *, allow_online_wan=False):
    require(isinstance(evidence, dict) and evidence.get('ipv6_defaults') == [] and evidence.get('ubnt') == {})
    require(evidence.get('rule_names') == [RULE])
    router = evidence['router']
    require(router['reachable'] is True and router['default_policy'] == POLICY)
    members = router['route_members']
    require(isinstance(members, list))
    names = {row['name'] for row in members}
    require(len(members) == len(names) and names <= MWAN | {'starwan'})
    require(all(type(row['percent']) in (int, float) and 0 < row['percent'] <= 100 for row in members))
    extra = evidence['offsite']
    trackers, radios = extra['trackers'], extra['radios']
    require(trackers.keys() == MWAN and all(state in TRACKER_STATES for state in trackers.values()))
    require(radios.keys() == set(STATION_ORDER))
    stations = evidence['wireless_uplinks']
    require(stations.keys() == STATIONS and all(type(row['up']) is bool for row in stations.values()))
    for name in STATION_ORDER:
        radio, station = Radio(radios[name]), stations[name]
        require(station['up'] == (radio != Radio.LINK_DOWN))
        require(printable_ssid(station['ssid_verified']) if radio == Radio.ASSOCIATED
                else radio in OFFLINE_RADIOS and station['ssid_verified'] is None)
    client_degraded = trackers['clientwan'] != 'online' or Radio(radios['clientwan']) in OFFLINE_RADIOS
    total = math.fsum(row['percent'] for row in members)
    require(math.isclose(total, 100, rel_tol=0, abs_tol=1e-12)
            or (0 <= total < 100 and client_degraded and names <= {'clientwan'}))
    require(type(extra['unreachable']) is bool and not (extra['unreachable'] and names))
    require(type(extra['wan_up']) is bool)
    check_wan_role(extra['wan_up'], trackers['wan'], members, allow_online_wan=allow_online_wan)
    return names


def reject_starwan(evidence, names):
    starwan_up = evidence['wireless_uplinks']['starwan']['up']
    if starwan_up or 'starwan' in names:
        check = PolicyCheck.STARWAN_UP if starwan_up else PolicyCheck.STARWAN_MEMBER
        raise ProbeRefused(ProbeReason.METERED_UPLINK, check)


def online_standby(evidence, names):
    extra = evidence['offsite']
    return extra['wan_up'] and 'wan' not in names and extra['trackers']['wan'] == 'online'


def standby_refusal(radio=None):
    detail = describe_radio('wan', True, 'online', radio) if radio else None
    return ProbeRefused(ProbeReason.POLICY_REJECTED, PolicyCheck.WAN_NOT_TRACKED_OFFLINE, detail=detail)


def paid_starlink(evidence, metered):
    """Only the antenna can qualify on standby, with full driver/target proof."""
    # Reuse the frozen collector's identity check without adding another import root.
    from icloud_uplink import connectivity_status
    selected = {row['name'] for row in evidence['router']['route_members']}
    identities = {name: evidence['wireless_uplinks'][name]['ssid_verified'] for name in STATION_ORDER}
    identities['wan'] = evidence['ubnt'].get('ssid_verified')
    eligible = selected | ({'wan'} if online_standby(evidence, selected) else set())
    return frozenset(name for name, ssid in identities.items()
                     if name in eligible and ssid in metered and connectivity_status.is_starlink_ssid(ssid))


def reject_metered(evidence, metered, standby, *, paid=frozenset()):
    """Check all known identities before treating a refused pass as an outage."""
    stations, extra, ubnt = evidence['wireless_uplinks'], evidence['offsite'], evidence['ubnt']
    trackers = extra['trackers']
    for name in STATION_ORDER:
        station = stations[name]
        if station['ssid_verified'] in metered and name not in paid:
            detail = describe_radio(name, station['up'], trackers[name], Radio.ASSOCIATED)
            raise ProbeRefused(ProbeReason.METERED_UPLINK, detail=detail)
    if (ubnt.get('ssid_verified') in metered and 'wan' not in paid) or standby.get('ssid_observed') in metered:
        detail = describe_radio('wan', extra['wan_up'], trackers['wan'], Radio.ASSOCIATED)
        raise ProbeRefused(ProbeReason.METERED_UPLINK, detail=detail)


def check_station_links(evidence, names):
    stations, extra = evidence['wireless_uplinks'], evidence['offsite']
    trackers = extra['trackers']
    if not names:
        station_outage('clientwan', stations['clientwan'], trackers['clientwan'],
                       Radio(extra['radios']['clientwan']), evidence['router']['route_members'], extra['unreachable'])
    for name in STATION_ORDER:
        station, radio = stations[name], Radio(extra['radios'][name])
        if name in names or station['up']:
            if radio != Radio.ASSOCIATED or (name in names and trackers[name] != 'online'):
                station_outage(name, station, trackers[name], radio, evidence['router']['route_members'])


def check_links(evidence, names, standby, *, paid=frozenset()):
    if online_standby(evidence, names):
        if 'wan' not in paid or evidence['ubnt'].get('connected') is not True:
            radio = Radio.ASSOCIATED if evidence['ubnt'].get('connected') else Radio.UNASSOCIATED
            raise standby_refusal(radio)
    if standby and standby.get('unassociated') is not True:
        return False  # An up, associated, non-member WAN is never eligible.
    check_station_links(evidence, names)
    extra, ubnt = evidence['offsite'], evidence['ubnt']
    trackers = extra['trackers']
    if 'wan' in names and (not extra['wan_up'] or trackers['wan'] != 'online' or not ubnt['connected']):
        radio = (Radio.LINK_DOWN if not extra['wan_up'] else
                 Radio.ASSOCIATED if ubnt['connected'] else Radio.UNASSOCIATED)
        detail = describe_radio('wan', extra['wan_up'], trackers['wan'], radio)
        raise ProbeRefused(ProbeReason.UPLINK_OFFLINE, detail=detail)
    return True


def station_outage(name, station, tracker, radio, members, unreachable=False):
    detail = describe_radio(name, station['up'], tracker, radio)
    if name != 'clientwan':
        raise ProbeRefused(ProbeReason.UPLINK_OFFLINE, detail=detail)
    if tracker in _TRANSITIONAL and radio not in OFFLINE_RADIOS:
        # Keep the legacy immediate retry as narrow as before.
        legacy = members == [{'name': 'clientwan', 'percent': 100}] or tracker == 'connecting' and unreachable
        raise ProbeRefused(ProbeReason.CLIENTWAN_DISCONNECTING, paused_retry_only=not legacy, detail=detail)
    raise ProbeRefused(ProbeReason.CLIENTWAN_OFFLINE, detail=detail)


def check_policy(status, evidence):
    # Ignore the cached host verdict, including its list of current permissions.
    # Admission is fresh; this additional check rejects even unused overrides.
    config, policy = status['config'], status['policy']
    for row in (config, policy):
        require(type(row['schema']) is int and row['schema'] == 1)
    metered = config['metered_ssids']
    require(isinstance(metered, list) and all(printable_ssid(name) for name in metered))
    require(len(set(metered)) == len(metered))
    require(policy['mode']['value'] == 'auto')
    approvals, exempt = policy['approvals'], policy['exempt']
    require(isinstance(approvals, dict) and isinstance(exempt, list) and all(isinstance(key, str) for key in exempt))
    require(REMOTE_CONSUMER not in approvals and REMOTE_CONSUMER not in exempt)
    route = evidence['local_route']
    require(route['dev'] in ('eth0', 'wlan0') and route['gateway'] == config['home_network']['gateway'])
    require(isinstance(route['gateway'], str) and isinstance(route['prefsrc'], str))
    ipaddress.IPv4Address(route['gateway'])
    require(ipaddress.IPv4Address(route['prefsrc']).is_private)
    return frozenset(metered)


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
