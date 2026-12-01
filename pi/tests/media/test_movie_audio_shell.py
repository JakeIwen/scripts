"""Execute the shell playback/check boundaries with temporary command fakes."""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from pi.apps.video_library.config import PLAYER_CPU_WEIGHT, player_launch_prefix
from pi.tests.media import test_video_api_wiring as wiring


ROOT = Path(__file__).resolve().parents[3]


class MovieAudioShellTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        self.events = self.root / 'events'
        self.environment = {
            'HOME': str(self.root), 'PATH': f'{self.bin}:/usr/bin:/bin',
            'XDG_RUNTIME_DIR': str(self.root), 'EVENTS': str(self.events),
            'VAN_PYTHON_PACKAGES': str(ROOT),
            'VAN_VIDEO_SYSTEMD_RUN': str(self.bin / 'systemd-run'),
        }
        self.command('python3', 'case "${FAKE_LAUNCH:-}" in\n'
                     '  fail) printf "%s\\0" --unit=van-video-player --property=CPUWeight=1000; exit 4;;\n'
                     '  empty) exit 0;;\n'
                     '  malformed) printf "%s\\0" --unit=van-video-player; exit 0;;\n'
                     '  unterminated) printf "%s" --unit=van-video-player; exit 0;;\n'
                     f'esac\nexec {sys.executable} "$@"')
        (self.root / 'tmp').mkdir()
        self.environment['TMPDIR'] = str(self.root / 'tmp')
        self.command('systemctl', 'echo "systemctl:$*" >> "$EVENTS"')
        self.command('systemd-run', 'echo vlc >> "$EVENTS"; printf "%s\\n" "$@" > "$ARGV"')
        self.environment['ARGV'] = str(self.root / 'argv')
        self.command('flock', 'exit "${FLOCK_STATUS:-0}"')
        self.command('sleep', 'echo "sleep:$*" >> "$EVENTS"')
        self.command('timeout', 'echo "timeout:$*" >> "$EVENTS"; shift 2; exec "$@"')
        self.command('logger', 'echo "log:$*" >> "$EVENTS"')
        (self.root / 'sns.sh').write_text(
            'echo "sns:$*" >> "$EVENTS"; exit "${SNS_STATUS:-0}"\n'
        )

    def command(self, name, body):
        path = self.bin / name
        path.write_text('#!/bin/bash\n' + body + '\n')
        path.chmod(0o700)

    def run_check(self):
        return subprocess.run(
            ['/bin/bash', str(ROOT / 'pi/scripts/rear_movie_check.sh')],
            env=self.environment, capture_output=True, text=True, timeout=5,
        )

    def test_shell_check_delays_bounds_and_uses_ensure_task(self):
        result = self.run_check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.events.read_text().splitlines(), [
            'sleep:1.5',
            f'timeout:--kill-after=5 45 bash {self.root}/sns.sh ensure_rear_movie',
            'sns:ensure_rear_movie',
        ])

    def test_busy_shell_check_is_coalesced_and_failure_is_logged(self):
        self.environment['FLOCK_STATUS'] = '1'
        self.assertEqual(self.run_check().returncode, 0)
        self.assertFalse(self.events.exists())
        self.environment['FLOCK_STATUS'] = '0'
        self.environment['SNS_STATUS'] = '9'
        self.assertEqual(self.run_check().returncode, 1)
        self.assertIn('Sonos check failed', self.events.read_text())

    def shell(self, call, cwd=None, definitions=()):
        source = (ROOT / 'pi/.bashrc').read_text()
        extract = wiring.DeploymentApiWiringTests._extract_bash_function
        scripts = self.root / 'scripts'
        scripts.mkdir(exist_ok=True)
        (scripts / 'rear_movie_check.sh').write_text(
            (ROOT / 'pi/scripts/rear_movie_check.sh').read_text()
        )
        script = '\n'.join((
            extract(source, 'prep_for_media'), extract(source, 'run_vlc'),
            extract(source, 'vlc_load_launch'), extract(source, 'playf'),
            'kill_media() { echo kill >> "$EVENTS"; }',
            'wake_display() { echo wake >> "$EVENTS"; }',
            'uridecode() { echo "$*"; }',
            'mkvmerge() { echo "{}"; }; node() { echo 0; }',
            'vlcnice() { echo vlcnice >> "$EVENTS"; }',
            'vlc_jump_to_position() { return 0; }',
            *definitions, call + '; status=$?; wait; exit $status',
        ))
        return subprocess.run(
            ['/bin/bash', '-c', script], env=self.environment, cwd=cwd,
            capture_output=True, text=True, timeout=30,
        )

    def run_run_vlc(self, *arguments, cwd=None):
        result = self.shell('run_vlc ' + ' '.join(arguments), cwd=cwd)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result

    def launched_argv(self):
        return (self.root / 'argv').read_text().splitlines()

    def assert_refused_untouched(self, result, message):
        self.assertEqual(result.returncode, 1)
        self.assertIn(message, result.stderr)
        self.assertIn('Current playback is untouched', result.stderr)
        self.assertFalse(self.events.exists(), 'nothing was killed, woken, stopped or launched')
        self.assertEqual(list((self.root / 'tmp').iterdir()), [], 'temp file left behind')

    def test_nonzero_producer_with_markers_is_rejected_before_any_use(self):
        self.environment['FAKE_LAUNCH'] = 'fail'
        result = self.shell('run_vlc /movie.mp4')
        self.assert_refused_untouched(result, 'could not be loaded (python exit 4)')

    def test_empty_output_means_the_old_package(self):
        self.environment['FAKE_LAUNCH'] = 'empty'
        result = self.shell('run_vlc /movie.mp4')
        self.assert_refused_untouched(result, 'older than this .bashrc')

    def test_malformed_output_is_its_own_failure(self):
        self.environment['FAKE_LAUNCH'] = 'malformed'
        result = self.shell('run_vlc /movie.mp4')
        self.assert_refused_untouched(result, 'malformed')
        self.assertNotIn('older than this .bashrc', result.stderr)

    def test_unterminated_nonempty_output_is_malformed_not_old_package(self):
        self.environment['FAKE_LAUNCH'] = 'unterminated'
        result = self.shell('run_vlc /movie.mp4')
        self.assert_refused_untouched(result, 'malformed')
        self.assertNotIn('older than this .bashrc', result.stderr)

    def test_relative_tmpdir_still_launches(self):
        self.environment['TMPDIR'] = 'tmp'
        result = self.shell('run_vlc /movie.mp4', cwd=self.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f'--property=CPUWeight={PLAYER_CPU_WEIGHT}', self.launched_argv())
        self.assertEqual(list((self.root / 'tmp').iterdir()), [])

    def test_missing_package_passes_pythons_own_error_through(self):
        empty = self.root / 'no-package'
        empty.mkdir()
        self.environment['VAN_PYTHON_PACKAGES'] = str(empty)
        result = self.shell('run_vlc /movie.mp4')
        self.assert_refused_untouched(result, 'No module named')

    def test_invalid_config_passes_pythons_own_error_through(self):
        self.environment['VAN_VIDEO_PLAYER_CPU_WEIGHT'] = 'heavy'
        result = self.shell('run_vlc /movie.mp4')
        self.assert_refused_untouched(result, 'invalid literal')

    def test_success_leaves_no_temp_file(self):
        self.run_run_vlc('/movie.mp4')
        self.assertEqual(list((self.root / 'tmp').iterdir()), [])

    def test_jump_returns_success_without_a_saved_position_and_failure_on_a_bad_seek(self):
        definitions = ('sleep() { :; }', 'vlcmd() { echo "seek:$*" >> "$EVENTS"; return "${SEEK:-0}"; }')
        real = (ROOT / 'pi/.bashrc').read_text()
        jump = wiring.DeploymentApiWiringTests._extract_bash_function(real, 'vlc_jump_to_position')
        def run(position, seek):
            self.environment['SEEK'] = str(seek)
            script = '\n'.join((*definitions, jump, f'get_last_position() {{ echo "{position}"; }}',
                                 'vlc_jump_to_position /m.mkv'))
            return subprocess.run(['/bin/bash', '-c', script], env=self.environment,
                                  capture_output=True, text=True, timeout=30)
        self.assertEqual(run('', 0).returncode, 0)
        self.assertEqual(run('0', 0).returncode, 0)
        self.assertEqual(run('90', 0).returncode, 0)
        failed = run('90', 3)
        self.assertEqual(failed.returncode, 3)
        self.assertIn('seek to 90 failed', failed.stderr)

    def test_working_directory_cannot_shadow_the_deployed_config(self):
        shadow = self.root / 'media' / 'pi' / 'apps' / 'video_library'
        shadow.mkdir(parents=True)
        for package in (shadow.parent.parent, shadow.parent, shadow):
            (package / '__init__.py').write_text('')
        (shadow / 'config.py').write_text('print("shadow")\n')
        self.run_run_vlc('/movie.mp4', cwd=self.root / 'media')
        self.assertIn('--property=CPUWeight=' + str(PLAYER_CPU_WEIGHT), self.launched_argv())

    def test_relative_paths_are_absolutized_and_uris_and_dollars_survive(self):
        media = self.root / 'media'
        media.mkdir()
        self.run_run_vlc('./episode.mkv', cwd=media)
        self.assertEqual(self.launched_argv()[-1], f'{media.resolve()}/./episode.mkv')
        self.run_run_vlc("'/a/$HOME and $$.mkv'")
        self.assertEqual(self.launched_argv()[-1], '/a/$$HOME and $$$$.mkv')
        self.environment['filepaths'] = 'http://host/a.mkv b.mkv'
        result = self.shell('run_vlc', cwd=media)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.launched_argv()[-2:],
                         ['http://host/a.mkv', f'{media.resolve()}/b.mkv'])

    def test_launch_failure_reaches_playf_callers(self):
        failing = self.shell(
            'playf movie', definitions=(
                'media_docs_movies() { echo /m.mkv; }',
                'run_vlc() { return 1; }',
            ))
        self.assertEqual(failing.returncode, 1)
        passing = self.shell(
            'playf movie', definitions=(
                'media_docs_movies() { echo /m.mkv; }',
                'run_vlc() { return 0; }',
            ))
        self.assertEqual(passing.returncode, 0)

    def test_legacy_vlc_launch_schedules_check_only_after_start(self):
        self.run_run_vlc('/movie.mp4')
        events = self.events.read_text().splitlines()
        self.assertEqual(events[:2], ['kill', 'wake'])
        self.assertLess(events.index('vlc'), events.index('sns:ensure_rear_movie'))
        self.assertEqual(events.count('sns:ensure_rear_movie'), 1)

    def test_shell_vlc_launches_like_the_app_player_unit(self):
        self.run_run_vlc('/movie.mp4')
        argv = (self.root / 'argv').read_text().splitlines()
        prefix = player_launch_prefix()[1:]  # systemd-run itself is the fake
        self.assertEqual(argv[:len(prefix)], prefix)
        self.assertIn(f'--property=CPUWeight={PLAYER_CPU_WEIGHT}', argv)
        self.assertEqual(argv[len(prefix):][-1], '/movie.mp4')
        self.assertIn('--control=dbus', argv)
        self.assertIn('--sub-track=0', argv)
        events = self.events.read_text().splitlines()
        self.assertIn('systemctl:--user stop van-video-player.service', events)
        self.assertLess(events.index('systemctl:--user stop van-video-player.service'),
                        events.index('vlc'))
        self.assertNotIn('vlcnice', events)

    def test_shell_vlc_keeps_a_single_path_with_spaces_whole(self):
        self.run_run_vlc("'/my movie.mp4'")
        argv = (self.root / 'argv').read_text().splitlines()
        self.assertEqual(argv[-1], '/my movie.mp4')

    def test_ensure_wrapper_is_quiet_skips_mixer_and_execs_python(self):
        self.command('amixer', 'echo mixer >> "$EVENTS"; exit 99')
        self.command('python3', 'echo "$$:$*" >> "$EVENTS"; echo "rear movie: ok"')
        process = subprocess.Popen(
            ['/bin/bash', str(ROOT / 'pi/sns.sh'), 'ensure_rear_movie'],
            env=self.environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True,
        )
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, stderr)
        self.assertEqual(stdout, 'rear movie: ok\n')
        self.assertEqual(self.events.read_text().strip(),
                         f'{process.pid}:-c from sonos_tasks import ensure_rear_movie; ensure_rear_movie()')


if __name__ == '__main__':
    unittest.main()
