"""Stands in for runner.py in tests: behaviour chosen by the PDB's first line (REMARK ...)."""
import json
import sys
import time
from pathlib import Path

job = Path(sys.argv[1])
mode = (job / "input.pdb").read_text().splitlines()[0]
spec = json.loads((job / "job.json").read_text())
steps = spec["params"]["steps"]
equil = spec["params"].get("equilibration_steps", 0)
print("fake runner:", mode, flush=True)
if "FAIL" in mode:
    print("Traceback: boom", flush=True)
    sys.exit(1)
if "SLOW" in mode:
    (job / "progress.json").write_text(json.dumps({"stage": "production"}))
    time.sleep(60)
(job / "progress.json").write_text(json.dumps({"stage": "production"}))
(job / "progress.csv").write_text('#"Step","Time (ps)","Potential Energy (kJ/mole)","Speed (ns/day)","Time Remaining"\n'
                                 f'{equil + steps // 2},10,-100,123.4,0:01\n')  # global step, as OpenMM reports it
time.sleep(0.2)
(job / "trajectory.dcd").write_bytes(b"dcd")
(job / "summary.json").write_text(json.dumps({"analysis": {"ca_rmsd_A": {"final": 1.5}}}))
(job / "progress.json").write_text(json.dumps({"stage": "done"}))
