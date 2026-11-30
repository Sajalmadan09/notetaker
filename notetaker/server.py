"""Local notetaker server: upload/record audio -> speaker-labeled notes.

Run: uv run uvicorn notetaker.server:app --port 8000
Everything stays on this machine; weights are read from the local HF cache only.
"""
from __future__ import annotations

import io
import re
import os
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np
import soundfile as sf
from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from . import appshell, connectors, history, llm, setup
from .asr import Int4Asr, available_languages
from .asr_torch import FLEX_REPO, TorchAsr
from .audio import SR, is_silent
from .diarize import Diarizer
from .pipeline import transcribe_meeting, transcribe_two_tracks

app = FastAPI(title="on-desktop-notetaker")


_LOCAL_HOSTS = ("127.0.0.1", "localhost", "[::1]")


@app.middleware("http")
async def local_only(request, call_next):
    """Block DNS rebinding (foreign Host) and cross-site writes (foreign Origin): any web page
    can send requests to localhost, and this API holds transcripts and LLM keys."""
    host = request.headers.get("host", "").rsplit(":", 1)[0]
    if host not in _LOCAL_HOSTS and host != "testserver":
        return Response("forbidden host", status_code=403)
    origin = request.headers.get("origin")
    if origin and request.method not in ("GET", "HEAD", "OPTIONS"):
        from urllib.parse import urlparse
        o = urlparse(origin)
        if not (o.scheme == "chrome-extension" or o.hostname in ("127.0.0.1", "localhost", "::1")):
            return Response("forbidden origin", status_code=403)
    return await call_next(request)


@app.middleware("http")
async def no_cache(request, call_next):
    resp = await call_next(request)
    if not request.url.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-cache"  # UI ships inside the app; always revalidate
    return resp
ASR = Int4Asr()
TORCH_ASR = TorchAsr()
FLEX_ASR = TorchAsr(FLEX_REPO)
ENGINES = {"int4": ASR, "torch": TORCH_ASR, "flex": FLEX_ASR}
MODES = ("native", "mixed", "romanized")
DIARIZER = Diarizer()
JOBS: dict[str, dict] = {}
LOCK = threading.Lock()
EXECUTOR = ThreadPoolExecutor(max_workers=1)


def _set(job_id: str, **fields) -> None:
    with LOCK:
        JOBS[job_id].update(fields)


def _worker(job_id: str, path: Path, lang: str, num_clusters: int, engine: str, mode: str,
            meta: dict | None = None) -> None:
    try:
        _set(job_id, status="running", stage="loading")
        audio, sr = sf.read(path, dtype="float32", always_2d=True)
        audio = audio.mean(axis=1)

        def progress(stage: str, frac: float) -> None:
            _set(job_id, stage=stage, progress=frac)

        doc = transcribe_meeting(audio, lang=lang, num_clusters=num_clusters,
                                 progress=progress, mode=mode,
                                 asr=ENGINES[engine], lid=ASR,
                                 diarizer=DIARIZER)
        history.save({
            "id": job_id,
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "lang": doc["lang"],
            "engine": engine, "mode": mode,
            "duration_s": round(len(audio) / SR, 1),
            "turn_count": len(doc["turns"]),
            "preview": (doc["turns"][0]["text"][:80] if doc["turns"] else ""),
            "turns": doc["turns"],
            **(meta or {}),  # calendar event title + attendees, when recorded from an event
        }, path)
        # Only after the save: clients open the recording as soon as they see "done".
        _set(job_id, status="done", stage="done", progress=1.0,
             result=doc["turns"], detected_lang=doc["lang"])
    except Exception as e:
        _fail(job_id, e, path, {"kind": "single", "lang": lang, "num_clusters": num_clusters,
                                "engine": engine, "mode": mode}, meta)
    finally:
        path.unlink(missing_ok=True)


def _require_weights(engine: str) -> None:
    """Fail before upload, in words people understand, when an engine's model isn't downloaded."""
    if engine == "flex" and not setup.flex_present():
        raise HTTPException(400, "The code-mix engine isn't downloaded yet. Install it in Settings → Speech engine, "
                                 "or pick the Fast engine.")
    if engine == "torch" and not setup.core_present():
        raise HTTPException(400, "The max-accuracy engine isn't downloaded. Pick Fast or Code-mix.")


