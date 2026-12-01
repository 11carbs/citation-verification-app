"""Synthetic/offline checks only; no CNCV gold and no paid API requests."""
from contextlib import closing
from io import BytesIO
import json
from urllib.error import HTTPError

import pymupdf
import pytest

from scripts import q2_candidate as cli
from scripts.stage_two import simulated_transport
from src import q2_candidate_audit as wire
from src.jev_adapter import DEFAULT_MODEL, _TITLE_QUESTION, _SUPPORT_WITH_SOURCE_IDENTITY
from src.q2_candidate import BASELINE, CANDIDATE, LABELS, QUESTION, VARIANTS, CandidateModels, CandidateRunner, candidate_manifest
from src.q2_candidate_audit import Journal, RecordingTransport, AuditedJevTransport
from src.schemas import EvidenceBasis
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, InputCase, PreparedReference
from src.stage_two_models import ApiResponse, StageTwoModels
from src.stage_two_run import Checkpoint, StageTwoRunner, export_results


CASE = CitationCase("synthetic", "pair_1", "ref_1", "claim_1", "claim_1",
                    "Synthetic memory method [1].", "[1]", 'A. Writer, "Synthetic memory study," 2024.')
REFERENCE = PreparedReference("Synthetic memory study", identity_status="fixture")
EVIDENCE = EvidenceSnapshot(EvidenceBasis.FULL_TEXT, "Synthetic source describes a memory method.",
                            source="synthetic-fixture", fulltext_status="got_full_text")


def reply(label="accurate", **changes):
    answer = {"type": "choice", "choice": label, "confidence": .8,
              "probabilities": {key: float(key == label) for key in LABELS}}
    answer.update(changes)
    return ApiResponse({"id": "synthetic", "model": DEFAULT_MODEL,
                        "answers": {"citation_support": answer}},
                       {"trace_id": "synthetic", "request_id": "synthetic", "model": DEFAULT_MODEL})


@pytest.mark.parametrize("label", LABELS)
def test_candidate_sends_exact_user_choice_prompt_and_returns_native_label(label):
    calls = []
    def transport(endpoint, body):
        calls.append(body)
        return reply(label)
    models = CandidateModels(transport)
    result = models.q2(CANDIDATE, CASE.claim_text, REFERENCE.title, EVIDENCE.basis, EVIDENCE.text)
    assert calls[0]["model"] == DEFAULT_MODEL
    assert calls[0]["questions"] == {"citation_support": QUESTION}
    assert calls[0]["state"] == {"claim": CASE.claim_text, "evidence_type": EVIDENCE.basis,
                                  "evidence": EVIDENCE.text, "verified_source_title": REFERENCE.title}
    assert result["native_label"] == result["label"] == label
    assert result["classification_scheme"] == "citation_accuracy_three_choices"
    assert result["probabilities"] == {key: float(key == label) for key in LABELS}
    assert "score" not in result and "raw_score" not in result


@pytest.mark.parametrize("changes", [
    {"choice": "uncertain"}, {"type": "noul", "noul": .9},
    {"probabilities": {"accurate": .5}},
    {"probabilities": dict.fromkeys(LABELS, .8)},
    {"probabilities": {"accurate": float("nan"), "minor_error": 0., "major_error": 0.}},
    {"confidence": 1.1},
])
def test_invalid_candidate_answer_is_unscored_but_retained(changes):
    models = CandidateModels(lambda *args: reply(**changes))
    result = models.q2(CANDIDATE, CASE.claim_text, REFERENCE.title, EVIDENCE.basis, EVIDENCE.text)
    assert result["status"] == "api_error"
    assert "label" not in result


def test_q1_baseline_q2_method_b_and_retrieval_are_inherited_unchanged():
    assert CandidateModels.q1 is StageTwoModels.q1
    assert CandidateModels.llm is StageTwoModels.llm
    assert CandidateRunner._run_jev is StageTwoRunner._run_jev
    assert CandidateRunner._evidence is StageTwoRunner._evidence
    calls = []
    def transport(endpoint, body):
        calls.append(body)
        return simulated_transport(endpoint, body)
    models = CandidateModels(transport)
    models.q1(CASE.claim_text, REFERENCE.title)
    models.q2(BASELINE, CASE.claim_text, REFERENCE.title, EVIDENCE.basis, EVIDENCE.text)
    assert calls[0]["questions"] == {"title_relevance": _TITLE_QUESTION}
    assert calls[1]["questions"] == {"citation_support": _SUPPORT_WITH_SOURCE_IDENTITY}


