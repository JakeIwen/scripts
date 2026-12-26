"""Gated loopback origins and whole-transfer assertions shared by both transports."""
import base64
import hashlib
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

import backup_locks
from offsite_config import RCLONE_VERSION
from pi.tests.backup.offsite_fixtures import command_double
from pi.tests.backup.offsite_lock_fixtures import LockFixtureCase
from pi.tests.backup.offsite_remote_fixtures import RemoteFixture, SECRET, SmbFixture

RESTIC = os.environ.get('OFFSITE_RESTIC')
SERVER = os.environ.get('OFFSITE_REST_SERVER')
RCLONE = os.environ.get('OFFSITE_RCLONE')


class RequestGate:
    """Hold exactly one payload request before the repository answers it."""

    def __init__(self, matches):
        self.matches = matches
        self.arrived = threading.Event()
        self.release = threading.Event()
        self.claim = threading.Lock()

    def hold(self, method, path):
        with self.claim:
            if self.arrived.is_set() or not self.matches(method, path):
                return
            self.arrived.set()
        if not self.release.wait(timeout=180):
            raise TimeoutError('test did not release repository request')


class GatedServer(ThreadingHTTPServer):
    upstream_port: int
    gates: tuple[RequestGate, ...]


class GatedRepositoryHandler(BaseHTTPRequestHandler):
    """Relay fixture-sized REST/WebDAV traffic to a real loopback server."""

    server: GatedServer
    protocol_version = 'HTTP/1.1'

    def request_body(self):
        if self.headers.get('Transfer-Encoding', '').lower() != 'chunked':
            return self.rfile.read(int(self.headers.get('Content-Length', 0)))
        # Go may stream a WebDAV PUT instead of supplying Content-Length.
        body = bytearray()
        while size := int(self.rfile.readline().split(b';', 1)[0], 16):
            body.extend(self.rfile.read(size))
            if self.rfile.read(2) != b'\r\n':
                raise ValueError('invalid fixture HTTP chunk terminator')
        while self.rfile.readline() not in (b'\r\n', b''):
            pass  # discard the optional trailers
        return bytes(body)

    def forward(self):
        upstream = HTTPConnection('127.0.0.1', self.server.upstream_port, timeout=30)
        headers = {key: value for key, value in self.headers.items()
                   if key.lower() not in ('host', 'connection', 'expect', 'transfer-encoding')}
        if 'Destination' in self.headers:
            # WebDAV's MOVE must address the origin that receives the request.
            destination = urllib.parse.urlsplit(self.headers['Destination'])
            if destination.netloc:
                headers['Destination'] = destination._replace(netloc=f'127.0.0.1:{upstream.port}').geturl()
        body = self.request_body()
        try:
            for gate in self.server.gates:
                gate.hold(self.command, self.path)
            upstream.request(self.command, self.path, body=body or None, headers=headers)
            response = upstream.getresponse()
            payload = response.read()
            self.send_response_only(response.status, response.reason)
            for key, value in response.getheaders():
                if key.lower() not in ('connection', 'transfer-encoding', 'content-length'):
                    self.send_header(key, value)
            length = response.getheader('Content-Length', '0') if self.command == 'HEAD' else len(payload)
            self.send_header('Content-Length', str(length))
            self.end_headers()
            self.wfile.write(payload)
        finally:
            upstream.close()

    do_GET = do_HEAD = do_POST = do_DELETE = do_OPTIONS = forward
    do_PROPFIND = do_PROPPATCH = do_MKCOL = do_PUT = do_MOVE = do_COPY = forward

    def log_message(self, format, *args):
        pass


