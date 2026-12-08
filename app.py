"""Minimal Streamlit shell for the citation-verification prototype."""

from __future__ import annotations

import json
import os
from html import escape
from pathlib import Path
from uuid import uuid4

import streamlit as st
from streamlit.errors import StreamlitSecretNotFoundError

from dataclasses import dataclass, replace

from src.citation_parser import CitationParseError
from src.document_conversion import ConversionError, convert_document
from src.fulltext_sources import FullTextFetcher, ManualUpload
from src.handoff_bundle import HandoffValidationError, build_handoff_bundle
from src.hybrid_retrieval import HybridRetriever
from src.parallel_review import DEFAULT_WORKERS, MAX_WORKERS
from src.sticky_default import follow_suggestion
from src.result_table import (
    build_result_rows, filter_rows, highlight_marker, rows_to_csv_bytes,
)
from src.results_dashboard import (
    CATEGORIES, CATEGORY_DEFINITIONS, UNVERIFIABLE, classify_results, count_categories,
    unverifiable_reasons,
)
from src.stage_two_web import direct_cache_path, run_pasted_direct, run_web_review
from src.stage_two_models import OpenRouterTransport
from src.whole_paper import extract_whole_paper
from src.jev_adapter import OpenRouterJevAdapter
from src.mock_adapters import MockJevAdapter, MockReferenceLookupAdapter
from src.mock_data import MOCK_CLAIM, MOCK_REFERENCES
from src.pairing import build_pairing_outcome
from src.pipeline import run_method_a_pipeline
from src.reference_parser import parse_reference_list
from src.presentation import (
    build_output_dataframe,
    dataframe_to_csv_bytes,
    style_output_dataframe,
    summarize_shared_claims,
)
from src.reference_lookup import SCHOLAR_REQUEST_SCHEDULE, ReferenceLookupAdapter, RequestsClient
from src.schemas import AnalysisRow, CitationPair, DirectJudgment, ReferenceMatchStatus
from src.source_evidence import EvidenceResolver
from src.validation import IssueSeverity, validate_required_inputs


# 轉檔那一層支援的副檔名（見 FullTextFetcher.fetch_upload）。少列一個，使用者就
# 會傳進一個必定失敗的檔案，所以這份清單要跟著那邊一起改。
MANUAL_UPLOAD_TYPES = ["pdf", "html", "htm", "xml", "nxml", "jats", "md", "markdown", "txt"]

# 待查核論文只收 PDF 與 DOCX（docs/document-handoff-v1.md 第 9 行的上傳契約）。
# 上限同樣照那份契約的 30 MiB；示意圖上的 200MB 是 Streamlit 的預設字樣，
# 真要放寬得先改契約，不然第一人的解析層收到的檔案會超出它驗收過的範圍。
PAPER_UPLOAD_TYPES = ["pdf", "docx"]
PAPER_UPLOAD_MB = 30

# 結果頁四個類別的顏色。沿用既有結果表的支持分級配色，一頁不要有兩種綠。
CATEGORY_TONES = {
    "總計": ("#F2F4F7", "#17243B"),
    "正確": ("#E8F5E9", "#1B5E20"),
    "錯誤": ("#FDECEC", "#B42318"),
    "確定支持": ("#E8F5E9", "#1B5E20"),
    "輕微錯誤": ("#FFF3E0", "#A65300"),
    "嚴重錯誤": ("#FDECEC", "#B42318"),
    "無法查核": ("#F2F4F7", "#475467"),
}

CATEGORY_TONES.update({
    "支持": CATEGORY_TONES["確定支持"],
    "不確定": CATEGORY_TONES["輕微錯誤"],
    "不支持": CATEGORY_TONES["嚴重錯誤"],
})


st.set_page_config(
    page_title="未獲來源支持引用偵測系統",
    page_icon="🔎",
    layout="wide",
)


def initialize_state() -> None:
    st.session_state.setdefault("claim_text", MOCK_CLAIM)
    st.session_state.setdefault("reference_text", MOCK_REFERENCES)
    st.session_state.setdefault("show_results", False)
    st.session_state.setdefault("analysis_rows", [])
    st.session_state.setdefault("result_issues", [])
    st.session_state.setdefault("result_mode", "")
    st.session_state.setdefault("reference_cooldowns", {})
    st.session_state.setdefault("scholar_abstracts", {})
    st.session_state.setdefault("use_mock_pipeline", True)
    st.session_state.setdefault("use_evidence_layer", True)
    st.session_state.setdefault("manual_round", 0)
    st.session_state.setdefault("manual_upload_plan", {})
    st.session_state.setdefault("paper_round", 0)
    st.session_state.setdefault("paper_extraction", None)
    st.session_state.setdefault("paper_bundle", None)
    st.session_state.setdefault("paper_name", "")
    st.session_state.setdefault("paper_file_id", "")
    st.session_state.setdefault("paper_error", "")
    st.session_state.setdefault("paper_review", None)
    st.session_state.setdefault("paper_original_claims", {})


def clear_form() -> None:
    st.session_state.claim_text = ""
    st.session_state.reference_text = ""
    # 上傳的檔案也要一起清掉：清除代表要換一篇論文，而別篇論文的 ref [3] 是另一份
    # 文獻。留著只會把上一篇的全文指給這一篇，結果是假的「引用與來源不符」。
    # file_uploader 的 key 是唯讀的（指派會丟 StreamlitValueAssignmentNotAllowedError），
    # 所以換一個 key 讓它重新長出來。
    st.session_state.manual_round += 1
    st.session_state.manual_upload_plan = {}
    # 待查核論文也要一起清掉，理由同上：留著上一篇的擷取結果與查核結果，畫面會
    # 把別篇論文的配對當成這一篇的。
    st.session_state.paper_round += 1
    st.session_state.paper_extraction = None
    st.session_state.paper_bundle = None
    st.session_state.paper_name = ""
    st.session_state.paper_file_id = ""
    st.session_state.paper_error = ""
    st.session_state.paper_review = None
    st.session_state.paper_original_claims = {}
    st.session_state.show_results = False
    st.session_state.analysis_rows = []
    st.session_state.result_issues = []
    st.session_state.result_mode = ""


