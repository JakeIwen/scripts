"""A time-limited operator grant lets only scheduled NAS uploads use verified Starlink.

Evidence is synthetic and admission runs through the real shared cloud_permits; no router,
peer or paid transfer is exercised.
"""
import json
import os
import sys
import time
import unittest
from unittest.mock import patch

from icloud_uplink import connectivity_status
import offsite_schedule as schedule
import offsite_schedule_state as state
import offsite_unlimited as strict
from offsite_config import REMOTE_CONSUMER
from offsite_control import ControlConflict
from offsite_remote import RemoteRepository
from offsite_repository import Interrupted, durable_json
from pi.tests.backup.offsite_remote_fixtures import RetryClock
from pi.tests.backup.offsite_schedule_fixtures import ScheduledCase
from pi.tests.backup.offsite_unlimited_fixtures import (
    ACTIVE_MEMBER, ANTENNA, LINK_DOWN, OFFLINE, PIN, ROUTER, WAN_SSID, WAN_TRACKED, selected_wan, with_lifiwan,
)
from shared.metered.admission import cloud_permits
from shared.metered.records import HostPolicy, SharedConfig

STARLINK = connectivity_status.STARLINK_SSID
OTHER_METERED = 'another-metered-fixture'
BOOT = '11111111-2222-3333-4444-555555555555'
HELD = 'held on a metered or unknown network'
STARLINK_ROUTER = ROUTER.replace(PIN, STARLINK)
# clientwan carries every selected flow; WAN stays online on standby.
STANDBY_ROUTER = selected_wan(ROUTER, rows=ACTIVE_MEMBER)
REJECTED = 'uplink:policy-rejected'


class WindowCase(ScheduledCase):
    def setUp(self):
        super().setUp()
        self.boot = 5000
        self.enterContext(patch.object(state, 'boottime', lambda: self.boot))
        self.boot_file = self.f.root / 'boot_id'
        self.boot_file.write_text(BOOT + '\n')
        self.enterContext(patch.object(state, 'BOOT_ID', self.boot_file))
        self.probes.policy['config']['metered_ssids'] = [STARLINK, OTHER_METERED]
        self.probes.probes.router = STARLINK_ROUTER
        self.verdict = None
        fixture = self.probes.run

        def run(name, *args, **kwargs):
            if name != 'metered' or args != ('admit', REMOTE_CONSUMER):
                return fixture(name, *args, **kwargs)
            if self.verdict is not None:
                return json.dumps(self.verdict)
            allowed, reason = cloud_permits(
                json.loads(kwargs['input_text']), SharedConfig.from_dict(self.probes.policy['config']),
                HostPolicy.from_dict(self.probes.policy['policy']), None, time.time(), REMOTE_CONSUMER)
            return json.dumps({'allowed': allowed, 'reason': reason})

        self.probes.run = run
        self.record = self.cfg.state / state.UPLOAD_WINDOW

    def advance(self, seconds):
        self.clock.advance(seconds)
        self.boot += seconds

    def grant(self, seconds=3600):
        return schedule.grant_upload_window(self.cfg, until=self.clock.time() + seconds)

    def repo(self, *, scheduled=True):
        repo = RemoteRepository(self.cfg, self.probes, self.f.label)
        if scheduled:
            repo.require_unlimited(self.opt, upload_window=lambda: schedule.active_upload_window(self.cfg, self.opt))
        else:
            schedule.bind_manual(repo)
        return repo

    def admitted(self, **options):
        self.repo(**options).network_guard()

    def refused(self, token=None, **options):
        with self.assertRaises(Interrupted) as raised:
            self.admitted(**options)
        cause = str(raised.exception)
        self.assertNotIn(STARLINK, cause)
        if token:
            self.assertIn(token, cause)

    def rewrite(self, **changes):
        durable_json(self.record, {**json.loads(self.record.read_text()), **changes})


