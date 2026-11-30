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
from src.stage_two_models import VARIANTS
from src.stage_two_web import checked_replay, run_web_review


def format_locations(locations):
    return "; ".join(
        f"{location.locator}，行 {location.line_start}–{location.line_end}"
        for location in locations
    )


def local_review_folder():
    token = st.query_params.get("review")
    if not isinstance(token, str) or len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        token = uuid4().hex
        st.query_params["review"] = token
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


def review_controls(bundle):
    st.subheader("查核已配對引用")
    payload = json.loads(bundle.to_json_bytes())
    variants = st.multiselect("判斷方法", VARIANTS, default=["jev-v1", "llm-direct"])
    limit = st.number_input("本次最多查核幾筆", min_value=1, max_value=15,
                            value=min(5, max(1, len(bundle.ready_pairs))))
    st.caption("按配對順序選入已配對項目。待核對列會保留原因。每次手動執行上限 30 次模型 HTTP（含重試）。")
    simulate = st.checkbox("離線測試（模擬結果）", value=True)
    retry = st.checkbox("續跑時重試先前的 API 錯誤", value=False)
    manual = None
    with st.expander("手動上傳被引全文"):
        refs = {pair.reference.ref_id: pair.reference.raw_text for pair in bundle.ready_pairs}
        if refs:
            ref_id = st.selectbox("被引文獻對應書目", list(refs), format_func=refs.get)
            file = st.file_uploader("被引文獻檔案", type=["md", "markdown", "txt", "xml", "nxml", "jats",
                                                                        "html", "htm", "pdf"], key="stage_two_reference_file")
            if file:
                manual = (ref_id, ManualUpload(file.name, file.getvalue()))
            st.caption("先以檔案開頭的篇名與 DOI／arXiv ID 核對。同名或無法核對的檔案會退回自動取證。")
    if st.button("開始／續跑查核", type="primary", disabled=not variants):
        bar = st.progress(0, text="正在準備查核")
        try:
            outcome, csv_data = run_web_review(
                payload, tuple(variants), int(limit), local_review_folder(),
                {} if simulate else local_api_config(), simulated=simulate,
                upload=manual, retry_errors=retry,
                progress=lambda completed, total: bar.progress(
                    completed / total, text=f"已處理 {completed}／{total} 筆"
                ),
            )
            st.session_state["stage_two_web_result"] = (outcome, csv_data, False)
        except (ValueError, OSError) as error:
            st.error(str(error))
    with st.expander("載入已保存的查核結果"):
        saved = st.file_uploader("批次查核結果 JSON", type=["json"], key="stage_two_replay_file")
        if st.button("核對並顯示保存的結果", disabled=saved is None):
            try:
                outcome = checked_replay(saved.getvalue(), payload)
                st.session_state["stage_two_web_result"] = (outcome, b"", True)
            except (ValueError, TypeError, AttributeError) as error:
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
    rows = []
    for row in outcome["results"]:
        case = row["case"]
        ref, evidence, result = (row.get(field) or {} for field in ("reference", "evidence", "model_result"))
        rows.append({
            "配對": case["pair_id"], "原始引用句": case["claim_text"], "對應參考文獻": case["ref_raw"],
            "篇名": ref.get("title"), "身分狀態": ref.get("identity_state"), "方法": row["variant"],
            "分類": result.get("native_label") or row.get("label"), "共同比較分類": row.get("label"),
            "分數": result.get("score"), "證據種類": row.get("decision_basis"),
            "文獻來源": evidence.get("url") or ref.get("url"),
            "實際證據": (result.get("input") or {}).get("evidence"), "查核狀態": row["status"],
            "說明": "；".join(filter(None, (row.get("error"), evidence.get("note"), ref.get("note")))),
        })
    frame = pd.DataFrame(rows)
    st.dataframe(frame, hide_index=True, width="stretch")
    if not csv_data:
        csv_data = frame.to_csv(index=False).encode("utf-8-sig")
    st.download_button("下載查核結果 CSV", csv_data, "stage-two-results.csv", "text/csv", on_click="ignore")
    st.download_button("下載查核結果 JSON", json.dumps(outcome, ensure_ascii=False, indent=2),
                       "stage-two-results.json", "application/json", on_click="ignore")


