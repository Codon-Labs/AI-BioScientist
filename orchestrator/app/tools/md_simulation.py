"""Agent tools for GPU molecular dynamics on the LOQ (md_service/ via app/md_client.py).

A run is a *job*: submit it, then poll -- a 1 ns run of a small protein takes minutes, longer ones hours.
Every tool answers with a `[md:<job id>]` tag so the job can be cited; the numbers in a summary are the
simulation's own output (CA RMSD, radius of gyration, per-residue RMSF), never estimated.

Scope (version 1): apo proteins. Ligands, cofactors and crystal waters in the input are removed, and
the summary says which. Explicit-solvent amber14, PME, 300 K / 1 bar by default.
"""
from pathlib import Path
from typing import Any

from claude_agent_sdk import create_sdk_mcp_server, tool

from app import md_client
from app.experiment_context import current_experiment_dir, uploads_dir


def _text(body: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": body}]}


def _fmt_job(j: dict) -> str:
    lines = [f"MD job {j['id']} [md:{j['id']}]: {j['status']}" + (f" (stage: {j['stage']})" if j.get("stage") else "")
             + (f" -- {j['label']}" if j.get("label") else "")]
    p = j.get("progress")
    if p:
        lines.append(f"progress: step {p['step']:,}/{p['total_steps']:,} ({p['fraction']:.0%})"
                     + (f", {p['ns_per_day']} ns/day" if p.get("ns_per_day") else "")
                     + (f", ~{p['seconds_remaining'] // 60}m{p['seconds_remaining'] % 60:02d}s left" if p.get("seconds_remaining") is not None else ""))
    if j.get("error"):
        lines.append(f"error: {j['error']}")
    s = j.get("summary")
    if s:
        a = s["analysis"]
        lines += [
            f"system: {s['protein_residues']} residues, {s['atoms']:,} atoms; {s['params']['steps'] * s['params']['dt_fs'] / 1e6:g} ns "
            f"at {s['params']['temperature_k']:g} K on {s['platform']} ({s['ns_per_day']} ns/day, {s['wall_seconds']} s wall)",
            f"CA RMSD (A): final {a['ca_rmsd_A']['final']}, mean {a['ca_rmsd_A']['mean']}, max {a['ca_rmsd_A']['max']}, "
            f"mean of second half {a['ca_rmsd_A']['mean_second_half']}",
            f"radius of gyration (A): {a['radius_of_gyration_A']['mean']} +/- {a['radius_of_gyration_A']['std']}",
            "most flexible residues (CA RMSF, A): " + ", ".join(
                f"{r['resname']}{r['resseq']}:{r['chain']} {r['rmsf_A']}" for r in a["most_flexible_residues"][:6]),
        ]
        if s.get("removed_heterogens"):
            lines.append(f"NOTE: removed from the input before simulating: {', '.join(s['removed_heterogens'])} (apo-protein run)")
    return "\n".join(lines)


@tool(
    "md_submit",
    "Start an explicit-solvent molecular dynamics simulation of a protein on the LOQ's GPU (OpenMM, amber14, "
    "TIP3P water, PME). Give EITHER pdb_id (a 4-character RCSB id such as '1UBQ') OR filename (a PDB file the "
    "researcher uploaded, as listed by list_uploaded_files). Optional: simulation_ns (default 1.0; max 100), "
    "temperature_k (default 300), ph (default 7.0), padding_nm (water padding, default 1.0), ionic_strength_m "
    "(default 0.15), label. Ligands/cofactors/crystal waters are removed (apo protein). Returns a job id at once; "
    "poll with md_status. Runs one job at a time on the GPU, so it may queue.",
    {"pdb_id": str, "filename": str, "simulation_ns": float, "temperature_k": float, "ph": float,
     "padding_nm": float, "ionic_strength_m": float, "label": str},
)
async def md_submit(args: dict[str, Any]) -> dict[str, Any]:
    try:
        if args.get("pdb_id"):
            pdb, source = await md_client.fetch_pdb(args["pdb_id"]), f"PDB {args['pdb_id'].upper()}"
        elif args.get("filename"):
            folder = uploads_dir()
            if folder is None:
                return _text("md_submit failed: no experiment is in scope, so there are no uploaded files.")
            path = folder / Path(args["filename"]).name
            if not path.is_file():
                return _text(f"md_submit failed: {path.name} is not among the uploaded files.")
            pdb, source = path.read_bytes(), path.name
        else:
            return _text("md_submit failed: give pdb_id or filename.")
        dt_fs = 2.0
        ns = float(args.get("simulation_ns") or 1.0)
        params = {"steps": int(ns * 1e6 / dt_fs), "dt_fs": dt_fs}
        for key in ("temperature_k", "ph", "padding_nm", "ionic_strength_m"):
            if args.get(key) is not None:
                params[key] = float(args[key])
        job = await md_client.submit(pdb, params, label=args.get("label") or source)
    except (md_client.MDServiceError, ValueError) as exc:
        return _text(f"md_submit failed: {exc}")
    return _text(f"Submitted {source} for {ns:g} ns. Job {job['id']} [md:{job['id']}] is {job['status']}. "
                 "Check it with md_status.")


@tool(
    "md_status",
    "Status of a molecular dynamics job: stage, progress (step, fraction, ns/day), and -- once finished -- the "
    "simulation's real results (CA RMSD, radius of gyration, most flexible residues). Required: job_id. "
    "With an empty job_id, lists recent jobs and the GPU's state.",
    {"job_id": str},
)
async def md_status(args: dict[str, Any]) -> dict[str, Any]:
    try:
        job_id = (args.get("job_id") or "").strip()
        if not job_id:
            jobs = (await md_client.list_jobs())[:15]
            h = await md_client.health()
            head = f"GPU: {h.get('gpu')}; running {h.get('running')}, queued {h.get('queued')}"
            return _text(head + "\n" + ("\n".join(f"{j['id']} [md:{j['id']}] {j['status']} {j.get('label', '')}" for j in jobs) or "no jobs yet"))
        job = await md_client.get(job_id)
        if job["status"] == "failed":
            job["error"] = (job.get("error") or "") + "\n--- log tail ---\n" + await md_client.log(job_id, 15)
        return _text(_fmt_job(job))
    except md_client.MDServiceError as exc:
        return _text(f"md_status failed: {exc}")


@tool(
    "md_fetch_results",
    "Copy a finished job's result files into the current experiment's folder (md/<job id>/): the protein structure "
    "(protein.pdb), summary.json, rmsd.csv, rmsf.csv, and the trajectory (trajectory.dcd, protein atoms only). "
    "Required: job_id. Optional: include_trajectory (default false; the file can be large).",
    {"job_id": str, "include_trajectory": bool},
)
async def md_fetch_results(args: dict[str, Any]) -> dict[str, Any]:
    exp = current_experiment_dir.get()
    if exp is None:
        return _text("md_fetch_results failed: no experiment is in scope.")
    try:
        job = await md_client.get(args["job_id"])
        if job["status"] != "completed":
            return _text(f"md_fetch_results: job {job['id']} is {job['status']}, not completed.")
        names = ["protein.pdb", "summary.json", "rmsd.csv", "rmsf.csv"] + (["trajectory.dcd"] if args.get("include_trajectory") else [])
        dest = exp / "md" / job["id"]
        saved = [(await md_client.download(job["id"], n, dest)) for n in names]
    except (md_client.MDServiceError, ValueError) as exc:
        return _text(f"md_fetch_results failed: {exc}")
    return _text(f"Saved [md:{job['id']}] results to {dest}:\n" + "\n".join(f"- {p.name} ({p.stat().st_size:,} bytes)" for p in saved))


@tool("md_cancel", "Cancel a queued or running molecular dynamics job. Required: job_id.", {"job_id": str})
async def md_cancel(args: dict[str, Any]) -> dict[str, Any]:
    try:
        job = await md_client.cancel(args["job_id"])
    except md_client.MDServiceError as exc:
        return _text(f"md_cancel failed: {exc}")
    return _text(f"Job {job['id']} [md:{job['id']}] is now {job['status']}.")


MD_TOOLS = [md_submit, md_status, md_fetch_results, md_cancel]
MD_ALLOWED_TOOLS = [f"mcp__md__{t.name}" for t in MD_TOOLS]


def build_md_mcp_server():
    return create_sdk_mcp_server(name="md", tools=MD_TOOLS)