class AdmissionTests(WindowCase):
    def test_grant_admits_verified_starlink_through_each_selected_wan(self):
        mixed = ROUTER.replace(ACTIVE_MEMBER, ' clientwan (40%)\n lifiwan (60%)\n')
        only_lifi = OFFLINE.replace(ACTIVE_MEMBER, ' lifiwan (100%)\n')
        antenna = self.probes.probes.member_antenna.replace(WAN_SSID, STARLINK)
        cases = {'clientwan': STARLINK_ROUTER, 'lifiwan': with_lifiwan(only_lifi, STARLINK),
                 'mixed': with_lifiwan(mixed, STARLINK), 'wan': selected_wan(ROUTER)}
        self.probes.probes.member_antenna = antenna
        for name, router in cases.items():
            with self.subTest(name=name):
                self.probes.probes.router = router
                self.record.unlink(missing_ok=True)
                self.refused('uplink:metered-uplink')
                self.grant()
                self.admitted()

    def test_grant_covers_no_other_metered_identity_standby_starlink_or_starwan(self):
        self.grant()
        mixed = ROUTER.replace(ACTIVE_MEMBER, ' clientwan (40%)\n lifiwan (60%)\n').replace(PIN, STARLINK)
        for name, router in {
            'another selected': ROUTER.replace(PIN, OTHER_METERED),
            'another beside Starlink': with_lifiwan(mixed, OTHER_METERED),
            'another on standby': with_lifiwan(STARLINK_ROUTER, OTHER_METERED),
            'Starlink on standby only': with_lifiwan(ROUTER, STARLINK),
            'starwan up': STARLINK_ROUTER.replace('starwan {"up":false}', 'starwan {"up":true}'),
        }.items():
            with self.subTest(name=name):
                self.probes.probes.router = router
                self.refused('uplink:metered-uplink')

    def test_grant_relaxes_no_policy_override(self):
        self.grant()
        pristine = json.dumps(self.probes.policy)
        for field, value in (('mode', {'value': 'metered'}), ('mode', {'value': 'unmetered'}),
                             ('exempt', [REMOTE_CONSUMER]), ('approvals', {REMOTE_CONSUMER: {}})):
            with self.subTest(field=field, value=value):
                self.probes.policy = json.loads(pristine)
                self.probes.policy['policy'][field] = value
                self.refused('metered-status')

    def test_only_the_exact_cost_denial_is_accepted_in_place_of_unmetered(self):
        self.grant()
        for verdict in ({'allowed': True, 'reason': 'unmetered'}, {'allowed': False, 'reason': 'stale uplink evidence'},
                        {'allowed': False, 'reason': HELD, 'extra': 1}, {'allowed': 0, 'reason': HELD},
                        {'allowed': False}, {'allowed': True, 'reason': HELD}):
            with self.subTest(verdict=verdict):
                self.verdict = verdict
                self.refused('metered:')
        self.verdict = {'allowed': False, 'reason': HELD}
        self.admitted()
        self.probes.probes.router = ROUTER
        self.refused('metered:')

    def test_manual_and_unscheduled_paths_stay_metered(self):
        self.grant()
        self.refused('uplink:metered-uplink', scheduled=False)
        # Restore and reads never pin a schedule, so the live metering denial stands.
        with self.assertRaisesRegex(Interrupted, 'metered:policy-hold'):
            RemoteRepository(self.cfg, self.probes, self.f.label).network_guard()


class LifetimeTests(WindowCase):
    def test_refuses_from_the_stop_margin_while_unmetered_continues(self):
        self.grant(600)
        self.advance(600 - state.UPLOAD_STOP_MARGIN - 1)
        self.admitted()
        self.advance(1)
        self.refused('uplink:metered-uplink')
        self.probes.probes.router = ROUTER
        self.admitted()

    def test_clock_rollback_reboot_and_unsynchronized_clock_fail_closed(self):
        self.advance(100)  # a rollback to before issuance must still follow the schedule's enablement
        self.grant(600)
        self.boot += 700
        self.refused('uplink:metered-uplink')
        self.boot -= 700
        self.boot -= 1
        self.refused('uplink:metered-uplink')
        self.boot += 1
        self.clock.wall -= 1
        self.refused('uplink:metered-uplink')
        self.clock.wall += 1
        self.synchronized.unlink()
        self.refused('uplink:metered-uplink')
        self.synchronized.touch()
        self.boot_file.write_text('99999999-2222-3333-4444-555555555555\n')
        self.refused('uplink:metered-uplink')
        self.boot_file.write_text('not a boot id')
        self.refused('uplink:metered-uplink')
        self.boot_file.write_text(BOOT)
        self.admitted()

    def test_unusable_records_add_nothing_and_leave_unmetered_admission_alone(self):
        self.grant()
        good = self.record.read_text()
        row = json.loads(good)

        def write(text, mode=0o600):
            self.record.unlink(missing_ok=True)
            self.record.write_text(text)
            self.record.chmod(mode)

        def link():
            target = self.f.root / 'linked-window'
            target.write_text(good)
            target.chmod(0o600)
            self.record.unlink()
            self.record.symlink_to(target)

        changed = lambda **values: lambda: write(json.dumps({**row, **values}))
        cases = {
            'malformed': lambda: write('{'), 'not an object': lambda: write('[]'),
            'revoked': lambda: write('null'), 'extra key': changed(ssid='x'),
            'missing key': lambda: write(json.dumps({k: v for k, v in row.items() if k != 'boot_id'})),
            'bool epoch': changed(until=True), 'float epoch': changed(until=float(row['until'])),
            'too long': changed(until=row['issued_at'] + 86401), 'wrong label': changed(label='elsewhere'),
            'wrong repository': changed(repo_id='d' * 64), 'earlier enablement': changed(enabled_at=1),
            'oversized': lambda: write(good.rstrip() + ' ' * 5000), 'readable by others': lambda: write(good, 0o644),
            'owner-only but not 0600': lambda: write(good, 0o400), 'symlink': link,
        }
        for name, corrupt in cases.items():
            with self.subTest(name=name):
                corrupt()
                self.probes.probes.router = STARLINK_ROUTER
                self.refused('uplink:metered-uplink')
                self.probes.probes.router = ROUTER
                self.admitted()

    def test_revocation_expiry_or_replacement_between_probes_refuses_that_pass(self):
        def replace_record():
            self.rewrite(until=json.loads(self.record.read_text())['until'] + 1)

        fixture = self.probes.run
        changes = {'revoked': lambda: schedule.revoke_upload_window(self.cfg), 'expired': lambda: self.advance(3600),
                   'replaced': replace_record, 'clock lost': self.synchronized.unlink}
        # The grant has been read by admission; only the closing recheck can still see these.
        for step in (('metered', 'admit'), ('route',)):
            for name, change in changes.items():
                with self.subTest(step=step, name=name):
                    self.synchronized.touch()
                    self.record.unlink(missing_ok=True)
                    self.grant()

                    def run(command, *args, step=step, change=change, **kwargs):
                        result = fixture(command, *args, **kwargs)
                        if (command, *args)[:len(step)] == step:
                            change()
                        return result

                    self.probes.run = run
                    self.refused('uplink:metered-uplink')
                    self.probes.run = fixture