st.set_page_config(page_title="未獲來源支持引用偵測系統", layout="wide")
st.title("未獲來源支持引用偵測系統")
st.caption("上傳 PDF 或 DOCX 論文，自動擷取引用並配對文末參考文獻。")
uploaded = st.file_uploader(
    "上傳待查核論文（PDF／DOCX，30 MB 以下）",
    type=list(SUPPORTED_EXTENSIONS), max_upload_size=30,
)
filename = uploaded.name if uploaded is not None else ""
data = uploaded.getvalue() if uploaded is not None else None

identity = (filename, sha256(data).hexdigest()) if data is not None else None
if st.session_state.get("converted_identity") != identity:
    st.session_state.pop("converted_document", None)
    st.session_state.pop("paper_extraction", None)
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
            st.session_state["paper_extraction"] = extracted
            st.session_state["handoff_bundle"] = build_handoff_bundle(converted, extracted)
        except ConversionError as error:
            st.session_state.pop("converted_document", None)
            st.session_state.pop("paper_extraction", None)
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

    outcome = st.session_state.get("paper_extraction")
    if outcome is not None:
        bundle = st.session_state.get("handoff_bundle")
        st.subheader("引用配對結果")
        cited_sources = len({pair.reference.ref_id for pair in bundle.ready_pairs}) if bundle else 0
        claims = len({pair.claim_id for pair in outcome.pairs})
        st.write(
            f"參考文獻清單 {len(outcome.references)} 筆；辨識到帶引用的陳述 {claims} 段；"
            f"引用與來源的配對 {len(outcome.pairs)} 筆；已配對到 {cited_sources} 篇不同來源。"
        )
        st.caption("『帶引用的陳述』是正文中被程式切出的含引用文字，可能是一句或一段，不代表判斷正確。同一來源多次出現，或同一句引用多篇來源，都會增加配對筆數。")
        if bundle is not None:
            st.caption(
                f"找到唯一 ref、可交第二人查來源：{len(bundle.ready_pairs)} 筆；"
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
            st.warning(f"{issue.code}：{issue.message}")
        if bundle is not None and outcome.pairs:
            st.info("下表為引用配對預覽。新版 A／B 的分數與證據另顯示在查核結果。")
            st.caption("作者年份型文獻本來沒有原文編號；ref ID 是系統產生的識別碼。若無法對到文末書目，ref ID 與被引文獻會留空，原因顯示在配對狀態與錯誤狀態。")
            st.markdown(
                "**暫定支持分類：** "
                "<span style='background:#E8F5E9;color:#1B5E20;padding:3px 10px;border-radius:12px;font-weight:600'>支持</span> "
                "<span style='background:#FFF3E0;color:#A65300;padding:3px 10px;border-radius:12px;font-weight:600'>不確定</span> "
                "<span style='background:#FDECEC;color:#B42318;padding:3px 10px;border-radius:12px;font-weight:600'>不支持</span>",
                unsafe_allow_html=True,
            )
            frame = pd.DataFrame(whole_paper_result_rows(bundle))
            st.dataframe(
                style_output_dataframe(frame, ["方法 A 支持分類（暫定）", "方法 B 支持分類（暫定）"]),
                hide_index=True, width="stretch",
                column_config={
                    "引用陳述": st.column_config.TextColumn(width="large"),
                    "被引文獻": st.column_config.TextColumn(width="large"),
                    "被引文獻篇名": st.column_config.TextColumn(width="large"),
                },
            )
        if bundle is not None:
            st.download_button(
                "下載結果表 CSV（含 A／B 空白欄位）", whole_paper_result_csv_bytes(bundle),
                file_name=result.document_id + "-results.csv", mime="text/csv",
            )
            if outcome.pairs:
                review_controls(bundle)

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
