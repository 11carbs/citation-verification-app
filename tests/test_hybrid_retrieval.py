import base64
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import struct
from uuid import uuid4

import pytest

from scripts.stage_two import simulated_transport
from src.fulltext_passages import source_sentences
from src.fulltext_sources import FullTextResult, FullTextStatus
from src.hybrid_retrieval import (
    EMBED_BATCH_BYTES, EMBED_URL, RERANK_URL, HybridRetriever, RetrievalCache,
    RetrievalAPIError, VERSION, _API_CACHE_VERSION, _digest, _document_batches, _embeddings,
)
from src.stage_two_inputs import PreparedReference
from src.stage_two_models import ApiResponse, BudgetExhausted, MAX_API_RESPONSE_BYTES, OpenRouterTransport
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


def test_filters_metadata_but_preserves_prose_under_keywords_and_figure_caption():
    source = (
        "Blockchain Transaction Representations\n"
        "# Blockchain Transaction\n\n"
        "Transaction Representations\n\n"
        "## Keywords\n\n"
        "Blockchain, tracing, transaction representations\n\n"
        "The method processes Bitcoin, Litecoin, and Ethereum in parallel.\n\n"
        "## Cite this\n\n"
        '@article{transaction, title = "Blockchain Transaction Representations"}\n'
        'keywords = "blockchain, tracing, transaction representations",\n'
        "KW - blockchain transaction representations\n\n"
        "## Results\n\n"
        "TY  - JOUR\n"
        "N2  - The exported duplicate has no evidentiary value.\n"
        "The second export line should also be discarded.\n"
        "ER  -\n\n"
        "<!-- block_0001 page:5 -->\nTracing Method Labels\n\n"
        "<!-- block_0002 page:5 -->\nInput data types\n\n"
        "<!-- block_0003 page:5 -->\nLiquidity Network\n\n"
        "<!-- block_0004 page:5 -->\n"
        "Fig. 2. Graph nodes are accounts, and edges encode transaction values.\n\n"
        "Algorithm 3 updates each account until the balance stabilizes.\n\n"
        "The value is computed using y = (a + b) / 100 for each account.\n\n"
        "We also acknowledge and thank the external team\n"
        "for reviewing the second draft of the study.\n\n"
        "The results were stable over all seven runs."
    )
    api = SearchAPI()
    result = HybridRetriever(api, RetrievalCache(None)).retrieve(
        "The method processes transactions.", source, title="Blockchain Transaction Representations",
    )
    candidates = " ".join(api.calls[0][1]["input"])
    for removed in ("Transaction Representations", "export", "Input data types", "Liquidity Network",
                    "acknowledge", "reviewing the second draft"):
        assert removed.casefold() not in candidates.casefold()
    for kept in ("processes Bitcoin", "Graph nodes", "Algorithm 3 updates", "y = (a + b) / 100",
                 "all seven runs"):
        assert kept in candidates
    assert result.status == "hybrid_found"


def test_duplicate_passages_backfill_and_keep_distinct_results():
    source = (
        "- The method detected 15 fraudulent transfers during testing.\n\n"
        "The method detected 15 fraudulent transfers during testing\n\n"
        "The method detected 15 fraudulent transfers during testing across four bridges.\n\n"
        "The method detected 18 fraudulent transfers during testing across two bridges.\n\n"
        "An independent baseline found three additional fraudulent transfers.\n\n"
        "The experiment used 420 records drawn from a separate dataset."
    )
    result = HybridRetriever(SearchAPI(), RetrievalCache(None)).retrieve("Fraudulent transfers", source)
    assert len(result.locations) == 4
    assert result.text.count("detected 15 fraudulent transfers") == 1
    assert all(phrase in result.text for phrase in ("across four bridges", "detected 18",
                                                    "independent baseline", "420 records"))