class PausedTests(RetryClock, WindowCase):
    def test_a_paused_transfer_resumes_on_starlink_only_while_the_grant_still_holds(self):
        self.commands = self.probes
        self.lines = []
        self.enterContext(patch('offsite_remote._write_diagnostics', self.capture_diagnostics))
        change = [None]

        def recover(_):
            self.probes.probes.router = STARLINK_ROUTER
            change[0]()

        clock = self.fake_clock(after_pause=recover)
        for name, apply, resumes in (('held', lambda: None, True),
                                     ('revoked', lambda: schedule.revoke_upload_window(self.cfg), False),
                                     ('expired', lambda: self.advance(3600), False)):
            with self.subTest(name=name):
                self.record.unlink(missing_ok=True)
                self.grant()
                self.probes.probes.router = STARLINK_ROUTER
                repo = self.repo()
                repo.verify()
                clock.events.clear()
                change[0] = apply
                self.probes.probes.router = LINK_DOWN.replace(ACTIVE_MEMBER, '')
                if resumes:
                    repo.network_guard()
                    self.assertEqual(clock.events, ['paused', 'resumed'])
                else:
                    with self.assertRaisesRegex(Interrupted, 'uplink:metered-uplink'):
                        repo.network_guard()
                    self.assertEqual(clock.events, ['paused'])
        self.assertNotIn(STARLINK, self.diagnostics_text)


class ScheduledRunTests(WindowCase):
    def test_readiness_and_the_frozen_worker_use_the_grant(self):
        self.ready(os.EX_TEMPFAIL)
        self.tick()
        self.assertFalse(self.named('restic'))
        self.advance(state.NETWORK_RETRY)
        self.grant()
        self.ready()
        log = self.tick()
        self.assertTrue(self.named('restic'))
        self.assertEqual(self.progress()['last_reason'], state.Reason.OK)
        self.assertNotIn(STARLINK, log)

    def test_revocation_during_a_transfer_stops_it_with_the_network_retry(self):
        self.grant()

        def revoke(commands, name, args):
            if name == 'restic' and 'backup' in args:
                schedule.revoke_upload_window(self.cfg)

        self.on_command = revoke
        log = self.tick()
        self.assertIn('after-identity-verification:uplink:metered-uplink', log)
        self.assertEqual(self.status()['result'], 'interrupted')
        self.assertEqual((self.progress()['last_reason'], self.progress()['next_at']),
                         (state.Reason.NETWORK, self.clock.time() + state.NETWORK_RETRY))