def read_api_key(name: str) -> str:
    try:
        value = st.secrets.get(name, "")
    except StreamlitSecretNotFoundError:
        return ""
    return value.strip() if isinstance(value, str) else ""


def manual_ref_key(item) -> str:
    """每個上傳檔案自己的編號輸入框。

    用 ``file_id`` 而不是順序：拿掉清單中間一個檔案時，用順序當鍵會讓後面每個
    檔案的編號往前錯一格，等於把別篇論文的全文指給這一條 ref。
    """

    return f"manual_ref_{getattr(item, 'file_id', None) or item.name}"


@dataclass(frozen=True, slots=True)
class UploadPlan:
    """哪些上傳檔案會被使用，以及其他檔案為什麼不被使用。"""

    uploads: dict[int, ManualUpload]
    bound: dict[int, str]              # ref 編號 -> 它目前對應的書目原文
    problems: list[str]
    # 要寫回 session state 的綁定：檔案 -> (ref 編號, 當時那條書目的原文)。
    # **被拒絕的檔案要保留它原本的綁定**，不可以只收這次通過的。只收通過的話，
    # 下一個 rerun 查不到舊綁定就等於沒綁過，檢查整個跳過、檔案被重新綁到新書目——
    # 而「按下開始比對」本身就是下一個 rerun，所以拒絕根本擋不到那一次分析。
    keep: dict[str, tuple[int, str]]


def assign_manual_uploads(items, reference_text: str) -> UploadPlan:
    """把上傳的檔案配到使用者填的 ref 編號上，並檢查那個編號現在指的是哪一篇。

    編號留 0 代表還沒指定，不送進比對。另外擋三件事，每一件都會讓系統拿**別篇
    論文**的全文去比對，產生假的「引用與來源不符」：

    1. 同一個編號被指定給兩個檔案 → 兩個都不用。誰贏都只是猜的。
    2. 編號不在目前的參考文獻清單裡（打錯字、清單還沒貼）→ 不用。
       原本這種情況完全沒有提示，畫面還會寫「比對時會使用」，其實整份沒作用。
    3. 檔案綁定的那條書目**換內容了**（換了一篇論文卻沒按「清除」）→ 不用。
       這是最危險的一種：ref [1] 還在，但已經是另一份文獻了。
    """

    entries = parse_reference_list(reference_text)
    previous = st.session_state.get("manual_bound_refs") or {}
    uploads: dict[int, ManualUpload] = {}
    bound: dict[int, str] = {}
    problems: list[str] = []
    keep: dict[str, tuple[int, str]] = {}

    chosen = [(item, int(st.session_state.get(manual_ref_key(item), 0) or 0))
              for item in items]
    chosen = [(item, number) for item, number in chosen if number > 0]

    # 撞號先判，而且要判在「編號存不存在」之前：兩個檔案搶同一個編號是使用者的
    # 指定本身有問題，不會因為那個編號剛好不在清單裡就不算。
    picked = [number for _, number in chosen]
    clashes = {number for number in picked if picked.count(number) > 1}
    for number in sorted(clashes):
        problems.append(f"ref [{number}] 被指定給一個以上的檔案，這一條的上傳全部不使用。")

    for item, number in chosen:
        key = manual_ref_key(item)
        was = previous.get(key)
        if was is not None:
            # 預設留著舊綁定。被拒絕的檔案如果不留，下一個 rerun 就查不到綁定，
            # 檢查會整個跳過、檔案被重新綁到新書目。
            keep[key] = (int(was[0]), str(was[1]))
        if number in clashes:
            continue
        entry = entries.get(number)
        if entry is None:
            problems.append(
                f"ref [{number}]（{item.name}）不在目前的參考文獻清單裡，這個檔案不會被使用。")
            continue
        # 使用者自己把檔案改配到另一個編號，是刻意的指定，重新綁定就好。
        # 只有「編號沒變、那條書目的內容變了」才是換了一篇論文卻沒按「清除」。
        if was is not None and int(was[0]) == number and str(was[1]) != entry.raw_text:
            problems.append(
                f"ref [{number}] 的書目換了內容，{item.name} 不會被使用。"
                "確認這個檔案對應的還是同一篇文獻之後，把編號改一次（或重新上傳檔案）"
                "就會重新綁定；要整批重來請按「清除」。")
            continue
        uploads[number] = ManualUpload(name=item.name, data=item.getvalue(), label=item.name)
        bound[number] = entry.raw_text
        keep[key] = (number, entry.raw_text)
    return UploadPlan(uploads=uploads, bound=bound, problems=problems, keep=keep)


def collect_manual_uploads() -> dict[int, ManualUpload]:
    return st.session_state.get("manual_upload_plan") or {}


def build_evidence_resolver() -> EvidenceResolver:
    """取全文 → 退摘要 的單一入口，手動上傳優先（現行架構第 3 點）。"""

    reference_adapter = build_reference_adapter()
    return EvidenceResolver(
        FullTextFetcher(openalex_key=read_api_key("OPENALEX_API_KEY")),
        reference_adapter,
        manual_uploads=collect_manual_uploads(),
    )


def build_reference_adapter() -> ReferenceLookupAdapter:
    return ReferenceLookupAdapter(
        s2_key=read_api_key("S2_API_KEY"),
        openalex_key=read_api_key("OPENALEX_API_KEY"),
        http=RequestsClient(
            cooldowns=st.session_state.reference_cooldowns,
            scholar_schedule=SCHOLAR_REQUEST_SCHEDULE,
            request_source=os.environ.get("CITATION_REQUEST_SOURCE", "streamlit-app"),
        ),
        scholar_cache=st.session_state.scholar_abstracts,
    )


