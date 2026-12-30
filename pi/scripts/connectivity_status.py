#!/usr/bin/env python3
"""Report van network uplink, UBNT radio, or OpenWrt client state as JSON.

This collector is intentionally cheap: it combines mwan3 routing state with
cached router-side HTTPS probes, pings the UBNT once to distinguish an unplugged cable,
and reads the UBNT's current association data without running a wireless scan.
The optional ``--clients`` mode performs one bounded, read-only router query for
the dashboard's OpenWrt sheet; it is not part of the recurring uplink poll.
"""

# codeshape: allow-size one flat file on purpose: icloud_uplink.py imports it and
# the backup deployers stage and hash only this file (deploy_icloud_backup.sh,
# deploy_time_machine_icloud.sh, time_machine_deploy_checks.SUPPORT_SOURCES), so
# a sibling module would need a coordinated change to all three.

import ipaddress
import json
import os
import re
import shlex
import subprocess
import sys
import time


ROUTER_TARGET = os.environ.get("CONNECTIVITY_ROUTER_TARGET", "root@OpenWrt")
UBNT_TARGET = os.environ.get("CONNECTIVITY_UBNT_TARGET", "ubnt@192.168.8.20")
UBNT_HOST = os.environ.get("CONNECTIVITY_UBNT_HOST", UBNT_TARGET.rsplit("@", 1)[-1])
UBNT_IDENTITY = os.path.expanduser(
    os.environ.get("CONNECTIVITY_UBNT_IDENTITY", "~/.ssh/id_rsa")
)
SSH = os.environ.get("CONNECTIVITY_SSH", "/usr/bin/ssh")
PING = os.environ.get("CONNECTIVITY_PING", "/usr/bin/ping")
# The van's own Starlink router broadcasts this SSID. It is the only test for
# "this uplink is Starlink"; other networks named Starlink are someone else's.
STARLINK_SSID = "denlink"

