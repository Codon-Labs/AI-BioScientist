"""Web paper discovery: given a researcher's request, build a deduplicated
list of research-paper identifiers (DOI / PMID / PMCID) found across the open
web -- not just inside one bibliographic index.

Pipeline (one tool call, `find_papers_web`):

  1. PLAN     An LLM call infers what the researcher is ultimately trying to
              ACHIEVE (not just the literal words) and expands that into a
              broad list of web-search queries: synonyms/aliases, evidence
              types, sub-questions, scholarly-site-scoped variants.
  2. SEARCH   Every query goes through OpenSERP's /mega/search (several
              engines at once). Hits are deduplicated by URL and ranked by
              reciprocal-rank fusion across queries.
  3. SCRAPE   Each result page is read with Firecrawl (fallback: OpenSERP's
              /extract). No result is trusted on its title alone.
  4. IDENTIFY Paper identifiers are pulled out by plain code, never by the
              LLM: from the URL, the page's citation metadata, the top of
              the page text, and the search snippet. Identifiers the page
              is *about* ("primary") are kept apart from identifiers merely
              *mentioned* in its body (reference lists), which are reported
              in their own section.
  5. VERIFY   Every identifier is looked up in OpenAlex (batched). An ID
              OpenAlex confirms gets real bibliographic metadata, open-access
              status and a retraction flag; one it can't confirm is listed
              separately as unverified. PMIDs/PMCIDs/arXiv IDs are mapped
              onto the same work as their DOI, so each paper appears once.

Design choices worth knowing before editing:

  * Scraped page text NEVER reaches the agent's LLM. The only LLM call is
    query planning (input: the researcher's own request). Everything the
    agent sees afterwards is OpenAlex metadata or a bare identifier, which
    removes the prompt-injection route a "return the page text" tool would
    open. Search-result titles for unverified IDs are deliberately not shown.
  * Targets are checked before any request leaves this process: private,
    loopback, link-local, CGNAT/tailnet and *.local-style hosts are refused
    (the scraper often runs next to internal services), as are shadow-
    library hosts, which keeps this tool on the same open-web-only side of
    the line as app/link_ingestion.py. Redirects and DNS rebinding after the
    check are NOT covered -- the scraper follows redirects itself.
  * Every stage degrades instead of failing: planner down -> mechanical
    query set; Firecrawl down -> OpenSERP /extract; page unreadable -> the
    URL/snippet are still searched for IDs; time budget exceeded -> partial
    results, and the report says so.
  * The full result (queries, per-page outcomes, every ID) is written to the
    current experiment's web_discovery/ folder, and each verified paper is
    added to the papers.json manifest as status="discovered" (never
    downgrading an existing status), so download_paper/read_paper dedup
    against it like any discover_papers result.

This module finds *identifiers*. It does not download PDFs.
"""
import asyncio
import ipaddress
import json
import logging
import re
import socket
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, unquote, urlencode, urlparse, urlunparse

import httpx
from claude_agent_sdk import create_sdk_mcp_server, tool

from app.config import settings
from app.experiment_context import (
    current_experiment_dir,
    load_manifest,
    update_manifest_entry,
)
from app.llm_backend import LLMBackendError
from app.llm_backend import complete as llm_complete
from app.tools.literature_discovery import _openalex_get

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# Identifier extraction (pure functions, no I/O)
# --------------------------------------------------------------------------

DOI_RE = re.compile(r"10\.\d{4,9}/[^\s\"'<>\[\]{}|\\^`]+", re.IGNORECASE)
_PMID_TEXT_RE = re.compile(r"\bPMID:?\s*(\d{4,9})\b", re.IGNORECASE)
_PMCID_RE = re.compile(r"\b(PMC\d{5,9})\b", re.IGNORECASE)

_PUBMED_URL_RES = (
    re.compile(r"pubmed\.ncbi\.nlm\.nih\.gov/(\d{1,9})(?:[/?#]|$)", re.IGNORECASE),
    re.compile(r"ncbi\.nlm\.nih\.gov/pubmed/(\d{1,9})(?:[/?#]|$)", re.IGNORECASE),
    re.compile(r"europepmc\.org/(?:article|abstract)/med/(\d{1,9})(?:[/?#]|$)", re.IGNORECASE),
)
_ARXIV_URL_RE = re.compile(
    r"arxiv\.org/(?:abs|pdf|html)/(\d{4}\.\d{4,5}|[a-z\-]+(?:\.[A-Za-z]{2})?/\d{7})(?:v\d+)?",
    re.IGNORECASE,
)

# Metadata keys that carry a paper's own identifier. Matched case-insensitively
# as substrings, so publisher variants (citation_doi, dc.identifier.doi,
# prism.doi, bepress_citation_doi, ...) are all caught without a per-site list.
_META_ID_KEY_HINTS = ("doi", "identifier", "pmid", "pmcid", "arxiv")

_TRAILING_PATH_NOISE = re.compile(
    r"(?:/|\.)(?:full\.pdf|full|pdf|epdf|abstract|fulltext|figures-tables|references|related|supplementary-material)$",
    re.IGNORECASE,
)

HEAD_WINDOW_CHARS = 3000
# A page whose top section lists more DOIs than this is a listing/review/
# search-results page, not a single paper: its DOIs are "mentioned", not primary.
MAX_HEAD_DOIS_FOR_PRIMARY = 2


