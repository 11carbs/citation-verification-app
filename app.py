"""Minimal Streamlit shell for the citation-verification prototype."""

from __future__ import annotations

import json
import os
from html import escape
from pathlib import Path
from uuid import uuid4

import streamlit as st

import review_ui as ui
from streamlit.errors import StreamlitSecretNotFoundError

from dataclasses import dataclass

from src.citation_parser import CitationParseError
from src.document_conversion import ConversionError, convert_document
from src.fulltext_sources import ManualUpload
from src.handoff_bundle import HandoffValidationError, build_handoff_bundle
from src.parallel_review import DEFAULT_WORKERS, MAX_WORKERS
from src.sticky_default import follow_suggestion
from src.result_table import (
    build_result_rows, filter_rows, highlight_marker, rows_to_csv_bytes,
)
from src.results_dashboard import (
    UNVERIFIABLE, classify_results, count_categories,
    unverifiable_reasons,
)
from src.stage_two_models import WEB_GPT, WEB_JEV
from src.result_table import complete_rows, full_review_bytes
from src.stage_two_web import checked_replay, direct_cache_path, run_pasted_review_items, run_web_review
from src.whole_paper import extract_whole_paper
from src.mock_data import MOCK_CLAIM, MOCK_REFERENCES
from src.pairing import build_pairing_outcome
from src.reference_parser import parse_reference_list
from src.validation import validate_required_inputs


# 轉檔那一層支援的副檔名（見 FullTextFetcher.fetch_upload）。少列一個，使用者就
# 會傳進一個必定失敗的檔案，所以這份清單要跟著那邊一起改。
TEST_MODE = os.getenv("CITATION_TEST_MODE") == "1"
MANUAL_UPLOAD_TYPES = ["pdf", "docx", "html", "htm", "xml", "nxml", "jats", "md", "markdown", "txt"]

# 待查核論文只收 PDF 與 DOCX（docs/document-handoff-v1.md 第 9 行的上傳契約）。
# 上限同樣照那份契約的 30 MiB；示意圖上的 200MB 是 Streamlit 的預設字樣，
# 真要放寬得先改契約，不然第一人的解析層收到的檔案會超出它驗收過的範圍。
PAPER_UPLOAD_TYPES = ["pdf", "docx"]
PAPER_UPLOAD_MB = 30

# 結果頁四個類別的顏色。沿用既有結果表的支持分級配色，一頁不要有兩種綠。
CATEGORY_TONES = {
    "總計": ("#F2F4F7", "#17243B"),
    "支持": ("#E8F5E9", "#1B5E20"),
    "資訊不足": ("#FFF3E0", "#A65300"),
    "不確定": ("#FFF3E0", "#A65300"),
    "不支持": ("#FDECEC", "#B42318"),
    "無法查核": ("#F2F4F7", "#475467"),
}


st.set_page_config(
    page_title="未獲來源支持引用偵測系統",
    page_icon="🔎",
    layout="wide",
)


def initialize_state() -> None:
    st.session_state.setdefault("claim_text", MOCK_CLAIM if TEST_MODE else "")
    st.session_state.setdefault("reference_text", MOCK_REFERENCES if TEST_MODE else "")
    st.session_state.setdefault("use_mock_pipeline", TEST_MODE)
    st.session_state.setdefault("manual_round", 0)
    st.session_state.setdefault("manual_upload_plan", {})
    st.session_state.setdefault("paper_round", 0)
    st.session_state.setdefault("paper_extraction", None)
    st.session_state.setdefault("paper_bundle", None)
    st.session_state.setdefault("paper_name", "")
    st.session_state.setdefault("paper_file_id", "")
    st.session_state.setdefault("paper_error", "")
    st.session_state.setdefault("paper_review", None)
    st.session_state.setdefault("pasted_review", None)
    st.session_state.setdefault("paper_original_claims", {})
    st.session_state.setdefault("paper_uploads", {})
    st.session_state.setdefault("paper_upload_round", 0)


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
    st.session_state.pasted_review = None
    st.session_state.paper_original_claims = {}
    st.session_state.paper_uploads = {}


