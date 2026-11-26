"""app/kg_export.py against a live Postgres (skips cleanly when unavailable, like
this suite's other DB tests): two experiments that share an entity must end up as
one entity note aggregating both, with co-occurrence links, paper notes, plans
from the event log, and user text preserved across re-syncs."""
import json
import uuid

import pytest
from sqlalchemy import delete, select

from app import kg_export
from app import obsidian as ob
from app.db import async_session
from app.experiment_events import append_event
from app.models import (
    Agent, Experiment, GroundingLink, MemoryFact, Org, Response, Task, ToolCall, ToolSource,
)


@pytest.fixture
async def world(tmp_path):
    """Org + agent + tool source; yields ids and cleans up everything it created."""
    created = {"org": None, "agent": None, "tool": None, "experiments": []}
    try:
        async with async_session() as db:
            org = Org(name="kg-test", slug=f"kg-test-{uuid.uuid4()}")
            db.add(org)
            await db.flush()
            agent = Agent(org_id=org.id, name="kg-test-agent", cluster="master", active=True)
            tool = ToolSource(
                name=f"kg-test-tool-{uuid.uuid4()}", category="literature", access_model="open",
                requires_credential=False, mcp_server_ref="x", requires_expert_review=False,
            )
            db.add_all([agent, tool])
            await db.commit()
            created.update(org=org.id, agent=agent.id, tool=tool.id)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Orchestrator Postgres not reachable: {exc}")

    yield created, tmp_path

    async with async_session() as db:
        for eid in created["experiments"]:
            await db.execute(delete(MemoryFact).where(MemoryFact.experiment_id == eid))
            task_ids = (await db.execute(select(Task.id).where(Task.experiment_id == eid))).scalars().all()
            resp_ids = (await db.execute(select(Response.id).where(Response.task_id.in_(task_ids)))).scalars().all() if task_ids else []
            if resp_ids:
                await db.execute(delete(GroundingLink).where(GroundingLink.response_id.in_(resp_ids)))
            if task_ids:
                await db.execute(delete(ToolCall).where(ToolCall.task_id.in_(task_ids)))
                await db.execute(delete(Response).where(Response.task_id.in_(task_ids)))
                await db.execute(delete(Task).where(Task.parent_task_id.in_(task_ids)))
                await db.execute(delete(Task).where(Task.id.in_(task_ids)))
            await db.execute(delete(Experiment).where(Experiment.id == eid))
        await db.execute(delete(ToolSource).where(ToolSource.id == created["tool"]))
        await db.execute(delete(Agent).where(Agent.id == created["agent"]))
        await db.execute(delete(Org).where(Org.id == created["org"]))
        await db.commit()


async def _experiment(db, world, tmp_path, name, request, facts, with_findings=False):
    ids, _ = world
    exp = Experiment(org_id=ids["org"], agent_id=ids["agent"], name=name, question=f"Q for {name}",
                     folder_path=str(tmp_path / name.replace(" ", "_")))
    db.add(exp)
    await db.flush()
    exp.slug = kg_export.experiment_slug(exp.name, exp.question, exp.id)
    ids["experiments"].append(exp.id)

    main = Task(org_id=ids["org"], agent_id=ids["agent"], experiment_id=exp.id, requested_by_user_id="t",
                status="completed", raw_request=request, stage="main")
    db.add(main)
    await db.flush()
    scan = Task(org_id=ids["org"], agent_id=ids["agent"], experiment_id=exp.id, parent_task_id=main.id,
                requested_by_user_id="t", status="completed", raw_request="[landscape-scan] x", stage="landscape_scan")
    db.add(scan)
    await db.flush()
    tc = ToolCall(task_id=main.id, tool_source_id=ids["tool"], request_payload={}, response_payload={"text": "ref pubmed:99"}, status="ok")
    db.add(tc)
    await db.flush()
    resp = Response(task_id=main.id, body=f"Report for {name}", provenance_type="grounded", requires_expert_review=False)
    scan_resp = Response(task_id=scan.id, body="scan", provenance_type="synthesis")
    db.add_all([resp, scan_resp])
    await db.flush()
    db.add(GroundingLink(response_id=resp.id, tool_call_id=tc.id, citation_label="[PubMed 99]", record_ref="pubmed:99"))
    for i, (ref, statement) in enumerate(facts):
        # first fact comes from the landscape scan, the rest from the main response
        src_task, src_resp = (scan, scan_resp) if i == 0 else (main, resp)
        db.add(MemoryFact(entity_ref=ref, statement=statement, source_task_id=src_task.id, source_response_id=src_resp.id,
                          experiment_id=exp.id, content_hash=uuid.uuid4().hex))
    await db.flush()

    folder = tmp_path / name.replace(" ", "_")
    append_event(folder, "plan", main.id, f"PLAN for {name}")
    if with_findings:
        (folder / "findings").mkdir(parents=True, exist_ok=True)
        (folder / "findings" / "p.json").write_text(json.dumps({
            "doi": "10.1000/xyz", "title": "A real paper", "claims": [{"claim": "EGFR matters", "support": "p.3"}],
            "methods_summary": "Cohort study",
        }))
        (folder / "conclusion.md").write_text("# Experiment Conclusion\n\nEGFR is druggable.")
    return exp


