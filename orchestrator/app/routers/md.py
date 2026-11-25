"""Molecular dynamics through the orchestrator (docs/24-md-on-loq.md): Claude Code's `md_*` MCP tools call
these routes; they relay to the MD job service on the LOQ (app/md_client.py). The service token stays
here -- Claude Code never sees it."""
from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from pydantic import ValidationError

from app import md_client
from app.routers.experiments import require_token

router = APIRouter(prefix="/md", dependencies=[Depends(require_token)])


def _bad_gateway(exc: md_client.MDServiceError):
    raise HTTPException(status_code=502, detail=str(exc)) from None


@router.get("/health")
async def md_health():
    try:
        return await md_client.health()
    except md_client.MDServiceError as exc:
        _bad_gateway(exc)


@router.post("/jobs", status_code=202)
async def md_submit(
    pdb: UploadFile | None = File(default=None), pdb_id: str = Form(""), simulation_ns: float = Form(1.0),
    temperature_k: float = Form(300.0), ph: float = Form(7.0), padding_nm: float = Form(1.0),
    ionic_strength_m: float = Form(0.15), label: str = Form(""),
):
    if bool(pdb) == bool(pdb_id.strip()):
        raise HTTPException(status_code=422, detail="give exactly one of: a pdb file, or pdb_id")
    if not 0 < simulation_ns <= 100:
        raise HTTPException(status_code=422, detail="simulation_ns must be between 0 and 100")
    try:
        data = (await pdb.read(50 * 1024 * 1024 + 1)) if pdb else await md_client.fetch_pdb(pdb_id)
        params = {"steps": int(simulation_ns * 1e6 / 2.0), "dt_fs": 2.0, "temperature_k": temperature_k, "ph": ph,
                  "padding_nm": padding_nm, "ionic_strength_m": ionic_strength_m}
        return await md_client.submit(data, params, label=label or (pdb.filename if pdb else f"PDB {pdb_id.upper()}"))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    except md_client.MDServiceError as exc:
        _bad_gateway(exc)


@router.get("/jobs")
async def md_jobs():
    try:
        return await md_client.list_jobs()
    except md_client.MDServiceError as exc:
        _bad_gateway(exc)


@router.get("/jobs/{job_id}")
async def md_job(job_id: str):
    try:
        job = await md_client.get(job_id)
        if job["status"] == "failed":
            job["log_tail"] = await md_client.log(job_id, 15)
        return job
    except md_client.MDServiceError as exc:
        if "HTTP 404" in str(exc):
            raise HTTPException(status_code=404, detail="job not found") from None
        _bad_gateway(exc)


@router.post("/jobs/{job_id}/cancel")
async def md_cancel(job_id: str):
    try:
        return await md_client.cancel(job_id)
    except md_client.MDServiceError as exc:
        if "HTTP 404" in str(exc):
            raise HTTPException(status_code=404, detail="job not found") from None
        _bad_gateway(exc)
