"""Counts for the whole-paper progress and result dashboard.

Three questions stay separate, because collapsing them is what makes an
automated citation checker unusable as evidence:

1. Is the bibliography entry a real, identifiable source? (identity)
2. Could its text actually be retrieved? (evidence)
3. Does that text support the claim? (judgment)

A failed request, an unsearched source, a source absent from a database, a
source whose text could not be fetched, and a source whose text contradicts the
claim are five different outcomes and must never share a bucket.

結果頁只顯示四個類別（組內 2026-11-30 定的畫面），但「無法查核」底下的原因
一定要分開記。四個類別的名稱與定義是暫定稿，判準與分數門檻尚未定案。
"""

from __future__ import annotations

from dataclasses import dataclass

from src.schemas import EvidenceBasis
from src.stage_two_models import COMMON_LABELS

# Identity statuses, from MatchStatus.name.lower() and the lookup layer.
# "Crossref returned nothing" and "Crossref returned something that is not this
# paper" are both failures to confirm the source, but they fail differently.
_NOT_FOUND = {"not_found", "no_match", "no_candidate"}
_MISMATCH = {"low_score", "author_mismatch", "year_mismatch", "wrong_type"}

_EVIDENCE = {EvidenceBasis.FULL_TEXT.value, EvidenceBasis.ABSTRACT.value}
_LABELS = set(COMMON_LABELS)

UNCITED = "未被引用"
AMBIGUOUS_ONLY = "僅歧義引用，未送查"
CONFLICT = "身分衝突"
CHECKED = "書目已確認"
NOT_FOUND = "查無相符來源"
MISMATCH = "有候選但對不上"
PENDING_IDENTITY = "待查或未確認"

FULL_TEXT = "取得全文"
ABSTRACT = "取得摘要"
NO_SOURCE_TEXT = "無來源文本"
NOT_RETRIEVED = "尚未取證"

# 結果頁的四個類別。名稱與定義是暫定稿【組內定】，判準與分數門檻尚未定案。
SUPPORTED = "確定支持"
MINOR = "輕微錯誤"
MAJOR = "嚴重錯誤"
UNVERIFIABLE = "無法查核"
CATEGORIES = (SUPPORTED, MINOR, MAJOR, UNVERIFIABLE)

CATEGORY_DEFINITIONS = (
    (SUPPORTED, "被引文獻的內容支持引用句的主張。"),
    (MINOR, "大致相符，但有細節錯誤或過度概括。"),
    (MAJOR, "被引文獻的內容與主張矛盾，或沒有提到該主張。"),
    (UNVERIFIABLE, "取不到被引文獻的全文或摘要，沒有判斷。"),
)

_LABEL_TO_CATEGORY = {"supported": SUPPORTED, "uncertain": MINOR, "unsupported": MAJOR}

# `StageTwoRunner._record` 會寫出的每一個 status 都要在這裡有自己的原因。
# 權威清單見 src/stage_two_evaluation.py 的 unavailable_statuses，另加 q1_stopped
# 與 api_error。少列一個，那種失敗就會被算成「狀態未知」而看不出是什麼。
REASON_NO_SOURCE_TEXT = "取不到全文與摘要"
_STATUS_REASONS = {
    "title_only": REASON_NO_SOURCE_TEXT,
    "unverifiable": REASON_NO_SOURCE_TEXT,
    "retrieval_error": "取證程式錯誤",
    "missing_title": "書目認不出篇名",
    "identity_conflict": "書目身分與來源不符",
    "snapshot_unverified": "證據身分未通過驗證",
    "input_limit": "引用句或篇名超過可驗證字數上限",
    "source_input_limit": "來源文字超過 JEV 輸入上限",
    "review_required": "引用與書目配對不唯一",
    "api_error": "判斷模型呼叫失敗",
    "request_unknown": "請求結果未確認",
    "q1_stopped": "僅以篇名判定不相關，未比對內容",
}
# status 是 completed 但判斷基礎不是全文或摘要（方法 B 沒有證據時就是這樣）。
REASON_TITLE_ONLY_DECISION = "只看過篇名，沒有比對來源文本"
REASON_UNKNOWN = "狀態未知，請看結果表的 status 欄"


@dataclass(frozen=True)
class SourceCounts:
    total: int
    cited: int
    found: int
    not_found: int
    unresolved: int
    uncited: int
    mismatch: int = 0
    conflict: int = 0
    ambiguous_only: int = 0
    pending: int = 0