def _has_torch() -> bool:
    import importlib.util
    return importlib.util.find_spec("torch") is not None


def default_engine() -> tuple[str, str]:
    """(engine, mode) when a caller sends none (extension, dictation helper): flex code-mix once
    it's installed, else int4. Checked per call so a fresh flex download takes effect at once."""
    if os.environ.get("NOTETAKER_ENGINE"):
        return os.environ["NOTETAKER_ENGINE"], os.environ.get("NOTETAKER_MODE", "native")
    if _has_torch() and setup.flex_present():
        return "flex", os.environ.get("NOTETAKER_MODE", "mixed")
    return "int4", "native"


# ---- jobs in progress / failed, shown in the Library ------------------------------------------

STAGE_LABELS = {"queued": "Waiting", "loading": "Loading audio", "diarizing": "Telling speakers apart",
                "transcribing": "Writing it down", "uploading": "Saving"}


def _fail(job_id: str, err: Exception, audio: Path | None, params: dict, meta: dict | None) -> None:
    """A failed job stays in the Library with its error, its audio and what's needed to Retry."""
    msg = f"{type(err).__name__}: {err}"
    _set(job_id, status="error", error=msg)
    with LOCK:
        job = dict(JOBS.get(job_id, {}))
    meta = dict(meta or {})
    history.save({"id": job_id, "ts": job.get("ts") or time.strftime("%Y-%m-%d %H:%M:%S"),
                  "lang": params.get("lang"), "engine": params.get("engine"), "mode": params.get("mode"),
                  "duration_s": job.get("duration_s"), "turn_count": 0, "preview": "", "turns": [],
                  "status": "error", "error": msg, "retry": params,
                  "source": meta.pop("source", job.get("source") or "meeting"), **meta},
                 audio if audio is not None and audio.exists() else None)


DICTATIONS: dict[str, dict] = {}  # announced by the helper when you stop speaking


@app.post("/api/dictation/start")
def dictation_start(payload: dict = Body(...)) -> dict:
    """Helper: a dictation is being transcribed; show it in the Library until its text arrives."""
    did = str(payload.get("id", ""))
    if not re.fullmatch(r"[0-9a-f]{12}", did):
        raise HTTPException(400, "bad id")
    DICTATIONS[did] = {"started": time.time(), "duration_s": round(float(payload.get("seconds") or 0), 1),
                       "app": str(payload.get("app", ""))[:80]}
    return {"ok": True}


@app.post("/api/dictation/{did}/cancel")
def dictation_cancel(did: str) -> dict:
    DICTATIONS.pop(did, None)  # nothing recognised, or the helper gave up
    return {"ok": True}


def _pending_rows() -> list[dict]:
    """Recordings still being recorded (native meetings) or transcribed, newest first."""
    rows = []
    for did, d in list(DICTATIONS.items()):
        if time.time() - d["started"] > 600:  # helper died mid-dictation: don't show it forever
            DICTATIONS.pop(did, None)
            continue
        rows.append({"id": did, "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(d["started"])),
                     "title": None, "status": "processing", "source": "dictation",
                     "stage": "Writing it down" + (f" for {d['app']}" if d["app"] else ""), "progress": 0,
                     "duration_s": d["duration_s"], "turn_count": 0, "preview": "", "lang": None})
    with LOCK:
        jobs = {k: dict(v) for k, v in JOBS.items()}
    for mid, m in MEETINGS.items():
        if m["status"] in ("starting", "recording", "stopping") and mid not in jobs:
            rows.append({"id": mid, "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["started"])),
                         "title": m["meta"].get("title"), "status": "recording", "source": "meeting",
                         "stage": "Recording", "progress": 0, "duration_s": round(time.time() - m["started"]),
                         "turn_count": 0, "preview": "", "lang": m["lang"]})
    for jid, j in jobs.items():
        if j["status"] in ("queued", "running"):
            rows.append({"id": jid, "ts": j.get("ts", ""), "title": j.get("title"), "status": "processing",
                         "source": j.get("source", "meeting"), "stage": STAGE_LABELS.get(j["stage"], "Working"),
                         "progress": j.get("progress", 0), "duration_s": j.get("duration_s", 0),
                         "turn_count": 0, "preview": "", "lang": j.get("lang")})
    return sorted(rows, key=lambda r: r["ts"], reverse=True)