MWAN_PRIORITY = ("clientwan", "lifiwan", "wan")
ROUTER_RADIOS = ("radio0", "radio1")
# Per-radio AP state for the same ssh call as the mwan command. Every command
# is guarded and bounded (ubus -t, timeout) so a stalled hostapd cannot eat the
# ssh deadline: the loop stops starting AP queries RADIO_SECTION_BUDGET_SECS
# after the section began, and a call lasts at most RADIO_CALL_SECS, so the
# section takes at most budget + 2 * call = 5 s. An AP whose iw call was
# skipped or failed carries no success marker and the parser calls it unknown.
# The END marker tells a complete section from a truncated one. `iw dev info`
# shows an `ssid` line only while the AP really beacons (hostapd can say
# ENABLED with the beacon stuck), and stations are left out by config.mode.
RADIO_CALL_SECS = 1
RADIO_SECTION_BUDGET_SECS = 3
MWAN_END_MARKER = "__VAN_DASH_MWAN_END__"
ROUTER_RADIO_STATUS_SCRIPT = (
    f"printf '{MWAN_END_MARKER}\\n'; "
    "printf '__VAN_DASH_RADIOS_BEGIN__\\n'; "
    f"deadline=$(( $(/bin/date +%s) + {RADIO_SECTION_BUDGET_SECS} )); "
    f"ws=$(/bin/ubus -t {RADIO_CALL_SECS} -S call network.wireless status 2>/dev/null || true); "
    f"for radio in {' '.join(ROUTER_RADIOS)}; do "
    "band=$(/sbin/uci -q get wireless.$radio.band 2>/dev/null || true); "
    '[ -n "$band" ] || continue; '
    "printf '__VAN_DASH_RADIO__=%s|%s|%s\\n' \"$radio\" \"$band\" "
    '"$(printf \'%s\\n\' "$ws" | /usr/bin/jsonfilter -e "@.$radio.up" 2>/dev/null)"; '
    "for ifname in $(printf '%s\\n' \"$ws\" | /usr/bin/jsonfilter "
    "-e \"@.$radio.interfaces[@.config.mode='ap'].ifname\" 2>/dev/null); do "
    "printf '__VAN_DASH_AP__=%s\\n' \"$ifname\"; "
    '[ "$(/bin/date +%s)" -lt "$deadline" ] || continue; '
    f'/usr/bin/timeout {RADIO_CALL_SECS} /usr/sbin/iw dev "$ifname" info 2>/dev/null; '
    "printf '__VAN_DASH_IW_RC__=%s\\n' $?; "
    "printf 'OBJECT hostapd.%s\\n' \"$ifname\"; "
    f'/bin/ubus -t {RADIO_CALL_SECS} -S call "hostapd.$ifname" get_clients 2>/dev/null || true; '
    "done; done; "
    "printf '__VAN_DASH_RADIOS_END__\\n'; "
)
MWAN_STATUS_COMMAND = (
    "printf '__VAN_DASH_DEFAULT_POLICY__='; "
    "/sbin/uci -q get mwan3.default_rule_v4.use_policy; "
    "/usr/sbin/mwan3 interfaces; "
    "/usr/sbin/mwan3 policies; "
    "printf '__VAN_DASH_ROUTER_TIME__='; /bin/date +%s; "
    f"for iface in {' '.join(MWAN_PRIORITY)}; do "
    "if [ -r /tmp/uplink-https/$iface ]; then "
    "printf '__VAN_DASH_HTTPS__='; /bin/cat /tmp/uplink-https/$iface; fi; "
    # Raw byte counters only; the dashboard turns consecutive samples into rates.
    "printf '__VAN_DASH_WAN_STATUS__=%s=' $iface; "
    "/bin/ubus -S call network.interface.$iface status 2>/dev/null || echo; done; "
    "printf '__VAN_DASH_UPTIME__='; /bin/cat /proc/uptime; "
    # LAN bridge members, for traffic switched between van devices.
    "printf '__VAN_DASH_BRIDGE_PORTS__=%s\\n' \"$(echo /sys/class/net/br-lan/brif/*)\"; "
    "/bin/sed 's/^/__VAN_DASH_NETDEV__=/' /proc/net/dev; "
    f"{ROUTER_RADIO_STATUS_SCRIPT}true"
)
WAN_STATUS_LINE = re.compile(
    rf"^__VAN_DASH_WAN_STATUS__=({'|'.join(MWAN_PRIORITY)})=(.*)$", re.MULTILINE
)
ROUTER_UPTIME_LINE = re.compile(
    r"^__VAN_DASH_UPTIME__=(\d+(?:\.\d+)?)(?:\s|$)", re.MULTILINE
)
BRIDGE_PORTS_LINE = re.compile(r"^__VAN_DASH_BRIDGE_PORTS__=(.*)$", re.MULTILINE)
LAN_BRIDGE = "br-lan"
NETDEV_LINE = re.compile(r"^__VAN_DASH_NETDEV__=\s*([^:\s]+):(.*)$", re.MULTILINE)
ROUTER_CLIENTS_COMMAND = rf"""
printf '__VAN_DASH_LEASES__\n'
/bin/cat /tmp/dhcp.leases 2>/dev/null || true
printf '__VAN_DASH_NEIGHBORS__\n'
/sbin/ip neigh show dev br-lan 2>/dev/null || true
printf '__VAN_DASH_STATIC_HOSTS__\n'
/sbin/uci -q show dhcp 2>/dev/null \
  | /bin/grep -E "^dhcp\.@host\[[0-9]+\]\.(name|ip|mac)=" || true
printf '__VAN_DASH_HOSTAPD__\n'
for object in $(/bin/ubus -S list 'hostapd.*' 2>/dev/null); do
  printf 'OBJECT %s\n' "$object"
  /bin/ubus -S call "$object" get_clients 2>/dev/null || true
done
printf '__VAN_DASH_RADIOS__\n'
wireless_status=$(/bin/ubus -S call network.wireless status 2>/dev/null || true)
for radio in {' '.join(ROUTER_RADIOS)}; do
  band=$(/sbin/uci -q get "wireless.$radio.band" 2>/dev/null || true)
  [ -n "$band" ] || continue
  printf '%s\n' "$wireless_status" \
    | /usr/bin/jsonfilter -e "@.$radio.interfaces[*].ifname" 2>/dev/null \
    | while IFS= read -r ifname; do
        [ -n "$ifname" ] && printf '%s|%s|%s\n' "$ifname" "$radio" "$band"
      done
done
true
""".strip()
CLIENT_SECTION = re.compile(r"^__VAN_DASH_([A-Z_]+)__$")
MAC_ADDRESS = re.compile(r"^(?:[0-9a-f]{2}:){5}[0-9a-f]{2}$", re.IGNORECASE)
WIRELESS_INTERFACE = re.compile(r"^[a-zA-Z0-9_.:-]{1,50}$")
RADIO_NAME = re.compile(r"^radio\d+$")
RADIO_BANDS = {"2g": "2.4 GHz", "5g": "5 GHz", "6g": "6 GHz"}
ACTIVE_NEIGHBOR_STATES = {"REACHABLE", "DELAY", "PROBE", "PERMANENT"}


def is_starlink_ssid(ssid):
    return ssid == STARLINK_SSID


def run_command(args, timeout=8):
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)


