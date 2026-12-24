"""PDF/DOCX whole-paper upload and citation pairing."""
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
from uuid import uuid4
import pandas as pd
import streamlit as st
from src.document_conversion import SUPPORTED_EXTENSIONS, ConversionError, convert_document
from src.fulltext_sources import ManualUpload
from src.handoff_bundle import (
    HandoffValidationError, build_handoff_bundle, pairing_preview_csv_bytes,
    whole_paper_result_csv_bytes, whole_paper_result_rows,
)
from src.whole_paper import extract_whole_paper
from src.presentation import style_output_dataframe
from src.results_dashboard import (
    count_evidence, count_judgments, count_sources, evidence_statuses, source_statuses,
)
from src.parallel_review import DEFAULT_WORKERS, MAX_WORKERS
from src.sticky_default import follow_suggestion
from src.stage_two_models import VARIANTS, WEB_JEV
from src.results_dashboard import classify_results, count_categories
from src.result_table import complete_rows, build_result_rows, rows_to_csv_bytes
from src.stage_two_web import checked_replay, direct_cache_path, run_web_review
from src.stage_two_run import results_csv_bytes
from src.complete_source import COMPLETE_SOURCE


def format_locations(locations):
    return "; ".join(
        f"{location.locator}，行 {location.line_start}–{location.line_end}"
        for location in locations
    )


def local_review_folder():
    token = st.session_state.get("review_session")
    if not isinstance(token, str) or len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        token = uuid4().hex
        st.session_state["review_session"] = token
    return Path("output") / "stage-two-web" / token


def local_api_config():
    config = {}
    for name in ("OPENROUTER_API_KEY", "OPENALEX_API_KEY", "S2_API_KEY"):
        value = os.environ.get(name, "")
        if not value:
            try:
                value = st.secrets.get(name, "")
            except (FileNotFoundError, KeyError):
                pass
        config[name] = value
    return config


def summary_cards(items):
    """Plain summary cards; every value is a count supplied by this page.

    The tones reuse the support-band colours already used by the result table,
    so one page does not show two different greens for the same meaning.
    """
    colors = {
        "neutral": ("#F2F4F7", "#17243B"),
        "green": ("#E8F5E9", "#1B5E20"),
        "amber": ("#FFF3E0", "#A65300"),
        "red": ("#FDECEC", "#B42318"),
    }
    columns = st.columns(len(items))
    for column, (value, label, tone) in zip(columns, items):
        background, foreground = colors[tone]
        with column:
            st.markdown(
                f'<div style="background:{background};border-radius:12px;padding:22px 12px;'
                f'text-align:center;min-height:118px">'
                f'<div style="font-size:2.5rem;font-weight:700;color:{foreground};line-height:1.2">'
                f'{int(value)}</div><div style="color:#667085;margin-top:8px">{label}</div></div>',
                unsafe_allow_html=True,
            )


def interface_example():
    st.info("介面示範：以下 50／46／4／0 是假設數字，不是目前上傳論文的實測結果。")
    st.subheader("第一步｜已擷取的參考文獻")
    summary_cards([(50, "參考文獻總數", "neutral"), (50, "可檢查的被引來源", "neutral")])
    with st.expander("查看參考文獻清單（示意）"):
        st.dataframe(pd.DataFrame([
            {"序號": index, "參考文獻": f"示範文獻 {index}（僅供畫面預覽）"}
            for index in range(1, 6)
        ]), hide_index=True, width="stretch")
    st.subheader("第二步｜來源查找")
    summary_cards([(50, "待查來源", "neutral"), (50, "已找到來源", "green"),
                   (0, "查無相符來源", "red"), (0, "待查或未確認", "amber")])
    st.progress(1.0, text="已查找 50／50 篇被引來源")
    st.subheader("第三步｜引用內容判斷")
    summary_cards([(50, "總計", "neutral"), (46, "支持", "green"),
                   (4, "輕微錯誤（示意）", "amber"), (0, "重大錯誤（示意）", "red")])
    st.caption("『輕微錯誤／重大錯誤』目前只是你指定的畫面文字；團隊尚須定義判準，"
               "不能直接把『不確定／不支持』或『查無來源』改名算入。")


