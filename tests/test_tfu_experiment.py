import json
from dataclasses import asdict

import pytest

from scripts.stage_two import simulated_transport
from scripts.tfu_experiment import QUESTIONS, compare, frozen, prompt
from src.complete_source import SOURCE_LIMIT
from src.schemas import EvidenceBasis
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, PreparedReference, fingerprint, snapshot_binding
from src.stage_two_models import ApiResponse, StageTwoModels, TFU_QUESTION, WEB_JEV


def record(basis=EvidenceBasis.FULL_TEXT):
    case = CitationCase("doc", "p", "ref_n_3", "g", "g", "Q [2,3]", "[2,3]", "raw")
    ref = PreparedReference("Paper", doi="10.1234/a", identity_status="crossref_doi", version="edition")
    ev = EvidenceSnapshot(basis, "start\n" + str(basis) * 1000 + "END",
                          source_identity=ref.source_identity, source_version=ref.version,
                          identity_status="linked_to_checked_reference")
    state = {"claim": case.claim_text, "reference_number": 3, "verified_source_title": ref.title,
             "evidence": ev.text, "evidence_type": basis}
    return {"case": asdict(case), "reference": asdict(ref), "evidence": asdict(ev),
            "model_result": {"input": state}, "status": "completed", "variant": WEB_JEV,
            "evidence_id": fingerprint([state, snapshot_binding(case, ref, ev)])}


@pytest.mark.parametrize("version", list(QUESTIONS))
def test_payloads(version):
    calls = []

    def send(url, body):
        calls.append(body)
        return simulated_transport(url, body)

    rows = compare(record(), StageTwoModels(send), "ABC", [version])
    title, jev, chat = calls
    title_input = json.loads(title["messages"][1]["content"])
    assert title_input == {"claim": "Q [2,3]", "reference_number": 3, "title": "Paper"}
    assert jev["questions"]["citation_support"]["criteria"] == TFU_QUESTION["criteria"]
    assert jev["state"] == json.loads(chat["messages"][1]["content"]) == frozen(record())
    assert title["model"] == chat["model"] != jev["model"]
    assert rows[0]["source_sha256"] == rows[2]["source_sha256"]
    assert all(r["classification"] == "U" for r in rows)
    assert "prior knowledge" in prompt("B", version)
    assert all((version == "v11") == ("fictional cases" in str(prompt(m, version))) for m in "ABC")


@pytest.mark.parametrize("limited", ["A", "C"])
@pytest.mark.parametrize("has_backup", [True, False])
def test_common_fallback(limited, has_backup):
    def send(url, body):
        method = "A" if "state" in body else "C"
        state = body.get("state") or json.loads(body["messages"][1]["content"])
        if method == limited and state["evidence_type"] == EvidenceBasis.FULL_TEXT:
            return ApiResponse({}, {}, SOURCE_LIMIT)
        return simulated_transport(url, body)

    backup = record(EvidenceBasis.ABSTRACT) if has_backup else None
    results = compare(record(), StageTwoModels(send), "AC", ["brief", "v3"], backup)
    assert all(r["comparable"] == has_backup for r in results)
    assert all(r["input"] == (frozen(backup) if has_backup else {}) for r in results)
    assert all(r["fallback"] and bool(r["classification"]) == has_backup for r in results)


def test_binding_and_identity_are_mandatory():
    for key in ["text", "source_identity", "identity_status", "source_version"]:
        row = record()
        row["evidence"][key] = "bad"
        with pytest.raises(ValueError):
            frozen(row)


@pytest.mark.parametrize("content", ['{"classification":"U","classification":"F"}',
                                     '{"classification":"T","why":"extra"}',
                                     '{"classification":"t"}', '{"support_score":0.75}', 'null'])
def test_invalid_chat_never_becomes_a_label(content):
    payload = {"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
    result = StageTwoModels(lambda *args: ApiResponse(payload, {})).llm("sentence", "title")
    assert result["status"] == "api_error" and "native_label" not in result
