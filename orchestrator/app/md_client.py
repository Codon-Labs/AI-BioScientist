"""Client for the MD job service that runs on the LOQ (md_service/): GPU molecular dynamics.

The agent's `md_*` tools and the `/md/*` API routes both go through here. The service is the only
engine -- no CPU fallback on this side; if it is down or the GPU is busy the caller is told.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import httpx

from app.config import settings

PDB_ID = re.compile(r"^[0-9][A-Za-z0-9]{3}$")
DOWNLOADABLE = ("protein.pdb", "summary.json", "rmsd.csv", "rmsf.csv", "progress.csv", "system_solvated.pdb", "trajectory.dcd")


class MDServiceError(RuntimeError):
    pass


def _headers() -> dict:
    return {"Authorization": f"Bearer {settings.md_service_token}"} if settings.md_service_token else {}


async def _request(method: str, path: str, *, timeout: float = 60.0, **kwargs) -> httpx.Response:
    if not settings.md_service_token:
        raise MDServiceError("MD_SERVICE_TOKEN is not set for the orchestrator, so it cannot talk to the MD service")
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.request(method, f"{settings.md_service_url.rstrip('/')}{path}", headers=_headers(), **kwargs)
    except httpx.HTTPError as exc:
        raise MDServiceError(f"MD service unreachable at {settings.md_service_url} ({type(exc).__name__}): is the LOQ on, "
                             "and is `openbiolab-md.service` running there?") from None
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        raise MDServiceError(f"MD service {method} {path} -> HTTP {resp.status_code}: {detail}")
    return resp


async def fetch_pdb(pdb_id: str) -> bytes:
    """A structure from the RCSB Protein Data Bank (public)."""
    pdb_id = pdb_id.strip()
    if not PDB_ID.fullmatch(pdb_id):
        raise ValueError(f"{pdb_id!r} is not a PDB id (4 characters, e.g. 1UBQ)")
    async with httpx.AsyncClient(timeout=60.0, follow_redirects=True) as client:
        try:
            resp = await client.get(f"https://files.rcsb.org/download/{pdb_id.upper()}.pdb")
        except httpx.HTTPError as exc:
            raise MDServiceError(f"could not download {pdb_id} from RCSB ({type(exc).__name__})") from None
    if resp.status_code == 404:
        raise MDServiceError(f"RCSB has no PDB-format file for {pdb_id.upper()}")
    if resp.status_code != 200:
        raise MDServiceError(f"RCSB returned HTTP {resp.status_code} for {pdb_id.upper()}")
    return resp.content


async def submit(pdb: bytes, params: dict, label: str = "") -> dict:
    resp = await _request("POST", "/jobs", files={"pdb": ("input.pdb", pdb)}, data={"params": json.dumps(params), "label": label})
    return resp.json()


async def get(job_id: str) -> dict:
    return (await _request("GET", f"/jobs/{job_id}")).json()


async def list_jobs() -> list[dict]:
    return (await _request("GET", "/jobs")).json()


async def log(job_id: str, lines: int = 40) -> str:
    return (await _request("GET", f"/jobs/{job_id}/log", params={"lines": lines})).text


async def cancel(job_id: str) -> dict:
    return (await _request("POST", f"/jobs/{job_id}/cancel")).json()


async def download(job_id: str, name: str, dest_dir: Path) -> Path:
    if name not in DOWNLOADABLE:
        raise ValueError(f"{name!r} is not a downloadable result (choose from {', '.join(DOWNLOADABLE)})")
    resp = await _request("GET", f"/jobs/{job_id}/files/{name}", timeout=600.0)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out = dest_dir / name
    out.write_bytes(resp.content)
    return out


async def health() -> dict:
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            return (await client.get(f"{settings.md_service_url.rstrip('/')}/health")).json()
    except (httpx.HTTPError, ValueError) as exc:
        raise MDServiceError(f"MD service unreachable at {settings.md_service_url} ({type(exc).__name__})") from None
