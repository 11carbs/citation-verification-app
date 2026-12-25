"""Regressions for whole-paper extraction, identity checks, retries, supplements and CSV export."""
import csv
from dataclasses import replace
from io import StringIO
import json
from types import SimpleNamespace

import pytest

import scripts.stage_two as stage_two
from src.document_conversion import convert_pasted_paper
from src.fulltext_sources import FullTextFetcher, FullTextResult, FullTextStatus, ManualUpload
from src.handoff_bundle import build_handoff_bundle
from src.reference_lookup import _Lookup
from src.reference_metadata import extract_reference_metadata
from src.result_table import CSV_CELL_CHARS, rows_to_csv_bytes
from src.schemas import EvidenceBasis
from src.source_evidence import EvidenceResolver
from src.stage_two_evidence import LegacyEvidenceProvider, _record_conflict
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, PreparedReference
from src.stage_two_models import WEB_GPT, WEB_JEV
from src.stage_two_web import UploadEvidenceProvider, _front_matter_match, checked_replay, run_web_review
from src.whole_paper import extract_whole_paper

BOTH = (WEB_JEV, WEB_GPT)
BODY = """# Introduction

Smith and Jones (2019) argue that citation errors are common in the literature.

Many tools exist to check citations (Brown, 2020).

# References

Brown, A. (2020). Tools for citations. Journal of Tools, 12(3), 1-20.

Smith, B., & Jones, C. (2019). Citation errors. Journal of Errors, 1(2), 3-9.
"""


def bundle(text=BODY):
    paper = convert_pasted_paper(text)
    return json.loads(build_handoff_bundle(paper, extract_whole_paper(paper)).to_json_bytes())


# 1. 目錄裡的 References

@pytest.mark.parametrize("contents", [
    "", "# Contents\n\nIntroduction\n\nReferences\n\nAppendix\n\n", "# 目錄\n\n緒論\n\n參考文獻\n\n附錄\n\n"])
def test_contents_heading_does_not_hide_the_paper(contents):
    outcome = extract_whole_paper(convert_pasted_paper(contents + BODY))
    assert len(outcome.references) == 2
    assert [p.match_status for p in outcome.pairs] == ["matched", "matched"]


def test_table_column_named_references_is_not_a_bibliography():
    table = """# Results

Physics

references

In addition, the variety of styles supports Smith and Jones (2019) arguments about editions.

As Brown (2020, p. 21) claimed, publishers could pay greater attention to shared styles.

"""
    outcome = extract_whole_paper(convert_pasted_paper(table + BODY))
    assert [ref.authors[0] for ref in outcome.references] == ["Brown", "Smith"]
    assert {p.match_status for p in outcome.pairs} == {"matched"}


@pytest.mark.parametrize("entries", [
    "Brown, A. (2020) Tools for citations. Journal of Tools, 12(3), 1-20.\n\nSmith, B. and Jones, C. (2019) Citation errors. Journal of Errors, 1(2), 3-9.",
    "[1] A. Brown, \"Tools for citations,\" Journal of Tools, 2020.\n\n[2] B. Smith, \"Citation errors,\" Journal of Errors, 2019.",
    "Alice Brown. 2020. Tools for citations. In Proceedings of Tools.\n\nBob Smith and Carl Jones. 2019. Citation errors. In Proceedings of Errors.",
])
def test_reference_styles_are_recognized_when_there_are_two_lists(entries):
    text = "# Introduction\n\nWork exists.\n\n# References\n\n" + entries
    outcome = extract_whole_paper(convert_pasted_paper(text + "\n\n# Appendix paper\n\nMore work.\n\n# References\n\n" + entries.split("\n\n")[0]))
    assert len(outcome.references) == 2


def test_first_of_two_real_bibliographies_is_still_used():
    second = "\n# Appendix paper\n\nOther work (Reed, 2001).\n\n# References\n\nReed, A. (2001). Other study. Journal of Others, 1(2), 3-9.\n"
    outcome = extract_whole_paper(convert_pasted_paper(BODY + second))
    assert {ref.authors[0] for ref in outcome.references} == {"Brown", "Smith"}
    assert any(issue.code == "MULTIPLE_BIBLIOGRAPHIES" for issue in outcome.issues)


def test_first_bibliography_without_titles_is_not_replaced_by_a_supplement():
    text = """# Introduction

Known results [1]. Later results [2].

# References

[1] A. Smith and B. Jones, Phys. Rev. Lett. 12, 345 (2019).

[2] C. Brown, Nature 45, 678 (2020).

# Supplementary

More results [1].

# References

[1] D. Reed, "Another study," Journal of Others, 2001.

[2] E. Lane, "One more study," Journal of Others, 2002.
"""
    outcome = extract_whole_paper(convert_pasted_paper(text))
    assert len(outcome.pairs) == 2
    assert ["Smith" in p.reference.raw_text or "Brown" in p.reference.raw_text for p in outcome.pairs] == [True, True]


