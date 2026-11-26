"""Web search and scraping for the research agent -- OpenSERP + FireCrawl.

Camofox (a stealth browser) is gone. The two self-hosted services below replace it,
and every capability that works on the deployed instances is exposed:

OpenSERP  (search; settings.openserp_url, on the Pi)
    search_web         GET /mega/search   multi-engine, modes fast|balanced|any, dedupe,
                                          engine/site/date/language/region filters,
                                          clusters showing which engines agreed
    search_images      GET /mega/image
    extract_fast       POST /extract/batch   clean text of plain pages, no headless browser
                                             (no PDFs -- those go to FireCrawl)
    openserp_status    GET /ready /mega/engines /stats/cb

FireCrawl (scrape; settings.firecrawl_url, on the LOQ)
    scrape_url         POST /v2/scrape        one page -> markdown / links / html; also PDFs
    batch_scrape       POST /v2/batch/scrape  many pages, async job, polled
    map_site           POST /v2/map           discover a site's URLs (optionally ranked by a query)
    crawl_site         POST /v2/crawl         follow links, async job, polled, cancelled on timeout
    parse_document     POST /v2/parse         an uploaded PDF/DOCX/HTML -> markdown
    firecrawl_status   GET  /v2/team/queue-status

Not used because the self-hosted instance cannot serve them (verified live, see
docs/23-claude-code-obsidian.md): page actions and screenshots (need FireCrawl's proprietary
Fire Engine), /v2/browser (not configured), /v2/agent, /v2/extract and the json format (need an
LLM behind FireCrawl), and /v2/search (no search backend -- OpenSERP does search).

Each service is the only provider for its job. There is intentionally no fallback chain: if
one fails, WebServiceError says so and the caller reports it.

Every URL handed to either service is checked first (assert_public_url). The agent reads
untrusted web content and could be steered into asking a service that sits inside the
tailnet/LAN to fetch an internal address; only public http(s) hosts pass.
"""
from __future__ import annotations

import asyncio
import ipaddress
import socket
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.config import settings

_BLOCKED_HOST_SUFFIXES = (".local", ".internal", ".localhost", ".lan", ".home", ".ts.net")
_CGNAT = ipaddress.ip_network("100.64.0.0/10")  # Tailscale addresses
# The LOQ's FireCrawl reports maxConcurrency 2; queueing beyond that only adds latency and timeouts.
_FIRECRAWL_SLOTS = asyncio.Semaphore(2)
JOB_POLL_INTERVAL_S = 3.0


class WebServiceError(RuntimeError):
    """A web service (OpenSERP / FireCrawl) is unreachable, refused, or returned an error."""


class UnsafeURLError(ValueError):
    """The URL points somewhere the agent must not make a service fetch."""


@dataclass
class SearchHit:
    rank: int
    title: str
    url: str
    snippet: str
    domain: str = ""
    engines: list[str] = field(default_factory=list)  # every engine that returned it (from OpenSERP's clusters)


@dataclass
class SearchResponse:
    query: str
    hits: list[SearchHit]
    engines_failed: list[str]
    took_ms: int | None = None


@dataclass
class ImageHit:
    rank: int
    title: str
    image_url: str
    source_url: str


@dataclass
class ScrapeResult:
    url: str
    title: str | None
    status: int | None
    markdown: str
    links: list[str] = field(default_factory=list)
    html: str = ""


@dataclass
class JobResult:
    job_id: str
    status: str  # completed | failed | cancelled | timeout
    pages: list[ScrapeResult]
    total: int | None = None
    error: str | None = None


# ---------------------------------------------------------------- URL safety

# On an IPv6-only network (common on mobile and some home ISPs) DNS64 hands back 64:ff9b::/96 addresses,
# which are an ordinary IPv4 address wrapped in IPv6. Python flags that whole range `is_reserved`, so the
# guard below refused every site on such a network: a host is blocked if ANY address it resolves to looks
# internal, and each one got a NAT64 record. The wrapper says nothing about where the traffic goes; the
# IPv4 inside it does, so judge that. The same unwrapping closes the opposite hole: 64:ff9b::7f00:1 is
# 127.0.0.1 in a coat, and Python calls it global.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def _unwrap(ip: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
    """The IPv4 address an IPv6 address merely carries (v4-mapped or NAT64), else the address itself."""
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return ip.ipv4_mapped
        if ip in _NAT64:
            return ipaddress.IPv4Address(ip.packed[-4:])
    return ip


