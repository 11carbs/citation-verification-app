"""書目印的 DOI 不存在：改用篇名查，篇名、第一作者、年份要核對通過才採用。

守住的重點是「寧可標無法查核，也不要配到別篇」。
"""
import json
from dataclasses import asdict, replace
from types import SimpleNamespace

import pytest

from src.reference_lookup import CROSSREF_BASE
from src.result_table import _reference_link
from src.schemas import EvidenceBasis
from src.stage_two_evidence import DOI_HANDLES, LegacyEvidenceProvider
from src.stage_two_inputs import SNAPSHOT_VERSION, CitationCase, EvidenceSnapshot, read_inputs, snapshot_binding

BAD, GOOD = "10.1109/tsc.2024.9999999", "10.1109/tsc.2024.3356595"
TITLE = "A Privacy-Preserving and Redactable Healthcare Blockchain System"
RAW = ('[21] S. Xu et al., "{title}," IEEE Transactions on Services Computing, vol. 17, no. 2, '
       'pp. 364–377, 2024, doi: 10.1109/TSC.2024.9999999.')

SELECTABLE = {"DOI", "title", "subtitle", "author", "issued", "published-print", "published-online", "type", "volume",
              "page", "container-title", "short-container-title", "publisher", "score"}


def record(**changes):
    item = {"DOI": GOOD, "title": [TITLE], "type": "journal-article", "volume": "17", "page": "364-377", "score": 80.0,
            "author": [{"given": "Shengmin", "family": "Xu"}, {"given": "Jianting", "family": "Ning"}],
            "issued": {"date-parts": [[2024, 3]]}, "container-title": ["IEEE Transactions on Services Computing"]}
    return {**item, **changes}


class Http:
    """Crossref 查無那個 DOI；doi.org 與篇名查詢的回應由測試決定。"""

    def __init__(self, items, handle=404, search=200):
        self.items, self.handle, self.search, self.calls = items, handle, search, []

    def get(self, url, params=None, headers=None):
        self.calls.append(url)
        # Crossref answers 400 to the whole request when one field cannot be selected.
        if not set((params or {}).get("select", "DOI").split(",")) <= SELECTABLE:
            return 400, None, ""
        if url.startswith(DOI_HANDLES):
            return self.handle, {"responseCode": 100}, ""
        if url == CROSSREF_BASE:
            return self.search, {"message": {"items": self.items}} if self.search == 200 else None, ""
        return 404, None, ""


def prepare(*items, raw=None, title=TITLE, complete=True, match=True, **http):
    client = Http(list(items), **http)
    resolver = SimpleNamespace(lookup=SimpleNamespace(http=client), match_references=match,
                               fulltext=SimpleNamespace(downloader=None))
    case = CitationCase("doc", "p", "ref_21", "claim", "g", "Some claim.", "[21]", raw or RAW.format(title=title))
    return LegacyEvidenceProvider(resolver, complete_source=complete).prepare(case), client


def test_a_misprinted_doi_is_replaced_and_disclosed():
    found, _ = prepare(record())
    assert (found.doi, found.title, found.identity_state) == (GOOD, TITLE, "checked")
    assert BAD in found.note and GOOD in found.note


@pytest.mark.parametrize("changes", [
    {"title": ["A Survey of Redactable Healthcare Blockchain Systems"]},
    {"author": [{"given": "Shengmin", "family": "Li"}], "volume": None, "page": None},
    {"author": [{"given": "Jianting", "family": "Ning"}, {"given": "Shengmin", "family": "Xu"}]},
    {"author": []},
    {"issued": {"date-parts": [[2021]]}},
    {"issued": {}},
    {"volume": "18"},
    {"page": "1-14"},
    {"type": "peer-review"},
    {"type": "posted-content", "volume": None, "page": None},
])
def test_other_works_are_refused(changes):
    found, _ = prepare(record(**changes))
    assert (found.doi, found.identity_state) == (BAD, "check_failed")
    assert "沒有篇名、第一作者、年份及出處都相符的紀錄" in found.note