# ---- meetings recorded natively by the app (browser audio + built-in mic) ----------------------

MEETINGS: dict[str, dict] = {}


def _worker_tracks(job_id: str, folder: Path, lang: str, engine: str, mode: str, meta: dict) -> None:
    import shutil
    try:
        _set(job_id, status="running", stage="loading")
        mic, _ = sf.read(folder / "mic.wav", dtype="float32")
        others, _ = sf.read(folder / "others.wav", dtype="float32")

        def progress(stage: str, frac: float) -> None:
            _set(job_id, stage=stage, progress=frac)

        doc = transcribe_two_tracks(mic, others, lang=lang, mode=mode, progress=progress,
                                    asr=ENGINES[engine], diarizer=DIARIZER, lid=ASR)
        turns = [{k: v for k, v in t.items() if k != "track"} for t in doc["turns"]]
        mixed = Path(tempfile.mkstemp(suffix=".wav")[1])  # one file for playback
        sf.write(mixed, np.clip(mic + others, -1, 1), SR)
        history.save({
            "id": job_id, "ts": time.strftime("%Y-%m-%d %H:%M:%S"), "lang": doc["lang"],
            "engine": engine, "mode": mode, "duration_s": round(len(mic) / SR, 1),
            "turn_count": len(turns), "preview": turns[0]["text"][:80] if turns else "",
            "turns": turns, "names": {"0": "You"}, "source": "meeting", "capture": "app", **meta,
        }, mixed)
        _set(job_id, status="done", stage="done", progress=1.0, result=turns, detected_lang=doc["lang"])  # after the save
        shutil.rmtree(folder, ignore_errors=True)
    except Exception as e:  # keep the tracks so Retry can redo it with "You" labels intact
        mixed = None
        try:
            mic, _ = sf.read(folder / "mic.wav", dtype="float32")
            others, _ = sf.read(folder / "others.wav", dtype="float32")
            mixed = Path(tempfile.mkstemp(suffix=".wav")[1])
            sf.write(mixed, np.clip(mic + others, -1, 1), SR)
        except Exception:
            pass
        _fail(job_id, e, mixed, {"kind": "tracks", "folder": str(folder), "lang": lang,
                                 "engine": engine, "mode": mode}, {**meta, "source": "meeting", "capture": "app"})


@app.post("/api/meeting/start")
def meeting_start(payload: dict = Body(...)) -> dict:
    """Extension: the user joined a meeting; the app records browser audio + built-in mic."""
    from . import paths
    if appshell.helper_send is None:
        raise HTTPException(409, "Kiroku isn't running as the Mac app, so it can't record meeting audio itself.")
    mid = uuid.uuid4().hex[:12]
    folder = paths.DATA / "meetings" / mid
    title = str(payload.get("title", "")).strip()[:120]
    emails = [a.strip() for a in payload.get("attendees") or [] if connectors._EMAIL.match(str(a).strip())][:50]
    MEETINGS[mid] = {"id": mid, "status": "starting", "started": time.time(), "folder": str(folder),
                     "lang": str(payload.get("lang") or "hi"), "error": "",
                     "meta": {**({"title": title} if title else {}), **({"attendees": emails} if emails else {})}}
    if not appshell.helper_send(f"meeting-start {mid} {folder}"):
        MEETINGS[mid].update(status="error", error="The Kiroku helper isn't running. Quit and reopen Kiroku.")
        raise HTTPException(409, MEETINGS[mid]["error"])
    return {"id": mid}


@app.post("/api/meeting/{mid}/stop")
def meeting_stop(mid: str) -> dict:
    m = MEETINGS.get(mid)
    if m is None:
        raise HTTPException(404, "unknown meeting")
    if m["status"] in ("starting", "recording") and appshell.helper_send:
        m["status"] = "stopping"
        appshell.helper_send("meeting-stop")
    return meeting_status(mid)