# 5、6. 書目核對

@pytest.mark.parametrize("cited,family,cited_venue,venue,problem", [
    ("Garcia Marquez", "García Márquez", "Politics", "Politics", ""),
    ("Muller", "Müller", "Politics", "Politics", ""),
    ("Mueller", "Müller", "Politics", "Politics", ""),
    ("Smith", "Smith", "Politics & Society", "Politics and Society", ""),
    ("Miller", "Müller", "Politics", "Politics", "第一作者不符"),
    ("Smith", "Smith", "Politics & Society", "Journal of Finance", "出版來源不符"),
])
def test_spelling_variants_are_not_conflicts(cited, family, cited_venue, venue, problem):
    meta = extract_reference_metadata(
        f"{cited}, A. (2019). On power here. {cited_venue}, 26(4), 417-430. https://doi.org/10.1017/x")
    record = {"type": "journal-article", "author": [{"family": family}], "container-title": [venue],
              "issued": {"date-parts": [[2019]]}}
    assert _record_conflict(meta, record) == problem


def prepare(raw, record):
    http = SimpleNamespace(attempts=[], get=lambda url, params=None, **kw: (
        (200, {"message": {"items": [record]} if params else record}, "")))
    resolver = SimpleNamespace(lookup=SimpleNamespace(http=http), match_references=True,
                               fulltext=SimpleNamespace(downloader=SimpleNamespace(attempts=[])))
    return LegacyEvidenceProvider(resolver).prepare(
        CitationCase("d", "p", "ref_1", "c", "c", "Claim [1].", "[1]", raw))


BOOK = {"DOI": "10.1000/abc", "type": "book", "score": 120, "author": [{"family": "Zuboff", "given": "S."}],
        "issued": {"date-parts": [[2019]]}, "title": ["The age of surveillance capitalism"],
        "subtitle": ["The fight for a human future at the new frontier of power"]}


@pytest.mark.parametrize("doi", [" https://doi.org/10.1000/abc", ""])
def test_omitted_subtitle_of_a_book_is_accepted(doi):
    ref = prepare("Zuboff, S. (2019). The age of surveillance capitalism. PublicAffairs." + doi, BOOK)
    assert ref.identity_state == "checked"
    assert ref.title.endswith("new frontier of power")


def test_same_main_title_by_another_author_is_still_a_conflict():
    ref = prepare("Lee, S. (2019). The age of surveillance capitalism. PublicAffairs. https://doi.org/10.1000/abc", BOOK)
    assert ref.identity_state == "conflict"


def test_journal_article_without_a_doi_needs_more_than_the_main_title():
    ref = prepare("Smith, A. (2019). Social capital and health. Journal of Politics, 26(4), 417-430.", {
        "DOI": "10.1000/other", "type": "journal-article", "score": 120, "author": [{"family": "Smith", "given": "A."}],
        "issued": {"date-parts": [[2019]]}, "title": ["Social capital and health"],
        "subtitle": ["Evidence from rural China using panel data"], "container-title": ["Asian Economics Letters"]})
    assert ref.identity_state == "conflict"


# 7. 摘要結尾

ABSTRACT = "This study examines how citation errors spread and what authors can do about it. " * 3


@pytest.mark.parametrize("tail,usable", [
    ("(PsycINFO Database Record (c) 2012 APA, all rights reserved)", True),
    ("Copyright 2015 Elsevier Ltd", True), ("© 2019 The Authors", True),
    ("Keywords: citation, accuracy", True), ("JEL: G21, O33", True), ("", True),
    ("The final experiment then compared", False),
    ("The final experiment then compared Keywords: citation, accuracy", False),
    ("The final experiment compared copyright 2015 notices with", False),
    ("We then study how copyright law shapes reuse. The results are clear.", True),
    ("We use (a) one, (b) two, and (c) data from 2019 onwards. Results are clear.", True),
    ("We searched the key words: citation and error. Results are clear.", True),
    ("We study copyright law in depth. Keywords: law, reuse", True),
    ("Copyright law has changed since then and the second experiment", False),
])
def test_notice_after_a_complete_abstract_is_not_clipping(tail, usable):
    run = SimpleNamespace(notes=[], found_without_abstract=False, had_error=False)
    assert _Lookup._usable_abstract(run, ABSTRACT + tail, "OpenAlex") is usable