def parse_mwan3_interfaces(output):
    """Parse ``mwan3 interfaces`` without depending on OpenWrt JSON helpers."""
    interfaces = []
    pattern = re.compile(
        r"^\s*interface\s+(?P<name>\S+)\s+is\s+"
        r"(?P<state>online|offline|disabled|unknown|connecting|disconnecting)"
        r"(?P<detail>.*)$",
        re.IGNORECASE,
    )
    for line in output.splitlines():
        match = pattern.match(line)
        if not match:
            continue
        detail = match.group("detail").strip(" ,")
        interfaces.append(
            {
                "name": match.group("name"),
                "state": match.group("state").lower(),
                "tracking": "paused" if "tracking is paused" in detail.lower() else "active",
                "detail": detail or None,
            }
        )
    return interfaces


def select_mode(interfaces):
    online = {item["name"] for item in interfaces if item["state"] in ("online", "degraded")}
    ordered = []
    for name in MWAN_PRIORITY:
        if name in online:
            ordered.append(name)
    ordered.extend(
        item["name"]
        for item in interfaces
        if item["state"] in ("online", "degraded") and item["name"] not in ordered
    )
    return " + ".join(ordered) or None


def apply_https_health(interfaces, output):
    """Require fresh application evidence before calling a ping-online link healthy."""
    now_match = re.search(r"^__VAN_DASH_ROUTER_TIME__=(\d+)$", output, re.MULTILINE)
    now = int(now_match.group(1)) if now_match else None
    samples = {}
    pattern = re.compile(
        r"^__VAN_DASH_HTTPS__=(wan|clientwan|lifiwan)\|(\d+)\|"
        r"(online|degraded|offline|unknown|down)\|(\d{3})\|(\d{1,3})\|(\d{3})\|(\d{1,3})$",
        re.MULTILINE,
    )
    for match in pattern.finditer(output):
        name, timestamp, state, google, google_rc, cloudflare, cloudflare_rc = match.groups()
        if now is None or not 0 <= now - int(timestamp) <= 90:
            continue
        samples[name] = {
            "state": state,
            "checked_at": int(timestamp),
            "age_seconds": now - int(timestamp),
            "google": {"http_code": int(google), "curl_exit": int(google_rc)},
            "cloudflare": {"http_code": int(cloudflare), "curl_exit": int(cloudflare_rc)},
        }
    for item in interfaces:
        item["mwan_state"] = item["state"]
        health = samples.get(item["name"])
        item["https"] = health
        if item["state"] != "online":
            continue
        state = health["state"] if health else "unknown"
        # A down snapshot may belong to the previous association. Wait for the
        # monitor to test this new link instead of reusing a result from it.
        item["state"] = state if state in ("online", "degraded", "offline") else "unknown"
        if health and state in ("online", "degraded", "offline"):
            detail = (
                f"HTTPS {state} ({health['age_seconds']}s ago); "
                f"Google HTTP {health['google']['http_code']}, curl {health['google']['curl_exit']}; "
                f"Cloudflare HTTP {health['cloudflare']['http_code']}, curl {health['cloudflare']['curl_exit']}"
            )
        else:
            detail = "HTTPS unchecked (missing, stale, or unavailable probe)"
        item["detail"] = f"mwan3 ping: online; {detail}"


def selected_route_health(router):
    """A healthy standby must not hide a broken member of the selected policy."""
    if not router["default_policy"]:
        return None
    members = [member["name"] for member in router["route_members"] if member["percent"] > 0]
    if not members:
        return False
    states = {item["name"]: item["state"] for item in router["interfaces"]}
    selected = [states.get(name, "unknown") for name in members]
    if any(state in ("offline", "disabled", "disconnecting") for state in selected):
        return False
    if all(state in ("online", "degraded") for state in selected):
        return True
    return None


def parse_mwan3_default_route(output):
    """Return the active members of mwan3's configured IPv4 default policy."""
    policy_match = re.search(
        r"^__VAN_DASH_DEFAULT_POLICY__=([A-Za-z0-9_]+)$",
        output,
        re.MULTILINE,
    )
    policy = policy_match.group(1) if policy_match else None
    if not policy:
        return None, []
    _prefix, separator, ipv4_output = output.partition("Current ipv4 policies:")
    if not separator:
        return policy, []
    ipv4_output = ipv4_output.partition("Current ipv6 policies:")[0]
    policy_block = re.search(
        rf"^{re.escape(policy)}:\s*\n(?P<members>(?:[ \t]+[^\n]*(?:\n|$))*)",
        ipv4_output,
        re.MULTILINE,
    )
    if not policy_block:
        return policy, []
    members = []
    member_pattern = re.compile(
        r"^(?P<name>[A-Za-z0-9_.:-]+)\s+\((?P<percent>[0-9]+(?:\.[0-9]+)?)%\)$"
    )
    for line in policy_block.group("members").splitlines():
        match = member_pattern.fullmatch(line.strip())
        if not match:
            continue
        percent = float(match.group("percent"))
        members.append(
            {
                "name": match.group("name"),
                "percent": int(percent) if percent.is_integer() else percent,
            }
        )
    return policy, members


