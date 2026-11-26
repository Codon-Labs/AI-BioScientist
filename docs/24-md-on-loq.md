# Molecular dynamics on the LOQ

Status: implemented on `feat/loq-md-simulations` (stacked on `feat/claude-code-obsidian-kg`), 2026-11-25.

The LOQ (RTX 3050 6 GB, 12 cores) is now the lab's simulation server. A small job service runs there; the research agent and
Claude Code submit simulations to it over Tailscale and read results back.

```
agent tools  md_submit / md_status / md_fetch_results / md_cancel ┐
                                                                    ├─ app/md_client.py ──HTTP+token──> LOQ: md_service (uvicorn, 100.73.241.74:8765)
Claude Code  md_submit / md_status / md_cancel ─ /md/* routes ─────┘                                      └─ queue (1 GPU job at a time)
                                                                                                             └─ runner.py: OpenMM CUDA + MDTraj
```

## What runs on the LOQ

* Conda env `md` (`~/miniforge3/envs/md`): OpenMM (CUDA 12.6 build), GROMACS, MDTraj, PDBFixer, openmmforcefields, FastAPI.
  Installed without sudo.
* `~/md-service/app` -- this repo's `md_service/` (copy with `rsync -a --delete --exclude tests md_service/ loq:md-service/app/`).
* systemd user unit `openbiolab-md` (`md_service/openbiolab-md.service`), bound to the **tailnet address only**, token required, linger
  enabled so it survives logouts and reboots. The token lives in `~/md-service/.env` (mode 600) and in your gitignored `.env` as `MD_SERVICE_TOKEN`.
* Jobs: `~/md-jobs/<id>/` -- `job.json`, `input.pdb`, `run.log`, `progress.csv`, `protein.pdb`, `trajectory.dcd`, `rmsd.csv`, `rmsf.csv`, `summary.json`.

## The simulation (`md_service/runner.py`)

PDBFixer (missing atoms, hydrogens at the requested pH; **missing loops are never modelled**) -> amber14 + TIP3P or TIP4P-Ew, PME, 1 nm cutoff,
H-bond constraints (hydrogen mass repartitioning above 2 fs) -> solvate with padding + neutralize + ionic strength -> minimize -> equilibrate -> production
with a Langevin middle integrator and Monte Carlo barostat -> MDTraj analysis: CA RMSD, radius of gyration, per-residue RMSF, the 10 most flexible
residues. Defaults: 1 ns, 2 fs, 300 K, 1 bar, pH 7, 0.15 M. Limits: 100 ns, 300k atoms (this GPU), 20 queued jobs.

**Scope, stated plainly.** Version 1 simulates the *apo protein*: ligands, cofactors and crystal waters in the input are removed, and the summary lists what was
removed. Ligand parameterisation (GAFF/OpenFF) is the natural next step. There is no CPU fallback: `platform` is `CUDA` unless you ask for `CPU`, and a missing GPU fails
the job with that message rather than silently running 50x slower. GROMACS is installed for future use; nothing runs it yet.

## Using it

Claude Code: `md_submit(pdb_id="1UBQ", simulation_ns=1)` -> job id; `md_status(job_id)` for progress and, when done, the real RMSD / Rg / flexibility numbers.
The agent can do the same inside an experiment (`md_submit` accepts `pdb_id` or an uploaded PDB), then `md_fetch_results` to copy `protein.pdb`, `rmsd.csv`, `rmsf.csv`
(and optionally the trajectory) into the experiment folder. Citations use the tag `[md:<job id>]`.

## Verified

* `md_service/tests` (21): parameter bounds, queue order (never two jobs on the GPU), cancel kills the process group, restart marks running jobs failed,
  file access confined to the job folder, auth on every route.
* `orchestrator/tests/test_md_tools.py` (13): client, tools, routes with the service mocked.
* A real run on the LOQ's GPU (2026-11-25, RTX 3050 6 GB, OpenMM 8.4 / CUDA): ubiquitin (PDB 1UBQ, 16,265 atoms solvated), 10 ps
  equilibration + 50 ps production, submitted from the Mac through `orchestrator/app/md_client.py` over Tailscale. Finished in ~32 s
  wall-clock at ~306 ns/day; temperature held at ~300 K, box volume stable, CA-RMSD 0.76 A final (mean 0.71 A), RMSF per residue
  produced. Also verified live: results download, path-escape refusal, cancel mid-run (GPU freed), job history surviving a service
  restart, 401 without the token, and the orchestrator's `/md/health`, `/md/jobs`, `/md/jobs/{id}` routes against the real service.
  A 50 ps run is a smoke test, not science; for a real question run >= 10 ns (about 1 hour for a protein this size).
