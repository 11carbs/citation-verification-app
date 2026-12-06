"""結果頁逐筆表的組裝。"""

from src.result_table import (
    build_result_rows, evidence_sent, filter_rows, highlight_marker, rows_to_csv_bytes,
)
from src.results_dashboard import classify_results


def _row(pair_id, variant, status, basis, label, **extra):
    row = {
        "case": {"pair_id": pair_id, "ref_id": f"ref_{pair_id}", "claim_text": f"Claim {pair_id} [1].",
                 "citation_marker": "[1]", "ref_raw": f"[1] A. Writer, \"Source {pair_id},\" 2024.",
                 "doi": "10.5555/x"},
        "variant": variant, "status": status, "decision_basis": basis, "label": label,
        "reference": {"title": f"Source {pair_id}"},
    }
    row.update(extra)
    return row


def test_a_method_without_a_score_leaves_the_column_empty_rather_than_inventing_one():
    """方法 B 與 Jev 的四選一題型都不回傳 0–1 分數，欄位要留空。"""
    rows = [_row("p1", "llm-direct", "completed", "篇名", "supported",
                 model_result={"classification_scheme": "three_choices"})]
    built = build_result_rows(rows, "llm-direct", classify_results(rows, "llm-direct"))

    assert built[0]["判斷結果"] == "支持"
    assert built[0]["模型分類"] == "supported"
    assert built[0]["分數"] == ""
    assert built[0]["依據"] == "篇名"


def test_a_noul_score_is_shown_to_two_decimals():
    rows = [_row("p1", "jev-v1", "completed", "全文", "supported",
                 model_result={"classification_scheme": "noul_threshold", "score": 0.8612})]
    built = build_result_rows(rows, "jev-v1", classify_results(rows, "jev-v1"))

    assert built[0]["分數"] == "0.86"


def test_an_unverifiable_row_carries_its_reason_and_no_basis():
    rows = [_row("p1", "jev-v1", "title_only", "篇名", "uncertain")]
    built = build_result_rows(rows, "jev-v1", classify_results(rows, "jev-v1"))

    assert built[0]["判斷結果"] == "無法查核"
    assert built[0]["原因"] == "取不到全文與摘要"
    assert built[0]["依據"] == ""
    assert built[0]["分數"] == ""


def test_the_evidence_column_is_what_the_model_actually_read():
    """取證層抓到什麼不是重點，使用者要看的是送進模型的那一段。"""
    rows = [_row("p1", "jev-v1", "completed", "全文", "supported",
                 evidence={"basis": "全文", "text": "整篇全文很長"},
                 model_result={"input": {"evidence": "送進模型的那一段"}})]

    assert evidence_sent(rows[0]) == "送進模型的那一段"
    built = build_result_rows(rows, "jev-v1", classify_results(rows, "jev-v1"))
    assert built[0]["來源證據"] == "送進模型的那一段"


def test_each_pair_appears_once_even_though_several_methods_ran_on_it():
    rows = [_row("p1", "jev-v1", "completed", "全文", "supported"),
            _row("p1", "llm-direct", "completed", "全文", "unsupported"),
            _row("p2", "jev-v1", "completed", "摘要", "uncertain")]
    built = build_result_rows(rows, "jev-v1", classify_results(rows, "jev-v1"))

    assert [row["pair_id"] for row in built] == ["p1", "p2"]
    assert [row["判斷結果"] for row in built] == ["確定支持", "輕微錯誤"]


def test_filtering_by_category_keeps_the_other_rows_out():
    rows = [_row("p1", "jev-v1", "completed", "全文", "supported"),
            _row("p2", "jev-v1", "title_only", "篇名", None)]
    built = build_result_rows(rows, "jev-v1", classify_results(rows, "jev-v1"))

    assert len(filter_rows(built, None)) == 2
    assert [row["pair_id"] for row in filter_rows(built, "無法查核")] == ["p2"]
    assert filter_rows(built, "嚴重錯誤") == []


def test_markup_in_an_uploaded_paper_is_escaped_before_it_reaches_the_page():
    """結果頁用 unsafe_allow_html 畫，論文內容絕不可以原樣變成 HTML。"""
    hostile = 'He wrote <script>alert(1)</script> about it [1].'

    out = highlight_marker(hostile, "[1]")

    assert "<script>" not in out
    assert "&lt;script&gt;" in out
    assert '<mark style="background:#FEF3C7' in out
    assert out.count("<mark") == 1


def test_a_marker_that_is_not_in_the_sentence_leaves_the_text_alone():
    out = highlight_marker("No marker here.", "[9]")

    assert out == "No marker here."


def test_a_marker_made_of_markup_characters_is_still_escaped():
    out = highlight_marker("Cited <b>[1]</b> here.", "<b>")

    assert "<b>" not in out.replace('<mark style="background:#FEF3C7;padding:0 2px;border-radius:3px">&lt;b&gt;</mark>', "")
    assert "&lt;b&gt;" in out


def test_the_csv_has_every_column_and_opens_as_utf8_in_excel():
    rows = [_row("p1", "jev-v1", "completed", "全文", "supported")]
    built = build_result_rows(rows, "jev-v1", classify_results(rows, "jev-v1"))

    data = rows_to_csv_bytes(built)

    assert data.startswith(b"\xef\xbb\xbf")
    header = data.decode("utf-8-sig").splitlines()[0]
    assert header.split(",")[:4] == ["判斷結果", "分數", "依據", "原因"]
    assert "確定支持" in data.decode("utf-8-sig")
