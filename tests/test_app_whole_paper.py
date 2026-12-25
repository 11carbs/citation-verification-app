"""主畫面的整篇論文流程：上傳 → 擷取結果 → 比對 → 結果頁（2026-11-30 示意圖）。

這一份只驗畫面這一層。計數的規則在 test_results_dashboard.py，逐筆表的組裝在
test_result_table.py。
"""

from io import BytesIO, StringIO
import csv
from pathlib import Path

from docx import Document
import pymupdf
import pytest
from streamlit.testing.v1 import AppTest


APP = Path(__file__).parents[1] / "app.py"
TITLE = "Masked training in language models"
DOI = "10.5555/fixture"


def paper_bytes(extension="pdf", claims=1):
    if extension == "pdf":
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            for index in range(claims):
                page.insert_text((72, 72 + index * 24), f"The work used masked training [{index + 1}].")
            page.insert_text((72, 160), "References")
            for index in range(claims):
                page.insert_text((72, 184 + index * 24),
                                 f'[{index + 1}] A. Writer, "{TITLE} {index + 1}," 2024, doi: {DOI}.')
            return pdf.tobytes()
    document = Document()
    document.add_paragraph("The work used masked training (Writer, 2024).")
    document.add_heading("References", 1)
    document.add_paragraph(f"Writer, A. (2024). {TITLE}. https://doi.org/{DOI}")
    stream = BytesIO()
    document.save(stream)
    return stream.getvalue()


def paper_uploader(app):
    return next(box for box in app.file_uploader if box.label == "① 上傳論文全文")


def start_button(app):
    return next(button for button in app.button if button.label.startswith("開始比對"))


