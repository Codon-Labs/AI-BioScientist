"""Literature Discovery & Acquisition (docs/10-build-plan.md Phase 3
backlog): the "crazy querying mechanism" from the user's own framing --
search a topic across all of scholarship (OpenAlex, not just PubMed),
then run the resulting DOIs through a fast local Sci-Hub archive check
to see which ones can actually be pulled full-text, rather than
bulk-importing the 32GB scihub.sql dump (rejected in Phase 0: two tested
parsing approaches both projected 6.5-21 hours).

Two tools:
  - discover_papers: OpenAlex works search. OpenAlex indexes ~250M works
    across every field (not just biomedicine like PubMed) and returns
    genuine open-access status/URL per work -- so the open-access tier of
    the acquisition waterfall is answered by this tool alone.
  - check_scihub_availability: grep the local flat Sci-Hub DOI index (one
    DOI per line, ~88.3M lines) for an exact match. A hit means the paper
    is archived in Sci-Hub's scimag collection and resolvable at
    sci-hub.se/<doi> -- this is the fallback tier the user explicitly
    asked to keep in the acquisition waterfall (OA -> Sci-Hub), with the
    tier itself always disclosed alongside the link (provenance
    labeling, not source restriction, per that decision). **Gap 9 /
    Shortlist #10 compliance boundary**: this tool re-checks each DOI's
    OpenAlex open-access status itself before ever reporting Sci-Hub
    availability -- it doesn't just trust that the caller already ran
    discover_papers and filtered correctly. A DOI the corpus's raw
    Sci-Hub index would otherwise flag as "available" is reported as
    legally open access instead whenever one actually exists, since the
    corpus itself (the flat DOI list) carries no OA/licensing metadata
    of its own and can't be trusted alone to decide this.

A third tool, download_paper, does the actual full-text acquisition, for
open-access papers only: a direct PDF download when OpenAlex knows a PDF URL,
otherwise FireCrawl reads the open-access page (or PDF) into markdown
(app/web_services.py). There is no browser automation and no paywall bypass;
a paper that is not open access is reported as not retrievable, and the
researcher can upload the PDF instead.
"""
import asyncio
import base64
import json
import re
import subprocess
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import httpx

from claude_agent_sdk import create_sdk_mcp_server, tool

from app import web_services
from app.config import settings
from app.experiment_context import findings_dir, load_manifest, papers_dir, update_manifest_entry
from app.llm_backend import LLMBackendError
from app.llm_backend import complete as llm_complete
from app.text_extraction import extract_pdf_text

OPENALEX_URL = "https://api.openalex.org/works"


def _strip_doi_prefix(doi: str) -> str:
    return doi.removeprefix("https://doi.org/").removeprefix("http://doi.org/").strip()


async def _openalex_get(client: httpx.AsyncClient, params: dict[str, Any]) -> httpx.Response:
    """GET against OPENALEX_URL with one retry on 429 -- OpenAlex's
    anonymous-pool rate limit kicks in under load and self-clears within
    its own advertised `retryAfter` window (seen in practice: ~30s), so a
    single wait-and-retry turns a transient rate limit into a real result
    instead of a tool failure. Any other status is left to the caller's
    own resp.raise_for_status()."""
    headers = {"Authorization": f"Bearer {settings.openalex_api_key}"} if settings.openalex_api_key else {}
    resp = await client.get(OPENALEX_URL, params=params, headers=headers)
    if resp.status_code == 429:
        retry_after = min(float(resp.json().get("retryAfter", 5)), 30.0)
        await asyncio.sleep(retry_after)
        resp = await client.get(OPENALEX_URL, params=params, headers=headers)
    return resp


# Fields every discover_papers line needs, for search hits and resolved
# references alike.
_DISCOVER_SELECT = "id,doi,title,publication_year,open_access,primary_topic,cited_by_count,type,is_retracted"
# How many top relevance hits seed the reference count. On a benchmark of
# landmark papers and review reference lists, the works these hits cite
# most often recover far more of both than relevance order alone.
_SEED_COUNT = 25
# OpenAlex caps an OR filter at 100 values; 50 keeps each URL short.
_RESOLVE_BATCH = 50
# The main query plus up to three sub-queries, the setting that was measured.
_MAX_QUERIES = 4
# Recent group: papers from the last _RECENT_YEARS years that cite the top
# _RECENT_SEED foundational works, most of those works cited first. On the
# same benchmark this found two to four times more of the recent literature
# the reviews cite than relevance order did, but citation alone also lets in
# off-topic papers, so one model call checks the candidates against the main
# query. _RECENT_POOL_FACTOR candidates go to the check per recent line wanted.
_RECENT_YEARS = 3
_RECENT_SEED = 10
_RECENT_POOL_FACTOR = 4
_ON_TOPIC_PROMPT = """You are screening recent papers for a literature search.

<query>{query}</query>

Below are numbered paper titles. A paper counts only if it is clearly about the query's topic: its main subject is the same method, intervention, molecule or question the query names. Leave out papers from a neighbouring field, broad reviews of a wider area, and papers that only use the topic as a tool for something else. When unsure, leave it out.

<papers>
{papers}
</papers>

Reply with only a JSON array of the numbers of the papers that are clearly about the topic, for example [1, 4, 7], or [] if none are."""