def test_pdf_continuations_preserve_offsets_and_never_cross_marked_boundaries():
    source = (
        "<!-- block_0141 page:9 -->\n"
        "For each case we recorded the number of layers and the transaction\n\n"
        "<!-- block_0142 page:9 -->\n"
        "fees (i.e., gas cost), and compared the results on both ledgers.\n\n"
        "<!-- block_0143 page:9 -->\n"
        "The model was trained from scratch using an extended and aug-\n\n"
        "<!-- block_0145 page:10 -->\n"
        "mented dataset from a previous study, covering a four-year period.\n"
        "This dataset includes 68 million records.\n\n"
        "<!-- block_0146 page:10 -->\n"
        "This first column ends in a visibly incomplete phrase\n\n"
        "<!-- block_0147 page:10 flow:0 -->\n"
        "an independent column starts with a lower case phrase.\n\n"
        "<!-- block_0148 page:10 flow:1 -->\n"
        "We show the entire calculation for the method\n\n"
        "<!-- block_0149 page:10 flow:1 -->\n"
        "## Results\n\n"
        "another section starts with a lower case phrase."
    )
    result = HybridRetriever(SearchAPI(), RetrievalCache(None)).retrieve("transaction fees and dataset", source)
    assert "transaction fees" in result.text and "augmented dataset" in result.text
    assert "phrase an independent" not in result.text
    assert "method another section" not in result.text and "<!--" not in result.text
    stitched = [passage for passage in result.locations if "source_spans" in passage]
    assert len(stitched) == 2
    fragments = [[source[x["char_start"]:x["char_end"]] for x in p["source_spans"]] for p in stitched]
    assert any(parts[0].endswith("transaction") and parts[1].startswith("fees") for parts in fragments)
    assert any(parts[0].endswith("aug-") and parts[1].startswith("mented dataset") for parts in fragments)


def test_fulltext_pdf_conversion_marks_adjacent_text_and_rejects_column_jump(monkeypatch):
    from types import SimpleNamespace

    from src import document_conversion
    from src.fulltext_sources import _pymupdf_markdown

    blocks = (
        document_conversion.DocumentBlock(
            "block_0001", "For this example we counted all transaction", "p1", 1, (50, 50, 260, 70),
        ),
        document_conversion.DocumentBlock(
            "block_0002", "fees and stored the exact amounts for each trial.", "p1", 1, (50, 76, 250, 100),
        ),
        document_conversion.DocumentBlock(
            "block_0003", "another column contains separate data for the analysis.", "p1", 1, (310, 50, 550, 73),
        ),
    )
    document = SimpleNamespace(
        blocks=blocks,
        markdown="\n\n".join(f"<!-- {block.block_id} -->\n{block.markdown}" for block in blocks),
    )
    monkeypatch.setattr(document_conversion, "convert_document", lambda *_: document)
    text, error = _pymupdf_markdown(b"fixture", "source.pdf")
    assert not error
    assert "<!-- block_0002 page:1 flow:1 -->" in text
    assert "<!-- block_0003 page:1 flow:0 -->" in text
    assert "transaction fees" in source_sentences(text)[0].search_text


def test_long_pdf_sentence_never_indexes_part_of_a_block_marker():
    text = (
        "<!-- block_0001 page:1 -->\n"
        + ("method " * 285).rstrip()
        + "\n\n<!-- block_0002 page:1 flow:1 -->\n"
        + "continues using the exact measurement values recorded for each trial."
    )
    sentences = source_sentences(text)
    assert len(sentences) == 2
    assert all("block_0002" not in sentence.search_text for sentence in sentences)
    assert sentences[1].search_text.startswith("continues using")


def test_batched_cache_survives_pause_and_reuses_document_for_new_claim(tmp_path):
    source = "\n\n".join(f"The recorded method produced {i + 1200} observations." for i in range(243))
    cache = tmp_path / "vectors.sqlite3"
    paused = SearchAPI(fail="budget")
    with pytest.raises(BudgetExhausted):
        HybridRetriever(paused, RetrievalCache(cache)).retrieve("Initial claim", source)
    api = SearchAPI()
    first = HybridRetriever(api, RetrievalCache(cache)).retrieve("Initial claim", source)
    assert first.details["document_embedding_cache_hits"] == 1
    assert [len(body["input"]) for endpoint, body in api.calls if endpoint == EMBED_URL] == [120, 3, 1]
    assert [body["encoding_format"] for endpoint, body in api.calls if endpoint == EMBED_URL] == [
        "base64", "base64", "float",
    ]
    assert len(api.calls[-1][1]["documents"]) <= 60
    second = HybridRetriever(api, RetrievalCache(cache)).retrieve("Another claim", source)
    assert second.cache_hits["document_embeddings"] is True
    assert [call["stage"] for call in second.api_calls] == ["query_embedding", "rerank"]
    cached = HybridRetriever(api, RetrievalCache(cache)).retrieve("Another claim", source)
    assert not cached.api_calls and cached.text == second.text
    private = HybridRetriever(api, RetrievalCache(cache)).retrieve("Another claim", source, scope="private-copy")
    assert private.cache_hits["document_embeddings"] is False


