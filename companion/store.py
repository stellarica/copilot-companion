"""Everything the hub remembers: SQLite for records, one folder for audio."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SERVER_PC = "server"  # the hub's own whisper, listed next to the other PCs
LEASE_S = 60  # a PC that is silent this long loses its job
ONLINE_S = 45  # longer than one long-poll
MAX_ATTEMPTS = 3
SESSION_S = 90 * 86400
EVENTS_KEPT = 2000

SCHEMA = """
create table if not exists pcs (
  id text primary key, name text not null unique collate nocase, token_hash text unique,
  created real not null, last_seen real not null default 0, info text not null default '{}');
create table if not exists users (
  id text primary key, name text not null unique collate nocase, password text not null,
  role text not null default 'user', pc_id text not null references pcs(id),
  keep_audio integer not null default 0, disabled integer not null default 0, created real not null);
create table if not exists sessions (
  token_hash text primary key, user_id text not null references users(id) on delete cascade, expires real not null);
create table if not exists jobs (
  id text primary key, user_id text not null references users(id) on delete cascade,
  pc_id text not null, title text not null, filename text not null, size integer not null,
  language text not null, keep_audio integer not null, has_audio integer not null default 1,
  status text not null default 'queued', progress real not null default 0, duration real not null default 0,
  detected text not null default '', error text not null default '', attempt integer not null default 0,
  failures integer not null default 0, lease_until real not null default 0,
  created real not null, started real, finished real);
create index if not exists jobs_queue on jobs(status, pc_id, created);
create table if not exists segments (
  job_id text not null references jobs(id) on delete cascade, seq integer not null,
  start real not null, stop real not null, text text not null, primary key (job_id, seq));
