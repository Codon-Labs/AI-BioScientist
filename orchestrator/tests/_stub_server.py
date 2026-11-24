"""Test helper: the real orchestrator API with only the LLM-driven turn replaced by a canned one
that still writes real rows (task, response, memory facts) and syncs the real vault. Run as
`python tests/_stub_server.py <port>` from orchestrator/ with ORCHESTRATOR_DB_URL, VAULT_PATH and
EXPERIMENTS_DIR in the environment."""
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import uvicorn  # noqa: E402

from app import experiment_service as svc  # noqa: E402
from app.db import async_session  # noqa: E402
from app.experiment_events import append_event  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Experiment, MemoryFact, Response, Task  # noqa: E402


async def fake_run_turn(task_id, experiment_id, user_message):
    async with async_session() as db:
        task = await db.get(Task, task_id)
        exp = await db.get(Experiment, experiment_id)
        append_event(exp.folder_path, "plan", task_id, f"1. look up the question: {user_message[:60]}\n2. summarise")
        resp = Response(task_id=task_id, body=f"Answer to: {user_message}", provenance_type="synthesis")
        db.add(resp)
        await db.flush()
        suf = str(experiment_id)[:8]  # run-unique entity names, so tests never collide with leftover rows
        for ref, statement in ((f"gene:EGFR-{suf}", "EGFR is a receptor tyrosine kinase."), (f"compound:CHEMBL553-{suf}", "Erlotinib inhibits EGFR.")):
            db.add(MemoryFact(entity_ref=ref, statement=f"{statement} [{task_id}]", source_task_id=task_id,
                              source_response_id=resp.id, experiment_id=experiment_id, content_hash=f"{ref}-{task_id}"))
        await db.commit()
    await svc.sync_vault(experiment_id)          # vault note first, then "completed" -- same order as run_turn
    async with async_session() as db:
        task = await db.get(Task, task_id)
        task.status = "completed"
        task.completed_at = datetime.now(timezone.utc)
        await db.commit()


svc.run_turn = fake_run_turn

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