def actual_source_summary(outcome, bundle, results, *, simulated=False):
    """第二步分兩層顯示：書目身分查到了沒，以及來源文本拿到了沒。

    這兩件事不能併成一格。書目身分核對通過只代表知道是哪一篇，不代表抓得到
    可以比對的內容；拿不到內容的那些，後面只會是「無法查核」。
    """
    st.subheader("第二步｜來源查找")
    if simulated:
        st.warning("離線測試模式：以下數字來自模擬流程，沒有實際查詢書目、也沒有抓取任何來源文本。")
    statuses = source_statuses(outcome.references, bundle.ready_pairs, results,
                               review_pairs=bundle.review_pairs)
    counts = count_sources(statuses)
    st.markdown("**2a 書目身分**")
    # 後面六格要加得回第一格，不然使用者自己加一次會發現對不上。
    summary_cards([(counts.cited, "被引用來源", "neutral"),
                   (counts.found, "書目已確認", "green"),
                   (counts.not_found, "查無相符來源", "red"),
                   (counts.mismatch, "有候選但對不上", "red"),
                   (counts.conflict, "身分衝突", "red"),
                   (counts.ambiguous_only, "配對不唯一", "amber"),
                   (counts.pending, "待查或未確認", "amber")])
    st.caption(
        f"「被引用來源」{counts.cited} ＝ 後面六格相加。"
        f"參考文獻清單共 {counts.total} 篇，其中 {counts.uncited} 篇未被引用，不列入來源查找。"
        "連線失敗、限流與查詢錯誤列為待查或未確認，不計入『查無相符來源』——"
        "查不到不等於這篇文獻不存在。"
    )
    evidence = evidence_statuses(outcome.references, bundle.ready_pairs, results,
                                 review_pairs=bundle.review_pairs)
    found = count_evidence(evidence)
    st.markdown("**2b 來源文本**")
    summary_cards([(found.full_text, "取得全文", "green"),
                   (found.abstract, "取得摘要", "green"),
                   (found.no_source_text, "無來源文本", "red"),
                   (found.not_retrieved, "尚未取證", "amber")])
    st.caption("只有全文與摘要能拿來比對引用內容。『無來源文本』是指書目可能沒問題，"
               "但抓不到可比對的內容（退回只剩篇名，或取證失敗）。"
               "⚠️ 這一排是**每篇文獻**的數字，同一篇被引用好幾次時取最強的那一次；"
               "有幾**筆引用**沒有來源文本可比，看第三步的「無法查核」。")
    with st.expander("查看每篇來源的查找狀態"):
        st.dataframe(pd.DataFrame([
            {"ref ID": ref.ref_id, "篇名": ref.title, "參考文獻": ref.raw_text,
             "書目身分": statuses[ref.ref_id], "來源文本": evidence[ref.ref_id]}
            for ref in outcome.references
        ]), hide_index=True, width="stretch")


