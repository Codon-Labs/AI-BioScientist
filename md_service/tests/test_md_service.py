"""Job manager and HTTP API with a fake runner -- no GPU, no OpenMM."""
import asyncio
import json
import os
import sys
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

os.environ["MD_SERVICE_TOKEN"] = "tok"
os.environ["MD_RUNNER"] = str(HERE / "fake_runner.py")

import app as md_app  # noqa: E402
from jobs import JobError, JobManager, JobNotFound  # noqa: E402
from params import SimulationParams  # noqa: E402

PDB_OK = "REMARK OK\nATOM      1  N   ALA A   1      11.104  13.207   9.113  1.00  0.00           N\nEND\n"
AUTH = {"Authorization": "Bearer tok"}


# ---------------------------------------------------------------- params

def test_defaults_are_one_nanosecond_at_300k():
    p = SimulationParams()
    assert p.steps == 500_000 and p.simulated_ns == 1.0 and p.temperature_k == 300 and p.platform == "CUDA"


@pytest.mark.parametrize("bad", [{"steps": 10}, {"steps": 10**9}, {"temperature_k": 500}, {"dt_fs": 8}, {"padding_nm": 0.1},
                                 {"ph": 20}, {"water_model": "spce"}, {"platform": "OpenCL"}, {"steps": 2000, "trajectory_interval": 5000}])
def test_out_of_range_params_are_rejected(bad):
    with pytest.raises(ValidationError):
        SimulationParams(**bad)


def test_frame_interval_gives_about_500_frames():
    p = SimulationParams(steps=5_000_000)
    assert 400 <= p.steps // p.frame_interval() <= 600
    assert SimulationParams(steps=2000).frame_interval() >= 500


# ---------------------------------------------------------------- manager

