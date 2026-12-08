from types import SimpleNamespace

from src.results_dashboard import (
    CategoryCounts, classify_results, count_categories, count_evidence, count_judgments, count_sources,
    evidence_statuses, source_statuses, unverifiable_reasons,
)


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
        "ref_1": "書目已確認", "ref_2": "查無相符來源", "ref_3": "待查或未確認",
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


def _ambiguous(*ref_ids):
    return SimpleNamespace(reference=None, candidate_ref_ids=tuple(ref_ids))


def test_reference_cited_only_by_an_ambiguous_marker_is_not_reported_as_uncited():
    """歧義配對的候選文獻仍然被引用，標成「未被引用」會把配對問題藏起來。"""
    refs = [SimpleNamespace(ref_id="ref_1"), SimpleNamespace(ref_id="ref_2"),
            SimpleNamespace(ref_id="ref_3")]
    statuses = source_statuses(refs, [_pair("ref_1")], [],
                               review_pairs=[_ambiguous("ref_2", "ref_1")])
    assert statuses["ref_2"] == "僅歧義引用，未送查"
    assert statuses["ref_3"] == "未被引用"
    counts = count_sources(statuses)
    assert (counts.cited, counts.uncited, counts.ambiguous_only) == (2, 1, 1)


def test_candidate_with_a_wrong_year_or_author_is_not_counted_as_no_source_found():
    """「查無候選」和「查到了但不是這篇」是兩種失敗，不可以併成同一格。"""
    refs = [SimpleNamespace(ref_id=f"ref_{number}") for number in (1, 2)]
    rows = [
        {"case": {"ref_id": "ref_1"}, "reference": {"identity_state": "check_failed", "identity_status": "no_candidate"}},
        {"case": {"ref_id": "ref_2"}, "reference": {"identity_state": "check_failed", "identity_status": "year_mismatch"}},
    ]
    statuses = source_statuses(refs, [_pair("ref_1"), _pair("ref_2")], rows)
    assert statuses == {"ref_1": "查無相符來源", "ref_2": "有候選但對不上"}
    counts = count_sources(statuses)
    assert (counts.not_found, counts.mismatch) == (1, 1)


def test_confirmed_bibliography_without_retrievable_text_is_not_counted_as_evidence():
    """書目身分核對通過 ≠ 拿得到可比對的內容；退回只剩篇名就是沒有來源文本。"""
    refs = [SimpleNamespace(ref_id=f"ref_{number}") for number in (1, 2, 3)]
    pairs = [_pair(f"ref_{number}") for number in (1, 2, 3)]
    rows = [
        {"case": {"ref_id": "ref_1"}, "reference": {"identity_state": "checked", "identity_status": "crossref_doi"},
         "evidence": {"basis": "全文"}},
        {"case": {"ref_id": "ref_2"}, "reference": {"identity_state": "checked", "identity_status": "crossref_doi"},
         "evidence": {"basis": "篇名"}},
        {"case": {"ref_id": "ref_3"}, "reference": {"identity_state": "checked", "identity_status": "crossref_doi"},
         "evidence": None},
    ]
    assert count_sources(source_statuses(refs, pairs, rows)).found == 3
    statuses = evidence_statuses(refs, pairs, rows)
    assert statuses == {"ref_1": "取得全文", "ref_2": "無來源文本", "ref_3": "尚未取證"}
    counts = count_evidence(statuses)
    assert (counts.cited, counts.full_text, counts.abstract,
            counts.no_source_text, counts.not_retrieved) == (3, 1, 0, 1, 1)


def test_strongest_evidence_wins_when_one_reference_is_cited_several_times():
    refs = [SimpleNamespace(ref_id="ref_1")]
    rows = [
        {"case": {"ref_id": "ref_1"}, "evidence": {"basis": "摘要"}},
        {"case": {"ref_id": "ref_1"}, "evidence": {"basis": "全文"}},
        {"case": {"ref_id": "ref_1"}, "evidence": {"basis": "篇名"}},
    ]
    assert evidence_statuses(refs, [_pair("ref_1")], rows) == {"ref_1": "取得全文"}


def test_unverifiable_is_a_result_and_is_not_folded_into_the_outstanding_count():
    """拿不到來源文本是本系統的結論，不是「還沒跑完」。"""
    rows = [
        {"case": {"pair_id": "p1"}, "variant": "jev-v1", "status": "completed",
         "decision_basis": "全文", "label": "supported"},
        {"case": {"pair_id": "p2"}, "variant": "jev-v1", "status": "unverifiable",
         "decision_basis": "無可用證據", "label": None},
        {"case": {"pair_id": "p3"}, "variant": "jev-v1", "status": "api_error",
         "decision_basis": None, "label": None},
        {"case": {"pair_id": "p4"}, "variant": "jev-v1", "status": "identity_conflict",
         "decision_basis": None, "label": None},
    ]
    counts = count_judgments(rows, "jev-v1", 6)
    # 「配到錯的論文」（identity_conflict）和「模型呼叫失敗」（api_error）是兩種
    # 失敗，各自一個數字，不可以併成「執行失敗」一格。
    assert (counts.supported, counts.unverifiable) == (1, 1)
    assert (counts.failed, counts.conflict, counts.not_run) == (1, 1, 2)
    assert counts.title_only == 0


def test_method_b_counts_completed_title_based_classification():
    rows = [
        {"case": {"pair_id": "p1"}, "variant": "llm-direct", "status": "completed",
         "decision_basis": "篇名", "label": "unsupported"},
    ]
    counts = count_judgments(rows, "llm-direct", 1)
    assert (counts.supported, counts.uncertain, counts.unsupported) == (0, 0, 1)
    assert (counts.title_only, counts.pending, counts.not_run) == (0, 0, 0)