def analyze_pairs(pairs: list[CitationPair]) -> tuple[list[AnalysisRow], str]:
    simulated = st.session_state.use_mock_pipeline
    api_key = "" if simulated else read_api_key("OPENROUTER_API_KEY")
    if not simulated and not api_key:
        return [AnalysisRow(pair=pair) for pair in pairs], "missing_key"
    session_cache = direct_cache_path(st.session_state, st.query_params)
    direct = run_pasted_direct(pairs, paper_review_folder() / "pasted",
                               {"OPENROUTER_API_KEY": api_key}, simulated=simulated,
                               direct_cache=session_cache,
                               retry_errors=st.session_state.get("retry_direct_errors", False))
    if simulated:
        rows = run_method_a_pipeline(pairs, MockReferenceLookupAdapter(), MockJevAdapter())
        return _attach_direct_rows(rows, direct), "mock"

    jev_adapter = OpenRouterJevAdapter(
        api_key, include_evidence_excerpt=True, resolve_abstract_title=True,
    )
    if st.session_state.use_evidence_layer:
        # 方法 A 的內容證據由現有取證層準備。
        rows = run_method_a_pipeline(
            pairs, None, jev_adapter, evidence_resolver=build_evidence_resolver(),
            fulltext_retriever=HybridRetriever(OpenRouterTransport(api_key)),
            retrieval_scope=session_cache.parent.name,
        )
    else:
        # 關掉取證層時走原本的分階段查摘要，手動上傳不會生效
        rows = run_method_a_pipeline(pairs, build_reference_adapter(), jev_adapter)
    return _attach_direct_rows(rows, direct), "jev"


def _attach_direct_rows(rows, records):
    updated = []
    for row in rows:
        record = records.get(row.pair.pair_id) or {}
        result = record.get("model_result") or {}
        api = result.get("api") or {}
        status = record.get("status")
        text = {"completed": "完成", "api_error": "API 失敗", "review_required": "配對待核對",
                "missing_title": "缺少篇名", "identity_conflict": "書目身分衝突",
                "input_limit": "輸入超過上限", "request_unknown": "請求結果未確認"}.get(status, "尚未執行")
        if record.get("error"):
            text += "：" + record["error"]
        direct = DirectJudgment(
            text, api.get("model", ""), api.get("request_id", ""),
            raw_score=result.get("raw_score"),
            classification=record.get("label") or "",
            title=(result.get("input") or {}).get("title", ""), audit=api,
        )
        updated.append(replace(row, direct_judgment=direct))
    return updated


def _store_paper(name, file_id, outcome, bundle, error) -> None:
    """把一次擷取的結果一次寫完。

    ⚠️ 包含 ``paper_file_id`` 這個「這個檔案處理過了」的記號。**一定要等事情做完
    才寫**：先寫記號再做事的話，只要那次 script run 中途被取消（Streamlit 在收到
    新的 rerun 時會把進行中的那次砍掉），記號留著、結果沒寫進去，之後每一次
    rerun 都會因為記號相符而跳過重試，畫面就永遠停在「收到檔案但沒有擷取結果」。
    """

    st.session_state.paper_name = name
    st.session_state.paper_file_id = file_id
    st.session_state.paper_extraction = outcome
    st.session_state.paper_bundle = bundle
    st.session_state.paper_error = error
    # 換了論文就不可以留著上一篇的查核結果，否則結果區會把別篇的配對當成這一篇的。
    st.session_state.paper_review = None


def extract_uploaded_paper(item) -> None:
    """上傳後立刻轉檔、擷取引用與參考文獻，結果放進 session state。

    失敗一律留下原因並把擷取結果清空，不可以留著上一篇的配對——那會讓畫面把
    別篇論文的引用當成這一篇的。
    """

    file_id = getattr(item, "file_id", "") or item.name
    try:
        with st.spinner("正在擷取引用與參考文獻，請稍候。"):
            converted = convert_document(item.getvalue(), item.name)
            outcome = extract_whole_paper(converted)
            bundle = build_handoff_bundle(converted, outcome)
    except Exception as error:
        # 這裡攔所有例外，而且一定要留下講得出口的訊息。只攔幾種已知型別、或把
        # 空字串寫進 paper_error 的話，畫面會變成「沒有擷取結果、沒有錯誤訊息、
        # 按鈕按不下去」，使用者完全看不出發生什麼事。
        code = getattr(error, "code", "")
        detail = str(error).strip() or "沒有附帶訊息"
        _store_paper(item.name, file_id, None, None,
                     f"{detail}（{type(error).__name__}{'：' + code if code else ''}）")
        return
    _store_paper(item.name, file_id, outcome, bundle, "")


def run_pasted_review() -> None:
    """舊版的貼上輸入流程。行為完全不變，只是從按鈕裡抽出來成為一支函式。"""

    input_issues = validate_required_inputs(
        st.session_state.claim_text,
        st.session_state.reference_text,
    )
    if input_issues:
        for issue in input_issues:
            st.error(issue.message)
        st.session_state.show_results = False
        return
    try:
        outcome = build_pairing_outcome(
            st.session_state.claim_text,
            st.session_state.reference_text,
        )
    except CitationParseError as error:
        st.error(str(error))
        st.session_state.show_results = False
        return
    with st.spinner("正在比對引用，請稍候。"):
        rows, result_mode = analyze_pairs(outcome.pairs)
    st.session_state.analysis_rows = rows
    st.session_state.result_mode = result_mode
    st.session_state.result_issues = outcome.issues
    st.session_state.show_results = True


def paper_review_folder():
    token = st.session_state.get("paper_token")
    if not token:
        token = uuid4().hex
        st.session_state.paper_token = token
    return Path("output") / "whole-paper-web" / token


