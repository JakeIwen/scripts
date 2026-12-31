"""Deferred 'not ready' exit status, give-up window and add-agent jobs.

A fake `claude` on PATH prints canned JSON and the ntfy topics are loopback
servers, so no real session or topic is used.
"""
import datetime
import json
from pathlib import Path
import stat
import subprocess
import time

from macbook.tests.deferred_fixture import DeferredHarness, WarningTopic

# The job environment is `env -i`, so the fake finds its state directory from a baked-in path.
FAKE_CLAUDE = r"""#!/bin/sh
FAKE_DIR=@FAKE_DIR@
echo "$PWD" > "$FAKE_DIR/claude-cwd"
echo "$@" > "$FAKE_DIR/claude-args"
cat > "$FAKE_DIR/claude-stdin"
echo x >> "$FAKE_DIR/claude-calls"
cat "$FAKE_DIR/claude-output"
exit "$(cat "$FAKE_DIR/claude-exit" 2>/dev/null || echo 0)"
"""


# Due yesterday: past due, but inside the default seven-day give-up window.
YESTERDAY = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()


class NotReadyTests(DeferredHarness):
    def test_not_ready_keeps_attempts_and_sends_no_alert(self):
        job = self.add(YESTERDAY, "waiting", "exit 75", "--attempts", "1")
        for _ in range(3):
            self.deferred("run-due")
        meta = self.meta(job)
        self.assertEqual((meta["attempts"], meta["state"], meta["due"]), ("0", "pending", YESTERDAY + "T00:00"))
        self.assertEqual(WarningTopic.received, [])
        self.assertIn("not ready " + YESTERDAY + "-waiting", (self.root / "deferred.log").read_text())

    def test_not_ready_after_give_up_is_an_ordinary_failure(self):
        job = self.add("2020-01-01", "late", "exit 75", "--attempts", "2", "--give-up", "2020-01-02")
        self.deferred("run-due")
        self.assertEqual(self.meta(job)["attempts"], "1")
        self.assertEqual([t for t, _, _ in WarningTopic.received], ["Deferred job failed: 2020-01-01-late"])

    def test_give_up_defaults_to_seven_days_after_due(self):
        job = self.add(YESTERDAY, "default-window", "exit 75", "--attempts", "1")
        # An old-format record (no give_up key) loads and gets the same default.
        record = [l for l in (job / "job").read_text().splitlines() if not l.startswith("give_up=")]
        (job / "job").write_text("\n".join(record) + "\n")
        self.assertNotIn("give_up", self.meta(job))
        self.deferred("run-due")
        self.assertEqual(self.meta(job)["attempts"], "0")
        late = self.add("2020-01-01", "past-window", "exit 75", "--attempts", "1", "--give-up", "2020-01-01")
        self.deferred("run-due")
        self.assertEqual(self.meta(late)["state"], "failed")

    def test_old_format_record_still_runs_and_lists(self):
        marker = self.tmp / "ran"
        job = self.add("2020-01-01", "old", f"touch {marker}")
        record = [l for l in (job / "job").read_text().splitlines() if not l.startswith("give_up=")]
        (job / "job").write_text("\n".join(record) + "\n")
        listed = json.loads(self.deferred("list", "--json").stdout)["jobs"]
        self.assertTrue(listed[0]["valid"])
        self.deferred("run-due")
        self.assertTrue(marker.exists())
        self.assertFalse(job.exists())

    def test_give_up_before_due_is_refused(self):
        result = self.deferred("add", "--give-up", "2020-01-01", "2020-02-01", "bad",
                               str(self.script("exit 0")), check=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("--give-up", result.stderr)

    def test_run_now_maps_not_ready_to_exit_4_without_spending_an_attempt(self):
        job = self.add("2099-01-01", "manual-wait", "exit 75")
        result = self.deferred("run-now", job.name, check=False)
        self.assertEqual(result.returncode, 4)
        self.assertIn(f"not ready {job.name}", result.stdout)
        self.assertEqual(self.meta(job)["attempts"], "0")
        self.assertEqual(WarningTopic.received, [])

    def test_not_ready_checks_are_recorded_listed_and_reset(self):
        job = self.add(YESTERDAY, "recorded", "exit 75")
        fresh = self.listed(job)
        self.assertEqual((fresh["last_not_ready"], fresh["not_ready_checks"]), (None, 0))
        due = datetime.date.fromisoformat(YESTERDAY)
        self.assertEqual(fresh["give_up"], (due + datetime.timedelta(days=7)).isoformat() + "T00:00")
        self.assertEqual((fresh["agent"], fresh["ready"]), (False, None))
        self.deferred("run-due")
        self.deferred("run-due")
        self.assertEqual(self.deferred("run-now", job.name, check=False).returncode, 4)
        record = self.listed(job)
        self.assertEqual(record["not_ready_checks"], 3)
        self.assertRegex(record["last_not_ready"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d$")
        self.assertEqual(self.meta(job)["not_ready_checks"], "3")
        self.deferred("reschedule", job.name, "+1d")
        moved = next((self.root / "jobs").iterdir())
        self.assertNotIn("last_not_ready", self.meta(moved))
        self.assertNotIn("not_ready_checks", self.meta(moved))

    def test_a_check_that_fails_for_another_reason_clears_the_not_ready_record(self):
        flag = self.tmp / "go"
        job = self.add(YESTERDAY, "turns", f"test -e {flag} && exit 9; exit 75", "--attempts", "2")
        self.deferred("run-due")
        self.assertEqual(self.listed(job)["not_ready_checks"], 1)
        flag.write_text("")
        self.deferred("run-due")
        record = self.listed(job)
        self.assertEqual((record["last_not_ready"], record["not_ready_checks"], record["attempts"]), (None, 0, 1))

    def test_malformed_not_ready_record_is_isolated_from_healthy_jobs(self):
        for bad in ("not_ready_checks=bogus", "not_ready_checks=-1", "last_not_ready=yesterday-ish"):
            with self.subTest(bad=bad):
                marker = self.tmp / "healthy-ran"
                marker.unlink(missing_ok=True)
                broken = self.add(YESTERDAY, "aaa-broken", "exit 75")
                with (broken / "job").open("a") as record:
                    record.write(bad + "\n")
                healthy = self.add(YESTERDAY, "zzz-healthy", f"touch {marker}")
                records = {r["id"]: r for r in json.loads(self.deferred("list", "--json").stdout)["jobs"]}
                self.assertEqual(records[broken.name], {"id": broken.name, "valid": False, "problem": "invalid job directory, record or run file"})
                self.assertTrue(records[healthy.name]["valid"])
                self.assertEqual(self.deferred("run-due").returncode, 0)
                self.assertTrue(marker.exists())
                self.assertFalse(healthy.exists())
                self.deferred("cancel", broken.name)

    def test_retry_clears_not_ready_record(self):
        job = self.add("2020-01-01", "stale-note", "exit 75", "--attempts", "1", "--give-up", "2020-01-02")
        self.deferred("run-due")  # past the window: an ordinary failure
        self.assertEqual(self.listed(job)["state"], "failed")
        with (job / "job").open("a") as record:
            record.write("last_not_ready=2020-01-01T10:00\nnot_ready_checks=2\n")
        self.assertEqual(self.listed(job)["not_ready_checks"], 2)
        self.deferred("retry", job.name)
        self.assertEqual(self.listed(job)["not_ready_checks"], 0)
        self.assertIsNone(self.listed(job)["last_not_ready"])


class TimeoutTests(DeferredHarness):
    def test_timeout_stops_the_whole_process_tree(self):
        marker = self.tmp / "late-work"
        job = self.add("2020-01-01", "tree", f"/bin/sh -c 'sleep 3; touch {marker}' &\nwait",
                       "--timeout", "1", "--attempts", "1")
        self.deferred("run-due")
        self.assertEqual(self.meta(job)["state"], "failed")
        time.sleep(4)
        self.assertFalse(marker.exists())


class AddAgentTests(DeferredHarness):
    def setUp(self):
        super().setUp()
        self.fake = self.tmp / "fake"
        self.fake.mkdir()
        bin_dir = self.tmp / "home" / ".local" / "bin"
        bin_dir.mkdir(parents=True)
        claude = bin_dir / "claude"
        claude.write_text(FAKE_CLAUDE.replace("@FAKE_DIR@", str(self.fake)))
        claude.chmod(0o755)
        self.env.update(HOME=str(self.tmp / "home"))
        self.work = self.tmp / "work dir"
        self.work.mkdir()
        self.prompt = self.tmp / "prompt.md"
        self.prompt.write_text("Check the thing.\n")
        self.set_claude({"type": "result", "is_error": False, "session_id": "sess-123", "result": "OK\nall fine"})

    def set_claude(self, payload, code=0):
        (self.fake / "claude-output").write_text(json.dumps(payload))
        (self.fake / "claude-exit").write_text(str(code))

    def add_agent(self, *args, due=YESTERDAY, name="followup"):
        out = self.deferred("add-agent", "--cwd", str(self.work), *args, due, name, str(self.prompt)).stdout
        return Path(out.strip())

    def test_job_is_self_contained_and_private(self):
        job = self.add_agent()
        self.assertEqual(sorted(p.name for p in job.iterdir()), ["agent.env", "job", "prompt.txt", "run"])
        self.assertEqual(stat.S_IMODE((job / "run").stat().st_mode), 0o700)
        self.assertEqual(self.meta(job)["description"], "agent follow-up: followup")

    def test_failing_ready_command_means_not_ready(self):
        job = self.add_agent("--ready", "exit 1")
        self.deferred("run-due")
        self.assertEqual(self.meta(job)["attempts"], "0")
        self.assertFalse((self.fake / "claude-calls").exists())
        self.assertEqual(WarningTopic.received, [])
        record = self.listed(job)
        self.assertEqual(record["not_ready_checks"], 1)
        self.assertIsNotNone(record["last_not_ready"])
        self.assertEqual(record["ready"], "exit 1")

    def test_python_walrus_in_ready_survives_listing_and_both_runs(self):
        ready = ("/usr/bin/python3 -c 'from pathlib import Path; "
                 "raise SystemExit(not (ready:=Path(\"go\").exists()))'")
        job = self.add_agent("--ready", ready)
        self.assertEqual(self.listed(job)["ready"], ready)

        self.deferred("run-due")
        record = self.listed(job)
        self.assertEqual((record["not_ready_checks"], record["attempts"]), (1, 0),
                         (job / "last.log").read_text())
        self.assertFalse((self.fake / "claude-calls").exists())
        self.assertEqual(WarningTopic.received, [])

        (self.work / "go").touch()
        self.deferred("run-due")
        self.assertFalse(job.exists())
        self.assertEqual((self.fake / "claude-calls").read_text().splitlines(), ["x"])
        self.assertEqual(WarningTopic.paths, ["/agent"])

    def test_ready_job_runs_claude_in_cwd_and_reports_with_resume_line(self):
        self.work = self.work / "queue:=資料"
        self.work.mkdir()
        job = self.add_agent("--ready", "true", "--model", "sonnet", "--effort", "high")
        self.deferred("run-due")
        self.assertFalse(job.exists())
        self.assertEqual(Path((self.fake / "claude-cwd").read_text().strip()).resolve(), self.work.resolve())
        args = (self.fake / "claude-args").read_text()
        for expected in ("-p", "--output-format json", "--model sonnet", "--effort high",
                         "--permission-mode bypassPermissions"):
            self.assertIn(expected, args)
        stdin = (self.fake / "claude-stdin").read_text()
        self.assertIn("NEEDS LOOK", stdin)
        self.assertIn("at most 4 short lines", stdin)
        self.assertTrue(stdin.rstrip().endswith("Check the thing."))
        self.assertEqual(WarningTopic.paths, ["/agent"])
        title, _, body = WarningTopic.received[0]
        self.assertEqual(title, "followup")
        self.assertIn("OK\nall fine", body)
        self.assertIn(f"Open it: cd '{self.work.resolve()}' && claude --resume sess-123", body)

    def test_delivery_retry_skips_the_ready_check(self):
        flag = self.tmp / "ready-flag"
        flag.write_text("")
        job = self.add_agent("--ready", f"test -e '{flag}'", "--attempts", "3")
        good = Path(self.env["DEFERRED_SECRETS"]).read_text()
        Path(self.env["DEFERRED_SECRETS"]).write_text("export UNRELATED=1\n")
        self.assertEqual(self.deferred("run-now", job.name, check=False).returncode, 3)
        self.assertTrue((job / "claude.json").exists())
        flag.unlink()
        Path(self.env["DEFERRED_SECRETS"]).write_text(good)
        self.assertEqual(self.deferred("run-now", job.name, check=False).returncode, 0)
        self.assertFalse(job.exists())
        self.assertEqual(len((self.fake / "claude-calls").read_text().split()), 1)
        self.assertEqual([t for t, _, _ in WarningTopic.received], ["followup"])

    def test_ready_command_round_trips_through_the_job_record_and_json(self):
        ready = ("ssh -o BatchMode=yes vanpi.lan 'sudo python3 -c \"import json;"
                 "s=json.load(open(\\\"/var/x/state.json\\\"));print(s.get(\\\"a\\\") or {})\"'; "
                 "echo $HOME `x` 'q'\\''s' \\ end")
        job = self.add_agent("--ready", ready)
        record = self.listed(job)
        self.assertEqual(record["ready"], ready)
        self.assertTrue(record["agent"])

    def test_live_escaped_ready_decodes_to_the_runnable_command(self):
        job = self.add_agent("--ready", "true")
        live = (r"agent_ready=ssh\ -o\ BatchMode=yes\ -o\ ConnectTimeout=15\ vanpi.lan\ \'sudo\ /usr/bin/python3\ -c\ \"import\ json,sys\;s=json.load\(open\(\\\"/var/lib/vanpi-time-machine-icloud/state.json\\\"\)\)\;a=s.get\(\\\"orphan_audit\\\"\)\ or\ \{\}\;sys.exit\(0\ if\ s.get\(\\\"retention_done_for\\\"\)==s.get\(\\\"last_generation\\\"\)\ and\ a.get\(\\\"generation\\\"\)==s.get\(\\\"last_generation\\\"\)\ else\ 1\)\"\'")
        lines = [l for l in (job / "agent.env").read_text().splitlines() if not l.startswith("agent_ready=")]
        (job / "agent.env").write_text("\n".join(lines + [live]) + "\n")
        decoded = self.listed(job)["ready"]
        self.assertTrue(decoded.startswith(
            "ssh -o BatchMode=yes -o ConnectTimeout=15 vanpi.lan 'sudo /usr/bin/python3 -c \"import json,sys;s=json.load(open("))
        self.assertIn('open(\\"/var/lib/vanpi-time-machine-icloud/state.json\\")', decoded)
        self.assertTrue(decoded.endswith('else 1)"\''))
        # The job's own runner evaluates it with zsh -c, so it must parse as shell.
        self.assertEqual(subprocess.run(["/bin/zsh", "-n", "-c", decoded]).returncode, 0)

    def test_ready_command_keeps_trailing_newlines_and_backslashes_exactly(self):
        for ready in ("echo hi\n", "echo hi \\\n", "echo hi\n\n", "echo hi\\", "a\\\nb"):
            with self.subTest(ready=ready):
                job = self.add_agent("--ready", ready, name="exact")
                self.assertEqual(self.listed(job)["ready"], ready)
                self.deferred("cancel", job.name)

    def test_agent_job_without_ready_lists_null_ready(self):
        record = self.listed(self.add_agent())
        self.assertTrue(record["agent"])
        self.assertIsNone(record["ready"])

    def test_defaults_are_haiku_and_medium(self):
        self.add_agent()
        self.deferred("run-due")
        args = (self.fake / "claude-args").read_text()
        self.assertIn("--model haiku", args)
        self.assertIn("--effort medium", args)

    def test_missing_session_id_and_long_result(self):
        self.set_claude({"type": "result", "is_error": False, "result": "OK " + "x" * 2000})
        self.add_agent()
        self.deferred("run-due")
        body = WarningTopic.received[0][2]
        self.assertIn("No session id", body)
        self.assertLess(len(body), 800)

    def test_claude_error_is_an_ordinary_failure(self):
        self.set_claude({"type": "result", "is_error": True, "session_id": "s", "result": "boom"})
        job = self.add_agent("--attempts", "1")
        self.deferred("run-due")
        self.assertEqual(self.meta(job)["state"], "failed")
        self.assertEqual([t for t, _, _ in WarningTopic.received], ["Deferred job gave up: " + YESTERDAY + "-followup"])
        self.assertEqual(WarningTopic.paths, ["/warn"])

    def test_claude_nonzero_exit_is_a_failure(self):
        self.set_claude({"type": "result", "is_error": False, "result": "x"}, code=2)
        job = self.add_agent("--attempts", "1")
        self.deferred("run-due")
        self.assertEqual(self.meta(job)["state"], "failed")

    def test_add_agent_judges_each_mac_model_name_by_its_form(self):
        cases = json.loads((Path(__file__).parent / "mac_model_names.json").read_text())
        for index, model in enumerate(cases["accepted"]):
            with self.subTest(model=model):
                job = self.add_agent("--model", model, name=f"ok-{index}")
                self.assertEqual(self.listed(job)["model"], model)
        queued = sorted((self.root / "jobs").iterdir())
        for model in cases["refused"]:
            with self.subTest(model=model):
                result = self.deferred("add-agent", "--model", model, "+1d", "no", str(self.prompt), check=False)
                self.assertEqual(result.returncode, 1)
                self.assertIn("haiku, sonnet, opus, fable", result.stderr)
        self.assertEqual(sorted((self.root / "jobs").iterdir()), queued)

    def test_a_queued_job_with_an_unlisted_model_still_lists_retries_and_runs(self):
        job = self.add_agent("--attempts", "1")
        settings = job / "agent.env"
        settings.write_text(settings.read_text().replace("agent_model=$'haiku'", "agent_model=$'haikuu'")
                            .replace("agent_model='haiku'", "agent_model='haikuu'"))
        record = self.listed(job)
        self.assertEqual((record["valid"], record["model"]), (True, "haikuu"))
        self.set_claude({"type": "result", "is_error": True, "session_id": "s", "result": "boom"})
        self.deferred("run-due")
        self.deferred("retry", job.name)
        self.set_claude({"type": "result", "is_error": False, "session_id": "s", "result": "OK"})
        self.deferred("run-due")
        self.assertIn("--model haikuu", (self.fake / "claude-args").read_text())
        self.assertFalse(job.exists())

    def test_add_agent_rejects_bad_input(self):
        for args in (("--cwd", str(self.tmp / "nope")), ("--topic-var", "lower"), ("--effort", "huge")):
            with self.subTest(args=args):
                result = self.deferred("add-agent", *args, "+1d", "x", str(self.prompt), check=False)
                self.assertNotEqual(result.returncode, 0)
        result = self.deferred("add-agent", "+1d", "x", str(self.tmp / "missing"), check=False)
        self.assertNotEqual(result.returncode, 0)