def _ip_is_internal(ip: ipaddress._BaseAddress) -> bool:
    ip = _unwrap(ip)
    return (
        ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast
        or ip.is_reserved or ip.is_unspecified or (ip.version == 4 and ip in _CGNAT)
    )


async def assert_public_url(url: str) -> str:
    """Return the URL if it is a public http(s) URL, else raise UnsafeURLError."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError(f"only http(s) URLs are allowed, got {parsed.scheme or 'none'!r}")
    host = (parsed.hostname or "").lower()
    if not host or host == "localhost" or host.endswith(_BLOCKED_HOST_SUFFIXES):
        raise UnsafeURLError(f"{host or 'empty host'!r} is not a public host")
    try:
        addrs = [ipaddress.ip_address(host)]  # a literal IP
    except ValueError:
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, None)
        except socket.gaierror as exc:
            raise UnsafeURLError(f"cannot resolve {host!r}: {exc}") from None
        addrs = [ipaddress.ip_address(i[4][0].split("%")[0]) for i in infos]
    if any(_ip_is_internal(a) for a in addrs):
        raise UnsafeURLError(f"{host!r} resolves to a private/internal address")
    return url.strip()


# ---------------------------------------------------------------- shared HTTP plumbing

# A machine that is switched off gives no reply at all, so with one 90 s timeout every call against a
# dead host blocked for the full 90 s, and download_paper issues many calls. Connecting is cheap and
# either works within seconds or not at all, so it gets its own short limit; reading a rendered page
# keeps the long one. After a connect failure the service is also remembered as down for a short
# while, so a batch does not pay the wait once per item.
_DOWN_FOR_S = 30.0
_down_until: dict[str, float] = {}


def _client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=httpx.Timeout(
        settings.web_request_timeout_s, connect=settings.web_connect_timeout_s))


def _guard(service: str, url: str) -> None:
    """Fail at once, with the reason, if this service failed to connect a moment ago."""
    wait = _down_until.get(service, 0.0) - time.monotonic()
    if wait > 0:
        raise WebServiceError(
            f"{service} is unreachable at {url}: it failed to connect moments ago, so this call was not "
            f"attempted (it will be tried again in {int(wait) + 1}s). If it stays down, check the machine "
            f"is awake and on the tailnet: `sh scripts/health.sh`")


def _unreachable(service: str, url: str, exc: Exception) -> WebServiceError:
    if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
        _down_until[service] = time.monotonic() + _DOWN_FOR_S
    return WebServiceError(f"{service} unreachable at {url}: {type(exc).__name__}: {exc}")


async def _json(resp: httpx.Response, who: str):
    try:
        return resp.json()
    except ValueError:
        raise WebServiceError(f"{who} returned non-JSON (HTTP {resp.status_code})") from None


def _fc_headers() -> dict:
    return {"Authorization": f"Bearer {settings.firecrawl_api_key}"} if settings.firecrawl_api_key else {}


def _openserp(path: str) -> str:
    _guard("OpenSERP", settings.openserp_url)
    return f"{settings.openserp_url.rstrip('/')}{path}"


def _firecrawl(path: str) -> str:
    _guard("FireCrawl", settings.firecrawl_url)
    return f"{settings.firecrawl_url.rstrip('/')}{path}"


# ================================================================ OpenSERP

async def search_web(
    query: str, limit: int = 10, *, mode: str = "balanced", engines: list[str] | None = None,
    site: str | None = None, date_range: str | None = None, lang: str | None = None,
    region: str | None = None, dedupe: bool = True,
) -> SearchResponse:
    """Organic results from OpenSERP's /mega/search.

    mode: 'fast' (first engines to answer), 'balanced' (query all, compare), 'any' (ordered
    failover handled *inside OpenSERP*). date_range: 'YYYYMMDD..YYYYMMDD'."""
    query = query.strip()
    if not query:
        raise ValueError("empty search query")
    if mode not in ("fast", "balanced", "any"):
        raise ValueError("mode must be fast, balanced or any")
    if site:
        # OpenSERP's own `site` parameter is not honoured by the engines (verified live: results came
        # back from unrelated domains), so use the standard search operator in the query text itself.
        query = f"{query} site:{site.strip()}"
    params: dict = {"text": query, "limit": max(1, min(int(limit), 30)), "mode": mode, "dedupe": str(dedupe).lower()}
    for key, val in (("engines", ",".join(engines) if engines else None),
                     ("date", date_range), ("lang", lang), ("region", region)):
        if val:
            params[key] = val
    async with _client() as client:
        # The engines behind OpenSERP are rate-limited upstream and a whole request sometimes
        # fails with 502 "all search engines failed". One retry of the *same* request after a short
        # pause (a retry, not a fallback to anything else); a second failure is reported as is.
        for attempt in (1, 2):
            try:
                resp = await client.get(_openserp("/mega/search"), params=params)
            except httpx.HTTPError as exc:
                raise _unreachable("OpenSERP", settings.openserp_url, exc) from None
            data = await _json(resp, "OpenSERP")
            if resp.status_code != 502 or attempt == 2:
                break
            await asyncio.sleep(3)
    if resp.status_code != 200 or "results" not in data:
        raise WebServiceError(
            f"OpenSERP search failed (HTTP {resp.status_code}): {data.get('message') or data.get('error') or 'no results key'}"
        )

    engines_by_url: dict[str, list[str]] = {}
    for cluster in data.get("clusters") or []:
        url = cluster.get("canonical_url") or ""
        names = sorted({o.get("engine") for o in (cluster.get("occurrences") or []) if o.get("engine")})
        if url and names:
            engines_by_url[url] = names

    hits: list[SearchHit] = []
    seen: set[str] = set()
    for item in data["results"]:
        url = (item.get("url") or "").strip()
        if item.get("type") == "ad" or not url.startswith("http") or url in seen:
            continue
        seen.add(url)
        engine = item.get("engine")
        hits.append(SearchHit(
            rank=len(hits) + 1, title=(item.get("title") or url).strip(), url=url,
            snippet=(item.get("snippet") or item.get("description") or "").strip(),
            domain=item.get("domain") or urlparse(url).netloc,
            engines=engines_by_url.get(url) or ([engine] if engine else []),
        ))
        if len(hits) >= params["limit"]:
            break
    meta = data.get("meta") or {}
    return SearchResponse(query=query, hits=hits, engines_failed=list(meta.get("engines_failed") or []),
                          took_ms=meta.get("took_ms"))


async def search_images(query: str, limit: int = 10) -> list[ImageHit]:
    query = query.strip()
    if not query:
        raise ValueError("empty search query")
    async with _client() as client:
        try:
            resp = await client.get(_openserp("/mega/image"), params={"text": query, "limit": max(1, min(int(limit), 30))})
        except httpx.HTTPError as exc:
            raise _unreachable("OpenSERP", settings.openserp_url, exc) from None
        data = await _json(resp, "OpenSERP")
    if resp.status_code != 200 or "results" not in data:
        raise WebServiceError(f"OpenSERP image search failed (HTTP {resp.status_code}): {data.get('message') or data.get('error')}")
    out = []
    for item in data["results"]:
        img = item.get("image") or {}
        image_url = img.get("url") or img.get("thumbnail")
        source_url = (item.get("source") or {}).get("page_url")
        if image_url:
            out.append(ImageHit(len(out) + 1, (item.get("title") or "").strip(), str(image_url), str(source_url or "")))
    return out


async def extract_fast(urls: list[str]) -> list[dict]:
    """OpenSERP's own lightweight page extractor: clean text of plain HTML pages without a headless
    browser. Returns [{url, title, markdown, error}]. PDFs and JS-heavy pages need scrape_url."""
    safe = [await assert_public_url(u) for u in urls[:20]]
    if not safe:
        return []
    async with _client() as client:
        try:
            resp = await client.post(_openserp("/extract/batch"), json={"urls": safe})
        except httpx.HTTPError as exc:
            raise _unreachable("OpenSERP", settings.openserp_url, exc) from None
        data = await _json(resp, "OpenSERP")
    if resp.status_code != 200 or not isinstance(data, list):
        raise WebServiceError(f"OpenSERP extract failed (HTTP {resp.status_code}): {str(data)[:200]}")
    out = []
    for url, item in zip(safe, data):
        meta = item.get("metadata") or {}
        out.append({"url": meta.get("source") or meta.get("url") or url, "title": meta.get("title"),
                    "markdown": item.get("page_content") or "", "error": meta.get("error")})
    return out


async def openserp_status() -> dict:
    async with _client() as client:
        try:
            ready = await client.get(_openserp("/ready"))
            engines = await client.get(_openserp("/mega/engines"))
            cb = await client.get(_openserp("/stats/cb"))
        except httpx.HTTPError as exc:
            raise _unreachable("OpenSERP", settings.openserp_url, exc) from None
    return {"ready": ready.status_code == 200,
            "engines": [e.get("name") for e in (engines.json().get("engines") or [])],
            "circuit_breakers": [{"engine": c.get("engine"), "state": c.get("state")} for c in (cb.json().get("circuit_breakers") or [])]}


# ================================================================ FireCrawl

def _page(entry: dict, fallback_url: str = "") -> ScrapeResult:
    meta = entry.get("metadata") or {}
    return ScrapeResult(
        url=meta.get("sourceURL") or meta.get("url") or fallback_url, title=meta.get("title") or meta.get("ogTitle"),
        status=meta.get("statusCode"), markdown=entry.get("markdown") or "",
        links=[l if isinstance(l, str) else l.get("url", "") for l in (entry.get("links") or [])],
        html=entry.get("html") or "",
    )


async def _fc_post(client: httpx.AsyncClient, path: str, **kwargs) -> dict:
    try:
        resp = await client.post(_firecrawl(path), headers=_fc_headers(), **kwargs)
    except httpx.HTTPError as exc:
        raise _unreachable("FireCrawl", settings.firecrawl_url, exc) from None
    data = await _json(resp, "FireCrawl")
    if resp.status_code not in (200, 201, 202) or not data.get("success", True):
        raise WebServiceError(f"FireCrawl {path} failed (HTTP {resp.status_code}): {data.get('error') or data}")
    return data


async def _fc_get(client: httpx.AsyncClient, path: str) -> dict:
    try:
        resp = await client.get(_firecrawl(path), headers=_fc_headers())
    except httpx.HTTPError as exc:
        raise _unreachable("FireCrawl", settings.firecrawl_url, exc) from None
    data = await _json(resp, "FireCrawl")
    if resp.status_code != 200 or not data.get("success", True):
        raise WebServiceError(f"FireCrawl {path} failed (HTTP {resp.status_code}): {data.get('error') or data}")
    return data


async def scrape_url(url: str, *, formats: tuple[str, ...] = ("markdown",), only_main_content: bool = True) -> ScrapeResult:
    """One page rendered by FireCrawl's headless browser. PDF URLs come back as extracted text."""
    allowed = {"markdown", "links", "html"}
    if not set(formats) <= allowed:
        raise ValueError(f"formats must be a subset of {sorted(allowed)}")
    url = await assert_public_url(url)
    async with _FIRECRAWL_SLOTS, _client() as client:
        data = await _fc_post(client, "/v2/scrape", json={
            "url": url, "formats": list(formats), "onlyMainContent": only_main_content, "timeout": 60000})
    return _page(data.get("data") or {}, url)