def test_a_misprinted_title_or_initial_needs_volume_and_pages():
    nearly = "A Privacy-Preserving and Redactable Healthcare Blockchain Systems"
    wrong_initial = RAW.format(title=TITLE).replace("S. Xu", "J. Xu")
    assert prepare(record(), title=nearly)[0].doi == GOOD
    assert prepare(record(), raw=wrong_initial)[0].doi == GOOD
    unknown = record(volume=None, page=None)
    assert prepare(unknown, title=nearly)[0].doi == BAD
    assert prepare(unknown, raw=wrong_initial)[0].doi == BAD
    assert prepare(unknown)[0].doi == GOOD


def test_parts_of_a_series_are_different_works():
    assert prepare(record(title=[TITLE + " II"]), title=TITLE + " I")[0].doi == BAD
    assert prepare(record(title=[TITLE + " 2"]))[0].doi == BAD


def test_a_cited_edition_cannot_be_confirmed_by_title():
    book = record(type="book", volume=None, page=None, publisher="Springer", **{"container-title": []})
    raw = f'S. Xu, "{TITLE}," 2nd ed., Springer, 2024, doi: 10.1109/TSC.2024.9999999.'
    assert prepare(book, raw=raw)[0].doi == BAD
    assert prepare(book, raw=raw.replace(" 2nd ed.,", ""))[0].doi == GOOD


def test_two_matching_records_are_not_guessed():
    plain = record(volume=None, page=None)
    found, _ = prepare(plain, {**plain, "DOI": "10.1/other"})
    assert found.doi == BAD and "多筆相符" in found.note
    # Volume and pages settle it.
    assert prepare(record(), {**plain, "DOI": "10.1/other"})[0].doi == GOOD


@pytest.mark.parametrize("handle", [200, 429, 500, None])
def test_a_doi_registered_elsewhere_or_unknown_is_kept(handle):
    found, client = prepare(record(), handle=handle)
    assert found.doi == BAD and CROSSREF_BASE not in client.calls


def test_a_failed_title_search_is_not_reported_as_no_match():
    found, _ = prepare(record(), search=429)
    assert found.doi == BAD and "篇名查詢失敗（HTTP 429）" in found.note


def test_the_dead_doi_link_is_not_fetched_but_other_links_are_kept():
    base = RAW.format(title=TITLE).replace("doi: 10.1109/TSC.2024.9999999.", "")
    assert prepare(record(), raw=base + "https://doi.org/10.1109/TSC.2024.9999999")[0].url == ""
    kept = prepare(record(), raw=base + "doi: 10.1109/TSC.2024.9999999. https://example.org/paper.pdf")[0]
    assert (kept.doi, kept.url) == (GOOD, "https://example.org/paper.pdf")


@pytest.mark.parametrize("printed, family, accepted", [
    ("Xu, S.", "Xu", True), ("Xu, W.", "Xu", False), ("Xu, Ning, and Li", "Xu", True)])
def test_surname_first_entries_check_the_initial(printed, family, accepted):
    raw = f"{printed} (2024). {TITLE}. IEEE Transactions on Services Computing. https://doi.org/10.1109/TSC.2024.9999999"
    assert (prepare(record(), raw=raw)[0].doi == GOOD) is accepted


def test_switches_restore_the_previous_behaviour(monkeypatch):
    for options in ({"complete": False}, {"match": False}):
        found, client = prepare(record(), **options)
        assert found.doi == BAD and len(client.calls) == 1
    monkeypatch.setattr("src.stage_two_evidence.SEARCH_TITLE_WHEN_DOI_UNREGISTERED", False)
    found, client = prepare(record())
    assert found.doi == BAD and len(client.calls) == 1


def cite(published, title=TITLE, author="S. Xu"):
    return f'{author}, "{title}," {published}, 2024, doi: 10.1109/TSC.2024.9999999.'


JOURNAL = "IEEE Transactions on Services Computing"


@pytest.mark.parametrize("published, changes", [
    # The same title as a conference paper and as a journal article.
    (JOURNAL + ", vol. 17, no. 2, pp. 364-377", {"type": "proceedings-article", "volume": None, "page": None, "container-title": ["Proc ICC"]}),
    ("in 2024 IEEE International Conference on Communications (ICC), Denver", {"page": "104233"}),
    (JOURNAL, {"type": "proceedings-article", "volume": None, "page": "1-6", "container-title": ["ICC"]}),
    # Volume and pages printed without "vol." or "pp.".
    (JOURNAL + ", 17(2), 364-377", {"volume": "18", "page": "1-14"}),
    (JOURNAL + ", 17 (2), pp 364-377", {"page": "1-14"}),
    # Records that are not the cited publication.
    (JOURNAL, {"type": "dataset"}),
    ("Springer", {"type": "book-chapter", "volume": None, "page": "1-20", "container-title": ["Other Handbook"]}),
    (JOURNAL, {"subtitle": ["A Second Study on Mobile Users"], "volume": None, "page": None}),
    (JOURNAL, {"type": "dissertation"}),
])
def test_other_publications_with_the_same_title_are_refused(published, changes):
    assert prepare(record(**changes), raw=cite(published))[0].doi == BAD


