"""Create a fresh Obsidian vault for OpenBioLab (docs/23-claude-code-obsidian.md).

    python orchestrator/scripts/init_vault.py ~/Documents/OpenBioLab-Vault

Makes the folder layout, a Home note, and an .obsidian/graph.json with colour groups so the
graph view is readable immediately. Safe to re-run: existing files (including your own graph
settings and notes) are never overwritten. Pure standard library + app/obsidian.py -- needs no
database. Then open the folder in Obsidian ("Open folder as vault") and point
OBSIDIAN_VAULT_PATH in .env at it.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.obsidian import ObsidianVault  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("path", help="where the vault should live (created if missing)")
    args = parser.parse_args()
    vault = ObsidianVault(args.path)
    vault.ensure_structure()
    print(f"vault ready: {vault.root}")
    for d in ("Experiments", "Papers", "KG/Entities", ".obsidian/graph.json", "Home.md"):
        print(f"  {d}")
    print("Next: open it in Obsidian, and set OBSIDIAN_VAULT_PATH=%s in .env" % vault.root)


if __name__ == "__main__":
    main()
