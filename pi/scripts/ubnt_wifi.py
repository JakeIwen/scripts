#!/usr/bin/env python3
"""Reusable JSON interface between vanpi and the primary UBNT Wi-Fi manager."""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time


SSH = os.environ.get("UBNT_WIFI_SSH", "/usr/bin/ssh")
TARGET = os.environ.get("UBNT_WIFI_TARGET", "ubnt@192.168.8.20")
IDENTITY = os.path.expanduser(os.environ.get("UBNT_WIFI_IDENTITY", "~/.ssh/id_rsa"))
REMOTE_MANAGER = os.environ.get(
    "UBNT_WIFI_REMOTE_MANAGER", "/etc/persistent/scripts/wifi_manager.sh"
)
BSSID_RE = re.compile(r"^(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}$")
REMOTE_COMMANDS = {
    "status": "dashboard-status",
    "scan": "dashboard-scan",
    "connect": "manual-connect-stdin",
    "provision": "provision-stdin",
    "update-profile": "update-profile-stdin",
    "resume": "resume",
    "forget": "forget-stdin",
    "starlink-off": "starlink-off",
}
ABORT_REQUESTED = False


class UbntWifiError(RuntimeError):
    def response(self):
        return {"ok": False, "message": str(self),
                "confirmation_pending": isinstance(self, UbntUnconfirmedError)}


class UbntTransportError(UbntWifiError):
    """The remote operation may still be finishing after an airOS reload."""


class UbntUnconfirmedError(UbntWifiError):
    """Read-only reconciliation expired without establishing the outcome."""


def _request_abort(_signum, _frame):
    """Defer cancellation until the remote manager reaches a safe boundary."""
    global ABORT_REQUESTED
    ABORT_REQUESTED = True


def run_command(args, timeout, input_text=None):
    return subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
        input=input_text,
    )


def _int(value, minimum=None, maximum=None):
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    if minimum is not None and parsed < minimum:
        return None
    if maximum is not None and parsed > maximum:
        return None
    return parsed


def _decode_hex(value):
    try:
        return bytes.fromhex(value).decode("utf-8")
    except (ValueError, UnicodeDecodeError) as exc:
        raise UbntWifiError("UBNT returned an invalid encoded network name") from exc


def _parse_state(fields):
    ccq_raw = _int(fields[3], 0, 1000)
    signal = _int(fields[6], -200, 100) if len(fields) >= 8 else None
    noise = _int(fields[7], -200, 100) if len(fields) >= 8 else None
    return {
        "configured_ssid": _decode_hex(fields[1]),
        "associated_ssid": _decode_hex(fields[2]),
        "ccq_percent": round(ccq_raw / 10, 1) if ccq_raw is not None else None,
        "automatic_paused": fields[4] == "yes",
        "manual_hold_remaining_seconds": _int(fields[8], 0) if len(fields) == 9 else None,
        "selector_running": fields[5] == "yes",
        "signal_dbm": signal,
        "noise_dbm": noise,
        "snr_db": signal - noise if signal is not None and noise is not None else None,
    }


def _parse_profile_settings(fields):
    """The extra columns of an 11-field profile record, or None if any is invalid."""
    priority = _int(fields[4], 0, 1_000_000)
    bssid = fields[5].upper()
    has_password = fields[6]
    output_power = _int(fields[7], 0, 23)
    rate_module = fields[8]
    rate_auto = fields[9]
    rate_mcs = _int(fields[10], 0, 15)
    if (
        priority is None
        or (bssid and not BSSID_RE.fullmatch(bssid))
        or has_password not in ("yes", "no")
        or output_power is None
        or rate_module not in ("atheros", "ewma_ht")
        or rate_auto not in ("enabled", "disabled")
        or rate_mcs is None
    ):
        return None
    return {
        "priority": priority,
        "bssid": bssid,
        "has_password": has_password == "yes",
        "output_power_dbm": output_power,
        "rate_module": rate_module,
        "rate_auto": rate_auto == "enabled",
        "rate_mcs": rate_mcs,
    }