def parse_wan_traffic(output):
    """Return cumulative byte counters for each up mwan3 uplink.

    Counters are paired with the router's uptime so rates are measured on the
    router's clock, not across SSH latency. Uplinks sharing a device count once.
    """
    uptime = ROUTER_UPTIME_LINE.search(output)
    if not uptime:
        return None
    counters = {}
    for match in NETDEV_LINE.finditer(output):
        fields = match.group(2).split()
        # /proc/net/dev: receive bytes is field 0, transmit bytes is field 8.
        if len(fields) >= 9 and fields[0].isdigit() and fields[8].isdigit():
            counters[match.group(1)] = (int(fields[0]), int(fields[8]))
    if not counters:
        return None
    uplinks = []
    for match in WAN_STATUS_LINE.finditer(output):
        try:
            status = json.loads(match.group(2))
        except ValueError:
            continue
        if not isinstance(status, dict) or status.get("up") is not True:
            continue
        device = status.get("l3_device") or status.get("device")
        if not isinstance(device, str) or device not in counters:
            continue
        if any(item["device"] == device for item in uplinks):
            continue
        received, sent = counters[device]
        uplinks.append(
            {"name": match.group(1), "device": device, "rx_bytes": received, "tx_bytes": sent}
        )
    return {
        "uptime_seconds": float(uptime.group(1)),
        "uplinks": uplinks,
        "lan": _lan_counters(output, counters),
    }


def _lan_counters(output, counters):
    """Receive counters for local traffic through the LAN bridge.

    A frame between two van devices enters one bridge port and leaves another
    without reaching the router's own stack; anything routed to the internet or
    addressed to the router also crosses ``br-lan``. So local traffic is what the
    ports received minus what the bridge passed up.
    """
    ports_line = BRIDGE_PORTS_LINE.search(output)
    if not ports_line or LAN_BRIDGE not in counters:
        return None
    ports = [path.rsplit("/", 1)[-1] for path in ports_line.group(1).split()]
    ports = [port for port in ports if port in counters]
    if not ports:
        return None
    return {
        "ports_rx_bytes": sum(counters[port][0] for port in ports),
        "bridge_rx_bytes": counters[LAN_BRIDGE][0],
    }


