"""一句引多篇時切出該筆配對負責的子句。"""

from src.claim_scope import apply_scoped_claims, scope_for_marker


SENTENCE = (
    "These methods include extending the context window (Press et al., 2022; Chen et al., 2023), "
    "utilizing recurrent memory (Dai et al., 2019; Bulatov et al., 2023), "
    "using sparsed attention (Ding et al., 2023), "
    "and augmenting with an external memory (Liang et al., 2023)."
)


def test_list_commas_do_not_shorten_compound_numeric_citation():
    sentence = ("Representative systems apply graph traversal, temporal partitioning, "
                "or heuristic propagation to follow funds [4]–[7].")
    assert scope_for_marker(sentence, "[4]–[7]") is None


def test_adjacent_numeric_markers_share_the_same_claim():
    sentence = "Large language models suffer from hallucinations [20], [21]."
    assert scope_for_marker(sentence, "[20]") is None
    assert scope_for_marker(sentence, "[21]") is None


def test_each_marker_gets_the_clause_it_is_attached_to():
    assert scope_for_marker(SENTENCE, "(Dai et al., 2019; Bulatov et al., 2023)") == (
        "utilizing recurrent memory (Dai et al., 2019; Bulatov et al., 2023)")
    assert scope_for_marker(SENTENCE, "(Ding et al., 2023)") == (
        "using sparsed attention (Ding et al., 2023)")
    assert scope_for_marker(SENTENCE, "(Liang et al., 2023)") == (
        "augmenting with an external memory (Liang et al., 2023)")


def test_contrasting_cited_clauses_get_separate_claims():
    sentence = ("Early models were limited (Brown et al., 2020), but recent "
                "models improved throughput (Dao, 2023).")
    assert scope_for_marker(sentence, "(Brown et al., 2020)") == (
        "Early models were limited (Brown et al., 2020)")
    assert scope_for_marker(sentence, "(Dao, 2023)") == (
        "recent models improved throughput (Dao, 2023)")


def test_the_commas_inside_a_citation_marker_are_not_treated_as_clause_boundaries():
    """標記自己就含有逗號與分號，不先蓋掉就會切進標記裡面。"""
    first = scope_for_marker(SENTENCE, "(Press et al., 2022; Chen et al., 2023)")

    assert first == "These methods include extending the context window (Press et al., 2022; Chen et al., 2023)"
    assert "Chen et al., 2023)" in first


def test_a_marker_that_is_not_in_the_sentence_gives_nothing():
    assert scope_for_marker(SENTENCE, "(Nobody, 1999)") is None
    assert scope_for_marker("", "(A, 2020)") is None
    assert scope_for_marker(SENTENCE, "") is None


def test_a_single_clause_sentence_is_left_whole():
    """切不出東西時要回 None，呼叫端才會整句送，而不是送一段切壞的字。"""
    assert scope_for_marker("Prior work shows this (Smith, 2020).", "(Smith, 2020)") is None


def test_a_fragment_that_is_too_short_is_refused():
    assert scope_for_marker("Yes (A, 2020), and no (B, 2021).", "(A, 2020)") is None


def _pair(pair_id, claim_id, marker, claim=SENTENCE):
    return {"pair_id": pair_id, "claim_id": claim_id, "claim_text": claim,
            "citation_marker": marker}


def test_only_sentences_with_several_references_are_split():
    """單篇引用的句子沒有這個問題，切了只是多一個出錯的機會。"""
    payload = {"ready_pairs": [
        _pair("p1", "c1", "(Smith, 2020)", "Prior work shows this, and more (Smith, 2020)."),
    ]}

    scoped, originals = apply_scoped_claims(payload)

    assert originals == {}
    assert scoped is payload


