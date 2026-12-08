from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest

from scripts.stage_two import simulated_transport
from src.fulltext_passages import source_sentences
from src.fulltext_sources import FullTextResult, FullTextStatus
from src.hybrid_retrieval import (
    EMBED_URL, RERANK_URL, HybridRetriever, RetrievalCache,
)
from src.stage_two_inputs import PreparedReference
from src.stage_two_models import ApiResponse, BudgetExhausted
from src.stage_two_web import UploadEvidenceProvider, run_web_review
from test_stage_two_web import bundle_for


class SearchAPI:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail

    def __call__(self, endpoint, body):
        self.calls.append((endpoint, body))
        if self.fail == "budget" and len(self.calls) > 1:
            raise BudgetExhausted("test request ceiling")
        audit = {"trace_id": uuid4().hex, "requested_model": body["model"], "cost_usd": .002,
                 "cost_basis": "api_reported", "elapsed_seconds": .1, "attempts": [{"http_status": 200}]}
        if endpoint == EMBED_URL:
            vectors = [{"index": index, "embedding": ([1, 0] if "fenestration" in text.lower()
                        or text.startswith("Openings") else [0, 1])} for index, text in enumerate(body["input"])]
            return ApiResponse({"data": list(reversed(vectors))}, audit)
        if self.fail == "rerank":
            return ApiResponse({}, audit, "OpenRouter HTTP 429")
        if self.fail == "malformed":
            return ApiResponse({"results": [{"index": -1, "relevance_score": .95}]}, audit)
        return ApiResponse({"results": [
            {"index": index, "relevance_score": (1 if "fenestration" in text.lower() else .2)}
            for index, text in enumerate(body["documents"])
        ]}, audit)


def test_semantic_search_with_no_keyword_hit_and_verbatim_page_span():
    source = (
        "Window DesignSkip to main content\n\n"
        "<!-- block_0001 page:1 -->\nJournal of Architecture | Page 1\n\n"
        "## Background\n\nPrevious authors studied corridors.\n\n"
        "<!-- block_0019 page:2 -->\nJournal of Architecture | Page 2\n\n"
        "## Results\n\nThe fenestration arrangement raised exposure by 42.5%. "
        "This value covers all three cohorts.\n\n"
        "References\n\n[1] Openings improve brightness for everyone.\n"
    )
    api = SearchAPI()
    result = HybridRetriever(api, RetrievalCache(None)).retrieve("Openings improve brightness.", source)
    assert result.status == "hybrid_found"
    assert result.details["keyword_candidates"] == 0
    assert [endpoint for endpoint, _ in api.calls] == [EMBED_URL, EMBED_URL, RERANK_URL]
    assert all("Journal of Architecture" not in text and "everyone" not in text and "Skip" not in text
               for text in api.calls[0][1]["input"])
    primary = result.locations[0]
    assert primary["page"] == 2 and primary["block_id"] == "block_0019"
    assert primary["section"] == "Results"
    assert primary["text"] == source[primary["context_char_start"]:primary["context_char_end"]]
    assert "42.5%" in primary["text"] and "three cohorts" in primary["text"]
    assert result.timing["hybrid_retrieval_seconds"] >= result.timing["hybrid_rerank_seconds"]


def test_quotes_kept_deduped_and_table_rows_stay_separate():
    source = (
        "Methods\n\nThe optimizer guarantees a fixed upper bound.\n\n"
        "Discussion\n\nThe optimizer guarantees a fixed upper bound.\n\n"
        "| Method | Accuracy |\n|---|---|\n| APT-2 | 85.2% |\n| R-3 | 52.6% |\n"
        "\n<!-- page break -->\n\n## References\n\n### Other works\n\nA discarded bibliography entry.\n"
    )
    api = SearchAPI()
    selected = HybridRetriever(api, RetrievalCache(None)).retrieve(
        'It “guarantees a fixed upper bound” with APT-2 at 85.2%.', source,
    )
    assert selected.locations[0]["exact_quote"]
    assert selected.text.count("guarantees a fixed upper bound") == 1
    assert any(p["text"] == "| APT-2 | 85.2% |" for p in selected.locations)
    assert "bibliography" not in selected.text and "page break" not in selected.text
    assert source_sentences(source)[0].section == "Methods"


