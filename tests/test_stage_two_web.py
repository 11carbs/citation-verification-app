"""Whole-paper UI checks and replay use offline, synthetic model responses."""
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace

from docx import Document
import pymupdf
import pytest
from streamlit.testing.v1 import AppTest

from scripts import stage_two
from src.document_conversion import convert_document, convert_pasted_paper
from src.fulltext_sources import FullTextFetcher, FullTextResult, FullTextStatus, ManualUpload
from src.handoff_bundle import build_handoff_bundle
from src.schemas import EvidenceBasis
from src.source_evidence import EvidenceResolver
from src.stage_two_inputs import PreparedReference
from src.stage_two_web import UploadEvidenceProvider, checked_replay, run_web_review
from src.whole_paper import extract_whole_paper


PAGE = Path(__file__).parents[1] / "pages" / "1_Document_conversion.py"
TITLE = "Masked training in language models"
DOI = "10.5555/fixture"


def paper_bytes(extension):
    if extension == "pdf":
        with pymupdf.open() as pdf:
            page = pdf.new_page()
            page.insert_text((72, 72), "The work used masked training [1].")
            page.insert_text((72, 120), "References")
            page.insert_text((72, 144), f'[1] A. Writer, "{TITLE}," 2024, doi: {DOI}.')
            return pdf.tobytes()
    doc = Document()
    doc.add_paragraph("The work used masked training (Writer, 2024).")
    doc.add_heading("References", 1)
    doc.add_paragraph(f"Writer, A. (2024). {TITLE}. https://doi.org/{DOI}")
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def bundle_for(extension):
    converted = convert_document(paper_bytes(extension), f"paper.{extension}")
    return json.loads(build_handoff_bundle(converted, extract_whole_paper(converted)).to_json_bytes())


@pytest.mark.parametrize("extension", ["pdf", "docx"])
def test_page_runs_and_reuses_existing_results(extension, monkeypatch, tmp_path):
    calls = []
    transport = stage_two.simulated_transport

    def capture(endpoint, body):
        calls.append(body)
        return transport(endpoint, body)

    monkeypatch.setattr(stage_two, "simulated_transport", capture)
    monkeypatch.chdir(tmp_path)
    app = AppTest.from_file(str(PAGE), default_timeout=15).run()
    app.file_uploader[0].set_value((f"paper.{extension}", paper_bytes(extension), "application/octet-stream")).run()
    app.button[0].click().run()
    assert not app.exception and not calls
    review = next(button for button in app.button if button.label == "開始／續跑查核")
    review.click().run()
    assert not app.exception
    outcome, csv_data, replayed = app.session_state["stage_two_web_result"]
    assert {row["status"] for row in outcome["results"]} == {"title_only", "completed"}
    assert len(calls) == 3 and csv_data and not replayed
    app.run()
    assert len(calls) == 3
    review = next(button for button in app.button if button.label == "開始／續跑查核")
    review.click().run()
    assert len(calls) == 3


def test_replay_binds_original_to_saved_result_without_models(tmp_path):
    bundle = bundle_for("pdf")
    result, _ = run_web_review(bundle, ("jev-v1",), 5, tmp_path, {}, simulated=True)
    raw = json.dumps(result).encode()
    replay = checked_replay(raw, bundle)
    assert replay["summary"]["replayed"] and replay["results"] == result["results"]
    result["results"][0]["case"]["ref_raw"] = "Another article"
    with pytest.raises(ValueError, match="書目"):
        checked_replay(json.dumps(result).encode(), bundle)


def test_website_batch_can_process_more_than_fifteen_pairs(tmp_path):
    refs = " ".join(f'[{number}]' for number in range(1, 21))
    bibliography = "\n".join(
        f'[{number}] A. Writer, "Source title {number}," Journal, 2024.'
        for number in range(1, 21)
    )
    converted = convert_pasted_paper(f"The study cites {refs}.\n\nReferences\n{bibliography}")
    bundle = json.loads(build_handoff_bundle(converted, extract_whole_paper(converted)).to_json_bytes())
    assert len(bundle["ready_pairs"]) == 20
    result, _ = run_web_review(bundle, ("jev-v1",), 20, tmp_path, {}, simulated=True)
    assert len({row["case"]["pair_id"] for row in result["results"]}) == 20


@pytest.mark.parametrize(("supplied_doi", "expected_source"), [(DOI, "manual_upload"), ("10.5555/other", "automatic")])
@pytest.mark.parametrize("heading", ["", "# ", "## "])
def test_manual_upload_is_verified_against_the_paired_reference(supplied_doi, expected_source, heading):
    from src.stage_two_inputs import _from_batch

    case = _from_batch(bundle_for("pdf"))[0].case
    ref = PreparedReference(TITLE, DOI, identity_status="crossref_doi", version="fixture-edition")
    fetcher = FullTextFetcher(cache=None)
    fetcher.fetch = lambda meta: FullTextResult(FullTextStatus.GOT_FULL_TEXT,
                                               "Experiments in the work used masked training.",
                                               "automatic", "https://example.org/work")
    manual = ManualUpload("cited.md", (f"{heading}{TITLE}\n\nDOI: {supplied_doi}\n\n## Methods\n\n"
                                      + "The work used masked training across different configurations. " * 25).encode())
    provider = UploadEvidenceProvider(EvidenceResolver(fetcher, SimpleNamespace()), (case.ref_id, manual))
    evidence = provider.retrieve(case, ref)
    assert evidence.basis == EvidenceBasis.FULL_TEXT and evidence.source == expected_source
    assert (evidence.acquisition == "manual_upload") == (expected_source == "manual_upload")
    if expected_source == "automatic":
        assert "未採用" in evidence.note


