"""DB -> Obsidian vault: turns an experiment's tasks, responses, citations,
memory facts and paper findings into linked notes (app/obsidian.py renders them).

The knowledge graph is not a new store: it is a *view* of what the platform
already records --
  * MemoryFact rows ("gene:EGFR" -> statement, traced to the task/response that
    produced it) are the nodes and their statements,
  * two entities that appear in facts from the same turn are linked
    (co-occurrence, weighted by how many turns),
  * an entity note lists every fact about it across *all* experiments, so a
    gene studied in three experiments is one node with three sources,
  * papers the agent read (data/Experiments/<id>/findings/*.json) become paper
    notes; citations (GroundingLink) are listed on the turn note.

sync_experiment() is idempotent and cheap to call after every turn.
"""
from __future__ import annotations

import json
import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import obsidian as ob
from app.experiment_events import read_plans
from app.models import (
    Experiment, GroundingLink, LandscapeBenchmark, MemoryFact, Response, Task, ToolCall, ToolSource,
)

logger = logging.getLogger(__name__)

NON_TURN_STAGES = ("landscape_scan", "conclude")


@dataclass
class SyncResult:
    experiment_slug: str
    notes_written: list[str]
    entities: int
    turns: int


def experiment_slug(name: str | None, question: str | None, experiment_id) -> str:
    base = ob.slugify(name or question or "experiment", 48)
    return f"{base}-{str(experiment_id)[:8]}"


# ---------------------------------------------------------------- loading

async def _main_tasks(db: AsyncSession, experiment_id) -> list[Task]:
    rows = await db.execute(
        select(Task).where(Task.experiment_id == experiment_id).order_by(Task.created_at)
    )
    return [t for t in rows.scalars().all() if (t.stage or "main") not in NON_TURN_STAGES]


def _papers(folder: Path) -> list[ob.PaperView]:
    papers = []
    manifest: dict = {}
    mpath = folder / "papers.json"
    if mpath.is_file():
        try:
            manifest = json.loads(mpath.read_text())
        except json.JSONDecodeError:
            manifest = {}
    fdir = folder / "findings"
    if fdir.is_dir():
        for path in sorted(fdir.glob("*.json")):
            try:
                f = json.loads(path.read_text())
            except json.JSONDecodeError:
                continue
            doi = f.get("doi") or path.stem
            papers.append(ob.PaperView(
                doi=doi, title=f.get("title") or (manifest.get(doi) or {}).get("title"),
                claims=f.get("claims") or [], methods_summary=f.get("methods_summary"),
                key_results=f.get("key_results"), limitations=f.get("limitations"),
            ))
    return papers


