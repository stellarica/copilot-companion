import json
import math
import struct
import sys
import threading
import urllib.error
import urllib.request
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), *map(str, (ROOT / "vendor").glob("stellarica_copilot-*.whl"))]

from companion.server import Hub  # noqa: E402
from companion.store import Store  # noqa: E402


class Client:
    def __init__(self, base, token=""):
        self.base, self.token = base, token

    def raw(self, method, path, data=None, headers=None):
        request = urllib.request.Request(self.base + path, data=data, method=method, headers={
            **({"Authorization": f"Bearer {self.token}"} if self.token else {}), **(headers or {})})
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                return reply.status, reply.read(), reply.headers
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, exc.read(), exc.headers

    def __call__(self, method, path, body=None):
        status, data, _ = self.raw(method, path, None if body is None else json.dumps(body).encode())
        return status, json.loads(data)

    def login(self, name, password="password1"):
        status, reply = self("POST", "/api/login", {"name": name, "password": password})
        assert status == 200, reply
        return Client(self.base, reply["token"])

    def upload(self, data, query="filename=talk.wav"):
        status, reply, _ = self.raw("POST", f"/api/jobs?{query}", data)
        return status, json.loads(reply)


@pytest.fixture
def store(tmp_path):
    store = Store(tmp_path / "data")
    store.create_user("root", "password1", "admin")
    store.create_user("ana", "password1")
    yield store
    store.close()


@pytest.fixture
def hub(store):
    hub = Hub(("127.0.0.1", 0), store)
    threading.Thread(target=hub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield hub
    hub.shutdown()
    hub.server_close()


@pytest.fixture
def client(hub):
    return Client(f"http://127.0.0.1:{hub.server_address[1]}")


@pytest.fixture
def speech(tmp_path):
    """Two seconds of tone: loud enough to count as speech."""
    path = tmp_path / "speech.wav"
    with wave.open(str(path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(16000)
        out.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 6))) for i in range(32000)))
    return path.read_bytes()


@pytest.fixture
def whisper():
    """A whisper-server that answers with one fixed sentence. `gate` can hold it back."""
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            server.asked.set()
            server.gate.wait(20)
            body = json.dumps({"detected_language": "english",
                               "segments": [{"start": 0, "end": 1.5, "text": " Hello there."}]}).encode()
            self.send_response(server.status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.gate, server.status = threading.Event(), threading.Event(), 200
    server.gate.set()
    server.url = f"http://127.0.0.1:{server.server_address[1]}"
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
    yield server
    server.gate.set()
    server.shutdown()
    server.server_close()