async def map_site(url: str, *, search: str | None = None, limit: int = 100, include_subdomains: bool = False) -> list[str]:
    """Every URL FireCrawl can discover on a site (sitemap + links); `search` ranks them by relevance."""
    url = await assert_public_url(url)
    body: dict = {"url": url, "limit": max(1, min(int(limit), 500)), "includeSubdomains": include_subdomains}
    if search:
        body["search"] = search
    async with _FIRECRAWL_SLOTS, _client() as client:
        data = await _fc_post(client, "/v2/map", json=body)
    return [l if isinstance(l, str) else l.get("url", "") for l in data.get("links") or []]


async def _poll(client: httpx.AsyncClient, status_path: str, cancel_path: str | None, timeout_s: float) -> dict:
    deadline = time.monotonic() + timeout_s
    while True:
        data = await _fc_get(client, status_path)
        if data.get("status") in ("completed", "failed", "cancelled"):
            return data
        if time.monotonic() > deadline:
            if cancel_path:
                try:
                    await client.delete(_firecrawl(cancel_path), headers=_fc_headers())
                except httpx.HTTPError:
                    pass
            data["status"] = "timeout"
            return data
        await asyncio.sleep(JOB_POLL_INTERVAL_S)


async def _collect(client: httpx.AsyncClient, status_path: str, data: dict) -> list[ScrapeResult]:
    """All result pages -- FireCrawl paginates big jobs through a `next` URL."""
    pages = [_page(e) for e in data.get("data") or []]
    nxt = data.get("next")
    for _ in range(20):
        if not nxt:
            break
        try:
            resp = await client.get(nxt, headers=_fc_headers())
        except httpx.HTTPError:
            break
        more = await _json(resp, "FireCrawl")
        pages += [_page(e) for e in more.get("data") or []]
        nxt = more.get("next")
    return pages


