"""Tiny append-only event log per experiment (<experiment folder>/events.jsonl).

The agent's plan used to be posted into a Mattermost thread the moment the
planner produced it, and nothing persisted it. Now every progress event -- the
stated plan, stage changes, errors -- is appended here, so
  * GET /tasks/{id} can report live progress while a turn is still running,
  * app/kg_export.py can put the plan into the turn's vault note.

One JSON object per line; safe to read while another turn is appending.
"""
import json
import threading
from datetime import datetime, timezone
from pathlib import Path

_lock = threading.Lock()
EVENTS_FILE = "events.jsonl"


def append_event(folder: str | Path, kind: str, task_id, text: str = "", **extra) -> None:
    path = Path(folder) / EVENTS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "type": kind, "task_id": str(task_id), "text": text, **extra}
    line = json.dumps(rec, ensure_ascii=False) + "\n"
    with _lock, path.open("a", encoding="utf-8") as f:
        f.write(line)


def read_events(folder: str | Path, task_id=None) -> list[dict]:
    path = Path(folder) / EVENTS_FILE
    if not path.is_file():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue  # a half-written trailing line
        if task_id is None or rec.get("task_id") == str(task_id):
            events.append(rec)
    return events


def read_plans(folder: str | Path) -> dict[str, str]:
    """task_id -> the last plan text recorded for that task."""
    return {e["task_id"]: e["text"] for e in read_events(folder) if e.get("type") == "plan"}
