"""Independent Streamlit controls for preparing papers and comparing Q2 groups."""
from collections import Counter
from dataclasses import asdict
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import tomllib
from uuid import uuid4

import streamlit as st

from src.document_conversion import ConversionError, convert_document
from src.handoff_bundle import build_handoff_bundle
from src.stage_two_run import _write_json
from src.whole_paper import extract_whole_paper

from jev_lab.config import BASELINE_ID, INPUT_FIELDS, Group, defaults
from jev_lab.exports import group_csv, group_json, json_bytes
from jev_lab.offline import DemoProvider, demo_transport
from jev_lab.runner import Lab, live_components
from jev_lab.supplement_ui import render_supplement


FIELD_NAMES = {
    "claim": "引用句", "evidence": "來源證據", "evidence_type": "證據種類",
    "verified_source_title": "核對後的篇名",
}


def _folder():
    token = st.query_params.get("lab") or st.session_state.get("jev_lab_token") or ""
    if not re.fullmatch(r"[0-9a-f]{32}", token):
        token = uuid4().hex
    st.session_state["jev_lab_token"] = token
    if st.query_params.get("lab") != token:
        st.query_params["lab"] = token
    base = os.environ.get("JEV_LAB_OUTPUT_DIR") or Path(__file__).parent / "runtime"
    return Path(base) / token


def _load_catalog(path):
    initial = defaults()
    if not path.is_file():
        return initial
    items = json.loads(path.read_text(encoding="utf-8"))
    presets = {group.id: group for group in initial}
    groups = [initial[0]]
    for item in items:
        group_id = item["id"]
        if group_id == BASELINE_ID or (group_id == "preset-v1" and not item["prompt"].strip()):
            continue
        if group_id in presets and item["prompt"] == "":
            groups.append(presets[group_id])
        else:
            groups.append(Group(**{**item, "fields": tuple(item["fields"])}))
    return groups


def _save_catalog(path, groups):
    path.parent.mkdir(parents=True, exist_ok=True)
    _write_json(path, [asdict(group) for group in groups if not group.baseline])


def _editor(path, groups):
    by_id = {group.id: group for group in groups}
    with st.expander("新增或編輯實驗組"):
        selected = st.selectbox("編輯對象", ["new", *by_id], key="lab_editor",
                                format_func=lambda key: "新增實驗組" if key == "new" else by_id[key].name)
        if selected == BASELINE_ID:
            st.json(by_id[selected].question())
            st.caption("使用正式 jev-v1 的題型、欄位與 0.40／0.70 門檻。")
            return
        group = by_id.get(selected, Group("new", ""))
        revision = st.session_state.get("lab_edit_revision", 0)
        key = f"lab_edit_{selected}_{revision}"
        kind = st.radio("題型", ["noul", "choice"], index=int(group.kind == "choice"),
                        format_func=lambda value: value.title(), horizontal=True, key=f"{key}_type")
        options = list(group.criteria.items())
        size = (st.selectbox("Choice 選項數", [2, 3], index=int(len(options) == 3), key=f"{key}_size")
                if kind == "choice" else 0)
        with st.form(key):
            name = st.text_input("組別名稱", value=group.name)
            prompt = st.text_area("Q2 Prompt", value=group.prompt, height=180)
            fields = st.multiselect("送給模型的欄位", INPUT_FIELDS, default=group.fields,
                                    format_func=FIELD_NAMES.__getitem__)
            lower, upper, confidence = group.lower, group.upper, group.confidence_min
            entries = []
            if kind == "noul":
                left, right = st.columns(2)
                lower = left.number_input("不確定起點", 0.0, 1.0, group.lower, step=0.01, format="%.2f")
                upper = right.number_input("支持起點", 0.0, 1.0, group.upper, step=0.01, format="%.2f")
            else:
                for index in range(size):
                    label, definition = options[index] if index < len(options) else ("", "")
                    left, right = st.columns([1, 3])
                    label = left.text_input(f"選項 {index + 1}", value=label)
                    definition = right.text_input(f"選項 {index + 1} 的定義", value=definition)
                    entries.append((label.strip(), definition.strip()))
                confidence = st.number_input("最低信心值（0 表示不限）", 0.0, 1.0, group.confidence_min,
                                             step=0.01, format="%.2f")
            save = st.form_submit_button("儲存設定")
        if save:
            try:
                if not name.strip():
                    raise ValueError("請填寫組別名稱。")
                if len(dict(entries)) != len(entries):
                    raise ValueError("Choice 選項名稱不能重複。")
                group_id = uuid4().hex if selected == "new" else selected
                edited = Group(group_id, name.strip(), prompt, kind, tuple(fields), dict(entries),
                               lower, upper, confidence)
                updated = [edited if row.id == selected else row for row in groups]
                _save_catalog(path, updated + ([edited] if selected == "new" else []))
            except (OSError, ValueError) as error:
                st.error(str(error))
            else:
                st.session_state["lab_edit_revision"] = revision + 1
                st.session_state["lab_catalog_message"] = f"已儲存 {edited.name}。"
                st.rerun()
        if selected != "new" and st.checkbox("確認刪除此組設定", key=f"{key}_delete"):
            if st.button("刪除組別", key=f"{key}_confirm"):
                _save_catalog(path, [row for row in groups if row.id != selected])
                st.session_state["lab_edit_revision"] = revision + 1
                st.session_state["lab_catalog_message"] = "已移除組別設定。"
                st.rerun()