def _valid_ipv4(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        return None
    return str(address) if address.version == 4 else None


def _valid_mac(value):
    value = str(value or "").lower()
    return value if MAC_ADDRESS.fullmatch(value) else None


def split_client_sections(output):
    sections = {}
    current = None
    for line in output.splitlines():
        marker = CLIENT_SECTION.fullmatch(line.strip())
        if marker:
            current = marker.group(1).lower()
            sections[current] = []
        elif current is not None:
            sections[current].append(line)
    return {name: "\n".join(lines) for name, lines in sections.items()}


def parse_dhcp_leases(output):
    leases = {}
    for line in output.splitlines():
        fields = line.split(maxsplit=4)
        if len(fields) < 4:
            continue
        expires, mac_value, ip_value, hostname = fields[:4]
        mac = _valid_mac(mac_value)
        ip = _valid_ipv4(ip_value)
        try:
            expires_at = int(expires)
        except ValueError:
            expires_at = None
        if not mac or not ip:
            continue
        leases[mac] = {
            "ip": ip,
            "hostname": None if hostname in ("", "*") else hostname[:100],
            "lease_expires_at": expires_at,
        }
    return leases


def parse_static_hosts(output):
    sections = {}
    pattern = re.compile(
        r"^dhcp\.@host\[(?P<index>\d+)\]\.(?P<field>name|ip|mac)=(?P<value>.*)$"
    )
    for line in output.splitlines():
        match = pattern.fullmatch(line.strip())
        if not match:
            continue
        try:
            values = shlex.split(match.group("value"))
        except ValueError:
            continue
        if len(values) != 1:
            continue
        sections.setdefault(match.group("index"), {})[match.group("field")] = values[0]

    by_mac = {}
    for item in sections.values():
        mac = _valid_mac(item.get("mac"))
        ip = _valid_ipv4(item.get("ip"))
        if not mac:
            continue
        name = item.get("name")
        by_mac[mac] = {
            "ip": ip,
            "hostname": name[:100] if name else None,
        }
    return by_mac


def parse_neighbors(output):
    neighbors = {}
    known_states = ACTIVE_NEIGHBOR_STATES | {"STALE", "FAILED", "INCOMPLETE", "NOARP"}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        ip = _valid_ipv4(fields[0])
        try:
            mac_index = fields.index("lladdr") + 1
        except ValueError:
            continue
        if mac_index >= len(fields):
            continue
        mac = _valid_mac(fields[mac_index])
        state = next((field for field in reversed(fields) if field in known_states), None)
        if not ip or not mac or not state:
            continue
        current = neighbors.get(mac)
        if current is None or (
            state in ACTIVE_NEIGHBOR_STATES
            and current["state"] not in ACTIVE_NEIGHBOR_STATES
        ):
            neighbors[mac] = {"ip": ip, "state": state}
    return neighbors


def parse_hostapd_clients(output):
    clients = {}
    current_object = None
    payload_lines = []

    def consume():
        if current_object is None or not payload_lines:
            return
        try:
            payload = json.loads("\n".join(payload_lines))
        except (TypeError, ValueError):
            return
        values = payload.get("clients", {}) if isinstance(payload, dict) else {}
        if not isinstance(values, dict):
            return
        for mac_value, details in values.items():
            mac = _valid_mac(mac_value)
            if (
                not mac
                or not isinstance(details, dict)
                or details.get("assoc") is not True
                or details.get("authorized") is not True
            ):
                continue
            signal = details.get("signal")
            rates = details.get("rate", {})
            byte_counts = details.get("bytes", {})
            clients[mac] = {
                "interface": current_object.removeprefix("hostapd."),
                "signal_dbm": signal if isinstance(signal, int) else None,
                "rx_rate_bps": rates.get("rx") if isinstance(rates, dict) else None,
                "tx_rate_bps": rates.get("tx") if isinstance(rates, dict) else None,
                "rx_bytes": byte_counts.get("rx") if isinstance(byte_counts, dict) else None,
                "tx_bytes": byte_counts.get("tx") if isinstance(byte_counts, dict) else None,
            }

    for line in output.splitlines():
        if line.startswith("OBJECT "):
            consume()
            current_object = line[7:].strip()
            payload_lines = []
        elif current_object is not None:
            payload_lines.append(line)
    consume()
    return clients


def parse_radio_interfaces(output):
    interfaces = {}
    for line in output.splitlines():
        fields = line.strip().split("|")
        if len(fields) != 3:
            continue
        interface, radio, raw_band = fields
        band = RADIO_BANDS.get(raw_band)
        if (
            not WIRELESS_INTERFACE.fullmatch(interface)
            or not RADIO_NAME.fullmatch(radio)
            or band is None
        ):
            continue
        interfaces[interface] = {"radio": radio, "band": band}
    return interfaces


RADIOS_SECTION = re.compile(
    r"^__VAN_DASH_RADIOS_BEGIN__$(.*?)^__VAN_DASH_RADIOS_END__$",
    re.MULTILINE | re.DOTALL,
)
RADIO_HEADER = re.compile(r"^__VAN_DASH_RADIO__=(.*)$")
AP_HEADER = re.compile(r"^__VAN_DASH_AP__=(.*)$")
IW_OK_MARKER = re.compile(r"^__VAN_DASH_IW_RC__=0$", re.MULTILINE)
IW_SSID_LINE = re.compile(r"^\s*ssid\b", re.MULTILINE)
IW_TXPOWER_LINE = re.compile(
    r"^\s*txpower\s+(-?\d+(?:\.\d+)?)\s+dBm", re.MULTILINE
)


def _hostapd_client_count(hostapd_text):
    """Client count from one `OBJECT hostapd.<if>` block, None if unreadable."""
    payload = hostapd_text.partition("\n")[2]
    try:
        clients = json.loads(payload).get("clients")
    except (ValueError, AttributeError):
        return None
    if not isinstance(clients, dict):
        return None
    return len(parse_hostapd_clients("OBJECT " + hostapd_text))


def _parse_ap_block(text):
    """One AP interface: `iw dev info` text, its exit marker, then hostapd output."""
    iw_text, _, hostapd_text = text.partition("OBJECT ")
    iw_ok = IW_OK_MARKER.search(iw_text) is not None and "Interface " in iw_text
    power = IW_TXPOWER_LINE.search(iw_text)
    return {
        # Successful iw output with no ssid line is a stuck beacon (False); a
        # failed, timed-out or skipped iw call is unknown (None), not negative.
        "broadcasting": bool(IW_SSID_LINE.search(iw_text)) if iw_ok else None,
        "txpower_dbm": float(power.group(1)) if iw_ok and power else None,
        "clients": _hostapd_client_count(hostapd_text),
    }


def _radio_entry(header, ap_blocks):
    fields = header.split("|")
    if len(fields) != 3:
        return None
    radio, raw_band, up = fields
    band = RADIO_BANDS.get(raw_band)
    if band is None or not RADIO_NAME.fullmatch(radio) or up not in ("true", "false"):
        return None
    aps = []
    for ifname, text in ap_blocks:
        if not WIRELESS_INTERFACE.fullmatch(ifname):
            return None
        aps.append((ifname, _parse_ap_block(text)))
    lit = next((ap for _, ap in aps if ap["broadcasting"]), None)
    shown = lit or (aps[0][1] if aps else None)
    counts = [ap["clients"] for _, ap in aps]
    states = [ap["broadcasting"] for _, ap in aps]
    return {
        "radio": radio,
        "band": band,
        "up": up == "true",
        # Unknown (None) unless some AP is seen beaconing or every AP is read.
        "broadcasting": True if lit else (None if None in states else False),
        "txpower_dbm": shown["txpower_dbm"] if shown else None,
        "clients": None if None in counts else sum(counts),
        "interfaces": [ifname for ifname, _ in aps],
    }


def parse_router_radios(output):
    """Per-radio AP broadcast state, or None when the section is missing or garbled."""
    match = RADIOS_SECTION.search(output)
    if not match:
        return None
    groups = []  # [header, [[ifname, text], ...]] per radio
    for line in match.group(1).splitlines(keepends=True):
        text = line.rstrip("\n")
        if radio_line := RADIO_HEADER.match(text):
            groups.append([radio_line.group(1), []])
        elif (ap_line := AP_HEADER.match(text)) and groups:
            groups[-1][1].append([ap_line.group(1), ""])
        elif groups and groups[-1][1]:
            groups[-1][1][-1][1] += line
        elif line.strip():
            return None
    radios = [_radio_entry(header, blocks) for header, blocks in groups]
    return None if None in radios else radios


def parse_router_clients(output, checked_at):
    sections = split_client_sections(output)
    leases = parse_dhcp_leases(sections.get("leases", ""))
    static_hosts = parse_static_hosts(sections.get("static_hosts", ""))
    neighbors = parse_neighbors(sections.get("neighbors", ""))
    wireless = parse_hostapd_clients(sections.get("hostapd", ""))
    radio_interfaces = parse_radio_interfaces(sections.get("radios", ""))
    connected_macs = set(wireless)
    connected_macs.update(
        mac
        for mac, neighbor in neighbors.items()
        if neighbor["state"] in ACTIVE_NEIGHBOR_STATES
    )

    clients = []
    for mac in connected_macs:
        lease = leases.get(mac, {})
        static = static_hosts.get(mac, {})
        neighbor = neighbors.get(mac, {})
        radio = wireless.get(mac)
        radio_interface = (
            radio_interfaces.get(radio.get("interface"), {}) if radio else {}
        )
        hostname = lease.get("hostname") or static.get("hostname")
        clients.append(
            {
                "name": hostname or "Unknown device",
                "hostname_known": bool(hostname),
                "ip": lease.get("ip") or neighbor.get("ip") or static.get("ip"),
                "mac": mac,
                "connection": "wifi" if radio is not None else "lan",
                "interface": radio.get("interface") if radio else "br-lan",
                "radio": radio_interface.get("radio"),
                "band": radio_interface.get("band"),
                "neighbor_state": neighbor.get("state"),
                "signal_dbm": radio.get("signal_dbm") if radio else None,
                "rx_rate_bps": radio.get("rx_rate_bps") if radio else None,
                "tx_rate_bps": radio.get("tx_rate_bps") if radio else None,
                "rx_bytes": radio.get("rx_bytes") if radio else None,
                "tx_bytes": radio.get("tx_bytes") if radio else None,
                "lease_expires_at": lease.get("lease_expires_at"),
            }
        )
    clients.sort(
        key=lambda item: (
            not item["hostname_known"],
            item["name"].casefold(),
            tuple(int(part) for part in item["ip"].split(".")) if item["ip"] else (999,),
            item["mac"],
        )
    )
    return {
        "version": 1,
        "checked_at": checked_at,
        "client_count": len(clients),
        "wifi_count": sum(item["connection"] == "wifi" for item in clients),
        "lan_count": sum(item["connection"] == "lan" for item in clients),
        "clients": clients,
    }


def collect_clients(command=run_command, wall_clock=time.time):
    result = command(
        _ssh_args(ROUTER_TARGET) + [ROUTER_CLIENTS_COMMAND],
        timeout=12,
    )
    if result.returncode != 0:
        raise RuntimeError(_failure_detail(result))
    return parse_router_clients(result.stdout, int(wall_clock()))


def _number(pattern, output, cast=int):
    match = re.search(pattern, output, re.IGNORECASE | re.MULTILINE)
    if not match:
        return None
    try:
        return cast(match.group(1))
    except (TypeError, ValueError):
        return None


def parse_ubnt_wireless(output):
    """Separate the configured ESSID from actual AP association state."""
    # AirOS can expose a profile label (for example STARLINK) as ESSID while
    # wpa_supplicant targets the real access-point SSID (for example denlink).
    essid_match = re.search(r"^target_ssid=(.*)$", output, re.IGNORECASE | re.MULTILINE)
    if not essid_match:
        essid_match = re.search(r'ESSID:"([^"]*)"', output, re.IGNORECASE)
    if not essid_match:
        essid_match = re.search(r"^essid=(.*)$", output, re.IGNORECASE | re.MULTILINE)
    ssid = essid_match.group(1).strip() if essid_match else None
    if ssid in ("", "off/any"):
        ssid = None

    ap_match = re.search(r"Access Point:\s*(\S+)", output, re.IGNORECASE)
    access_point = ap_match.group(1).strip() if ap_match else None
    disconnected_aps = {None, "not-associated", "00:00:00:00:00:00"}
    connected = access_point.lower() not in disconnected_aps if access_point else False

    quality_match = re.search(r"Link Quality[=:]\s*(\d+)\s*/\s*(\d+)", output, re.IGNORECASE)
    quality_percent = None
    if quality_match and int(quality_match.group(2)):
        quality_percent = round(100 * int(quality_match.group(1)) / int(quality_match.group(2)))

    bitrate_match = re.search(
        r"Bit Rate[=:]\s*([0-9.]+)\s*([^\s]+(?:/s)?)", output, re.IGNORECASE
    )
    bitrate = None
    if bitrate_match:
        bitrate = f"{bitrate_match.group(1)} {bitrate_match.group(2)}"

    # AirOS mca-status reports CCQ in tenths of a percent (991 means 99.1%).
    ccq_raw = _number(r"^ccq=(-?\d+)", output)
    ccq_percent = None
    if ccq_raw is not None and 0 <= ccq_raw <= 1000:
        ccq_percent = round(ccq_raw / 10, 1)

    return {
        "connected": connected,
        "ssid": ssid,
        "access_point": access_point,
        "signal_dbm": _number(r"Signal level[=:]\s*(-?\d+)", output),
        "noise_dbm": _number(r"Noise level[=:]\s*(-?\d+)", output),
        "quality_percent": quality_percent,
        "ccq_percent": ccq_percent,
        "bitrate": bitrate,
        "frequency_ghz": _number(r"Frequency[=:]\s*([0-9.]+)\s*GHz", output, float),
    }


UBNT_ASSOCIATION_COMMAND = "/sbin/iwconfig ath0"
UBNT_STATUS_COMMAND = (
    "/sbin/iwconfig ath0 2>&1; "
    "/usr/bin/mca-status 2>/dev/null | "
    "/bin/grep -E '^(essid|signal|noise|ccq|uptime)=' || true; "
    "/usr/bin/awk -F= '/^wpasupplicant\\.profile\\.1\\.network\\.1\\.ssid=/"
    "{print \"target_ssid=\" substr($0, index($0, \"=\") + 1); exit}' /tmp/system.cfg"
)


def verified_ubnt_identity(output):
    """A disagreeing profile label/target is unknown, not proof of either SSID."""
    driver = re.search(r'ESSID:"([^"]*)"', output)
    configured = re.search(r'^target_ssid=(.*)$', output, re.MULTILINE)
    observed = driver.group(1) if driver else None
    target = configured.group(1) if configured else None
    radio = parse_ubnt_wireless(output)
    access_point = radio['access_point'] or ''
    connected = (radio['connected'] and MAC_ADDRESS.fullmatch(access_point)
                 and access_point.lower() != 'ff:ff:ff:ff:ff:ff')
    verified = observed if connected and observed and observed == target else None
    return {'ssid_verified': verified, 'ssid_configured': target}


def collect_ubnt_association(command, ssh_args, remote_status=UBNT_ASSOCIATION_COMMAND):
    """Share parsing without changing either caller's probe or error contract."""
    result = command(ssh_args + [remote_status], timeout=8)
    radio = parse_ubnt_wireless(result.stdout) if result.returncode == 0 else {}
    return result, radio


def _ssh_args(target, identity=None):
    args = [
        SSH,
        "-n",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=4",
    ]
    if identity:
        args.extend(("-i", identity))
    args.append(target)
    return args


def _polling_ssh_args(target, identity=None):
    """``_ssh_args`` for the dashboard's poll, which keeps one login per device.

    systemd gives van-dashboard a private RUNTIME_DIRECTORY for the sockets.
    Without one, as in a shell, each call logs in. The backup and metered
    collectors build on ``_ssh_args`` and manage their own connections.
    Keepalives end a login whose device went away within 15 seconds, and the
    next poll then opens a new one.
    """
    args = _ssh_args(target, identity)
    runtime_directory = os.environ.get("RUNTIME_DIRECTORY")
    if not runtime_directory:
        return args
    reuse = [
        "ControlMaster=auto",
        "ControlPersist=120",
        f"ControlPath={runtime_directory}/cm-%C",
        "ServerAliveInterval=5",
        "ServerAliveCountMax=3",
    ]
    return args[:-1] + [part for option in reuse for part in ("-o", option)] + args[-1:]


def _failure_detail(result):
    detail = (result.stderr or result.stdout or "command failed").strip()
    return detail[-300:] if detail else "command failed"


def _apply_router_output(router, stdout):
    """Fill the router record from the remote output; return internet_online."""
    router["reachable"] = True
    router["interfaces"] = parse_mwan3_interfaces(stdout)
    apply_https_health(router["interfaces"], stdout)
    router["online"] = [
        item["name"] for item in router["interfaces"] if item["state"] in ("online", "degraded")
    ]
    router["mode"] = select_mode(router["interfaces"])
    router["default_policy"], router["route_members"] = parse_mwan3_default_route(stdout)
    router["wan_traffic"] = parse_wan_traffic(stdout)
    router["radios"] = parse_router_radios(stdout)
    if router["interfaces"]:
        return selected_route_health(router)
    router["error"] = "mwan3 returned no interface state"
    return None


def _timed_out_mwan_output(exc):
    """The mwan part of a timed-out call's partial output, if it finished."""
    partial = exc.stdout
    if isinstance(partial, bytes):
        partial = partial.decode("utf-8", errors="replace")
    if not partial or f"\n{MWAN_END_MARKER}\n" not in f"\n{partial}":
        return None
    return partial


def collect_router(command):
    """Return mwan3 route state and whether the selected route reaches the internet."""
    router = {
        "reachable": False,
        "mode": None,
        "online": [],
        "interfaces": [],
        "default_policy": None,
        "route_members": [],
        "wan_traffic": None,
        "radios": None,
        "error": None,
    }
    internet_online = None

    try:
        result = command(
            _polling_ssh_args(ROUTER_TARGET) + [MWAN_STATUS_COMMAND], timeout=8
        )
    except subprocess.TimeoutExpired as exc:
        # A stalled radio query must not discard mwan evidence already printed.
        partial = _timed_out_mwan_output(exc)
        if partial is None:
            router["error"] = str(exc)
        else:
            internet_online = _apply_router_output(router, partial)
    except OSError as exc:
        router["error"] = str(exc)
    else:
        if result.returncode == 0:
            internet_online = _apply_router_output(router, result.stdout)
        else:
            router["error"] = _failure_detail(result)
    return router, internet_online


def collect_status(command=run_command, wall_clock=time.time):
    checked_at = int(wall_clock())
    router, internet_online = collect_router(command)
    ubnt = {
        "reachable": False,
        "connected": False,
        "ssid": None,
        "access_point": None,
        "signal_dbm": None,
        "noise_dbm": None,
        "quality_percent": None,
        "ccq_percent": None,
        "bitrate": None,
        "frequency_ghz": None,
        "error": None,
    }
    try:
        ping = command([PING, "-c", "1", "-W", "2", UBNT_HOST], timeout=4)
    except (OSError, subprocess.TimeoutExpired) as exc:
        ubnt["error"] = str(exc)
    else:
        ubnt["reachable"] = ping.returncode == 0
        if not ubnt["reachable"]:
            ubnt["error"] = "UBNT did not answer ping (check Ethernet cable/power)"

    if ubnt["reachable"]:
        try:
            result, radio = collect_ubnt_association(
                command, _polling_ssh_args(UBNT_TARGET, UBNT_IDENTITY), UBNT_STATUS_COMMAND
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            ubnt["error"] = f"UBNT status failed: {exc}"
        else:
            if result.returncode == 0:
                ubnt.update(radio)
                ubnt["error"] = None
            else:
                ubnt["error"] = f"UBNT status failed: {_failure_detail(result)}"

    return {
        "checked_at": checked_at,
        "internet": {
            "online": internet_online,
            "source": "mwan3 selected route + cached per-uplink HTTPS checks",
        },
        "router": router,
        "ubnt": ubnt,
    }


def main(argv=None):
    args = sys.argv[1:] if argv is None else list(argv)
    if args == []:
        collector = collect_status
    elif args == ["--clients"]:
        collector = collect_clients
    else:
        print("usage: connectivity_status.py [--clients]", file=sys.stderr)
        return 2
    try:
        payload = collector()
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(payload, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
