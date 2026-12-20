"""Exercise the stable launcher through Linux flock, not the real systemd service."""
import unittest

from pi.tests.backup import test_offsite_launcher as launcher


@unittest.skipUnless(launcher.userns_available(), 'needs Linux flock, fdinfo and unprivileged user namespaces')
class ScheduledLauncherTests(unittest.TestCase):
    def setUp(self):
        self.host = launcher.OffsiteLauncherTests()
        self.addCleanup(self.host.doCleanups)
        self.host.setUp()

    def test_frozen_scheduled_run_holds_job_and_snapshots_the_remote_programs(self):
        host = self.host
        result = host.run_launcher('scheduled', '--remote')
        self.assertEqual(result.returncode, 0, result.stderr)
        snapshot = host.record('snapshot')
        self.assertEqual(snapshot['argv'], ['create', '--remote'])
        self.assertTrue(snapshot['job_exclusive'] and snapshot['legacy_shared'])
        frozen = host.record('frozen')
        self.assertTrue(frozen['job_fd10_exclusive'])
        self.assertEqual(frozen['argv'], ['scheduled', '--remote'])
        self.assertFalse(frozen['fd9_open'])

    def test_expected_contention_or_ignition_skips_but_flock_error_fails(self):
        host = self.host
        self.assertNotEqual(host.run_launcher('scheduled', '--remote',
                                               VANPI_BACKUP_JOB_LOCK_FLOCK='/bin/false').returncode, 0)
        host.ignition.touch()
        self.assertEqual(host.run_launcher('scheduled', '--remote').returncode, 0)
        host.ignition.unlink()
        for path in (host.legacy, host.job_lock):
            host.hold(path)
            result = host.run_launcher('scheduled', '--remote')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('skip', result.stdout)
        self.assertFalse((host.records / 'snapshot.json').exists())

    def test_source_control_is_root_only_but_takes_no_job_lock_or_snapshot(self):
        host = self.host
        host.hold(host.job_lock)
        host.hold(host.legacy)
        args = ('source-control', '--help')
        denied = host.run_launcher(*args, root=False)
        self.assertEqual((denied.returncode, denied.stderr), (1, 'Run offsite_backup.sh with sudo.\n'))
        self.assertFalse((host.records / 'live.json').exists())
        result = host.run_launcher(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        live = host.record('live')
        self.assertEqual(live['argv'], list(args))
        self.assertFalse(live['offsite_holders'])
        self.assertFalse(live['fd9_open'])
        self.assertFalse((host.records / 'snapshot.json').exists())

    def test_preflight_does_not_copy_and_both_paths_refuse_an_interrupted_deployment(self):
        host = self.host
        self.assertEqual(host.run_launcher('schedule-ready', STUB_EXIT='75').returncode, 75)
        self.assertFalse(host.record('live')['offsite_holders'])
        self.assertEqual(host.run_launcher('schedule-condition', STUB_EXIT='75').returncode, 75)
        self.assertFalse(host.record('live')['offsite_holders'])
        self.assertFalse((host.records / 'snapshot.json').exists())
        (host.records / 'live.json').unlink()
        host.deploy_state.mkdir()
        (host.deploy_state / 'pending').write_text('version=1\nid=20261104T000000Z-42\n')
        for args in (('scheduled', '--remote'), ('schedule-ready',), ('schedule-condition',)):
            result = host.run_launcher(*args)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn('did not finish', result.stderr)
        self.assertFalse((host.records / 'snapshot.json').exists())
        self.assertFalse((host.records / 'live.json').exists())