@dataclass(frozen=True)
class EvidenceCounts:
    cited: int
    full_text: int
    abstract: int
    no_source_text: int
    not_retrieved: int


@dataclass(frozen=True)
class PairOutcome:
    """一個引用配對在某一種判斷方法下的結果。"""

    pair_id: str
    category: str
    label: str = ""
    score: float | None = None
    scheme: str = ""
    basis: str = ""
    reason: str = ""
    status: str = ""

    @property
    def judged(self) -> bool:
        return self.category != UNVERIFIABLE


@dataclass(frozen=True)
class CategoryCounts:
    total: int
    supported: int
    minor: int
    major: int
    unverifiable: int
    not_run: int = 0

    @property
    def judged(self) -> int:
        """實際跑過的筆數。百分比要用這個當分母。"""
        return max(0, self.total - self.not_run)

    def share(self, value: int) -> float:
        # 分母是「已執行」不是「總計」。只跑了 10／69 筆時用總計當分母，
        # 每一格的百分比都會被稀釋成看不出意義的數字。
        return 0.0 if not self.judged else round(value * 100 / self.judged, 1)

    def as_cards(self) -> list[tuple[str, int, float]]:
        return [
            ("總計", self.total, 100.0 if self.total else 0.0),
            (SUPPORTED, self.supported, self.share(self.supported)),
            (MINOR, self.minor, self.share(self.minor)),
            (MAJOR, self.major, self.share(self.major)),
            (UNVERIFIABLE, self.unverifiable, self.share(self.unverifiable)),
        ]

    def as_summary_cards(self) -> list[tuple[str, int, float]]:
        """Aggregate the two error labels for the summary without changing row data."""
        errors = self.minor + self.major
        return [
            ("總計", self.total, 100.0 if self.total else 0.0),
            ("正確", self.supported, self.share(self.supported)),
            ("錯誤", errors, self.share(errors)),
            (UNVERIFIABLE, self.unverifiable, self.share(self.unverifiable)),
        ]


@dataclass(frozen=True)
class JudgmentCounts:
    total: int
    supported: int
    uncertain: int
    unsupported: int
    pending: int
    unverifiable: int = 0
    title_only: int = 0
    failed: int = 0
    conflict: int = 0
    unknown: int = 0
    not_run: int = 0


def cited_ref_ids(ready_pairs, review_pairs=()) -> tuple[set[str], set[str]]:
    """Reference ids reached by a unique pairing, and ids only reached ambiguously.

    An ambiguous citation still cites its candidates. Counting those references
    as uncited hides the pairing problem behind a harmless-looking label.
    """
    unique = {pair.reference.ref_id for pair in ready_pairs if pair.reference is not None}
    candidates: set[str] = set()
    for pair in review_pairs:
        candidates.update(getattr(pair, "candidate_ref_ids", ()) or ())
    return unique, candidates - unique


def source_statuses(references, ready_pairs, results: list[dict], *, review_pairs=()) -> dict[str, str]:
    """One identity status per bibliography entry, independent of repeated citations."""
    unique, ambiguous = cited_ref_ids(ready_pairs, review_pairs)
    observed: dict[str, list[tuple[str, str]]] = {}
    for row in results:
        case = row.get("case") or {}
        ref_id = case.get("ref_id")
        reference = row.get("reference") or {}
        if ref_id and reference:
            observed.setdefault(ref_id, []).append((
                reference.get("identity_state", ""), reference.get("identity_status", ""),
            ))

    statuses = {}
    for ref in references:
        if ref.ref_id not in unique:
            statuses[ref.ref_id] = AMBIGUOUS_ONLY if ref.ref_id in ambiguous else UNCITED
            continue
        checks = observed.get(ref.ref_id, ())
        identities = [identity for _, identity in checks]
        if any(state == "conflict" for state, _ in checks):
            statuses[ref.ref_id] = CONFLICT
        elif any(state == "checked" for state, _ in checks):
            statuses[ref.ref_id] = CHECKED
        elif checks and all(identity in _NOT_FOUND for identity in identities):
            statuses[ref.ref_id] = NOT_FOUND
        elif checks and all(identity in _NOT_FOUND | _MISMATCH for identity in identities):
            statuses[ref.ref_id] = MISMATCH
        else:
            statuses[ref.ref_id] = PENDING_IDENTITY
    return statuses


