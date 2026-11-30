import io
import json
import threading
import time
import urllib.error
import urllib.request

import numpy as np
import pytest
import soundfile as sf
import uvicorn

from notetaker import setup
from notetaker.server import app

needs_weights = pytest.mark.skipif(not setup.weights_present(), reason="int4/diarization weights not downloaded")

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"


@pytest.fixture(scope="module", autouse=True)
def server(tmp_path_factory):
    from notetaker import history
    old_dir = history.HISTORY_DIR
    history.HISTORY_DIR = tmp_path_factory.mktemp("history")
    config = uvicorn.Config(app, host="127.0.0.1", port=PORT, log_level="error")
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            urllib.request.urlopen(BASE + "/api/health", timeout=1)
            break
        except Exception:
            time.sleep(0.1)
    else:
        raise RuntimeError("server did not start")
    yield
    srv.should_exit = True
    thread.join(timeout=5)
    history.HISTORY_DIR = old_dir


def get(path):
    with urllib.request.urlopen(BASE + path, timeout=10) as r:
        return r.status, json.loads(r.read())


def wav_bytes(seconds=2.0, sr=16000):
    buf = io.BytesIO()
    sf.write(buf, np.zeros(int(seconds * sr), dtype=np.float32), sr, format="WAV")
    return buf.getvalue()


def post_job(wav, lang="hi", speakers="auto"):
    boundary = "----notetakerboundary"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav + b"\r\n"
    for key, val in [("lang", lang), ("speakers", speakers)]:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f"name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        BASE + "/api/jobs", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_health():
    status, body = get("/api/health")
    assert status == 200
    assert body["status"] == "ok"


@needs_weights
def test_languages_include_hindi():
    _, langs = get("/api/languages")
    assert "hi" in langs


def test_ui_served():
    with urllib.request.urlopen(BASE + "/", timeout=10) as r:
        assert r.status == 200
        # Without the speech models, / goes to the setup page first.
        assert ("/app/" if setup.weights_present() else "/setup.html") in r.url and "Kiroku" in r.read().decode()


def test_wrong_sample_rate_rejected():
    status, _ = post_job(wav_bytes(sr=8000))
    assert status == 400


@needs_weights
def test_silence_job_completes():
    status, body = post_job(wav_bytes())
    assert status == 200
    job_id = body["job_id"]
    for _ in range(120):
        _, job = get(f"/api/jobs/{job_id}")
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.5)
    assert job["status"] == "done", job
    assert isinstance(job["result"], list)


@needs_weights
def test_quick_chunk_transcribes():
    boundary = "----notetakerboundary"
    wav = wav_bytes()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"c.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav + b"\r\n"
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"lang\"\r\n\r\nhi\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        BASE + "/api/quick", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    assert "text" in out and out["lang"] == "hi"


def test_quick_rejects_long_chunks():
    boundary = "----notetakerboundary"
    wav = wav_bytes(seconds=25)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"c.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        BASE + "/api/quick", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as e:
        assert e.code == 400


@needs_weights
def test_quick_auto_language_returns_known_lang():
    boundary = "----notetakerboundary"
    wav = wav_bytes()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"c.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav + b"\r\n"
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"lang\"\r\n\r\nauto\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        BASE + "/api/quick", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    _, langs = get("/api/languages")
    assert out["lang"] in langs


def test_unknown_engine_rejected():
    boundary = "----notetakerboundary"
    wav = wav_bytes()
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav + b"\r\n"
    body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"engine\"\r\n\r\nnope\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        BASE + "/api/jobs", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("expected 400")
    except urllib.error.HTTPError as e:
        assert e.code == 400


def test_history_ingest_dictation():
    boundary = "----notetakerboundary"
    wav = wav_bytes(seconds=2)
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"d.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav + b"\r\n"
    for key, val in [("lang", "hi"), ("text", "नमस्ते दुनिया"),
                     ("verdict", "verified_before_after"), ("source", "dictation")]:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; "
                 f"name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        BASE + "/api/history", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        rid = json.loads(r.read())["id"]
    _, rows = get("/api/history")
    assert any(x["id"] == rid and x["source"] == "dictation" for x in rows)
    with urllib.request.urlopen(BASE + f"/api/history/{rid}/export?fmt=md", timeout=10) as r:
        assert "नमस्ते दुनिया" in r.read().decode()


