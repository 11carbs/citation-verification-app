"""讀解析層的 citation-batch.v1（第二人的收件端）。"""

import json
from pathlib import Path

import pytest

from src.handoff_intake import HandoffFormatError, IntakeResult, load_citation_batch
from src.schemas import ReferenceMatchStatus

SAMPLE = Path(__file__).parent / "data" / "citation-batch-v1-sample.json"


def batch(**overrides) -> dict:
    """最小的一份 citation-batch.v1。"""

    data = {
        "document_id": "doc1", "filename": "paper.pdf", "source_format": "pdf",
        "schema_version": "citation-batch.v1",
        "references": [{"ref_id": "ref_n_1", "raw_text": "1. A. Author. A title. J. 2020.",
                        "title": "A title", "authors": [], "year": "2020",
                        "doi": "10.1234/x", "url": "https://doi.org/10.1234/x",
                        "source_locations": []}],
        "ready_pairs": [{"pair_id": "pair_0001", "claim_id": "claim_0001",
                         "citation_group_id": "claim_0001", "claim_text": "A claim [1].",
                         "citation_marker": "[1]", "match_status": "matched",
                         "reference": {"ref_id": "ref_n_1",
                                       "raw_text": "1. A. Author. A title. J. 2020.",
                                       "title": "A title", "authors": [], "year": "2020",
                                       "doi": "10.1234/x",
                                       "url": "https://doi.org/10.1234/x",
                                       "source_locations": []},
                         "candidate_ref_ids": [], "error_message": ""}],
        "review_pairs": [], "issues": [],
    }
    data.update(overrides)
    return data


def test_the_title_the_parsing_layer_extracted_arrives() -> None:
    """這個模組存在的理由：title／doi／url 以前在交接處就被丟掉。"""

    result = load_citation_batch(batch())
    pair = result.ready[0]

    assert pair.ref_title == "A title"
    assert pair.ref_doi == "10.1234/x"
    assert pair.ref_url == "https://doi.org/10.1234/x"


def test_a_real_batch_from_the_parsing_layer_loads() -> None:
    """用解析層真的產出的檔案，不是只測我自己捏的形狀。"""

    result = load_citation_batch(SAMPLE.read_bytes())

    assert len(result.ready) == 6
    assert all(pair.ref_title for pair in result.ready)
    assert all(pair.match_status is ReferenceMatchStatus.MATCHED for pair in result.ready)


def test_the_string_ref_id_becomes_an_int_but_is_not_lost() -> None:
    """pipeline 會驗 ``type(ref_number) is int``，但原始代號要留著才對得回 JSON。"""

    pair = load_citation_batch(batch()).ready[0]

    assert type(pair.ref_number) is int and pair.ref_number == 1
    assert pair.ref_id == "ref_n_1"


def test_numbers_stay_unique_when_two_ref_ids_end_with_the_same_digits() -> None:
    """``ref_n_1`` 與 ``ref_a_001`` 尾巴都是 1。

    兩條不同的 ref 拿到同一個號碼，手動上傳與快取就會竄位，整批證據全錯。
    寧可編號跟原文對不起來。
    """

    data = batch()
    second = json.loads(json.dumps(data["ready_pairs"][0]))
    second["pair_id"] = "pair_0002"
    second["reference"]["ref_id"] = "ref_a_001"
    data["ready_pairs"].append(second)

    numbers = [pair.ref_number for pair in load_citation_batch(data).ready]

    assert len(set(numbers)) == 2, numbers


def test_review_pairs_are_kept_apart_from_ready() -> None:
    """contract：只有 matched 送查詢。review 依 2026-11-10 第 4 點記為無法查核。"""

    data = batch(review_pairs=[{"pair_id": "pair_0002", "claim_id": "claim_0002",
                                "citation_group_id": "claim_0002",
                                "claim_text": "Another claim [9].",
                                "citation_marker": "[9]",
                                "match_status": "missing_reference",
                                "reference": None, "candidate_ref_ids": [],
                                "error_message": "ref 清單找不到 [9]"}])
    result = load_citation_batch(data)

    assert len(result.ready) == 1
    assert result.unverifiable_count == 1
    assert result.review[0].match_status is ReferenceMatchStatus.MISSING_REFERENCE


def test_the_four_contract_statuses_all_survive() -> None:
    """ambiguous 與 unparsed 不可以被併成 missing_reference。

    「找不到 ref」「對應多筆」「看得出是引用但解析不了」是三件不同的事，
    混成一種就查不出系統實際卡在哪。
    """

    rows = []
    for index, status in enumerate(("missing_reference", "ambiguous", "unparsed"), start=2):
        rows.append({"pair_id": f"pair_000{index}", "claim_id": "c", "citation_group_id": "c",
                     "claim_text": "x", "citation_marker": "[9]", "match_status": status,
                     "reference": None, "candidate_ref_ids": [], "error_message": ""})
    result = load_citation_batch(batch(review_pairs=rows))

    assert [pair.match_status for pair in result.review] == [
        ReferenceMatchStatus.MISSING_REFERENCE,
        ReferenceMatchStatus.AMBIGUOUS,
        ReferenceMatchStatus.UNPARSED,
    ]


def test_an_unknown_status_is_refused_instead_of_being_treated_as_matched() -> None:
    """不認得就停。當成 matched 放行的話，沒配對的項目會被送去查詢。"""

    data = batch()
    data["ready_pairs"][0]["match_status"] = "probably_fine"

    with pytest.raises(HandoffFormatError, match="match_status"):
        load_citation_batch(data)


def test_a_different_schema_version_is_refused() -> None:
    """硬讀下去的話，欄位改名會變成「某些欄位默默是空的」，輸出表上看不出來。"""

    with pytest.raises(HandoffFormatError, match="schema_version"):
        load_citation_batch(batch(schema_version="citation-batch.v2"))


def test_bytes_str_and_dict_all_work() -> None:
    """上傳來的是 bytes，測試裡用 dict 比較好讀，兩種都要能吃。"""

    data = batch()
    text = json.dumps(data, ensure_ascii=False)

    assert isinstance(load_citation_batch(data), IntakeResult)
    assert load_citation_batch(text).ready[0].ref_title == "A title"
    assert load_citation_batch(text.encode("utf-8")).ready[0].ref_title == "A title"
