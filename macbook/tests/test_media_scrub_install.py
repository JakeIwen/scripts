"""The media-scrub installer: plan, transaction, rollback and wiring against an in-memory BTT."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import install_media_scrub as cli
import btt_apple_events
import media_scrub_install as install
from macbook.bettertouchtool.btt_common import MEDIA
from macbook.tests.media_scrub_fake_btt import LOCAL_SCRIPT, OLD_SCRIPT, FakeMediaBTT, media_fixture, previous_media

# Over SOCKET_LIMIT, like the real page, so every page write must take the Apple Events path.
PAD = "<!-- pad -->" * 1000
PAGE = "<!doctype html><title>page</title>" + PAD
PAGE_V2 = "<!doctype html><title>v2</title>" + PAD
SOURCE = (cli.DIRECTORY / "play_status.js").read_text(encoding="utf-8")
SCRUB, PPAUSE = install.SCRUB, install.PPAUSE


def plan_for(fake, page=PAGE, source=SOURCE):
    return install.make_plan(install.read_trigger(fake, MEDIA), install.read_trigger(fake, SCRUB), source, page)


def run_apply(fake, plan, saved=lambda: [], backups=None):
    events = backups if backups is not None else []
    def backup(snapshot):
        events.append(("backup", len(fake.commands("update_menu_item", "update_trigger", "add_new_trigger"))))
        return Path("/private/backup.json")
    return install.apply_plan(fake, plan, backup=backup, saved_check=saved, wait=lambda check: _wait(check),
                              large=fake.write_large)


def _wait(check):
    errors = check()
    if errors:
        raise RuntimeError("BTT has not saved the slider: " + "; ".join(errors))


def snapshot(fake):
    return install.canon(fake.media)


class PlanTests(unittest.TestCase):
    def test_new_item_goes_after_ppause_and_later_siblings_shift_by_one(self):
        plan = plan_for(FakeMediaBTT())
        self.assertEqual(plan["order"], 3)
        self.assertEqual(plan["final_orders"], {"prev": 0, "rew": 1, PPAUSE: 2, SCRUB: 3, "fwd": 4, "row": 5, "tools": 6})
        shifts = [(e["uuid"], e["old"], e["new"]) for e in plan["edits"] if e["scope"] == "order"]
        self.assertEqual(shifts, [("fwd", 3, 4), ("row", 4, 5), ("tools", 5, 6)])
        self.assertEqual(plan["touched"], sorted([PPAUSE, SCRUB, "fwd", "row", "tools"]))
        text = "\n".join(install.describe(plan))
        self.assertIn("order fwd: Fwd 3 -> 4", text)
        self.assertIn("BTTMenuScriptUpdateInterval -> 1", text)

    def test_ppause_edits_keep_other_script_settings(self):
        plan = plan_for(FakeMediaBTT())
        settings = plan["expected"][PPAUSE]["BTTMenuScriptSettings"]
        self.assertEqual(settings, {"BTTScriptType": 3, "BTTAppleScriptString": SOURCE,
                                    "BTTScriptFunctionToCall": "itemScript", "BTTScriptLocation": 0})

    def refuses(self, change, scrub=None):
        fake = FakeMediaBTT()
        change(fake.media)
        with self.assertRaises(install.Refusal):
            install.make_plan(fake.media, scrub, SOURCE, PAGE)

    def test_refusals_leave_nothing_written(self):
        ppause = lambda media: media["BTTMenuItems"][2]
        self.refuses(lambda m: m["BTTMenuItems"].remove(ppause(m)))
        self.refuses(lambda m: ppause(m)["BTTMenuConfig"]["BTTMenuScriptSettings"].update(BTTAppleScriptString="return 1"))
        self.refuses(lambda m: ppause(m)["BTTMenuConfig"].update(BTTMenuItemScriptActive=0))
        self.refuses(lambda m: ppause(m).update(BTTTriggerType=774))
        self.refuses(lambda m: ppause(m).update(BTTEnabled=0))
        self.refuses(lambda m: m["BTTMenuItems"][3].update(BTTOrder=3.5))
        self.refuses(lambda m: m["BTTMenuItems"][3].pop("BTTOrder"))
        self.refuses(lambda m: m.update(BTTTriggerType=774))
        self.refuses(lambda m: m["BTTMenuConfig"].update(BTTMenuElementIdentifier="Other"))
        self.refuses(lambda m: None, scrub={"BTTUUID": SCRUB, "BTTTriggerParentUUID": "elsewhere"})
        self.refuses(lambda m: m["BTTMenuItems"].append(dict(m["BTTMenuItems"][0])))

    def test_accepts_ssh_local_and_icon_only_scripts_but_not_just_their_filenames(self):
        for source in (OLD_SCRIPT, LOCAL_SCRIPT, SOURCE):
            fake = FakeMediaBTT()
            fake.find(PPAUSE)["BTTMenuConfig"]["BTTMenuScriptSettings"]["BTTAppleScriptString"] = source
            self.assertTrue(plan_for(fake)["edits"])
        for source in ("// play_status", "return 'media_scrub.py';", SOURCE + "other();",
                       "// was ssh pi@vanpi play_status\nreturn 1;", "/* media_scrub.py status --text */ return 2;"):
            fake = FakeMediaBTT()
            fake.find(PPAUSE)["BTTMenuConfig"]["BTTMenuScriptSettings"]["BTTAppleScriptString"] = source
            with self.subTest(source=source), self.assertRaises(install.Refusal):
                plan_for(fake)

    def test_missing_prior_fields_are_refused_before_any_write(self):
        for uid, key in ((PPAUSE, "BTTMenuItemMinWidth"), (PPAUSE, "BTTMenuItemMaxWidth"),
                         (PPAUSE, "BTTMenuScriptUpdateInterval"), (SCRUB, "BTTMenuItemMaxWidth"),
                         (SCRUB, "BTTMenuItemMinWidth"), (SCRUB, "BTTMenuItemText")):
            fake = FakeMediaBTT(media=previous_media())
            del fake.find(uid)["BTTMenuConfig"][key]
            with self.subTest(uid=uid, key=key), self.assertRaisesRegex(install.Refusal, key):
                cli.build_plan(fake)
            self.assertEqual(fake.commands("update_menu_item", "update_trigger", "add_new_trigger"), [])


class ApplyTests(unittest.TestCase):
    def check_installed(self, fake, plan):
        self.assertEqual(fake.orders(), plan["final_orders"])
        item = fake.find(SCRUB)
        self.assertEqual(item["BTTTriggerType"], 778)
        config = item["BTTMenuConfig"]
        self.assertEqual((config["BTTMenuItemWebViewPlain"], config["BTTMenuItemKeepActiveInBackground"]), (0, 0))
        self.assertEqual((config["BTTMenuItemMinWidth"], config["BTTMenuItemMaxHeight"]), (300, 40))
        self.assertEqual(config["BTTMenuItemText"], PAGE)
        ppause = fake.find(PPAUSE)["BTTMenuConfig"]
        self.assertEqual(ppause["BTTMenuScriptUpdateInterval"], 1)
        self.assertEqual(ppause["BTTMenuScriptSettings"]["BTTAppleScriptString"], SOURCE)
        self.assertEqual(fake.find(PPAUSE)["BTTMenuItemActions"][0]["BTTUUID"], "play-action")

    def test_initial_install_converges_whether_or_not_btt_renumbers(self):
        for renumber in (False, True):
            for honor in (True, False):
                with self.subTest(renumber=renumber, honor_order=honor):
                    fake = FakeMediaBTT(renumber=renumber, honor_order=honor)
                    plan, events = plan_for(fake), []
                    message = run_apply(fake, plan, backups=events)
                    self.assertIn("Verified", message)
                    self.check_installed(fake, plan)
                    self.assertEqual(events, [("backup", 0)], "backup precedes every write")
                    self.assertTrue(install.is_noop(plan_for(fake)), "a rerun finds nothing to do")

    def test_the_page_never_crosses_the_socket(self):
        fake = FakeMediaBTT()
        run_apply(fake, plan_for(fake))
        self.assertEqual(fake.large_log, ["add_new_trigger"])
        self.assertEqual(fake.commands("add_new_trigger (rejected)"), [])
        fake.log.clear()
        fake.large_log.clear()
        run_apply(fake, plan_for(fake, page=PAGE_V2))
        self.assertEqual(fake.large_log, ["update_menu_item"])
        # PPause's small script edit still uses the socket.
        self.assertTrue(all(len(p["json"]) < btt_apple_events.SOCKET_LIMIT for c, p in fake.log if c == "update_menu_item"
                            and p["uuid"] == PPAUSE))

    def test_a_socket_only_writer_cannot_install_the_page(self):
        fake = FakeMediaBTT()
        original = snapshot(fake)
        with self.assertRaises(install.InstallFailed) as caught:
            install.apply_plan(fake, plan_for(fake), backup=lambda s: Path("/b"), saved_check=lambda: [],
                               large=fake)
        self.assertFalse(caught.exception.incomplete)
        self.assertEqual(snapshot(fake), original)

    def test_rollback_of_a_page_update_restores_the_old_page_over_apple_events(self):
        fake = FakeMediaBTT()
        run_apply(fake, plan_for(fake))
        fake.large_log.clear()
        with self.assertRaises(install.InstallFailed):
            run_apply(fake, plan_for(fake, page=PAGE_V2), saved=lambda: ["pending"])
        self.assertEqual(fake.large_log, ["update_menu_item", "update_menu_item"])
        self.assertEqual(fake.find(SCRUB)["BTTMenuConfig"]["BTTMenuItemText"], PAGE)

    def test_rerun_updates_the_page_in_place_without_delete_or_add(self):
        fake = FakeMediaBTT()
        run_apply(fake, plan_for(fake))
        fake.log.clear()
        orders = fake.orders()
        plan = plan_for(fake, page=PAGE_V2)
        self.assertTrue(plan["exists"])
        run_apply(fake, plan)
        self.assertEqual(fake.find(SCRUB)["BTTMenuConfig"]["BTTMenuItemText"], PAGE_V2)
        self.assertEqual(fake.commands("add_new_trigger", "delete_trigger", "update_trigger"), [])
        self.assertEqual(fake.orders(), orders)

    def test_hand_reordered_item_keeps_its_position(self):
        fake = FakeMediaBTT()
        run_apply(fake, plan_for(fake))
        fake.find(SCRUB)["BTTOrder"] = 5
        fake.find("row")["BTTOrder"] = 3
        plan = plan_for(fake, page=PAGE_V2)
        self.assertEqual(plan["order"], 5)
        run_apply(fake, plan)
        self.assertEqual(fake.find(SCRUB)["BTTOrder"], 5)

    def test_failure_after_ppause_write_restores_everything(self):
        for renumber in (False, True):
            with self.subTest(renumber=renumber):
                fake = FakeMediaBTT(renumber=renumber)
                original = snapshot(fake)
                plan = plan_for(fake)
                def boom(command, parameters):
                    if command == "add_new_trigger":
                        raise RuntimeError("BTT refused the add")
                fake.before = boom
                with self.assertRaisesRegex(install.InstallFailed, "BTT refused the add") as caught:
                    run_apply(fake, plan)
                self.assertFalse(caught.exception.incomplete)
                self.assertEqual(snapshot(fake), original)
                self.assertEqual(fake.find(PPAUSE)["BTTMenuConfig"]["BTTMenuScriptSettings"]["BTTAppleScriptString"], OLD_SCRIPT)

    def test_failure_after_the_item_exists_deletes_it_and_unshifts_siblings(self):
        for renumber in (False, True):
            with self.subTest(renumber=renumber):
                fake = FakeMediaBTT(renumber=renumber)
                original = snapshot(fake)
                with self.assertRaises(install.InstallFailed) as caught:
                    run_apply(fake, plan_for(fake), saved=lambda: ["not saved yet"])
                self.assertFalse(caught.exception.incomplete)
                self.assertEqual(snapshot(fake), original)
                self.assertEqual(len(fake.commands("delete_trigger")), 1)

    def test_readback_mismatch_rolls_back(self):
        fake = FakeMediaBTT()
        original = snapshot(fake)
        def drop_interval(command, parameters):
            if command == "add_new_trigger":
                fake.find(PPAUSE)["BTTMenuConfig"]["BTTMenuScriptUpdateInterval"] = 2  # BTT reverted it
        fake.before = drop_interval
        with self.assertRaisesRegex(install.InstallFailed, "Readback failed.*PPause BTTMenuScriptUpdateInterval"):
            run_apply(fake, plan_for(fake))
        self.assertEqual(snapshot(fake), original)

    def test_update_failure_restores_only_this_attempts_fields(self):
        fake = FakeMediaBTT()
        run_apply(fake, plan_for(fake))
        before = snapshot(fake)
        plan = plan_for(fake, page=PAGE_V2)
        with self.assertRaises(install.InstallFailed) as caught:
            run_apply(fake, plan, saved=lambda: ["pending"])
        self.assertFalse(caught.exception.incomplete)
        self.assertEqual(snapshot(fake), before)
        self.assertIsNotNone(fake.find(SCRUB), "an item this attempt did not create is never deleted")
        self.assertEqual(fake.commands("delete_trigger"), [])

    def test_concurrent_edit_is_preserved_and_reported(self):
        fake = FakeMediaBTT()
        plan = plan_for(fake)
        def someone_edits(command, parameters):
            if command == "add_new_trigger":
                fake.find(PPAUSE)["BTTMenuConfig"]["BTTMenuScriptUpdateInterval"] = 5
                fake.find("tools")["BTTMenuConfig"]["BTTMenuElementIdentifier"] = "Renamed"
                raise RuntimeError("add failed")
        fake.before = someone_edits
        with self.assertRaises(install.InstallFailed) as caught:
            run_apply(fake, plan)
        self.assertTrue(caught.exception.incomplete)
        self.assertIn("ROLLBACK INCOMPLETE", str(caught.exception))
        self.assertIn("changed by someone else", str(caught.exception))
        self.assertIn("/private/backup.json", str(caught.exception))
        ppause = fake.find(PPAUSE)["BTTMenuConfig"]
        self.assertEqual(ppause["BTTMenuScriptUpdateInterval"], 5, "the concurrent value stays")
        self.assertEqual(ppause["BTTMenuScriptSettings"]["BTTAppleScriptString"], OLD_SCRIPT, "ours is restored")
        self.assertEqual(fake.find("tools")["BTTMenuConfig"]["BTTMenuElementIdentifier"], "Renamed")

    def test_a_sibling_moved_by_someone_else_is_not_overwritten(self):
        fake = FakeMediaBTT()
        def move(command, parameters):
            if command == "add_new_trigger":
                fake.find("row")["BTTOrder"] = 9
        fake.before = move
        with self.assertRaises(install.InstallFailed) as caught:
            run_apply(fake, plan_for(fake), saved=lambda: ["x"])
        self.assertTrue(caught.exception.incomplete)
        self.assertEqual(fake.find("row")["BTTOrder"], 9)

    def test_failed_delete_is_reported_as_incomplete(self):
        fake = FakeMediaBTT()
        def refuse_delete(command, parameters):
            if command == "delete_trigger":
                raise RuntimeError("delete refused")
        fake.before = refuse_delete
        with self.assertRaises(install.InstallFailed) as caught:
            run_apply(fake, plan_for(fake), saved=lambda: ["x"])
        self.assertTrue(caught.exception.incomplete)
        self.assertIn("delete refused", str(caught.exception))

    def test_media_changed_before_apply_or_during_backup_writes_nothing(self):
        fake = FakeMediaBTT()
        plan = plan_for(fake)
        fake.find("fwd")["BTTMenuName"] = "Hand edit"
        with self.assertRaises(install.Refusal):
            run_apply(fake, plan)
        self.assertEqual(fake.commands("update_menu_item", "update_trigger", "add_new_trigger"), [])
        fake = FakeMediaBTT()
        plan = plan_for(fake)
        def backup(snapshot):
            fake.find("fwd")["BTTMenuName"] = "Edited during backup"
            return Path("/b")
        with self.assertRaisesRegex(install.Refusal, "during backup"):
            install.apply_plan(fake, plan, backup=backup, saved_check=lambda: [], large=fake.write_large)
        self.assertEqual(fake.commands("update_menu_item", "update_trigger", "add_new_trigger"), [])

    def test_unexpected_sibling_appearing_mid_install_rolls_back(self):
        fake = FakeMediaBTT()
        original = snapshot(fake)
        def intruder(command, parameters):
            if command == "add_new_trigger":
                fake.media["BTTMenuItems"].append({"BTTUUID": "intruder", "BTTOrder": 40, "BTTTriggerType": 773})
        fake.before = intruder
        with self.assertRaisesRegex(install.InstallFailed, "unexpected item intruder"):
            run_apply(fake, plan_for(fake))
        fake.media["BTTMenuItems"] = [c for c in fake.media["BTTMenuItems"] if c["BTTUUID"] != "intruder"]
        self.assertEqual(snapshot(fake), original)


class DisabledSiblingTests(unittest.TestCase):
    def disabled_fake(self, **kwargs):
        fake = FakeMediaBTT(**kwargs)
        fake.find("fwd")["BTTEnabled"] = 0
        fake.find("fwd")["BTTEnabled2"] = 0
        return fake

    def test_install_keeps_a_disabled_sibling_disabled(self):
        for renumber in (False, True):
            with self.subTest(renumber=renumber):
                fake = self.disabled_fake(renumber=renumber)
                run_apply(fake, plan_for(fake))
                self.assertEqual((fake.find("fwd")["BTTEnabled"], fake.find("fwd")["BTTEnabled2"]), (0, 0))
                self.assertEqual(fake.find("fwd")["BTTOrder"], 4)

    def test_rollback_restores_order_and_leaves_the_sibling_disabled(self):
        for renumber in (False, True):
            with self.subTest(renumber=renumber):
                fake = self.disabled_fake(renumber=renumber)
                original = snapshot(fake)
                with self.assertRaises(install.InstallFailed) as caught:
                    run_apply(fake, plan_for(fake), saved=lambda: ["pending"])
                self.assertFalse(caught.exception.incomplete)
                self.assertEqual(snapshot(fake), original)
                self.assertEqual(fake.find("fwd")["BTTEnabled"], 0)

    def test_every_order_patch_carries_the_exported_flags(self):
        fake = self.disabled_fake()
        with self.assertRaises(install.InstallFailed):
            run_apply(fake, plan_for(fake), saved=lambda: ["pending"])
        patches = [json.loads(p["json"]) for c, p in fake.log if c == "update_trigger" and p["uuid"] == "fwd"]
        self.assertTrue(patches)
        self.assertTrue(all(p["BTTEnabled"] == 0 and p["BTTEnabled2"] == 0 for p in patches))


class SavedStoreTests(unittest.TestCase):
    def test_saved_records_are_checked_for_order_parent_config_and_ppause(self):
        fake = FakeMediaBTT(media=previous_media())
        plan = plan_for(fake)
        run_apply(fake, plan)
        self.assertEqual(install.saved_errors(fake.saved(), plan), [])
        for uid, change in (("fwd", {"ZORDER": 3}), ("row", {"parent": "other"}), (SCRUB, {"ZGESTURETYPE": 773}),
                            (SCRUB, {"ZENABLEDNEW": 0}), (PPAUSE, {"ZENABLEDNEW": 0}), (PPAUSE, {"ZGESTURETYPE": 778})):
            with self.subTest(uid=uid, change=change):
                saved = fake.saved()
                saved[uid].update(change)
                self.assertTrue(install.saved_errors(saved, plan))
        for uid, config in plan["expected"].items():
            for key in config:
                with self.subTest(uid=uid, key=key):
                    saved = fake.saved()
                    saved[uid]["config"][key] = "drift"
                    self.assertIn(key, " ".join(install.saved_errors(saved, plan)))
        missing = fake.saved()
        del missing[SCRUB]
        self.assertTrue(install.saved_errors(missing, plan))

    def test_wait_saved_polls_until_clean_then_times_out(self):
        results = [["a"], ["a"], []]
        install.wait_saved(lambda: results.pop(0), sleep=lambda s: None)
        self.assertEqual(results, [])
        clock = iter(range(0, 1000, 20))
        with self.assertRaisesRegex(RuntimeError, "not saved the slider: a"):
            install.wait_saved(lambda: ["a"], sleep=lambda s: None, monotonic=lambda: next(clock))


class InstalledBarTests(unittest.TestCase):
    """Exercise the existing-item migration and its documented undo through the real installer."""

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.addCleanup(os.umask, os.umask(0o077))
        self.output = stack.enter_context(redirect_stdout(io.StringIO()))
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        database = root / "db"
        database.touch()  # a private empty SQLite store for the real backup writer
        self.fake = FakeMediaBTT(media=previous_media())
        self.original = copy.deepcopy(self.fake.media)
        self.healthy = {"reason": None, "audit": {"status": "healthy", "checkpoint_id": "abc", "findings": []}}
        stack.enter_context(patch.object(cli, "BACKUPS", root / "backups"))
        stack.enter_context(patch.object(cli, "current_database", return_value=database))
        stack.enter_context(patch.object(cli.btt_socket, "call", self.fake))
        stack.enter_context(patch.object(btt_apple_events, "write_large", self.fake.write_large))
        self.before = stack.enter_context(patch.object(cli, "before_install", return_value=self.healthy))
        self.after = stack.enter_context(patch.object(cli, "after_install"))
        self.records = stack.enter_context(patch.object(cli, "records", side_effect=lambda db: self.fake.saved()))
        self.wait = stack.enter_context(patch.object(install, "wait_saved", side_effect=_wait))

    def migrate(self):
        self.assertEqual(cli.main(["--apply"]), 0)
        self.after.assert_called_once_with(self.healthy, sorted([PPAUSE, SCRUB]), cli.INSTALLER, wrote=True)
        self.after.reset_mock()
        self.fake.log.clear()
        self.fake.large_log.clear()
        (backup,) = cli.BACKUPS.glob("*/backup.json")
        return backup

    def test_migration_only_edits_the_two_widths_and_the_two_scripts_then_is_a_noop(self):
        self.assertEqual(cli.main(["--inspect"]), 0)
        self.assertIn("icon only (no poll)", self.output.getvalue())
        self.assertIn("BTTMenuItemMinWidth -> 60", self.output.getvalue())
        self.assertIn("300x40 in place", self.output.getvalue())
        self.assertNotIn("status --text", self.output.getvalue())
        self.assertFalse(cli.BACKUPS.exists())
        self.migrate()
        expected = copy.deepcopy(self.original)
        button, slider = [c["BTTMenuConfig"] for c in expected["BTTMenuItems"] if c["BTTUUID"] in (PPAUSE, SCRUB)]
        button.update(BTTMenuItemMinWidth=60, BTTMenuItemMaxWidth=60)
        button["BTTMenuScriptSettings"]["BTTAppleScriptString"] = SOURCE
        slider.update(BTTMenuItemMinWidth=300, BTTMenuItemMaxWidth=300, BTTMenuItemText=cli.build_page(str(cli.SCRIPT)))
        self.assertEqual(self.fake.media, expected, "orders 6/7, enabled flags, labels, icon and click action must survive")
        self.assertEqual(cli.main(["--apply"]), 0)
        self.after.assert_called_once_with(self.healthy, [], cli.INSTALLER, wrote=False)
        self.assertEqual(self.fake.commands(*btt_apple_events.WRITE_COMMANDS, "update_trigger", "delete_trigger"), [])

    def test_undo_verifies_saved_targets_and_restores_the_complete_menu_before_checkpoint(self):
        backup = self.migrate()
        installed = self.fake.saved()
        self.wait.reset_mock()
        self.records.side_effect = [installed, installed, FakeMediaBTT(media=self.original).saved()]
        def delayed_save(check):
            self.assertTrue(check(), "the compact widths and new page are not valid undo targets")
            self.after.assert_not_called()
            self.assertEqual(check(), [])
        self.wait.side_effect = delayed_save
        cli.undo_install(backup)
        self.wait.assert_called_once()
        self.assertEqual(self.fake.media, self.original)
        self.assertEqual(self.fake.large_log, ["update_menu_item"], "restore the old inline page via Apple Events")
        self.assertEqual(self.fake.commands("add_new_trigger", "update_trigger", "delete_trigger"), [])
        self.assertEqual(len(list(cli.BACKUPS.glob("*/backup.json"))), 2)
        self.after.assert_called_once_with(self.healthy, sorted([PPAUSE, SCRUB]), cli.INSTALLER, wrote=True)

    def assert_valid_widths(self, initial):
        configs = {item["BTTUUID"]: copy.deepcopy(item["BTTMenuConfig"]) for item in initial["BTTMenuItems"]}
        for _, params in self.fake.commands("update_menu_item"):
            config = configs[params["uuid"]]
            config.update(json.loads(params["json"]))
            self.assertLessEqual(config["BTTMenuItemMinWidth"], config["BTTMenuItemMaxWidth"],
                                 "a field-level rollback must keep intermediate width bounds valid")

    def test_a_save_failure_during_migration_restores_both_items(self):
        prior = self.fake.saved()
        self.records.side_effect = [prior]
        with self.assertRaises(install.InstallFailed) as caught:
            cli.main(["--apply"])
        self.assertFalse(caught.exception.incomplete)
        self.assert_valid_widths(self.original)
        self.assertEqual(self.fake.media, self.original)
        self.after.assert_not_called()

    def test_late_drift_of_an_already_restored_width_is_reported(self):
        prior = self.fake.saved()
        def edit_after_restoration(command, params):
            if command == "get_trigger" and params["uuid"] == MEDIA:
                self.fake.find(SCRUB)["BTTMenuConfig"]["BTTMenuItemMaxWidth"] = 315
        def stale_store(database):
            self.fake.before = edit_after_restoration
            return prior
        self.records.side_effect = stale_store
        with self.assertRaisesRegex(install.InstallFailed, "ROLLBACK INCOMPLETE") as caught:
            cli.main(["--apply"])
        self.assertTrue(caught.exception.incomplete)
        self.assertEqual(self.fake.find(SCRUB)["BTTMenuConfig"]["BTTMenuItemMaxWidth"], 315)
        self.after.assert_not_called()

    def test_duplicate_slider_exports_must_still_agree_at_backup(self):
        plan = cli.build_plan(self.fake)
        def incomplete_copy(command, **params):
            response = self.fake(command, **params)
            if command != "get_trigger" or params["uuid"] != SCRUB:
                return response
            exported = json.loads(response)
            del exported[0]["BTTMenuConfig"]["BTTMenuItemMaxWidth"]
            return json.dumps(exported)
        with self.assertRaisesRegex(install.Refusal, "Slider export disagrees"):
            install.apply_plan(incomplete_copy, plan, backup=lambda s: self.fail("unsafe backup"),
                               saved_check=lambda: [], large=self.fake.write_large)
        self.assertEqual(self.fake.media, self.original)

    def test_a_save_failure_during_undo_rolls_back_to_the_merged_bar(self):
        backup = self.migrate()
        installed = copy.deepcopy(self.fake.media)
        self.records.side_effect = [self.fake.saved(), self.fake.saved()]
        with self.assertRaises(install.InstallFailed) as caught:
            cli.undo_install(backup)
        self.assertFalse(caught.exception.incomplete)
        self.assert_valid_widths(installed)
        self.assertEqual(self.fake.media, installed)
        self.after.assert_not_called()

    def test_runtime_width_mismatches_cause_rollback_on_either_item(self):
        for uid in (PPAUSE, SCRUB):
            for key in ("BTTMenuItemMinWidth", "BTTMenuItemMaxWidth"):
                with self.subTest(uid=uid, key=key):
                    self.fake.log.clear()
                    prior = self.fake.find(uid)["BTTMenuConfig"][key]
                    def revert_one(command, parameters):
                        if command == "get_trigger" and len(self.fake.commands("update_menu_item")) == 2:
                            self.fake.before = None
                            self.fake.find(uid)["BTTMenuConfig"][key] = prior
                    self.fake.before = revert_one
                    with self.assertRaisesRegex(install.InstallFailed, key):
                        cli.main(["--apply"])
                    self.assertEqual(self.fake.media, self.original)
                    self.after.assert_not_called()

    def assert_refused(self, backup, reason):
        with self.assertRaisesRegex(install.Refusal, reason):
            cli.undo_install(backup)
        self.assertEqual(self.fake.commands(*btt_apple_events.WRITE_COMMANDS, "update_trigger", "delete_trigger"), [])
        self.after.assert_not_called()

    def test_undo_refuses_later_edits_even_outside_owned_fields_and_saved_only_drift(self):
        backup = self.migrate()
        installed = copy.deepcopy(self.fake.media)
        for uid, key in ((PPAUSE, "BTTMenuItemMinWidth"), (PPAUSE, "BTTMenuScriptSettings"),
                         (PPAUSE, "BTTMenuItemSFSymbolName"), (SCRUB, "BTTMenuItemText"),
                         (SCRUB, "BTTMenuElementTooltip"), ("fwd", "BTTMenuElementIdentifier")):
            with self.subTest(uid=uid, key=key):
                self.fake.media = copy.deepcopy(installed)
                self.fake.find(uid)["BTTMenuConfig"][key] = "manual"
                self.assert_refused(backup, "Media changed")
        self.fake.media = copy.deepcopy(installed)
        self.fake.find(PPAUSE)["BTTMenuItemActions"] = []
        self.assert_refused(backup, "Media changed")
        self.fake.media = installed
        saved = self.fake.saved()
        saved[PPAUSE]["config"]["BTTMenuItemMaxWidth"] = 250
        self.records.side_effect = [saved]
        self.assert_refused(backup, "Saved state changed")

    def test_undo_requires_healthy_guard_and_reproducible_private_backup(self):
        backup = self.migrate()
        for baseline in ({"reason": "baseline_drift"}, {"audit": None},
                         {"audit": dict(self.healthy["audit"], checkpoint_id=None)},
                         {"audit": dict(self.healthy["audit"], findings=["unexpected"])}):
            self.before.return_value = baseline
            self.assert_refused(backup, "healthy BTT Guard")
        self.before.return_value = self.healthy
        backup.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "private"):
            cli.undo_install(backup)
        backup.chmod(0o600)
        snapshot = json.loads(backup.read_text())
        incomplete = copy.deepcopy(snapshot)
        del incomplete["scrub"]["BTTMenuConfig"]["BTTMenuItemMaxWidth"]
        backup.write_text(json.dumps(incomplete))
        self.assert_refused(backup, "Slider export disagrees")
        snapshot["edits"][0]["new"] = "unrelated"
        backup.write_text(json.dumps(snapshot))
        self.assert_refused(backup, "Backup does not match")
        del snapshot["media"]["BTTMenuItems"][2]["BTTMenuConfig"]["BTTMenuItemMinWidth"]
        backup.write_text(json.dumps(snapshot))
        self.assert_refused(backup, "reversible prior")

    def test_undo_refuses_an_initial_add_backup(self):
        self.fake.media = media_fixture()
        self.assertEqual(cli.main(["--apply"]), 0)
        (backup,) = cli.BACKUPS.glob("*/backup.json")
        self.after.reset_mock()
        self.fake.log.clear()
        self.assert_refused(backup, "already installed slider")


class MainWiringTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

    def run_main(self, argv, fake, *, saved_ok=True, script_exists=True):
        events = []
        with ExitStack() as stack:
            root = Path(self.directory.name)
            script = root / "media_scrub.py"
            if script_exists:
                script.touch()
            stack.enter_context(patch.object(cli, "SCRIPT", script))
            stack.enter_context(patch.object(cli, "BACKUPS", root / "backups"))
            stack.enter_context(patch.object(cli.btt_socket, "call", fake))
            stack.enter_context(patch.object(btt_apple_events, "write_large", fake.write_large))
            stack.enter_context(patch.object(cli, "current_database", return_value=root / "db"))
            stack.enter_context(patch.object(cli, "records", side_effect=lambda db: events.append("saved") or {}))
            stack.enter_context(patch.object(install, "wait_saved", side_effect=lambda check: (
                events.append("wait"), None if saved_ok else (_ for _ in ()).throw(RuntimeError("not saved")))))
            stack.enter_context(patch.object(cli, "backup_configuration",
                                             side_effect=lambda *a, **k: events.append("backup") or root / "b.json"))
            before = stack.enter_context(patch.object(cli, "before_install",
                                                      side_effect=lambda **kw: events.append("baseline") or {"fixture": 1}))
            after = stack.enter_context(patch.object(cli, "after_install",
                                                     side_effect=lambda *a, **kw: events.append("checkpoint")))
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    status = cli.main(argv)
                except (install.Refusal, install.InstallFailed) as error:
                    status = 1
                    err.write(str(error))
        return status, events, before, after, out.getvalue(), err.getvalue()

    def test_inspect_prints_the_plan_and_writes_nothing(self):
        fake = FakeMediaBTT()
        status, events, before, after, out, _ = self.run_main([], fake)
        self.assertEqual(status, 0)
        self.assertEqual(events, [])
        self.assertEqual(fake.commands("update_menu_item", "update_trigger", "add_new_trigger", "delete_trigger"), [])
        before.assert_not_called()
        after.assert_not_called()
        self.assertIn("after PPause at order 3", out)
        self.assertIn("order fwd: Fwd 3 -> 4", out)

    def test_apply_checkpoints_only_after_saved_verification_with_every_written_uuid(self):
        fake = FakeMediaBTT()
        status, events, before, after, out, _ = self.run_main(["--apply"], fake)
        self.assertEqual(status, 0, out)
        self.assertEqual(events, ["baseline", "backup", "wait", "checkpoint"])
        before.assert_called_once_with(no_checkpoint=False)
        args, kwargs = after.call_args
        self.assertEqual(sorted(args[1]), sorted([PPAUSE, SCRUB, "fwd", "row", "tools"]))
        self.assertEqual((args[2], kwargs), ("install_media_scrub", {"wrote": True}))

    def test_no_checkpoint_flag_and_noop_rerun(self):
        fake = FakeMediaBTT()
        _, _, before, _, _, _ = self.run_main(["--apply", "--no-checkpoint"], fake)
        before.assert_called_once_with(no_checkpoint=True)
        # The fake now holds the installed item; the rerun's page differs only if the script path does.
        status, events, _, after, out, _ = self.run_main(["--apply"], fake)
        self.assertEqual(status, 0)
        self.assertIn("Already configured", out)
        self.assertFalse(after.call_args.kwargs["wrote"])
        self.assertNotIn("backup", events)

    def test_failed_saved_verification_never_checkpoints_and_restores(self):
        fake = FakeMediaBTT()
        original = snapshot(fake)
        status, events, _, after, _, err = self.run_main(["--apply"], fake, saved_ok=False)
        self.assertEqual(status, 1)
        after.assert_not_called()
        self.assertEqual(snapshot(fake), original)
        self.assertIn("Every changed field was restored", err)

    def test_apply_refuses_without_the_cli_script(self):
        fake = FakeMediaBTT()
        status, events, before, _, out, _ = self.run_main(["--apply"], fake, script_exists=False)
        self.assertEqual(status, 1)
        self.assertEqual(fake.commands("update_menu_item", "add_new_trigger"), [])
        before.assert_not_called()

    def test_only_the_page_needs_the_absolute_script_path(self):
        fake = FakeMediaBTT()
        with tempfile.TemporaryDirectory() as directory:
            script = Path(directory) / "has space" / "media_scrub.py"
            plan = cli.build_plan(fake, script)
        source = plan["expected"][PPAUSE]["BTTMenuScriptSettings"]["BTTAppleScriptString"]
        self.assertEqual(source, SOURCE)
        self.assertNotIn(str(script), source)
        self.assertIn(json.dumps({"cli_path": str(script)}), plan["expected"][SCRUB]["BTTMenuItemText"])


if __name__ == "__main__":
    unittest.main()
