"""app/obsidian.py -- pure (no DB, no network), so these run anywhere."""
import json
from datetime import datetime, timezone

import pytest

from app import obsidian as ob


def _turn(i=1, request="What does EGFR do in lung cancer?", **kw):
    base = dict(
        index=i, task_id=f"task-{i}", request=request, plan="1. search PubMed", body="EGFR drives growth.",
        provenance="grounded", requires_review=False, tool_names=["pubmed"],
        citations=[ob.CitationView("[PubMed 123]", "pubmed:123")],
        facts=[ob.FactView("gene:EGFR", "EGFR is mutated in NSCLC.")],
        created_at=datetime(2026, 11, 24, tzinfo=timezone.utc),
    )
    base.update(kw)
    return ob.TurnView(**base)


def _exp(**kw):
    base = dict(id="exp-1", name="EGFR landscape", slug="egfr-landscape-abc123", question="Is EGFR druggable?",
                status="active", created_at=None, closed_at=None, turns=[_turn()])
    base.update(kw)
    return ob.ExperimentView(**base)


# ---- slugs, refs, links

def test_slugify_is_filesystem_safe_and_never_empty():
    assert ob.slugify("KRAS G12C / covalent?") == "KRAS-G12C-covalent"
    assert ob.slugify("///") == "untitled"
    assert ob.slugify("Café ß") == "Cafe"
    assert len(ob.slugify("x" * 500, 40)) <= 40


def test_entity_ref_split_and_paths():
    assert ob.split_entity_ref("gene:EGFR") == ("gene", "EGFR")
    assert ob.split_entity_ref("EGFR") == ("concept", "EGFR")
    assert ob.entity_path("compound:CHEMBL25") == "KG/Entities/compound/CHEMBL25"
    assert ob.entity_path("gene:../../etc/passwd").startswith("KG/Entities/gene/")
    assert ".." not in ob.entity_path("gene:../../etc/passwd")


def test_link_strips_alias_breakers():
    assert ob.link("A/B", "x|y]") == "[[A/B|x y]]"
    assert ob.link("A/B") == "[[A/B]]"


# ---- vault write semantics

def test_write_and_read_roundtrip(tmp_path):
    v = ob.ObsidianVault(tmp_path)
    v.write_note("Experiments/e/_Experiment", {"type": "experiment", "title": 'He said "hi"'}, "# Body")
    text = v.read_note("Experiments/e/_Experiment")
    assert text.startswith("---\n")
    assert 'title: "He said \\"hi\\""' in text
    assert ob.MANAGED_BEGIN in text and ob.MANAGED_END in text and "# Body" in text
    assert "## My notes" in text


def test_resync_keeps_user_text_and_user_frontmatter(tmp_path):
    v = ob.ObsidianVault(tmp_path)
    v.write_note("N", {"type": "t", "status": "active"}, "old body")
    p = tmp_path / "N.md"
    p.write_text(p.read_text().replace("status:", "mytag: keepme\nstatus:", 1) + "\nMY OWN THOUGHTS\n")
    v.write_note("N", {"type": "t", "status": "closed"}, "new body")
    text = p.read_text()
    assert "new body" in text and "old body" not in text
    assert "MY OWN THOUGHTS" in text
    assert "mytag: keepme" in text
    assert 'status: "closed"' in text and 'status: "active"' not in text


def test_existing_note_without_markers_is_never_clobbered(tmp_path):
    (tmp_path / "Papers").mkdir()
    (tmp_path / "Papers" / "x.md").write_text("# my hand written note\n\nimportant\n")
    ob.ObsidianVault(tmp_path).write_note("Papers/x", {"type": "paper"}, "generated")
    text = (tmp_path / "Papers" / "x.md").read_text()
    assert "generated" in text and "important" in text and "Existing content" in text


def test_paths_cannot_escape_the_vault(tmp_path):
    v = ob.ObsidianVault(tmp_path / "vault")
    for bad in ("../outside", "a/../../outside", "/etc/passwd"):
        with pytest.raises(ob.VaultPathError):
            v.write_note(bad, {}, "x")
    with pytest.raises(ob.VaultPathError):
        v.list_notes("../")
    assert not (tmp_path / "outside.md").exists()