def opened(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    app = AppTest.from_file(str(APP), default_timeout=60).run()
    assert not app.exception
    return app


def uploaded(tmp_path, monkeypatch, extension="pdf", claims=1):
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(
        (f"paper.{extension}", paper_bytes(extension, claims), "application/octet-stream")
    ).run()
    assert not app.exception
    return app


def texts(app, name):
    return [element.value for element in getattr(app, name)]


@pytest.mark.parametrize("extension", ["pdf", "docx"])
def test_uploading_a_paper_extracts_references_without_pressing_anything(extension, tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch, extension)

    assert any("擷取完成" in text for text in texts(app, "success"))
    labels = {metric.label: metric.value for metric in app.metric}
    assert labels["參考文獻"] == "1 筆"
    assert labels["引用配對"] == "1 筆"


def test_the_start_button_carries_the_number_of_pairs_it_will_compare(tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch, claims=3)

    assert start_button(app).label == "開始比對（3 筆）"
    assert not start_button(app).disabled


def test_a_file_that_yields_no_references_warns_and_disables_the_button(tmp_path, monkeypatch):
    app = opened(tmp_path, monkeypatch)
    with pymupdf.open() as pdf:
        pdf.new_page().insert_text((72, 72), "A paper with no citations and no reference list.")
        empty = pdf.tobytes()

    paper_uploader(app).set_value(("empty.pdf", empty, "application/pdf")).run()

    assert not app.exception
    assert any("未擷取到參考文獻" in text for text in texts(app, "warning"))
    assert start_button(app).disabled


def test_an_unreadable_upload_never_falls_back_to_the_pasted_demo_text(tmp_path, monkeypatch):
    """檔案讀不出來時按鈕要停住。

    掉回舊版貼上流程的話，畫面會拿 demo 用的 MOCK 文字跑出一份看起來正常、
    其實跟上傳的論文完全無關的結果。
    """
    app = opened(tmp_path, monkeypatch)

    paper_uploader(app).set_value(("broken.pdf", b"not really a pdf", "application/pdf")).run()

    assert not app.exception
    assert any("讀不出來" in text for text in texts(app, "error"))
    assert start_button(app).disabled
    assert app.session_state["paper_extraction"] is None


def test_comparing_shows_tfu_summary_cards_and_the_per_row_table(tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch, claims=2)

    start_button(app).click().run()

    assert not app.exception
    assert app.session_state["paper_review"] is not None
    page = "\n".join(texts(app, "markdown"))
    summary_cards = [text for text in texts(app, "markdown") if "font-size:2.4rem" in text]
    assert len(summary_cards) == 5
    assert all(name in "\n".join(summary_cards) for name in ("總計", "支持", "不支持", "資訊不足", "無法查核"))
    assert all(name not in "\n".join(summary_cards) for name in ("輕微錯誤", "嚴重錯誤"))
    for name in ("總計", "支持", "不支持", "資訊不足", "無法查核"):
        assert name in page
    # 逐筆表是自己畫的 HTML 表，四個欄位名稱都要在
    for column in ("判斷結果", "引用句", "被引文獻", "查核依據"):
        assert column in page
    assert any("下載結果" in button.label for button in app.download_button)


def test_the_offline_run_says_the_classes_are_simulated(tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch)

    start_button(app).click().run()

    assert any("開發測試模式" in text for text in texts(app, "warning"))


def test_unverifiable_rows_show_why_rather_than_only_a_count(tmp_path, monkeypatch):
    """離線模式拿不到來源文本，這些配對必須帶原因，不可以只報一個總數。"""
    app = uploaded(tmp_path, monkeypatch)

    start_button(app).click().run()

    assert not app.exception
    reasons = [frame for frame in app.dataframe if "原因" in str(frame.value)]
    assert reasons, "無法查核的原因分布表沒有出現"
    page = "\n".join(texts(app, "markdown"))
    assert "無法查核的原因分布" in page


def test_clearing_drops_the_uploaded_paper_and_its_results(tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch)
    start_button(app).click().run()
    assert app.session_state["paper_review"] is not None

    next(button for button in app.button if button.label == "清除").click().run()

    assert not app.exception
    assert app.session_state["paper_review"] is None
    assert app.session_state["paper_extraction"] is None
    assert app.session_state["paper_name"] == ""
    assert paper_uploader(app).value is None


def test_the_old_pasted_flow_still_runs_when_no_paper_is_uploaded(tmp_path, monkeypatch):
    """舊版輸入只是收進摺疊區，功能沒有拿掉。"""
    app = opened(tmp_path, monkeypatch)

    start_button(app).click().run()

    assert not app.exception
    assert app.session_state["pasted_review"]["results"]


def test_a_second_paper_with_the_same_filename_replaces_the_first(tmp_path, monkeypatch):
    """manuscript.pdf／paper.pdf 這種檔名很常撞。

    只比檔名的話，畫面會繼續顯示上一篇的擷取結果與判斷結果，而上傳框顯示的
    是新的那一篇，沒有任何警示。
    """
    app = uploaded(tmp_path, monkeypatch, claims=1)
    start_button(app).click().run()
    assert app.session_state["paper_review"] is not None

    paper_uploader(app).set_value(
        ("paper.pdf", paper_bytes("pdf", claims=3), "application/octet-stream")
    ).run()

    assert not app.exception
    assert start_button(app).label == "開始比對（3 筆）"
    labels = {metric.label: metric.value for metric in app.metric}
    assert labels["參考文獻"] == "3 筆"
    assert app.session_state["paper_review"] is None


def test_a_broken_second_upload_does_not_crash_the_page_or_keep_the_old_result(tmp_path, monkeypatch):
    """舊的 paper_review 留著、bundle 變 None，結果區會整頁 AttributeError。"""
    app = uploaded(tmp_path, monkeypatch)
    start_button(app).click().run()
    assert app.session_state["paper_review"] is not None

    paper_uploader(app).set_value(("broken.pdf", b"not really a pdf", "application/pdf")).run()

    assert not app.exception
    assert app.session_state["paper_review"] is None
    assert any("讀不出來" in text for text in texts(app, "error"))


def test_references_found_but_nothing_paired_says_so_instead_of_blaming_the_file(tmp_path, monkeypatch):
    app = opened(tmp_path, monkeypatch)
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), "This sentence cites [7] and [9].")
        page.insert_text((72, 120), "References")
        page.insert_text((72, 144), '[1] A. Writer, "Only entry," 2024.')
        mismatched = pdf.tobytes()

    paper_uploader(app).set_value(("mismatch.pdf", mismatched, "application/pdf")).run()

    assert not app.exception
    warnings = texts(app, "warning")
    assert any("沒有任何引用標記配得到" in text for text in warnings)
    assert not any("未擷取到參考文獻" in text for text in warnings)