def test_setup_status_and_wizard_page():
    status, body = get("/api/setup/status")
    assert status == 200
    assert {"needs_setup", "accepted", "weights_present", "download"} <= set(body)
    with urllib.request.urlopen(BASE + "/setup.html", timeout=10) as r:
        assert r.status == 200
        assert "setup" in r.read().decode().lower()


def test_unknown_job_404():
    try:
        get("/api/jobs/nope")
        raise AssertionError("expected 404")
    except urllib.error.HTTPError as e:
        assert e.code == 404


def test_history_patch_and_delete():
    from notetaker import history
    history.save({"id": "patchme", "ts": "2026-11-27 10:00:00", "turns": []}, None)

    def call(method, body=None):
        req = urllib.request.Request(BASE + "/api/history/patchme", method=method,
                                     data=json.dumps(body).encode() if body else None,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, None

    assert call("PATCH", {"names": {"x": "bad"}})[0] == 400
    status, rec = call("PATCH", {"title": "Sync", "names": {"0": "Asha"}})
    assert status == 200 and rec["title"] == "Sync" and rec["names"] == {"0": "Asha"}
    assert call("DELETE")[0] == 200
    assert call("DELETE")[0] == 404


def test_cross_site_writes_and_foreign_hosts_blocked():
    req = urllib.request.Request(BASE + "/api/llm/settings", method="PUT", data=b'{"provider": ""}',
                                 headers={"Content-Type": "application/json", "Origin": "https://evil.example"})
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("expected 403")
    except urllib.error.HTTPError as e:
        assert e.code == 403
    req = urllib.request.Request(BASE + "/api/history", headers={"Host": "evil.example"})
    try:
        urllib.request.urlopen(req, timeout=10)
        raise AssertionError("expected 403")
    except urllib.error.HTTPError as e:
        assert e.code == 403
    status, _ = get("/api/llm/settings")
    assert status == 200


@needs_weights
def test_job_keeps_calendar_title_and_attendees():
    boundary = "----notetakerboundary"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav_bytes() + b"\r\n"
    for key, val in [("lang", "hi"), ("title", "Weekly sync"), ("attendees", "asha@x.com, bad, ravi@x.com")]:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(BASE + "/api/jobs", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        job_id = json.loads(r.read())["job_id"]
    for _ in range(120):
        _, job = get(f"/api/jobs/{job_id}")
        if job["status"] in ("done", "error"):
            break
        time.sleep(0.5)
    _, rec = get(f"/api/history/{job_id}")
    assert rec["title"] == "Weekly sync" and rec["attendees"] == ["asha@x.com", "ravi@x.com"]
    _, preview = get(f"/api/history/{job_id}/share/gmail")
    assert preview["to"] == ["asha@x.com", "ravi@x.com"]


def test_dictation_cleanup_endpoint_passthrough_and_history_keeps_raw(monkeypatch):
    from notetaker import llm
    monkeypatch.setattr(llm, "settings", lambda: {"dictation": {"cleanup": False, "match_app": True, "dictionary": []}})
    req = urllib.request.Request(BASE + "/api/dictation/cleanup", data=json.dumps({"text": " um hi ", "app": "Slack"}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=10) as r:
        out = json.loads(r.read())
    assert out["text"] == "um hi" and not out["cleaned"]

    boundary = "----notetakerboundary"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"d.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav_bytes() + b"\r\n"
    for key, val in [("text", "Ship it on Monday."), ("raw", "um ship it on friday no monday"),
                     ("app_name", "Slack"), ("cleanup_ms", "2100")]:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(BASE + "/api/history", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        rid = json.loads(r.read())["id"]
    _, rec = get(f"/api/history/{rid}")
    assert rec["turns"][0]["text"] == "Ship it on Monday." and rec["raw_text"].startswith("um ship")
    assert rec["app"] == "Slack" and rec["cleanup_ms"] == 2100


def test_engine_without_weights_is_refused_up_front(monkeypatch):
    from notetaker import setup
    monkeypatch.setattr(setup, "core_present", lambda: False)
    monkeypatch.setattr(setup, "flex_present", lambda: False)
    boundary = "----notetakerboundary"
    for engine, words in (("torch", "max-accuracy"), ("flex", "code-mix")):
        body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                f"filename=\"a.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav_bytes() + b"\r\n"
        for key, val in [("lang", "auto"), ("engine", engine)]:
            body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n").encode()
        body += f"--{boundary}--\r\n".encode()
        req = urllib.request.Request(BASE + "/api/jobs", data=body,
                                     headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        try:
            urllib.request.urlopen(req, timeout=10)
            raise AssertionError("expected 400")
        except urllib.error.HTTPError as e:
            detail = json.loads(e.read())["detail"]  # builds without torch refuse both engines up front
            assert e.code == 400 and (words in detail or "doesn't include" in detail)


def test_partial_flex_download_is_not_installed(tmp_path, monkeypatch):
    from notetaker import asr_torch, setup
    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "config.json").write_text("{}")  # config files arrive before the weights
    monkeypatch.setattr(asr_torch, "cached_official_dir", lambda repo=None: snap)
    assert not setup.flex_present()
    (snap / "model.safetensors").write_bytes(b"x")
    assert setup.flex_present()


def _post_json(path, body):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_native_meeting_flow(monkeypatch, tmp_path):
    from notetaker import appshell, paths
    monkeypatch.setattr(appshell, "helper_send", None)
    status, body = _post_json("/api/meeting/start", {"title": "x"})
    assert status == 409 and "Mac app" in body["detail"]  # extension falls back to tab capture

    sent = []
    monkeypatch.setattr(appshell, "helper_send", lambda line: sent.append(line) or True)
    monkeypatch.setattr(paths, "DATA", tmp_path)
    status, body = _post_json("/api/meeting/start", {"title": "Standup", "attendees": ["asha@x.com", "nope"], "lang": "hi"})
    mid = body["id"]
    assert status == 200 and sent[0].startswith(f"meeting-start {mid} ") and str(tmp_path) in sent[0]
    _post_json(f"/api/meeting/{mid}/event", {"event": "started", "mic": "MacBook Air Microphone", "others": "browser"})
    assert get(f"/api/meeting/{mid}")[1]["status"] == "recording"
    _, st = _post_json(f"/api/meeting/{mid}/stop", {})
    assert sent[-1] == "meeting-stop" and st["status"] == "stopping"
    folder = tmp_path / "meetings" / mid  # what the helper writes on stop
    folder.mkdir(parents=True)
    sf.write(folder / "mic.wav", np.zeros(32000, np.float32), 16000)
    sf.write(folder / "others.wav", np.zeros(32000, np.float32), 16000)
    _post_json(f"/api/meeting/{mid}/event", {"event": "finished", "seconds": 2})
    for _ in range(60):
        st = get(f"/api/meeting/{mid}")[1]
        if st["status"] in ("done", "error"):
            break
        time.sleep(0.5)
    assert st["status"] == "done", st
    _, rec = get(f"/api/history/{mid}")
    assert rec["title"] == "Standup" and rec["attendees"] == ["asha@x.com"] and rec["names"] == {"0": "You"}
    assert not folder.exists()  # temporary tracks cleaned up


def test_processing_shows_in_library_and_failed_jobs_can_retry(monkeypatch):
    from notetaker import server
    calls = {"n": 0}
    real = server.transcribe_meeting
    gate = threading.Event()

    def flaky(audio, **kw):
        calls["n"] += 1
        gate.wait(5)  # hold the job so the Library can see it in progress
        if calls["n"] == 1:
            raise RuntimeError("model crashed")
        return {"lang": "hi", "turns": [{"start": 0.0, "end": 1.0, "speaker": 0, "text": "फिर से"}]}
    monkeypatch.setattr(server, "transcribe_meeting", flaky)
    status, body = post_job(wav_bytes(seconds=2))
    jid = body["job_id"]
    for _ in range(40):  # appears right away as processing, first in the list
        rows = get("/api/history")[1]
        if rows and rows[0]["id"] == jid:
            break
        time.sleep(0.1)
    assert rows[0]["id"] == jid and rows[0]["status"] == "processing"
    assert get(f"/api/history/{jid}")[1]["status"] == "processing"
    gate.set()
    for _ in range(60):
        rec = get(f"/api/history/{jid}")[1]
        if rec.get("status") == "error":
            break
        time.sleep(0.2)
    assert rec["status"] == "error" and "model crashed" in rec["error"] and rec["audio"]
    assert any(r["id"] == jid and r["status"] == "error" for r in get("/api/history")[1])
    status, _ = _post_json(f"/api/history/{jid}/retry", {})
    assert status == 200
    for _ in range(60):
        rec = get(f"/api/history/{jid}")[1]
        if rec.get("turns"):
            break
        time.sleep(0.2)
    assert rec["turns"][0]["text"] == "फिर से" and "status" not in rec and calls["n"] == 2
    status, _ = _post_json(f"/api/history/{jid}/retry", {})
    assert status == 400  # finished recordings can't be retried
    monkeypatch.setattr(server, "transcribe_meeting", real)


def test_dictation_shows_processing_then_fills_in_same_row():
    did = "abcdef012345"
    assert _post_json("/api/dictation/start", {"id": did, "seconds": 3.2, "app": "Slack"})[0] == 200
    row = next(r for r in get("/api/history")[1] if r["id"] == did)
    assert row["status"] == "processing" and row["source"] == "dictation" and "Slack" in row["stage"]
    boundary = "----notetakerboundary"
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
            f"filename=\"d.wav\"\r\nContent-Type: audio/wav\r\n\r\n").encode() + wav_bytes(seconds=2) + b"\r\n"
    for key, val in [("text", "Typed into Slack"), ("dictation_id", did)]:
        body += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{val}\r\n").encode()
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(BASE + "/api/history", data=body,
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        assert json.loads(r.read())["id"] == did
    rows = [r for r in get("/api/history")[1] if r["id"] == did]
    assert len(rows) == 1 and not rows[0].get("status") and rows[0]["preview"] == "Typed into Slack"
    other = "0123456789ab"  # nothing recognised: the placeholder goes away
    _post_json("/api/dictation/start", {"id": other})
    _post_json(f"/api/dictation/{other}/cancel", {})
    assert all(r["id"] != other for r in get("/api/history")[1])


def test_done_only_after_the_recording_is_saved(monkeypatch, tmp_path):
    """Clients open a recording the moment its job says "done", so it must already be on disk."""
    from notetaker import history, server
    seen = []
    real_save = history.save

    def save(record, audio):
        seen.append(server.JOBS[record["id"]]["status"])
        return real_save(record, audio)
    monkeypatch.setattr(server.history, "save", save)
    doc = {"lang": "hi", "turns": [{"start": 0.0, "end": 1.0, "speaker": 0, "text": "ठीक है", "track": "mic"}]}
    monkeypatch.setattr(server, "transcribe_meeting", lambda audio, **kw: doc)
    monkeypatch.setattr(server, "transcribe_two_tracks", lambda mic, others, **kw: doc)
    silence = np.zeros(16000, dtype=np.float32)

    wav = tmp_path / "a.wav"
    sf.write(wav, silence, 16000)
    folder = tmp_path / "tracks"
    folder.mkdir()
    sf.write(folder / "mic.wav", silence, 16000)
    sf.write(folder / "others.wav", silence, 16000)
    for jid, run in [("done00000001", lambda j: server._worker(j, wav, "hi", -1, "int4", "native")),
                     ("done00000002", lambda j: server._worker_tracks(j, folder, "hi", "int4", "native", {}))]:
        server.JOBS[jid] = {"status": "queued", "stage": "queued", "progress": 0.0, "result": None}
        run(jid)
        assert server.JOBS[jid]["status"] == "done"
        assert seen[-1] == "running"  # not "done" yet while saving
        assert get(f"/api/history/{jid}")[1]["turns"][0]["text"] == "ठीक है"


def test_retry_without_audio_leaves_no_stuck_job():
    from notetaker import history, server
    rid = "noaudio00001"
    history.save({"id": rid, "ts": "2026-11-30 10:00:00", "turns": [], "status": "error", "error": "x",
                  "retry": {"kind": "single", "lang": "hi", "engine": "int4"}}, None)
    assert _post_json(f"/api/history/{rid}/retry", {})[0] == 400
    assert rid not in server.JOBS
    assert get(f"/api/history/{rid}")[1]["status"] == "error"  # not shown as "processing" forever