def run_paper_review(bundle, simulated: bool, request_cap=None, batch: int | None = None,
                     workers: int = DEFAULT_WORKERS):
    """跑整篇論文的查核。兩條判斷路徑都跑。

    ``batch`` 是這一次要跑幾筆（依原配對順序）。整篇一次跑完動輒十幾分鐘，
    先跑少量確認流程正確再跑完，省時間也省錢。沒跑到的部分會在結果頁的
    「無法查核」原因分布裡記成「尚未執行」，按一次續跑就會接著做。

    ``workers`` 是同時處理幾筆。時間幾乎都花在等外部回應（書目、全文、模型），
    這些等待彼此無關，所以同時跑幾筆就省下幾倍的等待時間。請求間隔與各站的
    速率限制不變（見 ``src/parallel_review.py``）。
    """

    config = {} if simulated else {
        name: read_api_key(name) for name in ("OPENROUTER_API_KEY", "OPENALEX_API_KEY", "S2_API_KEY")
    }
    # 切句統一由 _from_batch 處理；介面只保留原始交接資料供顯示與 CSV 核對。
    payload = json.loads(bundle.to_json_bytes())
    bar = st.progress(0.0, text="正在準備比對")
    try:
        outcome, _ = run_web_review(
            payload, ("jev-v1", "llm-direct"), max(1, batch or len(bundle.ready_pairs)),
            paper_review_folder(), config, simulated=simulated, request_cap=request_cap,
            workers=workers, direct_cache=direct_cache_path(st.session_state, st.query_params),
            retry_direct_errors=st.session_state.get("retry_direct_errors", False),
            progress=lambda done, total: bar.progress(done / total, text=f"已處理 {done}／{total} 筆"),
        )
    finally:
        # 出錯時也要把進度條收掉。留著一條停在「正在準備比對」的進度條，
        # 使用者會以為是卡住而不是失敗，不會去看下面的錯誤訊息。
        bar.empty()
    original_claims = {pair["pair_id"]: pair["claim_text"] for pair in payload["ready_pairs"]}
    originals = {
        case["pair_id"]: original_claims[case["pair_id"]]
        for case in outcome["cases"]
        if case["pair_id"] in original_claims
        and case["claim_text"] != original_claims[case["pair_id"]]
    }
    st.session_state.paper_original_claims = originals
    if originals:
        st.caption(f"{len(originals)} 筆引用來自「一句引多篇」的句子，"
                   "已改成只比對該筆負責的子句；逐筆表會同時顯示原句。")
    return outcome


def category_cards(cards) -> None:
    """Four summary cards; detailed results retain their original categories."""

    columns = st.columns(len(cards))
    for column, (label, value, share) in zip(columns, cards):
        background, foreground = CATEGORY_TONES.get(label, CATEGORY_TONES["總計"])
        percent = "" if label == "總計" else f"{share}%"
        with column:
            st.markdown(
                f'<div style="background:{background};border-radius:12px;padding:18px 12px;'
                f'text-align:center;min-height:126px">'
                f'<div style="font-size:2.4rem;font-weight:700;color:{foreground};line-height:1.2">'
                f'{int(value)}</div>'
                f'<div style="color:{foreground};margin-top:6px;font-weight:600">{escape(label)}</div>'
                f'<div style="color:#667085;margin-top:4px;font-size:0.85rem">{percent}</div></div>',
                unsafe_allow_html=True,
            )


def result_table(rows) -> None:
    """逐筆表四欄：判斷結果、引用句、被引文獻、來源證據。"""

    if not rows:
        st.caption("這一類沒有資料。")
        return
    cells = []
    for row in rows:
        tone = CATEGORY_TONES.get(row["判斷結果"], CATEGORY_TONES["總計"])
        badge = (f'<span style="background:{tone[0]};color:{tone[1]};padding:2px 8px;'
                 f'border-radius:10px;font-weight:600;white-space:nowrap">'
                 f'{escape(row["判斷結果"])}</span>')
        detail = f'分數 {escape(row["分數"]) if row["分數"] else "—"}'
        if row["判斷結果"] == UNVERIFIABLE:
            detail = f'原因：{escape(row["原因"])}'
        elif row["依據"]:
            detail += f'<br>依據：{escape(row["依據"])}'
        if row.get("錯誤詳情"):
            detail += f'<br>{escape(row["錯誤詳情"])}'
        reference = escape(row["被引文獻"])
        if row.get("實際送出篇名"):
            reference += f'<br>判斷用篇名：{escape(row["實際送出篇名"])}'
        if row["連結"]:
            reference += (f'<br><a href="{escape(row["連結"], quote=True)}" target="_blank"'
                          f' rel="noopener noreferrer">連結 ↗</a>')
        evidence = ("篇名直接判斷" if "模型分類" in row else escape(row["來源證據"])) or '<span style="color:#98A2B3">沒有可比對的來源文本</span>'
        claim_cell = (f'<div style="color:#101828;font-weight:700">'
                      f'送進比對：{highlight_marker(row["引用句"], row["引用標記"])}</div>')
        if row.get("原句"):
            # 一句多篇被切過，原句一定要並陳，人工才查得出切點對不對。
            claim_cell += (f'<div style="color:#101828;font-size:0.9rem;margin-top:8px">'
                           f'原句：{highlight_marker(row["原句"], row["引用標記"])}</div>')
        cells.append(
            f'<tr style="border-top:1px solid #E4E7EC;vertical-align:top">'
            f'<td style="padding:10px 12px;width:14%">{badge}'
            f'<div style="color:#667085;font-size:0.82rem;margin-top:6px">{detail}</div></td>'
            f'<td style="padding:10px 12px;width:28%">{claim_cell}</td>'
            f'<td style="padding:10px 12px;width:26%">{reference}</td>'
            f'<td style="padding:10px 12px;width:32%">{evidence}</td></tr>'
        )
    header = "".join(
        f'<th style="padding:8px 12px;text-align:left;color:#475467">{name}</th>'
        for name in ("判斷結果", "引用句", "被引文獻", "來源證據")
    )
    st.markdown(
        f'<table style="width:100%;border-collapse:collapse;font-size:0.9rem">'
        f"<thead><tr>{header}</tr></thead><tbody>{''.join(cells)}</tbody></table>",
        unsafe_allow_html=True,
    )


