from dataclasses import replace

from unittest.mock import Mock

import pytest

from src.adapters import ReferenceLookupResult
from src.schemas import SourceStatus
from src.fulltext_sources import Download, FullTextFetcher, FullTextResult, FullTextStatus
from src.reference_lookup import ReferenceLookupAdapter, _Lookup
from src.reference_metadata import ReferenceMetadata
from src.source_evidence import EvidenceResolver
from src.stage_two_inputs import CitationCase, PreparedReference, InputCase
from src.stage_two_run import StageTwoRunner
from src.stage_two_web import UploadEvidenceProvider


@pytest.mark.parametrize("change,verified", [
    ({}, True), ({"publication_year": 2021}, False), ({"authorships": []}, False),
    ({"authorships": [{"author": {"display_name": "Bob Lee"}}]}, False),
    ({"doi": "https://doi.org/10.1234/other"}, False),
    ({"display_name": "Example study version 2"}, False),
])
def test_abstract_binding(monkeypatch, change, verified):
    words = "We present a study of a new approach and compare the findings with prior research. " * 4
    inverted = {}
    for i, word in enumerate(words.split()):
        inverted.setdefault(word, []).append(i)
    work = {"id": "https://openalex.org/W123", "display_name": "Example study",
            "publication_year": 2022, "authorships": [{"author": {"display_name": "Alice Lee"}}],
            "abstract_inverted_index": inverted, **change}
    lookup = ReferenceLookupAdapter()
    monkeypatch.setattr(_Lookup, "run", _Lookup.openalex)
    monkeypatch.setattr(lookup.http, "get", lambda *_: (200, {"results": [work]}, ""))
    fetcher = FullTextFetcher(cache=None)
    monkeypatch.setattr(fetcher, "fetch", lambda _: FullTextResult(FullTextStatus.NO_IDENTIFIER))
    provider = UploadEvidenceProvider(EvidenceResolver(fetcher, lookup), None, complete_source=True)
    case = CitationCase("doc", "p", "ref_n_1", "claim", "g", "Some claim", "[1]", "Example study")
    ref = PreparedReference("Example study", first_author="A. Lee", publication_year=2022,
                            identity_status="low_score")
    for _ in range(2):
        result = provider.retrieve(case, ref)
        assert (result.identity_status == "linked_to_checked_reference") is verified
    if verified:
        assert result.text == words.strip()
        checkpoint = Mock(complete_source=True)
        runner = StageTwoRunner(checkpoint, provider, Mock())
        runner._record(InputCase(case), "jev-v1", ref, evidence=result, model_result={
            "status": "completed", "input": {"evidence": result.text}, "label": "supported"})
        saved = checkpoint.write.call_args.args[-1]
        assert saved["reference"]["identity_state"] == "checked"
        assert saved["evidence"]["identity_status"] == "linked_to_checked_reference"
        assert ref.identity_status == "low_score"
        assert provider.retrieve(case, replace(ref, url="https://example.org/v2")).identity_status != result.identity_status


@pytest.mark.parametrize("domain,author,year,title,verified", [
    ("cdn.example.org", "Example", "2024", "Annual report", True),
    ("cdn.example.org.attacker.net", "Example", "2024", "Annual report", False),
    ("cdn.example.org", "Other", "2024", "Annual report", False),
    ("cdn.example.org", "Example", "2023", "Annual report", False),
    ("cdn.example.org", "Example", "2024", "Annual report v2", False),
])
def test_organization_binding(monkeypatch, domain, author, year, title, verified):
    page = "https://example.org/reports/annual-report"
    link = f"https://{domain}/annual-report.pdf"
    meta = ReferenceMetadata(title="Annual report", url=page, first_author="Example", publication_year=2024)
    fetcher = FullTextFetcher(cache=None)

    def get(url, **kwargs):
        if url == page:
            html = f'<html><a href="{link}">Read</a></html>'
            return Download(200, "text/html", html.encode(), resolved_url=url)
        assert domain == "cdn.example.org" and url == link
        return Download(200, "application/pdf", b"%PDF", resolved_url=url)

    monkeypatch.setattr(fetcher.downloader, "get", get)
    text = f"{title}\n{author}\n{year}\nBody"
    monkeypatch.setattr(fetcher, "_from_pdf", lambda data, source, url, run:
                        FullTextResult(FullTextStatus.GOT_FULL_TEXT, text, source, url))
    assert bool(fetcher.organization_report(meta)) is verified
    assert fetcher.organization_report(replace(meta, arxiv_id="2301.12345v2")) is None
    assert fetcher.organization_report(replace(meta, doi="10.1234/test")) is None

@pytest.mark.parametrize("preprint_only", [True, False])
def test_inferred_preprint_does_not_inherit_publication_identity(monkeypatch, preprint_only):
    fetcher = FullTextFetcher(cache=None)
    paper = "https://arxiv.org/pdf/2301.12345"
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, "Unverified edition", "oa_pdf", paper, cache_hit=True)
    monkeypatch.setattr(fetcher, "fetch", lambda _: full)
    ref = PreparedReference("A publication", doi="10.1234/pub", identity_status="crossref_doi")
    lookup = ReferenceLookupAdapter()
    abstract = ReferenceLookupResult(1, ref.title, doi=ref.doi, abstract="Published abstract",
                                     abstract_source="arxiv" if preprint_only else "Crossref",
                                     abstract_url=paper if preprint_only else "https://doi.org/" + ref.doi,
                                     source_status=SourceStatus.GOT_ABSTRACT)
    monkeypatch.setattr(lookup, "lookup_with_metadata", lambda *a, **kw: abstract)
    provider = UploadEvidenceProvider(EvidenceResolver(fetcher, lookup), None, complete_source=True)
    case = CitationCase("doc", "p", "ref_n_1", "claim", "g", "Claim", "[1]", "A publication")
    result = provider.retrieve(case, ref)
    assert result.text == ("" if preprint_only else "Published abstract")
    assert result.fulltext_status == "source_version_unverified"
    assert result.identity_status == ("source_version_unverified" if preprint_only else "linked_to_checked_reference")