async def _wait(mgr, job_id, states, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        j = mgr.describe(job_id)
        if j["status"] in states:
            return j
        await asyncio.sleep(0.1)
    raise AssertionError(f"job stuck in {mgr.describe(job_id)['status']}")


@pytest.fixture
async def mgr(tmp_path):
    m = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m.start()
    yield m
    await m.stop()


async def test_job_runs_to_completion_with_progress_summary_and_files(mgr):
    job = mgr.submit(PDB_OK.encode(), SimulationParams(steps=10_000, equilibration_steps=2_000), label="t")
    assert job["status"] in ("queued", "running")
    done = await _wait(mgr, job["id"], {"completed"})
    assert done["stage"] == "done" and done["progress"]["fraction"] == 0.5 and done["progress"]["step"] == 5000 and done["progress"]["ns_per_day"] == 123.4
    assert done["progress"]["seconds_remaining"] > 0
    assert done["summary"]["analysis"]["ca_rmsd_A"]["final"] == 1.5
    assert {"trajectory.dcd", "run.log", "input.pdb", "summary.json"} <= set(done["files"]) and "job.json" not in done["files"]
    assert "fake runner" in mgr.log_tail(job["id"])


async def test_failing_job_reports_the_error(mgr):
    job = mgr.submit(PDB_OK.replace("OK", "FAIL").encode(), SimulationParams())
    failed = await _wait(mgr, job["id"], {"failed"})
    assert "exited with code 1" in failed["error"] and "boom" in failed["error"]


async def test_jobs_run_one_at_a_time_in_order(mgr):
    a = mgr.submit(PDB_OK.encode(), SimulationParams(), label="a")
    b = mgr.submit(PDB_OK.encode(), SimulationParams(), label="b")
    seen_overlap = False
    end = time.time() + 15
    while time.time() < end and mgr.describe(b["id"])["status"] != "completed":
        seen_overlap |= sum(mgr.describe(i)["status"] == "running" for i in (a["id"], b["id"])) > 1
        await asyncio.sleep(0.05)
    assert not seen_overlap
    assert mgr.describe(a["id"])["finished"] <= mgr.describe(b["id"])["started"]


async def test_cancel_kills_a_running_job(mgr):
    job = mgr.submit(PDB_OK.replace("OK", "SLOW").encode(), SimulationParams())
    await _wait(mgr, job["id"], {"running"})
    t0 = time.time()
    assert mgr.cancel(job["id"])["status"] == "cancelled"
    await asyncio.sleep(0.5)
    assert time.time() - t0 < 10 and mgr.describe(job["id"])["status"] == "cancelled" and job["id"] not in mgr._procs


async def test_submit_validation_and_queue_limit(mgr, monkeypatch):
    with pytest.raises(JobError, match="does not look like a PDB"):
        mgr.submit(b"hello world", SimulationParams())
    monkeypatch.setattr("jobs.MAX_QUEUE", 2)
    mgr.submit(PDB_OK.replace("OK", "SLOW").encode(), SimulationParams())
    mgr.submit(PDB_OK.encode(), SimulationParams())
    with pytest.raises(JobError, match="queue is full"):
        mgr.submit(PDB_OK.encode(), SimulationParams())


async def test_file_access_is_confined_to_the_job_folder(mgr):
    job = mgr.submit(PDB_OK.encode(), SimulationParams())
    await _wait(mgr, job["id"], {"completed"})
    assert mgr.file_path(job["id"], "trajectory.dcd").is_file()
    for bad in ("job.json", "../job.json", "..", "a/b", ".hidden/..", "x" * 300):
        with pytest.raises(JobNotFound):
            mgr.file_path(job["id"], bad)
    for bad_id in ("../etc", "zzzzzzzzzzzz", "abc"):
        with pytest.raises(JobNotFound):
            mgr.describe(bad_id)


async def test_delete_only_after_finish_and_restart_marks_running_as_failed(tmp_path):
    m = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m.start()
    job = m.submit(PDB_OK.replace("OK", "SLOW").encode(), SimulationParams())
    await _wait(m, job["id"], {"running"})
    with pytest.raises(JobError, match="cancel"):
        m.delete(job["id"])
    # simulate the service dying: new manager over the same folder
    for proc in list(m._procs.values()):
        m._kill(proc)
    m._worker.cancel()
    m2 = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    m._update(job["id"], status="running")
    await m2.start()
    assert m2.describe(job["id"])["status"] == "failed" and "restarted" in m2.describe(job["id"])["error"]
    m2.delete(job["id"])
    assert m2.list() == []
    await m2.stop()


# ---------------------------------------------------------------- resume after an outage

async def _dead_running_job(tmp_path, *, checkpoint: bool, resumes: int = 0):
    """A job folder left exactly as a killed service would leave it: status `running`."""
    m = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m.start()
    job = m.submit(PDB_OK.replace("OK", "SLOW").encode(), SimulationParams())
    await _wait(m, job["id"], {"running"})
    for proc in list(m._procs.values()):
        m._kill(proc)
    m._worker.cancel()
    m._update(job["id"], status="running", resumes=resumes, resume_step=0)
    if checkpoint:
        (tmp_path / "jobs" / job["id"] / "checkpoint.chk").write_bytes(b"fake checkpoint")
    return job["id"]


async def test_a_job_with_a_checkpoint_is_requeued_not_failed(tmp_path):
    jid = await _dead_running_job(tmp_path, checkpoint=True)
    m2 = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m2.start()
    d = m2.describe(jid)
    assert d["status"] in ("queued", "running", "completed"), d   # back on the queue, not failed
    assert d["resumes"] == 1
    assert d["error"] is None
    await m2.stop()


async def test_a_job_without_a_checkpoint_still_fails(tmp_path):
    jid = await _dead_running_job(tmp_path, checkpoint=False)
    m2 = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m2.start()
    d = m2.describe(jid)
    assert d["status"] == "failed" and "no checkpoint" in d["error"]
    await m2.stop()


async def test_a_job_that_keeps_dying_is_given_up_on(tmp_path):
    """Only resumes that make no progress count: a job stuck at the same step is a loop."""
    from jobs import MAX_RESUMES
    jid = await _dead_running_job(tmp_path, checkpoint=True, resumes=MAX_RESUMES)
    m2 = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m2.start()
    d = m2.describe(jid)
    assert d["status"] == "failed" and "without getting past step" in d["error"]
    await m2.stop()


def test_progress_survives_a_torn_line_and_a_repeated_header(tmp_path):
    """A resumed run appends to progress.csv, and a killed process can leave half a line."""
    p = tmp_path / "progress.csv"
    header = '#"Step","Time (ps)","Speed (ns/day)"'
    p.write_text(f"{header}\n1000,2.0,300.0\n{header}\n2000,4.0,290.0\n3000,6.0")
    row = JobManager._last_csv_row(p)
    assert row is not None and row['#"Step"'] == "2000"      # short last line and the header are skipped
    assert JobManager._last_csv_row(tmp_path / "missing.csv") is None


async def test_a_runner_killed_by_a_signal_is_resumed_not_failed(tmp_path):
    """The real shutdown path: systemd SIGTERMs the cgroup, so the runner dies while we watch."""
    m = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m.start()
    job = m.submit(PDB_OK.replace("OK", "SLOW").encode(), SimulationParams())
    await _wait(m, job["id"], {"running"})
    (tmp_path / "jobs" / job["id"] / "checkpoint.chk").write_bytes(b"fake checkpoint")
    for proc in list(m._procs.values()):
        m._kill(proc)                       # SIGTERM, exactly as systemd would
    end = time.time() + 15
    while time.time() < end and m.describe(job["id"])["resumes"] == 0:
        await asyncio.sleep(0.1)
    d = m.describe(job["id"])
    assert d["resumes"] == 1, d              # requeued for another go, not written off
    assert d["status"] != "failed", d
    await m.stop()


async def test_progress_since_the_last_interruption_clears_the_resume_count(tmp_path):
    """A long job interrupted many times must not be written off while it keeps advancing."""
    from jobs import MAX_RESUMES
    m = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m.start()
    job = m.submit(PDB_OK.replace("OK", "SLOW").encode(), SimulationParams())
    jid = job["id"]
    await _wait(m, jid, {"running"})
    for proc in list(m._procs.values()):
        m._kill(proc)
    m._worker.cancel()
    d = tmp_path / "jobs" / jid
    (d / "checkpoint.chk").write_bytes(b"fake checkpoint")
    # at the cap, but the simulation has moved well past where it was stuck
    m._update(jid, status="running", resumes=MAX_RESUMES, resume_step=10_000)
    (d / "progress.csv").write_text('#"Step","Time (ps)"\n40000,80.0\n')
    m2 = JobManager(tmp_path / "jobs", python=sys.executable, runner=HERE / "fake_runner.py")
    await m2.start()
    got = m2.describe(jid)
    assert got["status"] != "failed", got     # progress resets the count
    assert got["resumes"] == 1, got
    await m2.stop()


# ---------------------------------------------------------------- HTTP API

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("MD_JOBS_DIR", str(tmp_path / "apijobs"))
    with TestClient(md_app.app) as c:
        yield c


def test_auth_is_required_everywhere_except_health(client):
    assert client.get("/health").status_code == 200
    for method, path in (("get", "/jobs"), ("get", "/jobs/abcabcabcabc"), ("post", "/jobs/abcabcabcabc/cancel")):
        assert getattr(client, method)(path).status_code == 401
        assert getattr(client, method)(path, headers={"Authorization": "Bearer nope"}).status_code == 401


def test_submit_poll_download_over_http(client):
    r = client.post("/jobs", headers=AUTH, files={"pdb": ("a.pdb", PDB_OK)}, data={"params": json.dumps({"steps": 5000}), "label": "x"})
    assert r.status_code == 202, r.text
    jid = r.json()["id"]
    for _ in range(100):
        j = client.get(f"/jobs/{jid}", headers=AUTH).json()
        if j["status"] == "completed":
            break
        time.sleep(0.1)
    assert j["status"] == "completed" and j["summary"]["analysis"]["ca_rmsd_A"]["final"] == 1.5
    f = client.get(f"/jobs/{jid}/files/trajectory.dcd", headers=AUTH)
    assert f.status_code == 200 and f.content == b"dcd"
    assert client.get(f"/jobs/{jid}/files/job.json", headers=AUTH).status_code == 404
    assert "fake runner" in client.get(f"/jobs/{jid}/log", headers=AUTH).text
    assert client.delete(f"/jobs/{jid}", headers=AUTH).json() == {"deleted": jid}
    assert client.get(f"/jobs/{jid}", headers=AUTH).status_code == 404


def test_bad_submissions_get_clear_errors(client):
    r = client.post("/jobs", headers=AUTH, files={"pdb": ("a.pdb", PDB_OK)}, data={"params": json.dumps({"steps": 5})})
    assert r.status_code == 422 and "invalid params" in r.json()["detail"]
    r = client.post("/jobs", headers=AUTH, files={"pdb": ("a.pdb", "not a structure")}, data={"params": "{}"})
    assert r.status_code == 422 and "PDB" in r.json()["detail"]
    r = client.post("/jobs", headers=AUTH, files={"pdb": ("a.pdb", PDB_OK)}, data={"params": "{not json"})
    assert r.status_code == 422