def count_sources(statuses: dict[str, str]) -> SourceCounts:
    tally = {status: 0 for status in (UNCITED, AMBIGUOUS_ONLY, CONFLICT, CHECKED,
                                      NOT_FOUND, MISMATCH, PENDING_IDENTITY)}
    for status in statuses.values():
        tally[status] = tally.get(status, 0) + 1
    total = len(statuses)
    uncited = tally[UNCITED]
    found = tally[CHECKED]
    not_found = tally[NOT_FOUND]
    return SourceCounts(total, total - uncited, found, not_found,
                        total - uncited - found - not_found, uncited,
                        mismatch=tally[MISMATCH], conflict=tally[CONFLICT],
                        ambiguous_only=tally[AMBIGUOUS_ONLY], pending=tally[PENDING_IDENTITY])


def _evidence_status(row: dict) -> str:
    evidence = row.get("evidence")
    if evidence is None:
        return NOT_RETRIEVED
    basis = evidence.get("basis")
    if basis == EvidenceBasis.FULL_TEXT.value or evidence.get("fulltext_status") == "got_full_text":
        return FULL_TEXT
    if basis == EvidenceBasis.ABSTRACT.value:
        return ABSTRACT
    return NO_SOURCE_TEXT


def pair_evidence_statuses(results: list[dict]) -> dict[str, str]:
    """每個引用配對自己的取證結果。

    同一篇被引文獻被引用好幾次時，各次的取證結果可能不同，所以能不能比對是
    逐筆的事，不能用文獻層級的數字代答。
    """
    rank = {NOT_RETRIEVED: 0, NO_SOURCE_TEXT: 1, ABSTRACT: 2, FULL_TEXT: 3}
    strongest: dict[str, str] = {}
    for row in results:
        pair_id = (row.get("case") or {}).get("pair_id")
        if not pair_id:
            continue
        status = _evidence_status(row)
        if rank[status] > rank.get(strongest.get(pair_id, NOT_RETRIEVED), 0):
            strongest[pair_id] = status
    return strongest


def evidence_statuses(references, ready_pairs, results: list[dict], *, review_pairs=()) -> dict[str, str]:
    """Whether source text was obtained, per bibliography entry (not per citation).

    文獻層級的數字；一篇被引好幾次而各次取證結果不同時，這裡取最強的那一次。
    要講「有幾筆引用沒有來源文本可比」請用 ``pair_evidence_statuses``。
    """
    unique, ambiguous = cited_ref_ids(ready_pairs, review_pairs)
    rank = {NOT_RETRIEVED: 0, NO_SOURCE_TEXT: 1, ABSTRACT: 2, FULL_TEXT: 3}
    strongest: dict[str, str] = {}
    for row in results:
        ref_id = (row.get("case") or {}).get("ref_id")
        if not ref_id:
            continue
        status = _evidence_status(row)
        if rank[status] > rank.get(strongest.get(ref_id, NOT_RETRIEVED), 0):
            strongest[ref_id] = status

    statuses = {}
    for ref in references:
        if ref.ref_id not in unique:
            statuses[ref.ref_id] = AMBIGUOUS_ONLY if ref.ref_id in ambiguous else UNCITED
            continue
        statuses[ref.ref_id] = strongest.get(ref.ref_id, NOT_RETRIEVED)
    return statuses


def count_evidence(statuses: dict[str, str]) -> EvidenceCounts:
    tally: dict[str, int] = {}
    for status in statuses.values():
        tally[status] = tally.get(status, 0) + 1
    cited = len(statuses) - tally.get(UNCITED, 0)
    return EvidenceCounts(cited, tally.get(FULL_TEXT, 0), tally.get(ABSTRACT, 0),
                          tally.get(NO_SOURCE_TEXT, 0),
                          tally.get(NOT_RETRIEVED, 0) + tally.get(AMBIGUOUS_ONLY, 0))


REASON_IDENTITY_UNVERIFIED = "證據身分未核對，不確定是不是被引的那一篇"