def actual_judgment_summary(outcome, results, *, simulated=False, variants=(), ready_ids=()):
    methods = list(dict.fromkeys((*variants, *(row["variant"] for row in results if row.get("variant")))))
    st.subheader("第三步｜引用內容判斷")
    if not methods:
        st.caption("尚未產生內容判斷結果。")
        return
    if simulated:
        st.warning("離線測試模式：以下分類來自模擬回應，不是真實判斷結果。")
    method = st.selectbox("顯示哪一種判斷方法", methods, key="dashboard_method")
    if method == WEB_JEV or (method == "llm-direct" and not any(
            (r.get("model_result") or {}).get("score") is not None
            for r in results if r["variant"] == method)):
        ready = set(ready_ids)
        outcomes = classify_results(results, method, pair_ids=ready, simulated=simulated)
        counts = count_categories(outcomes, len(ready))
        summary_cards([(counts.total, "引用配對總數", "neutral"),
                       (counts.supported, "支持", "green"),
                       (counts.major, "不支持", "red"),
                       (counts.minor, "資訊不足", "amber"),
                       (counts.unverifiable, "無法查核", "neutral")])
        rows = complete_rows(build_result_rows(results, method, outcomes), outcome.pairs, method)
        for status in ("尚未執行", "待人工核對"):
            amount = sum(r["判斷結果"] == status for r in rows)
            if amount:
                st.caption(f"{status} {amount} 筆（已包含在 CSV）")
        for note in dict.fromkeys(r.get("手動上傳紀錄") for r in rows if r.get("手動上傳紀錄")):
            if "未採用" in note:
                st.warning(note)
            else:
                st.success(note)
        if not TEST_MODE:
            st.dataframe([{k: row.get(k, "") for k in
                           ("pair_id", "查核狀態", "引用句", "被引文獻", "依據", "原因")}
                          for row in rows], hide_index=True, width="stretch")
        st.download_button("下載方法 A 逐筆結果" if method == WEB_JEV else "下載方法 B 逐筆結果", rows_to_csv_bytes(rows),
                           method + "-citation-results.csv", "text/csv", on_click="ignore")
        return
    direct = method == "llm-direct"
    if direct:
        ready = set(ready_ids)
        results = [row for row in results if (row.get("case") or {}).get("pair_id") in ready]
    counts = count_judgments(results, method, len(ready) if direct else len(outcome.pairs))
    summary_cards([(counts.total, "引用配對總數", "neutral"),
                   (counts.supported, "支持", "green"),
                   (counts.uncertain, "不確定", "amber"),
                   (counts.unsupported, "不支持", "red"),
                   (counts.unverifiable, "無法查核", "neutral")])
    if direct:
        st.caption(f"方法 B 使用引用句和篇名。尚未執行 {counts.not_run} 筆。")
        return
    st.caption(
        f"「無法查核」是拿不到可比對的來源文本，屬於系統的結論，不是還沒跑完。"
        f"另有僅憑篇名判定 {counts.title_only} 筆（不計入上面四種）、"
        f"書目身分與來源不符 {counts.conflict} 筆、執行失敗 {counts.failed} 筆、"
        f"尚未執行 {counts.not_run} 筆。"
        "支持／不確定／不支持是暫定的模型分類，不是『輕微／重大錯誤』的人工標準答案。"
    )
    if counts.unknown:
        st.warning(f"有 {counts.unknown} 筆的狀態不在已知分類內，請看結果表的 status 欄，不要當成已完成。")


TEST_MODE = os.getenv("CITATION_TEST_MODE") == "1"


