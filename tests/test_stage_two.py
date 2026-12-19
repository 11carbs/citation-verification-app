"""Exercise real boundary code with deterministic source and model responses."""

from dataclasses import asdict, replace
from io import BytesIO
import json
from types import SimpleNamespace
from urllib.error import HTTPError

import pytest

from scripts.stage_two import main, simulated_transport
from src.adapters import ReferenceLookupResult
from src.document_conversion import convert_pasted_paper
from src.fulltext_sources import FullTextResult, FullTextStatus
from src.handoff_bundle import build_handoff_bundle
from src.schemas import EvidenceBasis, SourceStatus
from src.source_evidence import EvidenceResolver
from src.stage_two_evaluation import GOLD_COLUMNS, annotation_rows, evaluate, metrics
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, InputCase, PreparedReference, read_inputs, sample_cases
from src.stage_two_models import ApiResponse, BudgetExhausted, OpenRouterTransport, StageTwoModels, VARIANTS
from src.stage_two_run import Checkpoint, StageTwoRunner, export_results, make_manifest, write_csv
from src.whole_paper import extract_whole_paper


CASE = CitationCase(
    "doc-test", "pair_0001", "ref_a_001", "claim_0001", "claim_0001",
    "The study used masked training [1].", "[1]",
    "Devlin, J. (2019). BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding.",
)
REFERENCE = PreparedReference("BERT: Pre-training of Deep Bidirectional Transformers for Language Understanding",
                              "10.18653/v1/N19-1423", identity_status="fixture")
EVIDENCE = EvidenceSnapshot(EvidenceBasis.FULL_TEXT, "The study used masked training.", "test-fulltext",
                            locations=({"section": "Methods"},), fulltext_status="got_full_text",
                            retrieval_status="found")


def manifest(inputs, variants=VARIANTS):
    return make_manifest(inputs, variants, seed=413, documents=None, per_document=None,
                         jev_model="jev", llm_model="llm", simulated=True)


class RecordingTransport:
    def __init__(self, events, *, unrelated=False, choices=None, limit=None):
        self.events = events
        self.unrelated = unrelated
        self.choices = choices or {}
        self.limit = limit
        self.calls = []

    def __call__(self, endpoint, body):
        if self.limit is not None and len(self.calls) >= self.limit:
            raise BudgetExhausted("test")
        self.calls.append(body)
        response = simulated_transport(endpoint, body)
        if "questions" not in body:
            self.events.append("llm")
            return response
        name, prompt = next(iter(body["questions"].items()))
        self.events.append(name)
        label = "unrelated" if name == "title_relevance" and self.unrelated else self.choices.get(name)
        if label:
            response.payload["answers"][name].update(choice=label, probabilities={
                option: float(option == label) for option in prompt["criteria"]
            })
        return response


class RecordingProvider:
    def __init__(self, events, evidence=EVIDENCE, reference=REFERENCE):
        self.events = events
        self.evidence = evidence
        self.reference = reference

    def prepare(self, case):
        self.events.append("prepare")
        return self.reference

    def retrieve(self, case, reference):
        self.events.append("retrieve")
        return self.evidence


def test_all_variants_use_one_q1_and_one_frozen_evidence_and_b_receives_only_title(tmp_path):
    inputs, events = [InputCase(CASE)], []
    transport = RecordingTransport(events)
    checkpoint = Checkpoint(tmp_path, manifest(inputs))
    runner = StageTwoRunner(checkpoint, RecordingProvider(events), StageTwoModels(transport))
    runner.run_case(inputs[0], VARIANTS)
    assert events == ["llm", "prepare", "title_relevance", "retrieve", *["citation_support"] * 3]
    q2 = [checkpoint.read(CASE.key, name) for name in VARIANTS[:3]]
    assert len({row["evidence_id"] for row in q2}) == 1
    assert all(row["model_result"]["input"]["claim"] == CASE.claim_text for row in q2)
    assert [row["model_result"]["native_label"] for row in q2] == ["不確定", "insufficient_evidence",
                                                                  "insufficient_evidence"]
    assert "score" not in q2[1]["model_result"]
    assert transport.calls[3]["questions"]["citation_support"]["criteria"] == transport.calls[4]["questions"][
        "citation_support"
    ]["criteria"]
    call = transport.calls[0]
    assert json.loads(call["messages"][1]["content"]) == {
        "claim": CASE.claim_text, "title": REFERENCE.title, "reference_number": CASE.ref_id}
    assert call["plugins"] == [{"id": "web", "enabled": False}]
    assert "tools" not in call
    runner.run_case(inputs[0], VARIANTS)
    assert len(transport.calls) == 5
    checkpoint.close()