def clean_doi(raw: str) -> str | None:
    """Normalize a DOI candidate scraped out of free text/URL: decode %2F,
    drop query/fragment, trim trailing punctuation and path noise
    (/pdf, /full, .full.pdf ...), strip bioRxiv/medRxiv version suffixes,
    lowercase. Returns None if nothing DOI-shaped is left."""
    d = unquote(raw).strip()
    d = d.split("?")[0].split("#")[0]
    changed = True
    while changed and d:
        changed = False
        before = d
        d = d.rstrip(".,;:'\"")
        # A trailing ")" is only noise if unbalanced: 10.1016/S0140-6736(20)30183-5
        # ends in "5", but a DOI cited in prose "(doi 10.1/abc)" ends in ")".
        while d.endswith(")") and d.count(")") > d.count("("):
            d = d[:-1]
        d = _TRAILING_PATH_NOISE.sub("", d)
        changed = d != before
    d = d.lower()
    if d.startswith("10.1101/"):  # bioRxiv / medRxiv: drop versions and rendering suffixes
        d = re.sub(r"\.full.*$", "", d)
        d = re.sub(r"v\d+$", "", d)
    if not re.fullmatch(r"10\.\d{4,9}/\S+", d) or len(d) > 200:
        return None
    return d


def dois_in_text(text: str) -> list[str]:
    seen: dict[str, None] = {}
    for m in DOI_RE.finditer(text or ""):
        d = clean_doi(m.group(0))
        if d:
            seen.setdefault(d)
    return list(seen)


@dataclass
class Ids:
    dois: list[str] = field(default_factory=list)
    pmids: list[str] = field(default_factory=list)
    pmcids: list[str] = field(default_factory=list)

    def add_doi(self, d: str | None) -> None:
        if d and d not in self.dois:
            self.dois.append(d)

    def add_pmid(self, p: str | None) -> None:
        if p and p not in self.pmids:
            self.pmids.append(p)

    def add_pmcid(self, c: str | None) -> None:
        if c and c.upper() not in self.pmcids:
            self.pmcids.append(c.upper())

    def __bool__(self) -> bool:
        return bool(self.dois or self.pmids or self.pmcids)

    def merge(self, other: "Ids") -> None:
        for d in other.dois:
            self.add_doi(d)
        for p in other.pmids:
            self.add_pmid(p)
        for c in other.pmcids:
            self.add_pmcid(c)


def ids_from_url(url: str) -> Ids:
    """Identifiers encoded in the URL itself (doi.org/..., publisher /doi/ or
    /article/10.x paths, PubMed/PMC/EuropePMC/arXiv/bioRxiv links)."""
    ids = Ids()
    decoded = unquote(url)
    for d in dois_in_text(decoded):
        ids.add_doi(d)
    for rx in _PUBMED_URL_RES:
        m = rx.search(decoded)
        if m:
            ids.add_pmid(m.group(1))
    host = (urlparse(url).hostname or "").lower()
    if "ncbi.nlm.nih.gov" in host or "europepmc.org" in host:
        for m in _PMCID_RE.finditer(decoded):
            ids.add_pmcid(m.group(1))
    m = _ARXIV_URL_RE.search(decoded)
    if m:
        ids.add_doi(f"10.48550/arxiv.{m.group(1).lower()}")
    return ids


def ids_from_metadata(meta: dict[str, Any] | None) -> Ids:
    """Identifiers a page declares about itself in its <meta> tags / JSON-LD
    (as exposed by Firecrawl's `metadata`). Only keys that look like
    identifiers are read, so a DOI inside a free-text description or an
    og:url of some other page is not mistaken for the page's own paper."""
    ids = Ids()
    if not isinstance(meta, dict):
        return ids
    for key, value in meta.items():
        k = str(key).lower()
        if not any(h in k for h in _META_ID_KEY_HINTS):
            continue
        values = value if isinstance(value, list) else [value]
        for v in values:
            if not isinstance(v, str):
                continue
            for d in dois_in_text(v):
                ids.add_doi(d)
            if "pmid" in k and re.fullmatch(r"\d{4,9}", v.strip()):
                ids.add_pmid(v.strip())
            if "pmcid" in k:
                m = _PMCID_RE.search(v)
                if m:
                    ids.add_pmcid(m.group(1))
            if "arxiv" in k:
                m = re.search(r"(\d{4}\.\d{4,5})", v)
                if m:
                    ids.add_doi(f"10.48550/arxiv.{m.group(1)}")
    return ids


def ids_from_head_text(text: str) -> Ids:
    """Identifiers printed in the top of a page / a search snippet. Accepted
    as the page's own only when there are few of them (see
    MAX_HEAD_DOIS_FOR_PRIMARY); otherwise the caller treats them as mentions."""
    ids = Ids()
    head = (text or "")[:HEAD_WINDOW_CHARS]
    for d in dois_in_text(head):
        ids.add_doi(d)
    for m in _PMID_TEXT_RE.finditer(head):
        ids.add_pmid(m.group(1))
    for m in _PMCID_RE.finditer(head):
        ids.add_pmcid(m.group(1))
    return ids


# --------------------------------------------------------------------------
# Target safety
# --------------------------------------------------------------------------

# Shadow-library / pirate-mirror hosts are never fetched by this tool.
BLOCKED_HOST_PATTERNS = ("sci-hub", "scihub", "libgen", "z-lib", "zlibrary", "annas-archive", "library.lol")
_INTERNAL_SUFFIXES = (".local", ".internal", ".lan", ".home", ".localdomain", ".ts.net", ".corp")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale lives here