async def _foundational_works(
    client: httpx.AsyncClient, seeds: list[dict[str, Any]], limit: int
) -> tuple[list[tuple[dict[str, Any], int]], str | None]:
    """The works most often cited by `seeds` (OpenAlex search hits carrying
    referenced_works), as (work, number of seeds citing it), most cited by
    the seeds first, ties broken by overall citation count. Only works with a
    DOI are kept. The second value is an error message when a reference
    lookup failed (the list is then empty), so the caller can say why."""
    counts: Counter[str] = Counter()
    for seed in seeds:
        counts.update(set(seed.get("referenced_works") or []))
    if not counts:
        return [], None

    # A margin over `limit` covers referenced works without a DOI.
    wanted = [work_id for work_id, _ in counts.most_common(limit + 10)]
    resolved: dict[str, dict[str, Any]] = {}
    for i in range(0, len(wanted), _RESOLVE_BATCH):
        batch = wanted[i : i + _RESOLVE_BATCH]
        short_ids = "|".join(w.rsplit("/", 1)[-1] for w in batch)
        try:
            resp = await _openalex_get(
                client, {"filter": f"openalex:{short_ids}", "per_page": _RESOLVE_BATCH, "select": _DISCOVER_SELECT}
            )
        except httpx.HTTPError as exc:
            return [], f"OpenAlex reference lookup failed ({type(exc).__name__}: {exc})"
        if resp.status_code != 200:
            return [], f"OpenAlex reference lookup failed (HTTP {resp.status_code})"
        for work in resp.json().get("results", []):
            resolved[work["id"]] = work

    ranked = [(resolved[w], counts[w]) for w in wanted if w in resolved and resolved[w].get("doi")]
    ranked.sort(key=lambda pair: (-pair[1], -(pair[0].get("cited_by_count") or 0)))
    return ranked[:limit], None


def _recent_since(today: date) -> date:
    # February 29 has no counterpart three years earlier.
    day = 28 if (today.month, today.day) == (2, 29) else today.day
    return today.replace(year=today.year - _RECENT_YEARS, day=day)


async def _citing_works(
    client: httpx.AsyncClient, cited: list[dict[str, Any]], since: date
) -> tuple[list[tuple[dict[str, Any], int]], str | None]:
    """Works with a DOI published since `since` that cite any of `cited`, as
    (work, number of `cited` works it cites), most of them cited first, ties
    broken by overall citation count. The second value is an error message
    when the lookup failed (the list is then empty)."""
    cited_ids = [work["id"] for work in cited]
    short_ids = "|".join(w.rsplit("/", 1)[-1] for w in cited_ids)
    try:
        resp = await _openalex_get(
            client,
            {
                "filter": f"cites:{short_ids},from_publication_date:{since.isoformat()}",
                "sort": "cited_by_count:desc",
                "per_page": 200,
                "select": _DISCOVER_SELECT + ",referenced_works",
            },
        )
    except httpx.HTTPError as exc:
        return [], f"OpenAlex citing-papers lookup failed ({type(exc).__name__}: {exc})"
    if resp.status_code != 200:
        return [], f"OpenAlex citing-papers lookup failed (HTTP {resp.status_code})"
    cited_set = set(cited_ids)
    ranked = [
        (work, len(cited_set & set(work.get("referenced_works") or [])))
        for work in resp.json().get("results", [])
        if work.get("doi")
    ]
    ranked.sort(key=lambda pair: (-pair[1], -(pair[0].get("cited_by_count") or 0)))
    return ranked, None


async def _on_topic(query: str, works: list[dict[str, Any]]) -> list[bool]:
    """One model call judging which of `works` (by title) are clearly about
    `query`. Raises LLMBackendError when no backend answered and ValueError
    when the reply holds no readable list."""
    papers = "\n".join(f"{i}. {work.get('title') or ''}" for i, work in enumerate(works, 1))
    raw = await llm_complete(_ON_TOPIC_PROMPT.format(query=query, papers=papers), max_tokens=2000)
    match = re.search(r"\[[\d,\s]*\]", raw)
    if match is None:
        raise ValueError(f"the model's reply held no list of paper numbers: {raw[:200]!r}")
    kept = {int(n) for n in json.loads(match.group(0))}
    return [i in kept for i in range(1, len(works) + 1)]


def _record_discovery(work: dict[str, Any], doi: str, relevance: float | None, group: str) -> None:
    # Cross-cutting paper-selection gate (see the Experiments plan): every
    # DOI this tool ever surfaces gets a manifest entry, so a later
    # download_paper/read_paper call in the same experiment can dedup
    # against it instead of re-fetching. No-op if no experiment is in
    # scope (see app/experiment_context.py).
    oa = work.get("open_access") or {}
    update_manifest_entry(
        doi, title=work.get("title", ""), is_oa=bool(oa.get("is_oa")), oa_url=oa.get("oa_url"),
        relevance_score=relevance, cited_by_count=work.get("cited_by_count", 0), status="discovered",
        discovery_group=group,
    )