def review_controls(bundle, paper_outcome):
    st.subheader("查核已配對引用")
    st.caption("進度在本分頁保存，關閉前請下載 JSON。重新載入只供查看，不會繼續付費查核。")
    payload = json.loads(bundle.to_json_bytes())
    variants = st.multiselect("判斷方法", (WEB_JEV, *VARIANTS) if TEST_MODE else (WEB_JEV, "llm-direct"), default=[WEB_JEV, "llm-direct"])
    st.caption(f"本次依配對順序查核全部 {len(bundle.ready_pairs)} 筆已配對引用。"
               "待核對列會保留原因；真實 API 會依選取方法與實際呼叫次數產生費用。")
    simulate = st.checkbox("離線測試（模擬結果）", value=True) if TEST_MODE else False
    retry = st.checkbox("續跑時重試先前的 API 錯誤", value=False)
    # 每次查核的筆數上限已拿掉，所以真實模式保留一個可調的請求上限當煞車。
    # 預設值＝已配對筆數 ×（方法數＋Q1）× 重試次數，也就是一次跑完的概估上限。
    cap = 0
    if not simulate:
        suggested = max(1, len(bundle.ready_pairs)) * (max(1, len(variants)) + 1) * 3
        # key 一定要給：沒有 key 時 value 一變就是新 widget，使用者填的上限會被
        # 系統建議值靜默蓋掉，而這是真實模式唯一的費用煞車。
        # 但有了 key，value= 只在第一次有效，所以換論文或改判斷方法之後，上限
        # 要自己跟著新的建議值走，否則會停在舊論文算出來的數字。
        follow_suggestion(st.session_state, "review_request_cap", suggested)
        cap = int(st.number_input("本次模型 HTTP 請求上限（含重試，0 套用站台上限）",
                                  min_value=0, value=suggested, step=10,
                                  key="review_request_cap"))
        st.caption(f"目前設定會把整篇 {len(bundle.ready_pairs)} 筆已配對引用一次跑完。"
                   "達到上限會停下並保存進度，可再按續跑。填 0 仍受站台每次請求上限限制。")
        if cap and cap < suggested:
            st.warning(f"上限 {cap} 低於這 {len(bundle.ready_pairs)} 筆的概估需求 {suggested}，"
                       "會跑到一半停下來。進度會保存，可再按一次續跑。")
    # 同時處理幾筆。時間幾乎都在等外部回應（書目、全文、模型各自的往返），
    # 一筆一筆排隊等於把所有等待相加。速率限制與請求間隔不變。
    workers = int(st.number_input(
        "同時處理幾筆", min_value=1, max_value=MAX_WORKERS, value=DEFAULT_WORKERS, step=1,
        key="review_workers",
        help="省下的主要是等判斷模型回答的時間（實測約 2.9 倍）。"
             "取證幾乎壓不下去，它卡在 Crossref 與 arXiv 的站方間隔。"
             "書目查詢、全文下載、判斷模型三處的請求間隔都是跨執行緒共用的，"
             "所以請求速率不變。填 1 就是一筆一筆跑。"))
    manual = None
    with st.expander("手動上傳被引全文"):
        if not simulate:
            st.caption("查核時會將完整全文或摘要送往 OpenRouter，請確認文件可供外部服務處理。")
        refs = {pair.reference.ref_id: pair.reference.raw_text for pair in bundle.ready_pairs}
        if refs:
            ref_id = st.selectbox("被引文獻對應書目", list(refs), format_func=refs.get)
            file = st.file_uploader("被引文獻檔案", type=["md", "markdown", "txt", "xml", "nxml", "jats",
                                                                        "html", "htm", "pdf", "docx"], max_upload_size=30, key=f"stage_two_reference_{paper_outcome.document_id}_{ref_id}")
            if file:
                manual = (ref_id, ManualUpload(file.name, file.getvalue()))
            st.caption("先以檔案開頭的篇名與 DOI／arXiv ID 核對。同名或無法核對的檔案會退回自動取證。")
    if st.button("開始／續跑查核", type="primary", disabled=not variants):
        bar = st.progress(0, text="正在準備查核")
        try:
            outcome, csv_data = run_web_review(
                payload, tuple(variants), max(1, len(bundle.ready_pairs)), local_review_folder(),
                {} if simulate else local_api_config(), simulated=simulate,
                upload=manual, retry_errors=retry, request_cap=cap or None, workers=workers,
                progress=lambda completed, total: bar.progress(
                    completed / total, text=f"已處理 {completed}／{total} 筆"
                ),
                direct_cache=direct_cache_path(st.session_state, {}),
            )
            st.session_state["stage_two_web_result"] = (outcome, csv_data, False)
        except (ValueError, OSError) as error:
            st.error(str(error))
    with st.expander("載入已保存的查核結果"):
        saved = st.file_uploader("批次查核結果 JSON", type=["json"], max_upload_size=64, key="stage_two_replay_file")
        if st.button("核對並顯示保存的結果", disabled=saved is None):
            try:
                outcome = checked_replay(saved.getvalue(), payload)
                st.session_state["stage_two_web_result"] = (outcome, b"", True)
            except (ValueError, TypeError, AttributeError, KeyError) as error:
                st.error(str(error))
    current = st.session_state.get("stage_two_web_result")
    if current is None:
        return
    outcome, csv_data, replayed = current
    if replayed:
        st.info("顯示已保存的查核結果。此次重播未呼叫 API。")
    if (outcome.get("manifest") or {}).get("simulated"):
        st.info("離線模擬結果")
    summary = outcome.get("summary") or {}
    if summary.get("paused_reason"):
        st.warning(summary["paused_reason"])
    st.write(f"已保存 {len(outcome['results'])} 筆方法結果")
    # 用這份結果自己的 manifest 判斷，不用畫面上的勾選框：顯示的可能是先前跑的或重播的結果。
    was_simulated = bool((outcome.get("manifest") or {}).get("simulated"))
    actual_source_summary(paper_outcome, bundle, outcome["results"], simulated=was_simulated)
    actual_judgment_summary(paper_outcome, outcome["results"], simulated=was_simulated,
                            variants=(outcome.get("manifest") or {}).get("variants") or (),
                            ready_ids=(pair.pair_id for pair in bundle.ready_pairs))
    direct_summary = (summary.get("efficiency") or {}).get("methods", {}).get("llm-direct")
    if direct_summary and not replayed:
        api = direct_summary["attributed_api_cost"]
        st.caption(f"方法 B 模型呼叫 {api['model_calls']} 次，重用 {api.get('reused_model_calls', 0)} 筆，"
                   f"模型耗時 {direct_summary['llm_seconds']:.2f} 秒，已回報費用 US$ {api['known_usd']:.6f}。"
                   + ("部分費用未回報。" if api["incomplete_cost"] else ""))
    originals = {p["pair_id"]: p["claim_text"] for p in payload["ready_pairs"]}
    rows = []
    status_labels = {"completed": "完成", "unverifiable": "無法查核", "source_input_limit": "來源超過模型上限",
                     "title_only": "僅有篇名", "missing_title": "缺少篇名", "input_limit": "引用句或篇名超過上限",
                     "identity_conflict": "書目身分衝突", "review_required": "配對待核對", "q1_stopped": "Q1 停止",
                     "retrieval_error": "來源取得失敗", "api_error": "模型呼叫失敗", "request_unknown": "請求未確認",
                     "snapshot_unverified": "來源未核實"}
    identity_labels = {"checked": "已核對", "pending": "待核對", "check_failed": "核對未成功",
                       "conflict": "書目身分衝突", "unknown": "未知"}
    decision_labels = {"T": "支持", "F": "不支持", "U": "資訊不足", "supported": "支持", "uncertain": "不確定", "unsupported": "不支持",
                       "fully_supported": "完整支持", "partially_supported": "部分支持",
                       "insufficient_evidence": "來源內容不足"}
    for row in outcome["results"]:
        case = row["case"]
        ref, evidence, result = (row.get(field) or {} for field in ("reference", "evidence", "model_result"))
        rows.append({
            "配對": case["pair_id"], "原始引用句": originals.get(case["pair_id"], case["claim_text"]), "判斷用引用句": case["claim_text"], "對應參考文獻": case["ref_raw"],
            "指定引用": (result.get("input") or {}).get("reference_number"),
            "篇名": ref.get("title"), "身分狀態": identity_labels.get(ref.get("identity_state"), ""), "方法": row["variant"],
            "分類": decision_labels.get(result.get("native_label") or row.get("label"), ""),
            "共同比較分類": ("資訊不足" if result.get("classification_scheme") in {"choice_tfu", "direct_tfu"} and row.get("label") == "uncertain"
                         else decision_labels.get(row.get("label"), "")),
            "模型": (result.get("api") or {}).get("model"), "Prompt 版本": result.get("prompt_version"),
            "分數": result.get("score"), "查核依據": row.get("decision_basis"),
            "文獻來源": evidence.get("url") or ref.get("url"),
            "查核狀態": status_labels.get(row["status"], "請參考說明"),
            "說明": "；".join(filter(None, (row.get("error"), evidence.get("note"), ref.get("note")))),
        })
    frame = pd.DataFrame(rows)
    if "分數" in frame and frame["分數"].isna().all():
        frame = frame.drop(columns="分數")
    if TEST_MODE:
        st.dataframe(frame, hide_index=True, width="stretch")
    if not csv_data:
        complete_source = (outcome.get("manifest") or {}).get("settings", {}).get("source_input") == COMPLETE_SOURCE
        csv_data = results_csv_bytes(outcome["results"], complete_source=complete_source)
    if TEST_MODE:
        st.download_button("下載查核結果 CSV", csv_data, "stage-two-results.csv", "text/csv", on_click="ignore")
    st.download_button("下載查核結果 JSON", json.dumps(outcome, ensure_ascii=False),
                       "stage-two-results.json", "application/json", on_click="ignore")