class ConcurrentRemoteCase(LockFixtureCase):
    """Common assertion for REST and rclone; do not fake native repository locking."""

    repo: Path

    def register_repo(self, repo_id):
        marker = {**self.f.marker(), 'repo_id': repo_id}
        known = self.f.cfg.state / 'repos.json'
        known.write_text(json.dumps({'schema': 1, 'repos': {self.f.label: marker}}))
        self.f.cfg.commands['restic'] = RESTIC
        self.f.write_config()

    def start_gates(self, upstream_port, write_method):
        # A receipt lookup also reads data packs. Gate the final restore only.
        restoring = self.f.root / 'restore-started'
        wrapper = command_double('import os, sys\nfrom pathlib import Path\n'
                                 f'if "restore" in sys.argv[1:]: Path({str(restoring)!r}).touch()\n'
                                 f'os.execv({RESTIC!r}, [{RESTIC!r}, *sys.argv[1:]])\n')
        self.f.cfg.commands['restic'] = str(wrapper)
        self.f.write_config()
        self.reader_gate = RequestGate(lambda method, path: method == 'GET' and '/data/' in path
                                       and restoring.exists())
        self.writer_gate = RequestGate(lambda method, path: method == write_method and '/snapshots/' in path)
        server = GatedServer(('127.0.0.1', 0), GatedRepositoryHandler)
        server.upstream_port = upstream_port
        server.gates = (self.reader_gate, self.writer_gate)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 5)
        self.addCleanup(server.shutdown)
        for gate in server.gates:
            self.addCleanup(gate.release.set)
        return f'http://127.0.0.1:{server.server_port}'

    def repository_locks(self):
        return {path.name for path in (self.repo / 'locks').iterdir()
                if re.fullmatch(r'[0-9a-f]{64}', path.name)}

    def finish(self, child):
        out, err = child.communicate(timeout=self.f.command_timeout)
        self.assertEqual(child.returncode, 0, out + err)
        return out

    def stop(self, child):
        # On failure let the real restic processes reap and unlock normally first.
        self.writer_gate.release.set()
        self.reader_gate.release.set()
        if child.poll() is None:
            child.terminate()
            try:
                child.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                super().stop(child)

    def run_overlap(self, receipt, *, reader_first, restore_options=()):
        sample = self.f.cfg.borg / 'sample'
        sample.write_text('new backup content')
        target = self.f.root / 'restored'
        target.mkdir()
        restore = ('restore-test', '--label', self.f.label, '--receipt', receipt['receipt'],
                   '--path', str(sample), '--target', str(target), *restore_options)
        backup = ('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        first, second = (restore, backup) if reader_first else (backup, restore)
        first_gate, second_gate = ((self.reader_gate, self.writer_gate) if reader_first
                                   else (self.writer_gate, self.reader_gate))
        before = self.repository_locks()
        self.assertFalse(before)
        first_child = self.start_at_gate(first, first_gate)
        first_locks = self.repository_locks()
        self.assertEqual(len(first_locks), 1)
        if reader_first:
            self.assert_check_excluded(first_locks)
        second_child = self.start_at_gate(second, second_gate)
        overlap_locks = self.repository_locks()
        self.assertEqual(len(overlap_locks), 2)
        self.assertTrue(first_locks < overlap_locks)
        for slot in backup_locks.CLOUD_SLOTS:
            self.assertFalse(self.free(backup_locks.LockClass.CLOUD, slot), slot)
        self.assertFalse(self.free(backup_locks.LockClass.JOB, backup_locks.OFFSITE_READ))
        before_release = None if reader_first else self.running_upload_evidence(first_child.pid)
        second_gate.release.set()
        second_out = self.finish(second_child)
        self.assertEqual(self.repository_locks(), first_locks)
        self.assertIsNone(first_child.poll())
        for slot, free in ((backup_locks.CLOUD_SLOT, reader_first),
                           (backup_locks.DOWNLOAD_SLOT, not reader_first)):
            self.assertEqual(self.free(backup_locks.LockClass.CLOUD, slot), free, slot)
        saved = self.upload_evidence() if reader_first else None
        if not reader_first:
            self.assertEqual(self.running_upload_evidence(first_child.pid), before_release)
        first_gate.release.set()
        first_out = self.finish(first_child)
        self.assertFalse(self.repository_locks())
        self.assertEqual((target / str(sample).lstrip('/')).read_text(), 'content')
        evidence = json.loads((self.f.cfg.state / 'remote-restore-test.json').read_text())
        self.assertEqual((evidence['result'], evidence['receipt']), ('ok', receipt['receipt']))
        if reader_first:
            self.assertEqual(self.upload_evidence(), saved)
        outcome = json.loads(second_out if reader_first else first_out)['sources']['borg']
        self.assertNotEqual(outcome['receipt'], receipt['receipt'])
        self.assertNotEqual(outcome['snapshot'], receipt['snapshot'])
        listed = self.f.run('receipts', '--label', self.f.label)
        self.assertEqual(listed.returncode, 0, listed.stdout + listed.stderr)
        self.assertEqual({(row['receipt'], row['snapshot']) for row in json.loads(listed.stdout)},
                         {(receipt['receipt'], receipt['snapshot']), (outcome['receipt'], outcome['snapshot'])})

    def start_at_gate(self, argv, gate):
        child = self.f.start(*argv)
        self.addCleanup(self.stop, child)
        self.wait_for(gate.arrived.is_set, child, f'{argv[0]} did not reach the repository request gate',
                      timeout=self.f.command_timeout)
        self.assertIsNone(child.poll())
        return child

    def upload_evidence(self):
        return tuple((self.f.cfg.state / name).read_bytes() for name in ('status.json', 'history.json'))

    def running_upload_evidence(self, pid):
        raw_status, history = self.upload_evidence()
        status = json.loads(raw_status)
        self.assertEqual((status['pid'], status['result']), (pid, 'running'))
        # Restic may report new progress while its snapshot response is held.
        return status['started'], history

    def assert_check_excluded(self, first_locks):
        before = self.upload_evidence()
        check = self.f.run('check', '--remote', '--label', self.f.label)
        self.assertNotEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn('cloud download slot is busy', check.stderr)
        local = self.f.run('check', '--label', self.f.label)
        self.assertNotEqual(local.returncode, 0, local.stdout + local.stderr)
        self.assertIn('offsite-read backup job is running', local.stderr)
        self.assertTrue(self.free(backup_locks.LockClass.CLOUD, backup_locks.CLOUD_SLOT))
        self.assertFalse((self.f.cfg.state / 'remote-check.json').exists())
        self.assertEqual(self.upload_evidence(), before)
        self.assertEqual(self.repository_locks(), first_locks)


@unittest.skipUnless(RESTIC and RCLONE, 'opt-in acceptance: set both OFFSITE_RESTIC and OFFSITE_RCLONE')
class RcloneProtocolFixture(ConcurrentRemoteCase):
    fixture = SmbFixture

    def setUp(self):
        super().setUp()
        self.assertIn('0.19.1', subprocess.check_output([RESTIC, 'version'], text=True, timeout=30))
        self.f.state['installed_rclone'] = RCLONE
        self.f.save()
        self.repo = self.f.root / 'rclone-repo'
        self.repo.mkdir()
        self.env = {key: value for key, value in self.f.env.items()
                    if not key.startswith(('RESTIC_', 'RCLONE_'))}
        self.env['RCLONE_CONFIG'] = ''
        self.assertEqual(subprocess.check_output([RCLONE, 'version'], env=self.env, text=True,
                                                 timeout=30).splitlines()[0], f'rclone v{RCLONE_VERSION}')
        self.local_restic('init')
        self.register_repo(json.loads(self.local_restic('cat', 'config'))['id'])
        self.port = self.start_webdav()

    def local_restic(self, *args):
        result = subprocess.run([RESTIC, '--repo', str(self.repo), '--password-file', str(self.f.cfg.password),
                                 '--no-cache', *args], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def start_webdav(self):
        # rclone still runs its real append-only restic stdio server from the
        # frozen worker tree; WebDAV gives that server a local, gateable origin
        # instead of a real NAS. This does not exercise the SMB wire protocol.
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        server = subprocess.Popen([RCLONE, 'serve', 'webdav', str(self.repo), '--addr', f'127.0.0.1:{port}'],
                                  env=self.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(self.stop_webdav, server)

        def ready():
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=0.5):
                    return True
            except OSError:
                return False

        self.wait_for(ready, server, 'fixture WebDAV origin did not start')
        return port

    def stop_webdav(self, server):
        if server.poll() is None:
            server.terminate()
            try:
                server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait(timeout=10)

    def use_webdav(self, url):
        # On-the-fly remote: neither the worker nor rclone needs a config file.
        self.f.loopback = f"rclone::webdav,url='{url}':"

    def seed_borg(self):
        self.use_webdav(f'http://127.0.0.1:{self.port}')
        seeded = self.f.run('backup', '--remote', '--label', self.f.label, '--only', 'borg')
        self.assertEqual(seeded.returncode, 0, seeded.stdout + seeded.stderr)
        receipt = json.loads(seeded.stdout)['sources']['borg']
        self.use_webdav(self.start_gates(self.port, 'PUT'))
        return receipt

@unittest.skipUnless(RESTIC and SERVER, 'opt-in acceptance: set isolated pinned OFFSITE_RESTIC and OFFSITE_REST_SERVER binaries')
class RestProtocolFixture(ConcurrentRemoteCase):
    def setUp(self):
        self.assertIn('0.19.1', subprocess.check_output([RESTIC, 'version'], text=True))
        self.assertIn('0.14.0', subprocess.check_output([SERVER, '--version'], text=True))
        self.f = RemoteFixture()
        self.addCleanup(self.f.close)
        self.assertEqual(self.f.prepare().returncode, 0)
        self.f.sources()
        self.repo = self.f.root / 'repo-A'
        self.server = None
        self.addCleanup(self.stop_server)
        self.repo_id = self.init_repo(self.repo)
        self.register_repo(self.repo_id)
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            self.port = sock.getsockname()[1]
        self.url = 'http://127.0.0.1:{}/'.format(self.port)
        self.f.loopback = 'rest:' + self.url
        self.start_server(self.repo, self.repo_id)

    def restic(self, repo, *args, check=True):
        env = {key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')}
        result = subprocess.run([RESTIC, '--repo', str(repo), '--password-file', str(self.f.cfg.password),
                                 '--no-cache', *args], env=env, capture_output=True, text=True, timeout=30)
        if check:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result

    def init_repo(self, path):
        self.restic(path, 'init')
        return json.loads(self.restic(path, 'cat', 'config').stdout)['id']

    def start_server(self, repo, repo_id):
        self.stop_server()
        auth = self.f.root / 'fixture.htpasswd'
        auth.write_text(repo_id + ':{SHA}' + base64.b64encode(hashlib.sha1(SECRET.encode()).digest()).decode() + '\n')
        auth.chmod(0o600)
        self.server = subprocess.Popen([SERVER, '--path', str(repo), '--listen', '127.0.0.1:' + str(self.port),
                                        '--htpasswd-file', str(auth), '--append-only'],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            try:
                self.request(repo_id, 'config')
                return
            except OSError:
                if self.server.poll() is not None:
                    self.fail('rest-server exited before loopback readiness')
                time.sleep(0.02)
        self.fail('rest-server did not become ready')

    def stop_server(self):
        if self.server is not None:
            self.server.terminate()
            try:
                self.server.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.server.kill()
                self.server.wait()
            self.server = None

    def request(self, username, path, data=None):
        request = urllib.request.Request(self.url + path, data=data)
        request.add_header('Authorization', 'Basic ' + base64.b64encode((username + ':' + SECRET).encode()).decode())
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=2) as response:
            return response.read()

    def backup(self, source='borg'):
        return self.f.run('backup', '--remote', '--label', self.f.label, '--only', source)