class Provider:
    def __init__(self, evidence=EVIDENCE):
        self.evidence, self.prepared, self.retrieved = evidence, 0, 0
    def prepare(self, case):
        self.prepared += 1
        return REFERENCE
    def retrieve(self, case, reference):
        self.retrieved += 1
        return self.evidence


def test_pair_uses_same_q1_and_evidence_with_separate_outputs_and_audit(tmp_path):
    requests = []
    def transport(endpoint, body):
        requests.append(body)
        if body["questions"].get("citation_support") == QUESTION:
            return reply("minor_error")
        return simulated_transport(endpoint, body)
    journal = Journal(tmp_path / "api.jsonl")
    provider = Provider()
    inputs = [InputCase(CASE)]
    manifest = candidate_manifest(inputs, simulated=True, seed=1)
    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        runner = CandidateRunner(checkpoint, provider, CandidateModels(RecordingTransport(transport, journal)))
        runner.run_case(inputs[0], VARIANTS)
        runner.run_case(inputs[0], VARIANTS)
        baseline, candidate = (checkpoint.read(CASE.key, v) for v in VARIANTS)
        assert len(requests) == 3 and provider.prepared == provider.retrieved == 1
        assert requests[1]["state"] == requests[2]["state"]
        assert baseline["q1"] == candidate["q1"]
        assert baseline["evidence"] == candidate["evidence"]
        assert baseline["model_result"]["prompt_version"] == BASELINE
        assert candidate["label"] == "minor_error"
        assert candidate["model_result"]["probabilities"]["minor_error"] == 1.
        assert checkpoint.calls()[-1]["request"]["body"] == requests[-1]
        export_results(tmp_path, inputs, manifest, checkpoint)
    saved = json.loads((tmp_path / "results.json").read_text(encoding="utf8"))
    assert saved["manifest"]["variants"] == list(VARIANTS)
    assert saved["api_calls"][-1]["response"]["answers"]["citation_support"]["choice"] == "minor_error"
    assert "minor_error" in (tmp_path / "results.csv").read_text(encoding="utf-8-sig")
    assert len((tmp_path / "api.jsonl").read_text(encoding="utf8").splitlines()) == 6


@pytest.mark.parametrize("stop", ["title", "q1"])
def test_no_candidate_q2_label_for_title_fallback_or_q1_stop(stop, tmp_path):
    calls = []
    def transport(endpoint, body):
        calls.append(body)
        response = simulated_transport(endpoint, body)
        if stop == "q1" and "title_relevance" in body["questions"]:
            response.payload["answers"]["title_relevance"].update(choice="unrelated",
                probabilities={"related": 0., "uncertain": 0., "unrelated": 1.})
        return response
    provider = Provider(EvidenceSnapshot(EvidenceBasis.TITLE, REFERENCE.title))
    with closing(Checkpoint(tmp_path, candidate_manifest([InputCase(CASE)], simulated=True, seed=1))) as cp:
        CandidateRunner(cp, provider, CandidateModels(transport)).run_case(InputCase(CASE), VARIANTS)
        result = cp.read(CASE.key, CANDIDATE)
        assert result["status"] == ("title_only" if stop == "title" else "q1_stopped")
        assert result["label"] is None and result["model_result"] is None
        assert all(QUESTION not in body["questions"].values() for body in calls)


def test_candidate_history_is_invalidated_on_source_conflict(tmp_path):
    def transport(endpoint, body):
        return reply() if body["questions"].get("citation_support") == QUESTION else simulated_transport(endpoint, body)
    item = InputCase(CASE)
    with closing(Checkpoint(tmp_path, candidate_manifest([item], simulated=True, seed=1))) as cp:
        runner = CandidateRunner(cp, Provider(), CandidateModels(transport))
        runner.run_case(item, VARIANTS)
        record = cp.read(CASE.key, "reference")
        record["reference"]["identity_status"] = "identifier_conflict"
        cp.write(CASE.key, "reference", record)
        runner.run_case(item, VARIANTS)
        held = cp.read(CASE.key, CANDIDATE)
        assert held["status"] == "identity_conflict" and held["label"] is None
        assert held["superseded_model_result"]["native_label"] == "accurate"


