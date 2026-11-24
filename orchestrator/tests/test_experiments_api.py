"""The experiments API (app/routers/experiments.py) end to end against a live
Postgres, with the LLM-driven turn stubbed out (no model calls). Skips cleanly
when Postgres is unreachable, like this suite's other DB tests."""
import uuid
from datetime import datetime, timezone

import httpx
import pytest
from sqlalchemy import delete, select

from app import experiment_service as svc
from app.config import settings
from app.db import async_session
from app.experiment_events import append_event
from app.main import app
from app.models import Agent, Attachment, Experiment, Org, Response, Task


@pytest.fixture
async def env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "experiments_dir", str(tmp_path / "experiments"))
    monkeypatch.setattr(settings, "vault_path", str(tmp_path / "vault"))
    monkeypatch.setattr(settings, "api_token", "")
    made_org = None
    try:
        async with async_session() as db:
            if (await db.execute(select(Agent).where(Agent.active.is_(True)).limit(1))).scalar_one_or_none() is None:
                org = Org(name="api-test", slug=f"api-test-{uuid.uuid4()}")
                db.add(org)
                await db.flush()
                db.add(Agent(org_id=org.id, name="api-test-agent", cluster="master", active=True))
                await db.commit()
                made_org = org.id
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Orchestrator Postgres not reachable: {exc}")

    created: list[str] = []
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        client.created = created  # type: ignore[attr-defined]
        yield client

    async with async_session() as db:
        for eid in created:
            task_ids = (await db.execute(select(Task.id).where(Task.experiment_id == uuid.UUID(eid)))).scalars().all()
            await db.execute(delete(Attachment).where(Attachment.experiment_id == uuid.UUID(eid)))
            if task_ids:
                await db.execute(delete(Response).where(Response.task_id.in_(task_ids)))
                await db.execute(delete(Task).where(Task.id.in_(task_ids)))
            await db.execute(delete(Experiment).where(Experiment.id == uuid.UUID(eid)))
        if made_org:
            await db.execute(delete(Agent).where(Agent.org_id == made_org))
            await db.execute(delete(Org).where(Org.id == made_org))
        await db.commit()


async def _new(client, **body):
    r = await client.post("/experiments", json=body or {"name": "EGFR landscape", "question": "Is EGFR druggable?"})
    assert r.status_code == 201, r.text
    client.created.append(r.json()["id"])
    return r.json()


async def test_create_list_get_and_vault_note(env):
    exp = await _new(env)
    assert exp["status"] == "active" and exp["vault_note"].endswith("/_Experiment")
    # creating an experiment already put its index note in the vault
    note = await env.get("/vault/note", params={"path": exp["vault_note"]})
    assert note.status_code == 200 and "EGFR landscape" in note.json()["markdown"]

    listed = (await env.get("/experiments")).json()
    assert exp["id"] in {e["id"] for e in listed}
    got = (await env.get(f"/experiments/{exp['id']}")).json()
    assert got["turns"] == 0 and got["tasks"] == []


async def test_create_requires_a_name_or_question(env):
    r = await env.post("/experiments", json={})
    assert r.status_code == 422


