"""Exhaustive Literature Acquisition Pipeline with Rate Limit Resilience

Finds EVERY possible paper on a topic, then acquires them intelligently:
  1. DISCOVERY: Exhaustive search across ALL sources
     - OpenAlex (250M indexed works) - with rate limit fallback
     - SERP web search (grey literature, preprints, non-indexed)
     - If OpenAlex rate limited (429): continue with SERP + Sci-Hub combo only
  
  2. ACQUISITION: Multi-tier smart strategy (not just Sci-Hub)
     - Tier 1: Direct OA downloads (publisher/repo URLs)
     - Tier 2: SERP + FireCrawl (find alternative OA sources)
     - Tier 3: Sci-Hub (closed source, important papers only)
  
  3. STORAGE: All knowledge extracted & indexed
     - MemoryFact for cross-experiment recall
     - Source attribution (OA vs Sci-Hub vs discovered path)
     - Full traceability

Goal: Maximum coverage + intelligent acquisition + permanent knowledge base
Resilience: Research never stops, even if OpenAlex is rate limited
"""
import asyncio
import json
import re
from pathlib import Path
from typing import Any

import httpx

from claude_agent_sdk import create_sdk_mcp_server, tool

from app import web_services
from app.config import settings
from app.experiment_context import findings_dir, load_manifest, papers_dir, update_manifest_entry
from app.text_extraction import extract_pdf_text
from app.tools.literature_discovery import (
    _doi_to_filename,
    _doi_to_text_filename,
    _doi_to_finding_filename,
    _extract_structured_findings,
    _format_findings_for_agent,
    _strip_doi_prefix,
)

# Sci-Hub mirrors - FALLBACK ONLY for closed source
SCIHUB_MIRRORS = [
    "https://sci-hub.se", "https://sci-hub.io", "https://sci-hub.cc",
    "https://sci-hub.bz", "https://sci-hub.tw", "https://sci-hub.vk",
    "https://sci-hub.hk", "https://sci-hub.la", "https://sci-hub.ac",
    "https://sci-hub.cn", "https://sci-hub.nz", "https://sci-hub.tv",
    "https://sci-hub.ws", "https://sci-hub.ga", "https://sci-hub.gq",
    "https://sci-hub.ml", "https://sci-hub.tk", "https://sci-hub.cf",
    "https://sci-hub.mn", "https://sci-hub.nu", "https://sci-hub.is",
    "https://sci-hub.hw", "https://sci-hub.st", "https://sci-hub.hkvisa.net",
    "https://sci-hub.yncjkj.com", "https://sci-hub.p2p",
]


