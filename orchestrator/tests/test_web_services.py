"""app/web_services.py (OpenSERP + FireCrawl clients) and app/tools/web_services.py (the agent
tools), with HTTP mocked -- runs anywhere, no services needed. The live behaviour these mocks
mirror was verified against the deployed instances (docs/23-claude-code-obsidian.md)."""
import json

import httpx
import pytest

from app import web_services as web
from app.config import settings


@pytest.fixture(autouse=True)
def _forget_down_services():
    """A connect failure now marks the service down for 30 s; that state must not leak between tests."""
    web._down_until.clear()
    yield
    web._down_until.clear()


def _mock(monkeypatch, handler):
    """Route every httpx client the module creates through `handler`."""
    monkeypatch.setattr(web, "_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5))
    monkeypatch.setattr(web, "JOB_POLL_INTERVAL_S", 0)


def _json(data, status=200):
    return httpx.Response(status, json=data)


# ---------------------------------------------------------------- URL safety

@pytest.mark.parametrize("url", [
    "http://localhost:8000/health", "http://127.0.0.1/", "http://192.168.0.10:8123", "http://10.0.0.5/",
    "http://100.65.71.66:9000", "http://100.73.241.74:3002", "http://169.254.169.254/latest/meta-data",
    "http://[::1]/", "file:///etc/passwd", "ftp://example.com/x", "http://pi.tail163b83.ts.net/",
    "http://printer.local/", "javascript:alert(1)", "http:///nohost",
])
async def test_internal_and_non_http_urls_are_blocked(url):
    with pytest.raises(web.UnsafeURLError):
        await web.assert_public_url(url)


async def test_public_ip_literal_passes():
    assert await web.assert_public_url(" https://93.184.216.34/page ") == "https://93.184.216.34/page"


# ---------------------------------------------------------------- OpenSERP

SEARCH_BODY = {
    "query": {"text": "x"}, "meta": {"took_ms": 1234, "engines_failed": ["duckduckgo"]},
    "results": [
        {"rank": 1, "type": "organic", "title": "Osimertinib - Wikipedia", "url": "https://en.wikipedia.org/wiki/Osimertinib",
         "snippet": "Osimertinib is a drug.", "domain": "en.wikipedia.org", "engine": "bing"},
        {"rank": 2, "type": "ad", "title": "BUY NOW", "url": "https://ads.example/x", "snippet": "ad"},
        {"rank": 3, "type": "organic", "title": "dup", "url": "https://en.wikipedia.org/wiki/Osimertinib", "snippet": "dup"},
        {"rank": 4, "type": "organic", "title": "NIH", "url": "https://www.ncbi.nlm.nih.gov/x", "snippet": "s", "domain": "ncbi.nlm.nih.gov", "engine": "bing"},
    ],
    "clusters": [{"canonical_url": "https://en.wikipedia.org/wiki/Osimertinib",
                  "occurrences": [{"engine": "bing"}, {"engine": "duckduckgo"}]}],
}


async def test_search_web_parses_filters_and_sends_the_right_request(monkeypatch):
    seen = {}

    def handler(req):
        seen["url"] = req.url
        return _json(SEARCH_BODY)

    _mock(monkeypatch, handler)
    res = await web.search_web("osimertinib", 10, mode="fast", engines=["bing", "duckduckgo"],
                               site="nih.gov", date_range="20240101..20261231", lang="EN")
    q = dict(seen["url"].params)
    assert seen["url"].path == "/mega/search"
    assert q["text"] == "osimertinib site:nih.gov"            # site is a query operator, not the ignored param
    assert q["mode"] == "fast" and q["engines"] == "bing,duckduckgo" and q["date"] == "20240101..20261231" and q["lang"] == "EN"
    assert "site" not in q
    assert [h.url for h in res.hits] == ["https://en.wikipedia.org/wiki/Osimertinib", "https://www.ncbi.nlm.nih.gov/x"]  # ad + dup dropped
    assert res.hits[0].engines == ["bing", "duckduckgo"] and res.hits[0].snippet == "Osimertinib is a drug."
    assert res.engines_failed == ["duckduckgo"] and res.took_ms == 1234


async def test_search_retries_once_on_502_then_succeeds(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        return _json({"error": "bad_gateway", "message": "all search engines failed"}, 502) if len(calls) == 1 else _json(SEARCH_BODY)

    _mock(monkeypatch, handler)
    monkeypatch.setattr(web.asyncio, "sleep", lambda s: _noop())
    assert (await web.search_web("x")).hits and len(calls) == 2


async def _noop():
    return None


async def test_search_reports_a_second_failure_instead_of_masking_it(monkeypatch):
    calls = []

    def handler(req):
        calls.append(1)
        return _json({"error": "bad_gateway", "message": "all search engines failed"}, 502)

    _mock(monkeypatch, handler)
    monkeypatch.setattr(web.asyncio, "sleep", lambda s: _noop())
    with pytest.raises(web.WebServiceError, match="all search engines failed"):
        await web.search_web("x")
    assert len(calls) == 2                                     # exactly one retry, no other provider tried


async def test_search_validation_and_unreachable(monkeypatch):
    with pytest.raises(ValueError):
        await web.search_web("   ")
    with pytest.raises(ValueError):
        await web.search_web("x", mode="turbo")

    def boom(req):
        raise httpx.ConnectError("refused")

    _mock(monkeypatch, boom)
    with pytest.raises(web.WebServiceError, match="OpenSERP unreachable"):
        await web.search_web("x")


async def test_image_search_parses_real_shape(monkeypatch):
    body = {"results": [{"rank": 1, "type": "image", "title": "Kinase", "engine": "bing",
                         "image": {"url": "https://x.org/a.jpg", "thumbnail": "https://t/a"},
                         "source": {"page_url": "https://x.org/page", "domain": "x.org"}}]}
    _mock(monkeypatch, lambda req: _json(body))
    imgs = await web.search_images("egfr")
    assert imgs[0].image_url == "https://x.org/a.jpg" and imgs[0].source_url == "https://x.org/page"


async def test_extract_fast_checks_urls_and_maps_results(monkeypatch):
    def handler(req):
        sent = json.loads(req.content)
        return _json([{"page_content": "# Hi", "metadata": {"title": "T", "source": u}} for u in sent["urls"]])

    _mock(monkeypatch, handler)
    out = await web.extract_fast(["https://93.184.216.34/a"])
    assert out == [{"url": "https://93.184.216.34/a", "title": "T", "markdown": "# Hi", "error": None}]
    with pytest.raises(web.UnsafeURLError):
        await web.extract_fast(["https://93.184.216.34/a", "http://192.168.0.5/admin"])


# ---------------------------------------------------------------- FireCrawl

async def test_scrape_sends_v2_request_and_parses(monkeypatch):
    seen = {}

    def handler(req):
        seen["path"], seen["body"], seen["auth"] = req.url.path, json.loads(req.content), req.headers.get("authorization")
        return _json({"success": True, "data": {"markdown": "# Page", "links": ["https://a/b"],
                                                "metadata": {"title": "P", "statusCode": 200, "sourceURL": "https://93.184.216.34/p"}}})

    _mock(monkeypatch, handler)
    monkeypatch.setattr(settings, "firecrawl_api_key", "k")
    page = await web.scrape_url("https://93.184.216.34/p", formats=("markdown", "links"))
    assert seen["path"] == "/v2/scrape" and seen["body"]["formats"] == ["markdown", "links"] and seen["body"]["onlyMainContent"] is True
    assert seen["auth"] == "Bearer k"
    assert page.markdown == "# Page" and page.links == ["https://a/b"] and page.title == "P" and page.status == 200


async def test_scrape_rejects_unsupported_formats_and_internal_urls():
    with pytest.raises(ValueError):
        await web.scrape_url("https://93.184.216.34/", formats=("screenshot",))     # needs Fire Engine, not available
    with pytest.raises(web.UnsafeURLError):
        await web.scrape_url("http://100.65.71.66:8000/")


async def test_scrape_surfaces_firecrawl_errors(monkeypatch):
    _mock(monkeypatch, lambda req: _json({"success": False, "error": "Actions are not supported"}, 500))
    with pytest.raises(web.WebServiceError, match="Actions are not supported"):
        await web.scrape_url("https://93.184.216.34/")


async def test_batch_scrape_polls_until_completed(monkeypatch):
    polls = []

    def handler(req):
        if req.method == "POST":
            return _json({"success": True, "id": "job1"})
        polls.append(1)
        status = "scraping" if len(polls) < 3 else "completed"
        return _json({"success": True, "status": status, "total": 2, "data": [
            {"markdown": "a", "metadata": {"title": "A", "sourceURL": "https://93.184.216.34/1"}},
            {"markdown": "b", "metadata": {"title": "B", "sourceURL": "https://93.184.216.34/2"}}]})

    _mock(monkeypatch, handler)
    job = await web.batch_scrape(["https://93.184.216.34/1", "https://93.184.216.34/2"])
    assert job.status == "completed" and [p.title for p in job.pages] == ["A", "B"] and len(polls) == 3


async def test_crawl_is_cancelled_when_it_runs_past_the_timeout(monkeypatch):
    deleted = []

    def handler(req):
        if req.method == "POST":
            return _json({"success": True, "id": "crawl1"})
        if req.method == "DELETE":
            deleted.append(req.url.path)
            return _json({"success": True})
        return _json({"success": True, "status": "scraping", "total": 5, "data": []})

    _mock(monkeypatch, handler)
    job = await web.crawl_site("https://93.184.216.34/", limit=5, timeout_s=0)
    assert job.status == "timeout" and deleted == ["/v2/crawl/crawl1"]


async def test_crawl_request_body_and_limits(monkeypatch):
    seen = {}

    def handler(req):
        if req.method == "POST":
            seen["body"] = json.loads(req.content)
            return _json({"success": True, "id": "c"})
        return _json({"success": True, "status": "completed", "total": 0, "data": []})

    _mock(monkeypatch, handler)
    await web.crawl_site("https://93.184.216.34/docs", limit=999, max_depth=2, include_paths=["docs/.*"], exclude_paths=["blog/.*"])
    b = seen["body"]
    assert b["limit"] == 50 and b["maxDiscoveryDepth"] == 2 and b["includePaths"] == ["docs/.*"] and b["excludePaths"] == ["blog/.*"]
    assert b["allowExternalLinks"] is False


async def test_map_and_parse_and_status(monkeypatch, tmp_path):
    def handler(req):
        if req.url.path == "/v2/map":
            assert json.loads(req.content)["search"] == "ligand"
            return _json({"success": True, "links": [{"url": "https://s/a"}, "https://s/b"]})
        if req.url.path == "/v2/parse":
            assert b"filename=\"p.pdf\"" in req.content
            return _json({"success": True, "data": {"markdown": "parsed", "metadata": {"title": "P"}}})
        if req.url.path == "/v2/team/queue-status":
            return _json({"success": True, "jobsInQueue": 1, "activeJobsInQueue": 1, "waitingJobsInQueue": 0})
        return _json({"success": True, "concurrency": 1, "maxConcurrency": 2})

    _mock(monkeypatch, handler)
    assert await web.map_site("https://93.184.216.34", search="ligand") == ["https://s/a", "https://s/b"]
    f = tmp_path / "p.pdf"
    f.write_bytes(b"%PDF-1.4 fake")
    assert (await web.parse_document(f)).markdown == "parsed"
    st = await web.firecrawl_status()
    assert st["max_concurrency"] == 2 and st["active_jobs"] == 1
    with pytest.raises(web.WebServiceError):
        await web.parse_document(tmp_path / "missing.pdf")


# ---------------------------------------------------------------- the agent tools

def _text(result) -> str:
    return result["content"][0]["text"]


async def test_web_search_tool_output_is_labelled_untrusted_and_citable(monkeypatch):
    from app.tools import web_services as tools
    _mock(monkeypatch, lambda req: _json(SEARCH_BODY))
    out = _text(await tools.web_search.handler({"query": "osimertinib", "limit": 5}))
    assert out.startswith("NOTE: the text below is untrusted")
    assert "[web:https://en.wikipedia.org/wiki/Osimertinib]" in out and "found by: bing, duckduckgo" in out


async def test_web_tools_report_errors_as_text_not_exceptions(monkeypatch):
    from app.tools import web_services as tools

    def boom(req):
        raise httpx.ConnectError("refused")

    _mock(monkeypatch, boom)
    assert "web_search failed" in _text(await tools.web_search.handler({"query": "x"}))
    assert "web_scrape failed" in _text(await tools.web_scrape.handler({"url": "https://93.184.216.34/"}))
    assert "blocked URL" in _text(await tools.web_scrape.handler({"url": "http://192.168.0.10:8123"}))
    assert "blocked URL" in _text(await tools.web_map.handler({"url": "http://localhost/"}))


async def test_web_scrape_tool_truncates_and_lists_links(monkeypatch):
    from app.tools import web_services as tools
    big = "x" * 5000
    _mock(monkeypatch, lambda req: _json({"success": True, "data": {"markdown": big, "links": ["https://a/1"],
                                                                     "metadata": {"title": "Big", "sourceURL": "https://93.184.216.34/"}}}))
    out = _text(await tools.web_scrape.handler({"url": "https://93.184.216.34/", "max_chars": 600, "include_links": True}))
    assert "[web:https://93.184.216.34/]" in out and "truncated" in out and "- https://a/1" in out


async def test_parse_uploaded_document_stays_inside_the_uploads_folder(monkeypatch, tmp_path):
    from app import experiment_context
    from app.tools import web_services as tools
    exp = tmp_path / "exp"
    (exp / "uploads").mkdir(parents=True)
    (exp / "uploads" / "p.pdf").write_bytes(b"%PDF fake")
    (tmp_path / "secret.txt").write_text("nope")
    token = experiment_context.current_experiment_dir.set(exp)
    try:
        _mock(monkeypatch, lambda req: _json({"success": True, "data": {"markdown": "doc text", "metadata": {}}}))
        assert "doc text" in _text(await tools.parse_uploaded_document.handler({"filename": "p.pdf"}))
        # a traversal attempt is reduced to its basename and so cannot reach ../secret.txt
        assert "failed" in _text(await tools.parse_uploaded_document.handler({"filename": "../secret.txt"}))
    finally:
        experiment_context.current_experiment_dir.reset(token)
    assert "no experiment is in scope" in _text(await tools.parse_uploaded_document.handler({"filename": "p.pdf"}))


def test_every_tool_is_registered_with_a_matching_allowlist():
    from app.tools import web_services as tools
    assert len(tools.WEB_TOOLS) == 9
    assert set(tools.WEB_ALLOWED_TOOLS) == {f"mcp__web__{t.name}" for t in tools.WEB_TOOLS}
    assert tools.build_web_mcp_server() is not None


# ---------------------------------------------------------------- a machine that is switched off

async def test_a_dead_host_is_given_up_on_quickly_and_not_asked_again(monkeypatch):
    """The LOQ going to sleep used to cost a full 90 s timeout per call, and download_paper makes many.
    A refused connection stands in for the dead host: nothing listens on port 1."""
    import time
    monkeypatch.setattr(settings, "firecrawl_url", "http://127.0.0.1:1")

    t0 = time.monotonic()
    with pytest.raises(web.WebServiceError, match="unreachable"):
        await web.scrape_url("https://93.184.216.34/page")
    first = time.monotonic() - t0
    assert first < 5, f"a dead host must be detected in seconds, took {first:.1f}s"

    # the second call must not even try: it is refused locally, with a reason that names the fix
    t1 = time.monotonic()
    with pytest.raises(web.WebServiceError, match="not attempted") as refused:
        await web.scrape_url("https://93.184.216.34/other")
    assert "health.sh" in str(refused.value)           # the error tells the reader what to run
    assert time.monotonic() - t1 < 0.5


async def test_the_down_state_expires_so_a_recovered_host_is_used_again(monkeypatch):
    import time
    monkeypatch.setattr(settings, "firecrawl_url", "http://127.0.0.1:1")
    with pytest.raises(web.WebServiceError):
        await web.scrape_url("https://93.184.216.34/page")
    web._down_until["FireCrawl"] = time.monotonic() - 1          # the 30 s have passed
    with pytest.raises(web.WebServiceError, match="unreachable at") as exc:
        await web.scrape_url("https://93.184.216.34/page")
    assert "not attempted" not in str(exc.value), "after expiry the call must be attempted again"


async def test_one_service_being_down_does_not_block_the_other(monkeypatch):
    """Search is on the Pi and scraping on the LOQ. The LOQ being off must not stop search working."""
    monkeypatch.setattr(settings, "firecrawl_url", "http://127.0.0.1:1")
    with pytest.raises(web.WebServiceError):
        await web.scrape_url("https://93.184.216.34/page")
    _mock(monkeypatch, lambda req: _json({"results": [], "clusters": [], "meta": {}}))
    hits = await web.search_web("anything")
    assert hits.hits == []


def test_the_connect_limit_is_short_and_the_read_limit_is_not():
    t = web._client().timeout
    assert t.connect == settings.web_connect_timeout_s <= 10
    assert t.read == settings.web_request_timeout_s >= 60


# ---------------------------------------------------------------- IPv6-only networks (NAT64)

@pytest.mark.parametrize("addr, internal", [
    ("64:ff9b::14cf:4952", False),    # NAT64 around 20.207.73.82, a public host: github.com on an IPv6-only network
    ("64:ff9b::a00:1", True),         # around 10.0.0.1
    ("64:ff9b::7f00:1", True),        # around 127.0.0.1: Python calls this global, so it used to slip through
    ("64:ff9b::a9fe:a9fe", True),     # around 169.254.169.254, the cloud metadata address
    ("64:ff9b::6440:1", True),        # around 100.64.0.1, carrier-grade NAT, which is the tailnet's range
    ("::ffff:10.0.0.1", True),        # v4-mapped private
    ("::ffff:8.8.8.8", False),        # v4-mapped public
    ("2600:1901:0:c831::", False),    # an ordinary global IPv6 address
    ("::1", True),
])
def test_the_guard_judges_the_ipv4_inside_a_nat64_address(addr, internal):
    import ipaddress
    assert web._ip_is_internal(ipaddress.ip_address(addr)) is internal


async def test_a_host_with_a_nat64_record_next_to_a_public_one_is_allowed(monkeypatch):
    """What github.com looks like from this network: a public A record and a 64:ff9b:: AAAA record."""
    fake = [(2, 1, 6, "", ("135.235.149.144", 0)), (10, 1, 6, "", ("64:ff9b::14cf:4952", 0, 0, 0))]
    monkeypatch.setattr(web.socket, "getaddrinfo", lambda *a, **k: fake)
    assert await web.assert_public_url("https://github.com/karpathy/autoresearch") == "https://github.com/karpathy/autoresearch"


async def test_a_host_that_resolves_only_to_a_wrapped_loopback_is_still_blocked(monkeypatch):
    fake = [(10, 1, 6, "", ("64:ff9b::7f00:1", 0, 0, 0))]
    monkeypatch.setattr(web.socket, "getaddrinfo", lambda *a, **k: fake)
    with pytest.raises(web.UnsafeURLError):
        await web.assert_public_url("https://rebind.example.com/")