def _parse_profile(fields):
    security = fields[3]
    if security not in ("wpa", "wep", "none"):
        return None
    profile = {
        "name": _decode_hex(fields[1]),
        "ssid": _decode_hex(fields[2]),
        "security": security,
        "priority": None,
        "bssid": "",
        "has_password": None,
        "output_power_dbm": None,
        "rate_module": None,
        "rate_auto": None,
        "rate_mcs": None,
    }
    if len(fields) == 11:
        settings = _parse_profile_settings(fields)
        if settings is None:
            return None
        profile.update(settings)
    return profile


def _parse_network(fields):
    quality = _int(fields[1], 0, 100)
    frequency = _int(fields[4], 0)
    channel = _int(fields[5], 0)
    signal = _int(fields[7], -200, 100)
    security = fields[3]
    if quality is None or security not in ("wpa", "wep", "none", "enterprise"):
        return None
    return {
        "ssid": _decode_hex(fields[2]),
        "security": security,
        "quality_percent": quality,
        "frequency_mhz": frequency,
        "channel": channel,
        "bssid": fields[6].upper(),
        "signal_dbm": signal,
    }


def _merge_networks(observations, profiles, state):
    """One row per SSID and security (the strongest), marked against the saved profiles."""
    profile_map = {}
    for profile in profiles:
        profile_map.setdefault((profile["ssid"], profile["security"]), []).append(
            profile["name"]
        )
    best = {}
    for network in observations:
        key = (network["ssid"], network["security"])
        previous = best.get(key)
        if previous is None or network["quality_percent"] > previous["quality_percent"]:
            best[key] = network
    networks = []
    for key, network in best.items():
        known_profiles = sorted(profile_map.get(key, []), key=str.casefold)
        network = dict(network)
        network["profiles"] = known_profiles
        network["known"] = bool(known_profiles)
        network["connected"] = (
            network["ssid"] == state["associated_ssid"]
            and (state["ccq_percent"] or 0) > 0
        )
        network["supported"] = network["security"] in ("wpa", "none")
        networks.append(network)
    networks.sort(
        key=lambda item: (
            not item["connected"],
            not item["known"],
            -item["quality_percent"],
            item["ssid"].casefold(),
        )
    )
    return networks


def _strength_order(item):
    """Sort key: strongest signal first, unknown signal last, then best quality."""
    return (
        item["signal_dbm"] is None,
        -(item["signal_dbm"] if item["signal_dbm"] is not None else 0),
        -item["quality_percent"],
    )


def _strongest_match(profile, observations):
    matches = [observation for observation in observations
               if observation["ssid"] == profile["ssid"]
               and observation["security"] == profile["security"]
               and (not profile["bssid"] or
                    observation["bssid"].upper() == profile["bssid"].upper())]
    return min(matches, key=_strength_order) if matches else None


def _is_current(item, pin, saved_in_range, observations, state):
    """True only when no other saved profile or visible AP could be the associated one."""
    return ((state["ccq_percent"] or 0) > 0
            and item["ssid"] == state["associated_ssid"]
            and sum(other["ssid"] == item["ssid"]
                    for other in saved_in_range) == 1
            and not any(
                other["ssid"] == item["ssid"]
                and other["security"] != item["security"]
                for other in observations)
            and (not pin or not any(
                other["ssid"] == item["ssid"] and other["bssid"] != pin
                for other in observations)))


def _saved_in_range(profiles, observations, state):
    saved_in_range = []
    saved_pins = []
    for profile in profiles:
        observation = _strongest_match(profile, observations)
        if observation is None:
            continue
        saved_in_range.append({
            "profile": profile["name"], "ssid": observation["ssid"],
            "security": observation["security"], "bssid": observation["bssid"],
            "signal_dbm": observation["signal_dbm"],
            "quality_percent": observation["quality_percent"],
            "channel": observation["channel"],
            "frequency_mhz": observation["frequency_mhz"], "current": False,
        })
        saved_pins.append(profile["bssid"])
    for item, pin in zip(saved_in_range, saved_pins):
        item["current"] = _is_current(item, pin, saved_in_range, observations, state)
    saved_in_range.sort(key=lambda item: (*_strength_order(item), item["profile"].casefold()))
    return saved_in_range