class StandbyCase(WindowCase):
    def setUp(self):
        super().setUp()
        self.probes.probes.router = STANDBY_ROUTER
        self.proof = self.probes.probes.member_antenna.replace(WAN_SSID, STARLINK)
        self.probes.probes.member_antenna = self.proof

    def unproven(self):
        """(name, expected refusal, antenna answer or probe fault) for every failed standby proof."""
        def answer(text):
            return lambda: setattr(self.probes.probes, 'member_antenna', text)

        def fault(field):
            return lambda: setattr(self.probes.probes, field, 'member_antenna')

        return (
            ('unassociated', REJECTED, answer(self.proof.replace('02:00:00:00:00:02', 'Not-Associated'))),
            ('unrelated unlisted', REJECTED, answer(self.proof.replace(STARLINK, 'unlisted-fixture'))),
            ('driver and target differ', REJECTED,
             answer(self.proof.replace(f'{strict.ANTENNA_TARGET}\n{STARLINK}', f'{strict.ANTENNA_TARGET}\nother'))),
            ('malformed', REJECTED, answer(ANTENNA)),
            ('ssh failed', REJECTED, fault('failed')),
            ('ssh timeout', REJECTED, fault('timed_out')),
            ('other listed metered', 'uplink:metered-uplink', answer(self.proof.replace(STARLINK, OTHER_METERED))),
        )

    def reset_antenna(self):
        self.probes.probes.member_antenna = self.proof
        self.probes.probes.failed = self.probes.probes.timed_out = None


class StandbyTests(StandbyCase):
    def test_only_a_live_grant_admits_verified_starlink_on_standby_wan(self):
        self.refused(REJECTED)
        self.assertEqual(self.probes.calls[0], ('uplink', (strict.ROUTER_FLAG,)))
        self.grant(600)
        self.refused(REJECTED, scheduled=False)
        self.probes.calls.clear()
        self.admitted()
        self.assertEqual(self.probes.calls[0], ('uplink', (strict.WINDOW_ROUTER_FLAG,)))
        self.assertIn(('uplink', (strict.ANTENNA_MEMBER_FLAG,)), self.probes.calls)
        self.advance(600)
        self.refused(REJECTED)

    def test_unproven_or_unlisted_standby_refuses(self):
        self.grant()
        for name, token, apply in self.unproven():
            with self.subTest(name=name):
                self.reset_antenna()
                apply()
                self.refused(token)
        self.reset_antenna()
        self.probes.policy['config']['metered_ssids'] = [OTHER_METERED]
        self.refused(REJECTED)

    def test_standby_exception_needs_online_tracking_and_no_other_metered_selection(self):
        self.grant()
        for tracker in ('wan is connecting and tracking is active (3)', 'wan is disabled and tracking is paused'):
            with self.subTest(tracker=tracker):
                self.probes.probes.router = STANDBY_ROUTER.replace(WAN_TRACKED, tracker)
                self.refused(REJECTED)
        self.probes.probes.router = STANDBY_ROUTER.replace(PIN, OTHER_METERED)
        self.refused('uplink:metered-uplink')

    def test_partial_route_never_qualifies_for_online_standby_proof(self):
        self.grant()
        self.probes.probes.router = selected_wan(OFFLINE, rows=' clientwan (99%)\n')
        self.refused(REJECTED)
        self.assertNotIn(('uplink', (strict.ANTENNA_MEMBER_FLAG,)), self.probes.calls)

    def test_known_selected_outage_outranks_a_failed_standby_probe(self):
        self.grant()
        self.probes.probes.router = selected_wan(OFFLINE, rows=ACTIVE_MEMBER)
        self.probes.probes.failed = 'member_antenna'
        self.refused('uplink:clientwan-offline')

    def test_cost_verdict_must_match_what_is_selected(self):
        self.grant()
        self.verdict = {'allowed': False, 'reason': HELD}
        self.refused('metered:')
        self.verdict = {'allowed': True, 'reason': 'unmetered', 'extra': True}
        self.refused('metered:invalid-response')
        self.probes.probes.router = STANDBY_ROUTER.replace(PIN, STARLINK)
        self.verdict = None
        self.admitted()
        self.verdict = {'allowed': True, 'reason': 'unmetered'}
        self.refused('metered:')

    def test_late_grant_or_list_change_refuses_a_standby_pass(self):
        fixture = self.probes.run

        def unlist():
            self.probes.policy['config']['metered_ssids'] = [OTHER_METERED]

        changes = {'revoked': lambda: schedule.revoke_upload_window(self.cfg), 'expired': lambda: self.advance(3600),
                   'unlisted': unlist}
        for step in (('metered', 'admit'), ('route',)):
            for name, change in changes.items():
                with self.subTest(step=step, name=name):
                    self.probes.policy['config']['metered_ssids'] = [STARLINK, OTHER_METERED]
                    self.record.unlink(missing_ok=True)
                    self.grant()

                    def run(command, *args, step=step, change=change, **kwargs):
                        result = fixture(command, *args, **kwargs)
                        if (command, *args)[:len(step)] == step:
                            change()
                        return result

                    self.probes.run = run
                    self.refused()
                    self.probes.run = fixture