def keep_supplement(ref_id, key) -> None:
    """補件跟著書目累積。切換到另一筆書目時，前一筆的檔案仍要一起送查。"""
    file = st.session_state.get(key)
    uploads = dict(st.session_state.paper_uploads)
    if file is None:
        uploads.pop(ref_id, None)
    else:
        uploads[ref_id] = ManualUpload(file.name, file.getvalue())
    st.session_state.paper_uploads = uploads


def drop_supplement(ref_id) -> None:
    st.session_state.paper_uploads = {
        key: file for key, file in st.session_state.paper_uploads.items() if key != ref_id}
    # 換 key 讓上傳框清空，否則畫面還掛著一個已經不會使用的檔案。
    st.session_state.paper_upload_round += 1


def read_api_key(name: str) -> str:
    try:
        value = st.secrets.get(name, "")
    except StreamlitSecretNotFoundError:
        value = ""
    value = value or os.environ.get(name, "")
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


def _store_paper(name, file_id, outcome, bundle, error) -> None:
    """把一次擷取的結果一次寫完。

    ⚠️ 包含 ``paper_file_id`` 這個「這個檔案處理過了」的記號。**一定要等事情做完
    才寫**：先寫記號再做事的話，只要那次 script run 中途被取消（Streamlit 在收到
    新的 rerun 時會把進行中的那次砍掉），記號留著、結果沒寫進去，之後每一次
    rerun 都會因為記號相符而跳過重試，畫面就永遠停在「收到檔案但沒有擷取結果」。
    """

    st.session_state.pasted_review = None
    st.session_state.paper_name = name
    st.session_state.paper_file_id = file_id
    st.session_state.paper_extraction = outcome
    st.session_state.paper_bundle = bundle
    st.session_state.paper_error = error
    st.session_state.paper_uploads = {}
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
    st.session_state.pasted_review = None

    input_issues = validate_required_inputs(
        st.session_state.claim_text,
        st.session_state.reference_text,
    )
    if input_issues:
        for issue in input_issues:
            st.error(issue.message)
        return
    try:
        outcome = build_pairing_outcome(
            st.session_state.claim_text,
            st.session_state.reference_text,
        )
    except CitationParseError as error:
        st.error(str(error))
        return
    for issue in outcome.issues:
        st.warning(issue.message)
    if not outcome.pairs:
        st.warning("段落中沒有偵測到可解析的 IEEE 數字引用。")
        return
    simulated = st.session_state.use_mock_pipeline
    config = {} if simulated else {
        key: read_api_key(key) for key in ("OPENROUTER_API_KEY", "OPENALEX_API_KEY", "S2_API_KEY")
    }
    if not simulated and not config["OPENROUTER_API_KEY"]:
        st.warning("尚未設定 OpenRouter API Key，以下僅顯示引用配對。")
        st.dataframe([{"引用句": p.claim_text, "被引文獻": p.ref_raw} for p in outcome.pairs])
        return
    with st.spinner("正在比對引用，請稍候。"):
        try:
            st.session_state.pasted_review = run_pasted_review_items(
                outcome.pairs, paper_review_folder() / "pasted", config, simulated=simulated,
                uploads=collect_manual_uploads(), direct_cache=direct_cache_path(st.session_state, {}),
                retry_direct_errors=st.session_state.get("retry_direct_errors", False))
        except (ValueError, OSError) as error:
            st.error(str(error))


def paper_review_folder():
    token = st.session_state.get("paper_token")
    if not token:
        token = uuid4().hex
        st.session_state.paper_token = token
    return Path("output") / "whole-paper-web" / token