def mock_verified_abstract(monkeypatch):
    from scripts.stage_two import OfflineProvider
    from src.stage_two_inputs import EvidenceSnapshot
    from src.schemas import EvidenceBasis

    monkeypatch.setattr(OfflineProvider, "retrieve",
                        lambda *args: EvidenceSnapshot(EvidenceBasis.ABSTRACT, "Complete test abstract."))


def test_method_b_displays_its_source_based_classification(tmp_path, monkeypatch):
    mock_verified_abstract(monkeypatch)
    app = uploaded(tmp_path, monkeypatch)
    start_button(app).click().run()

    next(radio for radio in app.radio if radio.label == "判斷方法").set_value("gpt-source-tfu").run()

    assert not app.exception
    assert any("分類：U" in text for text in texts(app, "markdown"))
    assert any(tab.label == "資訊不足 1" for tab in app.tabs)
    assert any(tab.label == "無法查核 0" for tab in app.tabs)


def test_the_manual_upload_box_says_it_does_not_apply_to_the_uploaded_paper(tmp_path, monkeypatch):
    app = opened(tmp_path, monkeypatch)

    assert any("不會" in text and "上傳的論文" in text for text in texts(app, "info"))


def test_a_run_that_stopped_half_way_says_so_instead_of_looking_complete(tmp_path, monkeypatch):
    """限流、額度用完、中斷都會照常匯出結果。

    不講的話，一組看起來完整的百分比其實只跑了一部分。
    """
    app = uploaded(tmp_path, monkeypatch, claims=2)
    start_button(app).click().run()
    assert not app.exception

    app.session_state["paper_review"]["summary"]["paused_reason"] = "連續遇到限流，已暫停"
    app.run()

    assert not app.exception
    assert any("沒有跑完" in text and "連續遇到限流" in text for text in texts(app, "warning"))


def test_a_failed_comparison_clears_the_progress_bar_and_shows_the_reason(tmp_path, monkeypatch):
    """留著一條停在「正在準備比對」的進度條，使用者會以為是卡住而不是失敗。"""
    import src.stage_two_web as web

    def boom(*args, **kwargs):
        raise ValueError("測試用的失敗")

    monkeypatch.setattr(web, "run_web_review", boom)
    app = uploaded(tmp_path, monkeypatch)

    start_button(app).click().run()

    assert not app.exception
    assert any("測試用的失敗" in text for text in texts(app, "error"))
    # 頁首那條步驟進度條一直都在，要確認的是查核用的那條被收掉了
    assert not any("正在準備比對" in (bar.text or "") for bar in app.progress)
    assert [bar.text for bar in app.progress] == ["輸入 → 擷取引用 ✓ → 比對 → 結果 → 下載"]
    assert app.session_state["paper_review"] is None


