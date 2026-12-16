"""AI workspace engine.

Runs one isolated code-server container with the Cline agent per workspace, behind the nginx IDE
gateway. Aaptor's ai-dev-workspace-service is the only caller of /engine/v1/workspaces (with
X-Engine-Key); it starts a workspace for each attempt and finishes it on submit or time over.
Finishing saves the project and its timeline, the AI prompt log and the workspace events, which the
service then downloads.
"""
import asyncio
import contextlib
import hmac
import json
import logging
import re
import secrets
import shutil
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import redis.asyncio as redis
from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, ValidationError

from app import detect, docker_manager, evaluator, litellm_client, sonar, starter
from app.config import LANGUAGES, TEST_MODES, get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
log = logging.getLogger("aiws-engine")

_redis: Optional[redis.Redis] = None
_background: Set[asyncio.Task] = set()
_TOKEN_IN_PATH = re.compile(r"^/ide/([A-Za-z0-9_-]{20,64})(?:/|$)")
_ID = re.compile(r"^[0-9a-f]{12}$")
FILES = ("workspace.tar.gz", "prompts.json", "events.json", "meta.json")
MAX_EVENTS = 20_000
AI_MODES = ("off", "plan", "approve", "agent")
# Never returned by the API.
PRIVATE_FIELDS = ("token", "ws_token", "llm_key")
PREFIX = "/engine/v1"
# Ended workspaces, scored by when they ended; the cleanup deletes what they left behind.
ENDED = "aiws:ended"
EVALS_ENDED = "aiws:evals_ended"
MAX_SNAPSHOT_BYTES = 300 * 1024 * 1024
_eval_slots: Optional[asyncio.Semaphore] = None


def r() -> redis.Redis:
    assert _redis is not None
    return _redis


def _key(workspace_id: str) -> str:
    return f"aiws:session:{workspace_id}"


def _files_dir(workspace_id: str) -> Path:
    return Path(get_settings().data_dir) / "snapshots" / workspace_id


def _spawn(coro) -> None:
    task = asyncio.create_task(coro)
    _background.add(task)
    task.add_done_callback(_background.discard)


def require_engine_key(x_engine_key: str = Header(default="")) -> None:
    if not hmac.compare_digest(x_engine_key, get_settings().engine_key):
        raise HTTPException(status_code=401, detail="Engine key required")


async def workspace_from_token(x_aiws_workspace_token: str = Header(default="")) -> str:
    """The workspace a token belongs to. Only the Aaptor extension inside it has the token."""
    wid = await r().get(f"aiws:wstoken:{x_aiws_workspace_token}") if x_aiws_workspace_token else None
    if not wid:
        raise HTTPException(status_code=401, detail="Workspace token required")
    return wid


async def _existing(workspace_id: str) -> Dict[str, str]:
    d = await r().hgetall(_key(workspace_id)) if _ID.match(workspace_id) else {}
    if not d:
        raise HTTPException(status_code=404, detail="No such workspace")
    return d


# ----- stopping and finishing -----

async def _release(workspace_id: str, data: Dict[str, str]) -> None:
    """Removes the container, network, key and tokens. The volume stays."""
    await asyncio.to_thread(docker_manager.stop, workspace_id)
    with contextlib.suppress(Exception):
        await litellm_client.delete_key(workspace_id)
    if data.get("token"):
        await r().delete(f"aiws:token:{data['token']}")
    if data.get("ws_token"):
        await r().delete(f"aiws:wstoken:{data['ws_token']}")
    await r().srem("aiws:active", workspace_id)


async def _stop(workspace_id: str, reason: str) -> None:
    """Stops a workspace without saving anything."""
    data = await r().hgetall(_key(workspace_id))
    await _release(workspace_id, data)
    now = int(time.time())
    if data:
        await r().hset(_key(workspace_id), mapping={"status": "stopped", "ended_reason": reason, "ended_at": now})
    await r().zadd(ENDED, {workspace_id: now}, nx=True)
    log.info("workspace %s stopped: %s", workspace_id, reason)


