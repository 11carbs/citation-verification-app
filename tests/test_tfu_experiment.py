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


@pytest.mark.parametrize(("author", "year", "expected"), [
    ("Lin", "2019", "Lin, 2019"),
    ("Lin", "2020b", "Lin, 2020b"),
    ("Chen", "2024", "Chen et al., 2024"),
    ("Chen", "2023", None),
    ("Other", "2024", None),
])
def test_one_target_per_group_member(author, year, expected):
    from src.whole_paper import citation_target
    marker = "(Lin, 2019, 2020b; Chen et al., 2024)"
    case = CitationCase("doc", "pair", "ref_a_034", "group", "group",
                        "Finding " + marker, marker, "raw", authors=(author,), year=year)
    assert citation_target(case) == expected


def test_only_b_gets_title_examples():
    from scripts.tfu_experiment import EXAMPLES, TITLE_EXAMPLES
    assert TITLE_EXAMPLES.count("Title:") == 4
    assert "abstract" not in TITLE_EXAMPLES.lower()
    assert TITLE_EXAMPLES in prompt("B", "v11") and EXAMPLES not in prompt("B", "v11")
    assert EXAMPLES in prompt("C", "v11") and EXAMPLES in prompt("A", "v11")["instructions"]


def test_author_year_binding_migrates_only_after_verification():
    from scripts.tfu_experiment import frozen
    row = record()
    marker = "(Lin, 2019; Chen et al., 2024)"
    row["case"].update(ref_id="ref_a_003", claim_text="Finding " + marker,
                       citation_marker=marker, authors=("Chen",), year="2024")
    model = row["model_result"]
    model["prompt_version"] = WEB_JEV
    model["input"].update(claim=row["case"]["claim_text"], reference_number="ref_a_003")
    row["evidence_id"] = fingerprint([model["input"], snapshot_binding(
        CitationCase(**row["case"]), PreparedReference(**row["reference"]), EvidenceSnapshot(**row["evidence"]))])
    assert frozen(row)["reference_number"] == "Chen et al., 2024"
    assert model["input"]["reference_number"] == "ref_a_003"
    model["input"]["reference_number"] = "Lin, 2019"
    with pytest.raises(ValueError):
        frozen(row)


def test_numeric_range_and_ambiguous_targets():
    from src.whole_paper import citation_target
    case = CitationCase("doc", "pair", "ref_n_2", "g", "g", "Q [1]–[3]", "[1]–[3]", "raw")
    assert citation_target(case) == 2
    from dataclasses import replace
    assert citation_target(replace(case, ref_id="ref_n_5")) is None
    assert citation_target(replace(case, match_status="ambiguous")) is None
    assert citation_target(replace(case, claim_text="Q [2]")) is None


@pytest.mark.parametrize("method", ["A", "B", "C"])
def test_error_is_not_false_or_uncertain(method):
    def failure(url, body):
        return ApiResponse({}, {}, "OpenRouter HTTP 503")
    result = compare(record(), StageTwoModels(failure), [method], ["v3"])[0]
    assert result["result"] == "無法查核" and result["classification"] == ""
    assert "503" in result["error"]
