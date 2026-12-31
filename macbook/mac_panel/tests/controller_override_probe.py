"""Child of test_panel_service: run controller verbs with stubbed launchd, HTTP and sockets.

argv: a scratch directory. Prints what the verbs touched as JSON. MAC_PANEL_PORT is read at
import time, which is why this needs its own process.
"""
import io
import json
from pathlib import Path
import plistlib
import sys
from unittest.mock import patch

import ownership_record
import service_controller
import service_http
from cli_runner import CommandResult
from service_configuration import configuration

scratch = Path(sys.argv[1])
touched = {'urls': [], 'ports': [], 'records': [], 'launchctl': []}
job = {'loaded': True, 'generation': 1}
token = 'fixture-' * 4


def record():
    return {'pid': 40 + job['generation'], 'instance': f'instance-{job["generation"]}-' + 'x' * 20,
            'token': token, 'port': 8769, 'started_at': 1.0}


class Runner:
    def run(self, argv, timeout=30, env=None):
        verb = argv[1]
        touched['launchctl'].append(verb)
        if verb == 'bootout':
            job['loaded'] = False
        if verb == 'bootstrap':
            job.update(loaded=True, generation=job['generation'] + 1)
        if verb == 'print-disabled':
            return CommandResult(0, 'disabled services = {\n}\n')
        if verb == 'print' and argv[2].count('/') == 2:
            if not job['loaded']:
                return CommandResult(113, 'Could not find service')
            return CommandResult(0, f'state = running\npid = {record()["pid"]}\n')
        return CommandResult(0, '')


class Opener:
    def open(self, request, timeout):
        url = request if isinstance(request, str) else request.full_url
        touched['urls'].append(url)
        if not job['loaded']:
            raise OSError('nothing listening')
        if url.endswith('/api/stop'):
            job['generation'] += 1  # KeepAlive starts a fresh instance.
            response = io.BytesIO(b'{}')
        else:
            current = record()
            response = io.BytesIO(json.dumps({'ok': True, 'pid': current['pid'],
                                              'instance': current['instance']}).encode())
        response.status = 200
        return response


class Socket:
    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def settimeout(self, _):
        pass

    def connect_ex(self, address):
        touched['ports'].append(address[1])
        return 0 if job['loaded'] else 61


def read_installed(path, *args):
    """The real reader, fed the fake installed record in place of whatever path was asked for."""
    touched['records'].append(str(path))
    stand_in = scratch / 'owner.json'
    ownership_record.write_record(stand_in, record())
    return real_read(stand_in, *args)


real_read = ownership_record.read_record
plist, prepared = scratch / 'installed.plist', scratch / 'prepared.plist'
for path in (plist, prepared):
    path.write_bytes(plistlib.dumps(configuration()))
with patch.object(service_http, 'read_record', read_installed), \
        patch.object(service_controller, 'read_record', read_installed, create=True), \
        patch.object(service_http.socket, 'socket', Socket), \
        patch.object(service_controller, 'PYTHON', Path(sys.executable)):
    http = service_http.ServiceHttp()
    http.opener = Opener()
    default_prepared = service_controller.PanelService(Runner(), http).prepared
    # A stand-in: the real prepared plist exists only where the panel was installed.
    service = service_controller.PanelService(Runner(), http, plist, prepared)
    status = service.status()
    results = {'healthy': status['healthy'], 'url': status['url'], 'log': status['log'],
               'prepared': str(default_prepared), 'record_path': str(http.record_path)}
    results['restarted'] = service.restart()['verified']
    results['stopped'] = service.stop()['stopped']
    results['started'] = service.start()['healthy']
print(json.dumps({**results, **touched}))