async def _finish(workspace_id: str, reason: str) -> None:
    """Saves the project, timeline, prompt log and events, then stops the workspace. Safe to call twice."""
    lock = f"aiws:finishing:{workspace_id}"
    if not await r().set(lock, "1", nx=True, ex=900):
        for _ in range(180):  # another call is finishing it; wait for that one
            await asyncio.sleep(1)
            if not await r().exists(lock):
                break
        return
    try:
        data = await r().hgetall(_key(workspace_id))
        if not data or data.get("status") in ("finished", "stopped"):
            return
        await r().hset(_key(workspace_id), "status", "finishing")
        out = _files_dir(workspace_id)
        out.mkdir(parents=True, exist_ok=True)
        errors: List[str] = []

        snapshot_from = "workspace"
        try:
            if not await asyncio.to_thread(docker_manager.running, workspace_id):
                raise RuntimeError("the workspace container is not running")
            await asyncio.to_thread(docker_manager.exec_in, workspace_id, ["aiws-timeline", "commit", "submit"])
            (out / "workspace.tar.gz").write_bytes(await asyncio.to_thread(docker_manager.snapshot, workspace_id))
        except Exception as e:  # noqa: BLE001
            # A workspace that stopped still has the project on its volume: save it from there.
            snapshot_from = "volume"
            log.warning("workspace %s: saving the project from its volume (%s)", workspace_id, e)
            try:
                (out / "workspace.tar.gz").write_bytes(await asyncio.to_thread(
                    docker_manager.snapshot_from_volume, workspace_id, data.get("language") or "general"))
            except Exception as e2:  # noqa: BLE001
                snapshot_from = ""
                errors.append(f"project snapshot: {e}; from the volume: {e2}")

        key = data.get("llm_key", "")
        prompts: List[Dict[str, Any]] = []
        try:
            prompts = await litellm_client.prompts(key)
        except Exception as e:  # noqa: BLE001
            errors.append(f"prompt log: {e}")
        (out / "prompts.json").write_text(json.dumps(prompts, indent=1, default=str), encoding="utf-8")

        events = [json.loads(e) for e in await r().lrange(f"aiws:events:{workspace_id}", 0, -1)]
        (out / "events.json").write_text(json.dumps(events, indent=1), encoding="utf-8")

        spend: Dict[str, Any] = {}
        with contextlib.suppress(Exception):
            spend = await litellm_client.spend(key)
        now = int(time.time())
        meta = {
            "workspace_id": workspace_id,
            **{k: v for k, v in data.items() if k not in PRIVATE_FIELDS},
            "status": "finished", "finished_reason": reason, "finished_at": now, "snapshot_from": snapshot_from,
            **spend, "prompt_count": len(prompts), "event_count": len(events), "errors": errors,
        }
        (out / "meta.json").write_text(json.dumps(meta, indent=1, default=str), encoding="utf-8")

        await _release(workspace_id, data)
        await r().hset(_key(workspace_id), mapping={
            "status": "finished", "finished_reason": reason, "finished_at": now,
            "spend_usd": spend.get("spend_usd", 0), "prompt_count": len(prompts),
            "event_count": len(events), "errors": "; ".join(errors),
        })
        await r().zadd(ENDED, {workspace_id: now})
        log.info("workspace %s finished (%s), %d prompts, %d events, errors: %s", workspace_id, reason, len(prompts), len(events), errors)
    finally:
        await r().delete(lock)


async def _wait_until_ready(workspace_id: str, seconds: int = 90) -> bool:
    """Waits for code-server inside the workspace to answer, so the IDE link works the moment it is returned."""
    for _ in range(seconds):
        try:
            code, _, _ = await asyncio.to_thread(
                docker_manager.exec_in, workspace_id, ["curl", "-sf", "-m", "2", "http://localhost:8080/healthz"])
            if code == 0:
                return True
        except Exception:  # noqa: BLE001
            pass
        await asyncio.sleep(1)
    return False


async def _last_heartbeat(workspace_id: str) -> Optional[int]:
    """When a browser was last connected to the workspace's code-server, in seconds since the epoch."""
    try:
        code, out, _ = await asyncio.to_thread(
            docker_manager.exec_in, workspace_id, ["curl", "-s", "-m", "5", "http://localhost:8080/healthz"])
        if code == 0:
            beat = json.loads(out).get("lastHeartbeat")
            return int(beat / 1000) if beat else None
    except Exception:  # noqa: BLE001
        pass
    return None