@app.post("/api/meeting/{mid}/event")
def meeting_event(mid: str, payload: dict = Body(...)) -> dict:
    """From the native helper: started / levels / finished / error."""
    m = MEETINGS.get(mid)
    if m is None:
        raise HTTPException(404, "unknown meeting")
    ev = payload.get("event")
    if ev == "started":  # mic is up (or failed); the browser tap reports separately ("others")
        m.update(status="recording", mic=payload.get("mic"), echo_cancellation=payload.get("echo_cancellation"),
                 warnings=[f"mic: {payload['mic_error']}"] if payload.get("mic_error") else [])
    elif ev == "others":
        if payload.get("others_error"):
            m.setdefault("warnings", []).append(f"meeting audio: {payload['others_error']}")
            if m.get("mic") is None and m["status"] == "recording":
                m.update(status="error", error="Kiroku couldn't record your mic or the meeting audio.")
        else:
            m["others"] = payload.get("others")
    elif ev == "levels":
        m["levels"] = {"mic": payload.get("mic"), "others": payload.get("others")}
    elif ev == "error":
        m.update(status="error", error=str(payload.get("error") or payload.get("others_error") or "recording failed"))
    elif ev == "finished":
        engine, mode = default_engine()
        m["status"] = "processing"
        with LOCK:
            JOBS[mid] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["started"])),
                         "title": m["meta"].get("title"), "source": "meeting",
                         "duration_s": round(float(payload.get("seconds") or 0), 1),
                         "status": "queued", "stage": "queued", "progress": 0.0, "lang": m["lang"],
                         "speakers": "auto", "engine": engine, "mode": mode, "result": None,
                         "error": None, "detected_lang": None}
        EXECUTOR.submit(_worker_tracks, mid, Path(m["folder"]), m["lang"], engine, mode, m["meta"])
    return {"ok": True}


@app.get("/api/meeting/{mid}")
def meeting_status(mid: str) -> dict:
    m = MEETINGS.get(mid)
    if m is None:
        raise HTTPException(404, "unknown meeting")
    out = {k: v for k, v in m.items() if k not in ("folder", "meta")}
    if mid in JOBS:
        with LOCK:
            job = dict(JOBS[mid])
        out.update(status={"done": "done", "error": "error"}.get(job["status"], "processing"),
                   stage=job["stage"], progress=job["progress"], turns=len(job["result"] or []),
                   error=job.get("error") or out.get("error", ""))
    return out


@app.on_event("startup")
def warm_default_engine() -> None:
    """Load flex in the background so the first dictation doesn't hit the ~60 s cold load."""
    if default_engine()[0] == "flex":
        threading.Thread(target=lambda: FLEX_ASR._load(), daemon=True).start()


@app.get("/api/health")
def health() -> dict:
    engine, mode = default_engine()
    return {"status": "ok", "asr_loaded": ASR.loaded, "diarizer_loaded": DIARIZER.loaded,
            "torch": _has_torch(), "flex": _has_torch() and setup.flex_present(),
            "flex_loaded": FLEX_ASR.loaded, "core": _has_torch() and setup.core_present(),
            "default_engine": engine, "default_mode": mode}


@app.post("/api/ext/diag")
def ext_diag(payload: dict = Body(...)) -> dict:
    """Chrome extension recorder events (track mute/ended, levels) for debugging silent recordings."""
    import json as _json
    from . import paths
    log = paths.DATA / "extension-diag.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    if log.exists() and log.stat().st_size > 2_000_000:
        log.unlink()  # keep it small
    with log.open("a") as f:
        f.write(time.strftime("%H:%M:%S ") + _json.dumps(payload, ensure_ascii=False)[:2000] + "\n")
    return {"ok": True}


@app.post("/api/app/show")
def app_show() -> dict:
    """Menu bar → Open Kiroku. No-op when running without a native window (browser/dev)."""
    if appshell.show:
        appshell.show()
    return {"window": appshell.show is not None}


@app.post("/api/app/quit")
def app_quit() -> dict:
    if appshell.quit:
        appshell.quit()
    return {"window": appshell.quit is not None}


@app.get("/api/languages")
def languages() -> list[str]:
    return available_languages()