def run_paper_review(bundle, simulated: bool, request_cap=None, batch: int | None = None,
                     workers: int = DEFAULT_WORKERS, upload=None):
    """跑整篇論文的查核。兩條判斷路徑都跑。

    ``batch`` 是這一次要跑幾筆（依原配對順序）。整篇一次跑完動輒十幾分鐘，
    正式模式預設跑整篇，未完成的配對標為「尚未執行」，可在同一分頁續跑。

    ``workers`` 是同時處理幾筆。時間幾乎都花在等外部回應（書目、全文、模型），
    這些等待彼此無關，所以同時跑幾筆就省下幾倍的等待時間。請求間隔與各站的
    速率限制不變（見 ``src/parallel_review.py``）。
    """

    config = {} if simulated else {
        name: read_api_key(name) for name in ("OPENROUTER_API_KEY", "OPENALEX_API_KEY", "S2_API_KEY")
    }
    # 切句統一由 _from_batch 處理；介面只保留原始交接資料供顯示與 CSV 核對。
    payload = json.loads(bundle.to_json_bytes())
    if TEST_MODE:
        bar = st.progress(0.0, text="正在準備查核")
    else:
        ui.progress(nav, st.session_state.paper_name)

    def show_progress(done, total):
        if TEST_MODE:
            bar.progress(done / total, text=f"已處理 {done}／{total} 筆")
        else:
            ui.progress(nav, st.session_state.paper_name, done, total)

    try:
        outcome, _ = run_web_review(
            payload, (WEB_JEV, WEB_GPT), max(1, batch or len(bundle.ready_pairs)),
            paper_review_folder(), config, simulated=simulated, upload=upload, request_cap=request_cap,
            workers=workers, direct_cache=direct_cache_path(st.session_state, {}),
            retry_direct_errors=st.session_state.get("retry_direct_errors", False),
            # 使用者再按一次就是要重試暫時性失敗；已完成的判斷不會重跑。
            retry_errors=not TEST_MODE or st.session_state.get("retry_direct_errors", False),
            progress=show_progress,
        )
    finally:
        # 出錯時也要把進度條收掉。留著一條停在「正在準備查核」的進度條，
        # 使用者會以為是卡住而不是失敗，不會去看下面的錯誤訊息。
        if TEST_MODE:
            bar.empty()
        else:
            nav.html(ui.header(1))
    original_claims = {pair["pair_id"]: pair["claim_text"] for pair in payload["ready_pairs"]}
    originals = {
        case["pair_id"]: original_claims[case["pair_id"]]
        for case in outcome["cases"]
        if case["pair_id"] in original_claims
        and case.get("scoped_claim", case["claim_text"]) != original_claims[case["pair_id"]]
    }
    st.session_state.paper_original_claims = originals
    if TEST_MODE and originals:
        st.caption(f"{len(originals)} 筆引用來自「一句引多篇」的句子，"
                   "方法 A 依原句及指定文獻判斷，方法 B 也使用同一原句。")
    return outcome


def category_cards(cards) -> None:
    """Show the same categories as the table and download."""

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
    """逐筆表四欄：判斷結果、引用句、被引文獻、查核依據。"""

    if not rows:
        st.caption("這一類沒有資料。")
        return
    cells = []
    for row in rows:
        tone = CATEGORY_TONES.get(row["判斷結果"], CATEGORY_TONES["總計"])
        badge = (f'<span style="background:{tone[0]};color:{tone[1]};padding:2px 8px;'
                 f'border-radius:10px;font-weight:600;white-space:nowrap">'
                 f'{escape(row["判斷結果"])}</span>')
        detail = "分類：" + escape(row.get("T/F/U") or "—")
        if "JEV 分類" in row:
            detail = "篇名相關性：" + escape(row["篇名相關性"] or "未判斷")
        if row["判斷結果"] in (UNVERIFIABLE, "待人工核對", "尚未執行"):
            detail = f'原因：{escape(row["原因"])}'
        elif row["依據"]:
            detail += f'<br>依據：{escape(row["依據"])}'
        if row.get("指定引用"):
            detail += "<br>指定引用：" + escape(str(row["指定引用"]))
        if TEST_MODE and row.get("Prompt 版本"):
            detail += "<br>" + escape(str(row.get("模型") or "")) + "<br>" + escape(row["Prompt 版本"])
        if row.get("手動上傳紀錄"):
            detail += f'<br>{escape(row["手動上傳紀錄"])}'
        if row.get("錯誤詳情"):
            detail += f'<br>{escape(row["錯誤詳情"])}'
        reference = escape(row["被引文獻"])
        if row.get("實際送出篇名"):
            reference += f'<br>判斷用篇名：{escape(row["實際送出篇名"])}'
        if row.get("連結"):
            reference += (f'<br><a href="{escape(row["連結"], quote=True)}" target="_blank"'
                          f' rel="noopener noreferrer">連結 ↗</a>')
        evidence = "篇名直接判斷" if row.get("方法") == "llm-direct" else escape(row.get("依據", ""))
        if row["判斷結果"] == UNVERIFIABLE:
            evidence = '<span style="color:#98A2B3">未完成判斷</span>'
        prefix = "送進比對：" if row["判斷結果"] not in ("待人工核對", "尚未執行") else "引用句："
        claim_cell = (f'<div style="color:#101828;font-weight:700">'
                      f'{prefix}{highlight_marker(row["引用句"], row["引用標記"])}</div>')
        if row.get("原句") and row["原句"] != row["引用句"]:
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
        for name in ("判斷結果", "引用句", "被引文獻", "查核依據")
    )
    st.markdown(
        f'<table style="width:100%;border-collapse:collapse;font-size:0.9rem">'
        f"<thead><tr>{header}</tr></thead><tbody>{''.join(cells)}</tbody></table>",
        unsafe_allow_html=True,
    )


