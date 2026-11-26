"""Job manager: a persistent queue of MD jobs, one running at a time (the LOQ has one 6 GB GPU).

Every job is a folder under MD_JOBS_DIR: job.json (state + params), input.pdb, then whatever the
runner writes. State lives in job.json, so a service restart loses nothing: jobs that were
`running` when it died are marked `failed (service restarted)`, and `queued` jobs run again.
"""
import asyncio
import csv
import json
import os
import re
import signal
import sys
import time
import uuid
from pathlib import Path

from params import SimulationParams

RUNNER = Path(__file__).resolve().parent / "runner.py"
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
MAX_QUEUE = 20
MAX_RESUMES = 5        # consecutive resumes that make no progress; a crash loop, not a blip
TERMINAL = {"completed", "failed", "cancelled"}


class JobError(Exception):
    pass


class JobNotFound(JobError):
    pass


class JobManager:
    def __init__(self, root: Path, python: str | None = None, runner: Path = RUNNER):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.python = python or sys.executable
        self.runner = runner
        self._procs: dict[str, asyncio.subprocess.Process] = {}
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Reconcile on boot: a job marked `running` means the service died mid-flight.

        The runner writes checkpoint.chk during production, so if one exists the job goes back on the
        queue and the runner picks up where it stopped. Without a checkpoint it died before production
        and there is nothing to resume from, so it fails. MAX_RESUMES stops a job that dies every time
        from cycling forever.
        """
        for jid in self._ids():
            if self._read(jid)["status"] == "running":
                self._interrupted(jid, "the md service restarted while this job was running")
        self._worker = asyncio.create_task(self._loop())
        self._wake.set()

    async def stop(self) -> None:
        if self._worker:
            self._worker.cancel()
        for proc in list(self._procs.values()):
            self._kill(proc)

    # ------------------------------------------------------------ storage
    def _dir(self, job_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{12}", job_id):
            raise JobNotFound(job_id)
        d = self.root / job_id
        if not d.is_dir():
            raise JobNotFound(job_id)
        return d

    def _ids(self) -> list[str]:
        return sorted((p.name for p in self.root.iterdir() if p.is_dir() and (p / "job.json").is_file()),
                      key=lambda i: self._read(i).get("created", 0))

    def _read(self, job_id: str) -> dict:
        return json.loads((self._dir(job_id) / "job.json").read_text())

    def _update(self, job_id: str, **fields) -> dict:
        job = self._read(job_id)
        job.update(fields)
        tmp = self._dir(job_id) / "job.json.tmp"
        tmp.write_text(json.dumps(job, indent=2))
        os.replace(tmp, self._dir(job_id) / "job.json")
        return job

    # ------------------------------------------------------------ API used by app.py
    def submit(self, pdb_bytes: bytes, params: SimulationParams, label: str = "") -> dict:
        if sum(1 for i in self._ids() if self._read(i)["status"] in ("queued", "running")) >= MAX_QUEUE:
            raise JobError(f"the queue is full ({MAX_QUEUE} unfinished jobs); wait for some to finish or cancel some")
        if b"ATOM" not in pdb_bytes[:2_000_000]:
            raise JobError("the uploaded file does not look like a PDB structure (no ATOM records)")
        job_id = uuid.uuid4().hex[:12]
        d = self.root / job_id
        d.mkdir()
        (d / "input.pdb").write_bytes(pdb_bytes)
        job = {"id": job_id, "label": label[:200], "status": "queued", "created": time.time(), "params": params.model_dump()}
        (d / "job.json").write_text(json.dumps(job, indent=2))
        self._wake.set()
        return self.describe(job_id)

    def cancel(self, job_id: str) -> dict:
        job = self._read(job_id)
        if job["status"] in TERMINAL:
            return self.describe(job_id)
        if job["status"] == "running" and job_id in self._procs:
            self._kill(self._procs[job_id])
        self._update(job_id, status="cancelled", finished=time.time())
        return self.describe(job_id)

    def delete(self, job_id: str) -> None:
        import shutil
        job = self._read(job_id)
        if job["status"] not in TERMINAL:
            raise JobError("cancel the job before deleting it")
        shutil.rmtree(self._dir(job_id))

    def list(self) -> list[dict]:
        return [self._brief(self._read(i)) for i in reversed(self._ids())]

    def describe(self, job_id: str) -> dict:
        job = self._read(job_id)
        d = self._dir(job_id)
        out = {**self._brief(job), "params": job["params"], "error": job.get("error")}
        prog = d / "progress.json"
        if prog.is_file():
            try:
                out["stage"] = json.loads(prog.read_text()).get("stage")
            except json.JSONDecodeError:
                pass
        csv_path = d / "progress.csv"
        if csv_path.is_file():
            last = self._last_csv_row(csv_path)
            if last:
                total = job["params"]["steps"]
                equil = job["params"].get("equilibration_steps", 0)
                # the reporter's Step column is the simulation's global step: it includes equilibration
                step = max(0, int(float(last.get("#\"Step\"", last.get("Step", 0)) or 0)) - equil)
                nsd = _num(last.get("Speed (ns/day)"))
                remaining_s = None
                if nsd and nsd > 0 and step < total:
                    remaining_s = int((total - step) * job["params"].get("dt_fs", 2.0) / 1e6 / nsd * 86400)
                out["progress"] = {"step": min(step, total), "total_steps": total,
                                   "fraction": round(min(step / total, 1.0), 3),
                                   "ns_per_day": nsd, "seconds_remaining": remaining_s}
        summ = d / "summary.json"
        if summ.is_file():
            out["summary"] = json.loads(summ.read_text())
        out["files"] = sorted(p.name for p in d.iterdir() if p.is_file() and p.name not in ("job.json", "job.json.tmp"))
        return out

    def log_tail(self, job_id: str, lines: int = 60) -> str:
        p = self._dir(job_id) / "run.log"
        if not p.is_file():
            return ""
        return "\n".join(p.read_text(errors="replace").splitlines()[-lines:])

    def file_path(self, job_id: str, name: str) -> Path:
        if not SAFE_NAME.fullmatch(name) or name in ("job.json", "job.json.tmp"):
            raise JobNotFound(name)
        p = self._dir(job_id) / name
        if not p.is_file():
            raise JobNotFound(name)
        return p

    # ------------------------------------------------------------ internals
    @staticmethod
    def _brief(job: dict) -> dict:
        return {"id": job["id"], "label": job.get("label", ""), "status": job["status"], "created": job["created"],
                "resumes": job.get("resumes", 0),
                "started": job.get("started"), "finished": job.get("finished"),
                "steps": job["params"]["steps"], "simulated_ns": job["params"]["steps"] * job["params"]["dt_fs"] / 1e6}

    @staticmethod
    def _last_csv_row(path: Path) -> dict | None:
        """Last complete row.

        Two things can sit at the end of this file: a line cut short because the process died
        mid-write, and a repeated header because a resumed run appends to the same CSV. Walk back to
        the last row that has every field and a numeric Step.

        A line torn at a field boundary, where every value still happens to parse, is not detectable
        here and never will be. The protection that matters is in the caller: progress is advisory,
        and the authoritative record of a finished job is summary.json.
        """
        try:
            rows = list(csv.DictReader(path.read_text().splitlines()))
        except (OSError, csv.Error):
            return None
        for row in reversed(rows):
            if None in row or None in row.values():
                continue                      # short line (missing fields) or long line (extras)
            try:
                float(row.get('#"Step"', row.get("Step", "")) or "")
            except (TypeError, ValueError):
                continue                      # the repeated header a resumed run appends
            return row
        return None

    async def _loop(self) -> None:
        while True:
            await self._wake.wait()
            self._wake.clear()
            while True:
                nxt = next((i for i in self._ids() if self._read(i)["status"] == "queued"), None)
                if nxt is None:
                    break
                await self._run(nxt)

    def _interrupted(self, job_id: str, what: str) -> dict:
        """A job stopped through no fault of its own: requeue it if it can be resumed.

        Called from two places, because an outage can land either side of the service's own death.
        A `systemctl restart` SIGTERMs the whole cgroup, so the runner usually dies while the service
        is still up long enough to notice (the _run path). A power cut or an OOM kill takes both at
        once and the job is still marked `running` at the next boot (the start path).
        """
        job = self._read(job_id)
        last = self._last_csv_row(self.root / job_id / "progress.csv")
        try:
            step = int(float(last.get('#"Step"', last.get("Step", 0)) or 0)) if last else 0
        except (TypeError, ValueError):
            step = 0
        resumes = job.get("resumes", 0)
        if step > job.get("resume_step", -1):
            resumes = 0        # it integrated something since the last interruption, so this is not a loop
        if (self.root / job_id / "checkpoint.chk").is_file() and resumes < MAX_RESUMES:
            return self._update(job_id, status="queued", resumes=resumes + 1, resume_step=step,
                                started=None, error=None)
        why = (f"it was resumed {resumes} times without getting past step {step}" if resumes >= MAX_RESUMES
               else "it had not reached production yet, so there was no checkpoint to resume from")
        return self._update(job_id, status="failed", finished=time.time(), error=f"{what} and {why}")

    async def _run(self, job_id: str) -> None:
        d = self._dir(job_id)
        self._update(job_id, status="running", started=time.time())
        log = open(d / "run.log", "ab")
        try:
            proc = await asyncio.create_subprocess_exec(
                self.python, str(self.runner), str(d), stdout=log, stderr=asyncio.subprocess.STDOUT,
                cwd=str(self.runner.parent), start_new_session=True)
            self._procs[job_id] = proc
            code = await proc.wait()
        finally:
            log.close()
            self._procs.pop(job_id, None)
        if self._read(job_id)["status"] == "cancelled":
            return
        if code == 0:
            self._update(job_id, status="completed", finished=time.time())
        elif code < 0:
            # negative means a signal: our own shutdown, the OOM killer, or the machine going down.
            # None of those are the job's fault, so resume it rather than burning the GPU time.
            self._interrupted(job_id, f"the runner was killed by signal {-code}")
        else:
            tail = self.log_tail(job_id, 4).replace("\n", " | ")
            self._update(job_id, status="failed", finished=time.time(), error=f"runner exited with code {code}: {tail[-500:]}")

    @staticmethod
    def _kill(proc: asyncio.subprocess.Process) -> None:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def _num(v):
    try:
        return round(float(v), 1)
    except (TypeError, ValueError):
        return None
