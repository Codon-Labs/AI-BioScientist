"""A real Open Targets MCP tool, built the same way as
app/tools/pubmed.py and app/tools/chembl.py: in-process via the Claude
Agent SDK's @tool/create_sdk_mcp_server, hitting Open Targets' free
public GraphQL API directly -- no separate server process, no auth.

Two tools: search_entities (find a target by gene symbol, get its
Ensembl ID) and get_target_disease_associations (genetic-evidence-backed
disease associations for a target, with scores) -- covers the
target-identification-and-validation path that's the highest-value
Open Targets use case in the research report.
"""
from typing import Any

import httpx

from claude_agent_sdk import create_sdk_mcp_server, tool

OT_URL = "https://api.platform.opentargets.org/api/v4/graphql"


async def _graphql(query: str, variables: dict) -> dict:
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(OT_URL, json={"query": query, "variables": variables})
        resp.raise_for_status()
        data = resp.json()
        if "errors" in data:
            raise RuntimeError(f"Open Targets GraphQL error: {data['errors']}")
        return data["data"]


@tool(
    "search_entities",
    "Search Open Targets for a target (gene) by symbol or name. Returns "
    "the Ensembl gene ID needed for further Open Targets lookups -- use "
    "this ID as the citable record reference, never invent one.",
    {"query": str, "max_results": int},
)
async def search_entities(args: dict[str, Any]) -> dict[str, Any]:
    max_results = min(int(args.get("max_results", 5)), 15)
    data = await _graphql(
        "query($q: String!) { search(queryString: $q, entityNames: [\"target\"]) "
        "{ hits { id name entity } } }",
        {"q": args["query"]},
    )
    hits = data["search"]["hits"][:max_results]
    if not hits:
        return {"content": [{"type": "text", "text": f"No Open Targets entities found for {args['query']!r}."}]}
    lines = [f"- Ensembl ID {h['id']}: {h['name']} ({h['entity']})" for h in hits]
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


@tool(
    "get_target_disease_associations",
    "Given an Ensembl gene ID (from search_entities), return Open "
    "Targets' genetic-evidence-backed disease associations, ranked by "
    "score. Use the disease IDs/names and scores this returns as citable "
    "facts -- never state an association or score this tool didn't "
    "return.",
    {"ensembl_id": str, "max_results": int},
)
async def get_target_disease_associations(args: dict[str, Any]) -> dict[str, Any]:
    max_results = min(int(args.get("max_results", 10)), 25)
    data = await _graphql(
        "query($id: String!, $size: Int!) { target(ensemblId: $id) { id approvedSymbol "
        "associatedDiseases(page: {index: 0, size: $size}) { count rows { disease { id name } score } } } }",
        {"id": args["ensembl_id"], "size": max_results},
    )
    target = data.get("target")
    if target is None:
        return {"content": [{"type": "text", "text": f"No Open Targets record found for Ensembl ID {args['ensembl_id']!r}."}]}

    assoc = target["associatedDiseases"]
    lines = [
        f"Disease associations for {target['approvedSymbol']} ({target['id']}) "
        f"({assoc['count']} total, showing {len(assoc['rows'])}):"
    ]
    for row in assoc["rows"]:
        lines.append(f"- {row['disease']['name']} ({row['disease']['id']}): association score {row['score']:.3f}")
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


@tool(
    "search_diseases",
    "Search Open Targets for a disease or phenotype by name. Returns its "
    "EFO/MONDO ID, which get_disease_target_associations needs. Use the "
    "returned ID as the citable record reference, never invent one.",
    {"query": str, "max_results": int},
)
async def search_diseases(args: dict[str, Any]) -> dict[str, Any]:
    max_results = min(int(args.get("max_results", 5)), 15)
    data = await _graphql(
        "query($q: String!) { search(queryString: $q, entityNames: [\"disease\"]) "
        "{ hits { id name entity } } }",
        {"q": args["query"]},
    )
    hits = data["search"]["hits"][:max_results]
    if not hits:
        return {"content": [{"type": "text", "text": f"No Open Targets diseases found for {args['query']!r}."}]}
    lines = [f"- {h['id']}: {h['name']}" for h in hits]
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


@tool(
    "get_disease_target_associations",
    "Given a disease ID (EFO/MONDO, from search_diseases), return the "
    "targets Open Targets associates with it, ranked by overall "
    "association score, with the score broken down by evidence type "
    "(genetic_association, genetic_literature, somatic_mutation, clinical, "
    "affected_pathway, rna_expression, literature, animal_model; `clinical` "
    "is drug/clinical-trial evidence, absent when no drug is known). Scores "
    "are printed to 3 decimals: apply thresholds to them exactly as printed "
    "(0.496 is below 0.5). This is the full ranked "
    "list, not a sample: `count` is the total, page through it with "
    "page_index (0-based) and page_size (max 100). A target with strong "
    "genetic evidence but no clinical score is a candidate whitespace. "
    "Cite only targets, IDs and scores this tool returned.",
    {"efo_id": str, "page_index": int, "page_size": int},
)
async def get_disease_target_associations(args: dict[str, Any]) -> dict[str, Any]:
    size = max(1, min(int(args.get("page_size", 25)), 100))
    index = max(0, int(args.get("page_index", 0)))
    data = await _graphql(
        "query($id: String!, $i: Int!, $s: Int!) { disease(efoId: $id) { id name "
        "associatedTargets(page: {index: $i, size: $s}) { count rows { "
        "target { id approvedSymbol } score datatypeScores { id score } } } } }",
        {"id": args["efo_id"], "i": index, "s": size},
    )
    disease = data.get("disease")
    if disease is None:
        return {"content": [{"type": "text", "text": f"No Open Targets record found for disease ID {args['efo_id']!r}."}]}

    assoc = disease["associatedTargets"]
    first = index * size + 1
    lines = [
        f"Targets associated with {disease['name']} ({disease['id']}): {assoc['count']} total, "
        f"showing ranks {first}-{first + len(assoc['rows']) - 1} by overall association score:"
    ]
    for rank, row in enumerate(assoc["rows"], start=first):
        parts = ", ".join(
            f"{d['id']} {d['score']:.3f}" for d in sorted(row["datatypeScores"], key=lambda d: -d["score"])
        )
        lines.append(
            f"{rank}. {row['target']['approvedSymbol']} ({row['target']['id']}): "
            f"score {row['score']:.3f} [{parts or 'no evidence breakdown'}]"
        )
    if first + len(assoc["rows"]) - 1 < assoc["count"]:
        lines.append(f"(more: call again with page_index {index + 1})")
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


def build_open_targets_mcp_server():
    return create_sdk_mcp_server(
        name="open_targets",
        tools=[search_entities, get_target_disease_associations, search_diseases, get_disease_target_associations],
    )
