"""The shared batch intake scopes once, before handoff validation, for both entrypoints."""

from copy import deepcopy
from dataclasses import asdict
import json

import pytest

from src import claim_scope, stage_two_inputs
from src.document_conversion import convert_pasted_paper
from src.handoff_bundle import build_handoff_bundle
from src.stage_two_inputs import _from_batch, read_inputs
from src.stage_two_web import checked_replay, run_web_review
from src.whole_paper import extract_whole_paper


SENTENCE = (
    "Methods extend context windows [1,2], utilize recurrent memory [3], "
    "and improve external retrieval [4]."
)


def multi_bundle():
    references = "\n".join(
        f'[{i}] A. Writer, "Reference source number {i}," Journal, 2024.'
        for i in range(1, 5)
    )
    document = convert_pasted_paper(f"{SENTENCE}\n\nReferences\n{references}")
    return json.loads(build_handoff_bundle(document, extract_whole_paper(document)).to_json_bytes())


def test_batch_intake_scopes_before_validating_groups_and_preserves_pair_identity():
    payload = multi_bundle()
    before = deepcopy(payload)
    expected, originals = claim_scope.apply_scoped_claims(payload)
    assert len(originals) == 4

    cases = {item.case.pair_id: item.case for item in _from_batch(payload)}

    assert payload == before
    assert set(cases) == {pair["pair_id"] for pair in payload["ready_pairs"]}
    for pair in expected["ready_pairs"]:
        case = cases[pair["pair_id"]]
        assert case.claim_text == pair["claim_text"]
        assert case.claim_id == case.citation_group_id == pair["claim_id"]
        assert case.ref_id == pair["reference"]["ref_id"]
        assert case.ref_raw == pair["reference"]["raw_text"]
        assert case.citation_marker == pair["citation_marker"]
        assert case.context[pair["paragraph_char_start"]:pair["paragraph_char_end"]] == case.claim_text
    assert len({case.claim_id for case in cases.values()}) == 3


def test_web_and_batch_use_the_same_single_scoping_pass(tmp_path, monkeypatch):
    payload = multi_bundle()
    path = tmp_path / "batch.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    calls = []

    def counted(value):
        calls.append(deepcopy(value))
        return claim_scope.apply_scoped_claims(value)

    monkeypatch.setattr(stage_two_inputs, "apply_scoped_claims", counted)
    batch = read_inputs([path])
    assert len(calls) == 1 and calls[0] == payload
    calls.clear()

    # Offline Jev fixture only: no model API, no method-B settings changes.
    result, _ = run_web_review(payload, ("jev-v1",), 4, tmp_path / "web", {}, simulated=True)
    assert len(calls) == 1 and calls[0] == payload
    assert result["cases"] == json.loads(json.dumps([asdict(item.case) for item in batch]))
    assert all(row["case"]["claim_text"] != SENTENCE for row in result["results"])
    assert checked_replay(json.dumps(result).encode(), payload)["results"] == result["results"]


def test_single_reference_and_review_rows_keep_their_claims_and_validation():
    document = convert_pasted_paper(
        'The method uses memory, and retrieval [1]. Missing source [9].\n\nReferences\n'
        '[1] A. Writer, "Reference source number one," Journal, 2024.'
    )
    payload = json.loads(build_handoff_bundle(document, extract_whole_paper(document)).to_json_bytes())
    assert payload["ready_pairs"] and payload["review_pairs"]
    originals = {pair["pair_id"]: pair for group in ("ready_pairs", "review_pairs") for pair in payload[group]}
    for item in _from_batch(payload):
        assert item.case.claim_text == originals[item.case.pair_id]["claim_text"]
        assert item.case.claim_id == originals[item.case.pair_id]["claim_id"]
        assert item.case.match_status == originals[item.case.pair_id]["match_status"]
    broken = deepcopy(payload)
    broken["ready_pairs"][0]["paragraph_char_start"] += 1
    with pytest.raises(ValueError, match="字元範圍"):
        _from_batch(broken)


def test_unscopable_multi_reference_keeps_whole_sentence():
    payload = multi_bundle()
    text = "All these references support the same statement [1,2,3,4]."
    for pair in payload["ready_pairs"]:
        pair.update(claim_text=text, context=text, citation_marker="[1,2,3,4]",
                    paragraph_char_start=0, paragraph_char_end=len(text))
    assert all(item.case.claim_text == text for item in _from_batch(payload))