async def build_experiment_view(db: AsyncSession, experiment: Experiment) -> ob.ExperimentView:
    slug = experiment.slug or experiment_slug(experiment.name, experiment.question, experiment.id)
    folder = Path(experiment.folder_path) if experiment.folder_path else None
    plans = read_plans(folder) if folder else {}

    tasks = await _main_tasks(db, experiment.id)
    task_ids = [t.id for t in tasks]

    # latest response per main task
    responses: dict[uuid.UUID, Response] = {}
    if task_ids:
        rows = await db.execute(select(Response).where(Response.task_id.in_(task_ids)).order_by(Response.created_at))
        for r in rows.scalars().all():
            responses[r.task_id] = r  # later rows overwrite earlier ones

    citations: dict[uuid.UUID, list[ob.CitationView]] = defaultdict(list)
    if responses:
        rows = await db.execute(select(GroundingLink).where(GroundingLink.response_id.in_([r.id for r in responses.values()])))
        by_resp = {r.id: tid for tid, r in responses.items()}
        for g in rows.scalars().all():
            citations[by_resp[g.response_id]].append(ob.CitationView(g.citation_label, g.record_ref))

    tool_names: dict[uuid.UUID, set[str]] = defaultdict(set)
    if task_ids:
        rows = await db.execute(
            select(ToolCall.task_id, ToolSource.name).join(ToolSource, ToolSource.id == ToolCall.tool_source_id)
            .where(ToolCall.task_id.in_(task_ids))
        )
        for tid, name in rows.all():
            tool_names[tid].add(name)

    # facts of this experiment, mapped from landscape-scan child tasks onto their parent turn
    child_to_parent: dict[uuid.UUID, uuid.UUID] = {}
    all_rows = await db.execute(select(Task).where(Task.experiment_id == experiment.id, Task.stage == "landscape_scan"))
    for t in all_rows.scalars().all():
        if t.parent_task_id:
            child_to_parent[t.id] = t.parent_task_id
    facts_by_turn: dict[uuid.UUID, list[ob.FactView]] = defaultdict(list)
    rows = await db.execute(
        select(MemoryFact).where(MemoryFact.experiment_id == experiment.id, MemoryFact.superseded_by_id.is_(None))
        .order_by(MemoryFact.created_at)
    )
    for f in rows.scalars().all():
        facts_by_turn[child_to_parent.get(f.source_task_id, f.source_task_id)].append(ob.FactView(f.entity_ref, f.statement))

    bench: dict[uuid.UUID, dict[str, int]] = defaultdict(lambda: {"confirmatory": 0, "novel": 0, "contradictory": 0})
    if responses:
        by_resp = {r.id: tid for tid, r in responses.items()}
        rows = await db.execute(select(LandscapeBenchmark).where(LandscapeBenchmark.response_id.in_(list(by_resp))))
        for b in rows.scalars().all():
            bench[by_resp[b.response_id]][b.classification] = bench[by_resp[b.response_id]].get(b.classification, 0) + 1

    turns = []
    for t in tasks:
        r = responses.get(t.id)
        if r is None:
            continue  # still running or failed before producing a response
        turns.append(ob.TurnView(
            index=len(turns) + 1, task_id=str(t.id), request=t.raw_request or "", plan=plans.get(str(t.id)),
            body=r.body, provenance=r.provenance_type, requires_review=bool(r.requires_expert_review),
            tool_names=sorted(tool_names.get(t.id, ())), citations=citations.get(t.id, []),
            facts=facts_by_turn.get(t.id, []), created_at=r.created_at, benchmark=bench.get(t.id),
        ))

    conclusion_md = None
    if folder and (folder / "conclusion.md").is_file():
        conclusion_md = (folder / "conclusion.md").read_text()

    return ob.ExperimentView(
        id=str(experiment.id), name=experiment.name, slug=slug, question=experiment.question,
        status=experiment.status, created_at=experiment.created_at, closed_at=experiment.closed_at,
        turns=turns, papers=_papers(folder) if folder else [], conclusion_md=conclusion_md,
    )


# ---------------------------------------------------------------- cross-experiment entity view

async def _entity_views(db: AsyncSession, refs: set[str]) -> list[ob.EntityView]:
    """Every fact about each ref across *all* experiments, plus co-occurring entities."""
    if not refs:
        return []
    rows = await db.execute(
        select(MemoryFact).where(MemoryFact.entity_ref.in_(refs), MemoryFact.superseded_by_id.is_(None))
        .order_by(MemoryFact.created_at)
    )
    facts = list(rows.scalars().all())

    exp_ids = {f.experiment_id for f in facts}
    exps = {e.id: e for e in (await db.execute(select(Experiment).where(Experiment.id.in_(exp_ids)))).scalars().all()} if exp_ids else {}

    # link each fact straight to the turn note it came from
    parent_of: dict[uuid.UUID, uuid.UUID] = {}
    turn_paths: dict[uuid.UUID, str] = {}
    for eid, e in exps.items():
        slug = e.slug or experiment_slug(e.name, e.question, e.id)
        mains = await _main_tasks(db, eid)
        resp_rows = await db.execute(select(Response.task_id).where(Response.task_id.in_([t.id for t in mains])) ) if mains else None
        has_resp = set(resp_rows.scalars().all()) if resp_rows is not None else set()
        n = 0
        for t in mains:
            if t.id in has_resp:
                n += 1
                req = ob.TurnView(index=n, task_id="", request=t.raw_request or "", plan=None, body="", provenance="",
                                  requires_review=False, tool_names=[], citations=[], facts=[])
                turn_paths[t.id] = f"Experiments/{slug}/Turns/{req.note_path_suffix}"
        for c in (await db.execute(select(Task).where(Task.experiment_id == eid, Task.stage == "landscape_scan"))).scalars().all():
            if c.parent_task_id:
                parent_of[c.id] = c.parent_task_id

    # co-occurrence: entities recorded in the same *turn* (the landscape scan and the main answer
    # of one turn are separate responses, but one piece of research), over ALL facts of those turns
    def turn_of(task_id):
        return parent_of.get(task_id, task_id)

    my_turns = {turn_of(f.source_task_id) for f in facts}
    by_turn: dict[uuid.UUID, set[str]] = defaultdict(set)
    if my_turns:
        turn_expr = func.coalesce(Task.parent_task_id, Task.id)
        rows = await db.execute(
            select(turn_expr, MemoryFact.entity_ref).join(Task, Task.id == MemoryFact.source_task_id)
            .where(MemoryFact.superseded_by_id.is_(None), turn_expr.in_(my_turns))
        )
        for tid, ref in rows.all():
            by_turn[tid].add(ref)

    views = []
    for ref in sorted(refs):
        mine = [f for f in facts if f.entity_ref == ref]
        entity_facts, exp_titles = [], {}
        related: dict[str, int] = defaultdict(int)
        for f in mine:
            e = exps.get(f.experiment_id)
            if e is None:
                continue
            slug = e.slug or experiment_slug(e.name, e.question, e.id)
            title = e.name or e.question or "Untitled experiment"
            exp_titles[slug] = title
            turn = turn_paths.get(parent_of.get(f.source_task_id, f.source_task_id))
            entity_facts.append(ob.EntityFact(f.statement, slug, title, turn, f.created_at))
        for tid in {turn_of(f.source_task_id) for f in mine}:
            for other in by_turn[tid]:
                if other != ref:
                    related[other] += 1
        views.append(ob.EntityView(ref, entity_facts, dict(related), exp_titles))
    return views