def parse_snapshot(output, checked_at=None):
    """Parse the manager's credential-free, hex-encoded dashboard records."""
    state = None
    profiles = []
    observations = []
    scan_age = None
    for raw_line in output.splitlines():
        fields = raw_line.rstrip("\r").split("|")
        if fields[0] == "scan" and len(fields) == 2:
            scan_age = _int(fields[1], 0, 10 * 24 * 60 * 60)
        elif fields[0] == "state" and len(fields) in (6, 8, 9):
            state = _parse_state(fields)
        elif fields[0] == "profile" and len(fields) in (4, 11):
            profile = _parse_profile(fields)
            if profile is not None:
                profiles.append(profile)
        elif fields[0] == "network" and len(fields) == 8:
            network = _parse_network(fields)
            if network is not None:
                observations.append(network)
    if state is None:
        raise UbntWifiError("UBNT manager returned no dashboard state")

    networks = _merge_networks(observations, profiles, state)
    saved_in_range = _saved_in_range(profiles, observations, state)
    profiles.sort(key=lambda item: item["name"].casefold())
    checked_at = int(time.time() if checked_at is None else checked_at)
    return {
        "version": 1,
        "reachable": True,
        "checked_at": checked_at,
        "scanned_at": checked_at - scan_age if scan_age is not None else None,
        "saved_in_range": saved_in_range,
        "state": state,
        "profiles": profiles,
        "networks": networks,
    }


def _validate_text(value, label, maximum_bytes):
    if not isinstance(value, str):
        raise UbntWifiError(f"{label} must be text")
    size = len(value.encode("utf-8"))
    if size < 1 or size > maximum_bytes:
        raise UbntWifiError(f"{label} must be 1 to {maximum_bytes} bytes")
    if any(ord(character) < 32 or ord(character) == 127 for character in value):
        raise UbntWifiError(f"{label} contains a control character")
    return value