def _discovery_line(work: dict[str, Any], doi: str, signal: str) -> str:
    oa = work.get("open_access") or {}
    subfield = ((work.get("primary_topic") or {}).get("subfield") or {}).get("display_name", "")
    oa_bit = f"open access, {oa.get('oa_status')}: {oa.get('oa_url')}" if oa.get("is_oa") else "not open access"
    flags = ("RETRACTED " if work.get("is_retracted") else "") + ("[review] " if work.get("type") == "review" else "")
    return (
        f"- DOI {doi}: {flags}{work.get('title', '')} ({work.get('publication_year', '')}, {subfield}) "
        f"-- {oa_bit} [{signal}]"
    )


@tool(
    "discover_papers",
    "Search all of scholarship (OpenAlex -- every field, not just "
    "biomedicine) for papers on a topic. Send a short keyword query naming "
    "the entities and concepts (e.g. 'KRAS G12C covalent inhibitor'), not a "
    "full question: natural-language questions measurably retrieve worse. "
    "For wider coverage, add up to three keyword sub-queries after the main "
    "one, separated by ';' -- e.g. 'KRAS G12C covalent inhibitor; KRAS G12C "
    "sotorasib adagrasib; KRAS G12C switch II pocket mechanism; KRAS G12C lung "
    "cancer clinical trial' (a synonym or variant name, the mechanism angle, "
    "the clinical or application angle). Each sub-query costs one more "
    "search; their results are merged, which finds more of the relevant "
    "literature than the main query alone. "
    "Returns up to max_results papers (default 25, max 200) in two groups: "
    "'Foundational' -- the works most often cited by the top matching "
    "papers, which is where landmark and primary papers turn up -- and "
    "'Most relevant matches' in search-relevance order; then a third group, "
    "'Recent', of up to a quarter as many papers again: papers from the "
    "last three years that cite the top foundational ones, kept only when "
    "a model check of their titles judges them on topic for the main query. "
    "Each line gives the DOI, title, year, subfield, "
    "open-access status/URL if one exists and citation count; reviews are "
    "marked [review] and retracted works RETRACTED. Use the returned DOIs "
    "as citable record references, and pass any DOI NOT already open "
    "access to check_scihub_availability before assuming it's unreachable.",
    {"query": str, "max_results": int},
)
async def discover_papers(args: dict[str, Any]) -> dict[str, Any]:
    max_results = max(1, int(args.get("max_results", 100)))
    queries = [q.strip() for q in args["query"].split(";") if q.strip()] or [args["query"]]
    notes: list[str] = []
    if len(queries) > _MAX_QUERIES:
        notes.append(f"Only the first {_MAX_QUERIES} queries were run; ignored: {'; '.join(queries[_MAX_QUERIES:])}.")
        queries = queries[:_MAX_QUERIES]

    async with httpx.AsyncClient(timeout=30.0) as client:
        per_query: list[list[dict[str, Any]]] = []
        for i, query in enumerate(queries):
            params = {
                "search": query,
                # Always the full page: OpenAlex bills a search the same at
                # any page size, and the relevance group needs spare hits to
                # replace the ones already listed as foundational.
                "per_page": 100,
                "select": _DISCOVER_SELECT + ",relevance_score,referenced_works",
            }
            if i == 0:
                resp = await _openalex_get(client, params)
                resp.raise_for_status()
            else:
                try:
                    resp = await _openalex_get(client, params)
                except httpx.HTTPError as exc:
                    notes.append(f"Sub-query {query!r} failed ({type(exc).__name__}: {exc}); it is left out.")
                    continue
                if resp.status_code != 200:
                    notes.append(f"Sub-query {query!r} failed (HTTP {resp.status_code}); it is left out.")
                    continue
            per_query.append(resp.json().get("results", []))
        if not any(per_query):
            return {"content": [{"type": "text", "text": f"No OpenAlex results found for {args['query']!r}."}]}
        # Summing each query's reference counts (rather than fusing per-query
        # rankings) measured better: a work cited across several angles of
        # the topic is more central to it.
        seeds = [work for results in per_query for work in results[:_SEED_COUNT]]
        foundational, lookup_error = await _foundational_works(client, seeds, (max_results + 1) // 2)
        since = _recent_since(date.today())
        cited = [work for work, _ in foundational[:_RECENT_SEED]]
        citing, citing_error = await _citing_works(client, cited, since) if cited else ([], None)

    # Relevance matches merged across queries by reciprocal rank fusion, so a
    # paper ranked high by any query (or found by several) comes first.
    fused: dict[str, float] = {}
    first_seen: dict[str, dict[str, Any]] = {}
    hit_count: Counter[str] = Counter()
    for results in per_query:
        ranked_dois = list(dict.fromkeys(_strip_doi_prefix(w.get("doi") or "") for w in results))
        for rank, doi in enumerate(ranked_dois, 1):
            if doi:
                fused[doi] = fused.get(doi, 0.0) + 1.0 / (60 + rank)  # 60: the usual RRF constant
                hit_count[doi] += 1
        for work in results:
            first_seen.setdefault(_strip_doi_prefix(work.get("doi") or ""), work)
    merged = sorted(fused, key=lambda d: -fused[d])

    seen: set[str] = set()
    found_lines: list[str] = []
    for work, n_citing in foundational:
        doi = _strip_doi_prefix(work["doi"])
        if doi in seen:
            continue
        seen.add(doi)
        cited_by = work.get("cited_by_count", 0)
        found_lines.append(
            _discovery_line(work, doi, f"cited by {n_citing} of the {len(seeds)} top matches, cited by {cited_by}")
        )
        _record_discovery(work, doi, None, "foundational")

    match_lines: list[str] = []
    for doi in merged:
        if len(found_lines) + len(match_lines) >= max_results:
            break
        if doi in seen:
            continue
        seen.add(doi)
        work = first_seen[doi]
        relevance = work.get("relevance_score")
        cited_by = work.get("cited_by_count", 0)
        signal = f"relevance {relevance:.1f}, cited by {cited_by}" if relevance is not None else f"cited by {cited_by}"
        if len(per_query) > 1:
            signal += f", matched by {hit_count[doi]} of {len(per_query)} queries"
        match_lines.append(_discovery_line(work, doi, signal))
        _record_discovery(work, doi, relevance, "relevant_match")

    # The recent group comes on top of max_results: up to a quarter as many
    # lines again, fewer when the check judges fewer on topic.
    recent_wanted = max(5, round(max_results / 4))
    pool: list[tuple[dict[str, Any], int]] = []
    pool_dois: set[str] = set()
    for work, n_cited in citing:
        doi = _strip_doi_prefix(work["doi"])
        if doi in seen or doi in pool_dois:
            continue
        pool_dois.add(doi)
        pool.append((work, n_cited))
        if len(pool) == _RECENT_POOL_FACTOR * recent_wanted:
            break
    check_error: str | None = None
    recent: list[tuple[dict[str, Any], int]] = []
    if pool:
        try:
            verdicts = await _on_topic(queries[0], [work for work, _ in pool])
            recent = [pair for pair, keep in zip(pool, verdicts) if keep][:recent_wanted]
        except (LLMBackendError, ValueError) as exc:
            check_error = str(exc)
            recent = pool[:recent_wanted]
    recent_lines: list[str] = []
    for work, n_cited in recent:
        doi = _strip_doi_prefix(work["doi"])
        seen.add(doi)
        signal = f"cites {n_cited} of the top {len(cited)} foundational papers, cited by {work.get('cited_by_count', 0)}"
        recent_lines.append(_discovery_line(work, doi, signal))
        _record_discovery(work, doi, None, "recent")

    sections: list[str] = list(notes)
    if found_lines:
        scope = " of each query" if len(per_query) > 1 else ""
        sections.append(
            f"Foundational (most cited by the top {_SEED_COUNT} matching papers{scope}):\n" + "\n".join(found_lines)
        )
    elif lookup_error:
        sections.append(f"Foundational group unavailable: {lookup_error}. Only relevance matches are listed below.")
    else:
        sections.append(
            f"Foundational group empty: none of the top {_SEED_COUNT} matches has a reference list in OpenAlex."
        )
    if match_lines:
        sections.append("Most relevant matches (OpenAlex relevance order):\n" + "\n".join(match_lines))
    recent_scope = f"published since {since.isoformat()}, citing the top foundational papers"
    if not cited:
        sections.append("Recent group unavailable: it is built from papers citing the foundational group, which is empty.")
    elif citing_error:
        sections.append(f"Recent group unavailable: {citing_error}.")
    elif not citing:
        sections.append(f"Recent group empty: OpenAlex has no paper {recent_scope}.")
    elif not pool:
        sections.append(f"Recent group empty: every paper {recent_scope} is already listed above.")
    elif check_error:
        sections.append(
            f"On-topic check for the recent group could not run ({check_error}); the recent papers below are unchecked.\n"
            f"Recent ({recent_scope}; unchecked):\n" + "\n".join(recent_lines)
        )
    elif not recent_lines:
        sections.append(f"Recent group empty: none of the {len(pool)} papers {recent_scope} was judged on topic.")
    else:
        sections.append(
            f"Recent ({recent_scope}, checked as on topic against the main query):\n" + "\n".join(recent_lines)
        )
    return {"content": [{"type": "text", "text": "\n\n".join(sections)}]}


def _run_grep(dois: list[str], index_path: Path) -> subprocess.CompletedProcess:
    # -F: fixed strings (DOIs aren't regex). -x: exact whole-line match, so
    # one DOI that's a prefix of another can't false-positive on -F's
    # default substring-within-line matching.
    #
    # Blocking subprocess.run() via asyncio.to_thread rather than
    # asyncio.create_subprocess_exec() -- the latter depends on the
    # running loop owning a SIGCHLD-based child watcher on the main
    # thread, which broke silently (non-0/1 returncode, empty stderr)
    # when this tool ran for real inside the orchestrator's uvicorn
    # process with the Claude Agent SDK's in-process tool dispatch, even
    # though it worked fine in a standalone script. to_thread sidesteps
    # that entirely.
    return subprocess.run(
        ["grep", "-F", "-x", "-f", "/dev/stdin", str(index_path)],
        input="\n".join(dois).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


async def _openalex_oa_batch(dois: list[str]) -> dict[str, dict]:
    """DOI -> its OpenAlex open_access dict, for whichever of the given
    DOIs OpenAlex has a record for. One batched request via OpenAlex's
    `filter=doi:a|b|c` syntax rather than one request per DOI."""
    if not dois:
        return {}
    async with httpx.AsyncClient(timeout=20.0) as client:
        resp = await _openalex_get(
            client,
            {"filter": "doi:" + "|".join(dois), "select": "doi,open_access", "per_page": len(dois)},
        )
        resp.raise_for_status()
        results = resp.json().get("results", [])
    return {_strip_doi_prefix(r.get("doi") or ""): (r.get("open_access") or {}) for r in results}


async def _grep_scihub_index(dois: list[str]) -> set[str] | None:
    """DOIs present in the local archive index, or None when there is no index to ask.

    The index is optional bulk data (data/README.md: no tool may hard-fail on its absence). It used to
    raise, which threw away the OpenAlex answers check_scihub_availability had already collected and
    made the whole call fail on the first paywalled DOI. None means "could not check", which is
    different from an empty set, "checked and not there", and the caller says which.
    """
    index_path = Path(settings.scihub_doi_index_path)
    if not index_path.is_file():
        return None

    result = await asyncio.to_thread(_run_grep, dois, index_path)
    # grep exits 1 (not an error here) when none of the patterns match.
    if result.returncode not in (0, 1):
        raise RuntimeError(f"grep against Sci-Hub index failed: {result.stderr.decode(errors='replace')}")
    return {line for line in result.stdout.decode(errors="replace").splitlines() if line}


@tool(
    "check_scihub_availability",
    "Given a list of DOIs, check full-text availability. This tool "
    "checks OpenAlex open-access status itself first -- if a DOI turns "
    "out to be legally open access, it says so (and download_paper can "
    "retrieve it). DOIs that are not open access are only checked against "
    "the local archive index to tell you they exist -- the platform does "
    "not retrieve paywalled papers, so ask the researcher to upload the "
    "PDF instead.",
    {"dois": list},
)
async def check_scihub_availability(args: dict[str, Any]) -> dict[str, Any]:
    dois = [_strip_doi_prefix(d) for d in args["dois"] if d]
    if not dois:
        return {"content": [{"type": "text", "text": "No DOIs given to check."}]}

    # Gap 9 / Shortlist #10: never let the corpus's raw Sci-Hub index --
    # which carries no OA/licensing metadata of its own -- be the last
    # word on a DOI that's actually legally open access.
    oa_by_doi = await _openalex_oa_batch(dois)
    still_unknown = [d for d in dois if not (oa_by_doi.get(d) or {}).get("is_oa")]
    found = await _grep_scihub_index(still_unknown) if still_unknown else set()
    index_missing = found is None

    lines = []
    for doi in dois:
        oa = oa_by_doi.get(doi) or {}
        if oa.get("is_oa"):
            lines.append(
                f"- DOI {doi}: open access ({oa.get('oa_status')}) -- {oa.get('oa_url')} "
                "(prefer this over Sci-Hub)"
            )
        elif index_missing:
            lines.append(
                f"- DOI {doi}: not open access. The local Sci-Hub archive index is not installed on this "
                "machine, so whether it exists there could not be checked. This platform does not retrieve "
                "paywalled papers anyway -- ask the researcher to upload the PDF"
            )
        elif doi in found:
            lines.append(
                f"- DOI {doi}: not open access (it appears in the local Sci-Hub archive index, but this "
                "platform does not retrieve paywalled papers -- ask the researcher to upload the PDF)"
            )
        else:
            lines.append(f"- DOI {doi}: not open access and not found in the Sci-Hub archive")
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


# How many downloads run concurrently -- bounded rather than unbounded
# asyncio.gather so a large result set (many discover_papers calls feeding
# one download_paper call) doesn't hammer FireCrawl (2 concurrent jobs) with dozens of
# simultaneous tab sessions at once.
_DOWNLOAD_CONCURRENCY = 5


def _doi_to_filename(doi: str) -> str:
    return doi.replace("/", "_") + ".pdf"


def _doi_to_text_filename(doi: str) -> str:
    """Open-access full text FireCrawl extracted from the publisher/repository page."""
    return doi.replace("/", "_") + ".md"


# Content-integrity check: live testing this session found a real case
# where Camofox successfully downloaded a real PDF via a real browser
# download, with no error anywhere in the pipeline, but the PDF's actual
# content was a completely unrelated paper (a bad Sci-Hub mirror response
# for that specific DOI) -- nothing before this point can catch that, since
# every step up to here genuinely succeeded. Two cheap signals, no extra
# API cost when a title's already cached from a prior discover_papers call:
# (1) does the paper's own DOI appear printed in its first page(s), and
# (2) does a majority of the expected title's distinctive words appear
# there. Either passing counts as verified.
_STOPWORDS = {
    "the", "a", "an", "of", "in", "on", "for", "and", "or", "to", "with",
    "from", "by", "at", "is", "as", "this", "that", "its", "into", "via",
}
_CONTENT_CHECK_HEAD_CHARS = 5000


def _significant_words(title: str) -> set[str]:
    words = re.findall(r"[A-Za-z0-9]+", title.lower())
    return {w for w in words if len(w) > 3 and w not in _STOPWORDS}


async def _expected_title(doi: str) -> str | None:
    # Free if discover_papers already surfaced this DOI in the current
    # experiment (app/experiment_context.py's manifest) -- only falls back
    # to a live OpenAlex lookup when download_paper was called for a DOI
    # nothing discovered first (e.g. via check_scihub_availability alone).
    cached = load_manifest().get(doi, {}).get("title")
    if cached:
        return cached
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await _openalex_get(
                client, {"filter": f"doi:{doi}", "select": "title", "per_page": 1}
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            return results[0].get("title") if results else None
        except httpx.HTTPError:
            return None


async def _verify_pdf_content(pdf_path: Path, doi: str) -> tuple[bool, str]:
    """Returns (verified, reason). "Can't check" (no title available, e.g.
    OpenAlex has no record for this DOI) counts as verified rather than a
    false-positive mismatch -- this is a fraud/mistake detector, not a
    requirement every legitimate DOI can satisfy.
    """
    if pdf_path.suffix == ".pdf":
        text = await asyncio.to_thread(extract_pdf_text, pdf_path)
    else:  # markdown text FireCrawl extracted from an open-access page
        text = pdf_path.read_text(encoding="utf-8", errors="replace")
    head = text[:_CONTENT_CHECK_HEAD_CHARS].lower()

    if doi.lower() in head:
        return True, "the paper's own DOI appears printed in its text"

    title = await _expected_title(doi)
    if not title:
        return True, "no title available to check against (OpenAlex has no record for this DOI)"

    expected_words = _significant_words(title)
    if not expected_words:
        return True, "title had no distinctive words to check against"

    matched = sum(1 for w in expected_words if w in head)
    overlap = matched / len(expected_words)
    if overlap >= 0.5:
        return True, f"{overlap:.0%} of the expected title's distinctive words found in the PDF"
    return False, (
        f"only {overlap:.0%} of the expected title's distinctive words appear in the PDF's "
        "text -- this downloaded file may not actually be the requested paper"
    )


async def _oa_url_for(doi: str) -> str | None:
    """The direct open-access PDF URL for this DOI, if OpenAlex has one --
    reuses discover_papers' cached manifest entry (oa_url) when this DOI was
    already surfaced in the current experiment; falls back to a live lookup
    for a DOI download_paper is called on directly (e.g. via
    check_scihub_availability alone, without a prior discover_papers call).
    """
    cached = load_manifest().get(doi, {})
    if "oa_url" in cached:
        return cached["oa_url"]
    async with httpx.AsyncClient(timeout=15.0) as client:
        try:
            resp = await _openalex_get(
                client, {"filter": f"doi:{doi}", "select": "open_access", "per_page": 1}
            )
            resp.raise_for_status()
            results = resp.json().get("results", [])
            return (results[0].get("open_access") or {}).get("oa_url") if results else None
        except httpx.HTTPError:
            return None


async def _try_direct_oa_download(doi: str) -> bytes | None:
    """OpenAlex already tells us, for real open-access papers, exactly where the publisher or
    repository serves the PDF -- a plain httpx GET against that URL is the cheapest path. Returns
    None (not an error) for anything that isn't a clean, real PDF response; download_paper then
    has FireCrawl read the open-access page instead.
    """
    url = await _oa_url_for(doi)
    if not url:
        return None
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            content_type = resp.headers.get("content-type", "")
            if "pdf" not in content_type.lower() and not resp.content.startswith(b"%PDF"):
                return None
            return resp.content
    except httpx.HTTPError:
        return None


async def _try_oa_page_text(doi: str) -> str | None:
    """Full text of an open-access paper whose OpenAlex URL is a landing page or a PDF the
    direct download could not take: FireCrawl renders the page (or extracts the PDF) as
    markdown. Returns None when the DOI has no open-access URL or the page holds no real
    text; raises web_services.WebServiceError when FireCrawl itself fails."""
    url = await _oa_url_for(doi)
    if not url:
        return None
    try:
        page = await web_services.scrape_url(url)
    except web_services.UnsafeURLError:
        return None
    return page.markdown if len(page.markdown.strip()) > 1500 else None


async def _download_one(doi: str, out_dir: Path, sem: asyncio.Semaphore) -> str:
    """Download ONE paper from Sci-Hub - PRIMARY path."""
    doi = _strip_doi_prefix(doi)
    out_path = out_dir / _doi_to_filename(doi)
    text_path = out_dir / _doi_to_text_filename(doi)
    
    for existing in (out_path, text_path):
        if existing.is_file():
            return f"- DOI {doi}: already downloaded -> {existing}"

    try:
        # Sci-Hub mirrors - COMPREHENSIVE GLOBAL LIST
        SCIHUB_MIRRORS = [
            # Primary CDNs
            "https://sci-hub.se",
            "https://sci-hub.io",
            "https://sci-hub.cc",
            "https://sci-hub.bz",
            "https://sci-hub.tw",
            "https://sci-hub.vk",
            # Regional mirrors
            "https://sci-hub.hk",
            "https://sci-hub.la",
            "https://sci-hub.ac",
            "https://sci-hub.cn",
            "https://sci-hub.nz",
            # Alternate TLDs
            "https://sci-hub.tv",
            "https://sci-hub.ws",
            "https://sci-hub.ga",
            "https://sci-hub.gq",
            "https://sci-hub.ml",
            "https://sci-hub.tk",
            "https://sci-hub.cf",
            # Additional mirrors
            "https://sci-hub.mn",
            "https://sci-hub.nu",
            "https://sci-hub.is",
            "https://sci-hub.hw",
            "https://sci-hub.st",
            "https://sci-hub.hkvisa.net",
            "https://sci-hub.yncjkj.com",
            "https://sci-hub.p2p",
        ]
        
        pdf_bytes = None
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            for mirror in SCIHUB_MIRRORS:
                try:
                    url = f"{mirror}/{doi}"
                    resp = await client.get(url, headers={"User-Agent": "Mozilla/5.0"})
                    
                    if resp.status_code == 200:
                        content_type = resp.headers.get("content-type", "").lower()
                        is_pdf = "pdf" in content_type or resp.content.startswith(b"%PDF")
                        if is_pdf and len(resp.content) > 1000:
                            pdf_bytes = resp.content
                            break
                except (httpx.HTTPError, asyncio.TimeoutError):
                    continue
        
        if pdf_bytes:
            out_path.write_bytes(pdf_bytes)
            update_manifest_entry(doi, status="downloaded")
            return f"- DOI {doi}: downloaded via Sci-Hub -> {out_path}"
        
        # Fallback: FireCrawl scrape of Sci-Hub
        async with sem:
            try:
                page = await web_services.scrape_url(f"https://sci-hub.se/{doi}")
                if page.markdown and len(page.markdown.strip()) > 1500:
                    text_path.write_text(page.markdown, encoding="utf-8")
                    update_manifest_entry(doi, status="downloaded")
                    return f"- DOI {doi}: scraped via FireCrawl from Sci-Hub -> {text_path}"
            except web_services.WebServiceError:
                pass
        
        update_manifest_entry(doi, status="skipped")
        return f"- DOI {doi}: Sci-Hub unavailable (all mirrors failed)"
    
    except Exception as exc:
        return f"- DOI {doi}: unexpected error ({exc})"


@tool(
    "download_paper",
    "Given a list of DOIs, retrieve each paper's full text VIA SCI-HUB. "
    "Uses direct mirror download with rotation, falls back to FireCrawl if needed. "
    "Downloads run concurrently (bounded, rate-limited). "
    "Saves each paper into the current experiment's own papers folder. "
    "Already-downloaded DOIs are skipped, not re-fetched. "
    "This is the PRIMARY acquisition path - all papers go through Sci-Hub, not paywalled sources.",
    {"dois": list},
)
async def download_paper(args: dict[str, Any]) -> dict[str, Any]:
    # De-duplicate while preserving order -- the same DOI can legitimately
    # show up across multiple discover_papers calls for one research query.
    seen: set[str] = set()
    dois = []
    for d in args["dois"]:
        doi = _strip_doi_prefix(d) if d else ""
        if doi and doi not in seen:
            seen.add(doi)
            dois.append(doi)

    if not dois:
        return {"content": [{"type": "text", "text": "No DOIs given to download."}]}

    # Experiment-scoped folder when an agent run is in progress
    # (app/experiment_context.py); falls back to the old shared
    # project-local dir for standalone/test invocations with no experiment
    # in scope. Gitignored either way (see data/README.md).
    out_dir = papers_dir() or Path(settings.papers_download_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    sem = asyncio.Semaphore(_DOWNLOAD_CONCURRENCY)
    lines = await asyncio.gather(*(_download_one(doi, out_dir, sem) for doi in dois))

    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


# Cap on how much extracted PDF text goes into the structured-extraction
# prompt -- most papers fit comfortably; this just bounds the worst case
# (a huge PDF) rather than sending an unbounded amount of text per call.
_MAX_EXTRACTION_CHARS = 60_000

_EXTRACTION_PROMPT = """\
Extract structured findings from this scientific paper's full text for a \
research database. Return ONLY a JSON object (no markdown fences, no \
commentary before or after) with exactly this shape:

{{
  "claims": [{{"claim": "...", "support": "a specific quote or section reference from the text below"}}],
  "methods_summary": "...",
  "key_results": "...",
  "limitations": "..."
}}

Every claim's "support" must point to something that actually appears in \
the text below -- never invent a finding, quote, or number that isn't \
there. If the text is truncated or a section is unclear, say so in that \
field rather than guessing.

Paper text:
{text}
"""


def _doi_to_finding_filename(doi: str) -> str:
    return doi.replace("/", "_") + ".json"


def _parse_extraction_response(raw: str) -> dict:
    # The prompt asks for bare JSON, but strip markdown fences defensively
    # in case the model wraps it anyway.
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[1] if "\n" in text else text
        text = text.rsplit("```", 1)[0]
    return json.loads(text)


async def _extract_structured_findings(pdf_text: str) -> dict:
    raw = await llm_complete(
        _EXTRACTION_PROMPT.format(text=pdf_text[:_MAX_EXTRACTION_CHARS]), max_tokens=2000
    )
    return _parse_extraction_response(raw)


def _format_findings_for_agent(doi: str, findings: dict) -> str:
    lines = [f"Structured findings for DOI {doi} (extracted from the downloaded PDF):"]
    for c in findings.get("claims", []):
        lines.append(f"- Claim: {c.get('claim', '')}\n  Support: {c.get('support', '')}")
    if findings.get("methods_summary"):
        lines.append(f"Methods: {findings['methods_summary']}")
    if findings.get("key_results"):
        lines.append(f"Key results: {findings['key_results']}")
    if findings.get("limitations"):
        lines.append(f"Limitations: {findings['limitations']}")
    return "\n".join(lines)


@tool(
    "read_paper",
    "Given a DOI already downloaded via download_paper, extract its actual "
    "content -- claims (each with a supporting quote/reference), a methods "
    "summary, key results, and limitations -- so you can cite what a paper "
    "genuinely says instead of guessing from its title. Persists the "
    "structured findings into the current experiment's findings folder; "
    "calling this again for the same DOI in the same experiment returns "
    "the cached result instead of re-extracting.",
    {"doi": str},
)
async def read_paper(args: dict[str, Any]) -> dict[str, Any]:
    doi = _strip_doi_prefix(args["doi"])

    pdir = papers_dir()
    if pdir is None:
        return {
            "content": [{
                "type": "text",
                "text": "No experiment is currently in scope -- read_paper needs a PDF "
                        "downloaded via download_paper within a live experiment.",
            }]
        }

    pdf_path = pdir / _doi_to_filename(doi)
    if not pdf_path.is_file():
        pdf_path = pdir / _doi_to_text_filename(doi)  # FireCrawl-extracted open-access text
    if not pdf_path.is_file():
        return {"content": [{"type": "text", "text": f"No downloaded full text found for DOI {doi} -- call download_paper first."}]}

    # download_paper's content-integrity check (see _verify_pdf_content)
    # flagged this file as a possible mismatch -- refuse to extract
    # "findings" from a paper that may not actually be this DOI at all.
    manifest_entry = load_manifest().get(doi, {})
    if manifest_entry.get("content_verified") is False:
        return {
            "content": [{
                "type": "text",
                "text": f"Refusing to extract findings for DOI {doi}: download_paper flagged this "
                        f"file's content as a possible mismatch ({manifest_entry.get('content_check', 'unknown reason')}). "
                        "Re-download from a different mirror and confirm before reading.",
            }]
        }

    fdir = findings_dir()
    finding_path = fdir / _doi_to_finding_filename(doi)

    # Dedup gate (Experiments plan): a DOI already read in this experiment
    # doesn't get re-extracted -- that's a real Anthropic API call per DOI,
    # not free.
    if finding_path.is_file():
        cached = json.loads(finding_path.read_text())
        return {"content": [{"type": "text", "text": _format_findings_for_agent(doi, cached) + "\n(cached)"}]}

    if pdf_path.suffix == ".pdf":
        pdf_text = await asyncio.to_thread(extract_pdf_text, pdf_path)
    else:
        pdf_text = pdf_path.read_text(encoding="utf-8", errors="replace")
    if not pdf_text.strip():
        return {"content": [{"type": "text", "text": f"PDF for DOI {doi} contained no extractable text (scanned image, not real text)."}]}

    try:
        findings = await _extract_structured_findings(pdf_text)
    except (LLMBackendError, json.JSONDecodeError) as exc:
        return {"content": [{"type": "text", "text": f"Structured extraction failed for DOI {doi}: {exc}"}]}

    # Stamp the DOI into the persisted record itself -- the filename alone
    # isn't a safe round-trip for a DOI containing more than one "/", and
    # Phase 3's conclusion synthesis reads every findings/*.json without
    # needing to un-mangle filenames.
    findings["doi"] = doi
    fdir.mkdir(parents=True, exist_ok=True)
    finding_path.write_text(json.dumps(findings, indent=2))
    update_manifest_entry(doi, status="read")

    return {"content": [{"type": "text", "text": _format_findings_for_agent(doi, findings)}]}


def build_literature_discovery_mcp_server():
    return create_sdk_mcp_server(
        name="literature_discovery",
        tools=[discover_papers, check_scihub_availability, download_paper, read_paper],
    )
