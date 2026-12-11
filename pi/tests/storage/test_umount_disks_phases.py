from __future__ import annotations

import unittest

from ._umount_phase_support import (
    SOURCE,
    ParentCheck,
    Result,
    Resolution,
    Scenario,
    _run_scenario,
    _select_bash,
)


def attached(
    *,
    device: str = "/dev/sdz1",
    parent: str = "/dev/sdz",
    mounts: str = "",
) -> Resolution:
    return Resolution(device=device, parent=parent, mounts=mounts)


MOUNTED = attached(mounts="/mnt/movingparts")
UNMOUNTED = attached()


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        "dry_run_mounted",
        args=("--dry-run", "movingparts"),
        resolutions={"movingparts": (MOUNTED,)},
    ),
    Scenario(
        "preflight_multi_label_failure_prevents_mutation",
        args=("--all",),
        mount_labels=("movingparts", "bigboi"),
        manual_mount_labels=(),
        resolutions={
            "movingparts": (MOUNTED,),
            "bigboi": (attached(device="/dev/sdy1", parent="/dev/sdy", mounts="/mnt/wrong"),),
        },
    ),
    Scenario(
        "samba_drain_failure",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        samba_drain=Result(3, "drain refused"),
    ),
    Scenario(
        "backup_abort_failure",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        abort_backup=Result(1, "abort refused"),
    ),
    Scenario(
        "samba_close_failure_generic",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        samba_close=Result(4, "close failed without structured detail"),
    ),
    Scenario(
        "emergency_samba_fallback_failure",
        args=("--spindown", "--emergency"),
        hdd_labels=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        samba_close=Result(4, "scoped close failed"),
        emergency_samba=Result(1, "global stop failed"),
    ),
    Scenario(
        "qbit_failure_continues",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        qbit_stop=Result(1),
        unmounts={"/mnt/movingparts": (Result(),)},
        findmnt_sources={"/dev/sdz1": (Result(1),)},
    ),
    Scenario(
        "old_policy_without_qbittorrent_helper",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        old_policy=True,
    ),
    Scenario(
        "unmount_failure_continues_independent_disk",
        args=("--all",),
        mount_labels=("movingparts", "bigboi"),
        manual_mount_labels=(),
        resolutions={
            "movingparts": (MOUNTED,),
            "bigboi": (attached(device="/dev/sdy1", parent="/dev/sdy", mounts="/mnt/bigboi"),),
        },
        unmounts={
            "/mnt/movingparts": (Result(32, "busy one"), Result(32, "busy two")),
            "/mnt/bigboi": (Result(),),
        },
        findmnt_sources={
            "/dev/sdz1": (Result(0, "/mnt/movingparts"), Result(0, "/mnt/movingparts")),
            "/dev/sdy1": (Result(1),),
        },
        holder_summaries={
            "/mnt/movingparts": ("pi 333 f.... first", "pi 444 f.... final"),
        },
    ),
    Scenario(
        "post_unmount_still_mounted",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        unmounts={"/mnt/movingparts": (Result(),)},
        findmnt_sources={"/dev/sdz1": (Result(0, "/mnt/movingparts"),)},
    ),
    Scenario(
        "post_unmount_discovery_error",
        args=("movingparts",),
        resolutions={"movingparts": (MOUNTED,)},
        unmounts={"/mnt/movingparts": (Result(),)},
        findmnt_sources={"/dev/sdz1": (Result(2, "findmnt unavailable"),)},
    ),
    Scenario(
        "spindown_success",
        args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)},
    ),
    Scenario(
        "spindown_fallback_success", args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)},
        smart_checks={"/dev/sdz": (Result(),) * 5 + (Result(99),)},
    ),
    Scenario(
        "spindown_still_active", args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)},
        smart_checks={"/dev/sdz": (Result(),)},
    ),
    Scenario(
        "spindown_unknown", args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)},
        smart_checks={"/dev/sdz": (Result(98),)},
    ),
    Scenario(
        "spindown_smart_absent", args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)}, smart_available=False,
    ),
    Scenario(
        "spindown_identity_changed", args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED,)},
        identities={"movingparts": (Result(output="123"), Result(output="456"))},
        smart_checks={"/dev/sdz": (Result(),)},
    ),
    Scenario(
        "spindown_probe_timeout_next_disk", args=("--spindown",),
        hdd_labels=("movingparts", "bigboi"),
        resolutions={"movingparts": (UNMOUNTED,), "bigboi": (attached(device="/dev/sdy1", parent="/dev/sdy"),)},
        smart_checks={"/dev/sdz": (Result(124),)},
    ),
    Scenario(
        "spindown_shared_parent_failure", args=("--spindown",),
        hdd_labels=("movingparts", "bigboi"),
        resolutions={"movingparts": (UNMOUNTED,), "bigboi": (attached(device="/dev/sdz2"),)},
        smart_checks={"/dev/sdz": (Result(),)},
    ),
    Scenario(
        "spindown_mapping_changed",
        args=("--spindown", "movingparts"),
        resolutions={
            "movingparts": (
                UNMOUNTED,
                attached(device="/dev/sdy1", parent="/dev/sdy"),
            ),
        },
    ),
    Scenario(
        "spindown_remounted",
        args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, MOUNTED)},
    ),
    Scenario(
        "spindown_other_partition_mounted",
        args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)},
        parent_checks={
            "/dev/sdz": ParentCheck(
                1,
                "refusing to spin down /dev/sdz: /dev/sdz2 is still mounted at /mnt/other",
            ),
        },
    ),
    Scenario(
        "hd_idle_zero_with_diagnostic",
        args=("--spindown", "movingparts"),
        resolutions={"movingparts": (UNMOUNTED, UNMOUNTED)},
        hd_idle={"/dev/sdz": Result(0, "unexpected diagnostic")},
    ),
    Scenario(
        "all_unknown_mount",
        args=("--all",),
        mount_labels=("movingparts",),
        manual_mount_labels=(),
        all_mounts=Result(0, "/dev/sdx1 /mnt/unknown"),
        report_mounts=Result(0, "/dev/sdx1 /mnt/unknown"),
    ),
    Scenario(
        "all_unknown_mount_label_success",
        args=("--all",),
        mount_labels=(),
        manual_mount_labels=(),
        all_mounts=Result(0, "/dev/sdx1 /mnt/unknown"),
        blkid=Result(0, "unknown"),
    ),
    Scenario(
        "all_unknown_mount_label_timeout",
        args=("--all",),
        mount_labels=(),
        manual_mount_labels=(),
        all_mounts=Result(0, "/dev/sdx1 /mnt/unknown"),
        blkid=Result(124),
    ),
    Scenario(
        "all_final_discovery_failure",
        args=("--all",),
        mount_labels=("movingparts",),
        manual_mount_labels=(),
        all_mounts=Result(2, "findmnt final failure"),
    ),
)


class PhaseSafetyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.bash, _version = _select_bash()

    def spindown(self, **options):
        return _run_scenario(SOURCE, self.bash, Scenario(
            "ata_recheck", args=("--spindown", "movingparts"),
            resolutions={"movingparts": (UNMOUNTED,)}, **options,
        ))

    def test_rejected_ata_command_needs_a_poll_verdict(self):
        for poll_status in (0, 99, 4, 124):
            with self.subTest(poll_status=poll_status):
                actual = self.spindown(
                    smart_checks={"/dev/sdz": (Result(),) * 5 + (Result(poll_status),)},
                    smart_standby={"/dev/sdz": Result(4)},
                )
                trace = actual["trace"]
                self.assertIn("smart-standby:/dev/sdz:status=4", trace)
                self.assertIn(f"smart-check:/dev/sdz:6:status={poll_status}", trace)
                self.assertNotIn("resolve:", trace.split("hd-idle:", 1)[1])
                self.assertEqual(actual["returncode"], 1 if poll_status == 0 else 0)
                if poll_status == 0:
                    self.assertIn("still spinning after hd-idle and ATA standby", actual["stderr"])
                    self.assertNotIn("write-state:", trace)
                else:
                    self.assertIn("write-state:movingparts:/dev/sdz1 /dev/sdz 123", trace)
                    if poll_status == 99:
                        self.assertIn("after ATA fallback", actual["stdout"])
                    else:
                        self.assertIn("power mode could not be verified", actual["stdout"])
                        self.assertNotIn("ERROR:", actual["stderr"])

    def test_ata_guard_observes_standby_without_a_second_poll(self):
        actual = self.spindown(
            smart_checks={"/dev/sdz": (Result(),)}, smart_standby={"/dev/sdz": Result(99)},
        )
        self.assertEqual(actual["returncode"], 0)
        self.assertIn("smart-standby:/dev/sdz:status=99", actual["trace"])
        self.assertNotIn("smart-check:/dev/sdz:6:", actual["trace"])
        self.assertIn("write-state:", actual["trace"])

    def test_ata_recheck_catches_a_sibling_partition(self):
        for number, fstype, source in (
            ("8:242", "ext4", "/dev/disk/by-label/sibling"),
            ("0:42", "btrfs", "/dev/sdz2"),
            ("0:42", "btrfs", r"/dev/disk/by-label/sibling\040btrfs"),
        ):
            with self.subTest(number=number, source=source):
                actual = self.spindown(
                    smart_checks={"/dev/sdz": (Result(),)},
                    ata_mountinfo=f"25 24 {number} /subvol /mnt/sibling rw shared:2 - {fstype} {source} rw\n",
                )
                self.assertEqual(actual["returncode"], 1)
                self.assertIn("ata-topology:/dev/sdz", actual["trace"])
                self.assertIn("still mounted at /mnt/sibling", actual["stderr"])
                self.assertNotIn("resolve:", actual["trace"].split("hd-idle:", 1)[1])
                self.assertNotIn("smart-standby:", actual["trace"])
                self.assertNotIn("write-state:", actual["trace"])

    def test_lost_mapping_before_hd_idle_refuses_spindown(self):
        actual = self.spindown(identities={"movingparts": (Result(1),)})
        self.assertEqual(actual["returncode"], 1)
        self.assertIn("cannot verify non-probing spindown mapping", actual["stderr"])
        self.assertNotIn("hd-idle:", actual["trace"])
        self.assertNotIn("smart-check:", actual["trace"])
        self.assertNotIn("smart-standby:", actual["trace"])
        self.assertNotIn("write-state:", actual["trace"])

    def test_missing_pre_hd_idle_identity_allows_hd_idle_but_not_ata_or_a_marker(self):
        for later_diskseq in ("", "456"):
            with self.subTest(later_diskseq=later_diskseq):
                actual = self.spindown(
                    identities={"movingparts": (Result(), Result(output=later_diskseq))},
                    smart_checks={"/dev/sdz": (Result(),)},
                )
                self.assertIn("hd-idle:/dev/sdz:status=0", actual["trace"])
                self.assertIn("smart-check:/dev/sdz:5:status=0", actual["trace"])
                self.assertIn("no pre-hd-idle identity for ATA fallback", actual["stdout"])
                self.assertNotIn("still spinning", actual["stderr"])
                self.assertNotIn("smart-standby:", actual["trace"])
                self.assertNotIn("write-state:", actual["trace"])
                self.assertEqual(actual["returncode"], 1)  # The marker writer refused.

    def test_diskseq_change_during_polls_cannot_certify_replacement(self):
        actual = self.spindown(identities={
            "movingparts": (Result(output="123"), Result(output="456")),
        })
        self.assertIn("smart-check:/dev/sdz:1:status=99", actual["trace"])
        self.assertIn("identity changed while recording spindown state", actual["stderr"])
        self.assertNotIn("write-state:", actual["trace"])
        self.assertEqual(actual["returncode"], 1)

    def test_ata_requires_budget_for_the_kill_grace(self):
        actual = self.spindown(
            smart_checks={"/dev/sdz": (Result(),)}, smart_budget_elapsed=15,
        )
        self.assertEqual(actual["returncode"], 0)
        self.assertIn("smart-check:/dev/sdz:5:status=0", actual["trace"])
        self.assertIn("power mode could not be verified", actual["stdout"])
        self.assertNotIn("smart-standby:", actual["trace"])

