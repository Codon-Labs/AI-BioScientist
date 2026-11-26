"""The research loop, minus any chat client.

This is what app/routers/mattermost_webhook.py's `_run_agent_and_respond` did,
extracted so the entry point can be anything (docs/23-claude-code-obsidian.md:
Claude Code, through the experiments API / MCP server). The pipeline is
unchanged -- Landscape Scan -> Plan -> Execute -> Synthesize -> grounding gate
-> benchmark against prior knowledge -> memory consolidation -- but where it
used to post to Mattermost it now
  * appends progress to the experiment's event log (app/experiment_events.py),
  * and, when a turn finishes, rewrites the Obsidian vault notes
    (app/kg_export.py) so the plan, report, citations and the knowledge graph
    are all browsable there.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import asyncio

from app import kg_export, obsidian
from app.config import settings
from app.db import async_session
from app.experiment_context import current_experiment_dir
from app.experiment_events import append_event
from app.experiment_synthesis import format_conclusion_markdown, load_all_findings, synthesize_conclusion
from app.file_uploads import store_uploaded_files
from app.grounding import create_response
from app.link_ingestion import extract_urls, ingest_links
from app.llm_backend import LLMBackendError
from app.models import Agent, Experiment, Response, Task
from app.obsidian import ObsidianVault

logger = logging.getLogger(__name__)


class NoActiveAgent(RuntimeError):
    pass


def get_vault() -> ObsidianVault | None:
    """The configured vault, or None when VAULT_PATH is empty (writes disabled)."""
    return ObsidianVault(settings.vault_path) if settings.vault_path.strip() else None


async def active_agent(db: AsyncSession) -> Agent:
    agent = (await db.execute(select(Agent).where(Agent.active.is_(True)).limit(1))).scalar_one_or_none()
    if agent is None:
        raise NoActiveAgent("No active agent registered yet -- run scripts/seed_dev_data.py.")
    return agent


# ---------------------------------------------------------------- experiments

async def create_experiment(db: AsyncSession, *, name: str | None, question: str | None) -> Experiment:
    agent = await active_agent(db)
    experiment = Experiment(org_id=agent.org_id, agent_id=agent.id, name=(name or None), question=(question or None), folder_path="")
    db.add(experiment)
    await db.flush()  # assigns experiment.id before the folder path can use it
    experiment.slug = kg_export.experiment_slug(experiment.name, experiment.question, experiment.id)
    folder = Path(settings.experiments_dir) / str(experiment.id)
    folder.mkdir(parents=True, exist_ok=True)
    experiment.folder_path = str(folder)
    await db.commit()
    append_event(folder, "experiment_created", "", experiment.name or experiment.question or "")
    await sync_vault(experiment.id)
    return experiment


async def close_experiment(db: AsyncSession, experiment: Experiment) -> Experiment:
    experiment.status = "closed"
    experiment.closed_at = datetime.now(timezone.utc)
    await db.commit()
    await sync_vault(experiment.id)
    return experiment


async def sync_vault(experiment_id) -> kg_export.SyncResult | None:
    """Rewrite the vault notes for one experiment in its own session. Never
    raises: a vault problem must not lose a finished agent run."""
    vault = get_vault()
    if vault is None:
        return None
    try:
        async with async_session() as db:
            result = await kg_export.sync_experiment(db, vault, experiment_id)
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Vault sync failed for experiment %s", experiment_id)
        return None
    # Snapshot after the notes are on disk, never before: a commit that claims work the sync did not
    # finish would be worse than no commit. Runs in a thread because git blocks.
    try:
        note = await asyncio.to_thread(
            obsidian.commit_snapshot, vault.root, f"experiment {experiment_id}: vault sync")
        logger.info("Vault snapshot for %s: %s", experiment_id, note)
    except Exception:  # noqa: BLE001 -- a snapshot problem must not lose a finished agent run
        logger.exception("Vault snapshot failed for experiment %s", experiment_id)
    return result


async def add_files(db: AsyncSession, experiment: Experiment, files: list[tuple[str, bytes]]) -> list[dict]:
    stored = await store_uploaded_files(
        files, Path(experiment.folder_path), db=db, experiment_id=experiment.id, task_id=None,
    )
    await db.commit()
    return stored


# ---------------------------------------------------------------- turns

async def start_turn(db: AsyncSession, experiment: Experiment, text: str, client_ref: str | None = None) -> Task:
    agent = await db.get(Agent, experiment.agent_id)
    task = Task(
        org_id=agent.org_id, agent_id=agent.id, experiment_id=experiment.id, client_ref=client_ref,
        requested_by_user_id="claude-code", status="running", raw_request=text, stage="main",
    )
    db.add(task)
    await db.commit()
    append_event(experiment.folder_path, "started", task.id, text[:500])
    return task


async def _build_conversation_history(db: AsyncSession, experiment_id) -> list[str]:
    """Prior turns in this experiment, oldest first, as plain "Researcher: ...
    \\nAgent: ..." entries (see run_agent's conversation_history param)."""
    result = await db.execute(
        select(Task).where(Task.experiment_id == experiment_id, Task.status == "completed", Task.stage == "main")
        .order_by(Task.created_at)
    )
    history = []
    for t in result.scalars().all():
        resp = (await db.execute(
            select(Response).where(Response.task_id == t.id).order_by(Response.created_at.desc()).limit(1)
        )).scalars().first()
        entry = f"Researcher: {t.raw_request}"
        if resp is not None:
            entry += f"\nAgent: {resp.body}"
        history.append(entry)
    return history