def classify_results(results: list[dict], variant: str, *, pair_ids=None,
                     simulated: bool = False) -> dict[str, PairOutcome]:
    """每個引用配對在這一種判斷方法下的結果，一個配對只會有一筆。

    只有「拿到全文或摘要、證據身分核對過、而且模型給了分類」才算判斷完成。
    其餘一律是「無法查核」，但各自帶著自己的原因，不可以只報一個總數。

    ``pair_ids`` 給定時只算這些配對。查核流程會把配對不唯一的引用也一起送進去
    （各留一筆 review_required），不濾掉的話它們會被算進分母以外的類別，百分比
    會超過 100%。
    """
    outcomes: dict[str, PairOutcome] = {}
    wanted = None if pair_ids is None else set(pair_ids)
    for row in results:
        if row.get("variant") != variant:
            continue
        pair_id = (row.get("case") or {}).get("pair_id")
        if not pair_id or (wanted is not None and pair_id not in wanted):
            continue
        status = row.get("status") or ""
        basis = row.get("decision_basis") or ""
        label = row.get("label") or ""
        model = row.get("model_result") or {}
        score = model.get("score")
        scheme = model.get("classification_scheme") or ""
        if variant in ("jev-tfu", "gpt-source-tfu"):
            expected_scheme = "choice_tfu" if variant == "jev-tfu" else "direct_tfu"
            labels = {"T": "支持", "F": "不支持", "U": "資訊不足"}
            native = model.get("native_label")
            evidence = row.get("evidence") or {}
            if (status == "completed" and basis in _EVIDENCE and scheme == expected_scheme
                    and native in labels and (simulated or evidence.get("identity_status") == "linked_to_checked_reference")):
                outcomes[pair_id] = PairOutcome(pair_id, labels[native], native, None, scheme, basis, "", status)
            else:
                reason = _STATUS_REASONS.get(status, REASON_IDENTITY_UNVERIFIED)
                if status in {"snapshot_unverified", "source_input_limit", "review_required"}:
                    reason = row.get("error") or reason
                if status == "unverifiable" and not simulated:
                    if evidence.get("fulltext_status") == "source_version_unverified":
                        reason = "全文版本未核實，亦無可用的出版摘要"
                    elif evidence.get("abstract_status") == "lookup_failed":
                        reason = "未取得全文，摘要查詢失敗"
                    elif evidence.get("abstract_status") == "no_abstract":
                        reason = "未取得全文，書目資料庫沒有可用摘要"
                if status == "api_error":
                    stage = "內容判斷" if model or (row.get("q1") or {}).get("status") == "completed" else "篇名判斷"
                    reason = stage + "失敗：" + (row.get("error") or "模型回應異常")
                outcomes[pair_id] = PairOutcome(pair_id, UNVERIFIABLE, reason=reason, status=status)
            continue
        if variant == "llm-direct" and (scheme == "direct_tfu" or
                                        model.get("prompt_version", "").startswith("llm-title-tfu")):
            native = model.get("native_label")
            names = {"T": "支持", "F": "不支持", "U": "資訊不足"}
            if (status == "completed" and basis == EvidenceBasis.TITLE.value
                    and isinstance(native, str) and native in names and scheme == "direct_tfu"):
                outcomes[pair_id] = PairOutcome(pair_id, names[native], native, None, scheme, basis, "", status)
            else:
                reason = row.get("error") or _STATUS_REASONS.get(status, "篇名分類回覆不符")
                outcomes[pair_id] = PairOutcome(pair_id, UNVERIFIABLE, reason=reason, status=status)
            continue
        if variant == "llm-direct":
            labels = {"supported": "支持", "uncertain": "不確定", "unsupported": "不支持"}
            if status == "completed" and basis == EvidenceBasis.TITLE.value and label in labels:
                outcomes[pair_id] = PairOutcome(
                    pair_id, labels[label], label,
                    score if type(score) in (int, float) and 0.10 <= score <= 0.99 else None,
                    scheme, basis, "", status,
                )
            else:
                reason = (_STATUS_REASONS.get(status, REASON_UNKNOWN) if status != "completed"
                          else "直接判斷的分類或輸入依據不符")
                if status == "review_required" and row.get("error"):
                    reason = row["error"]
                outcomes[pair_id] = PairOutcome(pair_id, UNVERIFIABLE, "", None, scheme, basis, reason, status)
            continue
        if status == "completed" and basis in _EVIDENCE and label in _LABELS:
            # 真實查核還要再問一次：這份證據的身分核對過了嗎。沒核對過就等於
            # 「可能是別篇論文的文本」，拿它說「嚴重錯誤」等於把『配到錯的論文』
            # 當成『內容真的不支持』。判準同 stage_two_evaluation 的
            # evidence_identity_unverified。
            evidence = row.get("evidence") or {}
            if (not simulated and evidence
                    and evidence.get("identity_status") != "linked_to_checked_reference"):
                outcomes[pair_id] = PairOutcome(pair_id, UNVERIFIABLE, "", None, scheme, basis,
                                                REASON_IDENTITY_UNVERIFIED, status)
                continue
            outcomes[pair_id] = PairOutcome(pair_id, _LABEL_TO_CATEGORY[label], label,
                                            score if isinstance(score, (int, float)) else None,
                                            scheme, basis, "", status)
            continue
        if status == "completed":
            reason = REASON_TITLE_ONLY_DECISION
        else:
            reason = _STATUS_REASONS.get(status, REASON_UNKNOWN)
        outcomes[pair_id] = PairOutcome(pair_id, UNVERIFIABLE, "", None, scheme, basis, reason, status)
    return outcomes