# 2. 重新查核

def offline_abstract(self, case, reference, **kw):
    return EvidenceSnapshot(EvidenceBasis.ABSTRACT, "Complete abstract of the cited work.",
                            source_identity=reference.source_identity, source_version=reference.version)


@pytest.fixture
def service(monkeypatch):
    monkeypatch.setattr(stage_two.OfflineProvider, "retrieve", offline_abstract)
    state = SimpleNamespace(down=True, calls=0)
    real = stage_two.simulated_transport

    def wire(url, body):
        state.calls += 1
        answer = real(url, body)
        return replace(answer, error="OpenRouter HTTP 503", payload={}) if state.down else answer

    monkeypatch.setattr(stage_two, "simulated_transport", wire)
    return state


def statuses(result):
    return {(row["case"]["ref_id"], row["variant"]): row["status"] for row in result["results"]}


def test_retry_runs_failed_models_but_not_completed_ones(tmp_path, service):
    data = bundle()
    first, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    assert "completed" not in statuses(first).values()
    service.down = False
    second, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    assert set(statuses(second).values()) == {"completed"}
    before = service.calls
    run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    assert service.calls == before


@pytest.mark.parametrize("evidence,again", [
    (dict(fulltext_status="no_open_access", abstract_status="lookup_failed"), True),
    (dict(fulltext_status="fetch_failed", abstract_status="no_abstract"), True),
    (dict(fulltext_status="no_open_access", abstract_status="no_abstract"), False),
])
def test_retry_looks_up_sources_again_only_after_a_temporary_failure(tmp_path, monkeypatch, evidence, again):
    seen = []

    def retrieve(self, case, reference, **kw):
        seen.append(case.pair_id)
        if len(seen) <= 2:
            return EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, **evidence)
        return offline_abstract(self, case, reference)

    monkeypatch.setattr(stage_two.OfflineProvider, "retrieve", retrieve)
    data = bundle()
    first, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    assert set(statuses(first).values()) == {"unverifiable"}
    run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True)
    assert len(seen) == 2
    second, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    assert len(seen) == (4 if again else 2)
    assert set(statuses(second).values()) == ({"completed"} if again else {"unverifiable"})


def test_retry_keeps_the_source_that_a_completed_method_used(tmp_path, monkeypatch, service):
    service.down = False
    real, prepared, broken = stage_two.simulated_transport, [], [True]

    def wire(url, body):
        answer = real(url, body)
        return replace(answer, error="OpenRouter HTTP 503", payload={}) if broken[0] and "questions" not in body else answer

    def prepare_reference(self, case):
        prepared.append(case.pair_id)
        return PreparedReference(case.title if broken[0] else case.title + ": official", identity_status="lookup_failed")

    monkeypatch.setattr(stage_two, "simulated_transport", wire)
    monkeypatch.setattr(stage_two.OfflineProvider, "prepare", prepare_reference)
    data = bundle()
    run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    broken[0] = False
    result, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True)
    assert set(statuses(result).values()) == {"completed"} and len(prepared) == 2
    assert checked_replay(json.dumps(result).encode(), data)["results"]


# 3. 逐篇補件