def test_an_unknown_status_is_surfaced_rather_than_silently_passed_as_outstanding():
    rows = [{"case": {"pair_id": "p1"}, "variant": "jev-v1", "status": "brand_new_status",
             "decision_basis": None, "label": None}]
    counts = count_judgments(rows, "jev-v1", 1)
    assert (counts.unknown, counts.not_run) == (1, 0)


def _judged(pair_id, label, variant="jev-v1", basis="全文", **extra):
    row = {"case": {"pair_id": pair_id, "ref_id": f"r_{pair_id}"}, "variant": variant,
           "status": "completed", "decision_basis": basis, "label": label,
           "evidence": {"basis": basis, "identity_status": "linked_to_checked_reference"}}
    row.update(extra)
    return row


def test_the_five_cards_partition_the_total_and_the_percentages_add_up():
    rows = [_judged("p1", "supported"), _judged("p2", "supported"), _judged("p3", "uncertain"),
            _judged("p4", "unsupported"),
            {"case": {"pair_id": "p5"}, "variant": "jev-v1", "status": "title_only",
             "decision_basis": "篇名", "label": None}]

    counts = count_categories(classify_results(rows, "jev-v1"), 5)

    assert (counts.supported, counts.minor, counts.major, counts.unverifiable) == (2, 1, 1, 1)
    assert counts.supported + counts.minor + counts.major + counts.unverifiable == counts.total
    cards = counts.as_cards()
    assert [name for name, _, _ in cards] == ["總計", "確定支持", "輕微錯誤", "嚴重錯誤", "無法查核"]
    assert [value for _, value, _ in cards] == [5, 2, 1, 1, 1]
    assert [share for _, _, share in cards[1:]] == [40.0, 20.0, 20.0, 20.0]
    assert sum(share for _, _, share in cards[1:]) == 100.0

    summary = counts.as_summary_cards()
    assert summary == [
        ("總計", 5, 100.0),
        ("正確", 2, 40.0),
        ("錯誤", 2, 40.0),
        ("無法查核", 1, 20.0),
    ]


def test_summary_uses_completed_count_as_denominator_without_changing_detail():
    counts = CategoryCounts(total=91, supported=2, minor=7, major=6,
                            unverifiable=20, not_run=56)
    assert counts.as_summary_cards() == [
        ("總計", 91, 100.0),
        ("正確", 2, 5.7),
        ("錯誤", 13, 37.1),
        ("無法查核", 20, 57.1),
    ]
    assert [value for _, value, _ in counts.as_cards()] == [91, 2, 7, 6, 20]


def test_pairs_that_were_never_sent_for_comparison_are_not_counted_against_the_total():
    """配對不唯一的引用也會被送進查核流程並留下一筆 review_required。

    不濾掉的話它們會被算進類別卻不在分母裡，百分比會衝破 100%。
    """
    rows = [_judged("p1", "supported"),
            {"case": {"pair_id": "r1"}, "variant": "jev-v1", "status": "review_required",
             "decision_basis": None, "label": None},
            {"case": {"pair_id": "r2"}, "variant": "jev-v1", "status": "review_required",
             "decision_basis": None, "label": None}]

    counts = count_categories(classify_results(rows, "jev-v1", pair_ids={"p1"}), 1)

    assert (counts.total, counts.supported, counts.unverifiable) == (1, 1, 0)
    assert all(share <= 100.0 for _, _, share in counts.as_cards())


def test_evidence_whose_identity_was_never_confirmed_is_not_reported_as_a_serious_error():
    """身分沒核對過的證據可能根本是別篇論文的文本。

    拿它說「嚴重錯誤」＝把『配到錯的論文』當成『內容真的不支持』。
    判準同 stage_two_evaluation 的 evidence_identity_unverified。
    """
    rows = [_judged("p1", "unsupported",
                    evidence={"basis": "全文", "identity_status": "source_unchecked"})]

    strict = classify_results(rows, "jev-v1", simulated=False)
    assert strict["p1"].category == "無法查核"
    assert strict["p1"].reason == "證據身分未核對，不確定是不是被引的那一篇"

    # 離線模擬沒有真的查身分，沿用評估層的做法不套這條
    assert classify_results(rows, "jev-v1", simulated=True)["p1"].category == "嚴重錯誤"


def test_every_unverifiable_pair_is_accounted_for_by_a_named_reason():
    rows = [{"case": {"pair_id": "p1"}, "variant": "jev-v1", "status": "title_only",
             "decision_basis": "篇名", "label": None},
            {"case": {"pair_id": "p2"}, "variant": "jev-v1", "status": "missing_title",
             "decision_basis": None, "label": None},
            {"case": {"pair_id": "p3"}, "variant": "jev-v1", "status": "api_error",
             "decision_basis": None, "label": None}]
    outcomes = classify_results(rows, "jev-v1")

    counts = count_categories(outcomes, 5)
    reasons = unverifiable_reasons(outcomes)

    # 尚未執行是進度，不是「無法查核」這個結論
    assert (counts.unverifiable, counts.not_run, counts.judged) == (3, 2, 3)
    assert sum(count for _, count in reasons) == counts.unverifiable
    assert dict(reasons) == {"取不到全文與摘要": 1, "書目認不出篇名": 1, "判斷模型呼叫失敗": 1}
    # 百分比以已執行的筆數為分母，否則只跑一部分時每一格都被稀釋
    assert counts.share(counts.unverifiable) == 100.0
