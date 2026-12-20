"""EDID consensus for online target-model displays."""
import unittest

from cab_dimmer import model, runtime


BUILT_IN = model.DisplayInfo(1, "Built-in Retina Display", True, 1552, 41055, 0)
DISPLAY = model.DisplayInfo(
    2, model.MONITOR_NAME, False, model.MONITOR_VENDOR, model.MONITOR_MODEL, 1
)
MIRROR = model.DisplayInfo(
    3, model.MIRROR_NAME, False, model.MONITOR_VENDOR, model.MONITOR_MODEL, 2
)


def edid(serial):
    return (model.MONITOR_VENDOR, model.MONITOR_MODEL, serial)


class EdidConsensusTests(unittest.TestCase):
    def reading(self, displays, serials):
        return model.with_edid_serials(
            [BUILT_IN, *displays], [edid(serial) for serial in serials]
        )

    def test_matching_consensus_identifies_both_displays_including_mirror(self):
        paired = self.reading([DISPLAY, MIRROR], [model.MONITOR_SERIAL] * 2)
        reliable = runtime.reliable_displays(lambda: paired)
        self.assertEqual([d.edid_serial for d in reliable[1:]],
                         [model.MONITOR_SERIAL, model.MONITOR_SERIAL])
        self.assertEqual(model.matching_snapshot(reliable), frozenset({DISPLAY.key, MIRROR.key}))
        self.assertEqual(model.matching_monitor_names(reliable),
                         [model.MONITOR_NAME, f"{model.MONITOR_NAME} ({model.MIRROR_NAME})"])

    def test_other_uniform_serial_is_reliable_but_never_matches(self):
        paired = self.reading([DISPLAY, MIRROR], ["OTHER123", "OTHER123"])
        reliable = runtime.reliable_displays(lambda: paired)
        self.assertEqual([d.edid_serial for d in reliable[1:]], ["OTHER123", "OTHER123"])
        self.assertEqual(model.matching_snapshot(reliable), frozenset())
        self.assertEqual(model.matching_monitor_names(reliable), [])

    def test_disagreement_or_record_count_mismatch_is_unreliable(self):
        for serials in (
            [model.MONITOR_SERIAL, "OTHER123"],
            [],
            [model.MONITOR_SERIAL],
            [model.MONITOR_SERIAL] * 3,
        ):
            with self.subTest(serials=serials):
                paired = self.reading([DISPLAY, MIRROR], serials)
                self.assertTrue(model.target_identity_unknown(paired))
                with self.assertRaises(runtime.UnreliableReading):
                    runtime.reliable_displays(lambda: paired)

    def test_empty_and_whitespace_serials_are_unreliable_even_for_singleton(self):
        for displays in ([DISPLAY], [DISPLAY, MIRROR]):
            for serial in ("", "   ", "\t\n"):
                with self.subTest(count=len(displays), serial=serial):
                    paired = self.reading(displays, [serial] * len(displays))
                    self.assertTrue(model.target_identity_unknown(paired))
                    with self.assertRaises(runtime.UnreliableReading):
                        runtime.reliable_displays(lambda: paired)


if __name__ == "__main__":
    unittest.main()
