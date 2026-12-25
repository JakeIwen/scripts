"""The loaded display_cab_dimmer script, sample displays and a stand-in dashboard."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import socket
import sys
import threading


SOURCE = Path(__file__).resolve().parents[1] / "scripts/display_cab_dimmer.py"
SPEC = importlib.util.spec_from_file_location("display_cab_dimmer", SOURCE)
dimmer = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = dimmer  # dataclasses resolve annotations through sys.modules
SPEC.loader.exec_module(dimmer)

SERIAL = dimmer.MONITOR_SERIAL
TARGET_ONE = dimmer.DisplayInfo(2, "Q24h-10 (1)", False, 12462, 26280, 1, edid_serial=SERIAL)
TARGET_TWO = dimmer.DisplayInfo(3, "Q24h-10 (2)", False, 12462, 26280, 2, edid_serial=SERIAL)
BUILT_IN = dimmer.DisplayInfo(1, "Built-in Retina Display", True, 1552, 41055, 1)
TV = dimmer.DisplayInfo(4, "SAMSUNG", False, 19501, 1, 1)


class _DashboardHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/api/lights":
            self.send_error(404)
            return
        self.server.gets += 1
        self._write_json(self.server.get_status, self.server.get_payload)

    def do_POST(self):
        if self.path != "/api/lights/brightness":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        self.server.posts.append(self.rfile.read(length).decode("ascii"))
        self._write_json(200, {
            "ok": True,
            "message": "Brightness set to 40%",
            "lighting": {},
        })

    def _write_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, _format, *_args):
        pass


class DashboardServer:
    def __init__(self, payload, status=200):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), _DashboardHandler)
        self.server.get_payload = payload
        self.server.get_status = status
        self.server.gets = 0
        self.server.posts = []
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def url(self):
        host, port = self.server.server_address
        return f"http://{host}:{port}"

    @property
    def gets(self):
        return self.server.gets

    @property
    def posts(self):
        return self.server.posts

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def lights_payload(lights):
    return {
        "ok": True,
        "lighting": {
            "state": "on",
            "on_count": 1,
            "available_count": len(lights),
            "total_count": len(lights),
            "groups": [
                {
                    "id": "galley",
                    "label": "Galley",
                    "state": "on",
                    "lights": [{
                        "entity_id": "light.not_cab",
                        "label": "Not cab",
                        "state": "on",
                        "available": True,
                        "brightness": 100,
                    }],
                },
                {
                    "id": "cab",
                    "label": "Cab",
                    "state": "on",
                    "lights": lights,
                    "power_switch": None,
                },
            ],
        },
    }


def light(entity, state="on", brightness=100, available=True):
    return {
        "entity_id": entity,
        "label": entity,
        "state": state,
        "available": available,
        "brightness": brightness,
    }


def cab(entity, on=True, brightness=100):
    return dimmer.CabLight(entity, on, brightness)


def closed_port_url():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"
