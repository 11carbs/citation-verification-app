"""主畫面的整篇論文流程：上傳 → 擷取結果 → 比對 → 結果頁（2026-11-30 示意圖）。

這一份只驗畫面這一層。計數的規則在 test_results_dashboard.py，逐筆表的組裝在
test_result_table.py。
"""

from io import BytesIO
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


def test_comparing_shows_the_five_summary_cards_and_the_per_row_table(tmp_path, monkeypatch):
    app = uploaded(tmp_path, monkeypatch, claims=2)

    start_button(app).click().run()

    assert not app.exception
    assert app.session_state["paper_review"] is not None
    page = "\n".join(texts(app, "markdown"))
    for name in ("總計", "確定支持", "輕微錯誤", "嚴重錯誤", "無法查核"):
        assert name in page
    # 逐筆表是自己畫的 HTML 表，四個欄位名稱都要在
    for column in ("判斷結果", "引用句", "被引文獻", "來源證據"):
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
    assert app.session_state["show_results"] is True
