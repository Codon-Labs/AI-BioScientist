"""Obsidian vault writer + knowledge-graph note renderer.

docs/23-claude-code-obsidian.md. Mattermost used to be where the agent's plan,
report and audit trail landed; now they land in an Obsidian vault as linked
markdown notes, and Obsidian's graph view *is* the knowledge-graph browser:

    Experiments/<exp>/_Experiment.md        index of one investigation
    Experiments/<exp>/Turns/001-<slug>.md   one agent turn: request, plan, report, citations
    Experiments/<exp>/Conclusion.md         the /conclude synthesis
    Papers/<doi-slug>.md                    structured findings extracted from a paper
    KG/Entities/<kind>/<name>.md            one note per entity ("gene:EGFR") with every fact
                                            about it, across *all* experiments
    KG/Knowledge Graph.md                   index, counts per kind
    KG/graph.json                           the same graph as nodes/edges for tooling

Everything in this module is pure (no DB, no network): the renderers take plain
dataclasses, so they are testable in isolation. app/kg_export.py is the DB side
that builds those dataclasses.

Re-syncing never destroys what the researcher typed. Each note is
    frontmatter + a managed block between two HTML-comment markers + free text.
Only the frontmatter keys this module manages and the managed block are
rewritten; any other frontmatter key and everything below the end marker is kept.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

MANAGED_BEGIN = "<!-- openbiolab:begin (generated, edits inside this block are overwritten; write below) -->"
MANAGED_END = "<!-- openbiolab:end -->"
FREE_TEXT_STUB = "\n## My notes\n\n"

# Entity kinds get a folder and a graph-view colour; unknown kinds fall back to "concept".
KNOWN_KINDS = ("gene", "protein", "compound", "disease", "pathway", "organism", "variant", "target", "cell", "concept")


# ---------------------------------------------------------------- paths / links

def commit_snapshot(root: "str | Path", message: str) -> str:
    """Commit whatever the agent just wrote into the vault, if the vault is a git repo.

    The vault is the only copy of the knowledge graph and it is rewritten by an agent, so the two
    questions after a bad run are "what changed" and "put it back". A commit per sync answers both.

    Quiet by contract: a vault without git, a missing git binary or a failed commit must never break
    a finished agent run, so every path returns a string and nothing raises. Bind-mounted vaults are
    owned by a different uid inside the container, hence the explicit safe.directory.
    """
    root = Path(root)
    if not (root / ".git").is_dir():
        return "not a git repo, nothing recorded"
    git = shutil.which("git")
    if not git:
        return "git is not installed in this environment"
    base = [git, "-c", f"safe.directory={root}", "-c", "user.name=openbiolab",
            "-c", "user.email=openbiolab@localhost", "-C", str(root)]
    try:
        subprocess.run([*base, "add", "-A"], check=True, capture_output=True, timeout=120)
        if not subprocess.run([*base, "diff", "--cached", "--quiet"], capture_output=True, timeout=60).returncode:
            return "no change since the last snapshot"
        subprocess.run([*base, "commit", "-q", "-m", message[:200]], check=True, capture_output=True, timeout=120)
        rev = subprocess.run([*base, "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=60)
        return f"committed {rev.stdout.strip()}"
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as exc:
        return f"snapshot failed, vault contents are untouched: {type(exc).__name__}"


def slugify(text: str, max_len: int = 60) -> str:
    """Filesystem- and wikilink-safe slug. Keeps unicode letters transliterated
    to ASCII, never returns an empty string."""
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r"[^A-Za-z0-9._+-]+", "-", text).strip("-._")
    text = re.sub(r"-{2,}", "-", text)
    return (text[:max_len].rstrip("-._") or "untitled")


def split_entity_ref(ref: str) -> tuple[str, str]:
    """'gene:EGFR' -> ('gene', 'EGFR'); a bare 'EGFR' -> ('concept', 'EGFR')."""
    ref = (ref or "").strip()
    if ":" in ref:
        kind, ident = ref.split(":", 1)
        kind = slugify(kind.lower(), 24)
        if kind not in KNOWN_KINDS:
            kind = kind or "concept"
        return kind, ident.strip() or ref
    return "concept", ref or "unnamed"


def entity_path(ref: str) -> str:
    kind, ident = split_entity_ref(ref)
    return f"KG/Entities/{kind}/{slugify(ident, 80)}"


def paper_path(doi: str) -> str:
    return f"Papers/{slugify(doi.replace('/', '_'), 90)}"


def link(path: str, alias: str | None = None) -> str:
    """Obsidian wikilink. `path` has no .md extension. '|' and ']' are stripped from aliases."""
    if alias is None:
        return f"[[{path}]]"
    alias = re.sub(r"[|\]\[]", " ", alias).strip()
    return f"[[{path}|{alias}]]"


def entity_link(ref: str) -> str:
    return link(entity_path(ref), split_entity_ref(ref)[1])


# ---------------------------------------------------------------- frontmatter

def _yaml_scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return str(v)
    if isinstance(v, datetime):
        return json.dumps(v.isoformat())
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_yaml_scalar(x) for x in v) + "]"
    return json.dumps(str(v), ensure_ascii=False)  # a JSON string is a valid YAML double-quoted scalar


def render_frontmatter(data: dict) -> list[str]:
    return [f"{k}: {_yaml_scalar(v)}" for k, v in data.items()]


def _split_note(text: str) -> tuple[list[str], str]:
    """-> (frontmatter lines without the --- fences, remainder). No frontmatter -> ([], text)."""
    if not text.startswith("---\n"):
        return [], text
    end = text.find("\n---", 4)
    if end == -1:
        return [], text
    fm = text[4:end].splitlines()
    rest = text[end + 4:]
    return fm, rest.lstrip("\n") if rest.startswith("\n") else rest


def _group_frontmatter(lines: list[str]) -> dict[str, list[str]]:
    """Top-level key -> its raw lines (a key plus any indented/list continuation lines)."""
    groups: dict[str, list[str]] = {}
    current = None
    for line in lines:
        m = re.match(r"^([A-Za-z0-9_-][A-Za-z0-9_ -]*):(.*)$", line)
        if m and not line.startswith((" ", "\t", "-")):
            current = m.group(1).strip()
            groups[current] = [line]
        elif current is not None:
            groups[current].append(line)
    return groups


# ---------------------------------------------------------------- the vault

class VaultPathError(ValueError):
    pass


class ObsidianVault:
    def __init__(self, root: str | Path):
        self.root = Path(root).expanduser().resolve()

    # -- structure
    def ensure_structure(self) -> None:
        for d in ("Experiments", "Papers", "KG/Entities", ".obsidian"):
            (self.root / d).mkdir(parents=True, exist_ok=True)
        graph_cfg = self.root / ".obsidian" / "graph.json"
        if not graph_cfg.exists():
            graph_cfg.write_text(json.dumps(default_graph_config(), indent=2))
        home = self.root / "Home.md"
        if not home.exists():
            self.write_note("Home", {"type": "home"}, render_home())

    def _abs(self, note_path: str) -> Path:
        rel = note_path[:-3] if note_path.endswith(".md") else note_path
        p = (self.root / f"{rel}.md").resolve()
        if self.root != p and self.root not in p.parents:
            raise VaultPathError(f"note path escapes the vault: {note_path!r}")
        return p

    # -- read
    def exists(self, note_path: str) -> bool:
        return self._abs(note_path).is_file()

    def read_note(self, note_path: str) -> str | None:
        p = self._abs(note_path)
        return p.read_text(encoding="utf-8") if p.is_file() else None

    def list_notes(self, prefix: str = "") -> list[str]:
        base = (self.root / prefix).resolve() if prefix else self.root
        if self.root != base and self.root not in base.parents:
            raise VaultPathError(f"prefix escapes the vault: {prefix!r}")
        if not base.exists():
            return []
        return sorted(
            str(p.relative_to(self.root))[:-3] for p in base.rglob("*.md") if ".obsidian" not in p.parts
        )

    def search(self, query: str, limit: int = 20) -> list[dict]:
        """Case-insensitive substring search over note names and bodies."""
        q = query.lower().strip()
        if not q:
            return []
        hits = []
        for note in self.list_notes():
            text = self.read_note(note) or ""
            idx = text.lower().find(q)
            if idx == -1 and q not in note.lower():
                continue
            start = max(0, idx - 80) if idx != -1 else 0
            snippet = text[start:start + 240].replace("\n", " ").strip()
            hits.append({"path": note, "snippet": snippet})
            if len(hits) >= limit:
                break
        return hits

    # -- write
    def write_note(self, note_path: str, frontmatter: dict, managed_body: str) -> Path:
        """Create or update a note. Rewrites the managed frontmatter keys and the
        managed block; keeps unmanaged frontmatter keys and all free text."""
        p = self._abs(note_path)
        p.parent.mkdir(parents=True, exist_ok=True)

        free_text = FREE_TEXT_STUB
        kept_fm: list[str] = []
        if p.is_file():
            old = p.read_text(encoding="utf-8")
            old_fm, old_rest = _split_note(old)
            groups = _group_frontmatter(old_fm)
            for key, lines in groups.items():
                if key not in frontmatter:
                    kept_fm.extend(lines)
            if MANAGED_END in old_rest:
                free_text = old_rest.split(MANAGED_END, 1)[1]
                if not free_text.strip():
                    free_text = FREE_TEXT_STUB
            elif old_rest.strip():
                # a note that pre-existed without our markers: never clobber it
                free_text = "\n## Existing content\n\n" + old_rest.strip() + "\n"

        fm_lines = render_frontmatter({"openbiolab": True, **frontmatter}) + kept_fm
        text = "\n".join(["---", *fm_lines, "---", MANAGED_BEGIN, managed_body.rstrip(), MANAGED_END]) + free_text
        if not text.endswith("\n"):
            text += "\n"
        _atomic_write(p, text)
        return p

    def write_json(self, rel: str, data) -> Path:
        p = (self.root / rel).resolve()
        if self.root not in p.parents:
            raise VaultPathError(f"path escapes the vault: {rel!r}")
        p.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write(p, json.dumps(data, indent=2, ensure_ascii=False))
        return p


def _atomic_write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def default_graph_config() -> dict:
    """Colour groups so the graph view is readable the moment the vault opens."""
    def grp(query: str, rgb: int) -> dict:
        return {"query": query, "color": {"a": 1, "rgb": rgb}}
    return {
        "showTags": False, "showAttachments": False, "hideUnresolved": False, "showOrphans": True,
        "colorGroups": [
            grp("path:Experiments", 0x7C5CFF),
            grp("path:Papers", 0xF5A623),
            grp("path:KG/Entities/gene", 0x2ECC71),
            grp("path:KG/Entities/protein", 0x1ABC9C),
            grp("path:KG/Entities/compound", 0xE74C3C),
            grp("path:KG/Entities/disease", 0xE67E22),
            grp("path:KG/Entities/pathway", 0x3498DB),
            grp("path:KG/Entities/organism", 0x95A5A6),
            grp("path:KG/Entities", 0xBDC3C7),
        ],
        "collapse-color-groups": False, "collapse-filter": True, "search": "", "scale": 1, "close": True,
    }


# ---------------------------------------------------------------- views (inputs to the renderers)

@dataclass
class CitationView:
    label: str
    record_ref: str


@dataclass
class FactView:
    entity_ref: str
    statement: str


@dataclass
class TurnView:
    index: int
    task_id: str
    request: str
    plan: str | None
    body: str
    provenance: str
    requires_review: bool
    tool_names: list[str]
    citations: list[CitationView]
    facts: list[FactView]
    created_at: datetime | None = None
    benchmark: dict | None = None  # {"confirmatory": n, "novel": n, "contradictory": n}

    @property
    def note_path_suffix(self) -> str:
        first = re.sub(r"\s+", " ", self.request).strip()
        return f"{self.index:03d}-{slugify(first, 40)}"


@dataclass
class PaperView:
    doi: str
    title: str | None
    claims: list[dict] = field(default_factory=list)  # [{"claim": str, "support": str}]
    methods_summary: str | None = None
    key_results: str | None = None
    limitations: str | None = None


@dataclass
class ExperimentView:
    id: str
    name: str | None
    slug: str
    question: str | None
    status: str
    created_at: datetime | None
    closed_at: datetime | None
    turns: list[TurnView] = field(default_factory=list)
    papers: list[PaperView] = field(default_factory=list)
    conclusion_md: str | None = None

    @property
    def title(self) -> str:
        return self.name or self.question or "Untitled experiment"

    @property
    def folder(self) -> str:
        return f"Experiments/{self.slug}"

    @property
    def index_path(self) -> str:
        return f"{self.folder}/_Experiment"

    def turn_path(self, t: TurnView) -> str:
        return f"{self.folder}/Turns/{t.note_path_suffix}"


@dataclass
class EntityFact:
    statement: str
    experiment_slug: str
    experiment_title: str
    turn_path: str | None
    created_at: datetime | None = None


@dataclass
class EntityView:
    ref: str
    facts: list[EntityFact]
    related: dict[str, int]  # other entity_ref -> number of responses they co-occur in
    experiments: dict[str, str]  # experiment slug -> title


# ---------------------------------------------------------------- renderers

def _quote(text: str) -> str:
    return "\n".join("> " + ln if ln.strip() else ">" for ln in text.strip().splitlines())


def render_home() -> str:
    return "\n".join([
        "# OpenBioLab vault",
        "",
        "Written by the OpenBioLab orchestrator, driven from Claude Code.",
        "",
        "- [[KG/Knowledge Graph|Knowledge graph index]] -- open the **graph view** to browse it",
        "- `Experiments/` -- one folder per investigation, one note per agent turn",
        "- `Papers/` -- structured findings extracted from papers the agent read",
        "- `KG/Entities/` -- one note per gene / compound / disease / ..., aggregated across experiments",
        "",
        "Text above the *openbiolab:end* marker in any generated note is regenerated on every sync; "
        "write your own notes below it and they are kept.",
    ])


def render_turn(exp: ExperimentView, t: TurnView) -> tuple[dict, str]:
    fm = {
        "type": "turn", "experiment": exp.id, "task": t.task_id, "turn": t.index,
        "provenance": t.provenance, "requires_expert_review": t.requires_review,
        "tools": t.tool_names, "created": t.created_at,
    }
    out = [f"# Turn {t.index}: {re.sub(chr(10), ' ', t.request).strip()[:90]}", "",
           f"Part of {link(exp.index_path, exp.title)}.", ""]
    if t.requires_review:
        out += ["> [!warning] Requires expert review", "> A cited source is flagged as needing expert sign-off.", ""]
    out += ["## Request", "", _quote(t.request), ""]
    if t.plan:
        out += ["## Plan", "", t.plan.strip(), ""]
    out += ["## Report", "", f"*Provenance: `{t.provenance}`*", "", t.body.strip(), ""]
    if t.benchmark:
        out += ["## Against prior knowledge", "",
                f"{t.benchmark.get('confirmatory', 0)} confirmatory, {t.benchmark.get('novel', 0)} novel, "
                f"{t.benchmark.get('contradictory', 0)} contradictory.", ""]
    if t.citations:
        out += ["## Citations", ""]
        for c in t.citations:
            out.append(f"- {c.label} -- `{c.record_ref}`")
        out.append("")
    if t.facts:
        out += ["## Entities and facts recorded", ""]
        for f in t.facts:
            out.append(f"- {entity_link(f.entity_ref)} -- {f.statement}")
        out.append("")
    if t.tool_names:
        out += ["## Tools used", "", ", ".join(f"`{n}`" for n in t.tool_names), ""]
    return fm, "\n".join(out)


def render_experiment(exp: ExperimentView, entity_refs: list[str]) -> tuple[dict, str]:
    fm = {
        "type": "experiment", "experiment": exp.id, "title": exp.title, "status": exp.status,
        "question": exp.question, "created": exp.created_at, "closed": exp.closed_at,
        "turns": len(exp.turns), "papers": len(exp.papers), "entities": len(entity_refs),
    }
    out = [f"# {exp.title}", ""]
    if exp.question:
        out += [_quote(exp.question), ""]
    out += [f"Status: **{exp.status}**", ""]
    if exp.conclusion_md:
        out += [f"Conclusion: {link(exp.folder + '/Conclusion', 'read the conclusion')}", ""]
    out += ["## Turns", ""]
    if exp.turns:
        for t in exp.turns:
            first = re.sub(r"\s+", " ", t.request).strip()[:80]
            out.append(f"{t.index}. {link(exp.turn_path(t), first)} -- `{t.provenance}`")
    else:
        out.append("_No turns yet._")
    out.append("")
    if exp.papers:
        out += ["## Papers read", ""]
        for p in exp.papers:
            out.append(f"- {link(paper_path(p.doi), p.title or p.doi)}")
        out.append("")
    if entity_refs:
        out += ["## Entities", ""]
        by_kind: dict[str, list[str]] = {}
        for ref in entity_refs:
            by_kind.setdefault(split_entity_ref(ref)[0], []).append(ref)
        for kind in sorted(by_kind):
            out.append(f"**{kind}**: " + ", ".join(entity_link(r) for r in sorted(by_kind[kind])))
        out.append("")
    return fm, "\n".join(out)


def render_conclusion(exp: ExperimentView) -> tuple[dict, str]:
    fm = {"type": "conclusion", "experiment": exp.id}
    body = f"Part of {link(exp.index_path, exp.title)}.\n\n{(exp.conclusion_md or '').strip()}"
    return fm, body


def render_paper(p: PaperView, experiments: dict[str, str]) -> tuple[dict, str]:
    fm = {"type": "paper", "doi": p.doi, "title": p.title}
    out = [f"# {p.title or p.doi}", "", f"DOI: [{p.doi}](https://doi.org/{p.doi})", ""]
    if experiments:
        out += ["Read in: " + ", ".join(link(f"Experiments/{s}/_Experiment", t) for s, t in sorted(experiments.items())), ""]
    if p.claims:
        out += ["## Claims", ""]
        for c in p.claims:
            out.append(f"- {c.get('claim', '').strip()}")
            if c.get("support"):
                out.append(f"  - *support:* {str(c['support']).strip()}")
        out.append("")
    for heading, val in (("Methods", p.methods_summary), ("Key results", p.key_results), ("Limitations", p.limitations)):
        if val:
            out += [f"## {heading}", "", str(val).strip(), ""]
    return fm, "\n".join(out)


def render_entity(e: EntityView) -> tuple[dict, str]:
    kind, ident = split_entity_ref(e.ref)
    fm = {"type": "entity", "kind": kind, "ref": e.ref, "name": ident,
          "facts": len(e.facts), "experiments": len(e.experiments)}
    out = [f"# {ident}", "", f"`{e.ref}` -- a **{kind}**.", ""]
    out += ["## Facts", ""]
    for f in sorted(e.facts, key=lambda x: (x.created_at is None, x.created_at)):
        src = link(f.turn_path, f.experiment_title) if f.turn_path else link(f"Experiments/{f.experiment_slug}/_Experiment", f.experiment_title)
        out.append(f"- {f.statement} _(from {src})_")
    out.append("")
    if e.related:
        out += ["## Related entities", ""]
        for ref, n in sorted(e.related.items(), key=lambda kv: (-kv[1], kv[0])):
            out.append(f"- {entity_link(ref)} ({n})")
        out.append("")
    if e.experiments:
        out += ["## Seen in experiments", ""]
        for slug, title in sorted(e.experiments.items()):
            out.append(f"- {link(f'Experiments/{slug}/_Experiment', title)}")
        out.append("")
    return fm, "\n".join(out)


def render_kg_index(entity_counts: dict[str, int], experiments: list[ExperimentView]) -> tuple[dict, str]:
    """`entity_counts`: entity_ref -> number of facts."""
    by_kind: dict[str, list[str]] = {}
    for ref in entity_counts:
        by_kind.setdefault(split_entity_ref(ref)[0], []).append(ref)
    fm = {"type": "kg-index", "entities": len(entity_counts), "experiments": len(experiments)}
    out = ["# Knowledge graph", "",
           f"{len(entity_counts)} entities across {len(experiments)} experiments. "
           "Open Obsidian's **graph view** (Ctrl/Cmd+G); colours are preset per entity kind.", "",
           "## Experiments", ""]
    for x in sorted(experiments, key=lambda x: x.title.lower()):
        out.append(f"- {link(x.index_path, x.title)} ({x.status}, {len(x.turns)} turns)")
    out.append("")
    for kind in sorted(by_kind):
        out += [f"## {kind} ({len(by_kind[kind])})", ""]
        for ref in sorted(by_kind[kind], key=lambda r: (-entity_counts[r], r)):
            out.append(f"- {entity_link(ref)} -- {entity_counts[ref]} fact(s)")
        out.append("")
    return fm, "\n".join(out)


def build_graph_json(entity_counts: dict[str, int], related: dict[str, dict[str, int]],
                     experiments: list[ExperimentView]) -> dict:
    """Machine-readable twin of the vault's link structure. `related`:
    entity_ref -> {other_ref: co-occurrence count} (symmetric)."""
    nodes, edges = [], []
    seen: set[str] = set()

    def node(nid: str, ntype: str, label: str, path: str, **extra) -> None:
        if nid not in seen:
            seen.add(nid)
            nodes.append({"id": nid, "type": ntype, "label": label, "path": path, **extra})

    for x in experiments:
        node(f"experiment:{x.id}", "experiment", x.title, x.index_path)
        for t in x.turns:
            node(f"turn:{t.task_id}", "turn", f"Turn {t.index}", x.turn_path(t))
            edges.append({"source": f"experiment:{x.id}", "target": f"turn:{t.task_id}", "type": "has_turn"})
            for f in t.facts:
                edges.append({"source": f"turn:{t.task_id}", "target": f"entity:{f.entity_ref}", "type": "records",
                              "statement": f.statement})
        for p in x.papers:
            node(f"paper:{p.doi}", "paper", p.title or p.doi, paper_path(p.doi))
            edges.append({"source": f"experiment:{x.id}", "target": f"paper:{p.doi}", "type": "read"})
    for ref, n_facts in entity_counts.items():
        kind, ident = split_entity_ref(ref)
        node(f"entity:{ref}", kind, ident, entity_path(ref), facts=n_facts)
    done: set[tuple[str, str]] = set()
    for ref, others in related.items():
        for other, n in others.items():
            pair = tuple(sorted((ref, other)))
            if pair not in done:
                done.add(pair)
                edges.append({"source": f"entity:{pair[0]}", "target": f"entity:{pair[1]}", "type": "co_occurs", "weight": n})
    return {"nodes": nodes, "edges": edges}