def test_later_supplement_keeps_the_earlier_result(tmp_path, service):
    service.down = False
    data = bundle()
    brown, smith = (next(p["reference"]["ref_id"] for p in data["ready_pairs"]
                         if p["reference"]["authors"][0] == name) for name in ("Brown", "Smith"))
    one, two = ManualUpload("one.txt", b"one"), ManualUpload("two.txt", b"two")

    def run(upload):
        before = service.calls
        result, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, upload=upload)
        reused = {row["case"]["ref_id"] for row in result["results"]
                  if row["model_result"]["api"].get("reused")}
        return reused, service.calls - before

    _, full = run(None)
    assert run({brown: one}) == ({smith}, full // 2)
    assert run({brown: one, smith: two}) == ({brown}, full // 2)
    assert run({brown: two, smith: two}) == ({smith}, full // 2)


# 4. 補件身分核對

KATZ = PreparedReference("Uses and gratifications research", doi="10.1086/268109", first_author="Katz",
                         publication_year=1973)


@pytest.mark.parametrize("reference,page,expected", [
    (KATZ, "Uses and gratifications research\nElihu Katz\nAbstract\nbody", "title_author"),
    (KATZ, "Uses and gratifications research\nElihu Katz\n10.1086/268109\nAbstract", "identifier"),
    (KATZ, "Uses and gratifications research\nElihu Katz\n10.1086/other\nAbstract", ""),
    (KATZ, "Uses and gratifications research\nJane Doe\nAbstract\nWe follow Katz", ""),
    (KATZ, "Another study\nElihu Katz\nAbstract", ""),
    (replace(KATZ, doi=""), "Uses and gratifications research\nElihu Katz\nAbstract", "title_author"),
    (replace(KATZ, doi="", first_author=""), "Uses and gratifications research\nElihu Katz", ""),
    (replace(KATZ, first_author="Muller"), "Uses and gratifications research\nE. Müller\nAbstract", "title_author"),
    (PreparedReference("引用查核之研究", first_author="王小明"), "引用查核之研究\n作者：王小明\n摘要", "title_author"),
    (PreparedReference("A new model", arxiv_id="2401.00001"), "A new model\narXiv:2401.99999\nAbstract", ""),
    (KATZ, "Uses and gratifications research\nElihu Katz\narXiv:2401.99999v1\nAbstract", ""),
    (PreparedReference("A new model", arxiv_id="2401.00001", first_author="Doe"),
     "A new model\nJane Doe\n10.1000/journal\nAbstract", ""),
    (KATZ, "Uses and gratifications research\nJane Doe\n1. Introduction\nKatz argued", ""),
    (KATZ, "Uses and gratifications research\nJane Doe\nSummary\nKatz argued", ""),
    (replace(KATZ, first_author="Jane Doe"), "Uses and gratifications research\nJane Smith\nAbstract", ""),
    (replace(KATZ, first_author="World Health Organization"),
     "Uses and gratifications research\nMinistry of Health\nAbstract", ""),
    (replace(KATZ, first_author="World Health Organization"),
     "Uses and gratifications research\nWorld Health Organization\nAbstract", "title_author"),
])
def test_front_matter_without_a_printed_identifier(reference, page, expected):
    assert _front_matter_match(page, reference) == expected


def test_supplement_for_an_unindexed_reference_is_judged(tmp_path, monkeypatch, service):
    service.down = False
    data = bundle()
    target = next(p["reference"] for p in data["ready_pairs"] if p["reference"]["authors"][0] == "Brown")
    file = ManualUpload("brown.md", ("# Tools for citations\n\nAlice Brown\n\n## Methods\n\n"
                                     + "Tools were compared across several settings. " * 40).encode())
    fetcher = FullTextFetcher(cache=None)
    fetcher.fetch = lambda meta: FullTextResult(FullTextStatus.NO_OPEN_ACCESS)
    resolver = EvidenceResolver(fetcher, SimpleNamespace())
    monkeypatch.setattr("src.stage_two_web.EvidenceResolver.from_keys", lambda **kw: resolver)
    monkeypatch.setattr(UploadEvidenceProvider, "prepare", lambda self, case: PreparedReference(
        case.title, first_author=case.authors[0], publication_year=int(case.year), identity_status="no_candidate"))
    monkeypatch.setattr("src.stage_two_web.OpenRouterTransport", lambda *a, **k: stage_two.simulated_transport)
    result, _ = run_web_review(data, BOTH, 5, tmp_path, {}, simulated=False, upload={target["ref_id"]: file})
    rows = {(r["case"]["ref_id"], r["variant"]): r for r in result["results"]}
    for variant in BOTH:
        row = rows[target["ref_id"], variant]
        assert row["status"] == "completed" and "以篇名與第一作者核對" in row["evidence"]["note"]
        assert row["reference"]["identity_status"] == "verified"
    assert {r["status"] for key, r in rows.items() if key[0] != target["ref_id"]} == {"unverifiable"}


# 8. CSV

def test_long_sources_fit_in_a_spreadsheet_cell():
    text = "全文內容。" * 30_000
    state = {"claim": "Claim [1].", "evidence": text, "reference_number": 1}
    row = {"判斷結果": "支持", "引用句": "Claim [1].", "來源文字": text,
           "實際輸入": json.dumps(state, ensure_ascii=False), "來源 SHA256": "abc"}
    [saved] = csv.DictReader(StringIO(rows_to_csv_bytes([row]).decode("utf-8-sig")))
    assert max(map(len, saved.values())) <= CSV_CELL_CHARS
    assert "原文共 150000 字元" in saved["來源文字"] and saved["來源 SHA256"] == "abc"
    short = json.loads(saved["實際輸入"])
    assert short["claim"] == "Claim [1]." and short["reference_number"] == 1
    assert row["來源文字"] == text


@pytest.mark.parametrize("line", [
    "Jane Doe, Elihu Katz", "Jane Doe\nUniversity of Katz", "Elihu Katz\nPublished 1985",
    "Elihu Katz\nSecond edition", "Elihu Katz\nPreprint",
    "Elihu Katz\nPublished 1999\n10.1086/268109",
])
def test_supplement_rejects_wrong_byline_or_version(line):
    assert not _front_matter_match(f"{KATZ.title}\n{line}\nAbstract", KATZ)


def test_first_author_with_same_surname_is_not_enough():
    ref = replace(KATZ, first_author="Elihu Katz")
    assert not _front_matter_match(f"{KATZ.title}\nJohn Katz\nAbstract", ref)
    assert _front_matter_match(f"{KATZ.title}\nE. Katz\n1973\nAbstract", ref)


@pytest.mark.parametrize("record", [
    {**BOOK, "author": [{"family": "Lee"}, *BOOK["author"]]},
    {**BOOK, "issued": {"date-parts": [[2020]]}},
    {**BOOK, "author": []},
])
@pytest.mark.parametrize("suffix", ["", " https://doi.org/10.1000/abc"])
def test_subtitle_requires_independent_first_author_and_year(record, suffix):
    assert prepare("Zuboff, S. (2019). The age of surveillance capitalism. PublicAffairs." + suffix,
                   record).identity_state != "checked"


def test_edition_and_conference_conflicts():
    from src.reference_matching import publication_conflict
    meta = extract_reference_metadata("Zuboff, S. (2019). The age of surveillance capitalism. PublicAffairs.")
    assert publication_conflict("Title (2nd ed.).", {**BOOK, "edition-number": "3"}, meta)
    assert not publication_conflict("Title (2nd ed.).", {**BOOK, "edition-number": "2"}, meta)
    assert publication_conflict("Title. In Proceedings of the Conference", BOOK, meta)


@pytest.mark.parametrize("tail", [
    "Keywords: citation, accuracy. We additionally compared",
    "Copyright 2015 Elsevier Ltd. The final analysis indicated",
    "© 2019 The Authors. Our second experiment",
    "Keywords: audit, model\nWe found that",
])
def test_intermediate_notice_is_not_an_abstract_ending(tail):
    run = SimpleNamespace(notes=[], found_without_abstract=False, had_error=False)
    assert not _Lookup._usable_abstract(run, ABSTRACT + tail, "OpenAlex")


def test_shared_timeout_not_reissued_on_recheck(tmp_path, monkeypatch, service):
    calls = []
    transport = stage_two.simulated_transport

    def timeout(url, body):
        calls.append(url)
        return replace(transport(url, body), payload={},
                       error="OpenRouter 連線失敗或逾時，請求結果不明")
    monkeypatch.setattr(stage_two, "simulated_transport", timeout)
    data = bundle()
    def run():
        return run_web_review(data, BOTH, 5, tmp_path, {}, simulated=True, retry_errors=True,
                              retry_direct_errors=True)[0]
    assert set(statuses(run()).values()) == {"api_error"}
    first = len(calls)
    assert first > 0 and set(statuses(run()).values()) == {"api_error"}
    assert len(calls) == first


def test_full_download_keeps_both_model_inputs_outputs_and_hashes(tmp_path, monkeypatch, service):
    from src.result_table import full_review_bytes
    service.down = False
    text = "Complete source. " * 2500
    def source(self, case, reference, **kw):
        return replace(offline_abstract(self, case, reference), text=text, basis=EvidenceBasis.FULL_TEXT)
    monkeypatch.setattr(stage_two.OfflineProvider, "retrieve", source)
    review, _ = run_web_review(bundle(), BOTH, 5, tmp_path, {}, simulated=True)
    rows = [{"來源文字": text}, {"判斷結果": "待人工核對"}]
    assert text not in rows_to_csv_bytes(rows).decode("utf-8-sig")
    saved = json.loads(full_review_bytes(review, WEB_JEV, rows))
    assert saved["full_rows"] == rows and saved["cases"] == review["cases"]
    assert {r["variant"] for r in saved["results"]} == set(BOTH)
    for row in saved["results"]:
        model = row["model_result"]
        assert model["input"]["evidence"] == text == row["evidence"]["text"]
        assert model["raw_response"] and model["input_sha256"] and model["source_sha256"]
        assert row["label"] and model["input"]["reference_number"]


def test_supplement_given_initial_and_publication_date():
    raw = "Katz, E. (1973). Uses and gratifications research."
    page = KATZ.title + "\nElihu Katz\nPublished 1973\nAbstract"
    assert _front_matter_match(page, KATZ, raw) == "title_author"
    assert not _front_matter_match(page.replace("Elihu", "Jane"), KATZ, raw)
    assert not _front_matter_match(page.replace("Published", "Published 1978\nReceived"), KATZ, raw)