def test_ensure_structure_is_idempotent_and_keeps_user_graph_config(tmp_path):
    v = ob.ObsidianVault(tmp_path)
    v.ensure_structure()
    cfg = tmp_path / ".obsidian" / "graph.json"
    assert json.loads(cfg.read_text())["colorGroups"]
    cfg.write_text('{"mine": true}')
    v.ensure_structure()
    assert json.loads(cfg.read_text()) == {"mine": True}
    assert (tmp_path / "Home.md").exists()


def test_search_and_list(tmp_path):
    v = ob.ObsidianVault(tmp_path)
    v.write_note("KG/Entities/gene/EGFR", {"type": "entity"}, "EGFR is a receptor tyrosine kinase")
    v.write_note("KG/Entities/gene/KRAS", {"type": "entity"}, "KRAS is a GTPase")
    assert v.list_notes("KG/Entities/gene") == ["KG/Entities/gene/EGFR", "KG/Entities/gene/KRAS"]
    hits = v.search("tyrosine")
    assert [h["path"] for h in hits] == ["KG/Entities/gene/EGFR"]
    assert v.search("") == []


# ---- renderers

def test_turn_note_links_entities_and_shows_review_flag():
    exp = _exp()
    fm, body = ob.render_turn(exp, _turn(requires_review=True))
    assert fm["requires_expert_review"] is True and fm["provenance"] == "grounded"
    assert "[[Experiments/egfr-landscape-abc123/_Experiment|EGFR landscape]]" in body
    assert "[[KG/Entities/gene/EGFR|EGFR]]" in body
    assert "Requires expert review" in body
    assert "pubmed:123" in body


def test_experiment_index_lists_turns_papers_and_entities():
    exp = _exp(papers=[ob.PaperView("10.1/abc", "A paper")], conclusion_md="Done.")
    fm, body = ob.render_experiment(exp, ["gene:EGFR", "compound:CHEMBL25"])
    assert fm["turns"] == 1 and fm["entities"] == 2
    assert "[[Experiments/egfr-landscape-abc123/Turns/001-What-does-EGFR-do-in-lung-cancer|" in body
    assert "[[Papers/10.1_abc|A paper]]" in body
    assert "**gene**: [[KG/Entities/gene/EGFR|EGFR]]" in body
    assert "Conclusion.md" not in body and "/Conclusion|" in body


def test_entity_note_aggregates_facts_across_experiments():
    e = ob.EntityView(
        "gene:EGFR",
        facts=[ob.EntityFact("Fact A", "e1", "Exp one", "Experiments/e1/Turns/001-x"),
               ob.EntityFact("Fact B", "e2", "Exp two", None)],
        related={"compound:CHEMBL25": 3, "gene:KRAS": 1},
        experiments={"e1": "Exp one", "e2": "Exp two"},
    )
    fm, body = ob.render_entity(e)
    assert fm["facts"] == 2 and fm["experiments"] == 2
    assert "Fact A _(from [[Experiments/e1/Turns/001-x|Exp one]])_" in body
    assert "Fact B _(from [[Experiments/e2/_Experiment|Exp two]])_" in body
    assert body.index("CHEMBL25") < body.index("KRAS")  # most co-occurring first


def test_graph_json_has_each_cooccurrence_edge_once():
    counts = {"gene:EGFR": 2, "gene:KRAS": 1}
    related = {"gene:EGFR": {"gene:KRAS": 2}, "gene:KRAS": {"gene:EGFR": 2}}
    g = ob.build_graph_json(counts, related, [_exp()])
    co = [x for x in g["edges"] if x["type"] == "co_occurs"]
    assert len(co) == 1 and co[0]["weight"] == 2
    ids = {n["id"] for n in g["nodes"]}
    assert {"entity:gene:EGFR", "entity:gene:KRAS", "experiment:exp-1", "turn:task-1"} <= ids
    assert next(n for n in g["nodes"] if n["id"] == "entity:gene:EGFR")["facts"] == 2
    json.dumps(g)  # serializable


def test_kg_index_counts():
    fm, body = ob.render_kg_index({"gene:EGFR": 3, "gene:KRAS": 5, "compound:X": 1}, [_exp()])
    assert fm["entities"] == 3 and "## gene (2)" in body and "## compound (1)" in body
    assert body.index("[[KG/Entities/gene/KRAS") < body.index("[[KG/Entities/gene/EGFR")  # most facts first