def test_an_unexpected_failure_still_names_itself_instead_of_going_quiet(tmp_path, monkeypatch):
    """只攔已知型別的話，畫面會變成沒結果、沒訊息、按鈕灰掉，看不出發生什麼事。"""
    import src.whole_paper as whole_paper

    def boom(*args, **kwargs):
        raise RuntimeError("")

    monkeypatch.setattr(whole_paper, "extract_whole_paper", boom)
    monkeypatch.setattr("app.extract_whole_paper", boom, raising=False)
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(("paper.pdf", paper_bytes("pdf"), "application/pdf")).run()

    assert not app.exception
    errors = texts(app, "error")
    assert errors, "失敗時畫面上必須有訊息"
    # 例外沒有訊息時也要給得出一句人看得懂的話，不能只印出型別
    assert any("RuntimeError" in text and "沒有附帶訊息" in text for text in errors)
    assert start_button(app).disabled


def test_an_interrupted_extraction_leaves_no_marker_so_the_next_run_retries(tmp_path, monkeypatch):
    """Streamlit 收到新的 rerun 時會砍掉進行中的那一次。

    「這個檔案處理過了」的記號若先寫再做事，被砍掉的那次會留下記號卻沒有結果，
    之後每一次 rerun 都跳過重試，畫面永遠停在「收到檔案但沒有擷取結果」。
    """
    calls = []

    def interrupted(*args, **kwargs):
        calls.append(1)
        raise KeyboardInterrupt  # BaseException，模擬執行到一半被砍掉

    import src.document_conversion as conversion

    monkeypatch.setattr(conversion, "convert_document", interrupted)
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(("paper.pdf", paper_bytes("pdf"), "application/pdf")).run()

    assert calls, "應該真的有進到轉檔"
    # 中斷那次不可以留下任何「處理過了」的痕跡
    assert not app.session_state.get("paper_file_id")
    assert not app.session_state.get("paper_name")
    assert app.session_state.get("paper_extraction") is None


def test_extraction_shows_a_spinner_so_it_does_not_look_frozen(tmp_path, monkeypatch):
    """上傳到擷取完成之間若毫無提示，使用者會以為按了沒反應。"""
    seen = []

    import streamlit as st

    real_spinner = st.spinner

    def record(text, *args, **kwargs):
        seen.append(text)
        return real_spinner(text, *args, **kwargs)

    monkeypatch.setattr(st, "spinner", record)
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(("paper.pdf", paper_bytes("pdf"), "application/pdf")).run()

    assert not app.exception
    assert any("擷取" in text for text in seen), seen


def test_only_the_chosen_number_of_pairs_is_compared(tmp_path, monkeypatch):
    """整篇一次跑完動輒十幾分鐘，使用者要能先跑少量確認流程。"""
    app = uploaded(tmp_path, monkeypatch, claims=3)
    batch = next(field for field in app.number_input if "本次查核幾筆" in field.label)
    assert batch.value == 3  # min(5, ready)

    batch.set_value(1).run()
    assert start_button(app).label == "開始比對（1 筆）"
    start_button(app).click().run()

    assert not app.exception
    results = app.session_state["paper_review"]["results"]
    assert len({row["case"]["pair_id"] for row in results
                if row["status"] != "review_required"}) == 1


def test_the_pairs_that_were_not_run_are_reported_as_not_yet_run(tmp_path, monkeypatch):
    """沒跑到的筆數要寫成「尚未執行」，不可以混進其他無法查核的原因。"""
    app = uploaded(tmp_path, monkeypatch, claims=3)
    next(field for field in app.number_input if "本次查核幾筆" in field.label).set_value(1).run()
    start_button(app).click().run()

    assert not app.exception
    # 尚未執行是進度，不可以併進「無法查核」那一格，也不在原因分布表裡
    assert any("尚未執行 2 筆已計入總計，但不計入百分比或判斷結果" in text
               for text in texts(app, "info"))
    reasons = [frame.value for frame in app.dataframe if "原因" in str(frame.value)]
    assert not any("尚未執行" in str(frame) for frame in reasons)


def multi_citation_pdf():
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((60, 72), "Methods include extending the window (Press et al., 2022),")
        page.insert_text((60, 92), "utilizing recurrent memory (Dai et al., 2019).")
        page.insert_text((60, 140), "References")
        page.insert_text((60, 164), "Press, O. (2022). Train short test long. ACL.")
        page.insert_text((60, 188), "Dai, Z. (2019). Transformer-xl. ACL.")
        return pdf.tobytes()


