"""Settings loaded from environment / .env at the repo root.

See ../../.env.example for the full set of variables and what each does.
"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    orchestrator_db_url: str = (
        "postgresql+asyncpg://aiscientist:dev_only_change_me@localhost:5432/orchestrator"
    )
    # Optional shared secret for the experiments API. When set, every request must send
    # `Authorization: Bearer <token>`. The compose file only publishes the API on
    # 127.0.0.1, so this is defence in depth, but set it before exposing the port.
    api_token: str = ""
    anthropic_api_key: str = ""
    credential_vault_key: str = ""
    # Flat, one-DOI-per-line Sci-Hub archive index used for the local
    # grep -F -x waterfall check in app/tools/literature_discovery.py --
    # NOT the 32GB scihub.sql dump (too slow to query directly, see
    # docs/10-build-plan.md's architecture pivot note).
    scihub_doi_index_path: str = (
        "../data/Databases/scihub/sci-hub-doi-2022-02-12.txt"
    )
    # Where the Obsidian vault lives (docs/23-claude-code-obsidian.md). Every
    # experiment turn, paper and knowledge-graph entity is written here as
    # linked markdown notes. Inside docker-compose this is the /vault mount;
    # leave empty to disable vault writes entirely.
    vault_path: str = "../vault"
    # Base URL used in links back to this service (full-report link-outs).
    # Defaults to localhost since local dev browses from the host.
    orchestrator_public_url: str = "http://localhost:8000"
    # OpenAlex API key (app/tools/literature_discovery.py). Without one,
    # requests draw on the small anonymous daily budget shared by everyone
    # on the host's IP address; a free key has its own budget.
    openalex_api_key: str = ""

    # Web search and scraping (app/web_services.py, docs/23-claude-code-obsidian.md).
    # These replace the Camofox stealth browser. Search is OpenSERP and scraping is
    # FireCrawl, each the only provider for its job -- there is deliberately no
    # fallback to anything else, so a failure is reported, not masked. Both default to
    # the self-hosted instances on the tailnet (OpenSERP on the Pi, FireCrawl on the LOQ).
    openserp_url: str = "http://100.65.71.66:7000"
    firecrawl_url: str = "http://100.73.241.74:3002"
    # Only if the FireCrawl instance enforces auth (sent as `Authorization: Bearer`).
    firecrawl_api_key: str = ""
    # Molecular dynamics on the LOQ's GPU (md_service/, app/md_client.py). The service listens on the
    # LOQ's tailnet address and requires this token.
    md_service_url: str = "http://100.73.241.74:8765"
    md_service_token: str = ""
    web_request_timeout_s: float = 90.0  # OpenSERP answers in 5-15 s; FireCrawl renders a real browser page
    web_connect_timeout_s: float = 5.0   # a machine that is up answers a TCP connect in well under a second
    # Where downloaded PDFs are saved, one file per DOI. Used only as the
    # fallback when no Experiment is in scope (app/experiment_context.py) --
    # e.g. standalone tool calls outside a live agent run. A real agent run
    # always saves into that Experiment's own data/Experiments/<id>/papers/
    # instead.
    papers_download_dir: str = "../data/Databases/papers"
    # Root directory each Experiment gets its own <id>/ subfolder under
    # (papers/, findings/, papers.json manifest, conclusion.md). See the
    # Experiments plan -- this is what makes "save individual experiments in
    # a separate folder" real instead of everything landing in one shared
    # pile.
    experiments_dir: str = "../data/Experiments"

    # One-shot completion backend for read_paper's structured extraction
    # and /experiment conclude's synthesis (app/llm_backend.py) -- NOT the
    # master agent's own multi-turn loop, which always uses claude_agent_sdk
    # regardless of this setting. "auto" (default) tries anthropic_api (if
    # ANTHROPIC_API_KEY is set), then lm_studio (if LM_STUDIO_BASE_URL is
    # set), then falls back to claude_subscription (the `claude` CLI's own
    # login, no separate credential needed). Set explicitly to pin one.
    llm_backend: str = "auto"  # auto | anthropic_api | lm_studio | claude_subscription
    llm_model: str = "claude-sonnet-5"  # model id for the anthropic_api backend
    # LM Studio's local OpenAI-compatible server -- same env var names as
    # mcp-server/lm_studio_client.py and the enterprise-pain-point-platform
    # pipeline elsewhere in this workspace, for a consistent setup story
    # across projects. Empty chat model = auto-pick the first loaded
    # non-embedding model.
    lm_studio_base_url: str = ""  # e.g. http://localhost:1234/v1
    lm_studio_chat_model: str = ""


settings = Settings()