def _ip_is_internal(ip: ipaddress._BaseAddress) -> bool:
    return bool(
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
        or ip.is_multicast or ip.is_unspecified
        or (ip.version == 4 and ip in _CGNAT)
    )


async def _resolve_host(host: str) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [i[4][0] for i in infos]


async def check_target(url: str) -> str | None:
    """None if the URL is safe to hand to the scraper, else a short reason."""
    try:
        p = urlparse(url)
    except ValueError:
        return "malformed URL"
    if p.scheme not in ("http", "https"):
        return "not an http(s) URL"
    host = (p.hostname or "").lower()
    if not host:
        return "no host"
    if any(pat in host for pat in BLOCKED_HOST_PATTERNS):
        return "blocked source (shadow library)"
    if host == "localhost" or host.endswith(_INTERNAL_SUFFIXES):
        return "internal hostname"
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        return "internal address" if _ip_is_internal(literal) else None
    try:
        addrs = await _resolve_host(host)
    except OSError:
        return "host did not resolve"
    for a in addrs:
        try:
            if _ip_is_internal(ipaddress.ip_address(a)):
                return "resolves to an internal address"
        except ValueError:
            return "unparseable address"
    return None


_TRACKING_PARAMS = ("utm_", "fbclid", "gclid", "mc_cid", "mc_eid", "ref", "source")


def normalize_url(url: str) -> str:
    p = urlparse(url.strip())
    query = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
             if not k.lower().startswith(_TRACKING_PARAMS)]
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower(), path, "", urlencode(query), ""))


# --------------------------------------------------------------------------
# Stage 1: plan
# --------------------------------------------------------------------------

_PLAN_PROMPT = """\
You are the query planner for a biomedical literature-discovery system. A \
researcher has made the request below. Your job has two steps.

STEP 1 - OBJECTIVE. Decide what the researcher is ultimately trying to \
ACHIEVE with this request (the end goal behind the words: e.g. choosing a \
drug target, understanding a resistance mechanism, building a reading list \
for a grant, checking whether something has been done before). State it in \
one or two sentences. Note which kinds of evidence would serve that goal \
(primary studies, reviews, trials, preprints, methods papers...).

STEP 2 - QUERIES. Write the broadest sensible set of plain web-search \
queries (the kind typed into Google/Bing) that together would surface every \
paper relevant to that objective. Cover, where they apply:
  - the core topic in several phrasings, plus synonyms, aliases, gene \
symbols, drug brand/generic names, abbreviations and older terminology;
  - each distinct sub-question the objective implies, not only the literal \
topic;
  - evidence types: review, systematic review, meta-analysis, clinical \
trial, mechanism, biomarker, preprint, methods;
  - scholarly-site-scoped versions of the most important phrasings using \
site: (pubmed.ncbi.nlm.nih.gov, europepmc.org, ncbi.nlm.nih.gov/pmc, \
biorxiv.org, medrxiv.org, arxiv.org) and filetype:pdf variants.
Each query under 120 characters, no duplicates, at most {MAX} queries.

Reply with ONLY a JSON object, no prose, no code fences:
{"objective": "...", "queries": ["...", "..."]}

RESEARCHER'S REQUEST:
<<<
{GOAL}
>>>
"""


def _fallback_queries(goal: str) -> list[str]:
    g = " ".join(goal.split())[:200]
    return [
        g,
        f"{g} review",
        f"{g} site:pubmed.ncbi.nlm.nih.gov",
        f"{g} site:europepmc.org",
        f"{g} site:biorxiv.org",
        f"{g} filetype:pdf",
    ]


def parse_plan(raw: str, max_queries: int) -> tuple[str, list[str]]:
    """Extract (objective, queries) from the planner's reply. Raises ValueError
    if nothing usable is in it."""
    start, end = raw.find("{"), raw.rfind("}")
    if start == -1 or end <= start:
        raise ValueError("no JSON object in planner reply")
    data = json.loads(raw[start : end + 1])
    queries_raw = data.get("queries")
    if not isinstance(queries_raw, list):
        # ValueError on purpose (not TypeError): plan_queries catches ValueError
        # for every "reply was unusable" case, so they share one fallback path.
        raise ValueError("planner reply has no 'queries' list")  # noqa: TRY004
    seen: set[str] = set()
    queries: list[str] = []
    for q in queries_raw:
        if not isinstance(q, str):
            continue
        q = " ".join(q.split())[:200]
        if len(q) < 3 or q.lower() in seen:
            continue
        seen.add(q.lower())
        queries.append(q)
        if len(queries) >= max_queries:
            break
    if not queries:
        raise ValueError("planner returned no usable queries")
    objective = data.get("objective")
    return (objective.strip() if isinstance(objective, str) else ""), queries


