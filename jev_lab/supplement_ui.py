"""Streamlit controls for comparing frozen and supplemented evidence."""
from hashlib import sha256
import json

import streamlit as st

from src.hybrid_retrieval import HybridRetriever, RetrievalCache, VERSION, simulated_retrieval_transport
from src.stage_two_models import OpenRouterTransport

from jev_lab.exports import comparison_csv, json_bytes
from jev_lab.offline import demo_transport
from jev_lab.supplement import (
    FrozenBatch, _has_fulltext, inspect_pdf, make_plan, matching_references, require_live_batch, run_comparison,
)


FILE_STATUS = {"accepted": "全文已核對且取得段落", "failed": "補件未採用", "unassigned": "尚未配對"}
ROW_STATUS = {"preserved": "沿用原結果", "rejudged": "已重判", "pending_q2": "尚待重判",
              "api_error": "模型呼叫失敗", "model_mismatch": "回傳模型不同",
              "request_unknown": "請求結果未確認"}


def _saved_batch(root):
    paths = sorted([*root.glob("*/results-*.json"), *root.glob("*/locard-v1-v9.json")],
                   key=lambda path: ("locard" not in path.name, -path.stat().st_mtime))
    choices = {str(path.relative_to(root)): path for path in paths}
    source = st.radio("原始批次來源", ["本機已保存批次", "已匯出的實驗 JSON"], horizontal=True)
    if source == "本機已保存批次":
        name = st.selectbox("選擇原始批次", choices, index=0, placeholder="這個工作區尚無批次")
        if name:
            return choices[name].read_bytes()
    else:
        uploaded = st.file_uploader("原始實驗結果 JSON", type=["json"], max_upload_size=100,
                                    key="supplement_baseline")
        if uploaded:
            return uploaded.getvalue()
    return None


def _evidence_view(record, side):
    row = record[side]
    result = row.get("model_result") or {}
    state = result.get("input") or {}
    source = record.get("evidence_" + side) or {}
    score, confidence = (result.get(key) for key in ("raw_score", "confidence"))
    st.write(f"結果 {row.get('label') or '未判定'}　原始分數 {score if score is not None else '—'}　"
             f"信心 {confidence if confidence is not None else '—'}　來源 {source.get('basis') or '—'}")
    if source.get("url"):
        st.text(source["url"])
    st.text(state.get("evidence") or "此筆沒有送出的證據文字。")


def _show_comparison(report, key):
    st.subheader("補傳前後比較")
    if report["simulated"]:
        st.warning("離線演練使用模擬 Q2 回應。")
    if report["summary"]["paused_reason"]:
        st.warning(report["summary"]["paused_reason"])
    summary = report["summary"]
    st.caption(f"分類改變 {summary['classification_changed']} 筆組別結果，"
               f"由未判定變為可判定 {summary['coverage_improved']} 筆組別結果。")
    st.caption("上述筆數依組別和配對計算。尚未使用人工標註。")
    st.download_button("下載比較 CSV", comparison_csv(report), "jev-fulltext-comparison.csv", "text/csv",
                       on_click="ignore", key=f"{key}_csv")
    st.download_button("下載比較 JSON", json_bytes(report), "jev-fulltext-comparison.json", "application/json",
                       on_click="ignore", key=f"{key}_json")
    group = st.selectbox("檢視組別", {g["id"]: g["name"] for g in report["settings"]},
                         format_func={g["id"]: g["name"] for g in report["settings"]}.get, key=f"{key}_group")
    rows = [row for row in report["results"] if row["group_id"] == group]
    st.dataframe([{
        "配對": row["pair_id"], "篇名": row["reference_title"], "引用句": row["claim"],
        "原證據": (row["evidence_before"] or {}).get("basis"),
        "補傳後證據": (row["evidence_after"] or {}).get("basis"),
        "原分類": row["before"].get("label"), "補傳後分類": row["after"].get("label"),
        "分類改變": row["classification_changed"], "恢復可判定": row["coverage_improved"],
        "狀態": ROW_STATUS.get(row["status"], row["status"]), "原因": row["reason"],
    } for row in rows], hide_index=True)
    lookup = {(row["document_id"], row["pair_id"]): row for row in rows}
    pair = st.selectbox("查看逐筆實際模型證據", lookup, index=None,
                        format_func=lambda key: f"{key[1]}　{lookup[key]['reference_title']}", key=f"{key}_pair")
    if pair:
        row = lookup[pair]
        st.text(row["claim"])
        before, after = st.columns(2)
        with before:
            st.markdown("**情境 A 原始證據**")
            _evidence_view(row, "before")
        with after:
            st.markdown("**情境 B 補傳後證據**")
            _evidence_view(row, "after")
            if row["status"] != "rejudged" and row["supplement_evidence"]:
                with st.expander("補件取得的候選文字"):
                    st.text(row["supplement_evidence"]["text"])