class UbntWifiClient:
    def __init__(self, command=run_command, wall_clock=time.time,
                 clock=time.monotonic, sleep=time.sleep, recovery_seconds=120):
        self.command = command
        self.wall_clock = wall_clock
        self.clock = clock
        self.sleep = sleep
        self.recovery_seconds = recovery_seconds

    @staticmethod
    def _ssh_args(remote_command):
        return [
            SSH,
            (
                "-n"
                if remote_command
                not in ("manual-connect-stdin", "provision-stdin", "update-profile-stdin", "forget-stdin")
                else "-T"
            ),
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "ServerAliveInterval=5",
            "-o",
            "ServerAliveCountMax=3",
            "-i",
            IDENTITY,
            TARGET,
            f"{REMOTE_MANAGER} {remote_command}",
        ]

    def _remote(self, operation, timeout, input_text=None, accepted=(0,)):
        remote_command = REMOTE_COMMANDS[operation]
        try:
            result = self.command(
                self._ssh_args(remote_command),
                timeout=timeout,
                input_text=input_text,
            )
        except subprocess.TimeoutExpired as exc:
            raise UbntTransportError(f"UBNT {operation} timed out") from exc
        except OSError as exc:
            raise UbntWifiError(f"UBNT {operation} timed out or could not start") from exc
        if result.returncode not in accepted:
            detail = (result.stderr or result.stdout or "command failed").strip()
            if result.returncode == 255 and any(text in detail.lower() for text in (
                "closed by remote host", "connection reset", "broken pipe",
                "connection refused", "connection timed out", "connection to",
            )):
                raise UbntTransportError(f"UBNT {operation} interrupted: {detail[-300:]}")
            raise UbntWifiError(f"UBNT {operation} failed: {detail[-300:]}")
        return result, parse_snapshot(result.stdout, self.wall_clock()) if operation in ("status", "scan") else None

    def status(self):
        return self._remote("status", timeout=60)[1]

    def scan(self):
        return self._remote("scan", timeout=60)[1]

    def _change_and_verify(self, operation, protocol, timeout, verified):
        # Never replay a mutation after losing SSH: it can still own the remote
        # lock, reload the radio, or save credentials. Reconcile using reads.
        result = None
        started = self.clock()
        try:
            result, _ = self._remote(operation, timeout, input_text=protocol, accepted=(0, 2))
        except UbntTransportError:
            pass
        deadline = self.clock() + self.recovery_seconds
        if result is None:
            # Losing SSH does not shorten the remote command's execution budget.
            # Reloads and surveys continue on the antenna after the disconnect.
            deadline = max(deadline, started + timeout)
        while True:
            try:
                wifi = self.status()
                if not wifi["state"]["selector_running"] and verified(wifi):
                    return result, wifi
            except UbntWifiError:
                pass
            remaining = deadline - self.clock()
            if remaining <= 0:
                raise UbntUnconfirmedError(
                    f"UBNT {operation} could not be confirmed yet. The antenna may still "
                    "be switching networks; status will continue to update."
                )
            self.sleep(min(5, remaining))

    @staticmethod
    def _associated(wifi, ssid):
        state = wifi["state"]
        return (state["configured_ssid"] == ssid and state["associated_ssid"] == ssid
                and (state["ccq_percent"] or 0) > 0)

    def connect(self, profile):
        profile = _validate_text(profile, "profile", 128)
        status = self.status()
        saved = next((item for item in status["profiles"] if item["name"] == profile), None)
        if saved is None:
            raise UbntWifiError("selected UBNT profile is no longer available")
        result, refreshed = self._change_and_verify(
            "connect", f"{profile}\n", 240,
            lambda wifi: self._associated(wifi, saved["ssid"]),
        )
        if result is None:
            return {"outcome": "radio_connected", "message":
                    f"UBNT connected to {profile}; antenna recovered, Internet status checked separately",
                    "wifi": refreshed}
        outcome = "connected" if result.returncode == 0 else "associated_no_internet"
        return {
            "outcome": outcome,
            "message": (
                f"Connected UBNT to {profile}"
                if outcome == "connected"
                else f"UBNT associated with {profile}; Internet login may still be required"
            ),
            "wifi": refreshed,
        }

    def provision(self, ssid, security, bssid, password):
        ssid = _validate_text(ssid, "SSID", 32)
        if ssid.startswith(".") or "/" in ssid:
            raise UbntWifiError("SSID cannot be safely stored as a profile filename")
        if security not in ("wpa", "none"):
            raise UbntWifiError("only WPA/WPA2 Personal and open networks are supported")
        if not isinstance(bssid, str) or not BSSID_RE.fullmatch(bssid):
            raise UbntWifiError("invalid access-point address")
        if not isinstance(password, str):
            raise UbntWifiError("password must be text")
        if any(ord(character) < 32 or ord(character) == 127 for character in password):
            raise UbntWifiError("password contains a control character")
        password_size = len(password.encode("utf-8"))
        if security == "wpa" and not 8 <= password_size <= 63:
            raise UbntWifiError("WPA password must be 8 to 63 bytes")
        if security == "none" and password:
            raise UbntWifiError("open networks do not use a password")

        status = self.status()
        if any(
            item["ssid"] == ssid and item["security"] == security
            for item in status["profiles"]
        ):
            raise UbntWifiError("network already has a saved UBNT profile")
        protocol = "\n".join((ssid, security, bssid.upper(), password)) + "\n"
        result, refreshed = self._change_and_verify(
            "provision", protocol, 240,
            lambda wifi: self._associated(wifi, ssid) and any(
                item["ssid"] == ssid and item["security"] == security for item in wifi["profiles"]
            ),
        )
        if result is None:
            return {"outcome": "radio_connected", "message":
                    f"Saved and connected UBNT to {ssid}; Internet status checked separately",
                    "wifi": refreshed}
        outcome = "connected" if result.returncode == 0 else "associated_no_internet"
        return {
            "outcome": outcome,
            "message": (
                f"Saved and connected UBNT to {ssid}"
                if outcome == "connected"
                else f"Saved {ssid}; Internet login may still be required"
            ),
            "wifi": refreshed,
        }

    def update_profile(
        self,
        profile,
        password,
        bssid,
        output_power_dbm,
        rate_module,
        rate_auto,
        rate_mcs,
        apply_now,
    ):
        profile = _validate_text(profile, "profile", 128)
        if not isinstance(password, str):
            raise UbntWifiError("password must be text")
        if any(ord(character) < 32 or ord(character) == 127 for character in password):
            raise UbntWifiError("password contains a control character")
        password_size = len(password.encode("utf-8"))
        if password and not 8 <= password_size <= 63:
            raise UbntWifiError("WPA password must be 8 to 63 bytes")
        if not isinstance(bssid, str) or (bssid and not BSSID_RE.fullmatch(bssid)):
            raise UbntWifiError("invalid lock-to-AP address")
        if type(output_power_dbm) is not int or not 0 <= output_power_dbm <= 23:
            raise UbntWifiError("output power must be 0 to 23 dBm")
        if rate_module not in ("atheros", "ewma_ht"):
            raise UbntWifiError("invalid data-rate module")
        if type(rate_auto) is not bool:
            raise UbntWifiError("rate auto must be boolean")
        if type(rate_mcs) is not int or not 0 <= rate_mcs <= 15:
            raise UbntWifiError("maximum TX rate must be MCS 0 to 15")
        if type(apply_now) is not bool:
            raise UbntWifiError("apply now must be boolean")

        status = self.status()
        saved = next(
            (item for item in status["profiles"] if item["name"] == profile), None
        )
        if saved is None:
            raise UbntWifiError("selected UBNT profile is no longer available")
        if password and saved["security"] != "wpa":
            raise UbntWifiError("only WPA profiles have a password")
        protocol = "\n".join(
            (
                profile,
                "change" if password else "keep",
                password,
                bssid.upper(),
                str(output_power_dbm),
                rate_module,
                "enabled" if rate_auto else "disabled",
                str(rate_mcs),
                "yes" if apply_now else "no",
            )
        ) + "\n"
        if apply_now:
            expected = {"bssid": bssid.upper(), "output_power_dbm": output_power_dbm,
                        "rate_module": rate_module, "rate_auto": rate_auto, "rate_mcs": rate_mcs}
            result, refreshed = self._change_and_verify(
                "update-profile", protocol, 260,
                lambda wifi: self._associated(wifi, saved["ssid"]) and any(
                    item["name"] == profile and all(item[key] == value for key, value in expected.items())
                    for item in wifi["profiles"]
                ),
            )
            if result is None:
                return {"outcome": "radio_connected", "message":
                        f"Updated and reconnected UBNT to {profile}; Internet status checked separately",
                        "wifi": refreshed}
        else:
            result, _ = self._remote("update-profile", timeout=35, input_text=protocol, accepted=(0, 2))
            refreshed = self.status()
        outcome = "connected" if result.returncode == 0 else "associated_no_internet"
        if apply_now:
            message = (
                f"Updated and reconnected UBNT to {profile}"
                if outcome == "connected"
                else f"Updated {profile}; associated but Internet login may still be required"
            )
        else:
            message = f"Updated {profile}; settings apply on its next connection"
        return {"outcome": outcome, "message": message, "wifi": refreshed}

    def resume(self):
        self._remote("resume", timeout=15)
        return {
            "message": "UBNT automatic selection resumed",
            "wifi": self.status(),
        }

    def starlink_off(self):
        # Check/act on the device under its manager lock. A preliminary full
        # dashboard snapshot would unnecessarily delay releasing the radio.
        _, refreshed = self._change_and_verify(
            "starlink-off", None, 360,
            lambda wifi: wifi["state"]["configured_ssid"] != "denlink"
            and not (wifi["state"]["associated_ssid"] == "denlink"
                     and (wifi["state"]["ccq_percent"] or 0) > 0),
        )
        return {"message": "Starlink is off; UBNT is no longer targeting denlink",
                "wifi": refreshed}

    def forget(self, profile):
        profile = _validate_text(profile, "profile", 128)
        if profile.startswith('.') or '/' in profile or profile in ('reset', 'system.cfg'):
            raise UbntWifiError("cannot forget an internal profile")
        if profile not in {item["name"] for item in self.status()["profiles"]}:
            raise UbntWifiError("selected UBNT profile is no longer available")
        _, refreshed = self._change_and_verify(
            "forget", f"{profile}\n", 240,
            lambda wifi: profile not in {item["name"] for item in wifi["profiles"]},
        )
        return {"message": f"Forgot {profile}", "wifi": refreshed}


