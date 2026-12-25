from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.fulltext_sources import (ARXIV_API, Download, FullTextFetcher, FullTextResult,
                                  FullTextStatus)
from src.schemas import EvidenceBasis
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, PreparedReference


ID = "2301.12345"
TITLE = "Citations in digital libraries"
URL = "https://arxiv.org/abs/" + ID
CASE = CitationCase("doc", "p", "ref_n_1", "c", "c", "Claim [1].", "[1]",
                    f'[1] A. Author, “{TITLE},” 2023. {URL}', title=TITLE, url=URL)
REF = PreparedReference(TITLE, arxiv_id=ID)
ABSTRACT = "This study examines the structure of citations in digital libraries."
PAGE = f"""<!DOCTYPE html><meta name="citation_arxiv_id" content="{ID}">
<meta name="citation_title" content="{TITLE}">
<meta property="og:url" content="{URL}v2">
<meta name="citation_abstract" content="{ABSTRACT}">"""


def setup_provider(page=PAGE, status=429, destination=URL):
    calls = []

    def get(url, *args, **kwargs):
        calls.append(url)
        if url == ARXIV_API:
            return Download(status=status)
        if "/abs/" in url:
            return Download(200, "text/html", page.encode(), resolved_url=destination)
        return Download(404)

    fetcher = FullTextFetcher(downloader=SimpleNamespace(get=get), cache=None)
    resolver = SimpleNamespace(fulltext=fetcher, lookup=SimpleNamespace())
    return LegacyEvidenceProvider(resolver, complete_source=True), calls


@pytest.mark.parametrize("status", [429, None, 503])
def test_official_record_after_rate_limit_or_cooldown(status):
    provider, calls = setup_provider(status=status)
    ref = provider.prepare(CASE)
    assert ref.identity_state == "checked" and ref.version == ref.arxiv_id == ID + "v2"
    assert provider.prepare(replace(CASE, pair_id="other")).cache_hit
    assert calls == [ARXIV_API, URL]
    evidence = provider.retrieve(CASE, ref, prefer_abstract=True)
    assert evidence.basis == EvidenceBasis.ABSTRACT and evidence.text == ABSTRACT
    assert evidence.identity_status == "linked_to_checked_reference"
    assert evidence.source_version == ref.version


@pytest.mark.parametrize("page", [
    PAGE.replace(TITLE, "Not the cited paper"),
    PAGE.replace(ID, "2301.12346", 1),
    PAGE.replace("v2", ""), PAGE.replace("arxiv.org", "fake.example"),
    PAGE.replace("v2", "v3").replace(ID, ID + "v2", 1),
    "<html>captcha</html>",
])
def test_reject_ambiguous_or_wrong_record(page):
    provider, _ = setup_provider(page)
    assert provider._arxiv_title(REF).identity_state != "checked"


def test_different_explicit_version_and_untrusted_redirect():
    provider, _ = setup_provider(destination=URL + "v1")
    assert provider._arxiv_title(replace(REF, arxiv_id=ID + "v1")).identity_state == "conflict"
    provider, _ = setup_provider(destination=URL.replace("arxiv.org", "fake.example"))
    assert provider._arxiv_title(REF).identity_state != "checked"


def test_atom_conflict_never_replaced_by_abs_page(monkeypatch):
    provider, calls = setup_provider()
    atom = f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>{URL}v2</id><title>Another work</title></entry></feed>'

    def get(url, *args, **kwargs):
        calls.append(url)
        return Download(200, "application/atom+xml", atom.encode())

    monkeypatch.setattr(provider.resolver.fulltext.downloader, "get", get)
    assert provider._arxiv_title(REF).identity_state == "conflict"
    # 只會多查較早的版次；沒有任何一版用過書目的篇名，衝突維持不變。
    assert calls == [ARXIV_API, URL + "v1"]


@pytest.mark.parametrize("cited, status", [(TITLE, "checked"), ("Another study entirely", "conflict")])
def test_a_renamed_paper_is_bound_to_the_edition_with_the_cited_title(monkeypatch, cited, status):
    """2304.13343 第 2 版起改名；書目寫的是第 1 版的篇名，識別碼沒有錯。"""
    provider, _ = setup_provider()
    atom = f'<feed xmlns="http://www.w3.org/2005/Atom"><entry><id>{URL}v3</id><title>Renamed work</title></entry></feed>'

    def get(url, *args, **kwargs):
        if url == ARXIV_API:
            return Download(200, "application/atom+xml", atom.encode())
        page = PAGE.replace("v2", "v1") if url.endswith("v1") else PAGE.replace(TITLE, "Renamed work")
        return Download(200, "text/html", page.encode(), resolved_url=url)

    monkeypatch.setattr(provider.resolver.fulltext.downloader, "get", get)
    ref = provider._arxiv_title(replace(REF, title=cited))
    assert ref.identity_state == status
    assert ref.arxiv_id == (ID + "v1" if status == "checked" else ID)


def test_wrong_html_version_tries_same_version_pdf(monkeypatch):
    provider, _ = setup_provider()
    ref = provider.prepare(CASE)
    fetcher = provider.resolver.fulltext
    html = "https://arxiv.org/html/" + ID + "v2"
    pdf = "https://arxiv.org/pdf/" + ID + "v2"
    monkeypatch.setattr(fetcher.downloader, "get", lambda *a, **kw: Download(200, body=b"html", resolved_url=html))
    monkeypatch.setattr(fetcher, "_convert_html", lambda *a, **kw: FullTextResult(
        FullTextStatus.GOT_FULL_TEXT, f"arXiv:{ID}v1 [cs.DL] 1 Jan 2023", "arxiv_html", html, resolved_url=html))

    def pdf_result(url, run, source):
        assert url == pdf
        return FullTextResult(FullTextStatus.GOT_FULL_TEXT, "PDF body", source, url, resolved_url=url)

    monkeypatch.setattr(fetcher, "_from_pdf_url", pdf_result)
    result = provider.retrieve(CASE, ref)
    assert result.source == "arxiv_pdf" and result.text == "PDF body"


def test_unverified_final_url_falls_back_to_verified_abstract(monkeypatch):
    provider, _ = setup_provider()
    ref = provider.prepare(CASE)
    monkeypatch.setattr(provider.resolver.fulltext, "fetch", lambda meta: FullTextResult(
        FullTextStatus.GOT_FULL_TEXT, "wrong", "arxiv_pdf", URL, resolved_url=URL + "v1"))
    assert provider.retrieve(CASE, ref).text == ABSTRACT
