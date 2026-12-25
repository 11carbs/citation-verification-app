"""Regression cases for APA titles, source identity and unsafe landing pages."""
from dataclasses import replace

import pytest

from src.fulltext_sources import Download, FullTextFetcher, FullTextResult, FullTextStatus, _Run
from src.reference_lookup import crossref_title
from src.reference_metadata import extract_reference_metadata
from src.reference_title import extract_reference_title
from src.stage_two_evidence import _document_problem, _record_conflict


@pytest.mark.parametrize("title", [
    "A surprising result? Testing the effect",
    "A study: II. Measuring outcomes",
    "What is the effect?",
    "One result. Another question: Why this matters",
])
def test_two_parsers_agree_on_apa_periodical(title):
    raw = f"Smith, J., & Jones, K. (2020a). {title}. Journal of Tests, 12(3), 15–17. doi:10.1234/abcd"
    raw = raw.replace("?. ", "? ").replace("Measuring ", "Measuring\n")
    assert extract_reference_title(raw, ref_id="ref_a_001") == title
    meta = extract_reference_metadata(raw)
    assert (meta.title, meta.first_author, meta.publication_year, meta.venue, meta.doi) == (
        title, "Smith", 2020, "Journal of Tests", "10.1234/abcd")


def test_doi_does_not_override_edition_or_author():
    meta = extract_reference_metadata("Kim, J. (2018). Research findings. Journal of Tests, 1, 1–9.")
    data = {"type": "journal-article", "issued": {"date-parts": [[2018]]},
            "author": [{"family": "Kim", "given": "John"}], "container-title": ["Journal of Tests"]}
    assert not _record_conflict(meta, data)
    for change in [{"type": "book"}, {"type": "posted-content"}, {"type": "dissertation"},
                   {"issued": {"date-parts": [[2016]]}}, {"author": [{"family": "Li"}]},
                   {"container-title": ["Another Series"]}]:
        assert _record_conflict(meta, {**data, **change})
    assert crossref_title({"title": ["Question?"], "subtitle": ["Answer"]}) == "Question?: Answer"
    assert crossref_title({"title": ["Question: Answer"], "subtitle": ["Answer"]}) == "Question: Answer"


@pytest.mark.parametrize("notice", ["Making sure you're not a bot!", "Verify you are human",
                                   "Access denied", "Download failed", "Sign in to continue",
                                   "1 file | 234 KB", "Bibliographic information"])
def test_long_non_paper_pages_and_explicit_pdf(notice):
    run = _Run()
    url = "https://example.org/article"
    html = ('<meta name="citation_pdf_url" content="/official.pdf">'
            f"<h1>{notice}</h1><p>" + "Download | Export | " * 250 + "</p>")
    result = FullTextFetcher(cache=None)._convert_html(
        Download(status=200, body=html.encode(), content_type="text/html"), url, run, source="oa_html")
    assert not result.ok
    assert run.publisher_pdfs[url] == "https://example.org/official.pdf"


def test_front_matter_rejects_thesis_doi_and_wrong_work():
    meta = extract_reference_metadata("Lee, J. (2020). Research findings. Journal of Tests, 1, 1–9. doi:10.1234/abcd")
    paper = FullTextResult(FullTextStatus.GOT_FULL_TEXT, "Research findings\nJ. Lee1\n", "oa_pdf")
    assert not _document_problem(meta, "Journal of Tests", paper)
    for text in ["A thesis submitted to the university\n" + paper.markdown,
                 "Requirements for the degree of Master of Arts\n" + paper.markdown,
                 "DOI: 10.1234/other\n" + paper.markdown, "Another study\nJ. Lee",
                 "Research findings\nJohn Doe", "Accepted manuscript\n" + paper.markdown]:
        assert _document_problem(meta, "Journal of Tests", replace(paper, markdown=text))


def test_only_publication_locations_are_downloaded(monkeypatch):
    fetcher = FullTextFetcher(cache=None)
    locations = [{"pdf_url": "https://example.org/" + version, "version": version}
                 for version in ["submittedVersion", "acceptedVersion", "publishedVersion"]]
    monkeypatch.setattr(fetcher, "_openalex_locations", lambda *_: locations)
    seen = []

    def download(url, run):
        seen.append(url)
        return FullTextResult(FullTextStatus.GOT_FULL_TEXT, "paper", "oa_pdf")

    monkeypatch.setattr(fetcher, "_from_pdf_url", download)
    fetcher.fetch(extract_reference_metadata("Smith, J. (2020). Test study. Journal, 1, 1–2. doi:10.1234/abcd"))
    assert seen == ["https://example.org/publishedVersion"]


def test_long_byline_question_and_no_pages():
    raw = "Lin, K., " + "Lee, J., " * 32 + "& Wu, S. (2024). Why? An example. First Journal, 29(1). https://doi.org/10.1234/x"
    meta = extract_reference_metadata(raw)
    assert (meta.title, meta.first_author, meta.venue) == ("Why? An example", "Lin", "First Journal")


def test_omitted_subtitle_requires_volume_and_pages():
    from src.stage_two_evidence import _omitted_subtitle
    raw = "Kim, J. (2018). Research findings. Journal of Tests, 1(2), 1–9."
    meta = extract_reference_metadata(raw)
    data = {"title": ["Research findings"], "subtitle": ["The replication"],
            "issued": {"date-parts": [[2018]]}, "volume": "1", "page": "1-9",
            "author": [{"family": "Kim"}], "container-title": ["Journal of Tests"]}
    assert _omitted_subtitle(raw, meta, data)
    assert not _omitted_subtitle(raw, meta, {**data, "page": "10-20"})


def test_toc_is_not_body_and_metadata_must_match():
    meta = extract_reference_metadata("Lee, J. (2020). Test study. Journal, 1, 1–2. doi:10.1234/abcd")
    html = ('<meta name="citation_pdf_url" content="/file.pdf"><meta name="citation_doi" content="10.1234/abcd">'
            '<h2>Table of Content</h2><ul><li>Introduction</li><li>References</li></ul>'
            '<h2>Abstract</h2><p>' + 'A legitimate study. ' * 100 + '</p><h2>Keywords</h2><p>Other material</p>')
    run = _Run(expected=meta)
    url = "https://example.org/paper"
    fetcher = FullTextFetcher(cache=None)
    page = Download(status=200, body=html.encode(), content_type="text/html")
    result = fetcher._convert_html(page, url, run, source="oa_html")
    assert result.status is FullTextStatus.ABSTRACT_PAGE_ONLY
    assert result.markdown.count("legitimate") == 100 and "Keywords" not in result.markdown
    assert run.publisher_pdfs[url].endswith("/file.pdf")
    wrong = _Run(expected=replace(meta, doi="10.1234/other"))
    assert fetcher._convert_html(page, url, wrong, source="oa_html").status is FullTextStatus.TOO_SHORT
    assert not wrong.publisher_pdfs


def test_catalogue_with_long_description_and_citation_only_abstract():
    from src.abstract_sources import abstract_problem
    assert abstract_problem("(1995). A study. Journal: Vol. 12, No. 3, pp. 1-2.")
    html = "<h1>Institutional repository</h1><p>" + "Record contents. " * 200 + "</p>"
    result = FullTextFetcher(cache=None)._convert_html(
        Download(status=200, body=html.encode(), content_type="text/html"),
        "https://example.org/record/123", _Run(), source="oa_html")
    assert not result.ok