async def run_turn(task_id, experiment_id, user_message: str) -> None:
    """Background: one full agent turn. Owns its own DB session -- the request
    that scheduled it is long gone. All progress goes to the event log; on
    success (or failure) the vault is re-synced."""
    # Imported here, not at module level: these pull in app.tool_roster, which imports every
    # tool wrapper (and so every bioinformatics dependency in the Docker image). The API, the
    # vault sync and the tests must work without loading all of that.
    from app.agent_persistence import persist_agent_run
    from app.claude_runner import run_agent
    from app.landscape_benchmark import run_and_persist_benchmark
    from app.landscape_scan import run_landscape_scan
    from app.tool_roster import build_tool_roster

    async with async_session() as db:
        task = await db.get(Task, task_id)
        experiment = await db.get(Experiment, experiment_id)
        agent = await db.get(Agent, task.agent_id) if task is not None else None
        if task is None or experiment is None or agent is None:
            logger.error("run_turn: task/experiment/agent missing (%s, %s)", task_id, experiment_id)
            return
        folder = experiment.folder_path
        agent_id = agent.id
        synced = False
        try:
            roster = await build_tool_roster(db, agent)

            async def on_plan(plan_text: str) -> None:
                append_event(folder, "plan", task_id, plan_text)

            history = await _build_conversation_history(db, experiment_id)
            exp_dir = Path(folder)
            # in-process tools (download_paper, read_paper, ...) read the experiment
            # folder from this contextvar; set before run_agent so the whole task tree sees it
            current_experiment_dir.set(exp_dir)

            urls = extract_urls(user_message)
            if urls:
                fetched = await ingest_links(urls, exp_dir, db, experiment_id, task_id=task_id)
                append_event(folder, "links", task_id, json.dumps(
                    [{"url": f["url"], "status": f["status"]} for f in fetched]))

            # Landscape Scan: what is already known, before planning. Context, not a
            # hard dependency -- its failure must not kill the turn.
            prior_stage_context = None
            landscape_task = None
            append_event(folder, "stage", task_id, "landscape_scan")
            try:
                landscape_task, landscape_persisted = await run_landscape_scan(
                    db, agent=agent, main_task=task, user_message=user_message,
                    experiment_id=experiment_id, cwd=folder,
                )
                prior_stage_context = landscape_persisted.response.body
            except Exception:
                logger.exception("Landscape scan failed for task %s; continuing without prior-stage context.", task_id)
                # rollback() expires every ORM object in the session (including the roster's
                # ToolSource rows); re-fetch everything with a real awaited query before reuse,
                # otherwise a bare attribute access raises MissingGreenlet in async mode.
                await db.rollback()
                agent = await db.get(Agent, agent_id)
                task = await db.get(Task, task_id)
                experiment = await db.get(Experiment, experiment_id)
                roster = await build_tool_roster(db, agent)
                append_event(folder, "stage", task_id, "landscape_scan_failed")

            append_event(folder, "stage", task_id, "plan_execute_synthesize")
            try:
                result = await run_agent(
                    user_message, roster, on_plan=on_plan, conversation_history=history,
                    cwd=folder, prior_stage_context=prior_stage_context,
                )
            except Exception as exc:
                logger.exception("Agent run failed for task %s", task_id)
                append_event(folder, "error", task_id, f"agent run failed: {type(exc).__name__}: {exc}")
                await create_response(
                    db, task_id=task_id, body="(error: agent run raised an exception)", provenance_type="ungroundable",
                )
                task.status = "failed"
                task.completed_at = datetime.now(timezone.utc)
                await db.commit()
                await sync_vault(experiment_id)
                return

            persisted = await persist_agent_run(db, task_id=task_id, roster=roster, result=result)
            response = persisted.response

            # Benchmark the claims against what the landscape scan already knew; also feeds
            # the memory layer (and so the knowledge graph) with the novel/contradictory ones.
            if landscape_task is not None and prior_stage_context and persisted.final_provenance != "ungroundable":
                try:
                    rows = await run_and_persist_benchmark(
                        db, landscape_task=landscape_task, main_task=task, response=response,
                        landscape_summary=prior_stage_context, experiment_id=experiment_id,
                    )
                    if rows:
                        counts = {"confirmatory": 0, "novel": 0, "contradictory": 0}
                        for row in rows:
                            counts[row.classification] = counts.get(row.classification, 0) + 1
                        append_event(folder, "benchmark", task_id, json.dumps(counts))
                except Exception:
                    logger.exception("Landscape benchmark failed for task %s", task_id)

            # Write the vault notes BEFORE flipping the task to "completed": a client polling
            # GET /tasks/{id} treats "completed" as "the report and its vault note are ready", so the
            # response (committed here) and its note must both exist by then.
            await db.commit()
            await sync_vault(experiment_id)
            synced = True
            task = await db.get(Task, task_id)
            task.status = "completed"
            task.completed_at = datetime.now(timezone.utc)
            await db.commit()
            append_event(folder, "done", task_id, persisted.final_provenance,
                         requires_review=persisted.requires_review)
        except Exception as exc:
            logger.exception("Turn %s crashed", task_id)
            append_event(folder, "error", task_id, f"{type(exc).__name__}: {exc}")
            await db.rollback()
            failed = await db.get(Task, task_id)
            if failed is not None:
                failed.status = "failed"
                failed.completed_at = datetime.now(timezone.utc)
                await db.commit()
    if not synced:
        await sync_vault(experiment_id)