initialize_state()

if TEST_MODE:
    st.sidebar.markdown("[Document conversion](./Document_conversion)")
    st.title("未獲來源支持引用偵測系統")
    st.caption("首頁｜上傳整篇論文，自動執行方法 A 和 B。需要預覽轉檔或單選方法，可從側欄進入 Document conversion。")
    st.caption("上傳論文全文（格式限定 PDF、DOCX）")

    _extracted = st.session_state.paper_extraction is not None
    _compared = st.session_state.paper_review is not None
    st.progress(
        0.60 if _compared else (0.40 if _extracted else 0.20),
        text=("輸入 → 擷取引用 ✓ → 比對 ✓ → 結果 → 下載" if _compared
              else "輸入 → 擷取引用 ✓ → 比對 → 結果 → 下載" if _extracted
              else "輸入 → 擷取引用 → 比對 → 結果 → 下載"),
    )

else:
    nav = ui.setup(st.session_state.paper_review)

_completed = not TEST_MODE and st.session_state.paper_review is not None and not (
    st.session_state.paper_review.get("summary") or {}).get("paused_reason")
with st.expander("更換論文、補傳全文或重新查核") if _completed else st.container(
        border=TEST_MODE, key="paperbox"):
    if not TEST_MODE and not _completed:
        st.html('<div class="intro"><h2>上傳論文</h2><p>比對引用句與被引文獻，查看來源是否支持文中的說法。</p></div>')
    if TEST_MODE:
        st.subheader("輸入資料")
    use_mock_pipeline = st.toggle(
        "開發測試模式：使用 mock 摘要與 Jev 結果",
        key="use_mock_pipeline",
        help="此模式不會呼叫外部 API；結果只用來測試串接與畫面。",
    ) if TEST_MODE else False
    if TEST_MODE and not use_mock_pipeline:
        st.caption("真實查核會產生費用。請下載結果後再關閉分頁。重新開啟網站不會自動接續舊批次。")
        st.caption("方法 A 會將引用句和被引文獻的完整全文或摘要送往 OpenRouter 判斷。"
                   "請僅上傳可交由外部服務處理的被引全文。方法 B 使用相同的引用句及完整來源。")
    paper = st.file_uploader(
        "① 上傳論文全文" if TEST_MODE else "上傳論文（PDF 或 DOCX，最多 30 MB）",
        label_visibility="visible" if TEST_MODE else "collapsed",
        type=PAPER_UPLOAD_TYPES,
        accept_multiple_files=False,
        key=f"paper_file_{st.session_state.paper_round}",
        max_upload_size=PAPER_UPLOAD_MB,
        help=f"一次上傳一篇。限 PDF、DOCX，單檔 {PAPER_UPLOAD_MB} MB 以下。"
             "上傳後系統自動擷取引用句與參考文獻。" if TEST_MODE else None,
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
        st.session_state.paper_uploads = {}
        st.session_state.paper_review = None
    if _completed and st.session_state.paper_review is None:
        st.rerun()
    if st.session_state.paper_error:
        st.error(f"這個檔案讀不出來：{st.session_state.paper_error}")
    elif st.session_state.paper_name and st.session_state.paper_extraction is None:
        # 不該發生，但真的發生時要講出來，不要只留一顆灰掉的按鈕。
        st.error(f"「{st.session_state.paper_name}」已收到，但沒有產生擷取結果，也沒有錯誤訊息。"
                 "請移除檔案後重新上傳。")

    paper_upload = None
    if paper is not None and st.session_state.paper_bundle:
        current = st.session_state.paper_bundle
        refs = {p.reference.ref_id: p.reference.raw_text for p in current.ready_pairs}
        if refs:
            with st.expander("② 補傳指定被引文獻全文（選填）" if TEST_MODE else "進階操作 · 補傳被引文獻全文"):
                st.caption("請選書目再上傳。可逐筆補傳多篇。以篇名加 DOI 或 arXiv 編號核對；沒有編號時核對篇名與第一作者，若年份或版本衝突則不採用。未通過會改查公開來源。")
                binding = str(st.session_state.paper_file_id)
                selected = st.selectbox("被引文獻對應書目", list(refs), format_func=refs.get,
                                        key="binding_" + binding)
                st.file_uploader("被引文獻全文" if TEST_MODE else "被引文獻全文（PDF、DOCX 或 TXT，最多 30 MB）", type=["pdf", "docx", "txt"],
                                              key=(source_key := f"source_{binding}_{selected}_"
                                                   f"{st.session_state.paper_upload_round}"),
                                              on_change=keep_supplement, args=(selected, source_key),
                                              max_upload_size=30)
                paper_upload = {key: file for key, file in st.session_state.paper_uploads.items() if key in refs}
                for key, file in paper_upload.items():
                    name_column, remove_column = st.columns([5, 1])
                    name_column.text(f"已加入：{file.name} → {refs[key][:80]}")
                    remove_column.button("移除", key=f"drop_{binding}_{key}", on_click=drop_supplement, args=(key,))
                if paper_upload:
                    st.info("查核時會重新核對指定文獻，結果會標示是否採用補件。")
            if TEST_MODE:
                with st.expander("載入已保存的查核結果"):
                    saved = st.file_uploader("批次查核結果 JSON", type=["json"], max_upload_size=64,
                                             key="replay_" + binding)
                    if st.button("核對並顯示保存的結果", disabled=saved is None):
                        try:
                            st.session_state.paper_review = checked_replay(
                                saved.getvalue(), json.loads(current.to_json_bytes()))
                        except (ValueError, TypeError, AttributeError, KeyError) as error:
                            st.error(f"無法載入查核結果：{error}")
    elif TEST_MODE and paper is None:
        with st.expander("② 手動上傳被引文獻（備援，可不填）"):
            st.caption(
                "系統取不到全文的文獻（付費牆、掃描檔、查不到），可以自己上傳。"
                f"支援 {'、'.join(MANUAL_UPLOAD_TYPES)}。"
                "。請上傳有篇名及識別碼的完整文件。未通過身分核對會改用自動查找。"
            )
            uploads = st.file_uploader(
                "被引文獻檔案",
                type=MANUAL_UPLOAD_TYPES,
                accept_multiple_files=True,
                key=f"manual_files_{st.session_state.manual_round}",
            )
            st.info("貼上段落的補件不會套用到上傳的論文。請先上傳論文，再選取對應書目補件。")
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
            if plan.uploads:
                # 把檔案會被當成「哪一篇文獻」寫出來。只印編號的話，換了一篇論文卻沒按
                # 「清除」時，畫面看起來一切正常，實際上拿的是上一篇的全文。
                st.success("比對時會使用：")
                for number in sorted(plan.uploads):
                    st.caption(f"[{number}] {plan.uploads[number].name} → {plan.bound[number]}")

        # 舊版的貼上輸入。示意圖把這兩個文字框從主流程拿掉了，但手動上傳被引文獻的
        # ref 編號綁定目前仍靠這份清單（src/app 的 assign_manual_uploads），所以先收進
        # 摺疊區保留，不刪。要真的拿掉，把這個 expander 連同 claim_text／reference_text
        # 的狀態一起移除即可。
        with st.expander("手動貼上段落與參考文獻（僅限 IEEE 方括號編號）"):
            st.text_area(
                "① 欲比對的段落",
                key="claim_text",
                height=140,
                help="手動貼上僅支援 IEEE 數字引用（例如 [79]），APA 請上傳整篇論文。",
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
        if TEST_MODE:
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
        if TEST_MODE:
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
    if paper_outcome:
        for issue in paper_outcome.issues:
            if issue.code in ("MULTIPLE_BIBLIOGRAPHIES", "NO_SUPPORTED_CITATIONS"):
                st.warning(issue.message + " 上標引用可能無法辨認，請人工核對。")
        if paper_bundle and paper_bundle.review_pairs:
            with st.expander("待人工核對的引用"):
                st.dataframe([{"引用句": p.claim_text, "原因": p.error_message}
                              for p in paper_bundle.review_pairs], hide_index=True)
                if not paper_bundle.ready_pairs:
                    st.download_button("下載待核對清單", rows_to_csv_bytes(
                        complete_rows([], paper_outcome.pairs, "")), "review.csv")
    paper_selected = bool(st.session_state.paper_name)
    # 正式模式查核所有可配對項目，僅開發模式允許縮小批次。
    batch = ready_count
    if TEST_MODE and paper_selected and ready_count > 1:
        if paper_upload:
            st.session_state.paper_batch_size = ready_count
        batch = int(st.number_input(
            "本次查核幾筆（依配對順序，其餘可之後續跑）",
            min_value=1, max_value=ready_count, value=min(5, ready_count), step=1,
            key="paper_batch_size", disabled=bool(paper_upload),
            help="整篇一次跑完動輒十幾分鐘。先跑少量確認流程正確，再跑完剩下的。"))
        if batch < ready_count:
            st.caption(f"這次只跑前 {batch} 筆，剩下 {ready_count - batch} 筆會記成「尚未執行」，"
                       "調高筆數後再按一次「開始比對」就會接著做。"
                       "已抓過的全文有快取，續跑不會重抓。")

    # 同時處理幾筆。時間幾乎都在等外部回應（書目、全文、模型各自的往返），
    # 一筆一筆排隊等於把所有等待相加；實測一篇 69 筆配對的論文要十分鐘。
    workers = DEFAULT_WORKERS
    if TEST_MODE and paper_selected and ready_count > 1:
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
        request_cap = suggested
        if TEST_MODE:
            # key 一定要給：沒有 key 時 value 一變就是新 widget，使用者填的上限會被
            # 系統建議值靜默蓋掉，而這是真實模式唯一的費用煞車。
            # 但有了 key，value= 就只在第一次有效，所以上限要自己跟著筆數走——
            # 否則把筆數從 5 調到 69 之後，上限還停在 45，跑到第十幾筆就被自己的
            # 煞車擋下來，畫面只說「請求上限已達」，看不出是筆數沒帶上去。
            follow_suggestion(st.session_state, "paper_request_cap", suggested)
            entered = int(st.number_input("本次模型 HTTP 請求上限（含重試，0 套用站台上限）",
                                          min_value=0, value=suggested, step=10,
                                          key="paper_request_cap"))
            request_cap = entered or None
            st.caption(f"這次會跑 {batch} 筆，兩種判斷方法都跑。"
                       "達到上限會停下並保存進度，可以再按一次續跑。填 0 仍受站台每次請求上限限制。")
            if request_cap and request_cap < suggested:
                st.warning(f"上限 {request_cap} 低於這 {batch} 筆的概估需求 {suggested}，"
                           "會跑到一半停下來。進度會保存，可以再按一次續跑。")

    if TEST_MODE and not st.session_state.use_mock_pipeline:
        st.checkbox("重試方法 B 已確認失敗的請求", key="retry_direct_errors")
    start_label = f"開始比對（{batch} 筆）" if paper_selected else "開始比對"
    # 舊流程不擋按鈕：擋了的話 validate_required_inputs 的「請先貼上欲比對的段落」
    # 永遠不會出現，使用者只看到一顆按不下去的按鈕，不知道少了什麼。
    can_start = ready_count > 0 if paper_selected else True
    if TEST_MODE:
        left, action = st.columns([1, 1])
        left.button("清除", on_click=clear_form, width="stretch")
    else:
        action = st.container()
        can_start = ready_count > 0
        previous = st.session_state.paper_review
        paused = ((previous or {}).get("summary") or {}).get("paused_reason")
        start_label = "繼續查核" if paused else "重新查核" if previous else "開始查核"
        if paused:
            st.warning(f"查核暫停。{paused} 已保留進度，請在此分頁繼續。")
    with action:
        if st.button(start_label, type="primary", width="stretch", disabled=not can_start):
            if paper_selected:
                # 上傳論文走整篇流程；兩種方法共用配對與引用句。
                try:
                    st.session_state.paper_review = run_paper_review(
                        paper_bundle, use_mock_pipeline, request_cap, batch,
                        workers, upload=paper_upload,
                    )
                    if not TEST_MODE:
                        st.rerun()
                except (ValueError, OSError) as error:
                    st.session_state.paper_review = None
                    st.error(str(error))
            else:
                run_pasted_review()
    if not TEST_MODE:
        st.caption("引用句、指定文獻、篇名及全文或摘要會經 OpenRouter 送至 JEV 和 GPT 計費查核。請僅上傳有權分享的資料。")

_pasted = not paper_selected
_review = st.session_state.pasted_review if _pasted else st.session_state.paper_review
if _review is not None:
    if _pasted:
        _ready_ids = {case["pair_id"] for case in _review["cases"]}
        _review_pairs = 0
        _name = "貼上段落"
        _refs = len({case["ref_id"] for case in _review["cases"]})
    else:
        _bundle = st.session_state.paper_bundle
        _ready_ids = {pair.pair_id for pair in _bundle.ready_pairs}
        _review_pairs = len(_bundle.review_pairs)
        _name = st.session_state.paper_name
        _refs = len(st.session_state.paper_extraction.references)
    _total = len(_ready_ids)
    if TEST_MODE:
        st.divider()
    with st.container(border=TEST_MODE, key="outcome"):
        heading, download = st.columns([4, 1], vertical_alignment="center")
        with heading:
            st.subheader("摘要" if TEST_MODE else "查核結果")
            if TEST_MODE:
                st.caption(f"{_name} · {_refs} 筆參考文獻 · {_total} 筆引用配對")
            else:
                st.html(f'<div class="filename">{escape(_name)}　·　{_refs} 篇參考文獻　·　{_total} 筆引用配對</div>')
        _simulated = bool((_review.get("manifest") or {}).get("simulated"))
        if _simulated:
            st.warning("開發測試模式：以下分類來自模擬回應，不是真實判斷結果。")
        elif use_mock_pipeline:
            st.info("以下為上次使用 Jev 的真實查核結果，切換模式不會重新執行。")
        # 半途停下（限流、額度用完、中斷）也會照常匯出結果。不講的話，一組看起來
        # 完整的百分比其實只跑了一部分。
        _paused = (_review.get("summary") or {}).get("paused_reason")
        if TEST_MODE and _paused:
            st.warning(f"這一批沒有跑完：{_paused} 已保存進度，可以再按一次「開始比對」續跑。")
        _methods = (_review.get("manifest") or {}).get("variants") or list(dict.fromkeys(
            row["variant"] for row in _review["results"] if row.get("variant")))
        _method = st.radio("判斷方法", _methods, label_visibility="visible" if TEST_MODE else "collapsed", horizontal=True, key="paper_method",
                           format_func=lambda key: {WEB_JEV: "JEV 文獻查核", WEB_GPT: "GPT 文獻查核",
                                                    "llm-direct": "歷史實驗（僅篇名）"}.get(key, key),
                           help="方法 A（Jev）比對取回來的全文或摘要；"
                                "方法 B（GPT）使用相同來源。" if TEST_MODE else None) \
            if len(_methods) > 1 else (_methods[0] if _methods else "")
        _direct = _method == "llm-direct"
        if TEST_MODE and _direct:
            st.caption("僅依篇名判斷，篇名不足以確認時列為「資訊不足」。")
        _outcomes = classify_results(_review["results"], _method,
                                     pair_ids=_ready_ids, simulated=_simulated)
        _counts = count_categories(_outcomes, _total)
        _rows = build_result_rows(_review["results"], _method, _outcomes,
                                  st.session_state.paper_original_claims if _direct and not _pasted else {})
        if not _pasted:
            _rows = complete_rows(_rows, st.session_state.paper_extraction.pairs, _method)
            if (_review.get("summary") or {}).get("replayed"):
                st.caption("顯示載入的保存結果，未重新呼叫模型。")
            for note in dict.fromkeys(r.get("手動上傳紀錄") for r in _rows if r.get("手動上傳紀錄")):
                if "未採用" in note:
                    st.warning(note)
                else:
                    st.success(note)
        with download:
            if TEST_MODE and not _pasted:
                st.download_button("下載重播 JSON", json.dumps(_review, ensure_ascii=False).encode(),
                                   file_name="citation-results.json", mime="application/json", on_click="ignore")
            st.download_button("下載結果" if TEST_MODE else "下載 CSV", rows_to_csv_bytes(_rows), type="primary", on_click="ignore",
                               file_name=f"{_name}-citation-results.csv", width="stretch",
                               mime="text/csv", help="下載目前這個方法的逐筆表（CSV）。")
        if not TEST_MODE and not _pasted:
            if any("結果不明" in (result.get("error") or "")
                   for row in _review["results"] for result in (row, row.get("q1") or {})):
                st.warning("部分請求結果不明，已避免重送。請先核對服務帳務，重新上傳可能再次計費。")
            with st.expander("進階操作 · 下載完整查核紀錄"):
                st.caption("CSV 的長欄位會節錄。JSON 保留兩個模型的查核紀錄及目前方法的完整明細，含來源全文，請妥善保管。")
                st.download_button("下載完整 JSON", full_review_bytes(_review, _method, _rows), file_name=f"{_name}-citation-results.json",
                    mime="application/json", on_click="ignore")
        _categories = ("支持", "不支持", "資訊不足", UNVERIFIABLE)
        _cards = [("總計", _total, 100.0)]
        for name in _categories:
            count = sum(row["判斷結果"] == name for row in _rows)
            _cards.append((name, count, _counts.share(count)))
        if TEST_MODE and _review_pairs:
            st.caption(f"待人工核對 {_review_pairs} 筆（已包含在逐筆表和 CSV）")
        if TEST_MODE:
            category_cards(_cards)
        else:
            ui.summary(_cards, _total, _counts.not_run, _review_pairs)
        if TEST_MODE and _direct:
            _cost = ((_review.get("summary") or {}).get("efficiency") or {}).get("methods", {}).get(_method, {})
            if _cost:
                _api = _cost["attributed_api_cost"]
                st.caption(f"模型呼叫 {_api['model_calls']} 次，重用 {_api.get('reused_model_calls', 0)} 筆，"
                           f"模型耗時 {_cost['llm_seconds']:.2f} 秒，已回報費用 US$ {_api['known_usd']:.6f}。"
                           + ("部分費用未回報。" if _api["incomplete_cost"] else ""))
        if not TEST_MODE:
            st.caption("兩種方法共用完整全文或摘要。資訊不足表示來源內容未能確認主張，無法查核表示缺少合格來源或執行失敗。")
        elif _counts.not_run:
            st.info(f"這 {_total} 筆裡**已執行 {_counts.judged} 筆**，各類別的百分比以已執行的筆數為分母。"
                    f"尚未執行 {_counts.not_run} 筆已計入總計，但不計入百分比或判斷結果——還沒跑到是進度，不是查不到。"
                    "調高「本次查核幾筆」再按一次就會接著做。")
        if TEST_MODE and _method == WEB_JEV:
            st.caption("依全文或摘要判斷。"
                       "「資訊不足」表示讀過來源仍難以判斷。「無法查核」表示未取得可核對來源或執行失敗。")
        if TEST_MODE and _review_pairs:
            st.caption(f"另有 {_review_pairs} 筆引用的配對不唯一，沒有送去比對，"
                       "也不計入上面統計（百分比以已執行為分母，配對總數為 "
                       f"{_total} 筆）。")
        _reasons = unverifiable_reasons(_outcomes)
        if _reasons:
            if TEST_MODE:
                st.markdown("**無法查核的原因分布**")
                st.dataframe([{"原因": reason, "筆數": count} for reason, count in _reasons],
                             hide_index=True, width="stretch")
            else:
                with st.expander("無法查核的原因"):
                    for reason, count in _reasons:
                        st.text(f"{reason}　{count} 筆")

    if not TEST_MODE:
        ui.details(_rows, st.session_state.paper_extraction.pairs)
    else:
        st.subheader("引用比對結果")
        _categories += tuple(s for s in ("尚未執行", "待人工核對")
                             if any(r["判斷結果"] == s for r in _rows))
        _labels = [f"全部 {len(_rows)}"] + [
            f"{name} {len(filter_rows(_rows, name))}" for name in _categories
        ]
        for tab, category in zip(st.tabs(_labels), [None, *_categories]):
            with tab:
                result_table(filter_rows(_rows, category))