async def test_message_runs_in_background_and_task_reports_plan_and_report(env, monkeypatch):
    async def fake_run_turn(task_id, experiment_id, user_message):
        async with async_session() as db:
            task = await db.get(Task, task_id)
            exp = await db.get(Experiment, experiment_id)
            append_event(exp.folder_path, "plan", task_id, "1. search PubMed\n2. summarise")
            db.add(Response(task_id=task_id, body="EGFR is druggable.", provenance_type="synthesis"))
            task.status = "completed"
            task.completed_at = datetime.now(timezone.utc)
            await db.commit()
        await svc.sync_vault(experiment_id)

    monkeypatch.setattr(svc, "run_turn", fake_run_turn)
    exp = await _new(env)
    r = await env.post(f"/experiments/{exp['id']}/messages", json={"text": "What do we know about EGFR?"})
    assert r.status_code == 202 and r.json()["status"] == "running"
    task_id = r.json()["task_id"]

    t = (await env.get(f"/tasks/{task_id}")).json()  # ASGITransport runs background tasks before returning
    assert t["status"] == "completed"
    assert t["plan"].startswith("1. search PubMed")
    assert t["response"]["body"] == "EGFR is druggable." and t["response"]["provenance"] == "synthesis"
    assert t["response"]["vault_note"].startswith(f"Experiments/{exp['vault_note'].split('/')[1]}/Turns/001-")

    turn_note = await env.get("/vault/note", params={"path": t["response"]["vault_note"]})
    assert "search PubMed" in turn_note.json()["markdown"] and "EGFR is druggable." in turn_note.json()["markdown"]


async def test_closed_experiment_rejects_messages(env):
    exp = await _new(env)
    assert (await env.post(f"/experiments/{exp['id']}/close")).json()["status"] == "closed"
    r = await env.post(f"/experiments/{exp['id']}/messages", json={"text": "hello"})
    assert r.status_code == 409


async def test_unknown_ids_are_404(env):
    for url in (f"/experiments/{uuid.uuid4()}", "/experiments/not-a-uuid", f"/tasks/{uuid.uuid4()}"):
        assert (await env.get(url)).status_code == 404


async def test_file_upload_is_stored_classified_and_cannot_escape(env, tmp_path):
    exp = await _new(env)
    files = [("files", ("../../evil.csv", b"gene,count\nEGFR,5\n", "text/csv")),
             ("files", ("notes.txt", b"hello world", "text/plain"))]
    r = await env.post(f"/experiments/{exp['id']}/files", files=files)
    assert r.status_code == 200, r.text
    stored = r.json()
    assert {s["filename"] for s in stored} == {"evil.csv", "notes.txt"}          # basename only
    assert all(str(tmp_path / "experiments") in s["path"] for s in stored)
    assert not (tmp_path / "evil.csv").exists()
    async with async_session() as db:
        rows = (await db.execute(select(Attachment).where(Attachment.experiment_id == uuid.UUID(exp["id"])))).scalars().all()
        assert {a.source_type for a in rows} == {"file"}


async def test_vault_note_blocks_path_traversal(env):
    r = await env.get("/vault/note", params={"path": "../../etc/passwd"})
    assert r.status_code == 400
    assert (await env.get("/vault/note", params={"path": "Nope/Missing"})).status_code == 404


async def test_vault_search_finds_experiment_notes(env):
    exp = await _new(env, name="Zebrafish regeneration", question="unique-marker-xyzzy")
    hits = (await env.get("/vault/search", params={"q": "unique-marker-xyzzy"})).json()
    assert any(exp["vault_note"] == h["path"] for h in hits)


async def test_bearer_token_is_enforced_when_configured(env, monkeypatch):
    monkeypatch.setattr(settings, "api_token", "s3cret")
    assert (await env.get("/experiments")).status_code == 401
    assert (await env.get("/experiments", headers={"Authorization": "Bearer wrong"})).status_code == 401
    ok = await env.get("/experiments", headers={"Authorization": "Bearer s3cret"})
    assert ok.status_code == 200
    assert (await env.get("/health")).status_code == 200   # health stays open


async def test_conclude_with_no_papers_is_a_clear_409(env):
    exp = await _new(env)
    r = await env.post(f"/experiments/{exp['id']}/conclude")
    assert r.status_code == 409 and "nothing to conclude" in r.json()["detail"]


async def test_vault_disabled_returns_409_not_a_crash(env, monkeypatch):
    monkeypatch.setattr(settings, "vault_path", "")
    assert (await env.get("/vault/search", params={"q": "x"})).status_code == 409
    exp = await _new(env, name="No vault", question="q")      # experiments still work without a vault
    assert exp["status"] == "active"