def test_q1_unrelated_still_checks_evidence_before_any_verdict(tmp_path):
    inputs, events = [InputCase(CASE)], []
    checkpoint = Checkpoint(tmp_path, manifest(inputs))
    runner = StageTwoRunner(
        checkpoint, RecordingProvider(events), StageTwoModels(RecordingTransport(events, unrelated=True)),
    )
    runner.run_case(inputs[0], VARIANTS)
    assert events == ["llm", "prepare", "title_relevance", "retrieve", *["citation_support"] * 3]
    assert all(checkpoint.read(CASE.key, name)["status"] == "completed" for name in VARIANTS[:3])
    assert checkpoint.read(CASE.key, VARIANTS[0])["q1"]["choice"] == "unrelated"
    checkpoint.close()


def test_old_q1_stopped_checkpoint_is_rechecked_with_evidence(tmp_path):
    inputs, events = [InputCase(CASE)], []
    checkpoint = Checkpoint(tmp_path, manifest(inputs))
    checkpoint.write(CASE.key, "q1", {"status": "completed", "choice": "unrelated"})
    checkpoint.write(CASE.key, "jev-v1", {"status": "q1_stopped", "label": "unsupported"})
    runner = StageTwoRunner(
        checkpoint, RecordingProvider(events), StageTwoModels(RecordingTransport(events)),
    )
    runner.run_case(inputs[0], ("jev-v1",))
    assert events == ["prepare", "retrieve", "citation_support"]
    assert checkpoint.read(CASE.key, "jev-v1")["status"] == "completed"
    checkpoint.close()


def test_title_only_is_shared_separately_and_has_no_content_evidence_id(tmp_path):
    inputs, events = [InputCase(CASE)], []
    ev = EvidenceSnapshot(EvidenceBasis.TITLE, REFERENCE.title, fulltext_status="no_open_access",
                          abstract_status="lookup_failed")
    checkpoint = Checkpoint(tmp_path, manifest(inputs))
    runner = StageTwoRunner(checkpoint, RecordingProvider(events, ev), StageTwoModels(RecordingTransport(events)))
    runner.run_case(inputs[0], VARIANTS)
    records = [checkpoint.read(CASE.key, v) for v in VARIANTS[:3]]
    assert events.count("citation_support") == 1
    assert all(r["status"] == "title_only" and not r["evidence_id"] for r in records)
    assert all(r["model_result"]["prompt_version"] == "jev-title-fallback-v1" for r in records)
    assert [c["step"] for c in checkpoint.calls()] == ["llm-direct", "q1", "title_fallback"]
    checkpoint.close()


def test_resume_after_interruption_and_keep_pair_ids_scoped_to_document(tmp_path):
    second = replace(CASE, document_id="doc-two")
    inputs, events = [InputCase(CASE), InputCase(second)], []
    spec = manifest(inputs)
    checkpoint = Checkpoint(tmp_path, spec)
    limited = StageTwoRunner(checkpoint, RecordingProvider(events),
                             StageTwoModels(RecordingTransport(events, limit=2)))
    with pytest.raises(BudgetExhausted):
        limited.run_case(inputs[0], VARIANTS)
    checkpoint.close()
    resumed = Checkpoint(tmp_path, spec)
    runner = StageTwoRunner(resumed, RecordingProvider(events), StageTwoModels(RecordingTransport(events)))
    for item in inputs:
        runner.run_case(item, VARIANTS)
    assert events.count("title_relevance") == 2
    assert events.count("citation_support") == 6
    assert events.count("retrieve") == 2
    assert export_results(tmp_path, inputs, spec, resumed)["saved_results"] == 8
    resumed.close()
    with pytest.raises(ValueError, match="輸出目錄"):
        Checkpoint(tmp_path, {**spec, "seed": 0})
    assert len(read_inputs([tmp_path / "evidence.json"])) == 2


@pytest.mark.parametrize("review", [False, True])
def test_missing_title_and_review_rows_make_no_network_calls(tmp_path, review):
    case = replace(CASE, match_status="ambiguous", error_message="needs review") if review else replace(CASE, ref_raw="[1]")
    inputs, events = [InputCase(case)], []
    checkpoint = Checkpoint(tmp_path, manifest(inputs))
    runner = StageTwoRunner(checkpoint, RecordingProvider(events, reference=PreparedReference("")),
                            StageTwoModels(RecordingTransport(events)))
    runner.run_case(inputs[0], VARIANTS)
    assert events == ([] if review else ["prepare"])
    assert checkpoint.read(case.key, "jev-v1")["status"] == ("review_required" if review else "missing_title")
    assert checkpoint.read(case.key, "jev-v1")["label"] is None
    checkpoint.close()


