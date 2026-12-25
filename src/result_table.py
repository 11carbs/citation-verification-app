"""結果頁的逐筆表：四欄（判斷結果、引用句、被引文獻、來源證據）。

這一層只負責把查核結果整理成要顯示的列，不做任何判斷。兩件事要守住：

1. **沒有的東西就留空，不補值。** 方法 B 與 Jev 的四選一題型都不回傳 0–1 分數，
   只有 noul 題型有。欄位填「—」比填一個看起來有憑有據的數字安全。
2. **「無法查核」一定要帶原因。** 取不到全文、書目認不出、模型呼叫失敗是三件
   不同的事，在表上不可以只寫「無法查核」就算了。
"""

from __future__ import annotations

import csv
import json
import io
from html import escape

from src.results_dashboard import PairOutcome, UNVERIFIABLE


COLUMNS = ("判斷結果", "分數", "依據", "原因", "引用句", "原句", "引用標記",
           "被引文獻", "被引文獻篇名", "連結", "來源文字", "pair_id", "ref_id", "status")


def evidence_sent(row: dict) -> str:
    """實際送進判斷模型的證據文字。

    以模型的輸入為準，不是以取證層抓到什麼為準——兩者不一致時，使用者要看到的
    是模型真的讀過的那一段。
    """
    model = row.get("model_result") or {}
    sent = (model.get("input") or {}).get("evidence")
    if isinstance(sent, str) and sent.strip():
        return sent
    if row.get("status") in {"unverifiable", "source_input_limit"}:
        return ""
    evidence = row.get("evidence") or {}
    text = evidence.get("text")
    return text if isinstance(text, str) else ""


def _reference_link(case: dict, reference: dict) -> str:
    if reference.get("unregistered_doi") and not reference.get("url"):
        return f"https://doi.org/{reference['doi']}"  # The links in the entry lead to a DOI that does not exist.
    for value in (reference.get("url"), case.get("url")):
        if isinstance(value, str) and value.startswith(("http://", "https://")):
            return value
    for value in (reference.get("doi"), case.get("doi")):
        if isinstance(value, str) and value.strip():
            return f"https://doi.org/{value.strip().removeprefix('https://doi.org/')}"
    return ""


def build_result_rows(results: list[dict], variant: str,
                      outcomes: dict[str, PairOutcome],
                      originals: dict[str, str] | None = None) -> list[dict]:
    """逐筆表的列，順序照結果列的原順序（＝原配對順序）。

    ``originals`` 是一句多篇被切成子句之前的原句（``{pair_id: 原句}``）。
    一定要一起顯示，否則人工無法核對切點對不對。
    """
    rows: list[dict] = []
    seen: set[str] = set()
    for row in results:
        if row.get("variant") != variant:
            continue
        case = row.get("case") or {}
        pair_id = case.get("pair_id")
        if not pair_id or pair_id in seen:
            continue
        seen.add(pair_id)
        outcome = outcomes.get(pair_id)
        if outcome is None:
            continue
        reference = row.get("reference") or {}
        model = row.get("model_result") or {}
        api = model.get("api") or {}
        direct = variant == "llm-direct"
        rows.append({
            "判斷結果": outcome.category,
            "方法": variant,
            **({"完整輸入 SHA256": model.get("input_sha256", ""),
                "來源 SHA256": model.get("source_sha256", ""),
                "來源處理": (row.get("evidence") or {}).get("note", ""),
                "執行錯誤": row.get("error", "")} if variant in {"jev-tfu", "gpt-source-tfu"} else {}),
            "指定引用": (model.get("input") or {}).get("reference_number", ""),
            "Prompt 版本": model.get("prompt_version", ""),
            "模型": api.get("model", ""),
            "實際輸入": json.dumps(model["input"], ensure_ascii=False) if model.get("input") else "",
            "T/F/U": model.get("native_label", "") if model.get("classification_scheme") in
                     {"choice_tfu", "direct_tfu"} and outcome.category != UNVERIFIABLE else "",
            "請求模型": api.get("requested_model"), "回傳模型": api.get("returned_model") or api.get("model"),
            "耗時秒數": api.get("elapsed_seconds"), "費用美元": api.get("cost_usd"),
            "費用來源": api.get("cost_basis"),
            "分數": "" if outcome.score is None else (str(outcome.score) if direct else f"{outcome.score:.2f}"),
            "依據": outcome.basis if outcome.category != UNVERIFIABLE else "",
            "原因": outcome.reason or (
                (row.get("evidence") or {}).get("note", "")
                if "已取得全文，但全文超過 JEV 輸入上限" in (row.get("evidence") or {}).get("note", "") else ""
            ),
            "引用句": case.get("claim_text", ""),
            "原句": (case.get("claim_text", "") if direct and model.get("classification_scheme") == "direct_tfu"
                   else (originals or {}).get(pair_id, "")),
            "引用標記": case.get("citation_marker", ""),
            "被引文獻": case.get("ref_raw", ""),
            "被引文獻篇名": reference.get("title") or case.get("title") or "",
            "連結": _reference_link(case, reference),
            "來源文字": evidence_sent(row) if variant not in ("jev-tfu", "gpt-source-tfu") or model.get("input") else "",
            "pair_id": pair_id,
            "ref_id": case.get("ref_id", ""),
            "status": outcome.status,
            **({
                "JEV 分類": outcome.label,
                "手動上傳紀錄": next((part for part in ((row.get("evidence") or {}).get("note") or "").split("；")
                                   if part.startswith("手動上傳")), ""),
                "來源查詢紀錄": (row.get("evidence") or {}).get("note", ""),
                "篇名相關性": {"related": "相關", "uncertain": "不確定", "unrelated": "不相關"}.get(
                    (row.get("q1") or {}).get("choice"), ""),
                "來源網址": (row.get("evidence") or {}).get("url", ""),
                "信心值": model.get("confidence"),
                **{f"{k} 機率": (model.get("probabilities") or {}).get(k) for k in "TFU"},
                "請求識別碼": api.get("request_id", ""),
            } if variant == "jev-tfu" else {}),
            **({"模型分類": model.get("native_label", ""), "原始回應": model.get("raw_response", ""),
                "手動上傳紀錄": next((part for part in ((row.get("evidence") or {}).get("note") or "").split("；")
                                   if part.startswith("手動上傳")), ""),
                "來源網址": (row.get("evidence") or {}).get("url", ""),
                "請求識別碼": api.get("request_id", "")} if variant == "gpt-source-tfu" else {}),
            **({
                "模型分類": outcome.label, "錯誤詳情": row.get("error") or "",
                "實際送出篇名": (model.get("input") or {}).get("title", ""),
                "請求模型": api.get("requested_model"), "回傳模型": api.get("returned_model"),
                "請求識別碼": api.get("request_id"), "耗時秒數": api.get("elapsed_seconds"),
                "費用美元": api.get("cost_usd"), "費用來源": api.get("cost_basis"),
                "重用既有請求": api.get("reused", False) if api else "",
            } if direct else {}),
        })
    return rows