@app.post("/api/jobs")
async def create_job(file: UploadFile = File(...), lang: str = Form("hi"),
                     speakers: str = Form("auto"), engine: str = Form(""),
                     title: str = Form(""), attendees: str = Form(""),
                     mode: str = Form("")) -> dict:
    engine = engine or default_engine()[0]  # extension/helper send none
    mode = mode or (default_engine()[1] if engine == default_engine()[0] else "native")
    if engine not in ENGINES:
        raise HTTPException(400, "engine must be int4, torch or flex")
    if mode not in MODES:
        raise HTTPException(400, "mode must be native, mixed or romanized")
    if engine in ("torch", "flex"):
        try:
            import torch  # noqa: F401
        except Exception:
            raise HTTPException(400, "This build of Kiroku doesn't include the code-mix engine. Use the Fast engine.")
        _require_weights(engine)
    try:
        num_clusters = -1 if speakers == "auto" else int(speakers)
    except ValueError:
        raise HTTPException(400, "speakers must be 'auto' or an integer")
    data = await file.read()
    try:
        audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    except Exception:
        raise HTTPException(400, "unreadable audio; send a WAV file")
    if sr != SR:
        raise HTTPException(400, f"expected {SR} Hz WAV, got {sr} Hz (the web UI converts automatically)")
    if len(audio) < SR // 2:
        raise HTTPException(400, "audio shorter than 0.5 s")
    tmp = Path(tempfile.mkstemp(suffix=".wav")[1])
    sf.write(tmp, audio.mean(axis=1), SR)
    job_id = uuid.uuid4().hex[:12]
    with LOCK:
        JOBS[job_id] = {"ts": time.strftime("%Y-%m-%d %H:%M:%S"), "title": title.strip()[:120] or None,
                        "source": "meeting", "duration_s": round(len(audio) / SR, 1),
                        "status": "queued", "stage": "queued", "progress": 0.0,
                        "lang": lang, "speakers": speakers, "engine": engine, "mode": mode,
                        "result": None, "error": None, "detected_lang": None}
    meta = {}
    if title.strip():
        meta["title"] = title.strip()[:120]
    emails = [a.strip() for a in attendees.split(",") if connectors._EMAIL.match(a.strip())][:50]
    if emails:
        meta["attendees"] = emails
    EXECUTOR.submit(_worker, job_id, tmp, lang, num_clusters, engine, mode, meta)
    return {"job_id": job_id}


@app.post("/api/quick")
def quick(file: UploadFile = File(...), lang: str = Form("hi"),
          engine: str = Form(""), mode: str = Form("")) -> dict:
    """Provisional live transcription of a <=20 s chunk; diarization happens later."""
    data = file.file.read()
    try:
        audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    except Exception:
        raise HTTPException(400, "unreadable audio; send a WAV file")
    if sr != SR:
        raise HTTPException(400, f"expected {SR} Hz WAV, got {sr} Hz")
    audio = audio.mean(axis=1)
    if len(audio) > 20 * SR:
        raise HTTPException(400, "quick chunks must be <= 20 s")
    engine = engine or default_engine()[0]
    mode = mode or (default_engine()[1] if engine == default_engine()[0] else "native")
    if engine not in ENGINES or mode not in MODES:
        raise HTTPException(400, "bad engine or mode")
    if engine != "int4":
        _require_weights(engine)
    if lang == "auto":
        lang = ASR.identify(audio)[0][0]
    text = ENGINES[engine].transcribe(audio, lang, mode=mode) if len(audio) >= SR // 2 and not is_silent(audio) else ""
    return {"text": text, "lang": lang}


@app.get("/api/jobs/{job_id}")
def get_job(job_id: str) -> dict:
    with LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(404, "unknown job")
    return job


