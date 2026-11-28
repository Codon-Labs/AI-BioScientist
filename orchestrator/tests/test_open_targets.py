"""Real tests for app/tools/open_targets.py -- no mocking, hits the
live Open Targets GraphQL API on every case here."""
from app.tools.open_targets import (
    get_disease_target_associations,
    get_target_disease_associations,
    search_diseases,
    search_entities,
)


async def text_of(result):
    return result["content"][0]["text"]


async def test_search_entities_finds_egfr():
    result = await search_entities.handler({"query": "EGFR", "max_results": 5})
    text = await text_of(result)
    assert "ENSG00000146648" in text


async def test_search_entities_nonsense_query_returns_no_results_gracefully():
    result = await search_entities.handler({"query": "zzqxnotarealgenexyz123", "max_results": 5})
    text = await text_of(result)
    assert "No Open Targets entities found" in text


async def test_get_target_disease_associations_for_egfr():
    result = await get_target_disease_associations.handler(
        {"ensembl_id": "ENSG00000146648", "max_results": 10}
    )
    text = await text_of(result)
    assert "EGFR" in text
    assert "ENSG00000146648" in text
    assert "association score" in text


async def test_get_target_disease_associations_invalid_id_returns_no_results_gracefully():
    result = await get_target_disease_associations.handler(
        {"ensembl_id": "ENSGNOTAREALID999999", "max_results": 5}
    )
    text = await text_of(result)
    assert "No Open Targets record found" in text


async def test_search_diseases_finds_ipf():
    result = await search_diseases.handler({"query": "idiopathic pulmonary fibrosis", "max_results": 5})
    text = await text_of(result)
    assert "EFO_0000768" in text


async def test_get_disease_target_associations_ranks_ipf_targets():
    result = await get_disease_target_associations.handler(
        {"efo_id": "EFO_0000768", "page_index": 0, "page_size": 10}
    )
    text = await text_of(result)
    assert "idiopathic pulmonary fibrosis" in text
    assert "showing ranks 1-10" in text
    assert "genetic_association" in text
    assert "page_index 1" in text


async def test_get_disease_target_associations_second_page_continues_ranks():
    result = await get_disease_target_associations.handler(
        {"efo_id": "EFO_0000768", "page_index": 1, "page_size": 10}
    )
    text = await text_of(result)
    assert "showing ranks 11-20" in text
    assert "\n11. " in text


async def test_get_disease_target_associations_invalid_id_returns_no_results_gracefully():
    result = await get_disease_target_associations.handler(
        {"efo_id": "EFO_NOTREAL999999", "page_index": 0, "page_size": 5}
    )
    text = await text_of(result)
    assert "No Open Targets record found" in text