def _read_object():
    try:
        payload = json.load(sys.stdin)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UbntWifiError("request input must be one JSON object") from exc
    if not isinstance(payload, dict):
        raise UbntWifiError("request input must be one JSON object")
    return payload


def main(argv=None):
    global ABORT_REQUESTED
    ABORT_REQUESTED = False
    previous_abort_handler = signal.signal(signal.SIGUSR1, _request_abort)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", required=True)
    parser.add_argument("action", choices=tuple(REMOTE_COMMANDS))
    args = parser.parse_args(argv)
    client = UbntWifiClient()
    operation_error = None
    try:
        if args.action == "status":
            result = {"ok": True, "wifi": client.status()}
        elif args.action == "scan":
            result = {"ok": True, "wifi": client.scan(), "message": "UBNT scan complete"}
        elif args.action == "starlink-off":
            result = {"ok": True, **client.starlink_off()}
        elif args.action == "forget":
            payload = _read_object()
            if set(payload) != {"profile"}:
                raise UbntWifiError("forget requires only profile")
            result = {"ok": True, **client.forget(payload["profile"])}
        elif args.action == "connect":
            payload = _read_object()
            if set(payload) != {"profile"}:
                raise UbntWifiError("connect requires only profile")
            result = {"ok": True, **client.connect(payload["profile"])}
        elif args.action == "provision":
            payload = _read_object()
            expected = {"ssid", "security", "bssid", "password"}
            if set(payload) != expected:
                raise UbntWifiError("provision requires SSID, security, BSSID, and password")
            result = {"ok": True, **client.provision(**payload)}
        elif args.action == "update-profile":
            payload = _read_object()
            expected = {
                "profile",
                "password",
                "bssid",
                "output_power_dbm",
                "rate_module",
                "rate_auto",
                "rate_mcs",
                "apply_now",
            }
            if set(payload) != expected:
                raise UbntWifiError("profile update has an unexpected schema")
            result = {"ok": True, **client.update_profile(**payload)}
        else:
            result = {"ok": True, **client.resume()}
    except UbntWifiError as exc:
        operation_error = exc
    finally:
        signal.signal(signal.SIGUSR1, previous_abort_handler)

    if ABORT_REQUESTED and args.action in (
        "connect",
        "provision",
        "update-profile",
    ):
        try:
            resumed = client.resume()
        except UbntWifiError as exc:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "message": f"operation stopped, but automatic selection could not resume: {exc}",
                    },
                    separators=(",", ":"),
                )
            )
            return 1
        result = {
            "ok": True,
            "aborted": True,
            "message": "UBNT operation aborted; automatic selection resumed",
            **resumed,
        }
    elif operation_error is not None:
        print(json.dumps(operation_error.response(), separators=(",", ":")))
        return 1
    print(json.dumps(result, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