@app.post("/api/history")
async def history_add(file: UploadFile = File(...), lang: str = Form("hi"),
                      text: str = Form(...), verdict: str = Form(""),
                      insert_path: str = Form(""), asr_ms: int = Form(0),
                      source: str = Form("dictation"), raw: str = Form(""), app_name: str = Form(""),
                      cleanup_ms: int = Form(0), dictation_id: str = Form("")) -> dict:
    """Ingest a dictation (or other single-utterance recording) from the helper."""
    data = await file.read()
    try:
        audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    except Exception:
        raise HTTPException(400, "unreadable audio; send a WAV file")
    if sr != SR:
        raise HTTPException(400, f"expected {SR} Hz WAV, got {sr} Hz")
    duration = round(len(audio) / SR, 1)
    # Same id as the "processing" placeholder the helper announced, so it fills in where it was.
    rid = dictation_id if re.fullmatch(r"[0-9a-f]{12}", dictation_id) else uuid.uuid4().hex[:12]
    tmp = Path(tempfile.mkstemp(suffix=".wav")[1])
    sf.write(tmp, audio.mean(axis=1), SR)
    history.save({
        "id": rid,
        "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
        "lang": lang,
        "engine": "int4",
        "duration_s": duration,
        "turn_count": 1,
        "preview": text[:80],
        "source": source,
        "verdict": verdict,
        "insert_path": insert_path,
        "asr_ms": asr_ms,
        **({"raw_text": raw, "cleanup_ms": cleanup_ms} if raw and raw != text else {}),
        **({"app": app_name} if app_name else {}),
        "turns": [{"start": 0.0, "end": duration, "speaker": 0, "text": text}],
    }, tmp)
    DICTATIONS.pop(rid, None)  # after the save, so the Library row never blinks out
    return {"id": rid}


@app.get("/api/history")
def history_list() -> list[dict]:
    """Saved recordings plus ones still recording/processing (shown first), so nothing seems lost."""
    pending = _pending_rows()
    busy = {r["id"] for r in pending}
    return pending + [r for r in history.listing() if r["id"] not in busy]


@app.get("/api/history/{rid}")
def history_get(rid: str) -> dict:
    for row in _pending_rows():  # still recording or being transcribed (also during a Retry)
        if row["id"] == rid:
            return {**row, "turns": []}
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    return record


@app.post("/api/history/{rid}/retry")
def history_retry(rid: str) -> dict:
    """Re-run a failed transcription with its saved audio (both tracks for app-recorded meetings)."""
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    params = record.get("retry")
    if record.get("status") != "error" or not params:
        raise HTTPException(400, "only failed recordings can be retried")
    engine, mode = params.get("engine") or default_engine()[0], params.get("mode") or "native"
    if engine != "int4":
        try:
            _require_weights(engine)
        except HTTPException:
            engine, mode = default_engine()  # the engine it used isn't available any more
    meta = {k: record[k] for k in ("title", "attendees") if record.get(k)}
    tracks = params.get("kind") == "tracks" and Path(params["folder"]).exists()
    if not tracks and not record.get("audio"):  # check before JOBS, or it shows "processing" forever
        raise HTTPException(400, "this recording's audio wasn't kept, so it can't be retried")
    with LOCK:
        JOBS[rid] = {"ts": record.get("ts"), "title": record.get("title"), "source": record.get("source", "meeting"),
                     "duration_s": record.get("duration_s"), "status": "queued", "stage": "queued", "progress": 0.0,
                     "lang": params.get("lang"), "engine": engine, "mode": mode, "result": None,
                     "error": None, "detected_lang": None}
    if tracks:
        EXECUTOR.submit(_worker_tracks, rid, Path(params["folder"]), params.get("lang") or "hi", engine, mode, meta)
    else:
        tmp = Path(tempfile.mkstemp(suffix=".wav")[1])
        tmp.write_bytes((history.HISTORY_DIR / record["audio"]).read_bytes())
        EXECUTOR.submit(_worker, rid, tmp, params.get("lang") or "hi", params.get("num_clusters", -1), engine, mode,
                        {**meta, **({"source": record["source"]} if record.get("source") else {})})
    return {"id": rid, "status": "processing"}


@app.patch("/api/history/{rid}")
def history_patch(rid: str, payload: dict = Body(...)) -> dict:
    """{"title": str, "names": {"0": "Priya"}} — either key optional."""
    summary = payload.get("summary")
    if summary is not None and not isinstance(summary, dict):
        raise HTTPException(400, "summary must be an object")
    names = payload.get("names")
    if names is not None and not (isinstance(names, dict) and all(str(k).isdigit() for k in names)):
        raise HTTPException(400, "names must map speaker numbers to names")
    title = payload.get("title")
    record = history.update(rid, title=str(title) if title is not None else None, names=names,
                            summary=summary)
    if record is None:
        raise HTTPException(404, "unknown recording")
    return record


