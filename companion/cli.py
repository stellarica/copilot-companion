"""Command line: run the hub, run a transcribing PC, add users."""

from __future__ import annotations

import argparse
import getpass
import json
import os
import secrets
import shutil
import signal
import sys
import threading
from pathlib import Path

from stellarica_copilot import DEFAULT_WHISPER_MODEL, WhisperServerManager

from . import __version__
from .agent import Agent, HttpLink, LocalLink
from .server import Hub
from .store import ApiError, Store


def _dir(variable: str, fallback: str) -> Path:
    return Path(os.environ.get(variable) or Path.home() / fallback) / "copilot-companion"


def missing_tools(args: argparse.Namespace) -> list[str]:
    missing = [name for name in ("ffmpeg", "ffprobe") if not shutil.which(name)]
    if not args.whisper_url:
        if not shutil.which("whisper-server"):
            missing.append("whisper-server")
        if not Path(args.model).expanduser().is_file():
            missing.append(f"the whisper model {args.model}")
    return missing


def make_whisper(args: argparse.Namespace) -> WhisperServerManager:
    return WhisperServerManager(model_path=Path(args.model).expanduser(), external_url=args.whisper_url,
                                threads=args.threads, request_timeout_s=900)


def on_signals(stop: threading.Event) -> None:
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())


def wait(stop: threading.Event) -> None:
    while not stop.wait(1):  # short waits, so Windows notices Ctrl+C
        pass


def serve(args: argparse.Namespace) -> int:
    missing = missing_tools(args)
    transcribes = not args.no_whisper and not missing
    store = Store(args.data, server_enabled=transcribes)
    if not store.has_admin():
        password = secrets.token_urlsafe(9)
        store.create_user("admin", password, "admin")
        print(f"\n  First start. Sign in at /admin/ as  admin  with password  {password}\n"
              "  This is shown once. Change it in the app under Account.\n", flush=True)
    store.recover()
    if missing and not args.no_whisper:
        print(f"This server will not transcribe by itself; it lacks {', '.join(missing)}.", flush=True)
    stop = threading.Event()
    on_signals(stop)
    hub = Hub((args.host, args.port), store)
    threading.Thread(target=hub.serve_forever, name="http", daemon=True).start()
    whisper = make_whisper(args)
    worker = threading.Thread(target=Agent(LocalLink(store), whisper, stop).run, name="whisper", daemon=True)
    if transcribes:
        worker.start()
    print(f"Listening on http://{args.host}:{hub.server_address[1]}  (app at /, admin at /admin/)", flush=True)
    wait(stop)
    hub.shutdown()
    hub.server_close()
    if transcribes:
        worker.join(5)
        whisper.stop()  # in case the worker is still inside a request to it
    return 0


def agent(args: argparse.Namespace) -> int:
    path = _dir("XDG_CONFIG_HOME", ".config") / "agent.json"
    saved = json.loads(path.read_text()) if path.is_file() else {}
    server = args.server or saved.get("server")
    if not server:
        sys.exit("Say which server to work for: agent --server https://...")
    if not server.startswith(("http://", "https://")):
        server = f"http://{server}"
    token = os.environ.get("COMPANION_TOKEN") or (saved.get("token") if server == saved.get("server") else None)
    if not token:
        token = getpass.getpass("Token (shown in the admin page when the PC was added): ").strip()
    if missing := missing_tools(args):
        sys.exit(f"Not ready to transcribe. Missing: {', '.join(missing)}")
    if not os.environ.get("COMPANION_TOKEN"):
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as out:
            json.dump({"server": server, "token": token}, out)
    stop = threading.Event()
    on_signals(stop)
    errors: list[ApiError] = []
    whisper = make_whisper(args)

    def run() -> None:
        try:
            Agent(HttpLink(server, token), whisper, stop).run()
        except ApiError as exc:
            errors.append(exc)
        finally:
            stop.set()

    worker = threading.Thread(target=run, daemon=True)  # daemon: a waiting request must not delay Ctrl+C
    worker.start()
    print(f"Working for {server}", flush=True)
    wait(stop)
    worker.join(5)
    whisper.stop()  # in case the worker is still waiting for a reply
    if errors:
        if errors[0].status == 401 and not os.environ.get("COMPANION_TOKEN"):
            path.unlink(missing_ok=True)  # ask again next time
        sys.exit(f"The server refused this PC: {errors[0]}")
    return 0


def add_user(args: argparse.Namespace) -> int:
    """Also the way back in when every admin password is lost."""
    store = Store(args.data)
    password = getpass.getpass(f"Password for {args.name}: ")
    if password != getpass.getpass("Again: "):
        sys.exit("The passwords differ")
    try:
        store.create_user(args.name, password, "admin" if args.admin else "user")
    except ApiError as exc:
        sys.exit(str(exc))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="companion.py", description="Transcription hub and its helpers")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)
    whisper = argparse.ArgumentParser(add_help=False)
    whisper.add_argument("--model", default=os.environ.get("COMPANION_MODEL") or str(DEFAULT_WHISPER_MODEL),
                         help="GGML whisper model (default: %(default)s)")
    whisper.add_argument("--whisper-url", help="use a whisper-server that is already running")
    whisper.add_argument("--threads", type=int, default=4, help="CPU threads for whisper (default: %(default)s)")
    data = argparse.ArgumentParser(add_help=False)
    data.add_argument("--data", type=Path, default=_dir("XDG_DATA_HOME", ".local/share"),
                      help="where the hub keeps its database and audio (default: %(default)s)")

    hub = commands.add_parser("serve", parents=[data, whisper], help="run the server")
    hub.add_argument("--host", default="127.0.0.1", help="0.0.0.0 lets other devices on the network connect")
    hub.add_argument("--port", type=int, default=8770)
    hub.add_argument("--no-whisper", action="store_true", help="only forward audio to other PCs")
    hub.set_defaults(run=serve)
    pc = commands.add_parser("agent", parents=[whisper], help="transcribe on this PC for a server")
    pc.add_argument("--server", help="the server's address; remembered after the first time")
    pc.set_defaults(run=agent)
    user = commands.add_parser("add-user", parents=[data], help="add a user on the server")
    user.add_argument("name")
    user.add_argument("--admin", action="store_true")
    user.set_defaults(run=add_user)
    args = parser.parse_args(argv)
    return args.run(args)
