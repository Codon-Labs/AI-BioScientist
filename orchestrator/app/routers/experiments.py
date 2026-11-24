"""The experiments API -- the Claude Code-facing entry point that replaced the
Mattermost outgoing webhook (docs/23-claude-code-obsidian.md).

Claude Code drives it through the MCP server in claude_code/ (or plain curl):

    POST /experiments                      start an investigation
    POST /experiments/{id}/messages        ask the agent something (202; runs in the background)
    GET  /tasks/{id}                       progress: status, the stated plan, the finished report
    POST /experiments/{id}/files           add data files for the agent's tools
    POST /experiments/{id}/conclude        two-step synthesis over the papers read
    POST /experiments/{id}/close           close it
    POST /experiments/{id}/sync            rewrite its Obsidian notes
    GET  /vault/search?q=...               search the vault
    GET  /vault/note?path=...              read one note
    GET  /kg/entity?ref=gene:EGFR          one knowledge-graph entity: its note and its neighbours
    GET  /kg/graph                         the whole graph (nodes + edges) as JSON
"""
import hmac
import json
import logging
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, File, Header, HTTPException, Query, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import experiment_service as svc
from app.config import settings
from app.db import get_db
from app.experiment_events import read_events
from app.llm_backend import LLMBackendError
from app.models import Experiment, Response, Task
from app.obsidian import VaultPathError, entity_path

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 512 * 1024 * 1024


async def require_token(authorization: str | None = Header(default=None)) -> None:
    if not settings.api_token:
        return
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if not hmac.compare_digest(supplied, settings.api_token):
        raise HTTPException(status_code=401, detail="missing or invalid bearer token")


router = APIRouter(dependencies=[Depends(require_token)])


class NewExperiment(BaseModel):
    name: str | None = Field(default=None, max_length=200)
    question: str | None = Field(default=None, max_length=4000)


class NewMessage(BaseModel):
    text: str = Field(min_length=1, max_length=20000)
    client_ref: str | None = Field(default=None, max_length=200)


def _uuid(value: str, what: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=404, detail=f"{what} not found") from None


async def _experiment(db: AsyncSession, experiment_id: str) -> Experiment:
    exp = await db.get(Experiment, _uuid(experiment_id, "experiment"))
    if exp is None:
        raise HTTPException(status_code=404, detail="experiment not found")
    return exp


def _summary(e: Experiment, turns: int | None = None) -> dict:
    out = {
        "id": str(e.id), "name": e.name, "question": e.question, "slug": e.slug, "status": e.status,
        "folder": e.folder_path, "vault_note": f"Experiments/{e.slug}/_Experiment" if e.slug else None,
        "created_at": e.created_at.isoformat() if e.created_at else None,
    }
    if turns is not None:
        out["turns"] = turns
    return out


@router.post("/experiments", status_code=201)
async def create_experiment(body: NewExperiment, db: AsyncSession = Depends(get_db)):
    if not (body.name or body.question):
        raise HTTPException(status_code=422, detail="give the experiment a name or a question")
    try:
        exp = await svc.create_experiment(db, name=body.name, question=body.question)
    except svc.NoActiveAgent as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    return _summary(exp, 0)


@router.get("/experiments")
async def list_experiments(status: str | None = Query(default=None), db: AsyncSession = Depends(get_db)):
    q = select(Experiment).order_by(Experiment.created_at.desc())
    if status:
        q = q.where(Experiment.status == status)
    exps = (await db.execute(q)).scalars().all()
    counts = dict((await db.execute(
        select(Task.experiment_id, func.count(Task.id)).where(Task.stage == "main").group_by(Task.experiment_id)
    )).all())
    return [_summary(e, counts.get(e.id, 0)) for e in exps]


