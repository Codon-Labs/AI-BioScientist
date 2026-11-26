"""OpenBioLab MCP server for Claude Code (docs/23-claude-code-obsidian.md).

Claude Code is the interface to the research orchestrator: it starts experiments, asks the
agent questions, adds data files, and reads the results back out of the Obsidian vault and
its knowledge graph. This server is a thin stdio bridge over the orchestrator's HTTP API
(orchestrator/app/routers/experiments.py).

Environment:
    OPENBIOLAB_API_URL    default http://127.0.0.1:8000
    OPENBIOLAB_API_TOKEN  the orchestrator's API_TOKEN, if you set one

Turns take minutes (a landscape scan, then plan/execute/synthesize over many tools), so
`experiment_ask` returns immediately with a task id unless you pass wait_seconds, and
`experiment_task` reports the stated plan while it runs and the finished report after.
"""
import asyncio
import os
import sys
from pathlib import Path

import httpx
from mcp.server.fastmcp import FastMCP

API_URL = os.environ.get("OPENBIOLAB_API_URL", "http://127.0.0.1:8000").rstrip("/")
TOKEN = os.environ.get("OPENBIOLAB_API_TOKEN", "")

mcp = FastMCP("openbiolab")


class ApiError(RuntimeError):
    pass


async def _call(method: str, path: str, **kwargs):
    headers = {"Authorization": f"Bearer {TOKEN}"} if TOKEN else {}
    try:
        async with httpx.AsyncClient(timeout=kwargs.pop("timeout", 60.0)) as client:
            resp = await client.request(method, f"{API_URL}{path}", headers=headers, **kwargs)
    except httpx.HTTPError as exc:
        raise ApiError(
            f"cannot reach the OpenBioLab orchestrator at {API_URL} ({type(exc).__name__}). "
            "Is it running? `docker compose up -d` in the AI Scientist repo."
        ) from None
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail", resp.text)
        except ValueError:
            detail = resp.text
        raise ApiError(f"{method} {path} -> HTTP {resp.status_code}: {detail}")
    return resp.json()


def _fmt_task(t: dict) -> str:
    lines = [f"task {t['id']}: {t['status']}" + (f" (stage: {t['stage']})" if t.get("stage") else "")]
    if t.get("plan"):
        lines += ["", "Plan:", t["plan"]]
    r = t.get("response")
    if r:
        lines += ["", f"Report (provenance: {r['provenance']}"
                      + (", REQUIRES EXPERT REVIEW" if r["requires_expert_review"] else "") + "):", r["body"]]
        if r.get("vault_note"):
            lines += ["", f"Saved to the vault: [[{r['vault_note']}]]"]
    return "\n".join(lines)


@mcp.tool()
async def experiment_start(name: str = "", question: str = "") -> str:
    """Start a new research experiment. Give a short name and/or the research question it
    answers. Returns the experiment id to use in later calls and its Obsidian note."""
    e = await _call("POST", "/experiments", json={"name": name or None, "question": question or None})
    return f"Started experiment {e['id']} ({e['name'] or e['question']}). Vault note: [[{e['vault_note']}]]"


@mcp.tool()
async def experiment_list(status: str = "") -> str:
    """List experiments (status: 'active' or 'closed', blank for all)."""
    items = await _call("GET", "/experiments", params={"status": status} if status else None)
    if not items:
        return "No experiments yet."
    return "\n".join(f"{e['id']}  [{e['status']}]  {e['name'] or e['question']}  ({e.get('turns', 0)} turns)" for e in items)


@mcp.tool()
async def experiment_ask(experiment_id: str, text: str, wait_seconds: int = 0) -> str:
    """Ask the research agent something inside an experiment. It plans, then calls its tools
    (literature, databases, web search/scrape, structure/docking tools, ...) and writes a grounded
    report with citations. Returns at once with a task id; set wait_seconds (e.g. 120) to wait for
    the result here. Poll with experiment_task."""
    started = await _call("POST", f"/experiments/{experiment_id}/messages", json={"text": text})
    task_id = started["task_id"]
    if wait_seconds <= 0:
        return f"Started task {task_id}. Check it with experiment_task."
    deadline = asyncio.get_event_loop().time() + min(wait_seconds, 1800)
    while True:
        t = await _call("GET", f"/tasks/{task_id}")
        if t["status"] != "running" or asyncio.get_event_loop().time() > deadline:
            return _fmt_task(t) + ("" if t["status"] != "running" else "\n\n(still running -- call experiment_task again)")
        await asyncio.sleep(5)


