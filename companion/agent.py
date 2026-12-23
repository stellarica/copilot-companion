"""The transcribing side. The hub runs one in-process; every other PC runs one over HTTP.

A PC only makes outgoing requests, so it works behind a router or firewall with no open port.
"""

from __future__ import annotations

import contextlib
import json
import platform
import shutil
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from stellarica_copilot import (
    AudioValidationError,
    Segment,
    TranscriptionCancelled,
    WhisperServerManager,
    WhisperUpstreamError,
    transcribe_file,
)

from . import __version__
from .store import SERVER_PC, ApiError, Store

HEARTBEAT_S = 15
REPORT_FOR_S = 6 * 3600  # keep trying to hand in a finished transcript this long


class Unreachable(Exception):
    """The hub did not answer; worth trying again."""


class LocalLink:
    """The hub's own worker talks to the store directly."""

    def __init__(self, store: Store) -> None:
        self.store = store

    def claim(self, info: dict[str, str]) -> dict[str, Any] | None:
        self.store.seen(SERVER_PC, info)
        return self.store.claim(SERVER_PC, 2)

    @contextlib.contextmanager
    def audio(self, job: dict[str, Any]) -> Iterator[Path]:
        yield self.store.audio_path(job["id"])

    def report(self, what: str, job: dict[str, Any], data: dict[str, Any]) -> None:
        self.store.seen(SERVER_PC)
        getattr(self.store, what)(SERVER_PC, job["id"], job["attempt"], **data)


