import asyncio
import json

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import pipeline
from .config import ALLOW_APPLY, BASE_DIR, CLAUDE_MODEL, aws_creds_detected
from .pipeline import RUNS, Run
from .repo import valid_repo_url
from .schemas import CreateRunRequest, SpecConfirmation
from .terraform import terraform_available

app = FastAPI(title="Agentic DevOps — repo to AWS")


def _get_run(run_id: str) -> Run:
    run = RUNS.get(run_id)
    if run is None:
        raise HTTPException(404, "run not found")
    return run


@app.get("/api/health")
async def health():
    return {"ok": True}


@app.get("/api/config")
async def config():
    return {
        "model": CLAUDE_MODEL,
        "allow_apply": ALLOW_APPLY,
        "terraform_installed": terraform_available(),
        "aws_creds_detected": aws_creds_detected(),
    }


@app.post("/api/runs")
async def create_run(body: CreateRunRequest):
    if not valid_repo_url(body.repo_url):
        raise HTTPException(422, "repo_url must look like https://github.com/owner/repo")
    run = pipeline.create_run(body.repo_url, body.options)
    run.task = asyncio.create_task(pipeline.start(run))
    return {"run_id": run.id}


@app.get("/api/runs/{run_id}")
async def get_run(run_id: str):
    return _get_run(run_id).snapshot()


@app.get("/api/runs/{run_id}/events")
async def run_events(run_id: str):
    run = _get_run(run_id)

    async def stream():
        history, queue = run.bus.subscribe()
        try:
            for event in history:
                yield f"data: {json.dumps(event)}\n\n"
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps(event)}\n\n"
                except asyncio.TimeoutError:
                    yield ": ping\n\n"
        finally:
            run.bus.unsubscribe(queue)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/runs/{run_id}/spec")
async def confirm_spec(run_id: str, body: SpecConfirmation):
    run = _get_run(run_id)
    if run.status != "awaiting_spec":
        raise HTTPException(409, f"run is '{run.status}', expected 'awaiting_spec'")
    # Transition synchronously so a concurrent duplicate request 409s instead
    # of spawning a second pipeline against the same working directory.
    run.status = "building"
    run.task = asyncio.create_task(pipeline.continue_with_spec(run, body))
    return {"ok": True}


@app.post("/api/runs/{run_id}/plan/approve")
async def approve_plan(run_id: str):
    run = _get_run(run_id)
    if run.status != "awaiting_plan":
        raise HTTPException(409, f"run is '{run.status}', expected 'awaiting_plan'")
    run.status = "finalizing"
    run.task = asyncio.create_task(pipeline.finish(run))
    return {"ok": True}


@app.post("/api/runs/{run_id}/destroy")
async def destroy(run_id: str):
    run = _get_run(run_id)
    # applied covers a clean deploy; apply_attempted covers a failed apply that
    # may have left partial resources behind. Status gate stops a destroy from
    # racing a still-running finish() or a second destroy.
    if run.status not in ("live", "failed") or not (run.applied or run.apply_attempted):
        raise HTTPException(409, "nothing destroyable for this run right now")
    run.status = "destroying"
    run.task = asyncio.create_task(pipeline.destroy(run))
    return {"ok": True}


@app.get("/api/runs/{run_id}/terraform")
async def get_terraform(run_id: str):
    run = _get_run(run_id)
    if not run.terraform_code:
        raise HTTPException(404, "terraform not generated yet")
    return PlainTextResponse(run.terraform_code, media_type="text/plain")


@app.get("/")
async def index():
    return FileResponse(BASE_DIR / "static" / "index.html")


app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")
