"""一句引多篇時，把該筆配對真正要負責的那一段子句切出來。

為什麼需要：一個句子常常一次引好幾篇，各自負責不同半句。例如

    These methods include extending the context window (Press et al., 2022;
    Chen et al., 2023), utilizing recurrent memory (Dai et al., 2019; ...),
    using sparsed attention (...), and augmenting with an external memory (...)

把**整句**拿去問 Press et al. 支不支持，答案必然是不支持——它根本沒講
recurrent memory。這會讓系統把正常的引用全部判成錯誤，而且錯得很有說服力。
10 篇測試論文實測：822 筆配對裡有 544 筆（66%）來自一句多篇的句子。

這一層只做切句，不做任何判斷。原則：

1. **只在同一句配到兩篇以上時才切。** 單篇引用的句子本來就沒有這個問題，
   切了只是多一個出錯的機會。
2. **切不出來就整句送回。** 寧可維持現狀被低估，也不要送出切錯的半句——
   切錯的話模型是拿錯的文字在判斷，而結果看起來完全合理，查不出來。
3. **原句一定要留著。** 呼叫端要同時顯示原句與實際送出的子句，否則人工
   無法核對切點對不對。
"""

from __future__ import annotations

import re


# 子句邊界：逗號後面接空白（可帶 and／as well as），或分號後面接空白。
# 句號不算邊界——引用句本身就是一個句子，切到句號等於沒切。
_BOUNDARY = re.compile(
    r",\s+(?:(?:and|but|whereas|while)\s+|as\s+well\s+as\s+)?|;\s+"
)
_CITATION_BEFORE_BOUNDARY = re.compile(
    r"(?:\[\d+(?:\s*[,;–—-]\s*\d+)*\]|\([^)]*\b(?:19|20)\d{2}[a-z]?\))\s*$",
    re.I,
)
_CITATION_AFTER_BOUNDARY = re.compile(r"^(?:\[\d|\([^)]*\b(?:19|20)\d{2})", re.I)

# 切出來的片段短於這個長度就不採用，多半是切壞了。
MIN_SCOPE_CHARS = 15


def _mask_citations(claim: str) -> str:
    """把括號與中括號內的字元換成空白，長度不變。

    引用標記自己就含有逗號與分號（``(Press et al., 2022; Chen et al., 2023)``），
    不先蓋掉的話，子句邊界會被切進標記裡面。
    """
    masked, depth = [], 0
    for char in claim:
        if char in "([":
            depth += 1
        masked.append(" " if depth else char)
        if char in ")]" and depth:
            depth -= 1
    return "".join(masked)


def scope_span_for_marker(claim_text: str, citation_marker: str) -> tuple[int, int] | None:
    """``citation_marker`` 所在子句在 ``claim_text`` 裡的 ``[起, 迄)``；切不出來回 ``None``。

    回傳的是位置而不是字串，因為呼叫端還要把 ``paragraph_char_start/end``
    一起調整——交接格式有一條完整性檢查是 ``context[start:end] == claim_text``，
    只換文字不換位置會被擋下來（而且那個檢查是對的，它在確保引用句真的
    來自原文）。
    """
    if not claim_text or not citation_marker or citation_marker not in claim_text:
        return None
    end = claim_text.index(citation_marker) + len(citation_marker)
    masked = _mask_citations(claim_text)
    # A comma in a list of methods is not a citation boundary.  Split only
    # after an already cited clause, e.g. "... [17], and ... [18]".
    boundaries = []
    for masked_match in _BOUNDARY.finditer(masked):
        # The citation mask turns "[21]" into spaces, so its greedy \s+
        # could otherwise swallow the next marker after "[20], [21]".
        original_match = _BOUNDARY.match(claim_text, masked_match.start())
        if (original_match
                and _CITATION_BEFORE_BOUNDARY.search(claim_text[:original_match.start()])
                and not _CITATION_AFTER_BOUNDARY.match(claim_text[original_match.end():])):
            boundaries.append(original_match)
    before = [match.end() for match in boundaries if match.end() <= end]
    start = before[-1] if before else 0
    tail = next((match for match in boundaries if match.start() >= end), None)
    stop = tail.start() if tail else len(claim_text)
    while start < stop and claim_text[start] in " ,;.":
        start += 1
    while stop > start and claim_text[stop - 1] in " ,;.":
        stop -= 1
    piece = claim_text[start:stop]
    if len(piece) < MIN_SCOPE_CHARS or piece == claim_text.strip(" ,;."):
        return None
    return start, stop


def scope_for_marker(claim_text: str, citation_marker: str) -> str | None:
    """``citation_marker`` 所在的那一段子句；切不出來回 ``None``。"""
    span = scope_span_for_marker(claim_text, citation_marker)
    return None if span is None else claim_text[span[0]:span[1]]


def apply_scoped_claims(payload: dict) -> tuple[dict, dict[str, str]]:
    """把 citation-batch 裡一句多篇的 ``claim_text`` 換成各自的子句。

    回傳 ``(新的 payload, {pair_id: 原句})``。只有真的換過的才會出現在第二個
    回傳值裡，呼叫端拿它在畫面與 CSV 上同時顯示原句。原 payload 不會被改到。
    """
    ready = payload.get("ready_pairs") or []
    shared: dict[str, int] = {}
    for pair in ready:
        claim_id = pair.get("claim_id")
        if claim_id:
            shared[claim_id] = shared.get(claim_id, 0) + 1

    originals: dict[str, str] = {}
    scoped_pairs = []
    # 交接格式要求同一個 claim_id 的配對共用同一段原句，所以拆開之後要給新的
    # claim_id；拿到同一段子句的配對（例如同一個括號裡的兩篇）共用同一個新 id。
    clause_ids: dict[tuple[str, int, int], str] = {}
    for pair in ready:
        claim_id = pair.get("claim_id")
        pair_id = pair.get("pair_id")
        if not pair_id or shared.get(claim_id, 0) < 2:
            scoped_pairs.append(pair)
            continue
        claim = pair.get("claim_text", "")
        span = scope_span_for_marker(claim, pair.get("citation_marker", ""))
        if span is None:
            scoped_pairs.append(pair)
            continue
        key = (claim_id, span[0], span[1])
        if key not in clause_ids:
            clause_ids[key] = f"{claim_id}#{len([k for k in clause_ids if k[0] == claim_id]) + 1}"
        # citation_group_id 在這個格式裡必須等於 claim_id（stage_two_inputs 有檢查）。
        scoped = {**pair, "claim_text": claim[span[0]:span[1]],
                  "claim_id": clause_ids[key], "citation_group_id": clause_ids[key]}
        # 字元範圍要跟著移。交接格式會檢查 context[start:end] == claim_text，
        # 不調整的話整批會被擋下來，而那個檢查本身是對的。
        start, stop = pair.get("paragraph_char_start"), pair.get("paragraph_char_end")
        if type(start) is int and type(stop) is int:
            scoped["paragraph_char_start"] = start + span[0]
            scoped["paragraph_char_end"] = start + span[1]
        originals[pair_id] = claim
        scoped_pairs.append(scoped)
    if not originals:
        return payload, {}
    return {**payload, "ready_pairs": scoped_pairs}, originals