def _texts(app, name):
    return [element.value for element in getattr(app, name)]


def test_offline_dashboard_says_the_counts_are_simulated_and_keeps_unverifiable_apart(monkeypatch, tmp_path):
    """離線模式的面板一定要寫明是模擬的，否則一排 0 會被當成實測結果。"""
    monkeypatch.chdir(tmp_path)
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.file_uploader[0].set_value(("paper.pdf", paper_bytes("pdf"), "application/octet-stream")).run()
    app.button[0].click().run()
    next(button for button in app.button if button.label == "開始／續跑查核").click().run()
    assert not app.exception
    assert any("離線測試模式" in text for text in _texts(app, "warning"))
    page = "\n".join(_texts(app, "markdown"))
    assert "無法查核" in page and "無來源文本" in page


def test_real_run_offers_an_adjustable_request_ceiling(monkeypatch, tmp_path):
    """拿掉筆數上限之後，真實模式要留一個可調的請求上限當費用煞車。"""
    monkeypatch.chdir(tmp_path)
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.file_uploader[0].set_value(("paper.pdf", paper_bytes("pdf"), "application/octet-stream")).run()
    app.button[0].click().run()
    offline = next(box for box in app.checkbox if box.label == "離線測試（模擬結果）")
    offline.uncheck().run()
    assert not app.exception
    caps = [field for field in app.number_input if "上限" in field.label]
    assert caps and caps[0].value >= 1


def test_request_cap_reaches_the_transport(monkeypatch, tmp_path):
    captured = {}

    class Transport:
        def __init__(self, key, *, max_requests=None):
            captured["max_requests"] = max_requests
            self.pause_reason = ""

        def __call__(self, endpoint, body):
            raise AssertionError("這個測試不應該真的送出請求")

    import src.stage_two_web as web

    monkeypatch.setattr(web, "OpenRouterTransport", Transport)
    monkeypatch.setattr(web.EvidenceResolver, "from_keys", classmethod(lambda cls, **kwargs: None))
    bundle = bundle_for("pdf")
    try:
        run_web_review(bundle, ("jev-v1",), 1, tmp_path, {"OPENROUTER_API_KEY": "k"},
                       simulated=False, request_cap=7)
    except Exception:
        pass
    assert captured["max_requests"] == 7


def test_page_sends_the_chosen_request_ceiling_to_the_runner(monkeypatch, tmp_path):
    """真實模式下畫面選的上限要真的送進查核流程，不能只是畫在畫面上。"""
    monkeypatch.chdir(tmp_path)
    captured = {}

    def fake_run(*args, **kwargs):
        captured.update(kwargs)
        raise ValueError("停在這裡就好")

    import src.stage_two_web as web

    monkeypatch.setattr(web, "run_web_review", fake_run)
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.file_uploader[0].set_value(("paper.pdf", paper_bytes("pdf"), "application/octet-stream")).run()
    app.button[0].click().run()
    next(box for box in app.checkbox if box.label == "離線測試（模擬結果）").uncheck().run()
    next(field for field in app.number_input if "上限" in field.label).set_value(12).run()
    next(button for button in app.button if button.label == "開始／續跑查核").click().run()
    assert not app.exception
    assert captured.get("request_cap") == 12


def test_the_request_ceiling_survives_changing_the_judgment_methods(monkeypatch, tmp_path):
    """使用者填的上限不可以被系統建議值靜默蓋掉。

    沒有 key 時 Streamlit 會因為 value 改變而把它當成新 widget，使用者刻意調過的
    上限會跳回建議值，而這是真實模式唯一的費用煞車。
    """
    monkeypatch.chdir(tmp_path)
    app = AppTest.from_file(str(PAGE), default_timeout=30).run()
    app.file_uploader[0].set_value(("paper.pdf", paper_bytes("pdf"), "application/octet-stream")).run()
    app.button[0].click().run()
    next(box for box in app.checkbox if box.label == "離線測試（模擬結果）").uncheck().run()
    cap = next(field for field in app.number_input if "上限" in field.label)
    cap.set_value(50).run()

    methods = next(widget for widget in app.multiselect if widget.label == "判斷方法")
    methods.set_value(["jev-v1"]).run()

    assert not app.exception
    assert next(field for field in app.number_input if "上限" in field.label).value == 50


def test_the_fulltext_cache_is_on_by_default_so_a_resumed_run_does_not_refetch(monkeypatch, tmp_path):
    """關掉快取的話，續跑會把每一篇被引文獻的全文重新下載一次。

    實測每篇取證約 48 秒，一篇論文十幾篇參考文獻等於白等十幾分鐘。
    """
    captured = {}

    class Transport:
        def __init__(self, key, *, max_requests=None):
            self.pause_reason = ""

        def __call__(self, endpoint, body):
            raise AssertionError("這個測試不應該真的送出請求")

    import src.stage_two_web as web

    original = web.EvidenceResolver.from_keys

    def spy(**kwargs):
        captured["cache"] = kwargs.get("cache")
        return original(**kwargs)

    monkeypatch.setattr(web, "OpenRouterTransport", Transport)
    monkeypatch.setattr(web.EvidenceResolver, "from_keys", staticmethod(spy))
    bundle = bundle_for("pdf")
    try:
        run_web_review(bundle, ("jev-v1",), 1, tmp_path, {"OPENROUTER_API_KEY": "k"}, simulated=False)
    except Exception:
        pass
    assert captured["cache"] is not None, "預設就要帶快取"

    captured.clear()
    try:
        run_web_review(bundle, ("jev-v1",), 1, tmp_path / "off", {"OPENROUTER_API_KEY": "k"},
                       simulated=False, fulltext_cache=False)
    except Exception:
        pass
    assert captured["cache"] is None, "開關關掉時要真的關掉"