@pytest.mark.parametrize(("markdown", "basis", "retrieval", "abstract_calls"), [
    ("## Results\n\nThe study used masked training across several corpora.", EvidenceBasis.FULL_TEXT, "found", 0),
    ("## Results\n\nThe masked regions were outlined by every analyst during manual annotation.", EvidenceBasis.FULL_TEXT,
     "weak_match", 0),
    ("## Results\n\nOcean water contains a variety of dissolved salts.", EvidenceBasis.ABSTRACT, "no_relevant_passage", 1),
])
def test_fulltext_retrieval_triggered_fallback_uses_prechecked_metadata(markdown, basis, retrieval, abstract_calls):
    calls = []
    full = SimpleNamespace(downloader=SimpleNamespace(), fetch=lambda meta: FullTextResult(
        FullTextStatus.GOT_FULL_TEXT, markdown=markdown, source="oa_html", url="https://example.org/paper",
    ))

    def lookup(pair, meta):
        calls.append(meta.doi)
        return ReferenceLookupResult(pair.ref_number, meta.title, meta.doi, abstract="The study used masked training.",
                                     source_status=SourceStatus.GOT_ABSTRACT)

    provider = LegacyEvidenceProvider(EvidenceResolver(full, SimpleNamespace(lookup_with_metadata=lookup)))
    evidence = provider.retrieve(CASE, REFERENCE)
    assert evidence.basis == basis
    assert evidence.retrieval_status == retrieval
    assert calls == [REFERENCE.doi] * abstract_calls


def test_crossref_title_is_prepared_without_downloading_fulltext():
    def get(url):
        assert url.endswith(REFERENCE.doi.casefold())
        return 200, {"message": {"DOI": REFERENCE.doi, "type": "proceedings-article", "title": [REFERENCE.title]}}, ""

    def fetch(meta):
        pytest.fail("Q1 preparation must never download full text")

    resolver = EvidenceResolver(SimpleNamespace(fetch=fetch, downloader=SimpleNamespace()),
                                SimpleNamespace(http=SimpleNamespace(get=get)))
    ref = LegacyEvidenceProvider(resolver).prepare(replace(CASE, ref_raw=f"doi: {REFERENCE.doi}"))
    assert ref.title == REFERENCE.title
    assert ref.identity_status == "crossref_doi"


def test_both_sources_unavailable_preserves_title_and_failure_reasons():
    full = SimpleNamespace(downloader=SimpleNamespace(), fetch=lambda meta: FullTextResult(
        FullTextStatus.FETCH_FAILED, note="test fulltext download failure",
    ))
    lookup = SimpleNamespace(lookup_with_metadata=lambda pair, meta: ReferenceLookupResult(
        pair.ref_number, meta.title, source_status=SourceStatus.LOOKUP_FAILED, error_message="test HTTP 429",
    ))
    evidence = LegacyEvidenceProvider(EvidenceResolver(full, lookup)).retrieve(CASE, REFERENCE)
    assert evidence.basis == EvidenceBasis.TITLE
    assert evidence.text == REFERENCE.title
    assert evidence.fulltext_status == "fetch_failed"
    assert evidence.abstract_status == "lookup_failed"
    assert "test fulltext download failure" in evidence.note and "test HTTP 429" in evidence.note


def test_actual_handoff_and_repeatable_sampling(tmp_path):
    paths = []
    for i in range(3):
        doc = convert_pasted_paper(f"Study {i} reported a result (Wang, 2024).\n\nReferences\nWang, A. (2024). A study.")
        path = tmp_path / f"{i}.json"
        path.write_bytes(build_handoff_bundle(doc, extract_whole_paper(doc)).to_json_bytes())
        paths.append(path)
    cases = read_inputs(paths)
    assert {c.case.ref_id for c in cases} == {"ref_a_001"}
    assert len({c.case.key for c in cases}) == 3
    assert sample_cases(cases, seed=42, documents=2) == sample_cases(list(reversed(cases)), seed=42, documents=2)


def test_openrouter_retry_after_is_bounded_and_cost_is_reported(monkeypatch):
    requests = []

    def open_stub(request, timeout):
        requests.append(request)
        if len(requests) == 1:
            raise HTTPError(request.full_url, 429, "limited", {"Retry-After": "0"}, None)
        return BytesIO(b'{"id":"request","usage":{"cost":0.0001}}')

    monkeypatch.setattr("src.stage_two_models.urlopen", open_stub)
    transport = OpenRouterTransport("unused", max_requests=2, min_interval=0)
    response = transport("https://example.org/api", {"model": "test"})
    assert [a["http_status"] for a in response.audit["attempts"]] == [429, 200]
    assert response.audit["cost_usd"] == .0001
    with pytest.raises(BudgetExhausted):
        transport("https://example.org/api", {"model": "test"})


