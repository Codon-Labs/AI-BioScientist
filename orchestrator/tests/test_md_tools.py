"""MD client, agent tools and /md routes with the LOQ service mocked (the service itself is tested in
md_service/tests, and the real GPU path was run on the LOQ -- docs/24-md-on-loq.md)."""
import httpx
import pytest

from app import experiment_context, md_client
from app.config import settings
from app.main import app
from app.tools import md_simulation as tools

SUMMARY = {
    "protein_residues": 76, "atoms": 24_000, "platform": "CUDA", "ns_per_day": 410.2, "wall_seconds": 210.0,
    "params": {"steps": 500_000, "dt_fs": 2.0, "temperature_k": 300.0}, "removed_heterogens": ["GOL"],
    "analysis": {"ca_rmsd_A": {"final": 1.2, "mean": 1.0, "max": 1.6, "mean_second_half": 1.1},
                 "radius_of_gyration_A": {"mean": 11.6, "std": 0.1},
                 "most_flexible_residues": [{"chain": 0, "resseq": 76, "resname": "GLY", "rmsf_A": 2.4}]},
}


def _text(r) -> str:
    return r["content"][0]["text"]


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    monkeypatch.setattr(settings, "md_service_token", "t")
    monkeypatch.setattr(settings, "api_token", "")


# ---------------------------------------------------------------- client

async def test_client_requires_a_token(monkeypatch):
    monkeypatch.setattr(settings, "md_service_token", "")
    with pytest.raises(md_client.MDServiceError, match="MD_SERVICE_TOKEN"):
        await md_client.list_jobs()


async def test_client_maps_http_errors_and_unreachable(monkeypatch):
    real = httpx.AsyncClient

    def with_transport(handler):
        monkeypatch.setattr(md_client.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))

    with_transport(lambda req: httpx.Response(404, json={"detail": "not found: abc"}))
    with pytest.raises(md_client.MDServiceError, match="HTTP 404.*not found: abc"):
        await md_client.get("abc")

    def boom(req):
        raise httpx.ConnectError("refused")

    with_transport(boom)
    with pytest.raises(md_client.MDServiceError, match="unreachable.*openbiolab-md"):
        await md_client.list_jobs()


async def test_fetch_pdb_validates_the_id_before_any_request():
    for bad in ("", "abc", "../etc", "12345", "1ub/"):
        with pytest.raises(ValueError):
            await md_client.fetch_pdb(bad)


async def test_download_only_allows_known_result_files(tmp_path):
    with pytest.raises(ValueError, match="not a downloadable"):
        await md_client.download("abc", "../../etc/passwd", tmp_path)


# ---------------------------------------------------------------- agent tools

async def test_md_submit_by_pdb_id_converts_ns_to_steps(monkeypatch):
    sent = {}

    async def fake_fetch(pid):
        return b"ATOM fake"

    async def fake_submit(pdb, params, label=""):
        sent.update(pdb=pdb, params=params, label=label)
        return {"id": "abcabcabcabc", "status": "queued"}

    monkeypatch.setattr(md_client, "fetch_pdb", fake_fetch)
    monkeypatch.setattr(md_client, "submit", fake_submit)
    out = _text(await tools.md_submit.handler({"pdb_id": "1ubq", "simulation_ns": 2.0, "temperature_k": 310, "ph": 6.5}))
    assert sent["params"]["steps"] == 1_000_000 and sent["params"]["temperature_k"] == 310 and sent["params"]["ph"] == 6.5
    assert sent["label"] == "PDB 1UBQ" and "[md:abcabcabcabc]" in out


async def test_md_submit_from_upload_stays_in_uploads_folder(monkeypatch, tmp_path):
    exp = tmp_path / "exp"
    (exp / "uploads").mkdir(parents=True)
    (exp / "uploads" / "mine.pdb").write_text("ATOM")
    (tmp_path / "secret.pdb").write_text("ATOM secret")
    seen = {}

    async def fake_submit(pdb, params, label=""):
        seen["pdb"] = pdb
        return {"id": "abcabcabcabc", "status": "queued"}

    monkeypatch.setattr(md_client, "submit", fake_submit)
    token = experiment_context.current_experiment_dir.set(exp)
    try:
        assert "[md:" in _text(await tools.md_submit.handler({"filename": "mine.pdb"}))
        assert seen["pdb"] == b"ATOM"
        out = _text(await tools.md_submit.handler({"filename": "../secret.pdb"}))     # reduced to basename -> not found
        assert "not among the uploaded files" in out and seen["pdb"] == b"ATOM"
    finally:
        experiment_context.current_experiment_dir.reset(token)
    assert "no experiment is in scope" in _text(await tools.md_submit.handler({"filename": "mine.pdb"}))
    assert "give pdb_id or filename" in _text(await tools.md_submit.handler({}))


