import importlib.util
import io
import json
import os
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest import mock


MODULE_PATH = os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "scripts",
    "ubnt_wifi.py",
)
SPEC = importlib.util.spec_from_file_location("ubnt_wifi", MODULE_PATH)
ubnt_wifi = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(ubnt_wifi)


def encoded(value):
    return value.encode().hex()


SNAPSHOT = "\n".join(
    (
        f"state|{encoded('denlink')}|{encoded('denlink')}|991|no|no|-56|-93",
        f"profile|{encoded('denlink')}|{encoded('denlink')}|wpa|10|4E:EA:85:26:34:F4|yes|21|atheros|enabled|4",
        f"network|70|{encoded('denlink')}|wpa|2462|11|4e:ea:85:26:34:f4|-30",
        f"network|90|{encoded('denlink')}|wpa|2462|11|4e:ea:85:26:34:f4|-12",
        f"network|55|{encoded('Guest WiFi')}|none|2412|1|00:11:22:33:44:55|-48",
        f"network|40|{encoded('Campus')}|enterprise|2422|3|00:11:22:33:44:77|-65",
    )
)


class Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class SnapshotParserTests(unittest.TestCase):
    def test_bounded_hold_and_legacy_state_records(self):
        self.assertIsNone(ubnt_wifi.parse_snapshot(SNAPSHOT)["state"]["manual_hold_remaining_seconds"])
        bounded = SNAPSHOT.replace('|991|no|no|-56|-93', '|991|yes|no|-56|-93|480')
        state = ubnt_wifi.parse_snapshot(bounded)["state"]
        self.assertTrue(state["automatic_paused"])
        self.assertEqual(state["manual_hold_remaining_seconds"], 480)
        self.assertEqual(state["signal_dbm"], -56)

    def test_parses_known_networks_and_keeps_strongest_observation(self):
        data = ubnt_wifi.parse_snapshot(SNAPSHOT, checked_at=1234)

        self.assertEqual(data["checked_at"], 1234)
        self.assertEqual(data["state"]["ccq_percent"], 99.1)
        self.assertEqual(data["state"]["snr_db"], 37)
        self.assertFalse(data["state"]["automatic_paused"])
        self.assertEqual(len(data["networks"]), 3)
        self.assertEqual(data["networks"][0]["ssid"], "denlink")
        self.assertEqual(data["networks"][0]["quality_percent"], 90)
        self.assertTrue(data["networks"][0]["known"])
        self.assertTrue(data["networks"][0]["connected"])
        self.assertEqual(data["profiles"][0]["bssid"], "4E:EA:85:26:34:F4")
        self.assertTrue(data["profiles"][0]["has_password"])
        self.assertEqual(data["profiles"][0]["output_power_dbm"], 21)
        self.assertTrue(data["profiles"][0]["rate_auto"])
        self.assertEqual(data["networks"][1]["profiles"], [])
        self.assertFalse(data["networks"][2]["supported"])

    def test_saved_in_range_and_scan_age(self):
        extra = "\n".join((
            f"profile|{encoded('absent')}|{encoded('denlink')}|wpa|10|00:11:22:33:44:55|yes|21|atheros|enabled|4",
            f"profile|{encoded('guest')}|{encoded('Guest WiFi')}|none",
            f"network|99|{encoded('Guest WiFi')}|none|2412|1|00:11:22:33:44:55|",
            "scan|20",
        ))
        data = ubnt_wifi.parse_snapshot(SNAPSHOT + "\n" + extra, checked_at=1234)
        self.assertEqual(data["scanned_at"], 1214)
        self.assertEqual([item["profile"] for item in data["saved_in_range"]], ["denlink", "guest"])
        self.assertEqual(data["saved_in_range"][0]["signal_dbm"], -12)
        self.assertEqual(data["saved_in_range"][1]["signal_dbm"], -48)
        self.assertTrue(data["saved_in_range"][0]["current"])
        self.assertIsNone(ubnt_wifi.parse_snapshot(SNAPSHOT, checked_at=1234)["scanned_at"])
        self.assertIsNone(ubnt_wifi.parse_snapshot(SNAPSHOT + "\nscan|864001", checked_at=1234)["scanned_at"])

    def test_current_is_false_for_ambiguous_security(self):
        extra = "\n".join((
            f"profile|{encoded('open')}|{encoded('denlink')}|none",
            f"network|90|{encoded('denlink')}|none|2412|1|00:11:22:33:44:55|-20",
        ))
        items = ubnt_wifi.parse_snapshot(SNAPSHOT + "\n" + extra)["saved_in_range"]
        self.assertEqual(len(items), 2)
        self.assertTrue(all(not item["current"] for item in items))

    def test_saved_order_prefers_signal_over_quality_and_input_order(self):
        snapshot = "\n".join((
            f"state|||0|no|no",
            f"profile|{encoded('weak')}|{encoded('Weak')}|none",
            f"profile|{encoded('strong')}|{encoded('Strong')}|none",
            f"network|99|{encoded('Weak')}|none|2412|1|00:11:22:33:44:55|-80",
            f"network|20|{encoded('Strong')}|none|2412|1|00:11:22:33:44:66|-30",
        ))
        items = ubnt_wifi.parse_snapshot(snapshot)["saved_in_range"]
        self.assertEqual([item["profile"] for item in items], ["strong", "weak"])

    def test_multiple_pinned_profiles_are_not_current(self):
        extra = "\n".join((
            f"profile|{encoded('other')}|{encoded('denlink')}|wpa|10|00:11:22:33:44:55|yes|21|atheros|enabled|4",
            f"network|80|{encoded('denlink')}|wpa|2412|1|00:11:22:33:44:55|-20",
        ))
        items = ubnt_wifi.parse_snapshot(SNAPSHOT + "\n" + extra)["saved_in_range"]
        self.assertEqual(len(items), 2)
        self.assertTrue(all(not item["current"] for item in items))

    def test_pinned_profile_not_current_with_another_visible_ap(self):
        extra = f"network|80|{encoded('denlink')}|none|2412|1|00:11:22:33:44:55|-20"
        items = ubnt_wifi.parse_snapshot(SNAPSHOT + "\n" + extra)["saved_in_range"]
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["current"])

    def test_unpinned_profile_not_current_with_other_security_visible(self):
        snapshot = "\n".join((
            f"state||{encoded('Shared')}|900|no|no",
            f"profile|{encoded('saved')}|{encoded('Shared')}|wpa",
            f"network|80|{encoded('Shared')}|wpa|2412|1|00:11:22:33:44:55|-30",
            f"network|70|{encoded('Shared')}|none|2412|1|00:11:22:33:44:66|-40",
        ))
        items = ubnt_wifi.parse_snapshot(snapshot)["saved_in_range"]
        self.assertEqual(len(items), 1)
        self.assertFalse(items[0]["current"])

    def test_rejects_missing_or_invalid_state(self):
        with self.assertRaises(ubnt_wifi.UbntWifiError):
            ubnt_wifi.parse_snapshot("profile|00|00|wpa")
        with self.assertRaises(ubnt_wifi.UbntWifiError):
            ubnt_wifi.parse_snapshot("state|not-hex|||no|no")