def render_supplement(root, model_config):
    st.subheader("全文補傳比較")
    st.caption("選擇已完成的 Jev 批次。系統沿用該批的引用配對、Q1、取證和組別設定。")
    try:
        raw = _saved_batch(root)
        if raw is None:
            return
        batch = FrozenBatch.read(raw)
    except (OSError, ValueError) as error:
        st.error(str(error))
        return
    ref_names = {}
    inventory = []
    for key, snapshots in batch.references.items():
        first = snapshots[0]
        title = (first.get("reference") or {}).get("title") or first["case"].get("title") or first["case"]["ref_raw"]
        basis = "、".join(sorted({(s.get("evidence") or {}).get("basis", "尚無證據") for s in snapshots}))
        full = sum(_has_fulltext(s) for s in snapshots)
        ref_names[key] = f"{key[1]}　{title}"
        inventory.append({"文獻編號": key[1], "篇名": title, "證據種類": basis,
                          "已取得全文的配對": f"{full}／{len(snapshots)}", "文件": key[0]})
    st.dataframe(inventory, hide_index=True)
    group_ids = st.multiselect("補傳後執行的既有實驗組", list(batch.groups), default=list(batch.groups),
                               format_func=lambda key: batch.groups[key].name, key=f"supp_groups_{batch.digest}")
    allow_existing = st.checkbox("也允許替換原本已取得的全文", value=False)
    uploaded = st.file_uploader("選擇多篇被引用文獻 PDF", type=["pdf"], accept_multiple_files=True,
                                 max_upload_size=50, key=f"supp_pdfs_{batch.digest}")
    archive = sorted(root.glob("supplements/*/comparison-*.json"), key=lambda path: -path.stat().st_mtime)
    with st.expander("開啟已保存的比較"):
        previous = st.selectbox("比較紀錄", archive, index=None, format_func=lambda path: (
            f"{path.parent.name}／{path.name.removesuffix('.json')}"))
        if previous and st.button("載入比較紀錄"):
            saved = json.loads(previous.read_bytes())
            if saved["frozen_report_sha256"] == batch.digest:
                st.session_state["supp_archive"] = saved
            else:
                st.warning("此比較屬於另一個原始批次。")
        saved = st.session_state.get("supp_archive")
        if saved and saved["frozen_report_sha256"] == batch.digest:
            with st.container(key="supp_archived_view"):
                _show_comparison(saved, "supp_archive_export")
    if not uploaded:
        return
    inputs = {sha256(file.getvalue()).hexdigest(): file for file in uploaded}
    file_keys = tuple((digest, file.name) for digest, file in inputs.items())
    if st.button("轉換 PDF 並找出候選書目"):
        with st.spinner("轉換 PDF 並核對首頁篇名與識別碼"):
            checked = [inspect_pdf(file.name, file.getvalue()) for file in inputs.values()]
        st.session_state["supp_files"] = (file_keys, checked)
    cached = st.session_state.get("supp_files")
    if not cached or cached[0] != file_keys:
        return
    checked = cached[1]
    assignments = {}
    for item in checked:
        matches = matching_references(batch, item)
        if not item.fulltext.ok:
            st.error(f"{item.name}　{item.fulltext.note}")
        else:
            st.caption(f"{item.name}　" + (
                "找到唯一吻合書目" if len(matches) == 1 else "請選擇書目後再檢查身分"))
        choices = [None, *ref_names]
        assignments[item.digest] = st.selectbox(
            f"確認 {item.name} 的書目", choices, index=choices.index(matches[0]) if len(matches) == 1 else 0,
            format_func=lambda key: ref_names[key] if key else "尚未配對",
            key=f"supp_ref_{batch.digest}_{item.digest}",
        )
    simulated = st.radio("補傳後判斷模式", (True, False), horizontal=True,
                         format_func=lambda value: "離線演練" if value else "真實檢索與 Q2 API")
    cap, confirmed = 0, simulated
    if not simulated:
        cap = st.number_input("本次全文檢索與 Q2 的 HTTP 請求上限", 1, 1000, 10)
        confirmed = st.checkbox("確認補傳全文可分批送往 OpenRouter，取證和判斷可能產生費用")
    view = (batch.digest, file_keys, assignments, group_ids, allow_existing, simulated)
    preview = st.button("確認配對並準備比較", disabled=not (group_ids and confirmed))
    execute = st.button("執行／續跑補傳後 Q2", type="primary", disabled=not (group_ids and confirmed))
    if preview or execute:
        try:
            with st.spinner("準備各引用的補傳證據與比較結果"):
                if not simulated:
                    require_live_batch(batch)
                transport = None if simulated else OpenRouterTransport(
                    model_config()["OPENROUTER_API_KEY"], max_requests=cap, retries=0)
                retriever = HybridRetriever(
                    simulated_retrieval_transport if simulated else transport,
                    RetrievalCache(root / "fulltext-cache" / f"{VERSION}.sqlite3"), simulated=simulated,
                )
                plan = make_plan(batch, checked, assignments, allow_existing=allow_existing, retriever=retriever,
                                 private_scope=str(root.resolve()))
                outcome = run_comparison(root, batch, group_ids, plan, simulated=simulated,
                                         transport=(demo_transport if simulated else transport) if execute else None,
                                         allow_existing=allow_existing)
            st.session_state["supp_result"] = (view, outcome)
        except (ValueError, OSError, RuntimeError) as error:
            st.error(str(error))
    saved = st.session_state.get("supp_result")
    if saved and saved[0] == view:
        outcome = saved[1]
        st.dataframe([{"檔案": file["name"], "書目": ref_names.get(tuple(file["reference"] or []), "—"),
                       "狀態": FILE_STATUS[file["status"]], "已取得段落的配對": file.get("prepared_pairs", 0),
                       "原因": file["reason"]} for file in outcome["files"]], hide_index=True)
        _show_comparison(outcome, "supp_current_export")
