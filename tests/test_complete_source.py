
"""Production paths must pass intact article text to the Decisions wire format."""
import csv
from io import BytesIO, StringIO
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from src import stage_two_web
from src.adapters import ReferenceLookupResult
from src.fulltext_sources import FullTextFetcher, FullTextResult, FullTextStatus, ManualUpload
from src.jev_adapter import DECISIONS_URL, OpenRouterJevAdapter, _SUPPORT_WITH_SOURCE_IDENTITY
from src.schemas import CitationPair, EvidenceBasis, SourceStatus
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import PreparedReference
from test_stage_two_web import multi_citation_bundle
from test_fulltext_sources import FakeDownloader, openalex_work, page


TITLE = "Masked training in language models"
DOI = "10.5555/fixture-1"
FULL = ("# Methods\n\n完整全文 retains every paragraph.\n\n" * 2180) + "The final pass retained this last line."
ABSTRACT = "The original abstract starts here.\n\nIt ends with a distinct original sentence."


def response(payload):
    return BytesIO(json.dumps(payload).encode())


class Wire:
    def __init__(self, reject=()):
        self.requests = []
        self.reject = reject

    def __call__(self, request, *, timeout):
        assert request.full_url == DECISIONS_URL
        payload = json.loads(request.data)
        self.requests.append(payload)
        name, question = next(iter(payload["questions"].items()))
        if name == "title_relevance":
            assert set(payload["state"]) == {"claim", "title"}
            answer = {"type": "choice", "choice": "related", "confidence": 0.8,
                      "probabilities": {"related": 0.8, "unrelated": 0.1, "uncertain": 0.1}}
        else:
            assert name == "citation_support"
            assert question == _SUPPORT_WITH_SOURCE_IDENTITY
            assert payload["state"]["reference_number"] == 1
            text = payload["state"]["evidence"]
            if text in self.reject:
                raise HTTPError(request.full_url, 400, "rejected", {},
                                response({"error": {"code": 400, "message": "HTTP 400: "
                                           + json.dumps({"detail": {"error_type": "max_tokens_exceeded"}})}}))
            answer = {"type": "noul", "noul": 0.8}
        return response({"id": "mock-decision", "model": payload["model"], "answers": {name: answer}})

    @property
    def q2_texts(self):
        return [p["state"]["evidence"] for p in self.requests if "citation_support" in p["questions"]]


