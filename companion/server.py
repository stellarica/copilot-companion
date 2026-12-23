"""The hub's HTTP side: the app's API, the admin API, the PCs' API and the two web apps."""

from __future__ import annotations

import json
import mimetypes
import re
import secrets
import shutil
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__, exports
from .store import ApiError, Store, new_id

WEB = Path(__file__).resolve().parent.parent / "web"
MAX_JSON = 32 * 1024 * 1024  # a many-hour transcript fits easily
MAX_AUDIO = 2 * 1024**3
KEEP_FREE = 1024**3  # refuse uploads that would leave the disk with less
CLAIM_WAIT_S = 25
TICKET_S = 600
LOGIN_TRIES, LOGIN_WINDOW_S = 10, 600
# The Android app is a page on http://localhost. Nothing uses cookies, so this gives other sites nothing.
APP_ORIGINS = ("http://localhost", "https://localhost", "capacitor://localhost")
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self' blob:;"
                               " object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'",
    "Referrer-Policy": "no-referrer",
}


class Hub(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address: tuple[str, int], store: Store) -> None:
        self.store, self.started = store, time.time()
        self.tickets: dict[str, tuple[float, str, str]] = {}  # ticket: (expires, job, "txt"... or "audio")
        self.tries: dict[tuple[str, str], list[float]] = {}
        self.guard = threading.Lock()
        self._closing = threading.Event()
        super().__init__(address, Handler)
        threading.Thread(target=self._housekeeping, name="housekeeping", daemon=True).start()

    def _housekeeping(self) -> None:
        while not self._closing.wait(5):
            try:
                self.store.expire_leases()
            except Exception as exc:  # one bad pass must not end the thread
                print(f"[error] housekeeping: {exc!r}", flush=True)
            now = time.time()
            with self.guard:
                self.tickets = {k: v for k, v in self.tickets.items() if v[0] > now}
                self.tries = {k: v for k, v in self.tries.items() if v[-1] > now - LOGIN_WINDOW_S}

    def server_close(self) -> None:
        self._closing.set()
        super().server_close()


ROUTES: list[tuple[str, re.Pattern[str], str, str]] = []


