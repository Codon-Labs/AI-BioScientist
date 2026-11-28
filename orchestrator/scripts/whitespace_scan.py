"""Genetic-whitespace scan: one experiment type, run identically over many diseases.

For each disease it asks: which targets have strong human-genetics evidence but no
clinical/drug evidence, and how studied (literature) and how chemically explored
(ChEMBL, by protein accession) is each one?

Deterministic and resumable: every API answer is cached in <out>/cache.jsonl, so a
crash, outage or Ctrl-C resumes where it stopped and re-running costs no new calls.
No LLM is involved, so the numbers are exactly what the sources returned.

Usage (inside the orchestrator container, which has working TLS certs):
    python scripts/whitespace_scan.py resolve  --diseases scripts/whitespace_diseases.json
    python scripts/whitespace_scan.py scan     --diseases ... --out /data/scans/whitespace_v1
    python scripts/whitespace_scan.py report   --out /data/scans/whitespace_v1
"""
import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx

OT = "https://api.platform.opentargets.org/api/v4/graphql"
EUTILS = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
UNIPROT = "https://rest.uniprot.org/uniprotkb/search"
CHEMBL = "https://www.ebi.ac.uk/chembl/api/data"

# Parameters of the experiment. Fixed up front and written to manifest.json.
PARAMS = {
    "top_n_targets": 500,        # ranked by overall association score
    "genetic_min": 0.5,          # genetic_association >= this (compared at full precision)
    "no_evidence_types": ["clinical"],  # candidate must have none of these
    "ncbi_delay_s": 0.4,         # NCBI allows 3 requests/s without a key
}

_client = httpx.Client(timeout=60.0, follow_redirects=True)
_cache: dict[str, object] = {}
_cache_fh = None


def load_cache(path: Path) -> None:
    global _cache_fh
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                rec = json.loads(line)
                _cache[rec["k"]] = rec["v"]
            except (json.JSONDecodeError, KeyError):
                continue  # a torn last line from a crash
    _cache_fh = path.open("a")


def cached(key: str, fn):
    if key in _cache:
        return _cache[key]
    value = fn()
    _cache[key] = value
    _cache_fh.write(json.dumps({"k": key, "v": value}) + "\n")
    _cache_fh.flush()
    return value