def count_categories(outcomes: dict[str, PairOutcome], total_pairs: int) -> CategoryCounts:
    """四格計數。

    ⚠️ **「尚未執行」不算「無法查核」。** 還沒跑到是進度，拿不到來源文本是結論，
    把前者併進後者會讓「只跑了 5／69 筆」的畫面顯示「無法查核 94%」，看起來
    像系統查不動，其實只是還沒跑。尚未執行另外用 ``not_run`` 報。
    """
    tally = {category: 0 for category in CATEGORIES}
    for outcome in outcomes.values():
        tally[outcome.category] = tally.get(outcome.category, 0) + 1
    return CategoryCounts(total_pairs, tally[SUPPORTED] + tally.get("支持", 0),
                          tally[MINOR] + tally.get("不確定", 0) + tally.get("資訊不足", 0), tally[MAJOR] + tally.get("不支持", 0),
                          tally[UNVERIFIABLE], max(0, total_pairs - len(outcomes)))


def unverifiable_reasons(outcomes: dict[str, PairOutcome]) -> list[tuple[str, int]]:
    """「無法查核」底下每一種原因各有幾筆，多的排前面。

    只列真的跑過而無法查核的；尚未執行不在這裡（見 ``CategoryCounts.not_run``）。
    這些筆數加起來要等於「無法查核」那一格。
    """
    tally: dict[str, int] = {}
    for outcome in outcomes.values():
        if outcome.category == UNVERIFIABLE:
            tally[outcome.reason] = tally.get(outcome.reason, 0) + 1
    return sorted(tally.items(), key=lambda item: (-item[1], item[0]))


def count_judgments(results: list[dict], variant: str, total_pairs: int,
                    *, simulated: bool = False) -> JudgmentCounts:
    """舊版面用的細分計數。保留給 pages/1_Document_conversion.py。

    每一種已知的失敗各有自己的數字；只有真的沒見過的 status 才進 ``unknown``。
    """
    outcomes = classify_results(results, variant, simulated=simulated)
    decisions = {pair_id: outcome.label for pair_id, outcome in outcomes.items() if outcome.judged}
    tally: dict[str, int] = {}
    for outcome in outcomes.values():
        if outcome.judged:
            continue
        tally[outcome.reason] = tally.get(outcome.reason, 0) + 1
    no_text = (sum(tally.values()) if variant == "llm-direct" else
               tally.get(REASON_NO_SOURCE_TEXT, 0) + tally.get(_STATUS_REASONS["retrieval_error"], 0))
    title_only = (tally.get(REASON_TITLE_ONLY_DECISION, 0)
                  + tally.get(_STATUS_REASONS["q1_stopped"], 0))
    conflict = (tally.get(_STATUS_REASONS["identity_conflict"], 0)
                + tally.get(REASON_IDENTITY_UNVERIFIED, 0))
    failed = (tally.get(_STATUS_REASONS["api_error"], 0)
              + tally.get(_STATUS_REASONS["missing_title"], 0)
              + tally.get(_STATUS_REASONS["snapshot_unverified"], 0)
              + tally.get(_STATUS_REASONS["input_limit"], 0)
              + tally.get(_STATUS_REASONS["review_required"], 0))
    return JudgmentCounts(
        total_pairs,
        sum(label == "supported" for label in decisions.values()),
        sum(label == "uncertain" for label in decisions.values()),
        sum(label == "unsupported" for label in decisions.values()),
        max(0, total_pairs - len(decisions)),
        unverifiable=no_text, title_only=title_only, failed=failed, conflict=conflict,
        unknown=tally.get(REASON_UNKNOWN, 0),
        not_run=max(0, total_pairs - len(outcomes)),
    )
