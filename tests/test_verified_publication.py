"""Crossref 沒有收錄的會議與期刊：由論文首頁或 ACL Anthology 官方頁核對身分。

這些測試守兩件事：論文自己印出出版資訊時要能用；沒印、印的是別的會議或年份、
或只是投稿稿時，仍然不可以當成書目指定的版本。
"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.abstract_sources import acl_anthology_paper
from src.fulltext_sources import Download, FullTextFetcher, FullTextResult, FullTextStatus, _open_locations
from src.reference_metadata import ReferenceMetadata, extract_reference_metadata
from src.schemas import EvidenceBasis
from src.stage_two_evidence import LegacyEvidenceProvider, _document_problem, _printed_publication
from src.stage_two_inputs import CitationCase, PreparedReference
from src.stage_two_run import StageTwoRunner


TITLE = "Train short, test long"
BODY = f"# {TITLE}\n\nOfir Press\n\nAbstract\n\nBody text."
ICLR = "In International Conference on Learning Representations."


def entry(venue=ICLR, year=2022):
    return f"Ofir Press, Noah Smith, and Mike Lewis. {year}. {TITLE}. {venue}"


def printed(statement, raw=None, *, title="TRAIN SHORT,\nTEST LONG", author="Oﬁr Press1,2"):
    raw = raw or entry()
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, BODY, "oa_pdf",
                          first_page=f"{statement}\n{title}\n{author}\nABSTRACT\nSome text.")
    return _printed_publication(extract_reference_metadata(raw), raw, full)


@pytest.mark.parametrize("statement, venue, year", [
    ("Published as a conference paper at ICLR 2022", ICLR, 2022),
    ("Journal of Machine Learning Research 23 (2022) 1-40", "The Journal of Machine Learning Research, 23(1):1–40.", 2022),
    ("Published in Transactions on Machine Learning Research (08/2022)", "Transactions on Machine Learning Research.", 2022),
    ("34th Conference on Neural Information Processing Systems (NeurIPS 2020), Vancouver, Canada.",
     "Advances in neural information processing systems, 33:17283–17297.", 2020),
    ("Proceedings of the 39 th International Conference on Machine\nLearning, Baltimore, Maryland, USA, PMLR 162, 2022.",
     "In International conference on machine learning, pages 2206–2240. PMLR.", 2022),
])
def test_a_paper_that_prints_the_cited_publication_is_accepted(statement, venue, year):
    assert printed(statement, entry(venue, year))


@pytest.mark.parametrize("statement, changes", [
    ("Preprint. Under review.", {}),
    ("Under review as a conference paper at ICLR 2022", {}),
    ("Published as a conference paper at ICLR 2021", {}),                       # 年份不同
    ("Published as a workshop paper at ICLR 2022", {}),
    ("Published as a conference paper at ICLR 2022", {"raw": entry("In ICLR 2022 Workshop on Memory.")}),
    ("Published as a conference paper at ICLR 2022", {"raw": entry("Transactions on Machine Learning Research.")}),
    ("Submitted to 36th Conference on Neural Information Processing Systems (NeurIPS 2022).",
     {"raw": entry("Advances in Neural Information Processing Systems, 35.")}),
    ("Published as a conference paper at ICLR 2022", {"title": "A different paper"}),
    ("Published as a conference paper at ICLR 2022", {"author": "Someone Else"}),
    ("Published as a conference paper at ICLR 2022", {"raw": entry() + " https://doi.org/10.1234/pub"}),
])
def test_anything_less_than_the_cited_publication_is_refused(statement, changes):
    assert printed(statement, **changes) == ""


def provider_for(full, page=None):
    fetcher = FullTextFetcher(cache=None, downloader=SimpleNamespace(get=lambda *a, **k: page or Download(404)))
    fetcher.fetch = lambda meta: full
    return LegacyEvidenceProvider(SimpleNamespace(fulltext=fetcher, lookup=SimpleNamespace(
        lookup_with_metadata=Mock(side_effect=OSError))), complete_source=True)


@pytest.mark.parametrize("statement, accepted", [
    ("Published as a conference paper at ICLR 2022", True), ("Preprint", False)])
def test_only_a_confirmed_publication_reaches_the_judges(monkeypatch, statement, accepted):
    # 嚴格規則；預設的 arXiv 首頁核對見 tests/test_arxiv_front_page.py
    monkeypatch.setattr("src.stage_two_evidence.ACCEPT_ARXIV_FRONT_PAGE", False)
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, BODY, "oa_pdf", "https://arxiv.org/pdf/2108.12409",
                          resolved_url="https://arxiv.org/pdf/2108.12409",
                          first_page=f"{statement}\n{TITLE}\nOfir Press\nAbstract")
    case = CitationCase("doc", "p", "ref_a_043", "c", "g", "Claim", "(Press et al., 2022)", entry())
    ref = PreparedReference(TITLE, identity_status="low_score", first_author="Ofir Press", publication_year=2022)
    evidence = provider_for(full).retrieve(case, ref)
    assert evidence.basis == EvidenceBasis.FULL_TEXT
    checkpoint = Mock(simulated=False, complete_source=True)
    runner = StageTwoRunner(checkpoint, Mock(), Mock())
    assert runner._verified_source(evidence, ref) is accepted
    runner._record(SimpleNamespace(case=case, original_claim=""), "jev-tfu", ref, evidence=evidence, status="completed")
    assert (checkpoint.write.call_args.args[-1]["reference"]["identity_state"] == "checked") is accepted


ROUGE = "Chin-Yew Lin. 2004. Rouge: A package for automatic evaluation of summaries. In Text summarization branches out, pages 74–81."


@pytest.mark.parametrize("author, date, accepted", [
    ("Chin-Yew Lin", "2004/7", True), ("Eduard Hovy", "2004/7", False), ("Chin-Yew Lin", "2003/7", False)])
def test_an_anthology_paper_is_checked_on_its_official_page(author, date, accepted):
    title = "ROUGE: A Package for Automatic Evaluation of Summaries"
    html = (f'<!DOCTYPE html><meta name="citation_title" content="{title}"><meta name="citation_author" content="{author}">'
            f'<meta name="citation_publication_date" content="{date}">')
    url = "https://aclanthology.org/W04-1013.pdf"
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, f"{title}\n\nChin-Yew Lin\n\nBody", "oa_pdf", url, resolved_url=url)
    case = CitationCase("doc", "p", "ref_a_032", "c", "g", "Claim", "(Lin, 2004)", ROUGE)
    ref = PreparedReference("Rouge: A package for automatic evaluation of summaries", identity_status="wrong_type",
                            first_author="Chin-Yew Lin", publication_year=2004)
    evidence = provider_for(full, Download(200, "text/html", html.encode(), resolved_url=url)).retrieve(case, ref)
    assert (evidence.identity_status == "linked_to_checked_reference") is accepted


@pytest.mark.parametrize("url, paper", [
    ("http://anthology.aclweb.org/W/W04/W04-1013.pdf", "W04-1013"),
    ("https://www.aclweb.org/anthology/P19-1102/", "P19-1102"),
    ("https://aclanthology.org/2022.acl-long.375.pdf", "2022.acl-long.375"),
    ("https://aclanthology.org/volumes/W04-10/", ""), ("https://aclanthology.org.evil.test/W04-1013.pdf", ""), (None, ""),
])
def test_anthology_urls(url, paper):
    assert acl_anthology_paper(url) == paper


def test_a_closed_label_does_not_hide_an_anthology_paper():
    work = {"locations": [{"is_oa": False, "landing_page_url": "http://anthology.aclweb.org/W/W04/W04-1013.pdf"},
                          {"is_oa": False, "landing_page_url": "https://closed.test/paper"}]}
    assert [location["pdf_url"] for location in _open_locations(work)] == ["https://aclanthology.org/W04-1013.pdf"]


META = ReferenceMetadata(title="Multi-news: A large-scale dataset and model", first_author="Uri Shaham", publication_year=2019)


@pytest.mark.parametrize("markdown, problem", [
    ("Multi-News: a Large-Scale\n\n<!-- block_2 page:1 flow:0 -->\nDataset and Model\n\nUri Shaham", ""),
    ("Multi-News: a Large-Scale Dataset and Model\n\nUri Shahamτ", ""),
    ("Multi-News: a Large-Scale Dataset and Model\n\nUri Shahamian", "來源首頁未能核對作者"),
    ("Another Dataset\n\n<!-- block_2 page:1 flow:0 -->\nand Model\n\nUri Shaham", "來源首頁未能核對完整篇名"),
])
def test_converter_marks_and_affiliation_marks_do_not_hide_the_title_page(markdown, problem):
    assert _document_problem(META, "", FullTextResult(FullTextStatus.GOT_FULL_TEXT, markdown, "oa_pdf")) == problem


def test_a_record_page_with_repeated_citation_exports_is_not_full_text():
    from src.fulltext_sources import _Run
    abstract = "We enhance language models by retrieving from a large corpus of documents. " * 8
    html = (f'<html><head><meta name="citation_pdf_url" content="https://pub.test/paper.pdf"></head><body>'
            f"<h1>A paper</h1><h4>Abstract</h4><p>{abstract}</p>"
            + f"<h4>Cite this Paper</h4><p>@InProceedings abstract = {abstract}</p>" * 3 + "</body></html>")
    run = _Run()
    url = "https://pub.test/paper.html"
    result = FullTextFetcher(cache=None)._convert_html(Download(200, "text/html", html.encode(), resolved_url=url),
                                                       url, run, source="oa_html")
    assert not result.ok and run.publisher_pdfs[url] == "https://pub.test/paper.pdf"


@pytest.mark.parametrize("official, state", [("∞-former: Infinite Memory Transformer", "checked"),
                                            ("Some other paper", "conflict")])
def test_a_garbled_crossref_title_is_settled_by_the_anthology_page(official, state):
    raw = ("Pedro Henrique Martins, Zita Marinho, and André FT Martins. 2022. ∞-former: Infinite memory transformer. "
           "In Proceedings of the 60th Annual Meeting of the Association for Computational Linguistics, pages 5468–5485.")
    item = {"DOI": "10.18653/v1/2022.acl-long.375", "type": "proceedings-article", "score": 141,
            "title": ["∞-former: Infinite Memory Transformer-former: Infinite Memory Transformer"],
            "author": [{"given": "Pedro Henrique", "family": "Martins"}], "issued": {"date-parts": [[2022]]}}
    html = (f'<!DOCTYPE html><meta name="citation_title" content="{official}"><meta name="citation_author" content="Pedro Henrique Martins">'
            '<meta name="citation_publication_date" content="2022/5">')
    http = SimpleNamespace(get=lambda *a, **k: (200, {"message": {"items": [item]}}, ""))
    fetcher = FullTextFetcher(cache=None, downloader=SimpleNamespace(
        get=lambda *a, **k: Download(200, "text/html", html.encode())))
    provider = LegacyEvidenceProvider(SimpleNamespace(fulltext=fetcher, match_references=True,
                                                      lookup=SimpleNamespace(http=http)), complete_source=True)
    ref = provider.prepare(CitationCase("doc", "p", "ref_a_036", "c", "g", "Claim", "(Martins et al., 2022)", raw))
    assert ref.identity_state == state
    if state == "checked":
        assert ref.doi == "10.18653/v1/2022.acl-long.375"