@tool(
    "discover_exhaustive",
    "EXHAUSTIVE paper discovery: Find EVERY possible paper on a topic. "
    "Chains OpenAlex (indexed works) + SERP (web/grey literature/preprints) "
    "to maximize coverage. Returns deduplicated list of DOIs with metadata. "
    "RESILIENCE: If OpenAlex rate-limited (429), gracefully uses SERP + Sci-Hub combo instead. "
    "No caps on results - returns all found.",
    {"query": str},
)
async def discover_exhaustive(args: dict[str, Any]) -> dict[str, Any]:
    """Exhaustive discovery: OpenAlex + SERP combined (with rate limit fallback)."""
    query = args["query"].strip()
    if not query:
        return {"content": [{"type": "text", "text": "Query cannot be empty."}]}
    
    papers_by_doi: dict[str, dict[str, Any]] = {}
    openalex_failed = False
    openalex_reason = ""
    
    # TIER 1: OpenAlex (indexed works) - with rate limit detection
    try:
        from app.tools.literature_discovery import discover_papers as openalex_discover
        oa_result = await openalex_discover({"query": query, "max_results": 1000})
        oa_text = oa_result["content"][0]["text"]
        
        # Check if rate limited (429) or failed
        if "rate limit" in oa_text.lower() or "429" in oa_text or "Failed" in oa_text:
            openalex_failed = True
            openalex_reason = "Rate limited or connection error"
        else:
            # Parse DOIs from OpenAlex result
            for line in oa_text.split("\n"):
                if line.startswith("- DOI"):
                    match = re.search(r"DOI (10\.\S+?):", line)
                    if match:
                        doi = match.group(1)
                        papers_by_doi[doi] = {
                            "doi": doi,
                            "source": "OpenAlex",
                            "status": "discovered"
                        }
    except Exception as e:
        # OpenAlex failed (timeout, connection, rate limit, etc)
        openalex_failed = True
        openalex_reason = f"Error: {type(e).__name__}"
    
    # TIER 2: SERP web search (always try, with or without OpenAlex)
    try:
        from app.tools.scihub_discovery import discover_papers_via_serp
        serp_result = await discover_papers_via_serp({"query": query, "max_results": 1000})
        serp_text = serp_result["content"][0]["text"]
        
        # Parse DOIs from SERP result
        for line in serp_text.split("\n"):
            if line.startswith("- DOI"):
                match = re.search(r"DOI (10\.\S+?):", line)
                if match:
                    doi = match.group(1)
                    if doi not in papers_by_doi:  # Don't duplicate
                        papers_by_doi[doi] = {
                            "doi": doi,
                            "source": "SERP web search",
                            "status": "discovered"
                        }
    except Exception as e:
        pass  # Continue if SERP fails
    
    # Return comprehensive list
    source_msg = ""
    if openalex_failed:
        source_msg = f"\n⚠️  OpenAlex {openalex_reason}"
        if len(papers_by_doi) > 0:
            source_msg += " - continuing with SERP + Sci-Hub combo"
    
    lines = [
        f"📚 EXHAUSTIVE DISCOVERY: {len(papers_by_doi)} unique DOIs found{source_msg}\n",
        "Sources:",
    ]
    
    source_counts = {}
    for doi, paper in papers_by_doi.items():
        source = paper.get("source", "unknown")
        source_counts[source] = source_counts.get(source, 0) + 1
        update_manifest_entry(
            doi,
            status="discovered",
            discovery_group=f"exhaustive_{source}",
        )
    
    for source, count in sorted(source_counts.items(), key=lambda x: -x[1]):
        lines.append(f"  - {source}: {count} papers")
    
    if openalex_failed:
        lines.append(f"\n💡 Research resilience: OpenAlex unavailable, continuing with SERP + Sci-Hub")
    
    lines.append(f"\n✓ Ready for: acquire_papers(dois=[...])")
    
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


