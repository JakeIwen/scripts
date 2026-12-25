"""Plug detection and monitor matching of the cab dimmer."""
import unittest

from cab_dimmer import runtime
from macbook.tests.cab_dimmer_support import (
    dimmer,
    SERIAL,
    TARGET_ONE,
    TARGET_TWO,
    BUILT_IN,
    TV,
)


class PlugTrackerTests(unittest.TestCase):
    def setUp(self):
        self.empty = dimmer.matching_snapshot([BUILT_IN])
        self.one = dimmer.matching_snapshot([BUILT_IN, TARGET_ONE])
        self.two = dimmer.matching_snapshot([BUILT_IN, TARGET_ONE, TARGET_TWO])

    def test_starting_snapshot_is_only_a_baseline(self):
        tracker = dimmer.PlugTracker(self.one)
        self.assertFalse(tracker.evaluate(self.one, 0, fallback=True))

    def test_a_display_appearing_fires_once(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 3)
        self.assertFalse(tracker.evaluate(self.one, 2.9))
        self.assertTrue(tracker.evaluate(self.one, 3))
        self.assertFalse(tracker.evaluate(self.one, 23, fallback=True))

    def test_two_displays_appearing_within_one_window_fire_once(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 3)
        tracker.schedule(1, 3)
        self.assertFalse(tracker.evaluate(self.two, 3))
        self.assertTrue(tracker.evaluate(self.two, 4))
        self.assertFalse(tracker.evaluate(self.two, 24, fallback=True))

    def test_removal_then_readd_fires_again(self):
        tracker = dimmer.PlugTracker(self.one)
        tracker.schedule(0, 1)
        self.assertFalse(tracker.evaluate(self.empty, 1))
        tracker.schedule(2, 1)
        self.assertTrue(tracker.evaluate(self.one, 3))

    def test_repeated_callbacks_push_the_deadline(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 3)
        tracker.schedule(2.5, 3)
        self.assertFalse(tracker.evaluate(self.one, 3))
        self.assertFalse(tracker.evaluate(self.one, 5.4))
        self.assertTrue(tracker.evaluate(self.one, 5.5))

    def test_sleep_then_wake_with_same_set_does_not_fire(self):
        tracker = dimmer.PlugTracker(self.one)
        tracker.will_sleep()
        self.assertFalse(tracker.evaluate(self.empty, 100, fallback=True))
        tracker.did_wake(100, 3)
        self.assertFalse(tracker.evaluate(self.one, 104.9))
        self.assertFalse(tracker.evaluate(self.one, 105))

    def test_sleep_then_wake_with_extra_display_fires(self):
        tracker = dimmer.PlugTracker(self.one)
        tracker.will_sleep()
        tracker.did_wake(100, 3)
        self.assertTrue(tracker.evaluate(self.two, 105))

    def test_nonmatching_external_display_never_fires(self):
        tracker = dimmer.PlugTracker(self.empty)
        tracker.schedule(0, 1)
        snapshot = dimmer.matching_snapshot([BUILT_IN, TV])
        self.assertFalse(tracker.evaluate(snapshot, 1))