create table if not exists events (id integer primary key, at real not null, level text not null, text text not null);
"""


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


def new_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(8)}"


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()  # tokens are 256-bit random, so no salt or stretching


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or os.urandom(16)
    key = hashlib.scrypt(password.encode(), salt=salt, n=2**15, r=8, p=1, maxmem=2**26)
    return f"{salt.hex()}:{key.hex()}"


def check_password(password: str, stored: str) -> bool:
    return hmac.compare_digest(hash_password(password, bytes.fromhex(stored.split(":")[0])), stored)


_NO_USER = hash_password("")  # checked for unknown names, so they take as long as known ones


def _name(value: Any, what: str) -> str:
    name = " ".join(value.split()) if isinstance(value, str) else ""
    if not 1 <= len(name) <= 60:
        raise ApiError(400, f"{what} must have 1 to 60 characters")
    return name


def _password(value: Any) -> str:
    if not isinstance(value, str) or len(value) < 8:
        raise ApiError(400, "The password must have at least 8 characters")
    if len(value) > 256:
        raise ApiError(400, "The password is too long")
    return hash_password(value)


class Store:
    def __init__(self, data_dir: Path, server_enabled: bool = True) -> None:
        self.audio_dir = data_dir / "audio"
        self.audio_dir.mkdir(parents=True, exist_ok=True)
        data_dir.chmod(0o700)
        self.data_dir, self.server_enabled = data_dir, server_enabled
        self.lock = threading.RLock()
        self.changed = threading.Condition(self.lock)  # a job became claimable
        self.db = sqlite3.connect(data_dir / "hub.db", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("pragma journal_mode = wal")
        self.db.execute("pragma foreign_keys = on")
        with self.lock, self.db:
            self.db.executescript(SCHEMA)
            self.db.execute("insert or ignore into pcs (id, name, created) values (?, 'This server', ?)",
                            (SERVER_PC, time.time()))

    def recover(self) -> None:
        """At start-up: this process was the server's own worker, so its job is not running any more."""
        with self.lock, self.db:
            self.db.execute("update jobs set status = 'queued', progress = 0 where status = 'running' and pc_id = ?",
                            (SERVER_PC,))
            # A remote PC may still be working and gets a full lease to report back.
            self.db.execute("update jobs set lease_until = ? where status = 'running'", (time.time() + LEASE_S,))
            known = {r["id"] for r in self._all("select id from jobs where has_audio")}
        for path in self.audio_dir.iterdir():
            if path.name not in known:  # an upload cut short, or a delete that was
                path.unlink()

    def close(self) -> None:
        with self.lock:
            self.db.close()

    def _all(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args)]

    def _one(self, sql: str, *args: Any) -> dict[str, Any] | None:
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def log(self, text: str, level: str = "info") -> None:
        with self.lock, self.db:
            self.db.execute("insert into events (at, level, text) values (?, ?, ?)", (time.time(), level, text))
            self.db.execute("delete from events where id <= (select max(id) from events) - ?", (EVENTS_KEPT,))
        print(f"[{level}] {text}", flush=True)

    # -- people --------------------------------------------------------------

    def create_user(self, name: Any, password: Any, role: Any = "user", pc_id: Any = SERVER_PC) -> str:
        name, hashed = _name(name, "The name"), _password(password)
        if role not in ("user", "admin"):
            raise ApiError(400, "The role must be user or admin")
        self._pc(pc_id)
        user_id = new_id("user")
        try:
            with self.lock, self.db:
                self.db.execute("insert into users (id, name, password, role, pc_id, created) values (?, ?, ?, ?, ?, ?)",
                                (user_id, name, hashed, role, pc_id, time.time()))
        except sqlite3.IntegrityError:
            raise ApiError(409, "That name is taken") from None
        self.log(f"User {name} was added")
        return user_id

    def has_admin(self) -> bool:
        return bool(self._one("select 1 from users where role = 'admin' and not disabled"))

    def login(self, name: str, password: str) -> tuple[str, dict[str, Any]] | None:
        user = self._one("select * from users where name = ?", " ".join(name.split()))
        if not check_password(password, user["password"] if user else _NO_USER) or not user or user["disabled"]:
            return None
        return self._new_session(user["id"]), self.user(user["id"])

    def _new_session(self, user_id: str) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock, self.db:
            self.db.execute("delete from sessions where expires < ?", (time.time(),))
            self.db.execute("insert into sessions values (?, ?, ?)", (digest(token), user_id, time.time() + SESSION_S))
        return token

    def logout(self, token: str) -> None:
        with self.lock, self.db:
            self.db.execute("delete from sessions where token_hash = ?", (digest(token),))

    def user_by_token(self, token: str) -> dict[str, Any] | None:
        found = self._one("select user_id from sessions join users on users.id = user_id"
                          " where token_hash = ? and expires > ? and not disabled", digest(token), time.time())
        return self.user(found["user_id"]) if found else None

    def user(self, user_id: str) -> dict[str, Any]:
        user = self._one("select id, name, role, pc_id, keep_audio, disabled, created from users where id = ?", user_id)
        if not user:
            raise ApiError(404, "No such user")
        return {**user, "keep_audio": bool(user["keep_audio"]), "disabled": bool(user["disabled"])}

    def users(self) -> list[dict[str, Any]]:
        return [self.user(r["id"]) for r in self._all("select id from users order by name")]

    def change_password(self, user_id: str, old: Any, new: Any) -> str:
        """Sign out everywhere and return a new session for the caller."""
        row = self._one("select password from users where id = ?", user_id)
        if not isinstance(old, str) or not check_password(old, row["password"]):
            raise ApiError(403, "The current password is wrong")
        self.update_user(user_id, {"password": new})
        return self._new_session(user_id)

    def update_user(self, user_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        user = self.user(user_id)
        values: dict[str, Any] = {}
        for key, value in changes.items():
            if key == "password":
                values[key] = _password(value)
            elif key == "role" and value in ("user", "admin"):
                values[key] = value
            elif key == "pc_id":
                values[key] = self._pc(value)["id"]
            elif key in ("keep_audio", "disabled") and isinstance(value, bool):
                values[key] = int(value)
            else:
                raise ApiError(400, f"Cannot set {key}")
        with self.lock, self.db:
            for key, value in values.items():
                self.db.execute(f"update users set {key} = ? where id = ?", (value, user_id))  # keys checked above
            self._keep_an_admin()
            if "password" in values or values.get("disabled"):
                self.db.execute("delete from sessions where user_id = ?", (user_id,))
        if set(values) - {"keep_audio"}:
            self.log(f"User {user['name']} was changed ({', '.join(values).replace('pc_id', 'PC')})")
        return self.user(user_id)

    def delete_user(self, user_id: str) -> None:
        user = self.user(user_id)
        with self.lock, self.db:
            jobs = self._all("select id from jobs where user_id = ?", user_id)
            self.db.execute("delete from users where id = ?", (user_id,))
            self._keep_an_admin()
        for job in jobs:
            self.audio_path(job["id"]).unlink(missing_ok=True)
        self.log(f"User {user['name']} and their {len(jobs)} recordings were deleted")

    def _keep_an_admin(self) -> None:
        if not self.has_admin():  # raising rolls the transaction back
            raise ApiError(409, "There must be at least one active admin")

    # -- PCs -----------------------------------------------------------------

    def _pc(self, pc_id: Any) -> dict[str, Any]:
        pc = self._one("select * from pcs where id = ?", pc_id) if isinstance(pc_id, str) else None
        if not pc:
            raise ApiError(404, "No such PC")
        return pc

    def pc(self, pc_id: str) -> dict[str, Any]:
        pc = self._one("select id, name, last_seen, info from pcs where id = ?", pc_id)
        if not pc:
            return {"id": pc_id, "name": "Removed PC", "last_seen": 0, "info": {}, "online": False}
        return {**pc, "info": json.loads(pc["info"]), "online": time.time() - pc["last_seen"] < ONLINE_S}

    def pcs(self) -> list[dict[str, Any]]:
        rows = self._all("select id from pcs order by id != ?, name", SERVER_PC)
        return [{**self.pc(r["id"]), "enabled": r["id"] != SERVER_PC or self.server_enabled} for r in rows]

    def add_pc(self, name: Any) -> tuple[str, str]:
        name, token, pc_id = _name(name, "The PC name"), secrets.token_urlsafe(32), new_id("pc")
        try:
            with self.lock, self.db:
                self.db.execute("insert into pcs (id, name, token_hash, created) values (?, ?, ?, ?)",
                                (pc_id, name, digest(token), time.time()))
        except sqlite3.IntegrityError:
            raise ApiError(409, "That name is taken") from None
        self.log(f"PC {name} was added")
        return pc_id, token

    def new_pc_token(self, pc_id: str) -> str:
        pc, token = self._pc(pc_id), secrets.token_urlsafe(32)
        if pc_id == SERVER_PC:
            raise ApiError(400, "The server needs no token")
        with self.lock, self.db:
            self.db.execute("update pcs set token_hash = ?, last_seen = 0 where id = ?", (digest(token), pc_id))
        self.log(f"PC {pc['name']} got a new token; the old one stopped working")
        return token

    def delete_pc(self, pc_id: str) -> None:
        pc = self._pc(pc_id)
        if pc_id == SERVER_PC:
            raise ApiError(400, "The server cannot be removed")
        with self.lock, self.db:
            users = self._all("select name from users where pc_id = ?", pc_id)
            if users:
                raise ApiError(409, f"Give these users another PC first: {', '.join(u['name'] for u in users)}")
            if self._one("select 1 from jobs where pc_id = ? and status in ('queued', 'running')", pc_id):
                raise ApiError(409, "This PC still has unfinished recordings. Move or cancel them first")
            self.db.execute("delete from pcs where id = ?", (pc_id,))
        self.log(f"PC {pc['name']} was removed")

    def pc_by_token(self, token: str) -> dict[str, Any] | None:
        return self._one("select id, name from pcs where token_hash = ?", digest(token))

    def seen(self, pc_id: str, info: dict[str, Any] | None = None) -> None:
        with self.lock, self.db:
            pc = self.pc(pc_id)
            self.db.execute("update pcs set last_seen = ? where id = ?", (time.time(), pc_id))
            if info is not None:
                self.db.execute("update pcs set info = ? where id = ?", (json.dumps(info), pc_id))
        if not pc["online"]:
            self.log(f"{pc['name']} is online")

    # -- jobs ----------------------------------------------------------------

    def audio_path(self, job_id: str) -> Path:
        return self.audio_dir / job_id

    def check_pc_works(self, pc_id: str) -> None:
        if pc_id == SERVER_PC and not self.server_enabled:
            raise ApiError(409, "This server does not transcribe by itself. Ask the admin to assign a PC to you")

    def add_job(self, job_id: str, user: dict[str, Any], filename: str, size: int, language: str, keep: bool) -> None:
        with self.lock, self.db:
            pc_id = self.user(user["id"])["pc_id"]  # may have changed while the file was uploading
            self.db.execute(
                "insert into jobs (id, user_id, pc_id, title, filename, size, language, keep_audio, created)"
                " values (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (job_id, user["id"], pc_id, Path(filename).stem or filename, filename, size, language, int(keep), time.time()))
            self.changed.notify_all()
        self.log(f"{user['name']} uploaded {filename} for {self.pc(pc_id)['name']}")

    def job(self, job_id: str, user_id: str | None = None) -> dict[str, Any]:
        """One job, without its text. With `user_id`, only if it is theirs."""
        job = self._one("select jobs.*, users.name as user_name from jobs join users on users.id = user_id"
                        " where jobs.id = ?", job_id)
        if not job or (user_id and job["user_id"] != user_id):
            raise ApiError(404, "No such recording")
        return self._public(job)

    def _public(self, job: dict[str, Any]) -> dict[str, Any]:
        pc = self.pc(job["pc_id"])
        for key in ("lease_until", "failures"):
            del job[key]
        return {**job, "keep_audio": bool(job["keep_audio"]), "has_audio": bool(job["has_audio"]),
                "pc_name": pc["name"], "pc_online": pc["online"]}

    def jobs(self, user_id: str | None = None, limit: int = 500) -> list[dict[str, Any]]:
        where, args = ("where user_id = ?", [user_id]) if user_id else ("", [])
        rows = self._all(f"select jobs.*, users.name as user_name from jobs join users on users.id = user_id {where}"
                         " order by status not in ('queued', 'running'), jobs.created desc limit ?", *args, limit)
        return [self._public(r) for r in rows]

    def segments(self, job_id: str) -> list[dict[str, Any]]:
        return self._all("select start, stop as end, text from segments where job_id = ? order by seq", job_id)

    def update_job(self, job_id: str, changes: dict[str, Any]) -> dict[str, Any]:
        job = self.job(job_id)
        for key, value in changes.items():
            if key == "title":
                value = " ".join(str(value).split())[:200]
                if not value:
                    raise ApiError(400, "The title is empty")
            elif key != "keep_audio" or not isinstance(value, bool):
                raise ApiError(400, f"Cannot set {key}")
            with self.lock, self.db:
                self.db.execute(f"update jobs set {key} = ? where id = ?", (value, job_id))  # keys checked above
        if job["status"] in ("done", "cancelled"):
            self._drop_audio_unless_kept(job_id)
        return self.job(job_id)

    def _drop_audio_unless_kept(self, job_id: str) -> None:
        with self.lock, self.db:
            gone = self.db.execute("update jobs set has_audio = 0 where id = ? and not keep_audio", (job_id,)).rowcount
        if gone:
            self.audio_path(job_id).unlink(missing_ok=True)

    def delete_job(self, job_id: str) -> None:
        with self.lock, self.db:
            self.db.execute("delete from jobs where id = ?", (job_id,))
        self.audio_path(job_id).unlink(missing_ok=True)

    def cancel_job(self, job_id: str) -> None:
        with self.lock, self.db:
            if not self.db.execute("update jobs set status = 'cancelled', finished = ? where id = ?"
                                   " and status in ('queued', 'running')", (time.time(), job_id)).rowcount:
                raise ApiError(409, "This recording is already finished")
        self._drop_audio_unless_kept(job_id)
        self.log(f"{self.job(job_id)['filename']} was cancelled")

    def queue_job(self, job_id: str, pc_id: str | None = None) -> None:
        """Retry a finished job, or move any job to another PC. A PC working on it is told to stop."""
        job = self.job(job_id)
        target = self._pc(pc_id or job["pc_id"])
        self.check_pc_works(target["id"])
        if not job["has_audio"]:
            raise ApiError(409, "The audio is gone, so this cannot be transcribed again")
        with self.lock, self.db:
            self.db.execute("delete from segments where job_id = ?", (job_id,))
            self.db.execute("update jobs set status = 'queued', pc_id = ?, progress = 0, error = '', failures = 0,"
                            " started = null, finished = null where id = ?", (target["id"], job_id))
            self.changed.notify_all()
        self.log(f"{job['filename']} is queued for {target['name']}")

    # -- the transcribing side -------------------------------------------------

    def claim(self, pc_id: str, wait_s: float = 0) -> dict[str, Any] | None:
        """The oldest job waiting for this PC. Blocks up to `wait_s` for one to arrive."""
        deadline = time.monotonic() + wait_s
        with self.lock:
            while True:
                row = self._one("select id, filename from jobs where status = 'queued' and pc_id = ?"
                                " order by created limit 1", pc_id)
                if row:
                    now = time.time()
                    with self.db:
                        self.db.execute("update jobs set status = 'running', attempt = attempt + 1, started = ?,"
                                        " lease_until = ? where id = ?", (now, now + LEASE_S, row["id"]))
                        self.db.execute("delete from segments where job_id = ?", (row["id"],))
                    break
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self.changed.wait(left)
        self.log(f"{self.pc(pc_id)['name']} started {row['filename']}")
        return self._one("select id, filename, size, language, attempt from jobs where id = ?", row["id"])

    def running(self, pc_id: str, job_id: str, attempt: Any) -> None:
        """Refuse a PC whose job was cancelled, moved, or given out again."""
        if not self._one("select 1 from jobs where id = ? and pc_id = ? and attempt = ? and status = 'running'",
                         job_id, pc_id, attempt):
            raise ApiError(409, "This job is no longer yours")

    def progress(self, pc_id: str, job_id: str, attempt: int, *, progress: float, duration: float,
                 offset: int, segments: list[tuple[float, float, str]]) -> None:
        """`offset` is how many segments came before these, so a repeated report changes nothing."""
        with self.lock, self.db:
            self.running(pc_id, job_id, attempt)
            self.db.execute("update jobs set progress = max(progress, ?), duration = max(duration, ?), lease_until = ?"
                            " where id = ?", (min(progress, 1), duration, time.time() + LEASE_S, job_id))
            self._write_segments(job_id, offset, segments)

    def _write_segments(self, job_id: str, offset: int, segments: list[tuple[float, float, str]]) -> None:
        self.db.executemany("insert or replace into segments values (?, ?, ?, ?, ?)",
                            [(job_id, offset + i, *s) for i, s in enumerate(segments)])

    def complete(self, pc_id: str, job_id: str, attempt: int, *, duration: float, language: str,
                 segments: list[tuple[float, float, str]]) -> None:
        with self.lock, self.db:
            self.running(pc_id, job_id, attempt)
            self.db.execute("delete from segments where job_id = ?", (job_id,))
            self._write_segments(job_id, 0, segments)
            self.db.execute("update jobs set status = 'done', progress = 1, duration = ?, detected = ?, finished = ?"
                            " where id = ?", (duration, language, time.time(), job_id))
        self._drop_audio_unless_kept(job_id)
        self.log(f"{self.pc(pc_id)['name']} finished {self.job(job_id)['filename']}")

    def fail(self, pc_id: str, job_id: str, attempt: int, error: str) -> None:
        """The audio stays until the user retries or deletes the recording."""
        with self.lock, self.db:
            self.running(pc_id, job_id, attempt)
            self.db.execute("update jobs set status = 'failed', error = ?, finished = ? where id = ?",
                            (error, time.time(), job_id))
        self.log(f"{self.job(job_id)['filename']} failed on {self.pc(pc_id)['name']}: {error}", "error")

    def expire_leases(self) -> None:
        """Take jobs back from PCs that went silent."""
        for job in self._all("select id, filename, pc_id, failures from jobs where status = 'running'"
                             " and lease_until < ?", time.time()):
            give_up = job["failures"] + 1 >= MAX_ATTEMPTS
            with self.lock, self.db:
                if give_up:
                    self.db.execute("update jobs set status = 'failed', finished = ?, error = ? where id = ?",
                                    (time.time(), f"The PC stopped responding {MAX_ATTEMPTS} times", job["id"]))
                else:
                    self.db.execute("update jobs set status = 'queued', progress = 0, failures = failures + 1"
                                    " where id = ?", (job["id"],))
                    self.changed.notify_all()
            self.log(f"{self.pc(job['pc_id'])['name']} stopped responding during {job['filename']};"
                     f" {'giving up' if give_up else 'it is queued again'}", "error")

    def overview(self) -> dict[str, Any]:
        audio = self._one("select count(*) as files, coalesce(sum(size), 0) as bytes from jobs where has_audio")
        return {"pcs": self.pcs(), "users": self.users(), "jobs": self.jobs(limit=200), "audio": audio,
                "events": self._all("select * from events order by id desc limit 200")}
