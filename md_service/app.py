"""MD job service: runs on the LOQ, bound to its tailnet address, behind a bearer token.

    POST   /jobs                 multipart: pdb (file) + params (JSON string) [+ label] -> 202 {id, ...}
    GET    /jobs                 every job, newest first
    GET    /jobs/{id}            status, stage, progress (step, fraction, ns/day), summary when done
    GET    /jobs/{id}/log        tail of the run log
    GET    /jobs/{id}/files/{n}  download a result file (trajectory.dcd, protein.pdb, rmsd.csv, ...)
    POST   /jobs/{id}/cancel
    DELETE /jobs/{id}            remove a finished job's folder
    GET    /health               GPU, OpenMM platforms, queue length (no auth)

Run:  MD_SERVICE_TOKEN=... MD_JOBS_DIR=~/md-jobs uvicorn app:app --host 100.73.241.74 --port 8765
The service refuses to start without a token.
"""
import hmac
import json
import os
import shutil
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import ValidationError

from jobs import JobError, JobManager, JobNotFound
from params import SimulationParams

TOKEN = os.environ.get("MD_SERVICE_TOKEN", "")
MAX_PDB_BYTES = 50 * 1024 * 1024
manager: JobManager | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global manager
    if not TOKEN:
        raise RuntimeError("MD_SERVICE_TOKEN must be set: this service runs GPU jobs for whoever can reach it")
    manager = JobManager(
        Path(os.environ.get("MD_JOBS_DIR", "~/md-jobs")).expanduser(), python=os.environ.get("MD_PYTHON"),
        **({"runner": Path(os.environ["MD_RUNNER"])} if os.environ.get("MD_RUNNER") else {}),  # tests swap in a fake runner
    )
    await manager.start()
    yield
    await manager.stop()


app = FastAPI(title="OpenBioLab MD service", lifespan=lifespan)


async def require_token(authorization: str | None = Header(default=None)) -> None:
    if not hmac.compare_digest((authorization or "").removeprefix("Bearer ").strip(), TOKEN):
        raise HTTPException(status_code=401, detail="missing or invalid bearer token")


def _not_found(exc: JobNotFound):
    raise HTTPException(status_code=404, detail=f"not found: {exc}") from None


@app.get("/health")
async def health():
    gpu = None
    if shutil.which("nvidia-smi"):
        try:
            out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.used,memory.total,utilization.gpu", "--format=csv,noheader"],
                                 capture_output=True, text=True, timeout=10).stdout.strip()
            gpu = out or None
        except (subprocess.SubprocessError, OSError):
            pass
    jobs = manager.list() if manager else []
    return {"status": "ok", "gpu": gpu, "queued": sum(j["status"] == "queued" for j in jobs),
            "running": sum(j["status"] == "running" for j in jobs)}


@app.post("/jobs", status_code=202, dependencies=[Depends(require_token)])
async def submit(pdb: UploadFile = File(...), params: str = Form("{}"), label: str = Form("")):
    data = await pdb.read(MAX_PDB_BYTES + 1)
    if len(data) > MAX_PDB_BYTES:
        raise HTTPException(status_code=413, detail="PDB file larger than 50 MB")
    try:
        parsed = SimulationParams(**json.loads(params or "{}"))
    except (ValueError, ValidationError) as exc:
        raise HTTPException(status_code=422, detail=f"invalid params: {exc}") from None
    try:
        return manager.submit(data, parsed, label)
    except JobError as exc:
        raise HTTPException(status_code=409 if "queue is full" in str(exc) else 422, detail=str(exc)) from None


@app.get("/jobs", dependencies=[Depends(require_token)])
async def list_jobs():
    return manager.list()


@app.get("/jobs/{job_id}", dependencies=[Depends(require_token)])
async def get_job(job_id: str):
    try:
        return manager.describe(job_id)
    except JobNotFound as exc:
        _not_found(exc)


@app.get("/jobs/{job_id}/log", dependencies=[Depends(require_token)], response_class=PlainTextResponse)
async def get_log(job_id: str, lines: int = 60):
    try:
        return manager.log_tail(job_id, max(1, min(lines, 500)))
    except JobNotFound as exc:
        _not_found(exc)


@app.get("/jobs/{job_id}/files/{name}", dependencies=[Depends(require_token)])
async def get_file(job_id: str, name: str):
    try:
        return FileResponse(manager.file_path(job_id, name), filename=name)
    except JobNotFound as exc:
        _not_found(exc)


@app.post("/jobs/{job_id}/cancel", dependencies=[Depends(require_token)])
async def cancel(job_id: str):
    try:
        return manager.cancel(job_id)
    except JobNotFound as exc:
        _not_found(exc)


@app.delete("/jobs/{job_id}", dependencies=[Depends(require_token)])
async def delete(job_id: str):
    try:
        manager.delete(job_id)
    except JobNotFound as exc:
        _not_found(exc)
    except JobError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    return {"deleted": job_id}