initialize_state()

st.title("未獲來源支持引用偵測系統")
st.caption("上傳論文全文（格式限定 PDF、DOCX）")

_extracted = st.session_state.paper_extraction is not None
_compared = st.session_state.paper_review is not None
st.progress(
    0.60 if _compared else (0.40 if _extracted else 0.20),
    text=("輸入 → 擷取引用 ✓ → 比對 ✓ → 結果 → 下載" if _compared
          else "輸入 → 擷取引用 ✓ → 比對 → 結果 → 下載" if _extracted
          else "輸入 → 擷取引用 → 比對 → 結果 → 下載"),
)

with st.container(border=True):
    st.subheader("輸入資料")
    use_mock_pipeline = st.toggle(
        "開發測試模式：使用 mock 摘要與 Jev 結果",
        key="use_mock_pipeline",
        help="此模式不會呼叫外部 API；結果只用來測試串接與畫面。",
    )
    if not use_mock_pipeline:
        st.caption("方法 A 會將引用句及清理後的被引文獻正文分批送往 OpenRouter 取證。"
                   "請僅上傳可交由外部服務處理的被引全文。方法 B 只送引用句與被引文獻篇名。")
    paper = st.file_uploader(
        "① 上傳論文全文",
        type=PAPER_UPLOAD_TYPES,
        accept_multiple_files=False,
        key=f"paper_file_{st.session_state.paper_round}",
        max_upload_size=PAPER_UPLOAD_MB,
        help=f"一次上傳一篇。限 PDF、DOCX，單檔 {PAPER_UPLOAD_MB} MB 以下。"
             "上傳後系統自動擷取引用句與參考文獻。",
    )
    # 比 file_id 不比檔名。兩篇不同的論文都叫 paper.pdf 是很常見的事，比檔名會讓
    # 畫面繼續顯示上一篇的擷取結果與判斷結果，而上傳框顯示的是新的那一篇。
    if paper is not None and (getattr(paper, "file_id", "") or paper.name) != st.session_state.paper_file_id:
        extract_uploaded_paper(paper)
    elif paper is None and st.session_state.paper_name:
        st.session_state.paper_name = ""
        st.session_state.paper_file_id = ""
        st.session_state.paper_extraction = None
        st.session_state.paper_bundle = None
        st.session_state.paper_error = ""
        st.session_state.paper_review = None
    if st.session_state.paper_error:
        st.error(f"這個檔案讀不出來：{st.session_state.paper_error}")
    elif st.session_state.paper_name and st.session_state.paper_extraction is None:
        # 不該發生，但真的發生時要講出來，不要只留一顆灰掉的按鈕。
        st.error(f"「{st.session_state.paper_name}」已收到，但沒有產生擷取結果，也沒有錯誤訊息。"
                 "請按「清除」後重新上傳；若重試仍然如此，請看 Manage app 的 log。")

    with st.expander("② 手動上傳被引文獻（備援，可不填）"):
        st.toggle(
            "自動取得被引文獻全文（取不到退摘要）",
            key="use_evidence_layer",
            help="關掉會退回只查摘要的舊流程，手動上傳也不會生效。",
        )
        if not st.session_state.use_evidence_layer:
            st.warning("自動取全文已關閉，這一區上傳的檔案不會被使用。")
        st.caption(
            "系統取不到全文的文獻（付費牆、掃描檔、查不到），可以自己上傳。"
            f"支援 {'、'.join(MANUAL_UPLOAD_TYPES)}。"
            "有上傳的那一條 ref 直接用你的檔案，不再連網找；檔案轉不出內容時會照常"
            "走自動流程，原因寫在結果表的「摘要查詢紀錄」。\n\n"
            "⚠️ 要上傳**完整全文**。出版社的付費牆頁面、只抄一段的筆記都會被擋下來"
            "（轉出來不到 1000 字就不算全文），因為那種內容會讓系統給出看起來有憑有據、"
            "其實是假的「不支持」。"
        )
        uploads = st.file_uploader(
            "被引文獻檔案",
            type=MANUAL_UPLOAD_TYPES,
            accept_multiple_files=True,
            key=f"manual_files_{st.session_state.manual_round}",
        )
        if uploads:
            st.caption("指定每個檔案對應的 ref 編號。留 0 表示這次不使用這個檔案。")
            for item in uploads:
                name_column, number_column = st.columns([4, 1])
                name_column.text(f"{item.name}（{item.size:,} bytes）")
                number_column.number_input(
                    "ref 編號", min_value=0, step=1, key=manual_ref_key(item),
                    label_visibility="collapsed",
                )
        plan = assign_manual_uploads(uploads or [], st.session_state.reference_text)
        st.session_state.manual_upload_plan = plan.uploads
        st.session_state.manual_bound_refs = plan.keep
        for problem in plan.problems:
            st.error(problem)
        st.info("⚠️ 這一區目前只對下方「舊版輸入」的貼上流程生效，**不會**套用到上傳的論文。"
                "上傳論文要補全文，請改用側邊欄的整篇論文頁。")
        if plan.uploads and st.session_state.use_evidence_layer:
            # 把檔案會被當成「哪一篇文獻」寫出來。只印編號的話，換了一篇論文卻沒按
            # 「清除」時，畫面看起來一切正常，實際上拿的是上一篇的全文。
            st.success("比對時會使用：")
            for number in sorted(plan.uploads):
                st.caption(f"[{number}] {plan.uploads[number].name} → {plan.bound[number]}")

    # 舊版的貼上輸入。示意圖把這兩個文字框從主流程拿掉了，但手動上傳被引文獻的
    # ref 編號綁定目前仍靠這份清單（src/app 的 assign_manual_uploads），所以先收進
    # 摺疊區保留，不刪。要真的拿掉，把這個 expander 連同 claim_text／reference_text
    # 的狀態一起移除即可。
    with st.expander("舊版輸入：直接貼上段落與參考文獻（手動上傳的 ref 編號以這份清單為準）"):
        st.text_area(
            "① 欲比對的段落",
            key="claim_text",
            height=140,
            help="請貼上含有 IEEE 文內引用編號（例如 [79]）的段落。",
        )
        st.text_area(
            "② 參考文獻清單（ref）",
            key="reference_text",
            height=260,
            help="請貼上論文最後的參考文獻清單，不用先挑選。",
        )

    paper_outcome = st.session_state.paper_extraction
    paper_bundle = st.session_state.paper_bundle
    ready_count = len(paper_bundle.ready_pairs) if paper_bundle is not None else 0
    if paper_outcome is not None:
        st.divider()
        st.subheader("擷取結果")
        reference_count = len(paper_outcome.references)
        if reference_count and ready_count:
            st.success(f"擷取完成：共擷取出 **{reference_count} 筆參考文獻**、**{ready_count} 筆引用配對**")
        elif reference_count:
            # 書目有抓到、只是正文的引用標記配不到它們。把使用者導去「確認檔案」
            # 會讓他一直換檔，真正的問題在配對。
            st.warning(f"擷取到 {reference_count} 筆參考文獻，但沒有任何引用標記配得到它們，"
                       "所以沒有可以比對的配對。請看下面的擷取清單確認編號或作者年份是否解析正確。")
        else:
            st.warning("未擷取到參考文獻，請確認檔案。")
        left_metric, right_metric = st.columns(2)
        left_metric.metric("參考文獻", f"{reference_count} 筆",
                           help="論文最後參考文獻清單解析出的筆數。")
        right_metric.metric("引用配對", f"{ready_count} 筆",
                            help="一個引用句 × 一篇被引文獻＝一筆，之後逐筆比對。"
                                 "只算配對到唯一書目的，配對不唯一的列在下面。")
        review_count = len(paper_bundle.review_pairs) if paper_bundle is not None else 0
        if review_count:
            st.caption(f"另有 {review_count} 筆引用的配對不唯一（同一個標記對到多筆書目，或認不出書目），"
                       "不送去比對，也不計入上面的引用配對筆數。")
        with st.expander(f"查看擷取清單（{reference_count} 筆參考文獻）"):
            if paper_outcome.references:
                st.dataframe(
                    [{"ref ID": ref.ref_id, "篇名": ref.title, "參考文獻": ref.raw_text}
                     for ref in paper_outcome.references],
                    hide_index=True, width="stretch",
                )
            else:
                st.info("這份檔案沒有解析出參考文獻條目。")

    # 只要選了檔案就一律走上傳流程。少了這個判斷，檔案讀不出來時按鈕會掉回舊版
    # 貼上流程，拿 demo 用的 MOCK 文字跑出一份看起來正常、其實跟上傳的論文無關的結果。
    paper_selected = bool(st.session_state.paper_name)
    # 一次跑完整篇動輒十幾分鐘（實測每篇被引文獻取證約 48 秒），所以把筆數選項
    # 留給使用者。預設少量，確認流程正確再跑完剩下的。
    batch = ready_count
    if paper_selected and ready_count > 1:
        batch = int(st.number_input(
            "本次查核幾筆（依配對順序，其餘可之後續跑）",
            min_value=1, max_value=ready_count, value=min(5, ready_count), step=1,
            key="paper_batch_size",
            help="整篇一次跑完動輒十幾分鐘。先跑少量確認流程正確，再跑完剩下的。"))
        if batch < ready_count:
            st.caption(f"這次只跑前 {batch} 筆，剩下 {ready_count - batch} 筆會記成「尚未執行」，"
                       "調高筆數後再按一次「開始比對」就會接著做。"
                       "已抓過的全文有快取，續跑不會重抓。")

    # 同時處理幾筆。時間幾乎都在等外部回應（書目、全文、模型各自的往返），
    # 一筆一筆排隊等於把所有等待相加；實測一篇 69 筆配對的論文要十分鐘。
    workers = DEFAULT_WORKERS
    if paper_selected and ready_count > 1:
        workers = int(st.number_input(
            "同時處理幾筆", min_value=1, max_value=MAX_WORKERS, value=DEFAULT_WORKERS, step=1,
            key="paper_workers",
            help="省下的主要是等判斷模型回答的時間（實測約 2.9 倍）。"
                 "取證幾乎壓不下去，它卡在 Crossref 與 arXiv 的站方間隔。"
                 "書目查詢、全文下載、判斷模型三處的請求間隔都是跨執行緒共用的，"
                 "所以請求速率不變，不會因此被限流。填 1 就是一筆一筆跑。"))

    request_cap = None
    if paper_selected and ready_count and not st.session_state.use_mock_pipeline:
        suggested = batch * 3 * 3
        # key 一定要給：沒有 key 時 value 一變就是新 widget，使用者填的上限會被
        # 系統建議值靜默蓋掉，而這是真實模式唯一的費用煞車。
        # 但有了 key，value= 就只在第一次有效，所以上限要自己跟著筆數走——
        # 否則把筆數從 5 調到 69 之後，上限還停在 45，跑到第十幾筆就被自己的
        # 煞車擋下來，畫面只說「請求上限已達」，看不出是筆數沒帶上去。
        follow_suggestion(st.session_state, "paper_request_cap", suggested)
        entered = int(st.number_input("本次模型 HTTP 請求上限（含重試，0 表示不限）",
                                      min_value=0, value=suggested, step=10,
                                      key="paper_request_cap"))
        request_cap = entered or None
        st.caption(f"這次會跑 {batch} 筆，兩種判斷方法都跑。"
                   "達到上限會停下並保存進度，可以再按一次續跑。填 0 等於沒有費用上限。")
        if request_cap and request_cap < suggested:
            st.warning(f"上限 {request_cap} 低於這 {batch} 筆的概估需求 {suggested}，"
                       "會跑到一半停下來。進度會保存，可以再按一次續跑。")

    if not st.session_state.use_mock_pipeline:
        st.checkbox("重試方法 B 已確認失敗的請求", key="retry_direct_errors")
    start_label = f"開始比對（{batch} 筆）" if paper_selected else "開始比對"
    # 舊流程不擋按鈕：擋了的話 validate_required_inputs 的「請先貼上欲比對的段落」
    # 永遠不會出現，使用者只看到一顆按不下去的按鈕，不知道少了什麼。
    can_start = ready_count > 0 if paper_selected else True
    left, right = st.columns([1, 1])
    with left:
        st.button("清除", on_click=clear_form, width="stretch")
    with right:
        if st.button(start_label, type="primary", width="stretch", disabled=not can_start):
            if paper_selected:
                # 上傳論文走整篇流程；兩種方法共用配對與引用句。
                try:
                    st.session_state.paper_review = run_paper_review(
                        paper_bundle, st.session_state.use_mock_pipeline, request_cap, batch,
                        workers,
                    )
                except (ValueError, OSError) as error:
                    st.session_state.paper_review = None
                    st.error(str(error))
            else:
                run_pasted_review()