st.set_page_config(page_title="未獲來源支持引用偵測系統", layout="wide")
if not TEST_MODE:
    st.markdown("[返回引用查核首頁](./)")
    st.stop()
st.sidebar.markdown("[返回首頁](./)")

st.title("未獲來源支持引用偵測系統")
st.caption("進階查核｜先檢查轉檔與配對，再選擇方法、補件或載入保存的 JSON。一般查核請使用首頁。")
if TEST_MODE and st.toggle("查看新版結果介面示範（假資料）", value=False):
    interface_example()
    st.divider()
uploaded = st.file_uploader(
    "上傳待查核論文（PDF／DOCX，30 MB 以下）",
    type=list(SUPPORTED_EXTENSIONS), max_upload_size=30,
)
filename = uploaded.name if uploaded is not None else ""
data = uploaded.getvalue() if uploaded is not None else None

identity = (filename, sha256(data).hexdigest()) if data is not None else None
if st.session_state.get("converted_identity") != identity:
    st.session_state.pop("converted_document", None)
    st.session_state.pop("conversion_extraction", None)
    st.session_state.pop("handoff_bundle", None)
    st.session_state.pop("stage_two_web_result", None)
    st.session_state["converted_identity"] = identity

if st.button("分析引用", type="primary"):
    if data is None:
        st.error("請先上傳檔案。")
    else:
        try:
            converted = convert_document(data, filename)
            st.session_state["converted_document"] = converted
            extracted = extract_whole_paper(converted)
            st.session_state["conversion_extraction"] = extracted
            st.session_state["handoff_bundle"] = build_handoff_bundle(converted, extracted)
        except ConversionError as error:
            st.session_state.pop("converted_document", None)
            st.session_state.pop("conversion_extraction", None)
            st.session_state.pop("handoff_bundle", None)
            st.error(f"{error.code}：{error}")
        except HandoffValidationError as error:
            st.session_state.pop("handoff_bundle", None)
            st.error(f"交接資料檢查失敗：{error}")

