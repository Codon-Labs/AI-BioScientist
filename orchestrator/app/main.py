import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import FastAPI

from sqlalchemy import select

from app.db import async_session
from app.grounding import create_response
from app.models import Task
from app.reference_data import refresh_all_reference_data
from app.routers import experiments, md, prediction_outcomes, reference_data, reports

logger = logging.getLogger(__name__)

# How often the reference-data freshness check (app/reference_data.py)
# re-queries every tracked source's real upstream endpoint -- daily is
# plenty given none of these sources release more than a few times a
# year; POST /reference-data/check exists for an on-demand check
# without waiting for this.
REFERENCE_DATA_CHECK_INTERVAL_SECONDS = 24 * 60 * 60


async def _reference_data_check_loop() -> None:
    while True:
        try:
            async with async_session() as db:
                await refresh_all_reference_data(db)
        except Exception:  # noqa: BLE001 -- a failed check cycle must not kill the loop
            logger.exception("Reference data freshness check cycle failed")
        await asyncio.sleep(REFERENCE_DATA_CHECK_INTERVAL_SECONDS)


async def _fail_interrupted_tasks() -> None:
    """A Task still marked `running` at startup means the orchestrator died mid-turn.

    Unlike an MD job, an agent turn cannot be resumed: the model has already made tool calls and
    written to the vault, and replaying them would duplicate side effects. So the task is closed as
    failed with a response saying why, which is recoverable (the caller re-asks) and, more
    importantly, is not silent. Without this a crash leaves tasks `running` for ever.
    """
    try:
        async with async_session() as db:
            stuck = (await db.execute(select(Task).where(Task.status == "running"))).scalars().all()
            for task in stuck:
                await create_response(
                    db, task_id=task.id,
                    body="(error: the orchestrator restarted while this task was running, so it was stopped. "
                         "Nothing was resumed, because a part-finished turn may already have written results. "
                         "Ask again to run it afresh.)",
                    provenance_type="ungroundable",
                )
                task.status = "failed"
                task.completed_at = datetime.now(timezone.utc)
            if stuck:
                await db.commit()
                logger.warning("Closed %d task(s) left running by a previous process", len(stuck))
    except Exception:  # noqa: BLE001 -- never let reconciliation stop the service from booting
        logger.exception("Could not reconcile interrupted tasks at startup")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await _fail_interrupted_tasks()
    task = asyncio.create_task(_reference_data_check_loop())
    yield
    task.cancel()


app = FastAPI(
    title="OpenBioLab Orchestrator",
    description="Runs Claude Code/Codex research agents on behalf of Claude Code; enforces grounding on every response and writes results to an Obsidian vault.",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(experiments.router)
app.include_router(md.router)
app.include_router(reports.router)
app.include_router(prediction_outcomes.router)
app.include_router(reference_data.router)


@app.get("/health")
async def health():
    return {"status": "ok"}
