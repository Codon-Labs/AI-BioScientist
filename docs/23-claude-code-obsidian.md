# Claude Code + Obsidian + OpenSERP/FireCrawl

Status: implemented on `feat/claude-code-obsidian-kg` (2026-11-24). Replaces Mattermost (interface) and Camofox (browser).

## Why

Mattermost was a chat window in front of the research agent. The people using the platform already work in Claude Code, and
the output they actually want is *connected knowledge*, not a chat log. So:

| Before | Now |
|---|---|
| Ask in a Mattermost channel | Ask from Claude Code (MCP tools) |
| Plan and report posted into a thread | Plan and report written to an Obsidian vault as linked notes |
| `#grounding-log` channel | Citations and provenance on every turn note |
| Facts in Postgres only | The same facts are the knowledge graph, browsable in Obsidian's graph view |
| Camofox stealth browser (+ Sci-Hub) | OpenSERP search + FireCrawl scraping, open-access full text only |

## Architecture

```
Claude Code ──MCP (stdio)──> claude_code/openbiolab_mcp.py ──HTTP──> orchestrator (FastAPI)
                                                                         │
            ┌────────────────────────────────────────────────────────────┤
            │ run_turn: landscape scan -> plan -> execute -> synthesize -> grounding gate -> benchmark -> memory facts
            │   tools: PubMed/ChEMBL/... + web_* (OpenSERP, FireCrawl)
            ▼
        Postgres (tasks, responses, citations, MemoryFact)  ──kg_export──>  Obsidian vault
```

The pipeline is unchanged; only its entry point and its sinks moved (`app/experiment_service.py`).

## The Claude Code tools (`claude_code/openbiolab_mcp.py`)

`experiment_start`, `experiment_list`, `experiment_ask` (returns a task id; `wait_seconds` waits), `experiment_task`,
`experiment_add_file`, `experiment_conclude`, `experiment_close`, `experiment_sync`, `vault_search`, `vault_read`,
`kg_entity`, `kg_graph`. The `experiment-loop` skill (`claude_code/skills/experiment-loop/SKILL.md`) drives
hypothesis -> ask -> read -> record -> refine rounds.

## The vault

```
Experiments/<name>-<id>/_Experiment.md     index: question, turns, papers, entities by kind
Experiments/<...>/Turns/001-<request>.md   request, plan, report, provenance, citations, facts recorded
Experiments/<...>/Conclusion.md
Papers/<doi>.md                            claims, methods, key results from papers the agent read
KG/Entities/<kind>/<name>.md               every fact about an entity across ALL experiments + related entities
KG/Knowledge Graph.md, KG/graph.json       index and machine-readable nodes/edges
```

* **The knowledge graph is a view of what is already recorded**, not a second store. Nodes are `MemoryFact.entity_ref`s
  (`gene:EGFR`); two entities are linked when they were recorded in the same turn (weighted by how many turns).
  A gene studied in three experiments is one node with three sources.
* **Your notes are safe.** Each note is frontmatter + a generated block between `openbiolab:begin/end` markers + free text.
  A re-sync rewrites only the generated block and the frontmatter keys it manages; everything you write below the end marker,
  and any frontmatter keys you add, are kept. A pre-existing note without markers is never clobbered.
* Paths are confined to the vault; entity names like `gene:../../x` are neutralised.

## Web search and scraping

Both are the *only* provider for their job -- no fallback chain. A failure is reported (`web_services_status` says which side).

| Capability | Service | Tool |
|---|---|---|
| Multi-engine web search, modes `fast`/`balanced`/`any`, date/language filters, engines that agreed | OpenSERP `/mega/search` | `web_search` |
| Image search | OpenSERP `/mega/image` | `web_image_search` |
| Fast text of plain pages (no browser) | OpenSERP `/extract/batch` | `web_extract_fast` |
| One page or PDF as markdown, JS rendered | FireCrawl `/v2/scrape` | `web_scrape` |
| Many pages as one job | FireCrawl `/v2/batch/scrape` | `web_scrape_many` |
| Discover a site's URLs, ranked by a query | FireCrawl `/v2/map` | `web_map` |
| Follow links and read pages (async, cancelled on timeout) | FireCrawl `/v2/crawl` | `web_crawl` |
| Uploaded PDF/DOCX/HTML -> markdown | FireCrawl `/v2/parse` | `parse_uploaded_document` |
| Health and load | `/ready`, `/mega/engines`, `/stats/cb`, FireCrawl queue status | `web_services_status` |

Verified live against the deployed instances (2026-11-24), and **not used** because the self-hosted FireCrawl cannot serve them:
page actions and screenshots (need FireCrawl's proprietary Fire Engine), `/v2/browser` (503, not configured), `/v2/agent`,
`/v2/extract` and the `json` format (need an LLM behind FireCrawl), `/v2/search` (no search backend). FireCrawl reports
`maxConcurrency: 2`, so the client never runs more than two jobs at once.

Notes from testing OpenSERP: the engines behind it are rate-limited upstream (Bing mostly works, DuckDuckGo and Google
often do not), so a whole search can fail with HTTP 502 -- the client retries that exact request once, then reports it. Its `site`
parameter is ignored by the engines, so a `site:` operator is added to the query text instead. OpenSERP's `/extract` cannot
read PDFs; FireCrawl can. Adding proxies to OpenSERP's `config.yaml` is the real fix for flaky search.

Security: the agent reads untrusted web content, and FireCrawl/OpenSERP sit inside the tailnet. Every URL is checked first
(`assert_public_url`): http(s) only; localhost, private, link-local, CGNAT/Tailscale and `*.ts.net`/`*.local` hosts are refused,
including hostnames that *resolve* to them. Tool output is headed with an untrusted-content notice.

## What was removed, and one decision to know about

* Mattermost (router, client, bootstrap, compose service, settings, DB columns). Migration `b5c6d7e8f9a0` is reversible and was
  tested against seeded rows both ways.
* Camofox. Its only job in this codebase was driving Sci-Hub mirrors through a stealth browser around the host's anti-bot check.
  FireCrawl cannot click-and-capture downloads, and re-creating that on a different service was not done on purpose: full-text
  acquisition is now **open-access only** (direct PDF when OpenAlex has one, otherwise FireCrawl reads the open-access page). A
  paywalled paper is reported as not retrievable and the researcher uploads the PDF (`experiment_add_file`). This also matches
  `docs/19-research-publication-readiness.md`'s rule that anything feeding a benchmark/publication path be OA-only.

## Running it

```bash
python3 orchestrator/scripts/init_vault.py ~/Documents/OpenBioLab-Vault
# .env: OBSIDIAN_VAULT_PATH=..., ANTHROPIC_API_KEY or `claude auth login` in the container, optional API_TOKEN
docker compose up -d
docker compose exec orchestrator python scripts/seed_dev_data.py
# open the repo in Claude Code and approve the `openbiolab` MCP server (.mcp.json)
```

## Tests

`test_obsidian_vault.py` (vault semantics), `test_kg_export.py` (live Postgres: cross-experiment aggregation, idempotent re-sync,
path-escape), `test_experiments_api.py` (live Postgres, turn stubbed), `test_web_services.py` (mocked HTTP: parsing, retry,
SSRF, job polling, cancellation), `test_claude_code_mcp.py` (the real MCP protocol over stdio against the real API). The live-DB tests skip
when Postgres is unreachable.
