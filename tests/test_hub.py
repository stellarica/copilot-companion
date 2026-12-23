import json
import time

import pytest
from companion import exports, store as store_module
from companion.store import SERVER_PC, ApiError, Store

SEGMENTS = [(0.0, 1.5, "Hello."), (61.25, 3700.0, "Bye --> now.")]


def done(store, job_id, pc_id=SERVER_PC):
    job = store.claim(pc_id)
    assert job["id"] == job_id
    store.complete(pc_id, job_id, job["attempt"], duration=62, language="english", segments=SEGMENTS)


# -- access --------------------------------------------------------------------

def test_sign_in_and_out(client):
    assert client("GET", "/api/jobs")[0] == 401
    for name, password in (("ana", "wrong"), ("nobody", "password1"), ("", "")):
        assert client("POST", "/api/login", {"name": name, "password": password})[0] == 401
    ana = client.login("ANA")
    assert ana("GET", "/api/me")[1]["pc"]["name"] == "This server"
    ana("POST", "/api/logout")
    assert ana("GET", "/api/me")[0] == 401


def test_guessing_passwords_is_slowed_down(client):
    codes = [client("POST", "/api/login", {"name": "ana", "password": "x"})[0] for _ in range(11)]
    assert codes == [401] * 10 + [429]
    client.login("root")


def test_users_only_see_their_own_recordings(client, store, speech):
    ana, root = client.login("ana"), client.login("root")
    job = ana.upload(speech)[1]["id"]
    assert [j["id"] for j in ana("GET", "/api/jobs")[1]["jobs"]] == [job]
    for method, path in (("GET", ""), ("PATCH", ""), ("DELETE", ""), ("POST", "/cancel"), ("POST", "/retry"), ("POST", "/ticket")):
        assert root(method, f"/api/jobs/{job}{path}", {})[0] == 404, path


def test_admin_api_is_for_admins_and_hides_transcripts(client, store, speech):
    ana, root = client.login("ana"), client.login("root")
    done(store, ana.upload(speech)[1]["id"])
    assert ana("GET", "/api/admin/overview")[0] == 403
    status, overview = root("GET", "/api/admin/overview")
    assert status == 200 and overview["jobs"][0]["user_name"] == "ana"
    text = json.dumps(overview)
    assert "Hello." not in text and "token_hash" not in text and "password" not in text


def test_password_change_and_disable_end_sessions(client, store):
    ana, other, root = client.login("ana"), client.login("ana"), client.login("root")
    assert ana("POST", "/api/password", {"old": "nope", "new": "password2"})[0] == 403
    assert ana("POST", "/api/password", {"old": "password1", "new": "short"})[0] == 400
    ana.token = ana("POST", "/api/password", {"old": "password1", "new": "password2"})[1]["token"]
    assert (ana("GET", "/api/me")[0], other("GET", "/api/me")[0]) == (200, 401)
    user_id = ana("GET", "/api/me")[1]["id"]
    assert root("PATCH", f"/api/admin/users/{user_id}", {"disabled": True})[0] == 200
    assert ana("GET", "/api/me")[0] == 401
    assert client("POST", "/api/login", {"name": "ana", "password": "password2"})[0] == 401


def test_the_last_admin_cannot_be_lost(client):
    root = client.login("root")
    me = root("GET", "/api/me")[1]["id"]
    for change in ({"role": "user"}, {"disabled": True}):
        assert root("PATCH", f"/api/admin/users/{me}", change)[0] == 409
    assert root("DELETE", f"/api/admin/users/{me}")[0] == 409
    assert root("GET", "/api/me")[1]["role"] == "admin"


def test_only_the_app_gets_cors(client):
    for origin, allowed in (("http://localhost", "http://localhost"), ("https://evil.example", None)):
        headers = client.raw("OPTIONS", "/api/jobs", headers={"Origin": origin})[2]
        assert headers["Access-Control-Allow-Origin"] == allowed


def test_web_pages_and_nothing_else_are_served(client):
    for path, text in (("/", b"app.js"), ("/admin/", b"admin.js"), ("/common.js", b"export")):
        status, body, headers = client.raw("GET", path)
        assert status == 200 and text in body and "default-src 'self'" in headers["Content-Security-Policy"]
    for path in ("/../companion/store.py", "/%2e%2e/companion.py", "/admin/../../companion.py", "/admin/%2e%2e%2fapp%2fapp.js", "/api/nope"):
        assert client.raw("GET", path)[0] == 404, path