def http_json(method: str, url: str, **kw):
    delay = 2.0
    for attempt in range(6):
        try:
            r = _client.request(method, url, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                raise httpx.HTTPStatusError(f"{r.status_code}", request=r.request, response=r)
            r.raise_for_status()
            return r.json()
        except (httpx.HTTPError, ValueError):
            if attempt == 5:
                raise
            time.sleep(delay)
            delay *= 2


def ot_query(query: str, variables: dict) -> dict:
    data = http_json("POST", OT, json={"query": query, "variables": variables})
    if "errors" in data:
        raise RuntimeError(f"Open Targets error: {data['errors']}")
    return data["data"]


# ---------------------------------------------------------------- resolve
def resolve(diseases: list[dict]) -> list[dict]:
    out = []
    for d in diseases:
        if d.get("efo_id"):  # explicit pick: verify it exists and take Open Targets' own name
            hit = ot_query("query($i:String!){disease(efoId:$i){id name}}", {"i": d["efo_id"]})["disease"]
            out.append({**d, "efo_id": hit["id"] if hit else None, "ot_name": hit["name"] if hit else None,
                        "alternatives": []})
            continue
        hits = ot_query(
            'query($q:String!){search(queryString:$q, entityNames:["disease"]){hits{id name}}}',
            {"q": d["query"]},
        )["search"]["hits"]
        exact = [h for h in hits if h["name"].lower() == d["query"].lower()]
        pick = exact[0] if exact else None
        out.append({**d, "efo_id": pick["id"] if pick else None, "ot_name": pick["name"] if pick else None,
                    "alternatives": [f"{h['id']} {h['name']}" for h in hits[:4]]})
    return out


# ---------------------------------------------------------------- per-disease
def top_targets(efo: str, n: int) -> tuple[int, list[dict]]:
    q = ("query($id:String!,$i:Int!,$s:Int!){disease(efoId:$id){name associatedTargets(page:{index:$i,size:$s})"
         "{count rows{target{id approvedSymbol} score datatypeScores{id score}}}}}")
    rows, count, size = [], 0, 100
    for i in range((n + size - 1) // size):
        d = ot_query(q, {"id": efo, "i": i, "s": size})["disease"]["associatedTargets"]
        count = d["count"]
        rows += d["rows"]
        if len(rows) >= count:
            break
    return count, rows[:n]


def split_row(row: dict) -> dict:
    dt = {x["id"]: x["score"] for x in row["datatypeScores"]}
    return {"ensembl": row["target"]["id"], "symbol": row["target"]["approvedSymbol"],
            "overall": row["score"], "dt": dt}


def is_candidate(r: dict) -> bool:
    return (r["dt"].get("genetic_association", 0.0) >= PARAMS["genetic_min"]
            and not any(r["dt"].get(t, 0.0) > 0 for t in PARAMS["no_evidence_types"]))


# ---------------------------------------------------------------- per-gene enrichment
def uniprot_acc(symbol: str) -> str | None:
    d = http_json("GET", UNIPROT, params={"query": f"gene_exact:{symbol} AND organism_id:9606 AND reviewed:true",
                                          "fields": "accession", "format": "json", "size": 1})
    res = d.get("results", [])
    return res[0]["primaryAccession"] if res else None


def chembl_for(acc: str | None) -> dict:
    if not acc:
        return {"chembl_target": None, "n_activities": None}
    t = http_json("GET", f"{CHEMBL}/target.json",
                  params={"target_components__accession": acc, "target_type": "SINGLE PROTEIN"}).get("targets", [])
    if not t:
        return {"chembl_target": None, "n_activities": 0}
    tid = t[0]["target_chembl_id"]
    a = http_json("GET", f"{CHEMBL}/activity.json",
                  params={"target_chembl_id": tid, "pchembl_value__isnull": "false", "limit": 1})
    return {"chembl_target": tid, "n_activities": a["page_meta"]["total_count"]}


def tractability(ensembl: str) -> dict:
    t = ot_query("query($id:String!){target(ensemblId:$id){tractability{label modality value}}}",
                 {"id": ensembl})["target"]["tractability"]
    return {m: sorted(x["label"] for x in t if x["modality"] == m and x["value"]) for m in ("SM", "AB", "PR", "OC")}


def pubmed_count(term: str) -> int:
    time.sleep(PARAMS["ncbi_delay_s"])
    d = http_json("GET", f"{EUTILS}/esearch.fcgi", params={"db": "pubmed", "retmode": "json", "term": term, "retmax": 0})
    return int(d["esearchresult"]["count"])


def epmc_count(query: str) -> int:
    return int(http_json("GET", EPMC, params={"format": "json", "pageSize": 1, "query": query})["hitCount"])


def disease_clause(phrases: list[str], pubmed: bool) -> str:
    if pubmed:
        return "(" + " OR ".join(f'"{p}"[tiab]' for p in phrases) + ")"
    return "(" + " OR ".join(f'TITLE_ABS:"{p}"' for p in phrases) + ")"


# ---------------------------------------------------------------- scan
def scan(diseases: list[dict], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    load_cache(out / "cache.jsonl")
    meta = ot_query("{meta{dataVersion{year month}}}", {})["meta"]["dataVersion"]
    (out / "manifest.json").write_text(json.dumps({
        "started": datetime.now(timezone.utc).isoformat(), "params": PARAMS,
        "open_targets_release": f"{meta['year']}.{meta['month']}", "diseases": diseases}, indent=2))

    target_rows, cand_rows = [], []
    for di, d in enumerate(diseases, 1):
        efo = d["efo_id"]
        if not efo:
            print(f"[{di}/{len(diseases)}] SKIP {d['query']}: unresolved", flush=True)
            continue
        count, rows = cached(f"top|{efo}|{PARAMS['top_n_targets']}",
                             lambda efo=efo: list(top_targets(efo, PARAMS["top_n_targets"])))
        recs = [split_row(r) for r in rows]
        cands = [r for r in recs if is_candidate(r)]
        phrases = d.get("aliases") or [d["ot_name"]]
        print(f"[{di}/{len(diseases)}] {d['ot_name']} ({efo}): {count} targets, "
              f"top {len(recs)} pulled, {len(cands)} candidates", flush=True)
        for rank, r in enumerate(recs, 1):
            target_rows.append({"disease": d["ot_name"], "efo_id": efo, "rank": rank, "symbol": r["symbol"],
                                "ensembl": r["ensembl"], "overall": r["overall"], "n_total_targets": count,
                                **{f"dt_{k}": v for k, v in sorted(r["dt"].items())}})
        for r in cands:
            g = r["symbol"]
            acc = cached(f"uniprot|{g}", lambda g=g: uniprot_acc(g))
            chem = cached(f"chembl|{acc}", lambda acc=acc: chembl_for(acc))
            tract = cached(f"tract|{r['ensembl']}", lambda e=r["ensembl"]: tractability(e))
            gene_total = cached(f"pm_gene|{g}", lambda g=g: pubmed_count(f"{g}[tiab]"))
            pm = cached(f"pm|{g}|{efo}", lambda g=g, p=phrases: pubmed_count(
                f"{g}[tiab] AND {disease_clause(p, True)}"))
            ep = cached(f"epmc|{g}|{efo}", lambda g=g, p=phrases: epmc_count(
                f'TITLE_ABS:"{g}" AND {disease_clause(p, False)}'))
            cand_rows.append({
                "disease": d["ot_name"], "efo_id": efo, "rank": recs.index(r) + 1, "symbol": g,
                "ensembl": r["ensembl"], "uniprot": acc, "overall": r["overall"],
                "genetic_association": r["dt"].get("genetic_association"),
                "other_evidence": ";".join(f"{k}={v:.3f}" for k, v in sorted(r["dt"].items())
                                           if k != "genetic_association"),
                "pubmed_gene_disease": pm, "epmc_gene_disease": ep, "pubmed_gene_total": gene_total,
                "chembl_target": chem["chembl_target"], "chembl_activities": chem["n_activities"],
                "tract_smallmol": "|".join(tract["SM"]), "tract_antibody": "|".join(tract["AB"]),
                "tract_protac": "|".join(tract["PR"]),
            })

    def write(name: str, rows: list[dict]) -> None:
        if not rows:
            return
        cols = list(dict.fromkeys(k for r in rows for k in r))
        with (out / name).open("w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=cols)
            w.writeheader()
            w.writerows(rows)

    write("targets_top.csv", target_rows)
    write("candidates.csv", cand_rows)
    m = json.loads((out / "manifest.json").read_text())
    m.update({"finished": datetime.now(timezone.utc).isoformat(), "n_target_rows": len(target_rows),
              "n_candidates": len(cand_rows)})
    (out / "manifest.json").write_text(json.dumps(m, indent=2))
    print(f"done: {len(target_rows)} target rows, {len(cand_rows)} candidate rows -> {out}", flush=True)


# ---------------------------------------------------------------- report
def report(out: Path) -> None:
    cands = list(csv.DictReader((out / "candidates.csv").open()))
    manifest = json.loads((out / "manifest.json").read_text())
    by_dis: dict[str, list[dict]] = defaultdict(list)
    by_gene: dict[str, list[dict]] = defaultdict(list)
    for c in cands:
        by_dis[c["disease"]].append(c)
        by_gene[c["symbol"]].append(c)

    def n(c, k):
        return int(c[k]) if c[k] not in ("", None) else None

    lines = [f"# Genetic whitespace scan: summary\n",
             f"Open Targets {manifest['open_targets_release']}; params {json.dumps(manifest['params'])}\n",
             f"{len(by_dis)} diseases, {len(cands)} candidate rows, {len(by_gene)} distinct genes.\n",
             "## Per disease\n", "| Disease | Candidates | With 0 papers (PubMed & EPMC) | With chemistry (ChEMBL>0) |", "|---|---|---|---|"]
    for dis, rows in by_dis.items():
        zero = sum(1 for c in rows if n(c, "pubmed_gene_disease") == 0 and n(c, "epmc_gene_disease") == 0)
        chem = sum(1 for c in rows if (n(c, "chembl_activities") or 0) > 0)
        lines.append(f"| {dis} | {len(rows)} | {zero} | {chem} |")
    lines += ["\n## Genes that are candidates in 3+ diseases (shared genetic support, no drug evidence)\n",
              "| Gene | Diseases | n | ChEMBL activities | small-molecule tractability |", "|---|---|---|---|---|"]
    for g, rows in sorted(by_gene.items(), key=lambda kv: -len(kv[1])):
        if len(rows) < 3:
            break
        lines.append(f"| {g} | {', '.join(r['disease'] for r in rows)} | {len(rows)} | "
                     f"{rows[0]['chembl_activities']} | {rows[0]['tract_smallmol'] or 'none'} |")
    lines += ["\n## Understudied: 0 papers on gene+disease and <=50 papers on the gene overall\n",
              "| Disease | Gene | Genetic score | Gene papers overall | ChEMBL activities |", "|---|---|---|---|---|"]
    under = [c for c in cands if n(c, "pubmed_gene_disease") == 0 and n(c, "epmc_gene_disease") == 0
             and (n(c, "pubmed_gene_total") or 0) <= 50]
    for c in sorted(under, key=lambda c: -float(c["genetic_association"]))[:60]:
        lines.append(f"| {c['disease']} | {c['symbol']} | {float(c['genetic_association']):.3f} | "
                     f"{c['pubmed_gene_total']} | {c['chembl_activities']} |")
    lines += ["\n## Genetics + small-molecule tractable + no measured chemistry\n",
              "| Disease | Gene | Genetic score | Tractability | Papers gene+disease |", "|---|---|---|---|---|"]
    tr = [c for c in cands if c["tract_smallmol"] and (n(c, "chembl_activities") or 0) == 0]
    for c in sorted(tr, key=lambda c: -float(c["genetic_association"]))[:60]:
        lines.append(f"| {c['disease']} | {c['symbol']} | {float(c['genetic_association']):.3f} | "
                     f"{c['tract_smallmol']} | {c['pubmed_gene_disease']} |")
    (out / "summary.md").write_text("\n".join(lines) + "\n")
    print(f"wrote {out / 'summary.md'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["resolve", "scan", "report"])
    ap.add_argument("--diseases")
    ap.add_argument("--out")
    a = ap.parse_args()
    if a.cmd == "resolve":
        for r in resolve(json.loads(Path(a.diseases).read_text())):
            print(f"{r['query']:42} -> {r['efo_id'] or 'UNRESOLVED':14} {r['ot_name'] or ''}"
                  + ("" if r["efo_id"] else f"   alts: {r['alternatives']}"))
    elif a.cmd == "scan":
        ds = resolve(json.loads(Path(a.diseases).read_text()))
        scan(ds, Path(a.out))
    else:
        report(Path(a.out))


if __name__ == "__main__":
    sys.exit(main())