async def test_two_experiments_share_one_entity_note(world, tmp_path):
    vault = ob.ObsidianVault(tmp_path / "vault")
    async with async_session() as db:
        a = await _experiment(db, world, tmp_path, "Alpha study", "Is EGFR druggable?",
                              [("gene:EGFR", "EGFR is an RTK."), ("compound:CHEMBL25", "Aspirin inhibits COX.")], with_findings=True)
        b = await _experiment(db, world, tmp_path, "Beta study", "EGFR resistance?", [("gene:EGFR", "T790M causes resistance.")])
        await db.commit()
        result = await kg_export.sync_experiment(db, vault, a.id)
        await db.commit()

    assert result.turns == 1 and result.entities == 2
    # experiment index, turn, conclusion, paper
    idx = vault.read_note(f"Experiments/{a.slug}/_Experiment")
    assert "Alpha study" in idx and "[[KG/Entities/gene/EGFR|EGFR]]" in idx and "Conclusion|" in idx
    turn = vault.read_note(f"Experiments/{a.slug}/Turns/001-Is-EGFR-druggable")
    assert "PLAN for Alpha study" in turn          # plan came from the event log
    assert "[PubMed 99] -- `pubmed:99`" in turn    # citation
    assert "EGFR is an RTK." in turn               # fact from the landscape-scan child task mapped onto the turn
    assert "EGFR is druggable." in vault.read_note(f"Experiments/{a.slug}/Conclusion")
    paper = vault.read_note("Papers/10.1000_xyz")
    assert "A real paper" in paper and "EGFR matters" in paper

    # the entity note aggregates BOTH experiments (Beta was never synced itself)
    egfr = vault.read_note("KG/Entities/gene/EGFR")
    assert "EGFR is an RTK." in egfr and "T790M causes resistance." in egfr
    assert "Alpha study" in egfr and "Beta study" in egfr
    assert "[[KG/Entities/compound/CHEMBL25|CHEMBL25]] (1)" in egfr   # co-occurrence within one response

    graph = json.loads((vault.root / "KG" / "graph.json").read_text())
    co = [e for e in graph["edges"] if e["type"] == "co_occurs"]
    assert any({e["source"], e["target"]} == {"entity:gene:EGFR", "entity:compound:CHEMBL25"} for e in co)
    assert "KG/Knowledge Graph" in vault.list_notes("KG")

    # the response remembers its note
    async with async_session() as db:
        task = (await db.execute(select(Task).where(Task.experiment_id == a.id, Task.stage == "main"))).scalar_one()
        resp = (await db.execute(select(Response).where(Response.task_id == task.id))).scalar_one()
        assert resp.vault_note == f"Experiments/{a.slug}/Turns/001-Is-EGFR-druggable"


async def test_resync_is_idempotent_and_keeps_user_notes(world, tmp_path):
    vault = ob.ObsidianVault(tmp_path / "vault")
    async with async_session() as db:
        a = await _experiment(db, world, tmp_path, "Gamma study", "KRAS?", [("gene:KRAS", "KRAS is a GTPase.")])
        await db.commit()
        await kg_export.sync_experiment(db, vault, a.id)
        await db.commit()
        p = vault.root / "KG" / "Entities" / "gene" / "KRAS.md"
        before = p.read_text()
        p.write_text(before + "\nMY HAND-WRITTEN INSIGHT\n")
        await kg_export.sync_experiment(db, vault, a.id)
        await db.commit()
    after = p.read_text()
    assert "MY HAND-WRITTEN INSIGHT" in after
    assert after.count("KRAS is a GTPase.") == 1          # not duplicated by the second sync


async def test_vault_path_escape_via_entity_ref_is_neutralised(world, tmp_path):
    vault = ob.ObsidianVault(tmp_path / "vault")
    async with async_session() as db:
        a = await _experiment(db, world, tmp_path, "Delta study", "q", [("gene:../../../../evil", "x")])
        await db.commit()
        await kg_export.sync_experiment(db, vault, a.id)
        await db.commit()
    assert not (tmp_path / "evil.md").exists()
    assert all(str(p).startswith(str(vault.root)) for p in vault.root.rglob("*.md"))