async def plan_queries(goal: str, max_queries: int) -> tuple[str, list[str], str | None]:
    """(objective, queries, warning). On planner failure returns a mechanical
    query set and a warning saying so -- never fabricates an objective."""
    prompt = _PLAN_PROMPT.replace("{MAX}", str(max_queries)).replace("{GOAL}", goal)
    try:
        raw = await llm_complete(prompt, max_tokens=2500)
        objective, queries = parse_plan(raw, max_queries)
        return objective, queries, None
    except (LLMBackendError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("Query planning failed (%s); using mechanical query set.", exc)
        return "", _fallback_queries(goal)[:max_queries], (
            f"query planner unavailable ({type(exc).__name__}); used a mechanical query set "
            "-- the objective was NOT inferred"
        )


# --------------------------------------------------------------------------
# Stage 2: search
# --------------------------------------------------------------------------

RRF_K = 60


async def _search_one(
    client: httpx.AsyncClient, query: str, limit: int, sem: asyncio.Semaphore
) -> tuple[list[dict], str | None]:
    base = settings.openserp_url.rstrip("/")
    async with sem:
        try:
            resp = await client.get(
                f"{base}/mega/search",
                params={"text": query, "limit": limit, "engines": settings.openserp_engines},
                timeout=90.0,
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            return [], f"{type(exc).__name__}: {exc}"[:200]
    hits = []
    for i, r in enumerate(data.get("results") or [], start=1):
        url = r.get("url")
        if isinstance(url, str) and url.startswith("http"):
            hits.append({"url": url, "title": r.get("title") or "", "snippet": r.get("snippet") or "", "rank": i})
    return hits, None


@dataclass
class Hit:
    url: str
    title: str = ""
    snippet: str = ""
    queries: set[str] = field(default_factory=set)
    score: float = 0.0


def fuse_hits(per_query: dict[str, list[dict]]) -> dict[str, Hit]:
    """Deduplicate hits by normalized URL and score each by reciprocal-rank
    fusion across queries (a URL ranking well for many queries wins)."""
    fused: dict[str, Hit] = {}
    for query, hits in per_query.items():
        for h in hits:
            key = normalize_url(h["url"])
            hit = fused.setdefault(key, Hit(url=h["url"], title=h["title"], snippet=h["snippet"]))
            if query not in hit.queries:
                hit.queries.add(query)
                hit.score += 1.0 / (RRF_K + h["rank"])
            if not hit.snippet and h["snippet"]:
                hit.snippet = h["snippet"]
    return fused


# --------------------------------------------------------------------------
# Stage 3: scrape
# --------------------------------------------------------------------------

_WALL_MARKERS = (
    "cookies must be enabled", "enable javascript", "just a moment", "verify you are human",
    "access denied", "attention required", "are you a robot", "checking your browser",
)


@dataclass
class Page:
    url: str
    outcome: str = "pending"  # ok | walled | failed | refused | skipped
    detail: str = ""
    engine: str = ""  # firecrawl | openserp-extract | ""
    markdown: str = ""
    metadata: dict = field(default_factory=dict)


@dataclass
class ScrapeState:
    firecrawl_failures: int = 0
    firecrawl_disabled: bool = False
    deadline: float = 0.0


def _looks_walled(markdown: str, status: Any) -> bool:
    if isinstance(status, int) and status >= 400:
        return True
    low = (markdown or "")[:1500].lower()
    return len(markdown or "") < 200 or any(m in low for m in _WALL_MARKERS)


async def _scrape_firecrawl(client: httpx.AsyncClient, url: str) -> tuple[str, dict, Any]:
    resp = await client.post(
        f"{settings.firecrawl_url.rstrip('/')}/v2/scrape",
        json={"url": url, "formats": ["markdown"], "timeout": 30000},
        timeout=75.0,
    )
    resp.raise_for_status()
    data = resp.json().get("data") or {}
    meta = data.get("metadata") or {}
    return data.get("markdown") or "", meta, meta.get("statusCode")


async def _scrape_openserp_extract(client: httpx.AsyncClient, url: str) -> tuple[str, dict, Any]:
    resp = await client.get(
        f"{settings.openserp_url.rstrip('/')}/extract", params={"url": url, "mode": "auto"}, timeout=60.0
    )
    resp.raise_for_status()
    data = resp.json()
    return data.get("markdown") or data.get("text") or "", {}, None


async def scrape_page(client: httpx.AsyncClient, url: str, state: ScrapeState, sem: asyncio.Semaphore) -> Page:
    page = Page(url=url)
    refusal = await check_target(url)
    if refusal:
        page.outcome, page.detail = "refused", refusal
        return page
    async with sem:
        if time.monotonic() > state.deadline:
            page.outcome, page.detail = "skipped", "time budget exhausted"
            return page
        walled_detail = ""
        if settings.firecrawl_url and not state.firecrawl_disabled:
            try:
                md, meta, status = await _scrape_firecrawl(client, url)
                page.metadata = meta
                if not _looks_walled(md, status):
                    page.outcome, page.engine, page.markdown = "ok", "firecrawl", md
                    return page
                walled_detail = f"firecrawl: unusable page (status {status}, {len(md)} chars)"
            except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
                state.firecrawl_failures += 1
                if state.firecrawl_failures >= 3:
                    state.firecrawl_disabled = True
                walled_detail = f"firecrawl unreachable ({type(exc).__name__})"
            except (httpx.HTTPError, ValueError) as exc:
                walled_detail = f"firecrawl error ({type(exc).__name__})"
        try:
            md, meta, status = await _scrape_openserp_extract(client, url)
            if not _looks_walled(md, status):
                page.outcome, page.engine, page.markdown = "ok", "openserp-extract", md
                return page
            page.outcome = "walled"
            page.detail = (walled_detail + "; " if walled_detail else "") + "openserp-extract: unusable page"
        except (httpx.HTTPError, ValueError) as exc:
            page.outcome = "failed"
            page.detail = (walled_detail + "; " if walled_detail else "") + f"openserp-extract error ({type(exc).__name__})"
    return page


# --------------------------------------------------------------------------
# Stage 4: identify
# --------------------------------------------------------------------------


@dataclass
class PageIds:
    """What one result page tells us. `primary` groups are papers the page is
    about (each group = one paper's ids); `mentioned` are DOIs found deeper in
    the body (references etc.)."""
    url: str
    primary: list[Ids] = field(default_factory=list)
    mentioned: list[str] = field(default_factory=list)
    via: str = ""  # url | meta | head | snippet | ""


def identify(url: str, snippet: str, page: Page | None) -> PageIds:
    out = PageIds(url=url)

    one = ids_from_url(url)
    if page is not None and page.metadata:
        one.merge(ids_from_metadata(page.metadata))
    if one:
        out.primary.append(one)
        out.via = "url" if ids_from_url(url) else "meta"

    head_source = (page.markdown if page is not None and page.markdown else "") or ""
    head = ids_from_head_text(head_source) if head_source else Ids()
    snip = ids_from_head_text(snippet)

    if not out.primary:
        # No identifier from URL/metadata: fall back to the top of the page,
        # then the search snippet. A page listing many DOIs up top is a
        # listing, not a paper.
        for source_name, ids in (("head", head), ("snippet", snip)):
            if ids and len(ids.dois) <= MAX_HEAD_DOIS_FOR_PRIMARY:
                for d in ids.dois:
                    out.primary.append(Ids(dois=[d]))
                for p in ids.pmids:
                    out.primary.append(Ids(pmids=[p]))
                for c in ids.pmcids:
                    out.primary.append(Ids(pmcids=[c]))
                out.via = source_name
                break

    primary_dois = {d for g in out.primary for d in g.dois}
    if page is not None and page.markdown:
        out.mentioned = [d for d in dois_in_text(page.markdown[:400_000]) if d not in primary_dois]
    return out


# --------------------------------------------------------------------------
# Stage 5: verify against OpenAlex
# --------------------------------------------------------------------------

_OPENALEX_SELECT = "id,doi,title,publication_year,type,open_access,cited_by_count,is_retracted,ids"
_OPENALEX_CHUNK = 40


def _work_record(w: dict) -> dict:
    oa = w.get("open_access") or {}
    ids = w.get("ids") or {}
    pmid = re.search(r"(\d+)\s*$", ids.get("pmid") or "")
    # OpenAlex writes this as ".../pmc/articles/12108591" -- digits only, NO "PMC"
    # prefix (found live: requiring the prefix left every PMC-identified
    # paper "unconfirmed"). Accept either form and normalise to "PMC<digits>".
    pmcid = re.search(r"(?:PMC)?(\d{5,9})\s*/?$", ids.get("pmcid") or "", re.IGNORECASE)
    doi = clean_doi((w.get("doi") or "").replace("https://doi.org/", ""))
    return {
        "openalex_id": w.get("id"),
        "doi": doi,
        "title": (w.get("title") or "").strip(),
        "year": w.get("publication_year"),
        "type": w.get("type"),
        "is_oa": bool(oa.get("is_oa")),
        "oa_status": oa.get("oa_status"),
        "oa_url": oa.get("oa_url"),
        "cited_by": w.get("cited_by_count") or 0,
        "retracted": bool(w.get("is_retracted")),
        "pmid": pmid.group(1) if pmid else None,
        "pmcid": f"PMC{pmcid.group(1)}" if pmcid else None,
    }


async def _openalex_batch(client: httpx.AsyncClient, filter_name: str, values: list[str], sem: asyncio.Semaphore) -> list[dict]:
    # Values containing "," or "|" can't be put in an OpenAlex OR-filter safely.
    values = [v for v in values if "," not in v and "|" not in v]
    chunks = [values[i : i + _OPENALEX_CHUNK] for i in range(0, len(values), _OPENALEX_CHUNK)]

    async def one(chunk: list[str]) -> list[dict]:
        async with sem:
            try:
                resp = await _openalex_get(
                    client,
                    {"filter": f"{filter_name}:{'|'.join(chunk)}", "per_page": len(chunk), "select": _OPENALEX_SELECT},
                )
                resp.raise_for_status()
                return resp.json().get("results", [])
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning("OpenAlex lookup (%s, %d ids) failed: %s", filter_name, len(chunk), exc)
                return []

    results = await asyncio.gather(*(one(c) for c in chunks))
    return [w for batch in results for w in batch]


@dataclass
class Resolver:
    by_doi: dict[str, dict] = field(default_factory=dict)
    by_pmid: dict[str, dict] = field(default_factory=dict)
    by_pmcid: dict[str, dict] = field(default_factory=dict)

    def add(self, rec: dict) -> None:
        if rec["doi"]:
            self.by_doi[rec["doi"]] = rec
        if rec["pmid"]:
            self.by_pmid[rec["pmid"]] = rec
        if rec["pmcid"]:
            self.by_pmcid[rec["pmcid"]] = rec

    def lookup(self, ids: Ids) -> dict | None:
        for d in ids.dois:
            if d in self.by_doi:
                return self.by_doi[d]
        for p in ids.pmids:
            if p in self.by_pmid:
                return self.by_pmid[p]
        for c in ids.pmcids:
            if c in self.by_pmcid:
                return self.by_pmcid[c]
        return None


def doi_variants(doi: str) -> list[str]:
    """Plausible corrections for a DOI that scraped out with junk attached --
    only ever tried when the DOI as scraped was NOT confirmed. Covers a
    "~slug" tail, a bioRxiv/medRxiv-style "v1" version suffix (on any
    prefix: bioRxiv's DOI prefix has changed), and URL path tails such as
    "10.1158/0008-5472.can-26-1379/789527/some-title-slug" (cut back one
    "/segment" at a time, at most 3, never into the registrant prefix).
    A shortened DOI could in principle name a different real paper, so a
    variant that resolves is reported under the original scraped ID's
    page, not silently substituted for it."""
    out: list[str] = []

    def add(d: str) -> None:
        if d and d != doi and d not in out and re.fullmatch(r"10\.\d{4,9}/\S+", d):
            out.append(d)

    base = doi.split("~")[0]
    add(base)
    add(re.sub(r"v\d+$", "", base))
    d = base
    for _ in range(3):
        head, sep, _tail = d.rpartition("/")
        if not sep or "/" not in head:  # keep "10.xxxx/<suffix>" intact
            break
        d = head
        add(d)
        add(re.sub(r"v\d+$", "", d))
    return out


async def resolve_ids(client: httpx.AsyncClient, dois: list[str], pmids: list[str], pmcids: list[str]) -> Resolver:
    sem = asyncio.Semaphore(3)
    res = Resolver()
    batches = await asyncio.gather(
        _openalex_batch(client, "doi", sorted(set(dois)), sem),
        _openalex_batch(client, "pmid", sorted(set(pmids)), sem),
        _openalex_batch(client, "pmcid", sorted(set(pmcids)), sem),
    )
    for works in batches:
        for w in works:
            res.add(_work_record(w))

    # Second pass: DOIs OpenAlex didn't recognise get a few cleaned-up
    # variants tried; a hit is stored under the ORIGINAL scraped string so
    # the page that produced it still resolves.
    missing = [d for d in sorted(set(dois)) if d not in res.by_doi]
    variant_of: dict[str, list[str]] = {d: doi_variants(d) for d in missing}
    candidates = sorted({v for vs in variant_of.values() for v in vs})
    if candidates:
        found = Resolver()
        for w in await _openalex_batch(client, "doi", candidates, sem):
            found.add(_work_record(w))
        for original, variants in variant_of.items():
            for v in variants:
                if v in found.by_doi:
                    res.by_doi[original] = found.by_doi[v]
                    res.add(found.by_doi[v])
                    break
    return res


# --------------------------------------------------------------------------
# Assemble
# --------------------------------------------------------------------------


@dataclass
class Paper:
    key: str
    ids: Ids = field(default_factory=Ids)
    record: dict | None = None
    urls: list[str] = field(default_factory=list)
    queries: set[str] = field(default_factory=set)
    score: float = 0.0
    via: set[str] = field(default_factory=set)

    @property
    def verified(self) -> bool:
        return self.record is not None


def assemble(page_ids: list[PageIds], hits: dict[str, Hit], resolver: Resolver) -> dict[str, Paper]:
    papers: dict[str, Paper] = {}
    for pi in page_ids:
        hit = hits.get(normalize_url(pi.url))
        for group in pi.primary:
            rec = resolver.lookup(group)
            if rec is not None:
                key = rec["openalex_id"] or f"doi:{rec['doi']}"
            elif group.dois:
                key = f"doi:{group.dois[0]}"
            elif group.pmids:
                key = f"pmid:{group.pmids[0]}"
            else:
                key = f"pmcid:{group.pmcids[0]}"
            paper = papers.setdefault(key, Paper(key=key, record=rec))
            paper.ids.merge(group)
            if rec is not None:
                paper.ids.add_doi(rec["doi"])
                paper.ids.add_pmid(rec["pmid"])
                paper.ids.add_pmcid(rec["pmcid"])
            if pi.url not in paper.urls:
                paper.urls.append(pi.url)
            paper.via.add(pi.via)
            if hit is not None:
                paper.queries |= hit.queries
                paper.score += hit.score
    return papers


def rank_papers(papers: dict[str, Paper]) -> list[Paper]:
    return sorted(
        papers.values(),
        key=lambda p: (-p.verified, -p.score, -((p.record or {}).get("cited_by") or 0)),
    )


# --------------------------------------------------------------------------
# Orchestration
# --------------------------------------------------------------------------


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(follow_redirects=True, headers={"User-Agent": "OpenBioLab-research-agent/1.0"})


async def run_discovery(goal: str, client: httpx.AsyncClient | None = None) -> dict:
    """Run the whole pipeline and return a JSON-serialisable report dict."""
    started = time.monotonic()
    state = ScrapeState(deadline=started + settings.web_discovery_time_budget_seconds)
    own_client = client is None
    client = client or _new_client()
    try:
        objective, queries, plan_warning = await plan_queries(goal, settings.web_discovery_max_queries)

        # --- search
        search_sem = asyncio.Semaphore(settings.web_discovery_search_concurrency)
        results = await asyncio.gather(
            *(_search_one(client, q, settings.web_discovery_results_per_query, search_sem) for q in queries)
        )
        per_query: dict[str, list[dict]] = {}
        search_errors: dict[str, str] = {}
        for q, (hits_for_q, err) in zip(queries, results):
            per_query[q] = hits_for_q
            if err:
                search_errors[q] = err
        hits = fuse_hits(per_query)

        # --- scrape the best-ranked unique URLs
        ranked_urls = sorted(hits, key=lambda k: -hits[k].score)
        to_scrape = ranked_urls[: settings.web_discovery_max_pages]
        scrape_sem = asyncio.Semaphore(settings.web_discovery_scrape_concurrency)
        pages = await asyncio.gather(*(scrape_page(client, hits[k].url, state, scrape_sem) for k in to_scrape))
        page_by_key = dict(zip(to_scrape, pages))

        # --- identify (every hit, scraped or not: URL/snippet still carry IDs)
        page_ids = [identify(h.url, h.snippet, page_by_key.get(k)) for k, h in hits.items()]

        # --- verify
        want_dois: set[str] = set()
        want_pmids: set[str] = set()
        want_pmcids: set[str] = set()
        mention_pages: dict[str, set[str]] = defaultdict(set)
        for pi in page_ids:
            for g in pi.primary:
                want_dois.update(g.dois)
                want_pmids.update(g.pmids)
                want_pmcids.update(g.pmcids)
            for d in pi.mentioned:
                mention_pages[d].add(pi.url)
        primary_dois = set(want_dois)
        top_mentions = [
            d for d, urls in sorted(mention_pages.items(), key=lambda kv: -len(kv[1]))
            if d not in primary_dois and len(urls) >= 2
        ][:40]
        resolver = await resolve_ids(client, sorted(want_dois | set(top_mentions)), sorted(want_pmids), sorted(want_pmcids))

        papers = rank_papers(assemble(page_ids, hits, resolver))

        mentions = []
        for d in top_mentions:
            rec = resolver.by_doi.get(d)
            mentions.append({"doi": d, "pages": len(mention_pages[d]), "record": rec})

        outcomes = Counter(p.outcome for p in pages)
        engines = Counter(p.engine for p in pages if p.engine)
        return {
            "goal": goal,
            "objective": objective,
            "plan_warning": plan_warning,
            "queries": queries,
            "search_errors": search_errors,
            "unique_urls": len(hits),
            "pages_attempted": len(pages),
            "page_outcomes": dict(outcomes),
            "scrape_engines": dict(engines),
            "firecrawl_disabled_midrun": state.firecrawl_disabled,
            "time_budget_exceeded": time.monotonic() > state.deadline,
            "elapsed_seconds": round(time.monotonic() - started, 1),
            "papers": [_paper_dict(p) for p in papers],
            "mentions": mentions,
            "page_details": [
                {"url": p.url, "outcome": p.outcome, "detail": p.detail, "engine": p.engine} for p in pages
            ],
            "created_at": datetime.now(UTC).isoformat(),
        }
    finally:
        if own_client:
            await client.aclose()


def _paper_dict(p: Paper) -> dict:
    return {
        "key": p.key,
        "verified": p.verified,
        "dois": p.ids.dois,
        "pmids": p.ids.pmids,
        "pmcids": p.ids.pmcids,
        "record": p.record,
        "urls": p.urls,
        "found_by_queries": len(p.queries),
        "found_on_pages": len(p.urls),
        "score": round(p.score, 5),
        "identified_via": sorted(v for v in p.via if v),
    }


# --------------------------------------------------------------------------
# Output
# --------------------------------------------------------------------------

MAX_LISTED = 60


def _paper_line(p: dict) -> str:
    rec = p["record"]
    doi = (rec or {}).get("doi") or (p["dois"][0] if p["dois"] else None)
    ident = f"DOI {doi}" if doi else (f"PMID {p['pmids'][0]}" if p["pmids"] else f"PMCID {p['pmcids'][0]}")
    other = []
    if doi and p["pmids"]:
        other.append(f"PMID {p['pmids'][0]}")
    if p["pmcids"]:
        other.append(p["pmcids"][0])
    tail = f"[found by {p['found_by_queries']} queries on {p['found_on_pages']} pages"
    if rec:
        oa = f"open access, {rec['oa_status']}: {rec['oa_url']}" if rec["is_oa"] and rec["oa_url"] else (
            "open access" if rec["is_oa"] else "not open access"
        )
        flag = " -- ⚠️ RETRACTED (OpenAlex)" if rec["retracted"] else ""
        head = f"- {ident}: {rec['title'] or '(untitled)'} ({rec['year']}) -- {oa}{flag}"
        tail += f", cited by {rec['cited_by']}"
    else:
        # Title deliberately omitted: for an ID OpenAlex couldn't confirm the
        # only title available is attacker-controllable search-result text.
        host = urlparse(p["urls"][0]).hostname if p["urls"] else "?"
        head = f"- {ident}: (not confirmed in OpenAlex; seen on {host})"
    return head + (f" ({', '.join(other)})" if other else "") + " " + tail + "]"


def render_report(report: dict, artifact_path: str | None) -> str:
    papers = report["papers"]
    verified = [p for p in papers if p["verified"]]
    unverified = [p for p in papers if not p["verified"]]
    lines = [
        "Web paper discovery (OpenSERP search + page scraping, IDs verified against OpenAlex)",
        f"Objective inferred from the request: {report['objective'] or '(not inferred)'}",
        f"Queries: {len(report['queries'])} run"
        + (f", {len(report['search_errors'])} failed" if report["search_errors"] else "")
        + f" | unique result URLs: {report['unique_urls']} | scraped: {report['page_outcomes'].get('ok', 0)} readable of "
        f"{report['pages_attempted']} attempted"
        + (f" ({', '.join(f'{k} {v}' for k, v in report['page_outcomes'].items() if k != 'ok')})"
           if any(k != 'ok' for k in report['page_outcomes']) else "")
        + f" | {report['elapsed_seconds']}s",
    ]
    if report["plan_warning"]:
        lines.append(f"⚠️ {report['plan_warning']}")
    if report["firecrawl_disabled_midrun"]:
        lines.append("⚠️ Firecrawl became unreachable mid-run; remaining pages were read through OpenSERP /extract.")
    elif not settings.firecrawl_url:
        lines.append("Note: Firecrawl is not configured; pages were read through OpenSERP /extract only.")
    if report["time_budget_exceeded"]:
        lines.append("⚠️ Time budget reached; later pages were skipped, so this list is partial.")
    lines.append(
        f"Papers found: {len(verified)} confirmed in OpenAlex"
        + (f", {len(unverified)} identified but unconfirmed" if unverified else "")
        + ". Ranked by how many queries/pages surfaced each paper."
    )
    lines.append("")
    for p in verified[:MAX_LISTED]:
        lines.append(_paper_line(p))
    if len(verified) > MAX_LISTED:
        lines.append(f"... and {len(verified) - MAX_LISTED} more confirmed papers (full list in the saved file).")
    if unverified:
        lines += ["", "Identified but NOT confirmed in OpenAlex (may be new, mistyped, or not a paper):"]
        lines += [_paper_line(p) for p in unverified[:15]]
        if len(unverified) > 15:
            lines.append(f"... and {len(unverified) - 15} more.")
    mentions = [m for m in report["mentions"] if m["record"]]
    if mentions:
        lines += ["", "Frequently cited inside the scraped pages (reference lists etc.), not themselves search hits:"]
        for m in mentions[:15]:
            r = m["record"]
            lines.append(f"- DOI {r['doi']}: {r['title'] or '(untitled)'} ({r['year']}) [mentioned on {m['pages']} pages]")
    if artifact_path:
        lines += ["", f"Full result (all queries, every page outcome, every ID) saved to: {artifact_path}"]
    lines += [
        "",
        (
            "These are candidates found by search, not a systematic review: coverage depends on what the "
            "search engines surfaced. Use the DOIs/PMIDs above as the citable references; do not invent any."
        ),
    ]
    return "\n".join(lines)


def _persist(report: dict) -> str | None:
    """Write the full report into the current experiment's folder and record
    verified papers in the papers.json manifest. No-op outside an experiment."""
    exp_dir = current_experiment_dir.get()
    if exp_dir is None:
        return None
    out_dir = exp_dir / "web_discovery"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}.json"
    path.write_text(json.dumps(report, indent=2, default=str))

    existing = load_manifest()
    for p in report["papers"]:
        rec = p["record"]
        if not rec or not rec["doi"]:
            continue
        fields: dict[str, Any] = {"found_via": "web_paper_discovery"}
        if rec["doi"] not in existing:  # never downgrade an already downloaded/read paper
            fields.update(
                title=rec["title"], is_oa=rec["is_oa"], oa_url=rec["oa_url"],
                cited_by_count=rec["cited_by"], status="discovered",
            )
        update_manifest_entry(rec["doi"], **fields)
    return str(path)


# --------------------------------------------------------------------------
# MCP tool
# --------------------------------------------------------------------------


@tool(
    "find_papers_web",
    "Build a broad, deduplicated list of research papers from the open web for "
    "a research request. Pass the researcher's FULL request as `goal`. The tool "
    "itself works out what the researcher is trying to achieve, writes many "
    "search queries, runs them through a multi-engine web search, scrapes the "
    "result pages, extracts every paper identifier (DOI/PMID/PMCID), and "
    "confirms each in OpenAlex (title, year, open-access link, citations, "
    "retraction flag). Slow (about 1-4 minutes) and uses an LLM call plus "
    "dozens of page loads, so use it when the researcher wants a broad set of "
    "papers or a literature collection -- not for a single narrow fact "
    "(use pubmed/europepmc/discover_papers for that). Returns candidate "
    "papers only; it does not download PDFs. Cite the returned DOIs/PMIDs "
    "verbatim; never invent identifiers.",
    {"goal": str},
)
async def find_papers_web(args: dict[str, Any]) -> dict[str, Any]:
    goal = (args.get("goal") or "").strip()
    if not goal:
        return {"content": [{"type": "text", "text": "goal must be non-empty."}]}
    if not settings.openserp_url:
        return {"content": [{"type": "text", "text": (
            "Web paper discovery is not configured on this deployment (OPENSERP_URL is unset). "
            "No web search was performed -- say so rather than answering as if it had been."
        )}]}
    try:
        report = await run_discovery(goal)
    except Exception as exc:  # a tool must report failure, not crash the agent run
        logger.exception("find_papers_web failed")
        return {"content": [{"type": "text", "text": f"Web paper discovery failed: {type(exc).__name__}: {exc}"[:500]}]}

    if not report["papers"] and len(report["search_errors"]) == len(report["queries"]):
        sample = next(iter(report["search_errors"].values()), "unknown error")
        return {"content": [{"type": "text", "text": (
            f"Web search failed for all {len(report['queries'])} queries (OpenSERP unreachable or erroring: {sample}). "
            "No papers were found -- this is a tool failure, not an empty result."
        )}]}

    return {"content": [{"type": "text", "text": render_report(report, _persist(report))}]}


def build_web_paper_discovery_mcp_server():
    return create_sdk_mcp_server(name="web_paper_discovery", tools=[find_papers_web])