# -- recordings ------------------------------------------------------------------

@pytest.mark.parametrize("keep", [False, True])
def test_audio_is_kept_only_if_asked(client, store, speech, keep):
    ana = client.login("ana")
    status, job = ana.upload(speech, f"filename=a%2Fb.wav&keep_audio={int(keep)}")
    assert status == 201 and job["filename"] == "a_b.wav" and job["title"] == "a_b"
    path = store.audio_path(job["id"])
    assert path.read_bytes() == speech
    done(store, job["id"])
    status, job = ana("GET", f"/api/jobs/{job['id']}")
    assert (job["status"], job["has_audio"], path.exists()) == ("done", keep, keep)
    assert [s["text"] for s in job["segments"]] == ["Hello.", "Bye --> now."]
    status, reply = ana("POST", f"/api/jobs/{job['id']}/ticket", {"kind": "audio"})
    if not keep:
        assert status == 404 and ana("POST", f"/api/jobs/{job['id']}/retry")[0] == 409
        return
    assert client.raw("GET", reply["path"])[1] == speech
    status, part, headers = client.raw("GET", reply["path"], headers={"Range": "bytes=4-7"})
    assert (status, part, headers["Content-Range"]) == (206, speech[4:8], f"bytes 4-7/{len(speech)}")
    assert client.raw("GET", reply["path"], headers={"Range": "bytes=-5"})[1] == speech[-5:]
    assert client.raw("GET", reply["path"], headers={"Range": f"bytes={len(speech)}-"})[0] == 416
    ana("PATCH", f"/api/jobs/{job['id']}", {"keep_audio": False})
    assert not path.exists() and client.raw("GET", reply["path"])[0] == 404


def test_the_users_default_decides_when_the_upload_does_not_say(client, speech):
    ana = client.login("ana")
    assert ana("PATCH", "/api/me", {"keep_audio": True})[1]["keep_audio"] is True
    assert ana("PATCH", "/api/me", {"role": "admin"})[0] == 400
    assert ana.upload(speech)[1]["keep_audio"] is True


def test_transcript_downloads(client, store, speech):
    ana = client.login("ana")
    job = ana.upload(speech)[1]["id"]
    done(store, job)
    ana("PATCH", f"/api/jobs/{job}", {"title": "Año\r\nnuevo"})

    def get(kind):
        status, body, headers = client.raw("GET", ana("POST", f"/api/jobs/{job}/ticket", {"kind": kind})[1]["path"])
        assert status == 200 and headers["Content-Disposition"] == f"attachment; filename*=UTF-8''A%C3%B1o%20nuevo.{kind}"
        return body.decode()

    assert get("txt") == "[00:00:00] Hello.\n[00:01:01] Bye --> now.\n"
    assert get("srt") == ("1\n00:00:00,000 --> 00:00:01,500\nHello.\n\n"
                          "2\n00:01:01,250 --> 01:01:40,000\nBye -> now.\n")
    assert get("vtt").startswith("WEBVTT\n\n00:00:00.000 --> 00:00:01.500\nHello.\n")
    assert json.loads(get("json"))["segments"][0] == {"start": 0, "end": 1.5, "text": "Hello."}
    assert client.raw("GET", "/files/made-up")[0] == 404
    assert exports.clock(59.9996, ".") == "00:01:00.000"


def test_deleting_removes_everything(client, store, speech):
    ana, root = client.login("ana"), client.login("root")
    first, second = (ana.upload(speech, "keep_audio=1")[1]["id"] for _ in range(2))
    assert ana("DELETE", f"/api/jobs/{first}")[0] == 200
    assert not store.audio_path(first).exists()
    root("DELETE", f"/api/admin/users/{ana('GET', '/api/me')[1]['id']}")
    assert not store.audio_path(second).exists() and store.jobs() == []


def test_bad_uploads(client):
    ana = client.login("ana")
    assert ana.upload(b"")[0] == 400
    assert ana.upload(b"x", "language=%27;drop")[0] == 400


# -- which PC does the work ----------------------------------------------------------