async def batch_scrape(urls: list[str], *, timeout_s: float = 240.0) -> JobResult:
    """Scrape many URLs as one FireCrawl job (async, polled)."""
    safe = [await assert_public_url(u) for u in urls[:50]]
    if not safe:
        return JobResult("", "completed", [])
    async with _FIRECRAWL_SLOTS, _client() as client:
        started = await _fc_post(client, "/v2/batch/scrape", json={"urls": safe, "formats": ["markdown"]})
        job = started["id"]
        data = await _poll(client, f"/v2/batch/scrape/{job}", f"/v2/batch/scrape/{job}", timeout_s)
        pages = await _collect(client, f"/v2/batch/scrape/{job}", data)
    return JobResult(job, data.get("status", "failed"), pages, data.get("total"), data.get("error"))


async def crawl_site(
    url: str, *, limit: int = 10, max_depth: int | None = None, include_paths: list[str] | None = None,
    exclude_paths: list[str] | None = None, timeout_s: float = 300.0,
) -> JobResult:
    """Follow links from `url` (same site) and scrape up to `limit` pages (async, polled, cancelled on timeout)."""
    url = await assert_public_url(url)
    body: dict = {"url": url, "limit": max(1, min(int(limit), 50)), "allowExternalLinks": False,
                  "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True}}
    if max_depth is not None:
        body["maxDiscoveryDepth"] = max(0, int(max_depth))
    if include_paths:
        body["includePaths"] = include_paths
    if exclude_paths:
        body["excludePaths"] = exclude_paths
    async with _FIRECRAWL_SLOTS, _client() as client:
        started = await _fc_post(client, "/v2/crawl", json=body)
        job = started["id"]
        data = await _poll(client, f"/v2/crawl/{job}", f"/v2/crawl/{job}", timeout_s)
        pages = await _collect(client, f"/v2/crawl/{job}", data)
    return JobResult(job, data.get("status", "failed"), pages, data.get("total"), data.get("error"))


async def parse_document(path: Path) -> ScrapeResult:
    """A local PDF/DOCX/HTML file -> markdown through FireCrawl's document parser."""
    if not path.is_file():
        raise WebServiceError(f"{path} is not a file")
    data = path.read_bytes()
    async with _FIRECRAWL_SLOTS, _client() as client:
        try:
            resp = await client.post(
                _firecrawl("/v2/parse"), headers=_fc_headers(),
                files={"file": (path.name, data)}, data={"options": '{"formats":["markdown"]}'})
        except httpx.HTTPError as exc:
            raise _unreachable("FireCrawl", settings.firecrawl_url, exc) from None
        body = await _json(resp, "FireCrawl")
    if resp.status_code != 200 or not body.get("success"):
        raise WebServiceError(f"FireCrawl could not parse {path.name} (HTTP {resp.status_code}): {body.get('error') or body}")
    return _page(body.get("data") or {}, path.name)


async def firecrawl_status() -> dict:
    async with _client() as client:
        queue = await _fc_get(client, "/v2/team/queue-status")
        conc = await _fc_get(client, "/v2/concurrency-check")
    return {"jobs_in_queue": queue.get("jobsInQueue"), "active_jobs": queue.get("activeJobsInQueue"),
            "waiting_jobs": queue.get("waitingJobsInQueue"), "max_concurrency": conc.get("maxConcurrency"),
            "concurrency_in_use": conc.get("concurrency")}