def _model_config():
    secrets_path = os.environ.get("JEV_LAB_SECRETS_FILE")
    external = {}
    if secrets_path:
        with Path(secrets_path).open("rb") as file:
            external = tomllib.load(file)
    config = {}
    for key in ("OPENROUTER_API_KEY", "OPENALEX_API_KEY", "S2_API_KEY"):
        value = os.environ.get(key) or external.get(key)
        if not value:
            try:
                value = st.secrets.get(key)
            except FileNotFoundError:
                pass
        config[key] = value if isinstance(value, str) else ""
    return config


def _downloads(report):
    api = report["summary"]["api"]
    st.subheader("實驗結果")
    if report["preparation"]["simulated"]:
        st.warning("離線模擬結果使用合成證據與固定答案，只供操作測試。")
    if report["summary"]["paused_reason"]:
        st.warning(report["summary"]["paused_reason"])
    st.caption(f"此批累計模型回應 {api['model_calls']} 次、HTTP 嘗試 {api['http_attempts']} 次、"
               f"API 已回報 US$ {api['known_usd']:.6f}。")
    if api["incomplete_cost"]:
        st.caption("有請求未回報完整費用。")
    st.download_button("下載完整 JSON", json_bytes(report), "jev-lab.json", "application/json",
                       on_click="ignore")
    for group in report["settings"]:
        group_id = group["id"]
        rows = [row for row in report["results"] if row["group_id"] == group_id]
        with st.expander(group["name"], expanded=True):
            states = Counter(row["status"] for row in rows)
            st.caption(f"分類成功 {sum(row['label'] is not None for row in rows)}／{len(rows)} 筆。"
                       f"尚待準備或判斷 {states['pending_preparation'] + states['pending_q2']} 筆。")
            st.dataframe([{
                "配對": row["pair_id"], "引用句": row["claim"], "篇名": row["reference_title"],
                "Q1": row["q1_choice"], "證據種類": row["evidence_basis"], "分類": row["label"],
                "原始分數": (row["model_result"] or {}).get("raw_score"),
                "信心": (row["model_result"] or {}).get("confidence"),
                "狀態": row["status"], "說明": row["reason"],
            } for row in rows], hide_index=True)
            st.download_button("下載組別 CSV", group_csv(report, group_id),
                               f"{group_id}-results.csv", "text/csv", on_click="ignore", key=f"lab_csv_{group_id}")
            st.download_button("下載組別 JSON", group_json(report, group_id), f"{group_id}-results.json",
                               "application/json", on_click="ignore", key=f"lab_json_{group_id}")