async def _cleanup() -> None:
    """Deletes everything an ended workspace left on the engine once retention_hours have passed:
    its volume, saved files, events, record and the prompts in LiteLLM's log."""
    s = get_settings()
    now = int(time.time())
    active = await r().smembers("aiws:active")
    # Leftovers from before cleanup existed, or whose end was never recorded: start their clock now.
    snapshot_root = Path(s.data_dir) / "snapshots"
    on_disk = {p.name for p in snapshot_root.iterdir() if p.is_dir()} if snapshot_root.exists() else set()
    for wid in set(await asyncio.to_thread(docker_manager.all_volume_ids)) | on_disk:
        if _ID.match(wid) and wid not in active and await r().zscore(ENDED, wid) is None:
            d = await r().hgetall(_key(wid))
            await r().zadd(ENDED, {wid: int(d.get("finished_at") or d.get("ended_at") or now)})
    cutoff = now - int(s.retention_hours * 3600)
    for eid in await r().zrangebyscore(EVALS_ENDED, 0, cutoff):
        await asyncio.to_thread(shutil.rmtree, _eval_dir(eid), True)
        await r().delete(_eval_key(eid))
        await r().zrem(EVALS_ENDED, eid)
    for wid in await r().zrangebyscore(ENDED, 0, cutoff):
        if wid in active:
            await r().zrem(ENDED, wid)
            continue
        try:
            await asyncio.to_thread(docker_manager.remove_volume, wid)
            await asyncio.to_thread(shutil.rmtree, _files_dir(wid), True)
            await asyncio.to_thread(docker_manager.purge_prompt_log, wid)
            await r().delete(_key(wid), f"aiws:events:{wid}")
            await r().zrem(ENDED, wid)
            log.info("workspace %s cleaned up", wid)
        except Exception:  # noqa: BLE001
            log.exception("cleanup of workspace %s failed; will retry", wid)
    # SonarQube projects and tokens of evaluations that are no longer running.
    if sonar.enabled() and _sonar_ready:
        try:
            running = [k.rsplit(":", 1)[1] async for k in r().scan_iter("aiws:eval:*")
                       if await r().hget(k, "status") in ("queued", "running")]
            removed = await asyncio.to_thread(sonar.sweep, running)
            if removed:
                log.info("removed %d leftover SonarQube projects", removed)
        except Exception:  # noqa: BLE001
            log.exception("SonarQube sweep failed")
    # Rows whose workspace vanished without a record. No attempt runs longer than 10 h plus grace.
    try:
        await asyncio.to_thread(docker_manager.purge_old_prompt_logs, s.retention_hours + 12)
    except Exception:  # noqa: BLE001
        log.exception("prompt log sweep failed")


async def _reaper() -> None:
    """Finishes workspaces well past their end time or idle, and removes leftovers with no record."""
    s = get_settings()
    while True:
        try:
            now = int(time.time())
            active = await r().smembers("aiws:active")
            for wid in active:
                d = await r().hgetall(_key(wid))
                if not d:
                    await _stop(wid, "no record")
                elif d.get("status") == "starting":
                    if now - int(d["created_at"]) > 600:
                        await _stop(wid, "did not start")
                elif d.get("status") != "running":
                    continue
                elif now >= int(d["expires_at"]) + s.grace_minutes * 60:
                    _spawn(_finish(wid, "time over"))
                elif not await asyncio.to_thread(docker_manager.running, wid):
                    # The container exited or was killed. Finish it now, saving the project from its
                    # volume; the idle check below cannot reach a stopped container and would call it idle.
                    _spawn(_finish(wid, "workspace stopped"))
                else:
                    beat = await _last_heartbeat(wid) or int(d["created_at"])
                    if now - max(beat, int(d["created_at"])) > s.idle_minutes * 60:
                        _spawn(_finish(wid, "idle"))
            for wid in await asyncio.to_thread(docker_manager.all_session_ids):
                if wid not in active:
                    await _stop(wid, "orphan")
            await _cleanup()
        except Exception:  # noqa: BLE001
            log.exception("reaper pass failed")
        await asyncio.sleep(60)


_sonar_ready = False