@router.get("/experiments/{experiment_id}")
async def get_experiment(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _experiment(db, experiment_id)
    tasks = (await db.execute(
        select(Task).where(Task.experiment_id == exp.id, Task.stage == "main").order_by(Task.created_at)
    )).scalars().all()
    out = _summary(exp, len(tasks))
    out["tasks"] = [{"id": str(t.id), "status": t.status, "request": (t.raw_request or "")[:200]} for t in tasks]
    return out


@router.post("/experiments/{experiment_id}/messages", status_code=202)
async def send_message(experiment_id: str, body: NewMessage, background: BackgroundTasks,
                       db: AsyncSession = Depends(get_db)):
    exp = await _experiment(db, experiment_id)
    if exp.status != "active":
        raise HTTPException(status_code=409, detail="experiment is closed")
    task = await svc.start_turn(db, exp, body.text, body.client_ref)
    background.add_task(svc.run_turn, task.id, exp.id, body.text)
    return {"task_id": str(task.id), "experiment_id": str(exp.id), "status": "running"}


@router.get("/tasks/{task_id}")
async def get_task(task_id: str, db: AsyncSession = Depends(get_db)):
    task = await db.get(Task, _uuid(task_id, "task"))
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    exp = await db.get(Experiment, task.experiment_id) if task.experiment_id else None
    events = read_events(exp.folder_path, task.id) if exp else []
    plan = next((e["text"] for e in reversed(events) if e["type"] == "plan"), None)
    out = {
        "id": str(task.id), "status": task.status, "experiment_id": str(task.experiment_id) if task.experiment_id else None,
        "stage": next((e["text"] for e in reversed(events) if e["type"] == "stage"), None),
        "plan": plan, "events": events[-20:],
    }
    resp = (await db.execute(
        select(Response).where(Response.task_id == task.id).order_by(Response.created_at.desc()).limit(1)
    )).scalars().first()
    if resp is not None:
        out["response"] = {
            "body": resp.body, "provenance": resp.provenance_type,
            "requires_expert_review": resp.requires_expert_review, "vault_note": resp.vault_note,
            "report_url": f"{settings.orchestrator_public_url}/reports/{resp.id}",
        }
    return out


@router.post("/experiments/{experiment_id}/files")
async def add_files(experiment_id: str, files: list[UploadFile] = File(...), db: AsyncSession = Depends(get_db)):
    exp = await _experiment(db, experiment_id)
    payload = []
    for f in files:
        data = await f.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"{f.filename} is larger than {MAX_UPLOAD_BYTES // 2**20} MB")
        payload.append((f.filename or "upload", data))
    return await svc.add_files(db, exp, payload)


@router.post("/experiments/{experiment_id}/conclude", status_code=200)
async def conclude(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _experiment(db, experiment_id)
    try:
        conclusion = await svc.conclude(exp.id)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    except LLMBackendError as exc:
        raise HTTPException(status_code=502, detail=f"synthesis failed: {exc}") from None
    return {"conclusion": conclusion, "vault_note": f"Experiments/{exp.slug}/Conclusion"}


@router.post("/experiments/{experiment_id}/close")
async def close_experiment(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _experiment(db, experiment_id)
    return _summary(await svc.close_experiment(db, exp))


@router.post("/experiments/{experiment_id}/sync")
async def sync_experiment(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _experiment(db, experiment_id)
    if svc.get_vault() is None:
        raise HTTPException(status_code=409, detail="VAULT_PATH is empty -- vault writes are disabled")
    result = await svc.sync_vault(exp.id)
    if result is None:
        raise HTTPException(status_code=500, detail="vault sync failed; see the orchestrator log")
    return {"experiment": result.experiment_slug, "notes": len(result.notes_written), "entities": result.entities,
            "turns": result.turns}


def _vault_or_409():
    vault = svc.get_vault()
    if vault is None:
        raise HTTPException(status_code=409, detail="VAULT_PATH is empty -- vault is disabled")
    return vault


@router.get("/vault/search")
async def vault_search(q: str = Query(min_length=1), limit: int = Query(default=20, ge=1, le=100)):
    return _vault_or_409().search(q, limit)


@router.get("/vault/note")
async def vault_note(path: str = Query(min_length=1)):
    try:
        text = _vault_or_409().read_note(path)
    except VaultPathError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if text is None:
        raise HTTPException(status_code=404, detail="note not found")
    return {"path": path, "markdown": text}


def _graph(vault) -> dict:
    p = vault.root / "KG" / "graph.json"
    if not p.is_file():
        return {"nodes": [], "edges": []}
    return json.loads(p.read_text(encoding="utf-8"))


@router.get("/kg/graph")
async def kg_graph(kind: str | None = Query(default=None, description="only entities of this kind, e.g. gene")):
    graph = _graph(_vault_or_409())
    if kind:
        keep = {n["id"] for n in graph["nodes"] if n["type"] == kind}
        graph = {
            "nodes": [n for n in graph["nodes"] if n["id"] in keep],
            "edges": [e for e in graph["edges"] if e["source"] in keep and e["target"] in keep],
        }
    return graph


@router.get("/kg/entity")
async def kg_entity(ref: str = Query(min_length=1, description="entity ref, e.g. gene:EGFR")):
    vault = _vault_or_409()
    path = entity_path(ref)
    text = vault.read_note(path)
    if text is None:
        raise HTTPException(status_code=404, detail=f"no knowledge-graph entity {ref!r}")
    node_id = f"entity:{ref}"
    graph = _graph(vault)
    labels = {n["id"]: n for n in graph["nodes"]}
    neighbours = []
    for e in graph["edges"]:
        if e["type"] != "co_occurs":
            continue
        other = e["target"] if e["source"] == node_id else e["source"] if e["target"] == node_id else None
        if other:
            neighbours.append({"ref": other.removeprefix("entity:"), "weight": e.get("weight", 1),
                               "path": (labels.get(other) or {}).get("path")})
    neighbours.sort(key=lambda n: (-n["weight"], n["ref"]))
    return {"ref": ref, "path": path, "markdown": text, "neighbours": neighbours}