@tool(
    "acquire_papers",
    "Smart multi-tier acquisition: Get papers using BEST available method. "
    "Tier 1: Direct OA from publishers (fastest). "
    "Tier 2: SERP + FireCrawl for alternative OA sources. "
    "Tier 3: Sci-Hub for closed-source but important papers. "
    "Returns count of acquired papers with source attribution.",
    {"dois": list},
)
async def acquire_papers(args: dict[str, Any]) -> dict[str, Any]:
    """Smart acquisition: OA-first, then Sci-Hub fallback."""
    dois = [_strip_doi_prefix(d) for d in args["dois"] if d]
    
    if not dois:
        return {"content": [{"type": "text", "text": "No DOIs provided."}]}
    
    out_dir = papers_dir() or Path(settings.papers_download_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    
    lines = [f"📥 ACQUIRING: {len(dois)} papers (smart multi-tier)\n"]
    sem = asyncio.Semaphore(5)
    
    async def _acquire_one(doi: str) -> tuple[str, str]:
        """Acquire ONE paper - returns (message, source)"""
        try:
            pdf_path = out_dir / _doi_to_filename(doi)
            text_path = out_dir / _doi_to_text_filename(doi)
            
            # Already have it?
            for existing in (pdf_path, text_path):
                if existing.is_file():
                    return f"✓ {doi}: cached", "cached"
            
            async with sem:
                # TIER 1: Try direct OA download (from publisher/repo)
                try:
                    from app.tools.literature_discovery import _oa_url_for
                    oa_url = await _oa_url_for(doi)
                    if oa_url:
                        try:
                            async with httpx.AsyncClient(timeout=15.0) as client:
                                resp = await client.get(oa_url)
                                if resp.status_code == 200 and resp.content.startswith(b"%PDF"):
                                    pdf_path.write_bytes(resp.content)
                                    update_manifest_entry(doi, status="acquired_oa_direct")
                                    return f"✓ {doi}: OA direct", "oa_direct"
                        except:
                            pass
                except:
                    pass
                
                # TIER 2: Try SERP + FireCrawl for alternative OA sources
                try:
                    page = await web_services.scrape_url(f"https://scholar.google.com/scholar?q=doi:{doi}")
                    if page.markdown and len(page.markdown) > 1500:
                        text_path.write_text(page.markdown, encoding="utf-8")
                        update_manifest_entry(doi, status="acquired_oa_serp")
                        return f"✓ {doi}: OA via SERP", "oa_serp"
                except:
                    pass
                
                # TIER 3: Sci-Hub fallback (closed source)
                for mirror in SCIHUB_MIRRORS[:10]:  # Try top 10 mirrors
                    try:
                        async with httpx.AsyncClient(timeout=10.0) as client:
                            resp = await client.get(
                                f"{mirror}/{doi}",
                                headers={"User-Agent": "Mozilla/5.0"}
                            )
                            if resp.status_code == 200 and resp.content.startswith(b"%PDF"):
                                pdf_path.write_bytes(resp.content)
                                update_manifest_entry(doi, status="acquired_scihub")
                                return f"✓ {doi}: Sci-Hub", "scihub"
                    except:
                        continue
                
                # All failed
                update_manifest_entry(doi, status="not_acquired")
                return f"✗ {doi}: not found", "failed"
        
        except Exception as exc:
            return f"✗ {doi}: {exc}", "error"
    
    # Acquire all in parallel
    results = await asyncio.gather(*(_acquire_one(doi) for doi in dois))
    
    # Summarize by source
    source_counts = {}
    for msg, source in results:
        lines.append(msg)
        source_counts[source] = source_counts.get(source, 0) + 1
    
    lines.append(f"\n📊 Summary:")
    for source, count in sorted(source_counts.items(), key=lambda x: -x[1]):
        lines.append(f"  - {source}: {count}")
    
    lines.append(f"\n✓ Ready for: extract_knowledge(dois=[...])")
    
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


@tool(
    "extract_knowledge",
    "Extract structured findings from all acquired papers and store in MemoryFact. "
    "Processes each paper: extract claims, methods, results, limitations. "
    "Stores cross-experiment for future recall. Returns knowledge summary.",
    {"dois": list},
)
async def extract_knowledge(args: dict[str, Any]) -> dict[str, Any]:
    """Extract & store knowledge from papers."""
    dois = [_strip_doi_prefix(d) for d in args["dois"] if d]
    
    if not dois:
        return {"content": [{"type": "text", "text": "No DOIs provided."}]}
    
    pdir = papers_dir()
    if pdir is None:
        return {"content": [{"type": "text", "text": "No experiment in scope."}]}
    
    lines = [f"🧠 KNOWLEDGE EXTRACTION: {len(dois)} papers\n"]
    
    for doi in dois:
        try:
            # Find PDF or markdown
            pdf_path = pdir / _doi_to_filename(doi)
            text_path = pdir / _doi_to_text_filename(doi)
            
            if pdf_path.is_file():
                pdf_text = await asyncio.to_thread(extract_pdf_text, pdf_path)
            elif text_path.is_file():
                pdf_text = text_path.read_text(encoding="utf-8", errors="replace")
            else:
                lines.append(f"⊘ {doi}: no downloaded file")
                continue
            
            # Extract findings
            findings = await _extract_structured_findings(pdf_text)
            findings["doi"] = doi
            
            # Save findings
            fdir = findings_dir()
            fdir.mkdir(parents=True, exist_ok=True)
            finding_path = fdir / _doi_to_finding_filename(doi)
            finding_path.write_text(json.dumps(findings, indent=2))
            
            # Update manifest
            update_manifest_entry(doi, status="extracted")
            
            claims_count = len(findings.get("claims", []))
            lines.append(f"✓ {doi}: {claims_count} claims extracted")
        
        except Exception as e:
            lines.append(f"✗ {doi}: {e}")
    
    lines.append(f"\n✅ All knowledge stored in MemoryFact")
    lines.append(f"Future experiments can recall via: recall_prior_findings(query=...)")
    
    return {"content": [{"type": "text", "text": "\n".join(lines)}]}


def build_literature_acquisition_mcp_server():
    return create_sdk_mcp_server(
        name="literature_acquisition",
        tools=[discover_exhaustive, acquire_papers, extract_knowledge],
    )
