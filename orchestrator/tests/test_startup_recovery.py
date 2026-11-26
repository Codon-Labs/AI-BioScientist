"""An orchestrator restart must not leave tasks stuck in `running` for ever.

A crash mid-turn is the one outage this service cannot resume from: the model has already made tool
calls and may have written to the vault, so replaying would duplicate side effects. The contract is
therefore that the task is *closed*, with a response saying why, rather than left open.
"""
import uuid

import pytest
from sqlalchemy import delete, select

from app.db import async_session
from app.main import _fail_interrupted_tasks
from app.models import Agent, Org, Response, Task


@pytest.fixture
async def seeded():
    try:
        async with async_session() as db:
            org = Org(name="recovery-test", slug=f"recovery-{uuid.uuid4()}")
            db.add(org)
            await db.flush()
            agent = Agent(org_id=org.id, name="recovery-agent", cluster="master", active=True)
            db.add(agent)
            await db.flush()
            running = Task(org_id=org.id, agent_id=agent.id, requested_by_user_id="tester",
                           status="running", raw_request="a turn that was interrupted")
            done = Task(org_id=org.id, agent_id=agent.id, requested_by_user_id="tester",
                        status="completed", raw_request="a turn that finished")
            db.add_all([running, done])
            await db.commit()
            ids = (running.id, done.id, org.id, agent.id)
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Orchestrator Postgres not reachable: {exc}")
    yield ids
    async with async_session() as db:
        await db.execute(delete(Response).where(Response.task_id.in_([ids[0], ids[1]])))
        await db.execute(delete(Task).where(Task.id.in_([ids[0], ids[1]])))
        await db.execute(delete(Agent).where(Agent.id == ids[3]))
        await db.execute(delete(Org).where(Org.id == ids[2]))
        await db.commit()


async def test_interrupted_tasks_are_closed_and_explained(seeded):
    running_id, done_id, _org, _agent = seeded

    await _fail_interrupted_tasks()

    async with async_session() as db:
        was_running = await db.get(Task, running_id)
        was_done = await db.get(Task, done_id)
        assert was_running.status == "failed", "a task left running must not stay running"
        assert was_running.completed_at is not None
        assert was_done.status == "completed", "a finished task must not be touched"

        bodies = (await db.execute(select(Response.body).where(Response.task_id == running_id))).scalars().all()
        assert any("restarted" in b for b in bodies), bodies   # the reason is recorded, not silent


async def test_running_it_twice_changes_nothing_more(seeded):
    """Startup can happen repeatedly; reconciliation has to be idempotent."""
    running_id, _done, _org, _agent = seeded
    await _fail_interrupted_tasks()
    await _fail_interrupted_tasks()
    async with async_session() as db:
        n = len((await db.execute(select(Response).where(Response.task_id == running_id))).scalars().all())
    assert n == 1, "a second startup must not add another response"