_review = st.session_state.paper_review
if _review is not None:
    _outcome = st.session_state.paper_extraction
    _bundle = st.session_state.paper_bundle
    _total = len(_bundle.ready_pairs)
    st.divider()
    with st.container(border=True):
        heading, download = st.columns([4, 1])
        with heading:
            st.subheader("摘要")
            st.caption(f"{st.session_state.paper_name} · {len(_outcome.references)} 筆參考文獻"
                       f" · {_total} 筆引用配對")
        _simulated = bool((_review.get("manifest") or {}).get("simulated"))
        if _simulated:
            st.warning("開發測試模式：以下分類來自模擬回應，不是真實判斷結果。")
        # 半途停下（限流、額度用完、中斷）也會照常匯出結果。不講的話，一組看起來
        # 完整的百分比其實只跑了一部分。
        _paused = (_review.get("summary") or {}).get("paused_reason")
        if _paused:
            st.warning(f"這一批沒有跑完：{_paused} 已保存進度，可以再按一次「開始比對」續跑。")
        _methods = (_review.get("manifest") or {}).get("variants") or list(dict.fromkeys(
            row["variant"] for row in _review["results"] if row.get("variant")))
        _method = st.radio("判斷方法", _methods, horizontal=True, key="paper_method",
                           help="方法 A（jev-*）比對取回來的全文或摘要；"
                                "方法 B（llm-direct）目前只拿到引用句與篇名。") \
            if len(_methods) > 1 else (_methods[0] if _methods else "")
        _direct = _method == "llm-direct"
        if _direct:
            st.caption("方法 B 依引用句與被引文獻篇名給出支持分數，再依 0.40、0.70 分類為不支持、不確定或支持。")
        # 只算真的送去比對的配對。查核流程會把配對不唯一的引用也一起送進去，
        # 不濾掉的話它們會被算進分母以外的類別，百分比會超過 100%。
        _ready_ids = {pair.pair_id for pair in _bundle.ready_pairs}
        _outcomes = classify_results(_review["results"], _method,
                                     pair_ids=_ready_ids, simulated=_simulated)
        _counts = count_categories(_outcomes, _total)
        _rows = build_result_rows(_review["results"], _method, _outcomes,
                                  st.session_state.get("paper_original_claims"))
        _review_pairs = len(_bundle.review_pairs)
        with download:
            st.download_button("下載結果", rows_to_csv_bytes(_rows), type="primary",
                               file_name=f"{st.session_state.paper_name or 'paper'}-citation-results.csv",
                               mime="text/csv", help="下載目前這個方法的逐筆表（CSV）。")
        _categories = ("支持", "不確定", "不支持", UNVERIFIABLE) if _direct else CATEGORIES
        _cards = [(name, value, share) for name, (_, value, share) in
                  zip(("總計", *_categories), _counts.as_cards())]
        category_cards(_counts.as_summary_cards())
        if _direct:
            _cost = ((_review.get("summary") or {}).get("efficiency") or {}).get("methods", {}).get(_method, {})
            if _cost:
                _api = _cost["attributed_api_cost"]
                st.caption(f"模型呼叫 {_api['model_calls']} 次，重用 {_api.get('reused_model_calls', 0)} 筆，"
                           f"模型耗時 {_cost['llm_seconds']:.2f} 秒，已回報費用 US$ {_api['known_usd']:.6f}。"
                           + ("部分費用未回報。" if _api["incomplete_cost"] else ""))
        if _counts.not_run:
            st.info(f"這 {_total} 筆裡**已執行 {_counts.judged} 筆**，正確、錯誤與無法查核的百分比以已執行的筆數為分母。"
                    f"尚未執行 {_counts.not_run} 筆已計入總計，但不計入百分比或判斷結果——還沒跑到是進度，不是查不到。"
                    "調高「本次查核幾筆」再按一次就會接著做。")
        if not _direct:
            st.caption("⚠️ 自動判斷可能出錯，請再人工確認。「嚴重錯誤」不一定代表作者引用有誤，仍需對照原文。"
                       "「無法查核」表示取不到被引文獻的全文或摘要，不代表文獻不存在，也不代表引用錯誤。")
            for name, definition in CATEGORY_DEFINITIONS:
                st.markdown(f"**{name}：** {definition}")
            st.caption("四個類別的名稱與定義是暫定稿，判準與分數門檻尚未定案【組內定】。"
                       "目前「輕微錯誤」對應模型的 uncertain、「嚴重錯誤」對應 unsupported。")
        if _review_pairs:
            st.caption(f"另有 {_review_pairs} 筆引用的配對不唯一，沒有送去比對，"
                       "也不計入上面四格（百分比的分母是已執行的筆數；總計是送去比對的 "
                       f"{_total} 筆）。")
        _reasons = unverifiable_reasons(_outcomes)
        if _reasons:
            st.markdown("**無法查核的原因分布**（取不到來源、書目認不出、執行失敗是不同的事，分開記）")
            st.dataframe([{"原因": reason, "筆數": count} for reason, count in _reasons],
                         hide_index=True, width="stretch")

    with st.container(border=True):
        st.subheader("引用比對結果")
        _labels = [f"全部 {_counts.total}"] + [
            f"{name} {value}" for name, value, _ in _cards[1:]
        ]
        for tab, category in zip(st.tabs(_labels), [None, *_categories]):
            with tab:
                result_table(filter_rows(_rows, category))