def test_both_methods_receive_original_sentence_and_target(tmp_path, monkeypatch):
    mock_verified_abstract(monkeypatch)
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(("multi.pdf", multi_citation_pdf(), "application/pdf")).run()
    assert not app.exception
    start_button(app).click().run()
    assert not app.exception

    originals = app.session_state["paper_original_claims"]
    assert originals, "一句引兩篇卻沒有切出子句"
    for row in app.session_state["paper_review"]["results"]:
        original = originals[row["case"]["pair_id"]]
        assert row["case"]["claim_text"] == original
        if row["variant"] == "gpt-source-tfu":
            assert row["model_result"]["input"]["claim"] == original
            assert row["model_result"]["input"]["reference_number"] == row["case"]["citation_marker"].strip("()")


def test_the_original_sentence_is_shown_for_both_methods(tmp_path, monkeypatch):
    from src import claim_scope, result_table, stage_two_inputs

    scope_calls, downloads = [], []
    original_csv = result_table.rows_to_csv_bytes

    def scoped(payload):
        scope_calls.append(payload)
        return claim_scope.apply_scoped_claims(payload)

    def capture_csv(rows):
        data = original_csv(rows)
        downloads.append(data)
        return data

    monkeypatch.setattr(stage_two_inputs, "apply_scoped_claims", scoped)
    monkeypatch.setattr(result_table, "rows_to_csv_bytes", capture_csv)
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(("multi.pdf", multi_citation_pdf(), "application/pdf")).run()
    start_button(app).click().run()

    assert not app.exception
    page = "\n".join(texts(app, "markdown"))
    assert "送進比對：" in page
    assert any("一句引多篇" in text for text in texts(app, "caption"))
    assert len(scope_calls) == 1, "主畫面不能再切一次，也不能略過共用入口"
    originals = app.session_state["paper_original_claims"]
    assert all(pair["claim_text"] == originals[pair["pair_id"]] for pair in scope_calls[0]["ready_pairs"])
    rows = list(csv.DictReader(StringIO(downloads[-1].decode("utf-8-sig"))))
    assert rows and all(row["引用句"] == originals[row["pair_id"]] for row in rows)
    assert "分數" not in rows[0]
    app.radio(key="paper_method").set_value("gpt-source-tfu").run()
    rows = list(csv.DictReader(StringIO(downloads[-1].decode("utf-8-sig"))))
    assert rows and all(row["原句"] == originals[row["pair_id"]] for row in rows)
    assert all(row["引用句"] == row["原句"] for row in rows)
    assert "分數" not in rows[0]


def cap_paper_bytes(claims=8):
    """共用的 paper_bytes 參考文獻標題固定在 y=160，引用句超過 4 句就會疊上去。
    這兩條測試需要「配對筆數大於預設的 5」才看得出上限有沒有跟著走。"""
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        for index in range(claims):
            page.insert_text((72, 72 + index * 20), f"The work used masked training [{index + 1}].")
        page.insert_text((72, 90 + claims * 20), "References")
        for index in range(claims):
            page.insert_text((72, 114 + claims * 20 + index * 20),
                             f'[{index + 1}] A. Writer, "{TITLE} {index + 1}," 2024, doi: {DOI}.')
        return pdf.tobytes()


def opened_with_many_pairs(tmp_path, monkeypatch, claims=8):
    app = opened(tmp_path, monkeypatch)
    paper_uploader(app).set_value(("paper.pdf", cap_paper_bytes(claims), "application/pdf")).run()
    assert not app.exception
    app.toggle(key="use_mock_pipeline").set_value(False).run()
    return app, int(app.number_input(key="paper_batch_size").max)


