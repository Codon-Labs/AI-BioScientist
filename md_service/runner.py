"""One MD job, run as a subprocess by the job manager:  python runner.py <job_dir>

Reads <job_dir>/job.json (params) and input.pdb. Writes, into the same folder:
    progress.json      current stage
    progress.csv       step / time / energy / temperature / ns-per-day (OpenMM StateDataReporter)
    system_solvated.pdb, protein.pdb, trajectory.dcd (protein atoms only, ~500 frames), final_state.xml
    rmsd.csv, rmsf.csv, summary.json   (analysis with MDTraj)

Pipeline: PDBFixer (missing atoms, hydrogens at the requested pH; heterogens and waters are
removed in this version) -> amber14 + TIP3P/TIP4P-Ew, PME -> solvate + neutralize -> minimize ->
equilibrate -> production on the GPU. Fails loudly rather than falling back to another platform.

Resuming: a CheckpointReporter writes checkpoint.chk during production. If the job manager restarts a
job that already has one, this script rebuilds the *same* system from the saved system_solvated.pdb
(re-solvating would place waters differently and the checkpoint would not load), loads the checkpoint,
skips minimisation and equilibration, and runs only the steps that are left. The trajectory and the
progress CSV are appended to, so a resumed run produces one continuous record.
"""
import json
import sys
import time
import traceback
from pathlib import Path

import numpy as np


def write_progress(job_dir: Path, stage: str, **extra) -> None:
    (job_dir / "progress.json").write_text(json.dumps({"stage": stage, "ts": time.time(), **extra}))
    print(f"[{time.strftime('%H:%M:%S')}] {stage} {extra or ''}", flush=True)


