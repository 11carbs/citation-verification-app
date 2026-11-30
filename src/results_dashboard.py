"""Counts for the whole-paper progress and result dashboard.

Bibliographic existence and claim support are separate questions. A failed
request, an unsearched source, and a source absent from a database must not be
collapsed into a single "not found" result.
"""

from __future__ import annotations

from dataclasses import dataclass


_NOT_FOUND = {"not_found", "no_match", "no_candidate"}
_EVIDENCE = {"全文", "摘要", "full_text", "abstract"}
_LABELS = {"supported", "uncertain", "unsupported"}


@dataclass(frozen=True)
class SourceCounts:
    total: int
    cited: int
    found: int
    not_found: int
    unresolved: int
    uncited: int


@dataclass(frozen=True)
class JudgmentCounts:
    total: int
    supported: int
    uncertain: int
    unsupported: int
    pending: int


def source_statuses(references, ready_pairs, results: list[dict]) -> dict[str, str]:
    """One status per bibliography entry, independent of repeated citations."""
    cited = {pair.reference.ref_id for pair in ready_pairs if pair.reference is not None}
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
        if ref.ref_id not in cited:
            statuses[ref.ref_id] = "未被引用"
            continue
        checks = observed.get(ref.ref_id, ())
        if any(state == "conflict" for state, _ in checks):
            statuses[ref.ref_id] = "身分衝突"
        elif any(state == "checked" for state, _ in checks):
            statuses[ref.ref_id] = "已找到"
        elif checks and all(identity in _NOT_FOUND for _, identity in checks):
            statuses[ref.ref_id] = "查無相符來源"
        else:
            statuses[ref.ref_id] = "待查或未確認"
    return statuses


def count_sources(statuses: dict[str, str]) -> SourceCounts:
    total = len(statuses)
    uncited = sum(status == "未被引用" for status in statuses.values())
    found = sum(status == "已找到" for status in statuses.values())
    not_found = sum(status == "查無相符來源" for status in statuses.values())
    return SourceCounts(total, total - uncited, found, not_found,
                        total - uncited - found - not_found, uncited)


def count_judgments(results: list[dict], variant: str, total_pairs: int) -> JudgmentCounts:
    """Count completed evidence-based decisions once per claim-source pair."""
    decisions: dict[str, str] = {}
    for row in results:
        if row.get("variant") != variant or row.get("status") != "completed":
            continue
        if row.get("decision_basis") not in _EVIDENCE or row.get("label") not in _LABELS:
            continue
        pair_id = (row.get("case") or {}).get("pair_id")
        if pair_id:
            decisions[pair_id] = row["label"]
    supported = sum(label == "supported" for label in decisions.values())
    uncertain = sum(label == "uncertain" for label in decisions.values())
    unsupported = sum(label == "unsupported" for label in decisions.values())
    return JudgmentCounts(total_pairs, supported, uncertain, unsupported,
                          max(0, total_pairs - len(decisions)))
