"""Antenna re-read and event-cap behaviour that keeps each recorder tick cheap."""

import os
import sqlite3
import subprocess
import unittest
from unittest import mock

from pi.scripts.network_recorder import Store
from pi.scripts.network_recorder.collector import Collector
from pi.scripts.network_recorder import collector as collector_module
from pi.tests.network import test_network_flight_recorder as acceptance
from pi.tests.network.test_network_flight_recorder import BASE, path_message


class RecorderIngestCostTests(unittest.TestCase):
    setUp = acceptance.RecorderAcceptanceTests.setUp
    event = acceptance.RecorderAcceptanceTests.event
    report = acceptance.RecorderAcceptanceTests.report

    def poll_antenna(self, collector, lines, uptime, at, boot="antenna-boot-one"):
        """Poll one synthetic snapshot; return how many lines were parsed."""
        snapshot = "\n".join([boot, str(uptime)] + lines) + "\n"
        with mock.patch.object(collector_module.subprocess, "run",
                               return_value=subprocess.CompletedProcess([], 0, snapshot, "")), \
                mock.patch.object(collector_module.time, "time", return_value=BASE + at), \
                mock.patch.object(collector_module, "parse_ubnt", wraps=collector_module.parse_ubnt) as parse:
            collector.antenna()
        return parse.call_count

    def test_changed_antenna_log_parses_only_new_lines_and_keeps_the_same_rows(self):
        a, b, c, d = (f"uptime={second} connection failed marker={name}"
                      for second, name in ((10, "a"), (20, "b"), (30, "c"), (200, "d")))
        # (lines, uptime, receipt offset, boot, lines that need parsing)
        polls = [
            ([a, b, b], 100, 100, "one", 3),
            ([a, b, b, c], 160, 160, "one", 1),
            ([b, c], 220, 220, "one", 0),          # head rotated away
            ([b, c, b, d], 190, 280, "one", 2),    # anchor moved; d is still ahead of uptime
            ([b, c, b, d], 250, 340, "one", 0),    # unchanged snapshot
            ([b, c, b, d, a], 260, 350, "one", 2), # d is read again; a returns
            ([b, c, b, d, a], 260, 500, "two", 5),
        ]
        reference = Store(os.path.join(self.directory.name, "reference.sqlite3"))
        self.addCleanup(reference.close)
        cached = Collector(self.store, ubnt_target="fixture-antenna")
        for lines, uptime, at, boot, expected in polls:
            self.assertEqual(self.poll_antenna(cached, lines, uptime, at, boot), expected, lines)
            # A collector with no memory parses the whole snapshot every time.
            self.poll_antenna(Collector(reference, ubnt_target="fixture-antenna"), lines, uptime, at, boot)

        def rows(store):
            return sorted(tuple(row) for row in store.db.execute(
                "SELECT fingerprint,time,message,boot_id,provenance FROM events"))

        self.assertEqual(rows(self.store), rows(reference))
        self.assertEqual(len(rows(self.store)), 10)

    def test_failed_antenna_ingest_is_parsed_again(self):
        collector = Collector(self.store, ubnt_target="fixture-antenna")
        lines = ["uptime=10 connection failed marker=a"]
        with mock.patch.object(self.store, "ingest", side_effect=sqlite3.OperationalError("full")):
            with self.assertRaises(sqlite3.OperationalError):
                self.poll_antenna(collector, lines, 100, 100)
        self.assertEqual(self.poll_antenna(collector, lines, 160, 160), 1)
        self.assertEqual(self.report(now=BASE + 160)["counts"]["events"], 1)
        lines.append("uptime=20 connection failed marker=b")
        self.assertEqual(self.poll_antenna(collector, lines, 220, 220), 1)

    def test_event_cap_holds_without_counting_the_table_on_every_ingest(self):
        self.store.close()
        self.store = Store(self.path, max_events=200)
        statements = []
        self.store.db.set_trace_callback(statements.append)

        def add(first, number):
            self.store.ingest([self.event(second, "clientwan-path", path_message())
                               for second in range(first, first + number)])
            return self.store.db.execute("SELECT count(*) FROM events WHERE 1").fetchone()[0]

        for first in range(10):
            add(first, 1)
        self.assertLessEqual(statements.count("SELECT count(*) FROM events"), 1)
        for first in range(10, 400, 13):
            self.assertLessEqual(add(first, 13), 200)
        self.assertGreaterEqual(add(400, 1), 198)
        # A reopened store learns the existing total before trusting its own.
        self.store.close()
        self.store = Store(self.path, max_events=200)
        self.assertLessEqual(add(500, 50), 200)


if __name__ == "__main__":
    unittest.main()