@app.post("/api/history/{rid}/summarize")
def history_summarize(rid: str) -> dict:
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    try:
        summary = llm.summarize(record)
    except llm.LLMError as e:
        raise HTTPException(400, str(e))
    return history.update(rid, summary=summary)


@app.post("/api/history/{rid}/ask")
def history_ask(rid: str, payload: dict = Body(...)) -> dict:
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    question = str(payload.get("question", "")).strip()
    if not question:
        raise HTTPException(400, "question is required")
    try:
        return {"answer": llm.ask(record, question, payload.get("prior") or [])}
    except llm.LLMError as e:
        raise HTTPException(400, str(e))


@app.get("/api/connectors")
def connectors_list() -> dict:
    return {"connectors": connectors.listing(), "slack_manifest": connectors.SLACK_MANIFEST}


@app.put("/api/connectors/{cid}")
def connectors_save(cid: str, payload: dict = Body(...)) -> dict:
    try:
        return connectors.save(cid, payload.get("values"), payload.get("secrets"))
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.post("/api/connectors/{cid}/test")
def connectors_test(cid: str) -> dict:
    if cid not in connectors.PRESETS:
        raise HTTPException(404, "unknown connector")
    try:
        return {"tools": connectors.tools(cid)}
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.post("/api/connectors/{cid}/connect")
def google_connect(cid: str, request: Request) -> dict:
    """Start Google sign-in in the system browser (Google blocks sign-in inside embedded webviews)."""
    import webbrowser
    redirect = f"http://127.0.0.1:{request.url.port or 80}/api/connectors/google/callback"
    try:
        url = connectors.google_auth_url(cid, redirect)
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))
    webbrowser.open(url)
    return {"url": url, "redirect_uri": redirect}


