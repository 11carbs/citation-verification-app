"""Public Streamlit presentation. Never rewrite submitted or exported records."""
import re
from html import escape
from pathlib import Path
from urllib.parse import urlsplit

import streamlit as st


def text(value):
    return escape(str(value or ""))


def header(step):
    labels = ["上傳論文", "查核", "結果"]
    steps = "".join(
        f'<span class="{"current" if i == step else "done" if i < step else ""}">'
        f'<b>{"✓" if i < step else i}</b>{label}</span>'
        for i, label in enumerate(labels, 1)
    )
    return f"""<div class="mast step{step}"><div class="brand">
學術引用查核</div>
    <nav aria-label="查核流程">{steps}</nav></div>"""


def setup(review):
    st.html(Path(__file__).with_name("review.css"))
    slot = st.empty()
    slot.html(header(1 if not review else 2 if review.get("summary", {}).get("paused_reason") else 3))
    return slot


def progress(slot, name, done=None, total=None):
    if total:
        percent = done * 100 // total
        message = f"已處理 {done}／{total} 筆引用配對"
        meter = f'<strong>{percent}%</strong></div><progress value="{done}" max="{total}"></progress>'
    else:
        message, meter = "正在準備查核…", "</div><progress></progress>"
    slot.html(header(2) + f"""<div class="working">
    <h2>正在查核引用</h2><div class="filename">{text(name)}</div>
    <div class="meter">{message}{meter}
    <small>查核期間請保持此分頁開啟。</small></div>""")


TONES = {"支持": "yes", "不支持": "no", "資訊不足": "maybe", "無法查核": "unknown"}


def summary(cards, total, pending, review):
    tiles = "".join(
        f'<div class="{TONES[label]}"><span>{label}</span><b>{count}</b>'
        f'<small>{share:.1f}%</small></div>'
        for label, count, share in cards[1:]
    )
    st.html(f'<div class="totals">{tiles}</div>')
    if review or pending:
        st.caption(f"已執行 {total - pending} 筆 · 尚未執行 {pending} 筆 · 待人工核對 {review} 筆。"
                   "百分比以已執行筆數計算。")


def groups(rows, pairs):
    # Keep separate occurrences of identical text distinct, even after filtering.
    by_id = {p.pair_id: p for p in pairs}
    grouped = {}
    for row in rows:
        pair = by_id[row["pair_id"]]
        key = (pair.citation_group_id or pair.pair_id, pair.claim_id, pair.claim_text)
        grouped.setdefault(key, []).append(row)
    return list(grouped.values())


def entry(row):
    label = row["判斷結果"]
    title = row.get("實際送出篇名") or row.get("被引文獻篇名") or "篇名待確認"
    number = re.match(r"\s*(\[\d+\])", row.get("被引文獻", ""))
    marker = row.get("指定引用") or (number[1] if number else row.get("引用標記"))
    if str(marker).isdigit():
        marker = f"[{marker}]"
    basis = "篇名" if row.get("實際送出篇名") else row.get("依據")
    link = row.get("連結") or row.get("來源網址") or ""
    more = ""
    try:
        if urlsplit(link).scheme in ("http", "https"):
            more = f'<a href="{text(link)}" target="_blank" rel="noopener noreferrer">開啟來源 ↗</a>'
    except ValueError:
        pass
    for key in ("被引文獻", "手動上傳紀錄", "錯誤詳情"):
        if row.get(key):
            more += f'<div><b>{key}</b>{text(row[key])}</div>'
    if row.get("來源文字"):
        more += f'<b>查核使用的{text(basis)}</b><pre tabindex="0">{text(row["來源文字"])}</pre>'
    if "全文超過" in row.get("來源處理", ""):
        more += f'<div>{text(row["來源處理"])}</div>'
    reason = f'<div class="why">{text(row["原因"])}</div>' if row.get("原因") else ""
    return f"""<details class="ref"><summary>
    <span class="title"><span class="target">{text(marker)}</span>{text(title)}{reason}</span>
    <small>{text(basis)}</small><span class="tag {TONES.get(label, "unknown")}">{text(label)}</span>
    </summary><div class="more">{more or "尚無書目或來源資料"}</div></details>"""


def details(rows, pairs):
    st.html('<h2 class="listheading">引用明細</h2>')
    labels = ["全部", *TONES, "待人工核對", "尚未執行"]
    counts = {label: sum(r["判斷結果"] == label for r in rows) for label in labels}
    counts["全部"] = len(rows)
    category = st.radio("篩選結果", [x for x in labels if counts[x] or x == "全部"],
                        format_func=lambda x: f"{x}  {counts[x]}", horizontal=True,
                        label_visibility="collapsed", key="result_filter")
    visible = [r for r in rows if category == "全部" or r["判斷結果"] == category]
    blocks = groups(visible, pairs)
    # Limit the amount of full source text sent to the browser on long papers.
    start = 0
    page_size = 20
    if len(blocks) > page_size:
        start = st.selectbox("顯示範圍", range(0, len(blocks), page_size),
                             format_func=lambda i: f"第 {i+1}–{min(i+page_size, len(blocks))} 組，共 {len(blocks)} 組",
                             width=220, label_visibility="collapsed")
    html = []
    for i, block in enumerate(blocks[start:start+page_size], start+1):
        refs = "".join(entry(r) for r in block)
        html.append(f'<section><div class="claim"><i>{i:02}</i>'
                    f'<div>{text(block[0]["引用句"])}</div></div>{refs}</section>')
    st.html('<div class="citations">' + "".join(html) + "</div>")
