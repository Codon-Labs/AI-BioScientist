"""Create a fresh Obsidian vault for OpenBioLab (docs/23-claude-code-obsidian.md).

    python orchestrator/scripts/init_vault.py ~/Documents/OpenBioLab-Vault

Makes the folder layout, a Home note, and an .obsidian/graph.json with colour groups so the
graph view is readable immediately. Safe to re-run: existing files (including your own graph
settings and notes) are never overwritten. Pure standard library + app/obsidian.py -- needs no
database. Then open the folder in Obsidian ("Open folder as vault") and point
OBSIDIAN_VAULT_PATH in .env at it.
"""
import argparse
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.obsidian import ObsidianVault  # noqa: E402


GITIGNORE = """# Obsidian's own workspace state: per-machine, not worth versioning
.obsidian/workspace*.json
.obsidian/cache
.trash/
.DS_Store
"""


def make_it_a_git_repo(root: Path) -> str:
    """Give the vault a git history from the moment it exists.

    The vault is the only copy of the knowledge graph, and it is written by an agent, so the two
    things most wanted after a bad run are 'what changed' and 'put it back'. A plain local repo
    gives both, costs nothing, and leaves pushing it somewhere off this machine as a later choice.
    """
    if not shutil.which("git"):
        return "git is not installed, so the vault has no history: install git and run this again"
    if (root / ".git").is_dir():
        return "already a git repo, left alone"
    (root / ".gitignore").write_text(GITIGNORE)
    try:
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        subprocess.run(["git", "add", "-A"], cwd=root, check=True)
        subprocess.run(["git", "-c", "user.name=openbiolab", "-c", "user.email=openbiolab@localhost",
                        "commit", "-q", "-m", "Empty vault structure"], cwd=root, check=True)
    except subprocess.CalledProcessError as exc:
        return f"git init failed ({exc}); the vault works, it just has no history"
    return "git repo initialised with the empty structure committed"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("path", help="where the vault should live (created if missing)")
    args = parser.parse_args()
    vault = ObsidianVault(args.path)
    vault.ensure_structure()
    git_note = make_it_a_git_repo(Path(vault.root))
    print(f"vault ready: {vault.root}")
    print(f"  history: {git_note}")
    for d in ("Experiments", "Papers", "KG/Entities", ".obsidian/graph.json", "Home.md"):
        print(f"  {d}")
    print("Next: open it in Obsidian, and set OBSIDIAN_VAULT_PATH=%s in .env" % vault.root)
    print("      then `git -C %s remote add origin <url>` to keep a copy off this machine --" % vault.root)
    print("      until you do, the vault exists on one laptop only.")


if __name__ == "__main__":
    main()