def test_raising_the_batch_size_also_raises_the_request_cap(monkeypatch, tmp_path):
    """使用者把查核筆數調大，請求上限要跟著走。

    上限的 widget 有 key，所以 ``value=`` 只在第一次有效。不自己跟上的話，
    把筆數從 5 調到 20 之後上限還停在 45，跑到第十幾筆就被自己的費用煞車
    擋下來，而畫面只會說「請求上限已達」，看不出是筆數沒帶上去。
    """
    app, ready = opened_with_many_pairs(tmp_path, monkeypatch)
    assert ready > 5, f"測資只配出 {ready} 筆，看不出上限有沒有跟著筆數走"

    assert app.number_input(key="paper_batch_size").value == 5
    assert app.number_input(key="paper_request_cap").value == 5 * 3 * 3

    app.number_input(key="paper_batch_size").set_value(ready).run()
    assert app.number_input(key="paper_request_cap").value == ready * 3 * 3
    assert not [warning for warning in app.warning if "低於" in warning.value]


def test_a_cap_the_user_typed_survives_a_batch_change_but_is_flagged(monkeypatch, tmp_path):
    app, ready = opened_with_many_pairs(tmp_path, monkeypatch)
    assert ready > 5

    app.number_input(key="paper_request_cap").set_value(30).run()
    app.number_input(key="paper_batch_size").set_value(ready).run()

    assert app.number_input(key="paper_request_cap").value == 30, "蓋掉了使用者自己填的上限"
    assert any("低於" in warning.value for warning in app.warning), "沒有提醒上限太低"


def test_public_review_uses_whole_paper_and_keeps_request_limit(tmp_path, monkeypatch):
    from src import stage_two_web

    monkeypatch.delenv("CITATION_TEST_MODE")
    calls = []

    def check_request(payload, methods, batch, *args, **kwargs):
        calls.append((batch, kwargs["request_cap"], kwargs["simulated"]))
        raise ValueError("測試停止")

    monkeypatch.setattr(stage_two_web, "run_web_review", check_request)
    app = opened(tmp_path, monkeypatch)
    assert app.button[0].disabled and len(app.file_uploader) == 1
    doc = Document()
    for i in range(6):
        doc.add_paragraph(f"Training task {i} (Writer, 2024).")
    doc.add_heading("References", 1)
    doc.add_paragraph(f"Writer, A. (2024). {TITLE}. https://doi.org/{DOI}")
    data = BytesIO()
    doc.save(data)
    app.file_uploader[0].set_value(("paper.docx", data.getvalue(), "application/octet-stream")).run()
    assert not app.exception and not app.number_input and not app.checkbox
    assert not any("JSON" in widget.label for widget in app.file_uploader)
    next(b for b in app.button if b.label == "開始查核").click().run()
    assert calls == [(6, 54, False)]
    assert "測試停止" in texts(app, "error")


def test_supplements_for_several_references_are_kept_together(tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch, claims=2)

    def supplement():
        return next(box for box in app.file_uploader if box.label == "被引文獻全文")

    choice = next(box for box in app.selectbox if box.label == "被引文獻對應書目")
    refs = list(app.session_state["paper_bundle"].ready_pairs)
    first, second = (pair.reference.ref_id for pair in refs)
    supplement().set_value(("one.txt", b"one", "text/plain")).run()
    assert set(app.session_state["paper_uploads"]) == {first}
    choice.select(second).run()
    supplement().set_value(("two.txt", b"two", "text/plain")).run()
    assert not app.exception
    assert {k: f.name for k, f in app.session_state["paper_uploads"].items()} == {first: "one.txt", second: "two.txt"}

    next(button for button in app.button if button.label == "移除").click().run()
    assert set(app.session_state["paper_uploads"]) == {second}
    start_button(app).click().run()
    assert not app.exception
    sent = app.session_state["paper_review"]["manifest"]["settings"]["manual_upload"]
    assert [entry[:2] for entry in sent] == [[second, "two.txt"]]