async def _global_graph(db: AsyncSession, vault: ob.ObsidianVault, experiments: list[ob.ExperimentView]) -> None:
    turn_expr = func.coalesce(Task.parent_task_id, Task.id)
    rows = await db.execute(
        select(MemoryFact.entity_ref, turn_expr).join(Task, Task.id == MemoryFact.source_task_id)
        .where(MemoryFact.superseded_by_id.is_(None))
    )
    counts: dict[str, int] = defaultdict(int)
    refs_by_turn: dict[uuid.UUID, set[str]] = defaultdict(set)
    for ref, tid in rows.all():
        counts[ref] += 1
        refs_by_turn[tid].add(ref)
    related: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for refs in refs_by_turn.values():
        for a in refs:
            for b in refs:
                if a != b:
                    related[a][b] += 1
    fm, body = ob.render_kg_index(dict(counts), experiments)
    vault.write_note("KG/Knowledge Graph", fm, body)
    vault.write_json("KG/graph.json", ob.build_graph_json(dict(counts), {k: dict(v) for k, v in related.items()}, experiments))


# ---------------------------------------------------------------- the sync

async def sync_experiment(db: AsyncSession, vault: ob.ObsidianVault, experiment_id) -> SyncResult:
    """Rewrite every note that depends on this experiment: its index, turns,
    conclusion, papers, the entity notes it touches (which also pull in facts
    from other experiments) and the global graph index."""
    experiment = await db.get(Experiment, experiment_id)
    if experiment is None:
        raise ValueError(f"experiment {experiment_id} not found")
    vault.ensure_structure()
    if experiment.slug is None:
        experiment.slug = experiment_slug(experiment.name, experiment.question, experiment.id)

    view = await build_experiment_view(db, experiment)
    written: list[str] = []

    def put(path: str, rendered: tuple[dict, str]) -> None:
        vault.write_note(path, *rendered)
        written.append(path)

    entity_refs = sorted({f.entity_ref for t in view.turns for f in t.facts})
    put(view.index_path, ob.render_experiment(view, entity_refs))
    for t in view.turns:
        put(view.turn_path(t), ob.render_turn(view, t))
    if view.conclusion_md:
        put(f"{view.folder}/Conclusion", ob.render_conclusion(view))
    for p in view.papers:
        put(ob.paper_path(p.doi), ob.render_paper(p, {view.slug: view.title}))
    for e in await _entity_views(db, set(entity_refs)):
        put(ob.entity_path(e.ref), ob.render_entity(e))

    # remember where each response landed
    task_to_path = {t.task_id: view.turn_path(t) for t in view.turns}
    if task_to_path:
        rows = await db.execute(select(Response).where(Response.task_id.in_([uuid.UUID(k) for k in task_to_path])))
        for r in rows.scalars().all():
            r.vault_note = task_to_path.get(str(r.task_id), r.vault_note)

    # global graph needs every experiment's turns/facts
    all_exps = (await db.execute(select(Experiment))).scalars().all()
    views = [view if e.id == experiment.id else await build_experiment_view(db, e) for e in all_exps]
    await _global_graph(db, vault, views)
    written += ["KG/Knowledge Graph", "KG/graph"]
    return SyncResult(view.slug, written, len(entity_refs), len(view.turns))
