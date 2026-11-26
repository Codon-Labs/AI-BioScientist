"""The vault must accumulate a git history on its own.

It is the only copy of the knowledge graph and an agent rewrites it, so every sync takes a snapshot.
The contract is that it is quiet: no git, no repo or a failed commit must never break a finished run.
"""
import subprocess
from pathlib import Path

from app.obsidian import commit_snapshot


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "vault"
    (root / "KG").mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=root, check=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q",
                    "--allow-empty", "-m", "init"], cwd=root, check=True)
    return root


def _log(root: Path) -> list[str]:
    out = subprocess.run(["git", "log", "--format=%s"], cwd=root, capture_output=True, text=True, check=True)
    return out.stdout.strip().splitlines()


def test_a_sync_is_committed(tmp_path):
    root = _repo(tmp_path)
    (root / "KG" / "graph.json").write_text('{"nodes": []}')
    note = commit_snapshot(root, "experiment abc: vault sync")
    assert note.startswith("committed"), note
    assert _log(root)[0] == "experiment abc: vault sync"


def test_an_unchanged_vault_makes_no_commit(tmp_path):
    root = _repo(tmp_path)
    (root / "KG" / "graph.json").write_text("{}")
    commit_snapshot(root, "first")
    before = _log(root)
    assert commit_snapshot(root, "second") == "no change since the last snapshot"
    assert _log(root) == before, "an unchanged vault must not grow the history"


def test_a_vault_without_git_is_left_alone(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    assert commit_snapshot(plain, "x") == "not a git repo, nothing recorded"
    assert not (plain / ".git").exists()


def test_a_missing_vault_path_does_not_raise(tmp_path):
    assert "not a git repo" in commit_snapshot(tmp_path / "nope", "x")
