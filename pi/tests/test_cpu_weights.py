"""CPU priority contract: batch units yield and the user manager outranks ssh."""

import unittest
from pathlib import Path

from pi.tests.unit_contract import parse_directives

SERVICES = Path(__file__).resolve().parents[1] / "services"
# Long-running monitors keep a plain Nice= without a weight; every oneshot with a
# positive Nice= is a batch job that must yield between cgroups.
BATCH_WEIGHT = "5"
USER_MANAGER_DROPIN = SERVICES / "user@1000.service.d" / "cpu-weight.conf"


class CpuWeightTests(unittest.TestCase):
    def test_every_niced_oneshot_unit_carries_a_low_cpu_weight(self):
        checked = []
        for path in sorted(SERVICES.glob("*.service")):
            directives = parse_directives(path.read_text())
            nice = int(directives.get("Nice", ["0"])[0])
            if nice <= 0 or directives.get("Type") != ["oneshot"]:
                continue
            checked.append(path.name)
            self.assertEqual(directives.get("CPUWeight"), [BATCH_WEIGHT], path.name)
        self.assertIn("vanpi-time-machine-icloud.service", checked)
        self.assertIn("vanpi-icloud-backup.service", checked)

    def test_user_manager_outranks_default_weight_ssh_sessions(self):
        directives = parse_directives(USER_MANAGER_DROPIN.read_text())
        self.assertEqual(directives["CPUWeight"], ["1000"])


if __name__ == "__main__":
    unittest.main()