def test_the_users_pc_gets_the_job(client, store, speech):
    root, ana = client.login("root"), client.login("ana")
    status, pc = root("POST", "/api/admin/pcs", {"name": "Gaming PC"})
    assert status == 201
    ana_id = ana("GET", "/api/me")[1]["id"]
    root("PATCH", f"/api/admin/users/{ana_id}", {"pc_id": pc["id"]})
    job = ana.upload(speech)[1]
    assert (job["pc_name"], job["pc_online"]) == ("Gaming PC", False)
    assert store.claim(SERVER_PC) is None, "only Ana's PC may take it"
    assert root("DELETE", f"/api/admin/pcs/{pc['id']}")[0] == 409, "still in use"

    agent = type(client)(client.base, pc["token"])
    claimed = agent("POST", "/api/agent/claim", {"info": {"host": "box"}})[1]["job"]
    assert claimed["id"] == job["id"]
    assert agent.raw("GET", f"/api/agent/jobs/{job['id']}/audio?attempt=1")[1] == speech
    assert ana("GET", "/api/me")[1]["pc"] == {"name": "Gaming PC", "online": True}
    for token in ("", "nope", ana.token):
        assert type(client)(client.base, token)("POST", "/api/agent/claim", {})[0] == 401
    renewed = root("POST", f"/api/admin/pcs/{pc['id']}/token")[1]["token"]
    assert agent("POST", "/api/agent/claim", {})[0] == 401 and renewed != pc["token"]


def test_a_pc_cannot_touch_jobs_of_another(client, store, speech):
    ana = client.login("ana")
    job = ana.upload(speech)[1]["id"]
    store.claim(SERVER_PC)
    _, token = store.add_pc("Other")
    other = type(client)(client.base, token)
    assert other.raw("GET", f"/api/agent/jobs/{job}/audio?attempt=1")[0] == 409
    assert other("POST", f"/api/agent/jobs/{job}/fail", {"attempt": 1, "error": "x"})[0] == 409


def test_moving_a_running_job_stops_the_first_pc(client, store, speech):
    root, ana = client.login("root"), client.login("ana")
    job = ana.upload(speech)[1]["id"]
    first = store.claim(SERVER_PC)
    pc_id, _ = store.add_pc("Laptop")
    assert root("POST", f"/api/admin/jobs/{job}/queue", {"pc_id": pc_id})[0] == 200
    with pytest.raises(ApiError, match="no longer yours"):
        store.complete(SERVER_PC, job, first["attempt"], duration=1, language="", segments=[])
    done(store, job, pc_id)


def test_repeated_progress_reports_do_not_duplicate_text(client, store, speech):
    job = client.login("ana").upload(speech)[1]["id"]
    attempt = store.claim(SERVER_PC)["attempt"]
    for offset, rows in ((0, [(0, 1, "a")]), (0, [(0, 1, "a"), (1, 2, "b")]), (2, [(2, 3, "c")])):
        store.progress(SERVER_PC, job, attempt, progress=0.5, duration=9, offset=offset, segments=rows)
    assert [s["text"] for s in store.segments(job)] == ["a", "b", "c"]


def test_a_silent_pc_loses_the_job_and_gives_up_after_three_times(client, store, speech, monkeypatch):
    monkeypatch.setattr(store_module, "LEASE_S", -1)
    job = client.login("ana").upload(speech)[1]["id"]
    for expected in ("queued", "queued", "failed"):
        assert store.claim(SERVER_PC)
        store.expire_leases()
        assert store.job(job)["status"] == expected
    assert store.audio_path(job).exists(), "so that it can be tried again"
    store.queue_job(job)
    assert store.claim(SERVER_PC)["attempt"] == 4


def test_a_server_without_whisper_asks_for_a_pc(client, store, speech):
    store.server_enabled = False
    status, reply = client.login("ana").upload(speech)
    assert status == 409 and "assign a PC" in reply["error"]


def test_restart_requeues_the_servers_own_job_and_removes_strays(client, store, speech):
    job = client.login("ana").upload(speech)[1]["id"]
    store.claim(SERVER_PC)
    stray = store.audio_dir / "job_stray"
    stray.write_bytes(b"x")
    again = Store(store.data_dir)
    again.recover()
    assert again.job(job)["status"] == "queued" and again.audio_path(job).exists() and not stray.exists()
    again.close()


def test_claim_wakes_up_for_a_new_job(client, store, speech):
    import threading
    found = []
    waiter = threading.Thread(target=lambda: found.append(store.claim(SERVER_PC, 10)))
    waiter.start()
    time.sleep(0.1)
    started = time.monotonic()
    client.login("ana").upload(speech)
    waiter.join(5)
    assert found[0] and time.monotonic() - started < 2