@pytest.mark.parametrize("published", [
    JOURNAL, JOURNAL + ", vol. 17, no. 2, pp. 364-77", JOURNAL + ", 17(2), 364-377", JOURNAL + " 17(2):364–377"])
def test_the_cited_publication_is_found_in_common_styles(published):
    assert prepare(record(), raw=cite(published))[0].doi == GOOD


@pytest.mark.parametrize("cited, indexed", [
    ("Programming Secure Systems in C++", "Programming Secure Systems in C#"),
    ("Path Planning with Improved A*", "Path Planning with Improved A"),
    ("ガラス製造技術の歴史的研究と応用と展望", "カラス製造技術の歴史的研究と応用と展望")])
def test_symbols_and_marks_that_change_the_title(cited, indexed):
    assert prepare(record(title=[indexed]), raw=cite(JOURNAL, cited))[0].doi == BAD
    assert prepare(record(title=[cited]), raw=cite(JOURNAL, cited))[0].doi == GOOD


@pytest.mark.parametrize("initial, accepted", [("J.", True), ("W.", False)])
def test_compound_surnames_check_the_initial(initial, accepted):
    raw = f"van der Berg, {initial} (2024). {TITLE}. {JOURNAL}. https://doi.org/10.1109/TSC.2024.9999999"
    berg = record(author=[{"given": "Jan", "family": "van der Berg"}], volume=None, page=None)
    assert (prepare(berg, raw=raw)[0].doi == GOOD) is accepted


def test_conference_text_and_short_titles_are_refused():
    raw = cite("Proceedings of the Services Computing Conference, " + JOURNAL)
    assert prepare(record(), raw=raw)[0].doi == BAD
    assert prepare(record(title=["Blockchain"]), raw=cite(JOURNAL, "Blockchain"))[0].doi == BAD


@pytest.mark.parametrize("broken", [None, 5, {"DOI": "10.1/x", "title": [TITLE], "author": 5},
                                    record(DOI="10.1/x", issued="2024"), record(DOI="10.1/x", title=None)])
def test_a_malformed_record_does_not_hide_the_right_one(broken):
    assert prepare(broken, record())[0].doi == GOOD


def test_publisher_links_with_the_dead_doi_are_dropped():
    raw = cite(JOURNAL)[:-1] + ". https://dl.acm.org/doi/10.1109/TSC.2024.9999999"
    assert prepare(record(), raw=raw)[0].url == ""


def test_exported_evidence_can_be_read_back(tmp_path):
    found, _ = prepare(record())
    case = CitationCase("doc", "p", "ref_21", "claim", "g", "Some claim.", "[21]", RAW.format(title=TITLE),
                        url="https://doi.org/10.1109/TSC.2024.9999999")
    evidence = EvidenceSnapshot(EvidenceBasis.ABSTRACT, "Abstract text.", "Crossref", "https://example.org",
                                identity_status="linked_to_checked_reference",
                                source_identity=found.source_identity, source_version=found.version)

    def load(reference):
        path = tmp_path / "evidence.json"
        path.write_text(json.dumps({"schema_version": SNAPSHOT_VERSION, "cases": [{
            "case": asdict(case), "reference": asdict(reference), "evidence": asdict(evidence),
            "binding": snapshot_binding(case, reference, evidence)}]}), encoding="utf-8")
        return read_inputs([path])[0].reference

    assert load(found).doi == GOOD
    for unrelated in ("", "10.1/unrelated"):
        with pytest.raises(ValueError, match="DOI"):
            load(replace(found, unregistered_doi=unrelated))
    # The results table must not link to the DOI that does not exist.
    assert _reference_link(asdict(case), asdict(found)) == "https://doi.org/" + GOOD