class ScheduledStandbyTests(StandbyCase):
    def test_readiness_and_worker_accept_the_verified_standby(self):
        self.grant()
        self.ready()
        self.tick()
        self.assertTrue(self.named('restic'))
        self.assertEqual(self.progress()['last_reason'], state.Reason.OK)

    def test_failed_standby_proof_keeps_the_network_cadence(self):
        self.grant()
        for name, token, apply in self.unproven():
            with self.subTest(name=name):
                self.calls.clear()
                self.ledger.unlink(missing_ok=True)
                self.reset_antenna()
                apply()
                with patch('offsite_remote._write_diagnostics') as diagnostics:
                    log = self.tick()
                self.assertIn(f'[before-identity-verification:{token}]', log)
                if token == REJECTED:
                    self.assertIn('wan-not-tracked-offline', str(diagnostics.call_args_list))
                self.assertFalse(self.named('restic'))
                progress = self.progress()
                self.assertEqual((progress['last_reason'], progress['failures'], progress['next_at']),
                                 (state.Reason.NETWORK, 0, self.clock.time() + state.NETWORK_RETRY))
                self.advance(state.NETWORK_RETRY)


class OperatorTests(WindowCase):
    def test_grant_is_a_bounded_private_record_of_this_enablement(self):
        now = self.clock.time()
        window = self.grant()
        self.assertEqual(self.record.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.record.read_text()), {
            'schema': 1, 'label': self.f.label, 'repo_id': self.opt['repo_id'], 'enabled_at': self.opt['enabled_at'],
            'issued_at': now, 'until': now + 3600, 'boot_id': BOOT, 'issued_boottime': self.boot})
        self.assertEqual(schedule.active_upload_window(self.cfg, self.opt), window)
        with self.assertRaises(AttributeError):
            window.until = now + 7200

    def test_grant_refuses_bad_expiry_state_caller_and_a_live_grant(self):
        now = self.clock.time()
        for until in (now - 1, now + state.UPLOAD_STOP_MARGIN, now + 86401, now + 600.0, str(now + 600)):
            with self.subTest(until=until), self.assertRaises(ValueError):
                schedule.grant_upload_window(self.cfg, until=until)
        with patch.object(schedule.os, 'geteuid', return_value=self.cfg.owner + 1), self.assertRaises(RuntimeError):
            self.grant()
        self.synchronized.unlink()
        with self.assertRaises(ValueError):
            self.grant()
        self.synchronized.touch()
        durable_json(self.cfg.state / state.SCHEDULE, {**self.opt, 'enabled': False})
        with self.assertRaises(ValueError):
            self.grant()
        durable_json(self.cfg.state / state.SCHEDULE, self.opt)
        self.assertFalse(self.record.exists())
        self.grant(600)
        before = self.record.read_bytes()
        with self.assertRaises(ControlConflict):
            self.grant(1200)
        self.assertEqual(self.record.read_bytes(), before)
        self.advance(600)
        self.grant(1200)

    def test_revoke_works_without_schedule_or_clock_and_never_overwrites_unsafe_files(self):
        schedule.revoke_upload_window(self.cfg)
        self.assertFalse(self.record.exists())
        self.grant()
        self.synchronized.unlink()
        (self.cfg.state / state.SCHEDULE).unlink()
        schedule.revoke_upload_window(self.cfg)
        self.assertIsNone(json.loads(self.record.read_text()))
        self.record.write_text('{')
        schedule.revoke_upload_window(self.cfg)
        self.assertIsNone(json.loads(self.record.read_text()))
        self.record.write_text('{')
        self.record.chmod(0o644)
        with self.assertRaises(ValueError):
            schedule.revoke_upload_window(self.cfg)
        self.assertEqual(self.record.read_text(), '{')


@unittest.skipUnless(sys.platform == 'linux', 'needs the Linux boot UUID and CLOCK_BOOTTIME')
class KernelClockTests(unittest.TestCase):
    def test_kernel_supplies_the_boot_identity_and_a_monotonic_boot_clock(self):
        self.assertEqual(state.boot_id(), state.boot_id())
        first = state.boottime()
        self.assertIs(type(first), int)
        self.assertLessEqual(first, state.boottime())


if __name__ == '__main__':
    unittest.main()