async def _setup_sonar() -> None:
    """Waits for SonarQube and makes sure the engine's admin password is set. Retries until it works."""
    global _sonar_ready
    if not sonar.enabled():
        log.warning("SonarQube is not configured (AIWS_SONAR_ADMIN_PASSWORD); the quality check is off")
        return
    while not _sonar_ready:
        try:
            await asyncio.to_thread(sonar.wait_until_up, 600)
            await asyncio.to_thread(sonar.ensure_admin)
            await asyncio.to_thread(sonar.ensure_profiles)
            _sonar_ready = True
            log.info("SonarQube ready")
        except Exception as e:  # noqa: BLE001
            log.warning("SonarQube not ready yet: %s", e)
            await asyncio.sleep(30)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    global _redis
    _redis = redis.from_url(get_settings().redis_url, decode_responses=True)
    await _recover_evaluations()
    _spawn(_setup_sonar())
    reaper = asyncio.create_task(_reaper())
    yield
    reaper.cancel()
    await _redis.aclose()


app = FastAPI(title="Aaptor AI workspace engine", lifespan=lifespan)


@app.get("/health")
@app.get(f"{PREFIX}/health")
async def health() -> Dict[str, str]:
    return {"status": "ok"}


# ----- workspaces (Aaptor service only) -----

class WorkspaceSpec(BaseModel):
    label: str = Field(default="", max_length=300)
    title: str = Field(default="", max_length=200)
    brief: str = Field(default="", max_length=50_000)
    ai_mode: str = "agent"
    budget_usd: float = Field(default=2.0, ge=0, le=50)
    requests_per_minute: int = Field(default=20, ge=1, le=600)
    minutes: int = Field(default=120, ge=1, le=600)
    # Toolchain image: general (JS/TS, Python), java, go, dotnet, rust, cpp, php, ruby, or any.
    language: str = "general"
    # command, http or io; with http/io (or language "any") TASK.md explains aaptor.yml.
    test_mode: str = "command"
    # Model behind the coding agent: claude (default) or qwen (Qwen3 Coder on Bedrock).
    agent: str = Field(default="claude", pattern="^(claude|qwen)$")


def agent_model_name(agent: str) -> str:
    """LiteLLM model name for an attempt's agent. Qwen only when the engine is set up for it."""
    s = get_settings()
    if agent != "qwen":
        return s.agent_model
    if not s.qwen_enabled:
        raise HTTPException(status_code=422, detail="Qwen is not set up on the AI workspace engine "
                                                    "(AIWS_QWEN_ENABLED is off)")
    return s.agent_model_qwen