if st.session_state.show_results:
    st.divider()
    st.subheader("引用配對結果（舊版貼上輸入）")
    rows: list[AnalysisRow] = st.session_state.analysis_rows
    result_issues = st.session_state.result_issues
    for issue in result_issues:
        if issue.severity is IssueSeverity.ERROR:
            st.error(issue.message)
        else:
            st.warning(issue.message)
    if not rows:
        if not result_issues:
            st.warning("段落中沒有偵測到可解析的 IEEE 數字引用。")
    else:
        shared_claims = summarize_shared_claims(rows)
        missing_count = sum(
            row.pair.match_status is ReferenceMatchStatus.MISSING_REFERENCE
            for row in rows
        )
        st.write(f"偵測到 {len(rows)} 個引用配對")
        if missing_count:
            st.warning(f"其中 {missing_count} 筆在 ref 清單中找不到對應條目。")
        result_mode = st.session_state.result_mode
        if result_mode == "mock":
            st.warning(
                "目前方法 A 顯示的是 MOCK 摘要與 Jev 結果，只供串接測試；"
                "方法 B 顯示離線模擬分類。"
            )
        elif result_mode == "missing_key":
            st.warning("尚未設定 OPENROUTER_API_KEY，目前只顯示引用配對。")
        elif result_mode == "jev":
            st.info("方法 A 使用 Jev，方法 B 使用一般 LLM 直接判斷引用句與篇名。")
        if shared_claims:
            st.subheader("方法 A 共引子主張涵蓋")
            for group in shared_claims:
                st.text(group.original_claim)
                st.write(
                    f"摘要支持 {group.supported}/{group.total} 項子主張"
                    f" · 待查 {group.pending} 項"
                    f" · 無法查核 {group.unverifiable} 項"
                )
            st.caption(
                "下表每列列出一篇候選文獻對一項子主張的判斷。涵蓋數以摘要支持為準。"
                "「無法查核」是候選文獻全都拿不到內容，不是比對後不支持；"
                "原因看各列的「來源狀態」與「摘要查詢紀錄」。"
            )
        st.markdown(
            "**證據層級：** "
            "<span style='background:#E8F5E9;color:#1B5E20;padding:3px 10px;"
            "border-radius:12px;font-weight:600'>支持</span> "
            "<span style='background:#FFF3E0;color:#A65300;padding:3px 10px;"
            "border-radius:12px;font-weight:600'>不確定</span> "
            "<span style='background:#FDECEC;color:#B42318;padding:3px 10px;"
            "border-radius:12px;font-weight:600'>不支持</span> "
            "<span style='background:#F2F4F7;color:#475467;padding:3px 10px;"
            "border-radius:12px;font-weight:600'>無法查核</span>",
            unsafe_allow_html=True,
        )
        frame = build_output_dataframe(rows)
        has_subclaims = frame["查核子主張"].ne("").any()
        table_columns = frame.columns.tolist()
        if has_subclaims:
            table_columns.remove("查核子主張")
            table_columns.insert(2, "查核子主張")
        comparison_columns = [
            "方法 A 證據解讀", "方法 A 摘要節錄",
            "方法 B 支持分數", "方法 B 證據層級", "方法 B 判斷依據", "方法 B 判斷狀態",
        ]
        for column in comparison_columns:
            table_columns.remove(column)
        comparison_start = table_columns.index("方法 A 證據層級") + 1
        table_columns[comparison_start:comparison_start] = comparison_columns
        st.dataframe(
            style_output_dataframe(frame),
            hide_index=True,
            width="stretch",
            column_order=table_columns,
            column_config={
                "引用陳述": st.column_config.TextColumn(width="large"),
                "查核子主張": st.column_config.TextColumn(width="medium") if has_subclaims else None,
                "共引群組": None,
                "共引摘要涵蓋": None,
                "共引待查數": None,
                "被引文獻": st.column_config.TextColumn(width="large"),
                "摘要查詢紀錄": st.column_config.TextColumn(width="medium"),
                "摘要來源網址": st.column_config.LinkColumn(),
                "摘要 HTTP 請求紀錄": None,
                "方法 A 支持分數": st.column_config.NumberColumn(format="plain"),
                "方法 B 支持分數": st.column_config.NumberColumn(format="plain"),
                "方法 A 查核紀錄": None,
                "方法 A 證據解讀": st.column_config.TextColumn(width="medium"),
                "方法 A 摘要節錄": st.column_config.TextColumn(
                    width="large", help="Jev 從原摘要選出的相關節錄，可用來核對原句的一部分。整句分級仍由 Q2 決定。",
                ),
                "方法 B 判斷狀態": st.column_config.TextColumn(width="medium"),
                "方法 B 查核紀錄": None,
            },
        )
        st.caption(
            "支持 ≥ 0.70 · 不確定 ≥ 0.40 且 < 0.70 · 不支持 < 0.40。"
            "方法 A 篇名不相關時直接列為不支持。"
            "全文與摘要都拿不到時改用篇名評分，「判斷依據」會填「篇名」——"
            "這種列只看過篇名、沒看過被引文獻內容，統計時要分開看。"
            "拿不到的原因看「來源狀態」，細節在「錯誤狀態」或「摘要查詢紀錄」。"
            "低分可能來自證據不足，判斷範圍見「方法 A 證據解讀」。"
        )
        st.download_button(
            "匯出 CSV",
            data=dataframe_to_csv_bytes(frame),
            file_name="citation_pairing_results.csv",
            mime="text/csv",
            type="primary",
            help="下載 A、B 的逐筆結果與查核紀錄。",
        )



