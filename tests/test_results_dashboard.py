from types import SimpleNamespace

from src.results_dashboard import count_judgments, count_sources, source_statuses


def _pair(ref_id):
    return SimpleNamespace(reference=SimpleNamespace(ref_id=ref_id))


def test_source_counts_use_unique_references_and_keep_failures_separate():
    refs = [SimpleNamespace(ref_id=f"ref_{number}") for number in range(1, 6)]
    rows = [
        {"case": {"ref_id": "ref_1"}, "reference": {"identity_state": "checked", "identity_status": "crossref_doi"}},
        {"case": {"ref_id": "ref_1"}, "reference": {"identity_state": "checked", "identity_status": "crossref_doi"}},
        {"case": {"ref_id": "ref_2"}, "reference": {"identity_state": "check_failed", "identity_status": "not_found"}},
        {"case": {"ref_id": "ref_3"}, "reference": {"identity_state": "check_failed", "identity_status": "network_error"}},
        {"case": {"ref_id": "ref_4"}, "reference": {"identity_state": "conflict", "identity_status": "title_disagreement"}},
    ]
    statuses = source_statuses(refs, [_pair(f"ref_{number}") for number in range(1, 5)], rows)
    assert statuses == {
        "ref_1": "已找到", "ref_2": "查無相符來源", "ref_3": "待查或未確認",
        "ref_4": "身分衝突", "ref_5": "未被引用",
    }
    counts = count_sources(statuses)
    assert (counts.total, counts.cited, counts.found, counts.not_found,
            counts.unresolved, counts.uncited) == (5, 4, 1, 1, 2, 1)


def test_final_counts_exclude_title_only_and_simulated_absence_of_evidence():
    rows = [
        {"case": {"pair_id": "p1"}, "variant": "jev-v1", "status": "completed",
         "decision_basis": "全文", "label": "supported"},
        {"case": {"pair_id": "p2"}, "variant": "jev-v1", "status": "completed",
         "decision_basis": "摘要", "label": "uncertain"},
        {"case": {"pair_id": "p3"}, "variant": "jev-v1", "status": "title_only",
         "decision_basis": "篇名", "label": "unsupported"},
        {"case": {"pair_id": "p1"}, "variant": "llm-direct", "status": "completed",
         "decision_basis": "篇名", "label": "unsupported"},
    ]
    counts = count_judgments(rows, "jev-v1", 5)
    assert (counts.total, counts.supported, counts.uncertain,
            counts.unsupported, counts.pending) == (5, 1, 1, 0, 3)