@app.post(f"{PREFIX}/workspaces", dependencies=[Depends(require_engine_key)])
async def create_workspace(spec: str = Form(...), starter_zip: Optional[UploadFile] = File(default=None)) -> Dict[str, Any]:
    """Starts a workspace. Form fields: spec (JSON, see WorkspaceSpec) and an optional starter_zip."""
    try:
        w = WorkspaceSpec.model_validate_json(spec)
    except ValidationError as e:
        raise HTTPException(status_code=422, detail=e.errors()) from e
    if w.ai_mode not in AI_MODES:
        raise HTTPException(status_code=422, detail=f"ai_mode must be one of {', '.join(AI_MODES)}")
    if w.language not in LANGUAGES:
        raise HTTPException(status_code=422, detail=f"language must be one of {', '.join(LANGUAGES)}")
    if w.test_mode not in TEST_MODES:
        raise HTTPException(status_code=422, detail=f"test_mode must be one of {', '.join(TEST_MODES)}")
    if w.test_mode in ("http", "io") and not get_settings().http_io_tests:
        raise HTTPException(status_code=422, detail="HTTP API tests and input/output cases are not enabled")
    model_name = agent_model_name(w.agent) if w.ai_mode != "off" else ""
    zip_bytes = await starter_zip.read(starter.MAX_STARTER_BYTES + 1) if starter_zip else None
    try:
        brief = w.brief + detect.task_section(w.language, w.test_mode) if w.brief.strip() else w.brief
        tar = await asyncio.to_thread(starter.build_tar, w.title, brief, zip_bytes)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e

    s = get_settings()
    wid = secrets.token_hex(6)
    token = secrets.token_urlsafe(24)
    ws_token = secrets.token_urlsafe(24)
    now = int(time.time())
    record = {
        "label": w.label, "title": w.title, "ai_mode": w.ai_mode, "budget_usd": w.budget_usd,
        "requests_per_minute": w.requests_per_minute, "minutes": w.minutes, "language": w.language,
        "agent": w.agent if model_name else "", "agent_model": model_name,
        "status": "starting", "created_at": now, "expires_at": now + w.minutes * 60,
    }
    # Recorded before Docker starts anything, so the reaper never takes it for a leftover.
    await r().hset(_key(wid), mapping=record)
    await r().sadd("aiws:active", wid)
    try:
        # The key outlives the end time by the grace period, so a late finish can still read its log.
        key = (await litellm_client.create_key(wid, w.budget_usd, w.requests_per_minute, w.minutes + s.grace_minutes + 5,
                                               model_name)
               if w.ai_mode != "off" else "")
        await r().hset(_key(wid), "llm_key", key)
        env = {
            "AIWS_AI_MODE": w.ai_mode,
            "AIWS_LLM_BASE_URL": f"http://{s.litellm_container}:4000",
            "AIWS_LLM_KEY": key,
            "AIWS_LLM_MODEL": model_name or s.agent_model,
            "AIWS_API_URL": s.workspace_api_url,
            "AIWS_WORKSPACE_TOKEN": ws_token,
        }
        n = await asyncio.to_thread(docker_manager.start, wid, env, tar, w.language)
        if not await _wait_until_ready(wid):
            raise RuntimeError("code-server did not come up")
    except Exception as e:  # noqa: BLE001
        await _stop(wid, "failed to start")
        log.exception("could not start workspace %s", wid)
        raise HTTPException(status_code=503, detail="Could not start the workspace") from e

    ttl = (w.minutes + s.grace_minutes) * 60 + 600
    await r().hset(_key(wid), mapping={"token": token, "ws_token": ws_token, "status": "running", **n})
    await r().set(f"aiws:token:{token}", wid, ex=ttl)
    await r().set(f"aiws:wstoken:{ws_token}", wid, ex=ttl)
    log.info("workspace %s started (%s), AI %s, agent %s", wid, w.label, w.ai_mode, model_name or "none")
    return {
        "workspace_id": wid,
        "ide_url": f"{s.public_base_url.rstrip('/')}/ide/{token}/",
        "expires_at": record["expires_at"],
        "agent": record["agent"],
        "agent_model": model_name,
    }


@app.get(f"{PREFIX}/workspaces/{{workspace_id}}", dependencies=[Depends(require_engine_key)])
async def get_workspace(workspace_id: str) -> Dict[str, Any]:
    d = await _existing(workspace_id)
    out: Dict[str, Any] = {"workspace_id": workspace_id, **{k: v for k, v in d.items() if k not in PRIVATE_FIELDS}}
    out["seconds_left"] = max(0, int(d.get("expires_at", 0)) - int(time.time()))
    out["files"] = [f for f in FILES if (_files_dir(workspace_id) / f).exists()]
    if d.get("status") == "running" and d.get("ai_mode") != "off":
        out.update({k: v for k, v in (await litellm_client.spend(d.get("llm_key", ""))).items() if v is not None})
    return out


class FinishBody(BaseModel):
    reason: str = Field(default="finished", max_length=200)


@app.post(f"{PREFIX}/workspaces/{{workspace_id}}/finish", dependencies=[Depends(require_engine_key)])
async def finish_workspace(workspace_id: str, body: FinishBody) -> Dict[str, Any]:
    """Saves the workspace's files and stops it. Returns when the files are ready."""
    await _existing(workspace_id)
    await _finish(workspace_id, body.reason)
    return await get_workspace(workspace_id)


@app.post(f"{PREFIX}/workspaces/{{workspace_id}}/stop", dependencies=[Depends(require_engine_key)])
async def stop_workspace(workspace_id: str) -> Dict[str, str]:
    """Stops a workspace without saving anything. Its volume stays."""
    await _existing(workspace_id)
    await _stop(workspace_id, "stopped by Aaptor")
    return {"workspace_id": workspace_id, "status": "stopped"}