result = st.session_state.get("converted_document")
if result is not None:
    st.success("論文已轉換，並完成引用與參考文獻的初步配對。")
    for warning in result.warnings:
        st.warning(warning)

    outcome = st.session_state.get("conversion_extraction")
    if outcome is not None:
        bundle = st.session_state.get("handoff_bundle")
        st.subheader("第一步｜引用擷取與配對")
        cited_sources = len({pair.reference.ref_id for pair in bundle.ready_pairs}) if bundle else 0
        claims = len({pair.claim_id for pair in outcome.pairs})
        st.write(
            f"參考文獻清單 {len(outcome.references)} 筆；辨識到帶引用的陳述 {claims} 段；"
            f"引用與來源的配對 {len(outcome.pairs)} 筆；已配對到 {cited_sources} 篇不同來源。"
        )
        st.caption("『帶引用的陳述』是正文中被程式切出的含引用文字，可能是一句或一段，不代表判斷正確。同一來源多次出現，或同一句引用多篇來源，都會增加配對筆數。")
        summary_cards([(len(outcome.references), "參考文獻總數", "neutral"),
                       (cited_sources, "已配對的被引來源", "green"),
                       (len(bundle.review_pairs) if bundle else 0, "待核對配對", "amber")])
        if bundle is not None:
            st.caption(
                f"已配對、可進入查核：{len(bundle.ready_pairs)} 筆；"
                f"需人工核對：{len(bundle.review_pairs)} 筆。"
            )
        with st.expander("查看辨識的參考文獻"):
            if outcome.references:
                st.dataframe([{
                    "ref ID": ref.ref_id, "參考文獻原文": ref.raw_text,
                    "篇名": ref.title,
                    "年份": ref.year, "DOI": ref.doi,
                    "原文位置": format_locations(ref.source_locations),
                } for ref in outcome.references], hide_index=True, width="stretch")
            else:
                st.info("尚未辨識到參考文獻條目。")
        for issue in outcome.issues:
            st.warning(issue.message)
        if bundle is not None and outcome.pairs:
            st.info("下表為引用配對預覽。新版 A／B 的分類與依據另顯示在查核結果。")
            st.caption("作者年份型文獻本來沒有原文編號；ref ID 是系統產生的識別碼。若無法對到文末書目，ref ID 與被引文獻會留空，原因顯示在配對狀態與錯誤狀態。")
            st.markdown(
                "**判斷結果**　"
                "<span style='background:#E8F5E9;color:#1B5E20;padding:3px 10px;border-radius:12px;font-weight:600'>支持</span> "
                "<span style='background:#FFF3E0;color:#A65300;padding:3px 10px;border-radius:12px;font-weight:600'>資訊不足</span> "
                "<span style='background:#FDECEC;color:#B42318;padding:3px 10px;border-radius:12px;font-weight:600'>不支持</span>",
                unsafe_allow_html=True,
            )
            frame = pd.DataFrame(whole_paper_result_rows(bundle))
            st.dataframe(
                frame if TEST_MODE else frame[[key for key in frame
                                               if not key.startswith(("方法 A", "方法 B"))]],
                hide_index=True, width="stretch",
                column_config={
                    "引用陳述": st.column_config.TextColumn(width="large"),
                    "被引文獻": st.column_config.TextColumn(width="large"),
                    "被引文獻篇名": st.column_config.TextColumn(width="large"),
                },
            )
        if bundle is not None and TEST_MODE:
            st.download_button(
                "下載結果表 CSV（含 A／B 空白欄位）", whole_paper_result_csv_bytes(bundle),
                file_name=result.document_id + "-results.csv", mime="text/csv",
            )
        if bundle is not None and outcome.pairs:
            if bundle.ready_pairs:
                review_controls(bundle, outcome)
            else:
                st.download_button("下載待核對清單", rows_to_csv_bytes(
                    complete_rows([], outcome.pairs, "")), "review.csv")

    if not TEST_MODE:
        st.stop()
    with st.expander("其他下載（團隊串接與資料核對）"):
        st.caption("以下檔案供團隊串接或人工核對；一般查看結果只需使用上方表格與 CSV。")
        st.download_button("下載 Markdown", result.markdown.encode("utf-8"),
                           file_name=result.document_id + ".md", mime="text/markdown")
        st.download_button("下載文件結構 JSON", json.dumps(result.to_dict(), ensure_ascii=False, indent=2),
                           file_name=result.document_id + ".json", mime="application/json")
        if outcome is not None:
            st.download_button(
                "下載完整擷取結果 JSON", json.dumps(asdict(outcome), ensure_ascii=False, indent=2),
                file_name=result.document_id + "-pairs.json", mime="application/json",
            )
        if outcome is not None and bundle is not None:
            st.caption("第二人交接檔只列出找到唯一 ref 的配對；缺失與歧義項目另列待核對。")
            st.download_button(
                "下載第二人交接 JSON", bundle.to_json_bytes(),
                file_name=result.document_id + "-handoff.json", mime="application/json",
            )
            st.download_button(
                "下載配對資料 CSV", pairing_preview_csv_bytes(bundle),
                file_name=result.document_id + "-pairing.csv", mime="text/csv",
            )