class HttpLink:
    def __init__(self, server: str, token: str) -> None:
        self.server, self.token = server.rstrip("/"), token

    def _open(self, path: str, data: dict[str, Any] | None = None, timeout: float = 60) -> Any:
        request = urllib.request.Request(
            self.server + path, data=None if data is None else json.dumps(data).encode(),
            headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                     "User-Agent": f"copilot-companion/{__version__}"})
        try:
            return urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            with exc:
                body = exc.read()
            if exc.code >= 500 or exc.code == 429:
                raise Unreachable(f"HTTP {exc.code}") from None
            try:
                message = json.loads(body)["error"]
            except (ValueError, KeyError, TypeError):
                message = f"HTTP {exc.code}"
            raise ApiError(exc.code, message) from None
        except OSError as exc:
            raise Unreachable(str(getattr(exc, "reason", exc))) from None

    def _call(self, path: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._open(path, data) as reply:
            try:
                return json.load(reply)
            except (OSError, ValueError) as exc:
                raise Unreachable(f"unexpected reply: {exc}") from None

    def claim(self, info: dict[str, str]) -> dict[str, Any] | None:
        return self._call("/api/agent/claim", {"info": info}).get("job")

    @contextlib.contextmanager
    def audio(self, job: dict[str, Any]) -> Iterator[Path]:
        """A private temporary copy, deleted as soon as the job ends."""
        with tempfile.TemporaryDirectory(prefix="copilot-companion-") as folder:
            path = Path(folder) / "audio"
            query = urllib.parse.urlencode({"attempt": job["attempt"]})
            with self._open(f"/api/agent/jobs/{job['id']}/audio?{query}") as reply, path.open("wb") as out:
                try:
                    shutil.copyfileobj(reply, out, 1 << 18)
                except OSError as exc:
                    raise Unreachable(f"download cut short: {exc}") from None
            if path.stat().st_size != job["size"]:
                raise Unreachable("download cut short")
            yield path

    def report(self, what: str, job: dict[str, Any], data: dict[str, Any]) -> None:
        self._call(f"/api/agent/jobs/{job['id']}/{what}", {"attempt": job["attempt"], **data})


def log(text: str) -> None:
    print(f"[agent] {text}", flush=True)


class Agent:
    def __init__(self, link: Any, whisper: WhisperServerManager, stop: threading.Event, idle_s: float = 300) -> None:
        self.link, self.whisper, self.stop, self.idle_s = link, whisper, stop, idle_s
        model = whisper.external_url or whisper.model_path.name
        self.info = {"version": __version__, "host": platform.node(), "system": platform.system(), "model": model}

    def run(self) -> None:
        """Work until told to stop. Only a refused token ends it early."""
        problem, delay, last_job = "", 1.0, time.monotonic()
        try:
            while not self.stop.is_set():
                try:
                    job = self.link.claim(self.info)
                    if problem:
                        log("connected again")
                    problem, delay = "", 1.0
                except Unreachable as exc:
                    if str(exc) != problem:
                        problem = str(exc)
                        log(f"cannot reach the server ({problem}); trying again")
                    self.stop.wait(delay)
                    delay = min(delay * 2, 30)
                    continue
                if job:
                    self.work(job)
                    last_job = time.monotonic()
                elif self.whisper.proc and time.monotonic() - last_job > self.idle_s:
                    self.whisper.stop()  # give the graphics memory back
        finally:
            self.whisper.stop()

    def work(self, job: dict[str, Any]) -> None:
        log(f"transcribing {job['filename']}")
        cancel, finished = threading.Event(), threading.Event()
        lock = threading.Lock()
        state: dict[str, Any] = {"progress": 0.0, "duration": 0.0}
        segments: list[Segment] = []
        sent = 0

        def send() -> None:
            """Report progress. A lost report is fine: the next one repeats what it carried."""
            nonlocal sent
            with lock:
                offset, new = sent, segments[sent:]
                try:
                    self.link.report("progress", job, {**state, "offset": offset, "segments": _rows(new)})
                    sent = offset + len(new)
                except Unreachable:
                    pass
                except ApiError as exc:
                    log(f"stopping: {exc}")
                    cancel.set()

        def on_progress(done: float, duration: float, new: list[Segment]) -> None:
            segments.extend(new)
            state.update(progress=done / duration if duration else 0.0, duration=duration)
            send()

        def heartbeat() -> None:
            while not finished.wait(HEARTBEAT_S):
                send()

        def watch_stop() -> None:
            while not finished.wait(0.5):
                if self.stop.is_set():
                    cancel.set()

        threads = [threading.Thread(target=f, daemon=True) for f in (heartbeat, watch_stop)]
        for thread in threads:
            thread.start()
        try:
            with self.link.audio(job) as path:
                result = transcribe_file(path, self.whisper, language=job["language"], cancel=cancel,
                                         on_progress=on_progress)
            outcome = "complete", {"duration": result.duration_sec, "language": result.language,
                                   "segments": _rows(result.segments)}
        except (TranscriptionCancelled, ApiError):
            outcome = None  # cancelled, moved to another PC, or this agent is stopping
        except Unreachable as exc:
            log(f"{exc}; the server will hand the job out again")
            outcome = None
        except (AudioValidationError, WhisperUpstreamError) as exc:
            outcome = "fail", {"error": str(exc)}
        except Exception as exc:
            outcome = "fail", {"error": f"{type(exc).__name__}: {exc}"}
        if self.stop.is_set() and outcome and outcome[0] == "fail":
            outcome = None  # whisper went down with this program; the job itself is fine
        try:
            if outcome:
                self._hand_in(job, *outcome)
        finally:
            finished.set()  # only now: heartbeats hold the job while the result is on its way
            for thread in threads:
                thread.join(5)

    def _hand_in(self, job: dict[str, Any], what: str, data: dict[str, Any]) -> None:
        deadline, delay = time.monotonic() + REPORT_FOR_S, 1.0
        while True:
            try:
                self.link.report(what, job, data)
                log(f"{'finished' if what == 'complete' else 'failed: ' + data['error']} ({job['filename']})")
                return
            except ApiError as exc:
                log(f"the server did not take the result: {exc}")
                return
            except Unreachable as exc:
                if time.monotonic() > deadline or self.stop.wait(delay):
                    return
                log(f"cannot hand in the result yet ({exc})")
                delay = min(delay * 2, 30)


def _rows(segments: list[Segment]) -> list[tuple[float, float, str]]:
    return [(s.start, s.end, s.text) for s in segments]
