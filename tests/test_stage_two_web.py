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
    assert {row["status"] for row in outcome["results"]} == {"unverifiable", "completed"}
    assert len(calls) == 2 and csv_data and not replayed
    app.run()
    assert len(calls) == 2
    review = next(button for button in app.button if button.label == "開始／續跑查核")
    review.click().run()
    assert len(calls) == 2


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


# --------------------------------------------------------------------------
# 同時處理多筆：結果必須與逐筆跑完全一樣
# --------------------------------------------------------------------------

MULTI_TITLES = ("Masked training in language models", "Retrieval augmented generation",
                "Sparse attention at scale")


def multi_citation_bundle():
    """三個引用標記、三篇不同被引文獻，才看得出並行有沒有漏筆或串位。"""
    with pymupdf.open() as pdf:
        page = pdf.new_page()
        page.insert_text((72, 72), "The work used masked training [1].")
        page.insert_text((72, 96), "Later studies extended it with retrieval [2] and sparse attention [3].")
        page.insert_text((72, 140), "References")
        for index, title in enumerate(MULTI_TITLES, 1):
            page.insert_text((72, 140 + 24 * index),
                             f'[{index}] A. Writer, "{title}," 2024, doi: 10.5555/fixture-{index}.')
        data = pdf.tobytes()
    converted = convert_document(data, "paper.pdf")
    return json.loads(build_handoff_bundle(converted, extract_whole_paper(converted)).to_json_bytes())


def comparable(outcome):
    """拿掉逐次都會變的欄位（耗時、trace id），只留下判斷內容。"""
    return sorted(
        (row["case"]["pair_id"], row["variant"], row["status"], row["label"],
         (row.get("evidence") or {}).get("basis"), row.get("decision_basis"))
        for row in outcome["results"]
    )


def test_running_several_at_once_gives_the_same_results_as_one_at_a_time(tmp_path):
    bundle = multi_citation_bundle()
    assert len(bundle["ready_pairs"]) == 3
    one, _ = run_web_review(bundle, ("jev-v1", "llm-direct"), 3, tmp_path / "one", {},
                            simulated=True, workers=1)
    many, _ = run_web_review(bundle, ("jev-v1", "llm-direct"), 3, tmp_path / "many", {},
                             simulated=True, workers=4)
    assert comparable(many) == comparable(one)
    assert len(many["results"]) == 6


def test_the_output_keeps_the_original_pair_order_when_running_in_parallel(tmp_path):
    bundle = multi_citation_bundle()
    outcome, _ = run_web_review(bundle, ("jev-v1",), 3, tmp_path, {}, simulated=True, workers=4)
    order = [row["case"]["pair_id"] for row in outcome["results"]]
    assert order == [pair["pair_id"] for pair in bundle["ready_pairs"]]


def test_one_worker_does_not_go_through_the_parallel_driver(tmp_path, monkeypatch):
    """預設值要維持原本的逐筆執行，不可以因為這次改動就默默換掉既有路徑。"""

    def refuse(*args, **kwargs):
        raise AssertionError("workers=1 不應該走並行路徑")

    monkeypatch.setattr("src.stage_two_web.run_cases_concurrently", refuse)
    outcome, _ = run_web_review(multi_citation_bundle(), ("jev-v1",), 3, tmp_path, {},
                                simulated=True, workers=1)
    assert len(outcome["results"]) == 3


def test_more_than_one_worker_actually_goes_through_the_parallel_driver(tmp_path, monkeypatch):
    """沒有這條，把 ``workers > 1`` 的分支拿掉也不會有任何測試變紅。"""
    import src.stage_two_web as web

    real = web.run_cases_concurrently
    seen = []

    def spy(*args, **kwargs):
        seen.append(kwargs["workers"])
        return real(*args, **kwargs)

    monkeypatch.setattr(web, "run_cases_concurrently", spy)
    outcome, _ = run_web_review(multi_citation_bundle(), ("jev-v1",), 3, tmp_path, {},
                                simulated=True, workers=4)
    assert seen == [4]
    assert len(outcome["results"]) == 3


