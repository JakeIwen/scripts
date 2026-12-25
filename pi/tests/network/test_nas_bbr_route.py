"""nas_bbr_route.sh through its CLI, with doubles for ip and modprobe."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'nas_bbr_route.sh'
ADDRESS = '100.64.10.20'

# One stateful double for both commands, printing what iproute2 6.1 prints.
DOUBLE = f'''#!{sys.executable} -S
import json, os, sys
from pathlib import Path
path = Path(os.environ['FAKE_STATE'])
state = json.loads(path.read_text())
name, args = os.path.basename(sys.argv[0]), sys.argv[1:]
line = ' '.join([name] + args)
state['calls'].append(line)

def done(code=0):
    path.write_text(json.dumps(state))
    sys.exit(code)

if any(line.startswith(prefix) for prefix in state['fail']):
    done(1)
if name == 'modprobe':
    done()
words = [arg for arg in args if arg not in ('-4', '-o')]
if words[:2] == ['addr', 'show']:
    if state['interface']:
        print('9: tailscale0    inet 100.64.0.1/32 scope global tailscale0')
    done()
if words[:2] == ['rule', 'show']:
    print('0:\\tfrom all lookup local')
    for pref, to in state['rules']:
        print(f'{{pref}}:\\tfrom all to {{to}} lookup {{pref}}')
    print('5270:\\tfrom all lookup 52')
elif words[:2] == ['rule', 'add']:
    state['rules'].append([int(words[words.index('pref') + 1]), words[words.index('to') + 1]])
elif words[:2] == ['rule', 'del']:
    pref = int(words[words.index('pref') + 1])
    found = [rule for rule in state['rules'] if rule[0] == pref]
    if not found:
        done(2)
    state['rules'].remove(found[0])
elif words[:2] == ['route', 'show']:
    for route in state['routes']:
        print(route)
elif words[:2] == ['route', 'flush']:
    if not state['routes']:
        done(2)
    state['routes'] = []
elif words[:2] == ['route', 'replace']:
    dev, algorithm = words[words.index('dev') + 1], words[words.index('congctl') + 1]
    state['routes'] = [f'{{words[2]}} dev {{dev}} scope link congctl {{algorithm}} ']
else:
    done(64)
done()
'''


def setUpModule():
    global BIN
    directory = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    BIN = Path(directory.name)
    (BIN / 'ip').write_text(DOUBLE)
    (BIN / 'ip').chmod(0o755)
    os.link(BIN / 'ip', BIN / 'modprobe')


class NasBbrRouteTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config = Path(directory.name) / 'address.conf'
        self.config.write_text(ADDRESS + '\n')
        self.state = Path(directory.name) / 'state.json'
        self.put(rules=[], routes=[], interface=True, fail=[], calls=[])

    def put(self, **changes):
        state = json.loads(self.state.read_text()) if self.state.exists() else {}
        self.state.write_text(json.dumps({**state, **changes}))

    def get(self, key):
        return json.loads(self.state.read_text())[key]

    def run_script(self, verb):
        env = dict(os.environ, PATH=f'{BIN}:/usr/bin:/bin', FAKE_STATE=str(self.state),
                   NAS_BBR_CONFIG=str(self.config), NAS_BBR_WAIT_SECONDS='0')
        return subprocess.run(['bash', str(SCRIPT), verb], env=env,
                              capture_output=True, text=True, timeout=30)

    def assert_normal_routing(self):
        self.assertEqual((self.get('rules'), self.get('routes')), ([], []))

    def test_start_routes_the_configured_address_through_bbr(self):
        result = self.run_script('start')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.get('rules'), [[5199, ADDRESS]])
        self.assertEqual(self.get('routes'), [f'{ADDRESS} dev tailscale0 scope link congctl bbr '])
        self.assertIn('modprobe tcp_bbr', self.get('calls'))
        status = self.run_script('status')
        self.assertEqual((status.returncode, status.stdout), (0, 'active\n'))

    def test_only_the_private_table_and_rule_are_ever_touched(self):
        for verb in ('start', 'status', 'stop'):
            self.run_script(verb)
        calls = self.get('calls')
        routes = [call for call in calls if ' route ' in call]
        changes = [call for call in calls if ' rule ' in call and not call.endswith('rule show')]
        self.assertTrue(routes and changes)
        for call in routes:
            self.assertIn(' table 5199', call)
        for call in changes:
            self.assertTrue(call.endswith(' pref 5199'), call)
        self.assertIn(f'ip -4 rule add to {ADDRESS} lookup 5199 pref 5199', calls)

    def test_starting_again_keeps_one_rule_and_follows_a_new_address(self):
        self.run_script('start')
        self.assertEqual(self.run_script('start').returncode, 0)
        self.assertEqual(self.get('rules'), [[5199, ADDRESS]])
        self.config.write_text('100.127.255.254\n')
        self.assertEqual(self.run_script('start').returncode, 0)
        self.assertEqual(self.get('rules'), [[5199, '100.127.255.254']])
        self.assertEqual(len(self.get('routes')), 1)

    def test_status_is_inactive_without_the_route_or_the_rule(self):
        status = self.run_script('status')
        self.assertEqual((status.returncode, status.stdout), (3, 'inactive\n'))
        self.run_script('start')
        self.put(routes=[])  # what recreating tailscale0 does
        self.assertEqual(self.run_script('status').returncode, 3)
        self.run_script('start')
        self.put(rules=[])
        self.assertEqual(self.run_script('status').returncode, 3)

    def test_stop_removes_everything_and_is_repeatable(self):
        self.run_script('start')
        self.put(rules=[[5199, ADDRESS], [5199, ADDRESS]])
        for _ in range(2):
            result = self.run_script('stop')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assert_normal_routing()

    def test_stop_reports_a_rule_it_cannot_remove(self):
        self.run_script('start')
        self.put(fail=['ip -4 rule del'])
        self.assertEqual(self.run_script('stop').returncode, 1)

    def test_a_missing_module_or_interface_or_a_refused_change_leaves_no_residue(self):
        for changes in ({'fail': ['modprobe']}, {'interface': False},
                        {'fail': ['ip -4 route replace']}, {'fail': ['ip -4 rule add']}):
            with self.subTest(changes):
                self.put(interface=True, fail=[])
                self.assertEqual(self.run_script('start').returncode, 0)
                self.put(**changes)
                self.assertEqual(self.run_script('start').returncode, 1)
                self.assert_normal_routing()

    def test_an_invalid_address_is_refused_and_clears_the_old_route(self):
        for text in ('', '10.0.0.1', '100.63.0.1', '100.128.0.1', '100.64.0.256', '100.64.0.01',
                     '100.64.0.1/32', f'{ADDRESS} {ADDRESS}', f'{ADDRESS}\n{ADDRESS}', 'nas'):
            with self.subTest(text=text):
                self.config.write_text(ADDRESS)
                self.assertEqual(self.run_script('start').returncode, 0)
                self.config.write_text(text)
                self.assertEqual(self.run_script('start').returncode, 2)
                self.assert_normal_routing()

    def test_a_missing_configuration_is_a_configuration_error(self):
        self.config.unlink()
        self.assertEqual(self.run_script('start').returncode, 2)
        self.assert_normal_routing()


if __name__ == '__main__':
    unittest.main()