@app.get(f"{PREFIX}/workspaces/{{workspace_id}}/files/{{name}}", dependencies=[Depends(require_engine_key)])
async def workspace_file(workspace_id: str, name: str) -> FileResponse:
    path = _files_dir(workspace_id) / name
    if name not in FILES or not _ID.match(workspace_id) or not path.exists():
        raise HTTPException(status_code=404, detail="No such file")
    return FileResponse(path, filename=f"aiws-{workspace_id}-{name}")


# ----- evaluations (Aaptor service only) -----

def _eval_key(eval_id: str) -> str:
    return f"aiws:eval:{eval_id}"


def _eval_dir(eval_id: str) -> Path:
    return Path(get_settings().data_dir) / "evaluations" / eval_id


class EvaluationSpec(BaseModel):
    label: str = Field(default="", max_length=300)
    install_command: str = Field(default="", max_length=2000)
    build_command: str = Field(default="", max_length=2000)
    test_command: str = Field(default="", max_length=2000)
    # Where the test command writes its JUnit XML report, relative to the project.
    report_path: str = Field(default="", max_length=300, pattern=r"^[A-Za-z0-9_./-]*$")
    install_timeout: int = Field(default=600, ge=10, le=1800)
    build_timeout: int = Field(default=300, ge=10, le=1800)
    test_timeout: int = Field(default=300, ge=10, le=1800)
    # Semgrep and gitleaks on the code, npm audit and pip-audit on its dependencies.
    security_scan: bool = True
    security_timeout: int = Field(default=300, ge=30, le=1800)
    # SonarQube: maintainability and reliability issues, duplication, complexity.
    quality_check: bool = True
    quality_timeout: int = Field(default=600, ge=60, le=1800)
    # Same toolchain image as the candidate's workspace.
    language: str = "general"
    # command: run test_command. http: start the candidate's server (aaptor.yml start/port), then run
    # test_command with APP_URL set. io: feed the hidden io-cases to the candidate's program
    # (aaptor.yml run) with aiws-io-test.
    test_mode: str = Field(default="command", pattern="^(command|http|io|browser)$")
    # How long an http-mode server may take to start listening.
    startup_timeout: int = Field(default=90, ge=5, le=600)


async def _recover_evaluations() -> None:
    """A restart loses running evaluations: mark them failed and remove what they left in Docker."""
    async for key in r().scan_iter("aiws:eval:*"):
        if await r().hget(key, "status") in ("queued", "running"):
            await r().hset(key, mapping={"status": "failed", "error": "The engine restarted during the evaluation", "finished_at": int(time.time())})
            await r().zadd(EVALS_ENDED, {key.rsplit(":", 1)[1]: int(time.time())})
    for eid in await asyncio.to_thread(evaluator.leftover_ids):
        await asyncio.to_thread(evaluator.cleanup, eid)