def render():
    st.set_page_config(page_title="Jev 實驗", layout="wide")
    st.title("Jev Q2 實驗")
    root = _folder()
    if st.radio("實驗工作", ["原始 Q2 實驗", "全文補傳比較"], horizontal=True, key="lab_workspace") == "全文補傳比較":
        render_supplement(root, _model_config)
        return
    st.caption("上傳一份待查核論文。每筆引用的 Q1 與證據先保存一次，再交給所選組別各自執行 Q2。")
    path = root / "groups.json"
    groups = _load_catalog(path)
    if message := st.session_state.pop("lab_catalog_message", ""):
        st.success(message)
    _editor(path, groups)
    available = {group.id: group for group in groups}
    ready = [group.id for group in groups if group.baseline or group.prompt.strip()]
    blanks = [group.name for group in groups if group.id not in ready]
    if blanks:
        st.caption("填入 Prompt 並儲存後即可勾選：" + "、".join(blanks))
    selected = st.multiselect("執行組別", ready, default=[BASELINE_ID],
                              format_func=lambda key: available[key].name, key="lab_selected")
    active = [available[key] for key in selected]
    simulated = st.radio("執行模式", [True, False], format_func=lambda value: (
        "離線模擬" if value else "真實 API"), horizontal=True, key="lab_simulated")
    upload = st.file_uploader("待查核論文 PDF", type=["pdf"], max_upload_size=30, key="lab_paper")
    if upload is None:
        return
    content = upload.getvalue()
    identity = (upload.name, sha256(content).hexdigest())
    try:
        if st.session_state.get("lab_parsed_identity") != identity:
            with st.spinner("解析 PDF 並配對引用與參考文獻"):
                document = convert_document(content, upload.name)
                bundle = build_handoff_bundle(document, extract_whole_paper(document))
            st.session_state["lab_parsed"] = bundle
            st.session_state["lab_parsed_identity"] = identity
        bundle = st.session_state["lab_parsed"]
        lab = Lab(root, json.loads(bundle.to_json_bytes()), simulated=simulated)
    except (ConversionError, ValueError, OSError) as error:
        st.error(str(error))
        return
    count = len(bundle.ready_pairs)
    st.caption(f"已配對 {count} 筆，待人工核對 {len(bundle.review_pairs)} 筆。")
    limit = st.number_input("從第一筆起納入的查核筆數", 1, max(count, 1), min(3, max(count, 1)),
                            key=f"lab_limit_{identity[1]}")
    cap, confirmed = 0, simulated
    if not simulated:
        cap = st.number_input("本次 OpenRouter HTTP 請求上限（Q1、全文檢索及 Q2 合計）", 1, 1000, 10)
        confirmed = st.checkbox("允許將清理後的被引正文分批送往 OpenRouter 並執行模型判斷", value=False,
                                key=f"lab_live_confirm_{identity[1]}")
    execute = st.button("執行／續跑實驗", type="primary", disabled=not (active and confirmed and count))
    classify = st.button("只用已保存結果重新分類", disabled=not active)
    view = (str(lab.path), [asdict(group) for group in active], limit)
    try:
        if execute:
            if simulated:
                transport, provider = demo_transport, DemoProvider()
            else:
                transport, provider = live_components(_model_config(), cap, root / "fulltext-cache")
            progress = st.progress(0, text="準備資料與執行所選組別")
            outcome = lab.run(active, limit, transport, provider,
                              progress=lambda done, total: progress.progress(done / total, text=f"已處理 {done}／{total} 筆配對"))
            st.session_state["lab_result"] = (view, outcome)
        elif classify:
            st.session_state["lab_result"] = (view, lab.report(active, limit))
    except (ValueError, OSError) as error:
        st.error(str(error))
    saved = st.session_state.get("lab_result")
    if saved and saved[0] == view:
        _downloads(saved[1])
    elif saved and active:
        st.info("目前設定已變更。可先用已保存結果重新分類，再續跑尚未送出的設定。")
