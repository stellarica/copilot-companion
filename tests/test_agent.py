"""The real agent, over HTTP and in-process, with a stand-in whisper-server."""

import threading
import time

import pytest
from companion import agent as agent_module, server as server_module
from companion.agent import Agent, HttpLink, LocalLink, Unreachable
from stellarica_copilot import WhisperServerManager


def until(condition, timeout=15):
    deadline = time.monotonic() + timeout
    while not (value := condition()):
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.02)
    return value


@pytest.fixture
def run(whisper, monkeypatch):
    monkeypatch.setattr(server_module, "CLAIM_WAIT_S", 0.5)
    stop, threads = threading.Event(), []

    def start(link):
        agent = Agent(link, WhisperServerManager(external_url=whisper.url), stop)
        thread = threading.Thread(target=agent.run, daemon=True)
        thread.start()
        threads.append(thread)
        return thread

    yield start
    stop.set()
    whisper.gate.set()
    for thread in threads:
        thread.join(5)


@pytest.fixture
def remote(client, store):
    pc_id, token = store.add_pc("Gaming PC")
    store.update_user(store.users()[0]["id"], {"pc_id": pc_id})  # ana
    return HttpLink(client.base, token)


def test_remote_pc_transcribes_and_leaves_no_copy(client, store, run, remote, speech, tmp_path, monkeypatch):
    monkeypatch.setattr(agent_module.tempfile, "tempdir", str(tmp_path / "tmp"))
    (tmp_path / "tmp").mkdir()
    run(remote)
    ana = client.login("ana")
    job = ana.upload(speech)[1]["id"]
    until(lambda: store.job(job)["status"] == "done")
    result = ana("GET", f"/api/jobs/{job}")[1]
    assert result["segments"] == [{"start": 0.0, "end": 1.5, "text": "Hello there."}]
    assert (result["detected"], result["duration"], result["has_audio"]) == ("english", 2.0, False)
    assert result["pc_name"] == "Gaming PC"
    until(lambda: not list((tmp_path / "tmp").iterdir()))


def test_the_server_transcribes_by_itself(client, store, run, speech):
    run(LocalLink(store))
    job = client.login("ana").upload(speech, "keep_audio=1")[1]["id"]
    until(lambda: store.job(job)["status"] == "done")
    assert store.audio_path(job).read_bytes() == speech


def test_bad_audio_and_whisper_errors_are_reported(client, store, run, remote, speech, whisper):
    run(remote)
    ana = client.login("ana")
    bad = ana.upload(b"this is not audio")[1]["id"]
    until(lambda: store.job(bad)["status"] == "failed")
    assert "audio" in store.job(bad)["error"].lower()
    whisper.status = 500
    job = ana.upload(speech)[1]["id"]
    until(lambda: store.job(job)["status"] == "failed")
    whisper.status = 200
    assert ana("POST", f"/api/jobs/{job}/retry")[0] == 200
    until(lambda: store.job(job)["status"] == "done")


def test_cancelling_frees_the_pc_for_the_next_job(client, store, run, remote, speech, whisper):
    whisper.gate.clear()
    run(remote)
    ana = client.login("ana")
    first = ana.upload(speech)[1]["id"]
    assert whisper.asked.wait(10)
    ana("POST", f"/api/jobs/{first}/cancel")
    whisper.gate.set()
    second = ana.upload(speech)[1]["id"]
    until(lambda: store.job(second)["status"] == "done")
    assert store.job(first)["status"] == "cancelled" and not store.audio_path(first).exists()


def test_a_long_job_is_held_by_heartbeats(client, store, run, remote, speech, whisper, monkeypatch):
    from companion import store as store_module
    monkeypatch.setattr(agent_module, "HEARTBEAT_S", 0.1)
    monkeypatch.setattr(store_module, "LEASE_S", 0.6)
    whisper.gate.clear()
    run(remote)
    job = client.login("ana").upload(speech)[1]["id"]
    assert whisper.asked.wait(10)
    for _ in range(12):
        time.sleep(0.1)
        store.expire_leases()
        assert store.job(job)["status"] == "running"
    whisper.gate.set()
    until(lambda: store.job(job)["status"] == "done")


def test_the_result_survives_a_lost_connection(client, store, run, remote, speech):
    real, failures = remote.report, []

    def flaky(what, job, data):
        if what == "complete" and len(failures) < 2:
            failures.append(what)
            raise Unreachable("connection refused")
        real(what, job, data)

    remote.report = flaky
    run(remote)
    job = client.login("ana").upload(speech)[1]["id"]
    until(lambda: store.job(job)["status"] == "done")
    assert len(failures) == 2


def test_a_refused_token_ends_the_agent(client, store, remote, whisper):
    remote.token = "wrong"
    with pytest.raises(Exception, match="token is not valid"):
        Agent(remote, WhisperServerManager(external_url=whisper.url), threading.Event()).run()