def test_cli_exports_and_compares_full_source_and_content_gold_separately(tmp_path):
    path = tmp_path / "input.json"
    path.write_text(json.dumps({
        "schema_version": "stage-two-evidence.v1",
        "cases": [{"case": asdict(CASE), "reference": asdict(REFERENCE), "evidence": asdict(EVIDENCE)}],
    }), encoding="utf-8")
    output = tmp_path / "result"
    assert main(["run", "--input", str(path), "--output", str(output), "--simulate"]) == 0
    run = json.loads((output / "results.json").read_text("utf-8"))
    gold = {}
    for row in annotation_rows(run):
        target = row["target"]
        label = "fully_supported" if target == "full_source" else "insufficient_evidence"
        gold[(target, row["document_id"], row["pair_id"], row.get("evidence_id", ""))] = {
            "reviewed": True, "human_label": label,
        }
    report, joined = evaluate(run, gold)
    assert report["full_source"]["jev-v2"]["common_three_way"]["accuracy"] == 0
    assert report["model_evidence"]["jev-v2"]["common_three_way"]["accuracy"] == 1
    assert report["model_evidence"]["jev-v2"]["original_four_way"]["accuracy"] == 1
    assert "llm-direct" not in report["model_evidence"]
    assert len(joined) == 7
    assert report["total_api_cost"]["simulated_calls"] == 5
    assert report["total_api_cost"]["known_usd"] == 0
    assert metrics([("x", "x"), ("y", "x")], ("x", "y"))["macro_f1"] == pytest.approx(1 / 3)
    full_key = ("full_source", CASE.document_id, CASE.pair_id, "")
    gold[full_key]["human_label"] = "unverifiable"
    report, _ = evaluate(run, gold)
    assert report["full_source"]["jev-v2"]["excluded_from_matrix"] == {"human_unverifiable": 1}
    assert report["full_source"]["jev-v2"]["common_three_way"]["evaluated"] == 0
    template_path = tmp_path / "annotation-template.csv"
    report_path = tmp_path / "evaluation"
    gold_path = tmp_path / "test-fixture-labels.csv"
    assert main(["annotation-template", "--results", str(output / "results.json"),
                 "--output", str(template_path)]) == 0
    write_csv(gold_path, GOLD_COLUMNS, [
        {**row, "human_label": "insufficient_evidence", "reviewed": "yes",
         "annotator": "automated-test-fixture", "label_basis": "synthetic test case"}
        for row in annotation_rows(run)
    ])
    assert main(["evaluate", "--results", str(output / "results.json"), "--gold", str(gold_path),
                 "--output", str(report_path)]) == 0
    assert (report_path / "confusion_matrices.csv").is_file()
    assert (report_path / "evaluation_rows.csv").is_file()


def test_new_b_rejects_unexpected_tool_use():
    def transport(endpoint, body):
        return ApiResponse({"choices": [{"message": {"content": '{"support_score":0.85}',
                                                     "tool_calls": [{"id": "tool"}]}}]}, {})

    result = StageTwoModels(transport).llm(CASE.claim_text, REFERENCE.title)
    assert result["status"] == "api_error"
    assert "label" not in result


@pytest.mark.parametrize(("native", "label"), [
    ("F", "unsupported"), ("U", "uncertain"), ("T", "supported"),
])
def test_direct_classification(native, label):
    def transport(endpoint, body):
        assert json.loads(body["messages"][1]["content"]) == {"claim": CASE.claim_text, "title": REFERENCE.title}
        schema = body["response_format"]["json_schema"]["schema"]
        assert schema["required"] == ["classification"]
        assert schema["properties"]["classification"]["enum"] == ["T", "F", "U"]
        content = json.dumps({"classification": native})
        return ApiResponse({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}, {})

    result = StageTwoModels(transport).llm(CASE.claim_text, REFERENCE.title)
    assert result["status"] == "completed" and result["native_label"] == native
    assert "score" not in result and result["label"] == label


@pytest.mark.parametrize("content", [
    '{"support_score":0.09}', '{"support_score":1}', '{"support_score":true}',
    '{"support_score":NaN}', '{"support_score":"0.8"}', '{"classification":"supported"}',
    '{"support_score":0.8,"classification":"supported"}',
])
def test_direct_rejects_invalid_responses(content):
    response = ApiResponse({"choices": [{"finish_reason": "stop", "message": {"content": content}}]}, {})
    result = StageTwoModels(lambda endpoint, body: response).llm(CASE.claim_text, REFERENCE.title)
    assert result["status"] == "api_error"
    assert "score" not in result and "label" not in result