class DisplayMatchingTests(unittest.TestCase):
    def test_monitors_match_by_edid_identity_not_screen_name(self):
        renamed = dimmer.DisplayInfo(5, "Some other name", False, 12462, 26280, 3, edid_serial=SERIAL)
        lookalike = dimmer.DisplayInfo(6, "Q24h-10", False, 19501, 1, 4, edid_serial=SERIAL)
        self.assertEqual(dimmer.matching_snapshot([renamed, lookalike]), frozenset({renamed.key}))

    def test_only_the_pinned_unit_matches(self):
        other_unit = dimmer.DisplayInfo(5, "Q24h-10", False, 12462, 26280, 3, edid_serial="V1ABCDEF")
        unpaired = dimmer.DisplayInfo(6, "Q24h-10", False, 12462, 26280, 4)
        self.assertEqual(dimmer.matching_snapshot([other_unit, unpaired]), frozenset())

    def test_edid_serial_pairs_with_the_one_display_of_its_model(self):
        bare = dimmer.DisplayInfo(3, "Q24h-10", False, 12462, 26280, 2)
        builtin = dimmer.DisplayInfo(1, "Built-in Retina Display", True, 1552, 41055, 0)
        paired = dimmer.with_edid_serials(
            [builtin, bare, TV], [(1552, 41055, ""), (12462, 26280, SERIAL)])
        self.assertEqual([d.edid_serial for d in paired], ["", SERIAL, None])
        self.assertEqual(dimmer.matching_snapshot(paired), frozenset({bare.key}))

    def test_identical_models_with_different_serials_stay_unpaired(self):
        first = dimmer.DisplayInfo(3, "Q24h-10 (1)", False, 12462, 26280, 2)
        second = dimmer.DisplayInfo(4, "Q24h-10 (2)", False, 12462, 26280, 3)
        paired = dimmer.with_edid_serials(
            [first, second], [(12462, 26280, SERIAL), (12462, 26280, "V1ABCDEF")])
        self.assertEqual([d.edid_serial for d in paired], [None, None])
        self.assertTrue(dimmer.target_identity_unknown(paired))

    def test_builtin_display_never_enters_snapshot(self):
        builtin_with_target_ids = dimmer.DisplayInfo(5, "Q24h-10", True, 12462, 26280, 3, edid_serial=SERIAL)
        self.assertEqual(dimmer.matching_snapshot([builtin_with_target_ids]), frozenset())

    def test_turning_mirroring_off_is_not_a_plug_in(self):
        # A mirrored monitor has no NSScreen name; when mirroring stops it gains one.
        edids = [(12462, 26280, SERIAL)]
        mirrored = dimmer.with_edid_serials(
            [BUILT_IN, dimmer.DisplayInfo(2, dimmer.MIRROR_NAME, False, 12462, 26280, 1)], edids)
        extended = dimmer.with_edid_serials(
            [BUILT_IN, dimmer.DisplayInfo(2, "Q24h-10", False, 12462, 26280, 1)], edids)
        tracker = dimmer.PlugTracker(dimmer.matching_snapshot(mirrored))
        self.assertTrue(dimmer.matching_snapshot(mirrored))
        tracker.schedule(0, 3)
        self.assertFalse(tracker.evaluate(dimmer.matching_snapshot(extended), 3))

    def test_mirror_is_labelled_with_the_monitor_name(self):
        mirrored = dimmer.DisplayInfo(2, dimmer.MIRROR_NAME, False, 12462, 26280, 1, edid_serial=SERIAL)
        self.assertEqual(dimmer.matching_monitor_names([TARGET_TWO, mirrored]), ["Q24h-10 (2)", "Q24h-10 (mirror)"])

    def test_matching_monitor_names_are_sorted(self):
        self.assertEqual(
            dimmer.matching_monitor_names([TARGET_TWO, BUILT_IN, TARGET_ONE]),
            ["Q24h-10 (1)", "Q24h-10 (2)"],
        )


class UnknownIdentityTests(unittest.TestCase):
    """A target-model monitor whose EDID is unreadable never moves the baseline."""

    BARE = dimmer.DisplayInfo(3, "Q24h-10", False, 12462, 26280, 2)

    def reading(self, edids):
        return dimmer.with_edid_serials([BUILT_IN, self.BARE], edids)

    def test_missing_edid_reading_is_unreliable_not_absent(self):
        unknown = self.reading([])
        self.assertTrue(dimmer.target_identity_unknown(unknown))
        with self.assertRaises(runtime.UnreliableReading):
            runtime.reliable_displays(lambda: unknown)
        self.assertFalse(dimmer.target_identity_unknown(self.reading([(12462, 26280, "OTHER")])))
        self.assertFalse(dimmer.target_identity_unknown([BUILT_IN, TV]))

    def test_known_then_unknown_then_known_does_not_fire(self):
        known = self.reading([(12462, 26280, SERIAL)])
        tracker = dimmer.PlugTracker(dimmer.matching_snapshot(runtime.reliable_displays(lambda: known)))
        tracker.schedule(0, 1)
        with self.assertRaises(runtime.UnreliableReading):  # the watch loop abandons this check
            runtime.reliable_displays(lambda: self.reading([]))
        tracker.abandon_pending_check()
        self.assertFalse(tracker.evaluate(dimmer.matching_snapshot(known), 20, fallback=True))

    def test_initial_reading_retries_until_reliable_and_logs_each_reason_once(self):
        known = self.reading([(12462, 26280, SERIAL)])
        readings = iter([OSError("ioreg timed out"), OSError("ioreg timed out"),
                         self.reading([]), known])

        def online():
            item = next(readings)
            if isinstance(item, Exception):
                raise item
            return item

        logged, slept = [], []
        result = runtime.initial_displays(online, logged.append, sleep=slept.append,
                                          retry_seconds=2)
        self.assertEqual(result, known)
        self.assertEqual(slept, [2, 2, 2])
        self.assertEqual(len(logged), 2)
        self.assertIn("OSError: ioreg timed out", logged[0])
        self.assertIn("UnreliableReading", logged[1])


class PlugTrackerPendingTests(unittest.TestCase):
    def test_pending_lasts_from_a_callback_until_the_settled_check(self):
        tracker = dimmer.PlugTracker(frozenset())
        self.assertFalse(tracker.pending)
        tracker.schedule(0.0, 3.0)
        self.assertTrue(tracker.pending)
        tracker.evaluate(frozenset(), 3.0)
        self.assertFalse(tracker.pending)


if __name__ == "__main__":
    unittest.main()
