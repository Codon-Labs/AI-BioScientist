"""End to end, over the real protocol: Claude Code's MCP client -> claude_code/openbiolab_mcp.py
(stdio) -> the real orchestrator API (subprocess, LLM turn stubbed) -> Postgres -> Obsidian vault.
Skips cleanly without Postgres or the `mcp` package."""
import contextlib
import os
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest
from sqlalchemy import delete, select, text

pytest.importorskip("mcp")
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from app.db import async_session  # noqa: E402
from app.models import Agent, Attachment, Experiment, MemoryFact, Org, Response, Task  # noqa: E402

ORCH = Path(__file__).resolve().parents[1]
MCP_SERVER = ORCH.parent / "claude_code" / "openbiolab_mcp.py"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
async def stack(tmp_path):
    made_org = None
    try:
        async with async_session() as db:
            if (await db.execute(select(Agent).where(Agent.active.is_(True)).limit(1))).scalar_one_or_none() is None:
                org = Org(name="mcp-test", slug=f"mcp-test-{uuid.uuid4()}")
                db.add(org)
                await db.flush()
                db.add(Agent(org_id=org.id, name="mcp-test-agent", cluster="master", active=True))
                await db.commit()
                made_org = org.id
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"Orchestrator Postgres not reachable: {exc}")

    port = _free_port()
    env = {**os.environ, "VAULT_PATH": str(tmp_path / "vault"), "EXPERIMENTS_DIR": str(tmp_path / "experiments"), "API_TOKEN": ""}
    server = subprocess.Popen([sys.executable, str(ORCH / "tests" / "_stub_server.py"), str(port)], cwd=ORCH, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(80):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            if server.poll() is not None:
                pytest.fail("stub server died: " + server.stdout.read().decode()[-800:])
            time.sleep(0.25)
    else:
        server.kill()
        pytest.fail("stub server never started")

    yield port, tmp_path / "vault"

    server.terminate()
    server.wait(timeout=10)
    async with async_session() as db:
        exp_ids = (await db.execute(select(Experiment.id).where(Experiment.folder_path.like(f"{tmp_path}%")))).scalars().all()
        for eid in exp_ids:
            task_ids = (await db.execute(select(Task.id).where(Task.experiment_id == eid))).scalars().all()
            await db.execute(delete(MemoryFact).where(MemoryFact.experiment_id == eid))
            await db.execute(delete(Attachment).where(Attachment.experiment_id == eid))
            if task_ids:
                await db.execute(delete(Response).where(Response.task_id.in_(task_ids)))
                await db.execute(delete(Task).where(Task.id.in_(task_ids)))
            await db.execute(delete(Experiment).where(Experiment.id == eid))
        if made_org:
            await db.execute(delete(Agent).where(Agent.org_id == made_org))
            await db.execute(delete(Org).where(Org.id == made_org))
        await db.commit()


@contextlib.asynccontextmanager
async def mcp_session(port: int):
    """What Claude Code does: spawn the MCP server over stdio and speak MCP to it. Opened inside the
    test (not in a fixture) because anyio's cancel scopes must exit in the task that entered them."""
    params = StdioServerParameters(command=sys.executable, args=[str(MCP_SERVER)],
                                   env={**os.environ, "OPENBIOLAB_API_URL": f"http://127.0.0.1:{port}"})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        yield session


async def _call(session, tool, /, **args) -> tuple[bool, str]:
    r = await session.call_tool(tool, args)
    return bool(r.isError), "\n".join(c.text for c in r.content if getattr(c, "text", None))


async def test_claude_code_runs_an_experiment_and_reads_the_knowledge_graph(stack):
    port, vault = stack
    async with mcp_session(port) as session:
        tools = {t.name for t in (await session.list_tools()).tools}
        assert {"experiment_start", "experiment_ask", "experiment_task", "experiment_add_file", "experiment_conclude",
                "vault_search", "vault_read", "kg_entity", "kg_graph"} <= tools

        err, out = await _call(session, "experiment_start", name="EGFR landscape", question="Is EGFR druggable?")
        assert not err and "Started experiment" in out
        exp_id = out.split("Started experiment ")[1].split(" ")[0]
        suf = exp_id[:8]
        gene, drug = f"gene:EGFR-{suf}", f"compound:CHEMBL553-{suf}"

        err, out = await _call(session, "experiment_ask", experiment_id=exp_id, text="What inhibits EGFR?", wait_seconds=60)
        assert not err
        assert "Answer to: What inhibits EGFR?" in out and "1. look up the question" in out
        assert "Saved to the vault: [[Experiments/" in out

        # the vault really contains the notes, linked together
        turn_path = out.split("[[")[1].split("]]")[0]
        turn = (vault / f"{turn_path}.md").read_text()
        assert f"[[KG/Entities/gene/EGFR-{suf}|EGFR-{suf}]]" in turn and "Erlotinib inhibits EGFR." in turn
        assert (vault / "KG" / "Entities" / "gene" / f"EGFR-{suf}.md").is_file()
        assert (vault / "KG" / "graph.json").is_file()

        err, out = await _call(session, "kg_entity", ref=gene)
        assert not err and f"{drug} (1)" in out and "receptor tyrosine kinase" in out

        err, out = await _call(session, "kg_graph")
        assert not err and "gene=" in out and "compound=" in out
        err, out = await _call(session, "kg_graph", kind="gene")
        assert not err and "gene=" in out and "compound=" not in out

        err, out = await _call(session, "vault_search", query=f"EGFR-{suf}")
        assert not err and f"KG/Entities/gene/EGFR-{suf}" in out
        err, out = await _call(session, "vault_read", path=f"KG/Entities/compound/CHEMBL553-{suf}")
        assert not err and "Erlotinib" in out

        err, out = await _call(session, "experiment_list", status="active")
        assert exp_id in out and "(1 turns)" in out

async def test_errors_come_back_as_readable_tool_errors(stack, tmp_path):
    port, _ = stack
    async with mcp_session(port) as session:
        err, out = await _call(session, "kg_entity", ref="gene:NOPE")
        assert err and "404" in out and "no knowledge-graph entity" in out
        err, out = await _call(session, "vault_read", path="../../etc/passwd")
        assert err and "400" in out
        err, out = await _call(session, "experiment_ask", experiment_id=str(uuid.uuid4()), text="hi")
        assert err and "404" in out
        _, out = await _call(session, "experiment_add_file", experiment_id=str(uuid.uuid4()), path=str(tmp_path / "missing.csv"))
        assert "No such file" in out

async def test_file_upload_through_mcp(stack, tmp_path):
    port, _ = stack
    async with mcp_session(port) as session:
        _, out = await _call(session, "experiment_start", name="Upload test", question="q")
        exp_id = out.split("Started experiment ")[1].split(" ")[0]
        f = tmp_path / "counts.csv"
        f.write_text("gene,count\nEGFR,5\n")
        err, out = await _call(session, "experiment_add_file", experiment_id=exp_id, path=str(f))
        assert not err and "counts.csv" in out
        err, out = await _call(session, "experiment_conclude", experiment_id=exp_id)
        assert err and "nothing to conclude" in out