@app.get("/api/calendar/upcoming")
def calendar_upcoming() -> list[dict]:
    try:
        return connectors.calendar_upcoming()
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.post("/api/connectors/{cid}/disconnect")
def connectors_disconnect(cid: str) -> dict:
    try:
        return connectors.disconnect(cid)
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.get("/api/connectors/google/callback")
def google_callback(state: str = "", code: str = "", error: str = "") -> HTMLResponse:
    import html
    try:
        if error:
            raise connectors.ConnectorError(f"Google sign-in was cancelled ({error}).")
        cid = connectors.google_callback(state, code)
        title, msg, ok = f"{connectors.PRESETS[cid]['label']} connected", "You can close this tab and go back to Kiroku.", True
    except connectors.ConnectorError as e:
        title, msg, ok = "Not connected", str(e), False
    color = "#4f7a34" if ok else "#d23a2a"
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8"><title>{title}</title>
<body style="font:16px -apple-system,sans-serif;background:#f3ede2;color:#1a1714;display:grid;place-items:center;height:100vh;margin:0">
<div style="border:2px solid #1a1714;box-shadow:5px 5px 0 #1a1714;background:#fbf7ef;padding:28px 32px;max-width:440px">
<div style="width:34px;height:34px;background:#d23a2a;color:#fff8ec;display:grid;place-items:center;font:600 20px serif;border-radius:5px;transform:rotate(-4deg)">記</div>
<h1 style="font:600 24px Georgia,serif;margin:16px 0 8px;color:{color}">{html.escape(title)}</h1>
<p style="margin:0">{html.escape(msg)}</p></div></body>""", status_code=200 if ok else 400)


@app.get("/api/history/{rid}/share/gmail")
def gmail_preview(rid: str) -> dict:
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    return {"subject": f"Notes: {record.get('title') or 'meeting'} ({record.get('ts', '')[:10]})",
            "body": connectors.notes_markdown(record, plain=True), "to": record.get("attendees", [])}


@app.post("/api/history/{rid}/share/gmail")
def gmail_share(rid: str, payload: dict = Body(...)) -> dict:
    """Creates a Gmail draft from exactly what the user reviewed; never sends."""
    if history.get(rid) is None:
        raise HTTPException(404, "unknown recording")
    to = payload.get("to") or []
    if not isinstance(to, list):
        raise HTTPException(400, "to must be a list of email addresses")
    try:
        return {"draft_id": connectors.gmail_draft([str(a) for a in to], str(payload.get("subject", "")),
                                                   str(payload.get("body", "")))}
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.get("/api/connectors/slack/channels")
def slack_channels() -> list[dict]:
    try:
        return connectors.slack_channels()
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.get("/api/history/{rid}/share/slack")
def slack_preview(rid: str) -> dict:
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    return {"text": connectors.notes_markdown(record)}


@app.post("/api/history/{rid}/share/slack")
def slack_share(rid: str, payload: dict = Body(...)) -> dict:
    """Posts exactly the text the user reviewed in the share dialog."""
    if history.get(rid) is None:
        raise HTTPException(404, "unknown recording")
    try:
        return {"result": connectors.slack_post(str(payload.get("channel_id", "")), str(payload.get("text", "")))}
    except connectors.ConnectorError as e:
        raise HTTPException(400, str(e))


@app.post("/api/dictation/cleanup")
def dictation_cleanup(payload: dict = Body(...)) -> dict:
    """Called by the dictation helper between ASR and typing. Never fails: returns the raw
    text when cleanup is off, unavailable, slow, or misbehaves."""
    return llm.cleanup_dictation(str(payload.get("text", ""))[:5000], str(payload.get("app", ""))[:80])


@app.get("/api/llm/settings")
def llm_settings() -> dict:
    return llm.settings()


@app.put("/api/llm/settings")
def llm_save(payload: dict = Body(...)) -> dict:
    try:
        return llm.save_settings(payload)
    except llm.LLMError as e:
        raise HTTPException(400, str(e))


@app.post("/api/llm/test")
def llm_test() -> dict:
    try:
        return llm.test_provider()
    except llm.LLMError as e:
        raise HTTPException(400, str(e))


@app.get("/api/llm/models")
def llm_models(provider: str) -> list[str]:
    if provider not in llm.PROVIDERS:
        raise HTTPException(400, "unknown provider")
    try:
        return llm.list_models(provider)
    except llm.LLMError as e:
        raise HTTPException(400, str(e))


@app.delete("/api/history/{rid}")
def history_delete(rid: str) -> dict:
    if not history.delete(rid):
        raise HTTPException(404, "unknown recording")
    return {"deleted": rid}


@app.get("/api/history/{rid}/audio")
def history_audio(rid: str) -> FileResponse:
    record = history.get(rid)
    if record is None or not record.get("audio"):
        raise HTTPException(404, "no audio for this recording")
    return FileResponse(history.HISTORY_DIR / record["audio"], media_type="audio/wav")


@app.get("/api/history/{rid}/export")
def history_export(rid: str, fmt: str = "md") -> Response:
    record = history.get(rid)
    if record is None:
        raise HTTPException(404, "unknown recording")
    if fmt == "md":
        content, media, ext = history.as_md(record).encode(), "text/markdown", "md"
    elif fmt == "txt":
        content, media, ext = history.as_txt(record).encode(), "text/plain", "txt"
    elif fmt == "pdf":
        content, media, ext = history.as_pdf(record), "application/pdf", "pdf"
    else:
        raise HTTPException(400, "fmt must be md, txt, or pdf")
    return Response(content=content, media_type=media,
                    headers={"Content-Disposition": f'attachment; filename="notetaker-{rid}.{ext}"'})


@app.get("/api/setup/status")
def setup_status() -> dict:
    return setup.status()


@app.post("/api/setup/accept")
def setup_accept() -> dict:
    setup.accept()
    return {"accepted": True}


@app.post("/api/setup/download")
def setup_download() -> dict:
    setup.start_download()
    return {"started": True}


@app.post("/api/setup/hf-token")
def setup_hf_token(payload: dict = Body(...)) -> dict:
    """Save the user's Hugging Face token (needed for the gated code-mix model) and say who it is."""
    try:
        return {"user": setup.save_hf_token(str(payload.get("token", "")).strip())}
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.post("/api/setup/download-flex")
def setup_download_flex() -> dict:
    setup.start_flex_download()
    return {"started": True}


@app.get("/")
def root() -> Response:
    if setup.needs_setup():
        return RedirectResponse("/setup.html")
    return RedirectResponse("/app/#/record")


app.mount("/", StaticFiles(directory=Path(__file__).parent / "static", html=True), name="ui")