@mcp.tool()
async def experiment_task(task_id: str) -> str:
    """Status of a task: the agent's stated plan while it works, and the finished report."""
    return _fmt_task(await _call("GET", f"/tasks/{task_id}"))


@mcp.tool()
async def experiment_add_file(experiment_id: str, path: str) -> str:
    """Upload a local data file (count matrix, FASTQ, PDF, table, ...) to an experiment so the
    agent's tools can use it. `path` is on the machine running Claude Code."""
    p = Path(path).expanduser()
    if not p.is_file():
        return f"No such file: {p}"
    stored = await _call("POST", f"/experiments/{experiment_id}/files", files={"files": (p.name, p.read_bytes())}, timeout=600.0)
    return "\n".join(f"{s['filename']}: {s['format']} ({s['size']} bytes)" for s in stored)


@mcp.tool()
async def experiment_conclude(experiment_id: str) -> str:
    """Synthesise a conclusion from every paper the agent read in this experiment (claims,
    confidence, contradictions). Written to the vault as Conclusion.md."""
    r = await _call("POST", f"/experiments/{experiment_id}/conclude", timeout=300.0)
    c = r["conclusion"]
    lines = [c.get("conclusion", ""), ""]
    lines += [f"- {x['claim']} (confidence: {x.get('confidence')})" for x in c.get("supported_claims", [])]
    lines += ["", f"Saved: [[{r['vault_note']}]]"]
    return "\n".join(lines)


@mcp.tool()
async def experiment_close(experiment_id: str) -> str:
    """Close an experiment (no more questions; its notes stay in the vault)."""
    e = await _call("POST", f"/experiments/{experiment_id}/close")
    return f"Closed {e['name'] or e['question']}."


@mcp.tool()
async def experiment_sync(experiment_id: str) -> str:
    """Rewrite an experiment's Obsidian notes and the knowledge-graph index from the database."""
    r = await _call("POST", f"/experiments/{experiment_id}/sync")
    return f"Synced {r['experiment']}: {r['notes']} notes, {r['entities']} entities, {r['turns']} turns."


@mcp.tool()
async def vault_search(query: str, limit: int = 10) -> str:
    """Search the Obsidian vault (experiments, turns, papers, entities) for a phrase."""
    hits = await _call("GET", "/vault/search", params={"q": query, "limit": limit})
    return "\n".join(f"[[{h['path']}]]  {h['snippet'][:160]}" for h in hits) or "No matches."


@mcp.tool()
async def vault_read(path: str) -> str:
    """Read one vault note by path without extension, e.g. 'KG/Entities/gene/EGFR'."""
    return (await _call("GET", "/vault/note", params={"path": path}))["markdown"]


@mcp.tool()
async def kg_entity(ref: str) -> str:
    """One knowledge-graph entity, e.g. 'gene:EGFR' or 'compound:CHEMBL25': every fact recorded
    about it across all experiments, plus its neighbours (entities that co-occur with it)."""
    r = await _call("GET", "/kg/entity", params={"ref": ref})
    nb = ", ".join(f"{n['ref']} ({n['weight']})" for n in r["neighbours"][:25]) or "none yet"
    return f"{r['markdown']}\n\nNeighbours: {nb}"


@mcp.tool()
async def kg_graph(kind: str = "") -> str:
    """The whole knowledge graph as a summary (counts by kind, strongest links); pass kind
    (gene, compound, disease, ...) to restrict. Use kg_entity to drill into one node."""
    g = await _call("GET", "/kg/graph", params={"kind": kind} if kind else None)
    kinds: dict[str, int] = {}
    for n in g["nodes"]:
        kinds[n["type"]] = kinds.get(n["type"], 0) + 1
    links = sorted((e for e in g["edges"] if e["type"] == "co_occurs"), key=lambda e: -e.get("weight", 1))[:15]
    out = ["Nodes by type: " + ", ".join(f"{k}={v}" for k, v in sorted(kinds.items()))]
    out += [f"{e['source'].removeprefix('entity:')} -- {e['target'].removeprefix('entity:')} (x{e.get('weight', 1)})" for e in links]
    return "\n".join(out)