def route(method: str, pattern: str, access: str = "user") -> Any:
    def add(func: Any) -> Any:
        ROUTES.append((method, re.compile(pattern), access, func.__name__))
        return func
    return add


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 120
    server: Hub

    def log_message(self, *args: Any) -> None:
        pass

    # -- plumbing ----------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    do_HEAD = do_GET

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PATCH(self) -> None:  # noqa: N802
        self._dispatch("PATCH")

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self._cors()
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PATCH, DELETE")
        self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Access-Control-Max-Age", "600")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cors(self) -> None:
        origin = self.headers.get("Origin")
        if origin in APP_ORIGINS:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")

    def _dispatch(self, method: str) -> None:
        self.store = self.server.store
        url = urlsplit(self.path)
        self.query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        self.body_left = self._content_length()
        path = unquote(url.path)
        try:
            if self.body_left < 0:
                raise ApiError(411, "Content-Length is required")
            for verb, pattern, access, name in ROUTES:
                match = pattern.fullmatch(path)
                if match and verb == method:
                    self._authorize(access)
                    return getattr(self, name)(*match.groups())
            if method == "GET" and not path.startswith("/api/"):
                return self._static(path)
            raise ApiError(404, "Not found")
        except ApiError as exc:
            self._json({"error": str(exc)}, exc.status)
        except (ConnectionError, TimeoutError):
            self.close_connection = True
        except Exception as exc:
            print(f"[error] {method} {path}: {exc!r}", flush=True)
            self._json({"error": "Internal error. See the server's log"}, 500)

    def _content_length(self) -> int:
        if self.headers.get("Transfer-Encoding"):
            return -1
        try:
            return int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return -1

    def _token(self) -> str:
        scheme, _, token = (self.headers.get("Authorization") or "").partition(" ")
        return token.strip() if scheme.lower() == "bearer" else ""

    def _authorize(self, access: str) -> None:
        if access == "open":
            return
        if access == "pc":
            self.pc = self.store.pc_by_token(self._token())
            if not self.pc:
                raise ApiError(401, "This PC's token is not valid")
            return
        self.user = self.store.user_by_token(self._token())
        if not self.user:
            raise ApiError(401, "Please sign in")
        if access == "admin" and self.user["role"] != "admin":
            raise ApiError(403, "Only admins can do this")

    def _read(self, size: int) -> bytes:
        data = self.rfile.read(min(size, self.body_left))
        self.body_left -= len(data)
        return data

    def _input(self) -> dict[str, Any]:
        if self.body_left > MAX_JSON:
            raise ApiError(413, "The request is too large")
        try:
            data = json.loads(self._read(self.body_left) or b"{}")
        except ValueError:
            raise ApiError(400, "Invalid JSON") from None
        if not isinstance(data, dict):
            raise ApiError(400, "Expected a JSON object")
        return data

    def _head(self, status: int, content_type: str, length: int, headers: dict[str, str] | None = None) -> None:
        if self.body_left:  # never read, so the connection cannot be reused
            self.close_connection = True
        self.send_response(status)
        self._cors()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(length))
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in {"Cache-Control": "no-store", **(headers or {})}.items():
            self.send_header(key, value)
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()

    def _bytes(self, data: bytes, content_type: str, status: int = 200, headers: dict[str, str] | None = None) -> None:
        self._head(status, content_type, len(data), headers)
        if self.command != "HEAD":
            self.wfile.write(data)

    def _json(self, data: Any, status: int = 200) -> None:
        self._bytes(json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8", status)

    def _file(self, path: Path, headers: dict[str, str], content_type: str) -> None:
        """Send a file, honouring one byte range so players can seek."""
        try:
            source = path.open("rb")
        except FileNotFoundError:
            raise ApiError(404, "The audio is gone") from None
        with source:
            size = path.stat().st_size
            start, end, status = 0, size - 1, 200
            match = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range") or "")
            if match and any(match.groups()):
                first, last = match.groups()
                start = int(first) if first else max(0, size - int(last))
                end = min(int(last), size - 1) if first and last else size - 1
                if start > end:
                    raise ApiError(416, "Range not satisfiable")
                status = 206
                headers = {**headers, "Content-Range": f"bytes {start}-{end}/{size}"}
            self._head(status, content_type, end - start + 1, {**headers, "Accept-Ranges": "bytes"})
            if self.command == "HEAD":
                return
            source.seek(start)
            left = end - start + 1
            while left > 0 and (chunk := source.read(min(left, 1 << 18))):
                self.wfile.write(chunk)
                left -= len(chunk)

    def _static(self, path: str) -> None:
        if path == "/admin":
            self._bytes(b"", "text/plain", 301, {"Location": "/admin/"})
            return
        folder, name = (WEB / "admin", path[7:]) if path.startswith("/admin/") else (WEB / "app", path[1:])
        name = name or "index.html"
        files = {f.name: f for f in folder.iterdir() if f.is_file()}  # flat folders, so no path to escape with
        if name not in files:
            raise ApiError(404, "Not found")
        kind = mimetypes.guess_type(name)[0] or "application/octet-stream"
        if kind.startswith("text/") or kind.endswith("javascript"):
            kind += "; charset=utf-8"
        self._bytes(files[name].read_bytes(), kind, headers={"Cache-Control": "no-cache", **PAGE_HEADERS})

    # -- signing in --------------------------------------------------------

    @route("GET", "/api/health", "open")
    def health(self) -> None:
        self._json({"service": "copilot-companion", "version": __version__})

    @route("POST", "/api/login", "open")
    def login(self) -> None:
        data = self._input()
        name, password = str(data.get("name") or ""), str(data.get("password") or "")
        key, now = (self.client_address[0], name.strip().lower()[:60]), time.time()
        with self.server.guard:
            recent = [t for t in self.server.tries.get(key, []) if t > now - LOGIN_WINDOW_S]
            if len(recent) >= LOGIN_TRIES:
                raise ApiError(429, "Too many attempts. Try again in a few minutes")
            self.server.tries[key] = [*recent, now]
        found = self.store.login(name, password[:256])
        if not found:
            raise ApiError(401, "Wrong name or password")
        with self.server.guard:
            self.server.tries.pop(key, None)
        self._json({"token": found[0], "user": self._me(found[1])})

    def _me(self, user: dict[str, Any]) -> dict[str, Any]:
        pc = self.store.pc(user["pc_id"])
        return {**user, "pc": {"name": pc["name"], "online": pc["online"]}}

    @route("GET", "/api/me")
    def me(self) -> None:
        self._json(self._me(self.user))

    @route("PATCH", "/api/me")
    def update_me(self) -> None:
        data = self._input()
        if set(data) != {"keep_audio"}:
            raise ApiError(400, "Only keep_audio can be changed here")
        self._json(self._me(self.store.update_user(self.user["id"], data)))

    @route("POST", "/api/logout")
    def logout(self) -> None:
        self.store.logout(self._token())
        self._json({})

    @route("POST", "/api/password")
    def password(self) -> None:
        data = self._input()
        self._json({"token": self.store.change_password(self.user["id"], data.get("old"), data.get("new"))})

    # -- recordings ----------------------------------------------------------

    @route("GET", "/api/jobs")
    def jobs(self) -> None:
        self._json({"jobs": self.store.jobs(self.user["id"]), "user": self._me(self.user)})

    @route("POST", "/api/jobs")
    def upload(self) -> None:
        """The audio is the request body; everything else is in the query."""
        self.store.check_pc_works(self.user["pc_id"])
        filename = re.sub(r"[\x00-\x1f/\\]", "_", self.query.get("filename") or "recording")[-120:]
        language = self.query.get("language") or "auto"
        if not re.fullmatch(r"[a-z]{2,3}|auto", language):
            raise ApiError(400, "Unknown language")
        keep = self.query.get("keep_audio")
        size = self.body_left
        if size == 0:
            raise ApiError(400, "The file is empty")
        if size > MAX_AUDIO:
            raise ApiError(413, f"The file is larger than {MAX_AUDIO // 1024**3} GB")
        if shutil.disk_usage(self.store.data_dir).free - size < KEEP_FREE:
            raise ApiError(507, "The server is out of disk space")
        job_id = new_id("job")
        path = self.store.audio_path(job_id)
        try:
            with path.open("xb") as out:
                while self.body_left:
                    chunk = self._read(1 << 18)
                    if not chunk:
                        raise ConnectionError("upload cut short")
                    out.write(chunk)
            self.store.add_job(job_id, self.user, filename, size, language,
                               self.user["keep_audio"] if keep is None else keep == "1")
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        self._json(self.store.job(job_id), 201)

    @route("GET", r"/api/jobs/(\w+)")
    def job(self, job_id: str) -> None:
        self._json({**self.store.job(job_id, self.user["id"]), "segments": self.store.segments(job_id)})

    @route("PATCH", r"/api/jobs/(\w+)")
    def update_job(self, job_id: str) -> None:
        self.store.job(job_id, self.user["id"])
        self._json(self.store.update_job(job_id, self._input()))

    @route("DELETE", r"/api/jobs/(\w+)")
    def delete_job(self, job_id: str) -> None:
        self.store.job(job_id, self.user["id"])
        self.store.delete_job(job_id)
        self._json({})

    @route("POST", r"/api/jobs/(\w+)/cancel")
    def cancel_job(self, job_id: str) -> None:
        self.store.job(job_id, self.user["id"])
        self.store.cancel_job(job_id)
        self._json({})

    @route("POST", r"/api/jobs/(\w+)/retry")
    def retry_job(self, job_id: str) -> None:
        """On the PC the user has now, which may not be the one that failed."""
        if self.store.job(job_id, self.user["id"])["status"] in ("queued", "running"):
            raise ApiError(409, "This recording is not finished yet")
        self.store.queue_job(job_id, self.user["pc_id"])
        self._json({})

    @route("POST", r"/api/jobs/(\w+)/ticket")
    def ticket(self, job_id: str) -> None:
        """A link that works without a header, for downloads and the audio player."""
        kind = self._input().get("kind")
        job = self.store.job(job_id, self.user["id"])
        if kind not in (*exports.TYPES, "audio"):
            raise ApiError(400, "Unknown file type")
        if kind == "audio" and not job["has_audio"]:
            raise ApiError(404, "The audio was not kept")
        ticket = secrets.token_urlsafe(32)
        with self.server.guard:
            self.server.tickets[ticket] = (time.time() + TICKET_S, job_id, kind)
        self._json({"path": f"/files/{ticket}"})

    @route("GET", r"/files/([\w-]+)", "open")
    def download(self, ticket: str) -> None:
        with self.server.guard:
            expires, job_id, kind = self.server.tickets.get(ticket, (0, "", ""))
            if expires < time.time():
                raise ApiError(404, "This link has expired")
            self.server.tickets[ticket] = (time.time() + TICKET_S, job_id, kind)  # stays alive while playing
        job = self.store.job(job_id)
        name = job["filename"] if kind == "audio" else f"{job['title']}.{kind}"
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}",
                   "Content-Security-Policy": "sandbox"}
        if kind == "audio":
            guessed = mimetypes.guess_type(name)[0] or ""
            guessed = guessed.replace("video/", "audio/")
            self._file(self.store.audio_path(job_id), headers,
                       guessed if guessed.startswith("audio/") else "application/octet-stream")
        else:
            self._bytes(exports.render(kind, job, self.store.segments(job_id)), exports.TYPES[kind], headers=headers)

    # -- admin -------------------------------------------------------------

    @route("GET", "/api/admin/overview", "admin")
    def overview(self) -> None:
        disk = shutil.disk_usage(self.store.data_dir)
        self._json({**self.store.overview(), "server": {
            "version": __version__, "started": self.server.started, "now": time.time(),
            "disk_free": disk.free, "disk_total": disk.total}})

    @route("POST", "/api/admin/users", "admin")
    def add_user(self) -> None:
        data = self._input()
        self._json({"id": self.store.create_user(data.get("name"), data.get("password"), data.get("role", "user"),
                                                 data.get("pc_id", "server"))}, 201)

    @route("PATCH", r"/api/admin/users/(\w+)", "admin")
    def edit_user(self, user_id: str) -> None:
        self._json(self.store.update_user(user_id, self._input()))

    @route("DELETE", r"/api/admin/users/(\w+)", "admin")
    def remove_user(self, user_id: str) -> None:
        if user_id == self.user["id"]:
            raise ApiError(409, "You cannot delete yourself")
        self.store.delete_user(user_id)
        self._json({})

    @route("POST", "/api/admin/pcs", "admin")
    def add_pc(self) -> None:
        pc_id, token = self.store.add_pc(self._input().get("name"))
        self._json({"id": pc_id, "token": token}, 201)

    @route("POST", r"/api/admin/pcs/(\w+)/token", "admin")
    def renew_pc(self, pc_id: str) -> None:
        self._json({"token": self.store.new_pc_token(pc_id)})

    @route("DELETE", r"/api/admin/pcs/(\w+)", "admin")
    def remove_pc(self, pc_id: str) -> None:
        self.store.delete_pc(pc_id)
        self._json({})

    @route("POST", r"/api/admin/jobs/(\w+)/cancel", "admin")
    def admin_cancel(self, job_id: str) -> None:
        self.store.cancel_job(job_id)
        self._json({})

    @route("POST", r"/api/admin/jobs/(\w+)/queue", "admin")
    def admin_queue(self, job_id: str) -> None:
        self.store.queue_job(job_id, self._input().get("pc_id"))
        self._json({})

    # -- transcribing PCs ----------------------------------------------------

    @route("POST", "/api/agent/claim", "pc")
    def claim(self) -> None:
        info = self._input().get("info")
        info = {str(k)[:40]: str(v)[:200] for k, v in list(info.items())[:10]} if isinstance(info, dict) else {}
        self.store.seen(self.pc["id"], info)
        self._json({"job": self.store.claim(self.pc["id"], CLAIM_WAIT_S)})

    @route("GET", r"/api/agent/jobs/(\w+)/audio", "pc")
    def agent_audio(self, job_id: str) -> None:
        self.store.running(self.pc["id"], job_id, self.query.get("attempt"))
        self._file(self.store.audio_path(job_id), {}, "application/octet-stream")

    @route("POST", r"/api/agent/jobs/(\w+)/(progress|complete|fail)", "pc")
    def report(self, job_id: str, what: str) -> None:
        data, pc_id = self._input(), self.pc["id"]
        self.store.seen(pc_id)
        try:
            attempt = int(data["attempt"])
            if what == "fail":
                self.store.fail(pc_id, job_id, attempt, str(data["error"])[:500])
            else:
                segments = [(float(a), float(b), str(text)) for a, b, text in data["segments"]]
                if what == "progress":
                    self.store.progress(pc_id, job_id, attempt, progress=float(data["progress"]),
                                        duration=float(data["duration"]), offset=int(data["offset"]), segments=segments)
                else:
                    self.store.complete(pc_id, job_id, attempt, duration=float(data["duration"]),
                                        language=str(data["language"])[:40], segments=segments)
        except (KeyError, TypeError, ValueError) as exc:
            raise ApiError(400, f"Bad report: {exc}") from None
        self._json({})