@pytest.mark.parametrize("retry_header", ["Retry-After", "retry-after"])
def test_wire_audit_keeps_retry_error_and_raw_response_without_credentials(tmp_path, monkeypatch, retry_header):
    raw = json.dumps(reply().payload).encode()
    calls = []
    class Response(BytesIO):
        status, headers = 200, {"Content-Type": "application/json"}
    def open_request(request, **kwargs):
        calls.append(request)
        if len(calls) == 1:
            raise HTTPError(request.full_url, 429, "retry", {retry_header: "0"}, BytesIO(b'{"error":"fixture rate limit"}'))
        return Response(raw)
    monkeypatch.setattr(wire, "urlopen", open_request)
    journal = Journal(tmp_path / "wire.jsonl")
    delegate = AuditedJevTransport("fixture-secret", journal, max_requests=2)
    delegate.min_interval = 0
    models = CandidateModels(RecordingTransport(delegate, journal))
    result = models.q2(CANDIDATE, CASE.claim_text, REFERENCE.title, EVIDENCE.basis, EVIDENCE.text)
    assert result["label"] == "accurate" and len(calls) == 2
    assert result["api"]["attempts"][0]["retry_after_seconds"] == 0
    text = (tmp_path / "wire.jsonl").read_text(encoding="utf8")
    assert "fixture-secret" not in text
    events = [json.loads(line) for line in text.splitlines()]
    responses = [r for r in events if r["event"] == "http_response"]
    assert [r["http_status"] for r in responses] == [429, 200]
    import base64
    assert base64.b64decode(responses[0]["body_base64"]) == b'{"error":"fixture rate limit"}'
    assert base64.b64decode(responses[1]["body_base64"]) == raw


def test_pdf_only_entry_rejects_gold_files_and_live_requires_explicit_budget(tmp_path):
    with pytest.raises(ValueError, match="原始 PDF"):
        cli.pdf_inputs([tmp_path / "CNCV-normalized-and-gold.jsonl"])
    with pytest.raises(SystemExit):
        cli.main(["run", "--pdf", "unused.pdf", "--output", str(tmp_path), "--live"])


def test_pdf_cli_default_is_offline_and_keeps_both_prompt_versions(tmp_path):
    pdf = tmp_path / "synthetic.pdf"
    with pymupdf.open() as document:
        page = document.new_page()
        page.insert_text((60, 72), "Synthetic work uses memory [1].")
        page.insert_text((60, 120), "References")
        page.insert_text((60, 150), '[1] A. Writer, "Synthetic memory study," 2024.')
        document.save(pdf)
    out = tmp_path / "run"
    assert cli.main(["run", "--pdf", str(pdf), "--output", str(out)]) == 0
    result = json.loads((out / "results.json").read_text(encoding="utf8"))
    assert result["manifest"]["simulated"] and result["manifest"]["settings"]["gold_fields_read"] is False
    prompts = json.loads((out / "prompts.json").read_text(encoding="utf8"))
    assert prompts[CANDIDATE] == QUESTION and prompts[BASELINE] == _SUPPORT_WITH_SOURCE_IDENTITY
    assert all(r["variant"] != "llm-direct" for r in result["results"])


def test_candidate_rejects_title_input_without_sending_a_request():
    calls = []
    models = CandidateModels(lambda *args: calls.append(args))
    result = models.q2(CANDIDATE, CASE.claim_text, REFERENCE.title, EvidenceBasis.TITLE, REFERENCE.title)
    assert result["status"] == "api_error" and calls == [] and "label" not in result


def test_changed_candidate_prompt_cannot_reuse_a_checkpoint(tmp_path, monkeypatch):
    from copy import deepcopy
    from src import q2_candidate
    inputs = [InputCase(CASE)]
    with closing(Checkpoint(tmp_path, candidate_manifest(inputs, simulated=True, seed=1))):
        pass
    different = deepcopy(QUESTION)
    different["instructions"] += " Different experimental version."
    monkeypatch.setattr(q2_candidate, "QUESTION", different)
    with pytest.raises(ValueError, match="批次版本不同"):
        Checkpoint(tmp_path, candidate_manifest(inputs, simulated=True, seed=1))


def test_exported_candidate_manifest_cannot_mutate_the_original_prompt():
    from src.q2_candidate import candidate_prompts
    from src.stage_two_models import prompt_manifest
    before = json.dumps(prompt_manifest(), sort_keys=True)
    exported = candidate_prompts()
    exported[BASELINE]["instructions"] = "Must remain local to this exported copy"
    assert json.dumps(prompt_manifest(), sort_keys=True) == before