@pytest.mark.parametrize(("full", "summary", "reject", "wanted", "status", "basis"), [
    (FULL, ABSTRACT, (), [FULL], "completed", "全文"),
    ("", ABSTRACT, (), [ABSTRACT], "completed", "摘要"),
    ("", "", (), [], "unverifiable", None),
    (FULL, ABSTRACT, (FULL,), [FULL, ABSTRACT], "completed", "摘要"),
    (FULL, "", (FULL,), [FULL], "source_input_limit", None),
    (FULL, ABSTRACT, (FULL, ABSTRACT), [FULL, ABSTRACT], "source_input_limit", None),
], ids=["full", "abstract", "no-source", "long-full", "long-full-no-summary", "both-too-long"])
def test_whole_paper_decisions_and_csv(monkeypatch, tmp_path, full, summary, reject, wanted, status, basis):
    wire = Wire(reject)
    observed = []
    monkeypatch.setattr("src.stage_two_models.urlopen", wire)
    monkeypatch.setattr(LegacyEvidenceProvider, "prepare", lambda self, case:
                        PreparedReference(TITLE, doi=DOI, identity_status="crossref_doi", version="v1"))
    monkeypatch.setattr(stage_two_web.UploadEvidenceProvider, "_fetch_fulltext", lambda *_:
                        FullTextResult(FullTextStatus.GOT_FULL_TEXT, full) if full
                        else FullTextResult(FullTextStatus.NO_OPEN_ACCESS))

    def lookup(pair, metadata):
        observed.append(pair.ref_number)
        return ReferenceLookupResult(pair.ref_number, TITLE, doi=DOI, abstract=summary,
                                     source_status=SourceStatus.GOT_ABSTRACT if summary else SourceStatus.NO_ABSTRACT)

    monkeypatch.setattr(stage_two_web.EvidenceResolver, "from_keys", lambda **kwargs:
                        SimpleNamespace(fulltext=SimpleNamespace(downloader=None),
                                        lookup=SimpleNamespace(lookup_with_metadata=lookup)))
    bundle = multi_citation_bundle()
    args = (bundle, ("jev-v1",), 1, tmp_path, {"OPENROUTER_API_KEY": "mock-only"})
    outcome, data = stage_two_web.run_web_review(*args, simulated=False)
    [row] = outcome["results"]
    assert wire.q2_texts == wanted
    assert len(wire.requests) == len(wanted) + 1
    assert row["status"] == status
    assert len(observed) == (0 if full and not reject else 1)
    [result] = csv.DictReader(StringIO(data.decode("utf-8-sig")))
    assert "retrieval_status" not in result and "evidence_locations" not in result
    if basis:
        assert row["decision_basis"] == basis and row["model_result"]["score"] == 0.8
        assert result["evidence_sent"] == wanted[-1]
    else:
        assert row["label"] is None
    if FULL in reject:
        assert "全文超過" in (row["error"] or row["evidence"]["note"])
        assert row["evidence"]["fulltext_status"] == "got_full_text"
    stage_two_web.run_web_review(*args, simulated=False)
    assert len(wire.requests) == len(wanted) + 1


def test_pasted_long_source_falls_back_to_the_complete_abstract_without_repeating_q1(monkeypatch):
    wire = Wire((FULL,))
    monkeypatch.setattr("src.jev_adapter.urlopen", wire)
    pair = CitationPair("pair", "A claim [1].", "[1]", 1, "[1] " + TITLE)
    abstract = ReferenceLookupResult(1, TITLE, abstract=ABSTRACT, source_status=SourceStatus.GOT_ABSTRACT)
    result = OpenRouterJevAdapter("mock", complete_source=True).judge(
        pair, ReferenceLookupResult(1, TITLE), evidence_text=FULL,
        evidence_basis=EvidenceBasis.FULL_TEXT, fallback_abstract=lambda: abstract,
    )
    assert wire.q2_texts == [FULL, ABSTRACT]
    assert len(wire.requests) == 3
    assert result.support_score == 0.8 and result.source_text_sent == ABSTRACT
    assert "全文超過" in result.error_message


def test_manual_publisher_pdf_is_passed_complete(monkeypatch, tmp_path):
    wire = Wire()
    monkeypatch.setattr("src.stage_two_models.urlopen", wire)
    monkeypatch.setattr(LegacyEvidenceProvider, "prepare", lambda self, case:
                        PreparedReference(TITLE, doi=DOI, identity_status="crossref_doi", version="v1"))
    marker = "<!-- block_0001 page:1 flow:0 -->\n"
    text = f"# {TITLE}\n\nDOI: {DOI}\n\n" + FULL
    monkeypatch.setattr(FullTextFetcher, "fetch_upload", lambda *a, **kw:
                        FullTextResult(FullTextStatus.GOT_FULL_TEXT, marker + text, "manual_upload"))
    monkeypatch.setattr(FullTextFetcher, "fetch", lambda *_: pytest.fail("manual source must avoid automatic lookup"))
    bundle = multi_citation_bundle()
    upload = (bundle["ready_pairs"][0]["reference"]["ref_id"], ManualUpload("cited.pdf", b"%PDF fixture"))
    stage_two_web.run_web_review(bundle, ("jev-v1",), 1, tmp_path, {"OPENROUTER_API_KEY": "mock"},
                                simulated=False, upload=upload)
    assert wire.q2_texts == [text]