def _fmt_md(j: dict) -> str:
    lines = [f"MD job {j['id']}: {j['status']}" + (f" (stage: {j['stage']})" if j.get("stage") else "") + (f" -- {j['label']}" if j.get("label") else "")]
    p = j.get("progress")
    if p:
        lines.append(f"progress {p['fraction']:.0%} (step {p['step']:,}/{p['total_steps']:,})"
                     + (f", {p['ns_per_day']} ns/day" if p.get("ns_per_day") else "")
                     + (f", ~{p['seconds_remaining'] // 60}m{p['seconds_remaining'] % 60:02d}s left" if p.get("seconds_remaining") is not None else ""))
    if j.get("error"):
        lines.append(f"error: {j['error']}")
    if j.get("log_tail"):
        lines += ["log tail:", j["log_tail"]]
    s = j.get("summary")
    if s:
        a = s["analysis"]
        lines += [f"{s['protein_residues']} residues, {s['atoms']:,} atoms, {s['params']['steps'] * s['params']['dt_fs'] / 1e6:g} ns on {s['platform']} "
                  f"({s['ns_per_day']} ns/day)",
                  f"CA RMSD (A): final {a['ca_rmsd_A']['final']}, mean {a['ca_rmsd_A']['mean']}, max {a['ca_rmsd_A']['max']}",
                  f"Rg (A): {a['radius_of_gyration_A']['mean']} +/- {a['radius_of_gyration_A']['std']}",
                  "most flexible: " + ", ".join(f"{r['resname']}{r['resseq']} {r['rmsf_A']}" for r in a["most_flexible_residues"][:6])]
        if s.get("removed_heterogens"):
            lines.append(f"removed before simulating (apo run): {', '.join(s['removed_heterogens'])}")
    return "\n".join(lines)


@mcp.tool()
async def md_submit(pdb_id: str = "", pdb_path: str = "", simulation_ns: float = 1.0, temperature_k: float = 300.0,
                    ph: float = 7.0, label: str = "") -> str:
    """Run an explicit-solvent molecular dynamics simulation of a protein on the LOQ's GPU (OpenMM, amber14,
    TIP3P, PME). Give pdb_id (RCSB, e.g. '1UBQ') OR pdb_path (a local PDB file). simulation_ns defaults to 1 (max
    100). Ligands and crystal waters are removed (apo protein). Returns a job id immediately; poll with md_status."""
    data = {"simulation_ns": simulation_ns, "temperature_k": temperature_k, "ph": ph, "label": label, "pdb_id": pdb_id}
    files = None
    if pdb_path:
        p = Path(pdb_path).expanduser()
        if not p.is_file():
            return f"No such file: {p}"
        files = {"pdb": (p.name, p.read_bytes())}
    job = await _call("POST", "/md/jobs", data=data, files=files, timeout=120.0)
    return f"Submitted. MD job {job['id']} is {job['status']}. Check it with md_status."


@mcp.tool()
async def md_status(job_id: str = "") -> str:
    """Progress and results of an MD job (CA RMSD, radius of gyration, most flexible residues). With no job_id,
    lists recent jobs."""
    if not job_id:
        jobs = await _call("GET", "/md/jobs")
        return "\n".join(f"{j['id']}  {j['status']}  {j.get('label', '')}  ({j['simulated_ns']:g} ns)" for j in jobs[:15]) or "No MD jobs yet."
    return _fmt_md(await _call("GET", f"/md/jobs/{job_id}"))


@mcp.tool()
async def md_cancel(job_id: str) -> str:
    """Cancel a queued or running MD job."""
    j = await _call("POST", f"/md/jobs/{job_id}/cancel")
    return f"Job {j['id']} is now {j['status']}."


if __name__ == "__main__":
    print(f"openbiolab MCP -> {API_URL}", file=sys.stderr)
    mcp.run()