def complete_rows(rows, pairs, method):
    """Include unmatched and not-yet-run rows in original document order."""
    index = {row["pair_id"]: row for row in rows}
    output = []
    for pair in pairs:
        ref = pair.reference
        row = dict(index.get(pair.pair_id, {}))
        status = ("待人工核對" if pair.match_status != "matched" else
                  "尚未執行" if not row else row["判斷結果"])
        row.update({"pair_id": pair.pair_id, "方法": method, "查核狀態": status,
                    "判斷結果": status, "引用句": pair.claim_text, "原句": pair.claim_text,
                    "引用標記": pair.citation_marker, "被引文獻": ref.raw_text if ref else "",
                    "被引文獻篇名": row.get("被引文獻篇名") or (ref.title if ref else ""),
                    "原因": pair.error_message or row.get("原因") or
                    ("尚未執行，請續跑" if status == "尚未執行" else "")})
        output.append(row)
    return output


def filter_rows(rows: list[dict], category: str | None) -> list[dict]:
    if not category:
        return rows
    return [row for row in rows if row["判斷結果"] == category]


# Excel 單一儲存格最多 32,767 字元，超過會截斷或把內容擠到別列。
CSV_CELL_CHARS = 32_000
_CSV_EXCERPT_CHARS = 1_000


def _csv_cell(name: str, value):
    """長文只留開頭並寫明原長度；完整來源在網頁明細，指紋另列於 SHA256 欄。"""
    if not isinstance(value, str) or len(value) <= CSV_CELL_CHARS:
        return value
    if name == "實際輸入":
        try:
            state = json.loads(value)
        except ValueError:
            state = None
        if isinstance(state, dict):
            short = json.dumps({key: _csv_excerpt(item) if isinstance(item, str) else item
                                for key, item in state.items()}, ensure_ascii=False)
            if len(short) <= CSV_CELL_CHARS:
                return short
    return _csv_excerpt(value)


def _csv_excerpt(text: str) -> str:
    if len(text) <= _CSV_EXCERPT_CHARS:
        return text
    return f"{text[:_CSV_EXCERPT_CHARS]}…（節錄，原文共 {len(text)} 字元）"


def full_review_bytes(review, method, rows):
    """Preserve both models' records, including raw outputs, plus unrun rows."""
    return json.dumps({**review, "selected_method": method, "full_rows": rows},
                      ensure_ascii=False).encode("utf-8")


def rows_to_csv_bytes(rows: list[dict]) -> bytes:
    """utf-8-sig，Excel 開中文不會變亂碼。"""
    buffer = io.StringIO()
    extra = tuple(dict.fromkeys(key for row in rows for key in row if key not in COLUMNS and key != "來源證據"))
    columns = COLUMNS + extra
    if "JEV 分類" in extra or ("模型分類" in extra and not any(r.get("分數") for r in rows)):
        columns = tuple(key for key in columns if key != "分數")
    writer = csv.DictWriter(buffer, fieldnames=columns, extrasaction="ignore")
    writer.writeheader()
    for row in rows:
        writer.writerow({name: _csv_cell(name, row.get(name, row.get("來源證據", "") if name == "來源文字" else ""))
                         for name in columns})
    return buffer.getvalue().encode("utf-8-sig")


def highlight_marker(text: str, marker: str) -> str:
    """把引用標記標黃。

    ⚠️ 先 escape 再插標籤。這些文字來自使用者上傳的 PDF／DOCX，而結果頁是用
    ``unsafe_allow_html`` 畫的；順序反過來就等於讓論文內容直接變成網頁的一部分。
    """

    safe = escape(text)
    if not marker:
        return safe
    safe_marker = escape(marker)
    if safe_marker not in safe:
        return safe
    tag = f'<mark style="background:#FEF3C7;padding:0 2px;border-radius:3px">{safe_marker}</mark>'
    return safe.replace(safe_marker, tag)