class ClientTests(unittest.TestCase):
    def test_dropped_ssh_preserves_roaming_budget_and_late_recovery_headroom(self):
        for disconnected_at, ready_at in ((20, 164), (340, 445)):
            with self.subTest(disconnected_at=disconnected_at):
                now, mutations = [0], []

                def command(args, timeout, input_text=None):
                    if args[-1].endswith(' starlink-off'):
                        mutations.append(args[-1])
                        now[0] = disconnected_at
                        return Result(255, stderr='Connection closed by remote host')
                    now[0] += 12
                    snapshot = SNAPSHOT.replace(encoded('denlink'), encoded('Other Network'))
                    if now[0] < ready_at:
                        snapshot = snapshot.replace('|no|no|', '|no|yes|')
                    return Result(stdout=snapshot)

                client = ubnt_wifi.UbntWifiClient(
                    command=command, clock=lambda: now[0],
                    sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
                )
                result = client.starlink_off()
                self.assertEqual(result['wifi']['state']['associated_ssid'], 'Other Network')
                self.assertEqual(len(mutations), 1)
                self.assertGreaterEqual(now[0], ready_at)

    def test_roaming_confirmation_remains_bounded_when_ssh_is_lost(self):
        now, mutations = [0], []

        def command(args, timeout, input_text=None):
            if args[-1].endswith(' starlink-off'):
                mutations.append(args[-1])
                return Result(255, stderr='Connection closed by remote host')
            now[0] += 12
            return Result(stdout=SNAPSHOT)

        client = ubnt_wifi.UbntWifiClient(
            command=command, clock=lambda: now[0],
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        )
        with self.assertRaises(ubnt_wifi.UbntUnconfirmedError):
            client.starlink_off()
        self.assertEqual(len(mutations), 1)
        self.assertLessEqual(now[0], 420)

    def test_cli_distinguishes_unconfirmed_outcomes_from_failed_commands(self):
        for error, pending in ((ubnt_wifi.UbntUnconfirmedError('Still switching'), True),
                               (ubnt_wifi.UbntWifiError('Command failed'), False)):
            client = mock.Mock()
            client.starlink_off.side_effect = error
            output = io.StringIO()
            with mock.patch.object(ubnt_wifi, 'UbntWifiClient', return_value=client), \
                    redirect_stdout(output):
                self.assertEqual(ubnt_wifi.main(['--json', 'starlink-off']), 1)
            result = json.loads(output.getvalue())
            self.assertFalse(result['ok'])
            self.assertEqual(result['confirmation_pending'], pending)

    def test_starlink_off_is_sent_before_any_status_read(self):
        snapshot = SNAPSHOT.replace(encoded('denlink'), encoded('Other Network'))
        client, calls = self.recovery_client([Result(), Result(stdout=snapshot)])
        result = client.starlink_off()
        self.assertTrue(calls[0].endswith(' starlink-off'))
        self.assertEqual(len(calls), 2)
        self.assertEqual(result['wifi']['state']['associated_ssid'], 'Other Network')

    def test_starlink_off_does_not_claim_success_while_still_targeting_denlink(self):
        client, calls = self.recovery_client([Result(), Result(stdout=SNAPSHOT.replace('|991|', '|0|'))])
        with self.assertRaises(ubnt_wifi.UbntWifiError):
            client.starlink_off()
        self.assertEqual(sum(c.endswith(' starlink-off') for c in calls), 1)

    def recovery_client(self, results, seconds=15):
        calls = []
        now = [0]
        def command(args, timeout, input_text=None):
            calls.append(args[-1])
            result = results.pop(0) if len(results) > 1 else results[0]
            if isinstance(result, Exception):
                raise result
            return result
        def sleep(seconds):
            now[0] += seconds
        return ubnt_wifi.UbntWifiClient(command=command, clock=lambda: now[0],
                                       sleep=sleep, recovery_seconds=seconds), calls

    def test_disconnect_then_refusal_then_recovery_does_not_repeat_connect(self):
        client, calls = self.recovery_client([
            Result(stdout=SNAPSHOT), Result(255, stderr='Connection closed by remote host'),
            Result(255, stderr='Connection refused'),
            Result(stdout=SNAPSHOT.replace('|no|no|', '|yes|yes|')),
            Result(stdout=SNAPSHOT),
        ])
        result = client.connect('denlink')
        self.assertEqual(result['outcome'], 'radio_connected')
        self.assertEqual(sum(c.endswith('manual-connect-stdin') for c in calls), 1)

    def test_wrong_network_or_zero_ccq_does_not_count_as_recovery(self):
        for snapshot in (SNAPSHOT.replace('|991|', '|0|'),
                         SNAPSHOT.replace('state|' + encoded('denlink'), 'state|' + encoded('Other'))):
            with self.subTest(snapshot=snapshot):
                client, calls = self.recovery_client([
                    Result(stdout=SNAPSHOT), Result(255, stderr='Connection reset'),
                    Result(stdout=snapshot),
                ])
                with self.assertRaises(ubnt_wifi.UbntWifiError):
                    client.connect('denlink')
                self.assertEqual(sum(c.endswith('manual-connect-stdin') for c in calls), 1)

    def test_real_command_or_authentication_errors_are_not_hidden(self):
        for failure in (Result(1, stderr='invalid profile'), Result(255, stderr='Permission denied (publickey).')):
            client, calls = self.recovery_client([Result(stdout=SNAPSHOT), failure])
            with self.assertRaises(ubnt_wifi.UbntWifiError):
                client.connect('denlink')
            self.assertEqual(len(calls), 2)

    def test_successful_change_waits_for_status_service_to_return(self):
        client, calls = self.recovery_client([
            Result(stdout=SNAPSHOT), Result(), Result(255, stderr='Connection refused'),
            Result(stdout=SNAPSHOT),
        ])
        self.assertEqual(client.connect('denlink')['outcome'], 'connected')

    def test_forget_uses_stdin_and_verifies_profile_removed(self):
        calls = []
        def command(args, timeout, input_text=None):
            calls.append((args, input_text))
            if args[-1].endswith('forget-stdin'):
                return Result(stdout='forgot')
            snapshot = SNAPSHOT if len(calls) == 1 else '\n'.join(
                line for line in SNAPSHOT.splitlines() if not line.startswith('profile|')
            )
            return Result(stdout=snapshot)
        result = ubnt_wifi.UbntWifiClient(command=command).forget('denlink')
        self.assertEqual(calls[1][1], 'denlink\n')
        self.assertTrue(calls[1][0][-1].endswith('forget-stdin'))

    def test_connect_uses_fixed_remote_command_and_accepts_captive_portal_state(self):
        calls = []

        def command(args, timeout, input_text=None):
            calls.append((args, timeout, input_text))
            if args[-1].endswith("manual-connect-stdin"):
                return Result(returncode=2, stdout="associated without internet")
            return Result(stdout=SNAPSHOT)

        result = ubnt_wifi.UbntWifiClient(command=command).connect("denlink")

        self.assertEqual(result["outcome"], "associated_no_internet")
        connect_call = calls[1]
        self.assertEqual(
            connect_call[0][-1],
            "/etc/persistent/scripts/wifi_manager.sh manual-connect-stdin",
        )
        self.assertEqual(connect_call[2], "denlink\n")
        self.assertNotIn("denlink", " ".join(connect_call[0]))

    def test_provision_keeps_password_out_of_argv(self):
        calls = []

        def command(args, timeout, input_text=None):
            calls.append((args, timeout, input_text))
            if args[-1].endswith("provision-stdin"):
                return Result(stdout="provisioned")
            snapshot = SNAPSHOT
            if len(calls) > 1:
                snapshot = snapshot.replace(encoded('denlink'), encoded('New Camp'))
            return Result(stdout=snapshot)

        result = ubnt_wifi.UbntWifiClient(command=command).provision(
            "New Camp", "wpa", "00:11:22:33:44:66", "secret-test-password"
        )

        self.assertEqual(result["outcome"], "connected")
        provision_call = calls[1]
        self.assertEqual(
            provision_call[0][-1],
            "/etc/persistent/scripts/wifi_manager.sh provision-stdin",
        )
        self.assertNotIn("secret-test-password", " ".join(provision_call[0]))
        self.assertNotIn("New Camp", " ".join(provision_call[0]))
        self.assertEqual(
            provision_call[2],
            "New Camp\nwpa\n00:11:22:33:44:66\nsecret-test-password\n",
        )

    def test_profile_update_is_fixed_validated_and_keeps_password_out_of_argv(self):
        calls = []

        def command(args, timeout, input_text=None):
            calls.append((args, timeout, input_text))
            if args[-1].endswith("update-profile-stdin"):
                return Result(stdout="updated")
            return Result(stdout=SNAPSHOT)

        result = ubnt_wifi.UbntWifiClient(command=command).update_profile(
            "denlink",
            "replacement-password",
            "00:11:22:33:44:66",
            18,
            "ewma_ht",
            False,
            4,
            False,
        )

        update_call = calls[1]
        self.assertEqual(
            update_call[0][-1],
            "/etc/persistent/scripts/wifi_manager.sh update-profile-stdin",
        )
        self.assertNotIn("replacement-password", " ".join(update_call[0]))
        self.assertEqual(
            update_call[2],
            "denlink\nchange\nreplacement-password\n00:11:22:33:44:66\n18\newma_ht\ndisabled\n4\nno\n",
        )

    def test_profile_update_can_keep_password_and_rejects_unsafe_values(self):
        calls = []

        def command(args, timeout, input_text=None):
            calls.append((args, timeout, input_text))
            return Result(stdout=SNAPSHOT)

        client = ubnt_wifi.UbntWifiClient(command=command)
        client.update_profile("denlink", "", "", 21, "atheros", True, 15, False)
        self.assertIn("\nkeep\n\n\n21\natheros\nenabled\n15\nno\n", calls[1][2])
        invalid = (
            ("denlink", "short", "", 21, "atheros", True, 15, False),
            ("denlink", "", "invalid", 21, "atheros", True, 15, False),
            ("denlink", "", "", 24, "atheros", True, 15, False),
            ("denlink", "", "", 21, "unknown", True, 15, False),
            ("denlink", "", "", 21, "atheros", True, 16, False),
        )
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(ubnt_wifi.UbntWifiError):
                client.update_profile(*values)

    def test_rejects_unsupported_or_unsafe_new_network_values(self):
        client = ubnt_wifi.UbntWifiClient(command=lambda *args, **kwargs: Result())
        invalid = (
            ("bad/name", "wpa", "00:11:22:33:44:55", "password1"),
            ("network", "wep", "00:11:22:33:44:55", "password1"),
            ("network", "wpa", "not-a-bssid", "password1"),
            ("network", "wpa", "00:11:22:33:44:55", "short"),
            ("network", "none", "00:11:22:33:44:55", "not-empty"),
        )
        for values in invalid:
            with self.subTest(values=values), self.assertRaises(ubnt_wifi.UbntWifiError):
                client.provision(*values)

    def test_timeout_is_reported_without_command_output(self):
        def command(args, timeout, input_text=None):
            raise subprocess.TimeoutExpired(args, timeout)

        with self.assertRaises(ubnt_wifi.UbntWifiError):
            ubnt_wifi.UbntWifiClient(command=command).scan()


class AbortTests(unittest.TestCase):
    def test_abort_signal_defers_until_connect_finishes_then_resumes(self):
        calls = []

        class FakeClient:
            def connect(self, profile):
                calls.append(("connect", profile))
                ubnt_wifi._request_abort(None, None)
                return {"message": "connected", "wifi": {"version": 1}}

            def resume(self):
                calls.append(("resume", None))
                return {
                    "message": "automatic selection resumed",
                    "wifi": {"version": 1},
                }

        output = io.StringIO()
        with (
            mock.patch.object(ubnt_wifi, "UbntWifiClient", return_value=FakeClient()),
            mock.patch("sys.stdin", io.StringIO(json.dumps({"profile": "denlink"}))),
            redirect_stdout(output),
        ):
            returncode = ubnt_wifi.main(["--json", "connect"])

        payload = json.loads(output.getvalue())
        self.assertEqual(returncode, 0)
        self.assertTrue(payload["aborted"])
        self.assertEqual(calls, [("connect", "denlink"), ("resume", None)])


if __name__ == "__main__":
    unittest.main()