def test_base64_preserves_vector_values_and_rejects_invalid_size():
    vector = [0.25, -0.125] + [0.0] * 1534
    wire = base64.b64encode(struct.pack("<1536f", *vector)).decode("ascii")
    assert _embeddings({"data": [{"index": 0, "embedding": wire}]}, 1) == _embeddings(
        {"data": [{"index": 0, "embedding": vector}]}, 1,
    )
    with pytest.raises(RetrievalAPIError):
        _embeddings({"data": [{"index": 0, "embedding": "AAAA"}]}, 1)


def test_document_batch_caps_utf8_bytes_and_keeps_order():
    texts = [str(i) + "測" * 1970 for i in range(145)]
    batches = [[text for group in batch for text in group] for batch in _document_batches(texts)]
    assert [text for batch in batches for text in batch] == texts
    assert all(len(batch) <= 120 and sum(len(text.encode()) for text in batch) <= EMBED_BATCH_BYTES
               for batch in batches)
    assert len(batches) > 2


def test_upgrades_partial_old_cache_without_reembedding_paid_inputs(tmp_path):
    cache = RetrievalCache(tmp_path / "vectors.sqlite3")
    texts = [f"The test contained row number {i}." for i in range(50)]
    namespace = [_API_CACHE_VERSION, False, "document_embedding", "private-source"]
    old_body = {"model": "openai/text-embedding-3-small", "input": texts[:24],
                "encoding_format": "float", "provider": {"data_collection": "deny"}}
    cache.get_or_create(_digest([*namespace, old_body]), lambda: [[0.0, 1.0]] * 24)
    api = SearchAPI()
    retriever = HybridRetriever(api, cache)
    result = retriever.retrieve("Find the row", "\n\n".join(texts), scope="private-source")
    assert result.status == "hybrid_found"
    assert api.calls[0][1]["input"] == texts[24:]
    assert api.calls[0][1]["encoding_format"] == "base64"
    rerun = retriever.retrieve("Find the row", "\n\n".join(texts), scope="private-source")
    assert not rerun.api_calls and rerun.text == result.text


def test_retrieval_transport_reuses_session_and_enforces_original_response_cap(monkeypatch):
    created = []
    body = {"model": "example"}

    class Response:
        status_code = 200

        def __init__(self, data):
            self.raw = self
            self.data = BytesIO(data)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.data.close()

        def read(self, count, *, decode_content):
            assert decode_content and count == MAX_API_RESPONSE_BYTES + 1
            return self.data.read(count)

    class Session:
        def __init__(self):
            self.count = 0
            created.append(self)

        def post(self, url, **options):
            assert options["stream"] and not options["allow_redirects"]
            self.count += 1
            return Response(b"{}" if self.count == 1 else b" " * (MAX_API_RESPONSE_BYTES + 1))

    monkeypatch.setattr("src.stage_two_models.requests.Session", Session)
    transport = OpenRouterTransport("test", min_interval=0, retries=0)
    assert not transport(EMBED_URL, body).error
    oversized = transport(RERANK_URL, body)
    assert oversized.error and len(created) == 1 and created[0].count == 2
    assert oversized.audit["attempts"][0]["http_status"] == 200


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
    assert row["evidence"]["retrieval"]["version"] == VERSION
    assert any(call["step"] == "retrieval" and call["stage"] == "rerank" for call in report["api_calls"])
    questions = [name for _, body in requests for name in body.get("questions", {})]
    assert ("citation_support" in questions) is not fail
    assert any(item["variant"] == "llm-direct" and item["status"] == "completed" for item in report["results"])