def test_the_default_is_still_one_at_a_time(tmp_path, monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("沒有指定 workers 時不應該走並行路徑")

    monkeypatch.setattr("src.stage_two_web.run_cases_concurrently", refuse)
    outcome, _ = run_web_review(multi_citation_bundle(), ("jev-v1",), 3, tmp_path, {}, simulated=True)
    assert len(outcome["results"]) == 3


def test_changing_the_worker_count_keeps_the_same_batch_and_its_progress(tmp_path):
    """同時筆數不可以寫進 manifest：manifest 指紋決定輸出資料夾，寫進去之後
    只要改一次同時筆數就會變成另一個批次，已經跑完的進度全部作廢。"""
    bundle = multi_citation_bundle()
    run_web_review(bundle, ("jev-v1",), 3, tmp_path, {}, simulated=True, workers=4)
    folders = sorted(path.name for path in tmp_path.iterdir() if path.is_dir())
    second, _ = run_web_review(bundle, ("jev-v1",), 3, tmp_path, {}, simulated=True, workers=1)
    assert sorted(path.name for path in tmp_path.iterdir() if path.is_dir()) == folders
    assert second["summary"]["efficiency"]["resumed"] is True


def test_every_worker_shares_the_same_429_cooldown(tmp_path, monkeypatch):
    """429 的冷卻要跨執行緒共用，否則每條執行緒都得自己先撞一次才知道退讓。

    Crossref／arXiv／Semantic Scholar 走共用的 ScholarRequestSchedule，本來就有
    共用冷卻；這條鎖住的是其餘站台（OpenAlex、Europe PMC 等）那個 dict。
    """
    import src.stage_two_web as web

    cooldown_dicts = []
    real_client = web.RequestsClient

    def spy_client(*args, **kwargs):
        cooldown_dicts.append(kwargs.get("cooldowns"))
        return real_client(*args, **kwargs)

    class OfflineResolver:
        @classmethod
        def from_keys(cls, **kwargs):
            return SimpleNamespace(**kwargs)

    class OfflineProvider:
        """站在 UploadEvidenceProvider 的位置，完全不連網。"""

        def __init__(self, resolver, upload, *, complete_source):
            pass

        def prepare(self, case):
            return PreparedReference(TITLE, DOI, "", "parsed_metadata", "", "", "A. Writer", 2024)

        def retrieve(self, case, reference):
            return SimpleNamespace(basis=EvidenceBasis.TITLE)

    monkeypatch.setattr(web, "RequestsClient", spy_client)
    monkeypatch.setattr(web, "EvidenceResolver", OfflineResolver)
    monkeypatch.setattr(web, "UploadEvidenceProvider", OfflineProvider)
    monkeypatch.setattr(web, "OpenRouterTransport",
                        lambda *args, **kwargs: SimpleNamespace(pause_reason=""))

    outcome, _ = run_web_review(multi_citation_bundle(), ("jev-v1",), 3, tmp_path,
                                {"OPENROUTER_API_KEY": "k"}, simulated=False, workers=3)

    assert len(outcome["results"]) == 3
    assert len(cooldown_dicts) >= 2, "沒有建出多個取證連線"
    assert all(shared is cooldown_dicts[0] for shared in cooldown_dicts), \
        "每條執行緒各有一份 429 冷卻紀錄"
    assert cooldown_dicts[0] == {}


def test_direct_request_reused_across_limits_and_output_roots(tmp_path, monkeypatch):
    calls = []
    simulate = stage_two.simulated_transport

    def capture(endpoint, body):
        calls.append(body)
        response = simulate(endpoint, body)
        response.audit.update(cost_usd=0.01, cost_basis="api_reported")
        return response

    monkeypatch.setattr(stage_two, "simulated_transport", capture)
    bundle = multi_citation_bundle()
    cache = tmp_path / "direct-cache.sqlite3"
    base, _ = run_web_review(bundle, ("llm-direct",), 1, tmp_path / "home", {},
                             simulated=True, direct_cache=cache)
    extended, _ = run_web_review(bundle, ("llm-direct",), 2, tmp_path / "side", {},
                                 simulated=True, direct_cache=cache)
    assert base["summary"]["api"]["known_usd"] == 0.01
    assert extended["summary"]["api"]["known_usd"] == 0.01
    assert extended["summary"]["api"]["reused_model_calls"] == 1
    assert len(calls) == 2
    assert {frozenset(json.loads(body["messages"][1]["content"])) for body in calls} == {
        frozenset({"claim", "title", "reference_number"})
    }
    replay = checked_replay(json.dumps(extended).encode(), bundle)
    assert replay["summary"]["efficiency"] == extended["summary"]["efficiency"]


def test_direct_timeout_never_replays_ambiguous_request(tmp_path, monkeypatch):
    from src.stage_two_models import ApiResponse

    calls = []
    def timeout(endpoint, body):
        calls.append(body)
        return ApiResponse({}, {"trace_id": "timeout", "attempts": [{"http_status": None}]}, "timeout")

    monkeypatch.setattr(stage_two, "simulated_transport", timeout)
    bundle = bundle_for("pdf")
    for root in ("home", "side"):
        out, _ = run_web_review(bundle, ("llm-direct",), 1, tmp_path / root, {}, simulated=True,
                                retry_errors=True, direct_cache=tmp_path / "direct.sqlite3")
        assert out["results"][0]["status"] == "request_unknown"
    assert len(calls) == 1


def test_direct_reservation_survives_interruption_without_duplicate(tmp_path, monkeypatch):
    def interrupted(endpoint, body):
        raise KeyboardInterrupt

    monkeypatch.setattr(stage_two, "simulated_transport", interrupted)
    bundle = bundle_for("pdf")
    cache = tmp_path / "direct.sqlite3"
    first, _ = run_web_review(bundle, ("llm-direct",), 1, tmp_path / "first", {},
                               simulated=True, direct_cache=cache)
    assert not first["results"] and first["summary"]["paused_reason"]

    def must_not_run(endpoint, body):
        pytest.fail("An interrupted request may already have been sent")

    monkeypatch.setattr(stage_two, "simulated_transport", must_not_run)
    second, _ = run_web_review(bundle, ("llm-direct",), 1, tmp_path / "second", {},
                                simulated=True, retry_errors=True, direct_cache=cache)
    assert second["results"][0]["status"] == "request_unknown"
    assert second["summary"]["direct_requests_unconfirmed"] == 1


def test_direct_cache_path_survives_reconnect_and_page_switch():
    from src.stage_two_web import direct_cache_path

    session, home_url = {}, {}
    path = direct_cache_path(session, home_url)
    assert direct_cache_path({}, home_url) == path
    sidebar_url = {}
    assert direct_cache_path(session, sidebar_url) == path
    assert sidebar_url["direct_review"] == home_url["direct_review"]
    invalid_url = {"direct_review": "../../unrelated"}
    assert direct_cache_path({}, invalid_url) != path
    assert len(invalid_url["direct_review"]) == 32