def test_batched_cache_survives_pause_and_reuses_document_for_new_claim(tmp_path):
    source = "\n\n".join(f"The recorded method produced {i + 1200} observations." for i in range(51))
    cache = tmp_path / "vectors.sqlite3"
    paused = SearchAPI(fail="budget")
    with pytest.raises(BudgetExhausted):
        HybridRetriever(paused, RetrievalCache(cache)).retrieve("Initial claim", source)
    api = SearchAPI()
    first = HybridRetriever(api, RetrievalCache(cache)).retrieve("Initial claim", source)
    assert first.details["document_embedding_cache_hits"] == 1
    assert [len(body["input"]) for endpoint, body in api.calls if endpoint == EMBED_URL] == [24, 3, 1]
    assert len(api.calls[-1][1]["documents"]) <= 60
    second = HybridRetriever(api, RetrievalCache(cache)).retrieve("Another claim", source)
    assert second.cache_hits["document_embeddings"] is True
    assert [call["stage"] for call in second.api_calls] == ["query_embedding", "rerank"]
    cached = HybridRetriever(api, RetrievalCache(cache)).retrieve("Another claim", source)
    assert not cached.api_calls and cached.text == second.text
    private = HybridRetriever(api, RetrievalCache(cache)).retrieve("Another claim", source, scope="private-copy")
    assert private.cache_hits["document_embeddings"] is False


def test_parallel_claims_share_one_document_request(tmp_path):
    source = "This document has a record of scholarly activity."
    path = tmp_path / "same.sqlite3"
    api = SearchAPI()
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda i: HybridRetriever(api, RetrievalCache(path)).retrieve(
            f"Claim {i} describes the record.", source,
        ), range(4)))
    assert all(result.status == "hybrid_found" for result in results)
    assert sum(stage == EMBED_URL and body["input"] == [source] for stage, body in api.calls) == 1


@pytest.mark.parametrize("failure", ["rerank", "malformed"])
def test_api_failures_never_produce_keyword_only_evidence(failure):
    result = HybridRetriever(SearchAPI(failure), RetrievalCache(None)).retrieve(
        "Workers apply transaction sharding.", "Workers apply transaction sharding for each ledger."
    )
    assert result.status == "hybrid_retrieval_error"
    assert not result.text and not result.locations
    assert result.api_calls[-1]["error"] and result.api_calls[-1]["stage"] == "rerank"


@pytest.mark.parametrize("fail", [False, True])
def test_whole_paper_checkpoints_hybrid_audit_and_keeps_method_b_independent(monkeypatch, tmp_path, fail):
    from src import stage_two_web

    requests = []

    class Transport:
        pause_reason = ""

        def __init__(self, *args, **kwargs):
            self.search = SearchAPI("rerank" if fail else None)

        def __call__(self, endpoint, body):
            requests.append((endpoint, body))
            if endpoint in {EMBED_URL, RERANK_URL}:
                return self.search(endpoint, body)
            return simulated_transport(endpoint, body)

    def prepare(self, case):
        return PreparedReference(case.title, doi=case.doi, identity_status="crossref_doi", version="test")

    text = "## Methods\n\nThe work used masked training on the selected dataset."
    monkeypatch.setattr(stage_two_web, "OpenRouterTransport", Transport)
    monkeypatch.setattr(stage_two_web, "HybridRetriever",
                        lambda transport: HybridRetriever(transport, RetrievalCache(None)))
    monkeypatch.setattr(UploadEvidenceProvider, "prepare", prepare)
    monkeypatch.setattr(UploadEvidenceProvider, "_fetch_fulltext", lambda *_: FullTextResult(
        FullTextStatus.GOT_FULL_TEXT, text, "oa_pdf",
    ))
    report, _ = run_web_review(bundle_for("pdf"), ("jev-v1", "llm-direct"), 1, tmp_path,
                               {"OPENROUTER_API_KEY": "ignored"}, simulated=False)
    row = next(item for item in report["results"] if item["variant"] == "jev-v1")
    assert row["status"] == ("retrieval_error" if fail else "completed")
    assert row["evidence"]["retrieval"]["version"] == "hybrid-fulltext-v1"
    assert any(call["step"] == "retrieval" and call["stage"] == "rerank" for call in report["api_calls"])
    questions = [name for _, body in requests for name in body.get("questions", {})]
    assert ("citation_support" in questions) is not fail
    assert any(item["variant"] == "llm-direct" and item["status"] == "completed" for item in report["results"])
