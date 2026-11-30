"""把解析層的 ``citation-batch.v1`` JSON 轉成本層用的 ``CitationPair``（第二人）。

這是交接的收件端。解析層產生 JSON（``handoff_bundle.py``），這裡負責讀進來，
contract 寫在 ``docs/document-handoff-v1.md``。

三件事是這個模組存在的理由：

1. **``ref_id`` 是字串，``ref_number`` 必須是 int。** 解析層的代號長 ``ref_n_1``、
   ``ref_a_012``，而 ``pipeline._validate_reference`` 會驗 ``type(...) is int``。
   這裡配流水號，同時把原始代號留在 ``CitationPair.ref_id``，輸出才對得回那份 JSON。
2. **只有 ``ready_pairs`` 送查。** contract：「只有 matched 的項目送入來源查詢；
   ambiguous 保留至少兩個候選，不任選其一」。``review_pairs`` 另外回傳，
   依 2026-11-10 第 4 點記為無法查核，不做人工補查也不猜。
3. **把 title／doi／url 帶過去。** 這些欄位以前在交接處被丟掉，解析層填了也沒人用。
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import re

from src.schemas import CitationPair, ReferenceMatchStatus

SCHEMA_VERSION = "citation-batch.v1"
_TRAILING_NUMBER_RE = re.compile(r"(\d+)\s*$")
# JSON 裡是英文狀態名，本層的 enum 值是中文顯示字串，所以要明表對照，
# 不可以用 ReferenceMatchStatus(status) 直接轉。
_STATUS = {
    "matched": ReferenceMatchStatus.MATCHED,
    "missing_reference": ReferenceMatchStatus.MISSING_REFERENCE,
    "ambiguous": ReferenceMatchStatus.AMBIGUOUS,
    "unparsed": ReferenceMatchStatus.UNPARSED,
}


class HandoffFormatError(ValueError):
    """JSON 不符合 contract。寧可明確失敗，也不要讀出一半的東西往下送。"""


@dataclass(frozen=True, slots=True)
class IntakeResult:
    document_id: str
    filename: str
    ready: tuple[CitationPair, ...]
    review: tuple[CitationPair, ...]
    issues: tuple[str, ...]

    @property
    def unverifiable_count(self) -> int:
        return len(self.review)


def load_citation_batch(payload: bytes | str | dict) -> IntakeResult:
    """讀一份 ``citation-batch.v1``。格式不符直接丟 ``HandoffFormatError``。"""

    data = payload if isinstance(payload, dict) else json.loads(
        payload.decode("utf-8") if isinstance(payload, bytes) else payload)
    if not isinstance(data, dict):
        raise HandoffFormatError("最外層不是物件")
    version = data.get("schema_version")
    if version != SCHEMA_VERSION:
        # 版本不符就停。硬讀下去的話，欄位改名會變成「某些欄位默默是空的」，
        # 那種錯在輸出表上看不出來。
        raise HandoffFormatError(f"schema_version 是 {version!r}，本層只讀 {SCHEMA_VERSION!r}")

    numbers = _assign_numbers(data)
    ready = tuple(_pair(item, numbers) for item in _items(data, "ready_pairs"))
    review = tuple(_pair(item, numbers) for item in _items(data, "review_pairs"))
    issues = tuple(
        f"{issue.get('code', '')}：{issue.get('message', '')}".strip("：")
        for issue in data.get("issues", []) if isinstance(issue, dict))
    return IntakeResult(document_id=str(data.get("document_id", "")),
                        filename=str(data.get("filename", "")),
                        ready=ready, review=review, issues=issues)


def _items(data: dict, key: str) -> list[dict]:
    items = data.get(key, [])
    if not isinstance(items, list):
        raise HandoffFormatError(f"{key} 不是陣列")
    return [item for item in items if isinstance(item, dict)]


def _assign_numbers(data: dict) -> dict[str, int]:
    """``ref_id`` 字串 → 穩定的 int 編號。

    代號尾巴的數字彼此不重複時就用它（``ref_n_7`` → 7），輸出表上的編號才會跟
    論文裡的 ``[7]`` 一致。只要有任何重複就整份改用流水號——寧可編號跟原文對不起來，
    也不可以兩條不同的 ref 拿到同一個號碼，那會讓手動上傳與快取互相竄位。
    """

    seen: list[str] = []
    for key in ("references", "ready_pairs", "review_pairs"):
        for item in _items(data, key):
            ref = item if key == "references" else item.get("reference")
            ref_id = str((ref or {}).get("ref_id", "")).strip()
            if ref_id and ref_id not in seen:
                seen.append(ref_id)
    suffixes = [_TRAILING_NUMBER_RE.search(ref_id) for ref_id in seen]
    if all(suffixes) and len({int(m.group(1)) for m in suffixes}) == len(seen):
        return {ref_id: int(m.group(1)) for ref_id, m in zip(seen, suffixes)}
    return {ref_id: index for index, ref_id in enumerate(seen, start=1)}


def _pair(item: dict, numbers: dict[str, int]) -> CitationPair:
    reference = item.get("reference") or {}
    if not isinstance(reference, dict):
        reference = {}
    ref_id = str(reference.get("ref_id", "")).strip()
    status = str(item.get("match_status", "")).strip()
    match_status = _STATUS.get(status)
    if match_status is None:
        # 不認得的狀態不可以當成 matched 放行——那會讓沒配對的項目被送去查詢。
        raise HandoffFormatError(f"不認得的 match_status：{status!r}")
    return CitationPair(
        pair_id=str(item.get("pair_id", "")),
        claim_text=str(item.get("claim_text", "")),
        citation_marker=str(item.get("citation_marker", "")),
        ref_number=numbers.get(ref_id, 0),
        ref_raw=str(reference.get("raw_text", "")),
        ref_title=str(reference.get("title", "")),
        ref_doi=str(reference.get("doi", "")),
        ref_url=str(reference.get("url", "")),
        ref_id=ref_id,
        match_status=match_status,
        error_message=str(item.get("error_message", "")),
        claim_group_id=str(item.get("citation_group_id", "")),
    )