def test_a_shared_sentence_is_split_per_pair_and_the_original_is_kept():
    payload = {"ready_pairs": [
        _pair("p1", "c1", "(Press et al., 2022; Chen et al., 2023)"),
        _pair("p2", "c1", "(Dai et al., 2019; Bulatov et al., 2023)"),
        _pair("p3", "c1", "(Ding et al., 2023)"),
    ]}

    scoped, originals = apply_scoped_claims(payload)

    texts = [pair["claim_text"] for pair in scoped["ready_pairs"]]
    assert texts[1] == "utilizing recurrent memory (Dai et al., 2019; Bulatov et al., 2023)"
    assert texts[2] == "using sparsed attention (Ding et al., 2023)"
    assert len({t for t in texts}) == 3, "三筆要拿到三段不同的子句"
    assert set(originals) == {"p1", "p2", "p3"}
    assert all(value == SENTENCE for value in originals.values())
    # 原 payload 不可以被就地改掉
    assert payload["ready_pairs"][1]["claim_text"] == SENTENCE


def test_a_pair_whose_clause_cannot_be_found_keeps_the_whole_sentence():
    payload = {"ready_pairs": [
        _pair("p1", "c1", "(Press et al., 2022; Chen et al., 2023)"),
        _pair("p2", "c1", "(Nobody, 1999)"),
    ]}

    scoped, originals = apply_scoped_claims(payload)

    assert "p2" not in originals
    assert scoped["ready_pairs"][1]["claim_text"] == SENTENCE


def test_review_pairs_and_other_fields_are_untouched():
    payload = {"ready_pairs": [
        _pair("p1", "c1", "(Press et al., 2022; Chen et al., 2023)"),
        _pair("p2", "c1", "(Ding et al., 2023)"),
    ], "review_pairs": [{"pair_id": "r1", "claim_text": SENTENCE}],
        "document_id": "doc", "schema_version": "citation-batch.v1"}

    scoped, _ = apply_scoped_claims(payload)

    assert scoped["review_pairs"] == payload["review_pairs"]
    assert scoped["document_id"] == "doc"
    assert scoped["schema_version"] == "citation-batch.v1"
    assert scoped["ready_pairs"][0]["citation_marker"] == "(Press et al., 2022; Chen et al., 2023)"


def test_the_character_range_moves_with_the_clause():
    """交接格式會檢查 context[start:end] == claim_text，位置不跟著調會被擋下來。"""
    context = "Intro. " + SENTENCE + " Tail."
    start = context.index(SENTENCE)
    payload = {"ready_pairs": [
        {**_pair("p1", "c1", "(Press et al., 2022; Chen et al., 2023)"),
         "citation_group_id": "c1", "context": context,
         "paragraph_char_start": start, "paragraph_char_end": start + len(SENTENCE)},
        {**_pair("p2", "c1", "(Ding et al., 2023)"),
         "citation_group_id": "c1", "context": context,
         "paragraph_char_start": start, "paragraph_char_end": start + len(SENTENCE)},
    ]}

    scoped, _ = apply_scoped_claims(payload)

    for pair in scoped["ready_pairs"]:
        begin, stop = pair["paragraph_char_start"], pair["paragraph_char_end"]
        assert pair["context"][begin:stop] == pair["claim_text"]


def test_split_pairs_get_their_own_claim_id_and_matching_group_id():
    """同一個 claim_id 的配對必須共用同一段原句，所以拆開後要換 id；
    拿到同一段子句的配對共用同一個新 id。"""
    payload = {"ready_pairs": [
        {**_pair("p1", "c1", "(Press et al., 2022; Chen et al., 2023)"), "citation_group_id": "c1"},
        {**_pair("p2", "c1", "(Press et al., 2022; Chen et al., 2023)"), "citation_group_id": "c1"},
        {**_pair("p3", "c1", "(Ding et al., 2023)"), "citation_group_id": "c1"},
    ]}

    scoped, _ = apply_scoped_claims(payload)
    pairs = {pair["pair_id"]: pair for pair in scoped["ready_pairs"]}

    assert pairs["p1"]["claim_id"] == pairs["p2"]["claim_id"], "同一個括號裡的兩篇要共用"
    assert pairs["p1"]["claim_id"] != pairs["p3"]["claim_id"]
    for pair in pairs.values():
        assert pair["citation_group_id"] == pair["claim_id"]
    # 同一個新 claim_id 底下的原句必須一致，否則交接驗證會擋
    by_claim = {}
    for pair in scoped["ready_pairs"]:
        by_claim.setdefault(pair["claim_id"], set()).add(pair["claim_text"])
    assert all(len(texts) == 1 for texts in by_claim.values())