async def _evaluate(eval_id: str, spec: Dict[str, Any], snapshot: bytes, hidden_tar: Optional[bytes]) -> None:
    global _eval_slots
    if _eval_slots is None:
        _eval_slots = asyncio.Semaphore(get_settings().max_parallel_evaluations)
    async with _eval_slots:
        await r().hset(_eval_key(eval_id), mapping={"status": "running", "started_at": int(time.time())})
        try:
            report = await asyncio.to_thread(evaluator.run, eval_id, spec, snapshot, hidden_tar)
            out = _eval_dir(eval_id)
            out.mkdir(parents=True, exist_ok=True)
            (out / "report.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
            await r().hset(_eval_key(eval_id), mapping={"status": "done", "finished_at": int(time.time())})
            log.info("evaluation %s done: %s", eval_id, report.get("score"))
        except Exception as e:  # noqa: BLE001
            log.exception("evaluation %s failed", eval_id)
            await r().hset(_eval_key(eval_id), mapping={"status": "failed", "error": str(e)[:500], "finished_at": int(time.time())})
        await r().zadd(EVALS_ENDED, {eval_id: int(time.time())})


@app.post(f"{PREFIX}/evaluations", dependencies=[Depends(require_engine_key)])
async def create_evaluation(
    spec: str = Form(...),
    snapshot: UploadFile = File(...),
    hidden_tests: Optional[UploadFile] = File(default=None),
) -> Dict[str, Any]:
    """Starts evaluating a submission. Form fields: spec (JSON, see EvaluationSpec), snapshot (the
    workspace.tar.gz a finish produced) and an optional hidden_tests zip. Returns at once; poll
    GET /evaluations/{id}."""
    try:
        e = EvaluationSpec.model_validate_json(spec)
    except ValidationError as err:
        raise HTTPException(status_code=422, detail=err.errors()) from err
    if not e.test_command.strip() and not e.security_scan and not e.quality_check:
        raise HTTPException(status_code=422, detail="Nothing to do: give a test command or turn on the security scan or quality check")
    if e.language not in LANGUAGES:
        raise HTTPException(status_code=422, detail=f"language must be one of {', '.join(LANGUAGES)}")
    if e.test_mode in ("http", "io") and not get_settings().http_io_tests:
        raise HTTPException(status_code=422, detail="HTTP API tests and input/output cases are not enabled")
    data = await snapshot.read(MAX_SNAPSHOT_BYTES + 1)
    if len(data) > MAX_SNAPSHOT_BYTES:
        raise HTTPException(status_code=413, detail="Snapshot is over 300 MB")
    hidden_tar = None
    if hidden_tests:
        try:
            hidden_tar = await asyncio.to_thread(starter.files_tar, await hidden_tests.read(starter.MAX_STARTER_BYTES + 1))
        except ValueError as err:
            raise HTTPException(status_code=422, detail=f"Hidden tests: {err}") from err
    eval_id = secrets.token_hex(6)
    await r().hset(_eval_key(eval_id), mapping={"status": "queued", "label": e.label, "created_at": int(time.time())})
    _spawn(_evaluate(eval_id, e.model_dump(), data, hidden_tar))
    return {"evaluation_id": eval_id, "status": "queued"}


@app.get(f"{PREFIX}/evaluations/{{eval_id}}", dependencies=[Depends(require_engine_key)])
async def get_evaluation(eval_id: str) -> Dict[str, Any]:
    d = await r().hgetall(_eval_key(eval_id)) if _ID.match(eval_id) else {}
    if not d:
        raise HTTPException(status_code=404, detail="No such evaluation")
    out: Dict[str, Any] = {"evaluation_id": eval_id, **d}
    path = _eval_dir(eval_id) / "report.json"
    if d.get("status") == "done" and path.exists():
        out["report"] = json.loads(path.read_text(encoding="utf-8"))
    return out


# ----- the Aaptor extension inside the workspace -----

class Events(BaseModel):
    events: List[Dict[str, Any]] = Field(max_length=500)


@app.get(f"{PREFIX}/ws/status")
async def ws_status(wid: str = Depends(workspace_from_token)) -> Dict[str, Any]:
    d = await r().hgetall(_key(wid))
    out: Dict[str, Any] = {
        "status": d.get("status"), "ai_mode": d.get("ai_mode"),
        "seconds_left": max(0, int(d.get("expires_at", 0)) - int(time.time())),
        "budget_usd": float(d.get("budget_usd", 0)), "spend_usd": 0.0,
    }
    if d.get("ai_mode") != "off":
        out.update({k: v for k, v in (await litellm_client.spend(d.get("llm_key", ""))).items() if v is not None})
    return out


@app.post(f"{PREFIX}/ws/events")
async def ws_events(body: Events, wid: str = Depends(workspace_from_token)) -> Dict[str, int]:
    now = int(time.time())
    rows = [json.dumps({**e, "received_at": now})[:4000] for e in body.events]
    if rows:
        await r().rpush(f"aiws:events:{wid}", *rows)
        await r().ltrim(f"aiws:events:{wid}", -MAX_EVENTS, -1)
    return {"stored": len(rows)}


# ----- IDE gateway -----

@app.get("/internal/route")
async def route(request: Request, response: Response) -> Response:
    """nginx auth_request: 200 with the container to proxy to, or 401."""
    m = _TOKEN_IN_PATH.match(request.headers.get("x-original-uri", ""))
    wid = await r().get(f"aiws:token:{m.group(1)}") if m else None
    if not wid:
        return Response(status_code=401)
    container, ip, status = await r().hmget(_key(wid), ["container", "ip", "status"])
    if status != "running" or not container:
        return Response(status_code=401)
    # The IP when known (no DNS lookup in the gateway), else the container name.
    response.headers["X-Aiws-Target"] = ip or container
    response.status_code = 200
    return response