async def test_md_status_formats_real_results_and_failures(monkeypatch):
    async def get(jid):
        return {"id": jid, "status": "completed", "label": "ubiquitin", "stage": "done", "summary": SUMMARY}

    monkeypatch.setattr(md_client, "get", get)
    out = _text(await tools.md_status.handler({"job_id": "abcabcabcabc"}))
    assert "CA RMSD (A): final 1.2, mean 1.0, max 1.6" in out and "GLY76:0 2.4" in out
    assert "removed from the input before simulating: GOL" in out and "[md:abcabcabcabc]" in out

    async def failed(jid):
        return {"id": jid, "status": "failed", "error": "runner exited with code 1"}

    async def log(jid, n=40):
        return "OpenMMException: CUDA not available"

    monkeypatch.setattr(md_client, "get", failed)
    monkeypatch.setattr(md_client, "log", log)
    out = _text(await tools.md_status.handler({"job_id": "abcabcabcabc"}))
    assert "failed" in out and "CUDA not available" in out


async def test_md_status_lists_jobs_and_gpu_when_no_id(monkeypatch):
    async def jobs():
        return [{"id": "aaaaaaaaaaaa", "status": "running", "label": "x"}]

    async def health():
        return {"gpu": "RTX 3050", "running": 1, "queued": 0}

    monkeypatch.setattr(md_client, "list_jobs", jobs)
    monkeypatch.setattr(md_client, "health", health)
    out = _text(await tools.md_status.handler({"job_id": ""}))
    assert "RTX 3050" in out and "aaaaaaaaaaaa [md:aaaaaaaaaaaa] running" in out


async def test_md_fetch_results_saves_into_the_experiment(monkeypatch, tmp_path):
    async def get(jid):
        return {"id": jid, "status": "completed"}

    async def download(jid, name, dest):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / name).write_text("x")
        return dest / name

    monkeypatch.setattr(md_client, "get", get)
    monkeypatch.setattr(md_client, "download", download)
    assert "no experiment is in scope" in _text(await tools.md_fetch_results.handler({"job_id": "abcabcabcabc"}))
    token = experiment_context.current_experiment_dir.set(tmp_path)
    try:
        out = _text(await tools.md_fetch_results.handler({"job_id": "abcabcabcabc"}))
        assert (tmp_path / "md" / "abcabcabcabc" / "summary.json").is_file() and "trajectory.dcd" not in out
        assert "trajectory.dcd" in _text(await tools.md_fetch_results.handler({"job_id": "abcabcabcabc", "include_trajectory": True}))
    finally:
        experiment_context.current_experiment_dir.reset(token)


async def test_service_down_is_reported_not_raised(monkeypatch):
    async def down(*a, **k):
        raise md_client.MDServiceError("MD service unreachable")

    monkeypatch.setattr(md_client, "get", down)
    monkeypatch.setattr(md_client, "cancel", down)
    assert "md_status failed: MD service unreachable" in _text(await tools.md_status.handler({"job_id": "x"}))
    assert "md_cancel failed" in _text(await tools.md_cancel.handler({"job_id": "x"}))


def test_tools_registered():
    assert len(tools.MD_TOOLS) == 4 and tools.MD_ALLOWED_TOOLS == [f"mcp__md__{t.name}" for t in tools.MD_TOOLS]


# ---------------------------------------------------------------- /md routes

@pytest.fixture
async def api():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as c:
        yield c


async def test_route_submit_by_pdb_id_and_validation(api, monkeypatch):
    seen = {}

    async def fetch(pid):
        return b"ATOM"

    async def submit(pdb, params, label=""):
        seen.update(params=params, label=label)
        return {"id": "abcabcabcabc", "status": "queued"}

    monkeypatch.setattr(md_client, "fetch_pdb", fetch)
    monkeypatch.setattr(md_client, "submit", submit)
    r = await api.post("/md/jobs", data={"pdb_id": "1ubq", "simulation_ns": "3"})
    assert r.status_code == 202 and seen["params"]["steps"] == 1_500_000
    assert (await api.post("/md/jobs", data={})).status_code == 422                                   # neither
    both = await api.post("/md/jobs", data={"pdb_id": "1ubq"}, files={"pdb": ("a.pdb", b"ATOM")})
    assert both.status_code == 422                                                                      # both
    assert (await api.post("/md/jobs", data={"pdb_id": "1ubq", "simulation_ns": "500"})).status_code == 422


async def test_route_errors_and_auth(api, monkeypatch):
    async def down(*a, **k):
        raise md_client.MDServiceError("MD service unreachable at x")

    async def missing(jid):
        raise md_client.MDServiceError("MD service GET /jobs/x -> HTTP 404: not found")

    monkeypatch.setattr(md_client, "list_jobs", down)
    assert (await api.get("/md/jobs")).status_code == 502
    monkeypatch.setattr(md_client, "get", missing)
    assert (await api.get("/md/jobs/abcabcabcabc")).status_code == 404
    monkeypatch.setattr(settings, "api_token", "s3")
    assert (await api.get("/md/jobs")).status_code == 401
    assert (await api.get("/md/jobs", headers={"Authorization": "Bearer s3"})).status_code == 502