async def conclude(experiment_id, task_ref: str | None = None) -> dict:
    """Two-step synthesis over the structured findings of every paper read in
    this experiment (app/experiment_synthesis.py). Writes conclusion.md into the
    experiment folder, records a synthetic 'conclude' Task + Response, and
    re-syncs the vault. Raises ValueError (nothing to conclude) or
    LLMBackendError / json.JSONDecodeError (synthesis failed)."""
    async with async_session() as db:
        experiment = await db.get(Experiment, experiment_id)
        if experiment is None:
            raise ValueError("experiment not found")
        findings = load_all_findings(Path(experiment.folder_path) / "findings")
        if not findings:
            raise ValueError("No papers have been read yet in this experiment -- nothing to conclude.")
        try:
            conclusion = await synthesize_conclusion(findings)
        except (LLMBackendError, json.JSONDecodeError):
            append_event(experiment.folder_path, "error", "", "conclusion synthesis failed")
            raise
        md = format_conclusion_markdown(conclusion)
        (Path(experiment.folder_path) / "conclusion.md").write_text(md)

        task = Task(
            org_id=experiment.org_id, agent_id=experiment.agent_id, experiment_id=experiment.id,
            client_ref=task_ref, requested_by_user_id="claude-code", status="completed",
            raw_request="[conclude]", stage="conclude", completed_at=datetime.now(timezone.utc),
        )
        db.add(task)
        await db.flush()
        # "synthesis", not "grounded": reasons over already-persisted findings files, not fresh
        # ToolCall rows, so it cannot satisfy the grounded-needs-a-citation rule -- an honest label.
        await create_response(db, task_id=task.id, body=md, provenance_type="synthesis")
        await db.commit()
        append_event(experiment.folder_path, "concluded", task.id, "conclusion.md written")
    await sync_vault(experiment_id)
    return conclusion


def short_title(text: str, limit: int = 60) -> str:
    return re.sub(r"\s+", " ", text).strip()[:limit]
