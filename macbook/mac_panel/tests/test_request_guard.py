from email.message import Message
import json
import os
import subprocess
import sys
import unittest

from panel_contracts import ApiError
from request_guard import guard_request

from panel_paths import DEFAULT_PORT, DIRECTORY, HOME, HOST, ROOT, data_dir, history_dir, port_from_env
from panel_test_support import auth, request, running_server


class RequestTests(unittest.TestCase):
    def test_duplicate_headers_fail_closed(self):
        headers = Message()
        headers['Host'] = HOST
        headers['Host'] = 'evil.example:8769'
        with self.assertRaises(ApiError) as raised:
            guard_request('GET', '/healthz', headers, 'fixture-token')
        self.assertEqual(raised.exception.status, 403)
        headers = Message()
        for name, value in {'Host': HOST, 'X-Panel-Token': 'fixture-token',
                            'Origin': f'http://{HOST}', 'Content-Type': 'application/json'}.items():
            headers[name] = value
        headers['Content-Length'] = '2'
        headers['Content-Length'] = '4'
        with self.assertRaises(ApiError) as raised:
            guard_request('POST', '/api/stop', headers, 'fixture-token')
        self.assertEqual(raised.exception.status, 400)

    def test_dev_port_override_accepts_only_plain_digits(self):
        self.assertEqual(port_from_env({}), DEFAULT_PORT)
        self.assertEqual(port_from_env({'MAC_PANEL_PORT': '8770'}), 8770)
        for bad in ('', 'abc', '87 70', '-1', '0', '65536', '８７７０', '1e3'):
            with self.subTest(value=bad):
                self.assertEqual(port_from_env({'MAC_PANEL_PORT': bad}), DEFAULT_PORT)

    def test_a_dev_port_never_shares_the_installed_record_scratch_or_history(self):
        self.assertEqual(data_dir(DEFAULT_PORT), ROOT / 'tmp/mac-panel')
        self.assertEqual(history_dir(DEFAULT_PORT), HOME / '.local/state/mac-panel')
        self.assertEqual(data_dir(8770), ROOT / 'tmp/mac-panel/port-8770')
        self.assertEqual(history_dir(8770), data_dir(8770))
        code = ('import panel_paths as p; from history_store import HistoryStore; '
                'print(p.RECORD, p.DATA, HistoryStore().path, sep="\\n")')
        installed = ROOT / 'tmp/mac-panel'
        dev = installed / 'port-8770'
        state = HOME / '.local/state/mac-panel'
        for port, explicit, expected in (
                (None, None, (installed / 'ownership.json', installed, state / 'history.sqlite')),
                ('8770', None, (dev / 'ownership.json', dev, dev / 'history.sqlite')),
                ('8770', '/nonexistent/s', (dev / 'ownership.json', dev, '/nonexistent/s/history.sqlite'))):
            env = {key: value for key, value in os.environ.items()
                   if key not in ('MAC_PANEL_PORT', 'MAC_PANEL_STATE_DIR')}
            env.update({key: value for key, value in
                        (('MAC_PANEL_PORT', port), ('MAC_PANEL_STATE_DIR', explicit)) if value})
            with self.subTest(port=port, explicit=explicit):
                result = subprocess.run([sys.executable, '-B', '-c', code], cwd=DIRECTORY, env=env,
                                        capture_output=True, text=True, check=True)
                self.assertEqual(result.stdout.split('\n')[:3], [str(path) for path in expected])

    def test_host_allowlist_follows_the_override(self):
        code = 'import request_guard; print(sorted(request_guard.HOSTS))'
        for override, expected in (('8770', ['127.0.0.1:8770', 'localhost:8770']), (None, sorted([HOST, f'localhost:{DEFAULT_PORT}']))):
            env = {key: value for key, value in os.environ.items() if key != 'MAC_PANEL_PORT'}
            if override:
                env['MAC_PANEL_PORT'] = override
            result = subprocess.run([sys.executable, '-B', '-c', code], cwd=DIRECTORY, env=env,
                                    capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.strip(), str(expected))

    def test_host_allowlist_health_and_security_headers(self):
        with running_server() as server:
            self.assertEqual(server.server_address[0], '127.0.0.1')
            for host in (None, 'evil.example:8769', '127.0.0.1:9999', 'localhost', '[::1]:8769'):
                with self.subTest(host=host):
                    status, headers, _ = request(server, '/healthz', headers={'Host': host})
                    self.assertEqual(status, 403)
                    self.assertNotIn('Access-Control-Allow-Origin', headers)
            for host in (HOST, 'localhost:8769'):
                status, headers, body = request(server, '/healthz', headers={'Host': host})
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)['pid'], server.record['pid'])
                self.assertNotIn('token', json.loads(body))
                self.assertEqual(headers['Cache-Control'], 'no-store')
                self.assertEqual(headers['X-Content-Type-Options'], 'nosniff')
                self.assertEqual(headers['Referrer-Policy'], 'no-referrer')
                self.assertIn("frame-ancestors 'none'", headers['Content-Security-Policy'])
                self.assertNotIn('Access-Control-Allow-Origin', headers)

    def test_token_on_all_api_reads_and_page_injection(self):
        with running_server() as server:
            for token in (None, '', 'wrong'):
                status, _, _ = request(server, '/api/settings', headers={'Host': HOST, 'X-Panel-Token': token})
                self.assertEqual(status, 403)
            status, _, body = request(server, '/', headers={'Host': HOST})
            self.assertEqual(status, 200)
            self.assertIn(f'content="{server.record["token"]}"', body)
            self.assertNotIn('__PANEL_TOKEN__', body)
            self.assertEqual(request(server, '/api/settings', headers=auth(server))[0], 200)

    def test_post_origin_json_limits_and_no_cors(self):
        with running_server() as server:
            cases = [({'Origin': None}, '{}', 403),
                     ({'Origin': 'http://localhost:8769'}, '{}', 403),
                     ({'Origin': 'http://evil.example:8769'}, '{}', 403),
                     ({'Content-Type': 'text/plain'}, '{}', 415),
                     ({}, '{', 400), ({}, '[]', 400), ({}, '{"x":NaN}', 400),
                     ({'Content-Length': '65537'}, b'', 413)]
            for overrides, body, expected in cases:
                with self.subTest(overrides=overrides, body=body):
                    status, headers, _ = request(server, '/api/settings', 'POST', body,
                                                 {**auth(server, True), **overrides})
                    self.assertEqual(status, expected)
                    self.assertNotIn('Access-Control-Allow-Origin', headers)
            self.assertEqual(request(server, '/api/settings', 'POST', '{}', auth(server, True))[0], 200)
            status, headers, _ = request(server, '/api/settings', 'OPTIONS', headers=auth(server))
            self.assertEqual(status, 405)
            self.assertNotIn('Access-Control-Allow-Origin', headers)

    def test_stop_requires_token_and_origin(self):
        with running_server() as server:
            for overrides in ({'X-Panel-Token': 'wrong'}, {'Origin': None}):
                self.assertEqual(request(server, '/api/stop', 'POST', '{}',
                                         {**auth(server, True), **overrides})[0], 403)
                self.assertEqual(request(server, '/healthz', headers={'Host': HOST})[0], 200)
            self.assertEqual(request(server, '/api/stop', 'POST', '{"force":true}', auth(server, True))[0], 400)
            status, _, body = request(server, '/api/stop', 'POST', '{}', auth(server, True))
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(body)['stopping'])


if __name__ == '__main__':
    unittest.main()