@pytest.mark.parametrize("pdf_available", [False, True])
def test_publisher_record_tries_declared_pdf_and_keeps_clean_abstract(monkeypatch, pdf_available):
    from src.reference_metadata import ReferenceMetadata

    address, pdf = "https://publisher.test/record", "https://publisher.test/get-pdf"
    abstract = "This study measured sample stability in an independent experiment. " * 14
    html = (f'<html><head><meta name="abstract" content="{abstract}">'
            f'<meta name="citation_pdf_url" content="{pdf}"></head><body><h1>Source paper</h1>'
            f'<p>{abstract}</p><h2>References (23)</h2>'
            + "<p>Related articles, cited by, citation and download tools.</p>" * 100
            + "</body></html>")
    responses = {"https://api.openalex.org/works/doi:": openalex_work([{"is_oa": True, "landing_page_url": address}]),
                 address: page(html)}
    if pdf_available:
        responses[pdf] = page("%PDF-1.7 fixture", "application/pdf")
        monkeypatch.setattr("src.fulltext_sources.pdf_to_markdown", lambda data: (FULL, "pymupdf", ""))
    downloader = FakeDownloader(responses)
    result = FullTextFetcher(downloader=downloader, cache=None).fetch(ReferenceMetadata(doi=DOI))
    assert pdf in downloader.calls
    if pdf_available:
        assert result.ok and result.markdown == FULL
    else:
        assert result.status == FullTextStatus.ABSTRACT_PAGE_ONLY
        assert result.markdown == "## Abstract\n\n" + abstract.strip()



def test_one_sentence_with_two_citations_sends_two_distinct_sources(monkeypatch, tmp_path):
    from src.document_conversion import convert_document
    from src.handoff_bundle import build_handoff_bundle
    from src.whole_paper import extract_whole_paper
    import pymupdf

    with pymupdf.open() as pdf:
        page1 = pdf.new_page()
        page1.insert_text((72, 72), "The methods improved accuracy [1, 2].")
        page1.insert_text((72, 108), "References")
        page1.insert_text((72, 132), '[1] A. Writer, "First Accuracy Method," 2024.')
        page1.insert_text((72, 156), '[2] B. Writer, "Second Accuracy Method," 2023.')
        data = pdf.tobytes()
    document = convert_document(data, "example.pdf")
    bundle = json.loads(build_handoff_bundle(document, extract_whole_paper(document)).to_json_bytes())
    assert len(bundle["ready_pairs"]) == 2
    requests = []

    class Transport:
        pause_reason = ""

        def __init__(self, *_args, **_kwargs):
            pass

        def __call__(self, endpoint, body):
            assert endpoint == DECISIONS_URL
            requests.append(body)
            from scripts.stage_two import simulated_transport
            return simulated_transport(endpoint, body)

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("COHERE_API_KEY", raising=False)
    monkeypatch.setattr(stage_two_web, "OpenRouterTransport", Transport)
    monkeypatch.setattr(LegacyEvidenceProvider, "prepare", lambda self, case:
                        PreparedReference(case.title, identity_status="crossref_match", version="v1"))
    monkeypatch.setattr(stage_two_web.UploadEvidenceProvider, "_fetch_fulltext", lambda self, meta, case, ref:
                        FullTextResult(FullTextStatus.GOT_FULL_TEXT, case.title + "\n" + FULL))
    outcome, _ = stage_two_web.run_web_review(
        bundle, ("jev-v1",), 2, tmp_path, {"OPENROUTER_API_KEY": "mock"}, simulated=False)
    decisions = [request["state"] for request in requests if "citation_support" in request["questions"]]
    assert len(decisions) == 2
    assert {state["reference_number"]: state["evidence"].splitlines()[0] for state in decisions} == {
        1: "First Accuracy Method", 2: "Second Accuracy Method",
    }
    assert all(row["status"] == "completed" for row in outcome["results"])