def run(job_dir: Path) -> None:
    import mdtraj as md
    import openmm as mm
    import openmm.app as app
    import openmm.unit as u
    from pdbfixer import PDBFixer

    from params import MAX_ATOMS, SimulationParams

    spec = json.loads((job_dir / "job.json").read_text())
    p = SimulationParams(**spec["params"])
    summary: dict = {"job_id": spec["id"], "params": p.model_dump(), "engine": f"OpenMM {mm.__version__}"}

    # ---- platform first: fail before spending minutes on preparation
    try:
        platform = mm.Platform.getPlatformByName(p.platform)
    except Exception as exc:
        raise RuntimeError(f"OpenMM platform {p.platform!r} is not available on this machine: {exc}") from None
    props = {"Precision": "mixed"} if p.platform == "CUDA" else {}
    summary["platform"] = p.platform

    ckpt = job_dir / "checkpoint.chk"
    solvated = job_dir / "system_solvated.pdb"
    resuming = ckpt.is_file() and solvated.is_file()

    if resuming:
        # Rebuild the identical system from the solvated snapshot: addSolvent() is not seeded, so
        # re-solvating would give a different atom count and the checkpoint would refuse to load.
        write_progress(job_dir, "resuming")
        pdb = app.PDBFile(str(solvated))
        topology, positions = pdb.topology, pdb.positions
        n_atoms = topology.getNumAtoms()
        summary["atoms"] = n_atoms
        summary["protein_residues"] = sum(1 for r in topology.residues() if r.name not in ("HOH", "WAT", "NA", "CL"))
        prev = job_dir / "summary.json"
        if prev.is_file():
            try:
                summary["removed_heterogens"] = json.loads(prev.read_text()).get("removed_heterogens", [])
            except json.JSONDecodeError:
                pass
    else:
        # ---- prepare
        write_progress(job_dir, "preparing")
        fixer = PDBFixer(str(job_dir / "input.pdb"))
        fixer.findMissingResidues()
        fixer.missingResidues = {}          # never model missing loops: that would invent structure
        fixer.findNonstandardResidues()
        fixer.replaceNonstandardResidues()
        from pdbfixer.pdbfixer import dnaResidues, proteinResidues, rnaResidues
        standard = set(proteinResidues) | set(dnaResidues) | set(rnaResidues)
        het = sorted({r.name for r in fixer.topology.residues() if r.name not in standard and r.name not in ("HOH", "WAT")})
        fixer.removeHeterogens(keepWater=False)
        fixer.findMissingAtoms()
        fixer.addMissingAtoms()
        fixer.addMissingHydrogens(p.ph)
        n_res = fixer.topology.getNumResidues()
        summary["protein_residues"] = n_res
        summary["removed_heterogens"] = het

        ff = app.ForceField("amber14-all.xml", f"amber14/{p.water_model}.xml")
        modeller = app.Modeller(fixer.topology, fixer.positions)
        modeller.addSolvent(ff, model=p.water_model, padding=p.padding_nm * u.nanometer,
                            ionicStrength=p.ionic_strength_m * u.molar, neutralize=True)
        n_atoms = modeller.topology.getNumAtoms()
        summary["atoms"] = n_atoms
        if n_atoms > MAX_ATOMS:
            raise RuntimeError(f"solvated system has {n_atoms} atoms, above the {MAX_ATOMS} limit for this GPU; reduce padding_nm")
        topology, positions = modeller.topology, modeller.positions

    ff = app.ForceField("amber14-all.xml", f"amber14/{p.water_model}.xml")
    system = ff.createSystem(
        topology, nonbondedMethod=app.PME, nonbondedCutoff=1.0 * u.nanometer, constraints=app.HBonds,
        hydrogenMass=(1.5 * u.amu) if p.dt_fs > 2.0 else None,
    )
    system.addForce(mm.MonteCarloBarostat(p.pressure_bar * u.bar, p.temperature_k * u.kelvin, 25))
    integrator = mm.LangevinMiddleIntegrator(p.temperature_k * u.kelvin, 1.0 / u.picosecond, p.dt_fs * u.femtosecond)
    if p.seed is not None:
        integrator.setRandomNumberSeed(p.seed)
    sim = app.Simulation(topology, system, integrator, platform, props)
    sim.context.setPositions(positions)

    water_names = {"HOH", "WAT", "NA", "CL", "Na+", "Cl-"}
    keep = [a.index for a in topology.atoms() if a.residue.name not in water_names]
    total_steps = p.equilibration_steps + p.steps          # the global step the run has to reach

    if resuming:
        sim.loadCheckpoint(str(ckpt))
        done = int(getattr(sim, "currentStep", 0) or sim.context.getStepCount())
        summary["resumed_from_step"] = done
        write_progress(job_dir, "resuming", done_steps=done, total_steps=total_steps)
    else:
        with open(job_dir / "system_solvated.pdb", "w") as f:
            app.PDBFile.writeFile(topology, positions, f)
        sub = md.load(str(job_dir / "system_solvated.pdb")).atom_slice(keep)
        sub.save_pdb(str(job_dir / "protein.pdb"))

        # ---- minimize + equilibrate
        write_progress(job_dir, "minimizing", atoms=n_atoms)
        sim.minimizeEnergy(maxIterations=5000)
        sim.context.setVelocitiesToTemperature(p.temperature_k * u.kelvin, p.seed or 0)
        if p.equilibration_steps:
            write_progress(job_dir, "equilibrating", steps=p.equilibration_steps)
            sim.step(p.equilibration_steps)
        done = p.equilibration_steps

    # ---- production
    interval = p.frame_interval()
    remaining = max(0, total_steps - done)
    if remaining:
        sim.reporters.append(app.DCDReporter(str(job_dir / "trajectory.dcd"), interval,
                                             append=resuming and (job_dir / "trajectory.dcd").is_file(),
                                             atomSubset=keep))
        csv_out = open(job_dir / "progress.csv", "a") if resuming else str(job_dir / "progress.csv")
        sim.reporters.append(app.StateDataReporter(
            csv_out, max(1000, interval), step=True, time=True, potentialEnergy=True,
            temperature=True, volume=True, speed=True, totalSteps=total_steps, remainingTime=True, separator=","))
        sim.reporters.append(app.CheckpointReporter(str(job_dir / "checkpoint.chk"), max(10_000, interval * 10)))
        write_progress(job_dir, "production", steps=remaining, total_steps=total_steps, frame_interval=interval)
        t0 = time.time()
        sim.step(remaining)
        wall = time.time() - t0
        sim.saveState(str(job_dir / "final_state.xml"))
        summary["wall_seconds"] = round(wall, 1)
        ns_done = remaining * p.dt_fs / 1e6
        summary["ns_per_day"] = round(ns_done / wall * 86400, 1) if wall > 0 else None
    else:
        # the checkpoint already reached the end: nothing left to integrate, go straight to analysis
        summary["wall_seconds"] = 0.0
        summary["ns_per_day"] = None
    summary["resumed"] = bool(resuming)

    # ---- analysis
    write_progress(job_dir, "analyzing")
    traj = md.load(str(job_dir / "trajectory.dcd"), top=str(job_dir / "protein.pdb"))
    traj.superpose(traj, 0, atom_indices=traj.topology.select("name CA"))
    ca = traj.topology.select("name CA")
    rmsd = md.rmsd(traj, traj, 0, atom_indices=ca) * 10.0           # nm -> Angstrom
    rg = md.compute_rg(traj) * 10.0
    rmsf = md.rmsf(traj, traj, 0, atom_indices=ca) * 10.0
    t_ps = traj.time
    np.savetxt(job_dir / "rmsd.csv", np.column_stack([t_ps, rmsd, rg]), delimiter=",", header="time_ps,ca_rmsd_A,rg_A", comments="")
    residues = [traj.topology.atom(i).residue for i in ca]
    with open(job_dir / "rmsf.csv", "w") as f:
        f.write("chain,resseq,resname,ca_rmsf_A\n")
        for r, v in zip(residues, rmsf):
            f.write(f"{r.chain.index},{r.resSeq},{r.name},{v:.3f}\n")
    half = len(rmsd) // 2
    summary["analysis"] = {
        "frames": int(traj.n_frames),
        "ca_rmsd_A": {"final": round(float(rmsd[-1]), 3), "mean": round(float(rmsd.mean()), 3), "max": round(float(rmsd.max()), 3),
                      "mean_second_half": round(float(rmsd[half:].mean()), 3) if len(rmsd) > 1 else None},
        "radius_of_gyration_A": {"mean": round(float(rg.mean()), 3), "std": round(float(rg.std()), 3)},
        "most_flexible_residues": [
            {"chain": r.chain.index, "resseq": r.resSeq, "resname": r.name, "rmsf_A": round(float(v), 2)}
            for r, v in sorted(zip(residues, rmsf), key=lambda x: -x[1])[:10]],
    }
    summary["note"] = "Heterogens (ligands, cofactors, crystal waters) were removed; this is an apo-protein run."
    (job_dir / "summary.json").write_text(json.dumps(summary, indent=2))
    write_progress(job_dir, "done", ns_per_day=summary["ns_per_day"])


if __name__ == "__main__":
    job = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        run(job)
    except BaseException as exc:  # noqa: BLE001 -- the job manager reads the log; leave a clear final line
        traceback.print_exc()
        write_progress(job, "failed", error=f"{type(exc).__name__}: {exc}")
        sys.exit(1)