def _make_case_test(scenario: Scenario):
    def test(self: PhaseSafetyTests) -> None:
        actual = _run_scenario(SOURCE, self.bash, scenario)
        successful = {"dry_run_mounted", "qbit_failure_continues", "spindown_success", "spindown_fallback_success", "spindown_unknown", "spindown_smart_absent", "spindown_probe_timeout_next_disk"}
        self.assertEqual(actual["returncode"], 0 if scenario.name in successful else 1)
        trace = actual["trace"]
        events = trace.splitlines()
        if scenario.name.startswith("all_unknown_mount"):
            self.assertIn(f"blkid:/dev/sdx1:status={scenario.blkid.status}", events)
            if scenario.blkid.status == 0:
                self.assertIn("unmount it first: s umount_disks unknown", actual["stderr"])
            else:
                self.assertIn("/dev/sdx1 is still mounted at /mnt/unknown; unmount it first", actual["stderr"])
                self.assertNotIn("s umount_disks", actual["stderr"])
        if scenario.name in {"spindown_identity_changed", "spindown_probe_timeout_next_disk", "spindown_shared_parent_failure"}:
            self.assertIn("hd-idle:/dev/sdz:status=0:output=none", events)
            if scenario.name == "spindown_identity_changed":
                self.assertIn("identity changed before ATA standby", actual["stderr"])
                self.assertNotIn("smart-standby:", trace)
                self.assertNotIn("write-state:", trace)
            elif scenario.name == "spindown_probe_timeout_next_disk":
                self.assertIn("smart-check:/dev/sdz:1:status=124", events)
                self.assertIn("hd-idle:/dev/sdy:status=0:output=none", events)
            else:
                self.assertEqual(trace.count("hd-idle:/dev/sdz:"), 1)
                self.assertNotIn("write-state:", trace)
                self.assertIn("still spinning after hd-idle", actual["stderr"])
        elif scenario.name in {"spindown_success", "spindown_fallback_success", "spindown_still_active", "spindown_unknown", "spindown_smart_absent"}:
            self.assertIn("hd-idle:/dev/sdz:status=0:output=none", events)
            self.assertLess(events.index("abort-backup:normal"),
                            events.index("hd-idle:/dev/sdz:status=0:output=none"))
            if scenario.name == "spindown_success":
                self.assertIn("smart-check:/dev/sdz:1:status=99", events)
                self.assertNotIn("smart-standby:", trace)
            elif scenario.name == "spindown_fallback_success":
                self.assertIn("smart-standby:/dev/sdz:status=0", events)
                self.assertIn("after ATA fallback", actual["stdout"])
            elif scenario.name == "spindown_still_active":
                self.assertIn("still spinning after hd-idle and ATA standby", actual["stderr"])
                self.assertNotIn("write-state:", trace)
            else:
                self.assertIn("power mode could not be verified", actual["stdout"])
                self.assertNotIn("smart-standby:", trace)
            if scenario.name != "spindown_still_active":
                self.assertIn("write-state:", trace)
            if scenario.name == "spindown_smart_absent":
                self.assertNotIn("smart-check:", trace)
        elif scenario.name == "hd_idle_zero_with_diagnostic":
            self.assertIn("hd-idle:/dev/sdz:status=0:output=unexpected diagnostic", events)
            self.assertNotIn("write-state:", trace)
        else:
            self.assertNotIn("hd-idle:", trace)
        if scenario.old_policy:
            self.assertIn("lacks disk_policy_needs_qbittorrent_stopped", actual["stderr"])
            self.assertNotIn("qbit", trace)
        if scenario.name == "qbit_failure_continues":
            required = ("samba:drain:movingparts", "abort-backup:normal",
                        "samba:close:movingparts", "sync:/mnt/movingparts",
                        "unmount:/mnt/movingparts:1:status=0")
            positions = [events.index(event) for event in required]
            self.assertEqual(positions, sorted(positions))
        elif scenario.name == "unmount_failure_continues_independent_disk":
            self.assertIn("unmount:/mnt/bigboi:1:status=0", events)
        elif not scenario.name.startswith("post_unmount_"):
            self.assertNotIn("unmount:", trace)

    test.__name__ = f"test_{scenario.name}"
    test.__doc__ = f"Preserve the disk-safety outcome for {scenario.name}."
    return test


for _index, _scenario in enumerate(SCENARIOS, 1):
    setattr(
        PhaseSafetyTests,
        f"test_{_index:02d}_{_scenario.name}",
        _make_case_test(_scenario),
    )


if __name__ == "__main__":
    unittest.main()
