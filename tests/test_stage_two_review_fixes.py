"""Stage-two audit regressions. Network and model responses are offline fixtures."""

from contextlib import closing
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from hashlib import sha256
from io import BytesIO
import json
import sqlite3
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
from src.stage_two_evaluation import GOLD_COLUMNS, annotation_rows, evaluate, load_gold, metrics
from src.stage_two_evidence import LegacyEvidenceProvider, StageTwoFullTextCache
from src.stage_two_inputs import (
    MAX_CLAIM_CHARS, SNAPSHOT_VERSION, CitationCase, EvidenceSnapshot, InputCase, PreparedReference, read_inputs,
    snapshot_binding,
)
from src.stage_two_models import ApiResponse, BudgetExhausted, OpenRouterTransport, StageTwoModels, VARIANTS, prompt_manifest
from src.stage_two_run import Checkpoint, StageTwoRunner, efficiency_summary, export_results, make_manifest, write_csv
from src.whole_paper import extract_whole_paper


TITLE = "An assessment of masked training"
DOI = "10.5555/training"
CASE = CitationCase("doc-1", "pair-1", "ref_a_001", "claim-1", "claim-1",
                    "The study used masked training [1].", "[1]", f'A. Writer, "{TITLE}," 2023, doi:{DOI}.')
REFERENCE = PreparedReference(TITLE, DOI, identity_status="crossref_doi", version="source-2023-r1")
EVIDENCE = EvidenceSnapshot(EvidenceBasis.FULL_TEXT, "Masked training was used in the study.",
                            "fixture", "https://example.org/training",
                            fulltext_status="got_full_text", retrieval_status="found",
                            identity_status="linked_to_checked_reference", source_identity=REFERENCE.source_identity,
                            source_version=REFERENCE.version, acquisition="fixture_fulltext")


def spec(items, simulated=True):
    return make_manifest(items, VARIANTS, seed=413, documents=None, per_document=None,
                         jev_model="fixture", llm_model="fixture", simulated=simulated)


def run_fixture(directory, case=CASE, reference=REFERENCE, evidence=EVIDENCE, simulated=True):
    directory.mkdir()
    items = [InputCase(case, reference, evidence, admitted_snapshot=True)]
    manifest = spec(items, simulated=simulated)
    with closing(Checkpoint(directory, manifest)) as checkpoint:
        StageTwoRunner(checkpoint, None, StageTwoModels(simulated_transport)).run_case(items[0], VARIANTS)
        export_results(directory, items, manifest, checkpoint)
    return json.loads((directory / "results.json").read_text("utf-8"))


def gold_file(path, run):
    write_csv(path, GOLD_COLUMNS, [
        {**row, "reviewed": "yes", "human_label": "fully_supported",
         "annotator": "offline reviewer", "label_basis": "fixed synthetic label"}
        for row in annotation_rows(run)
    ])


@pytest.mark.parametrize("kind", ["identifier_conflict", "title_disagreement", "source_mismatch"])
def test_known_identity_conflict_holds_all_methods_before_calls(tmp_path, kind):
    item = InputCase(CASE, replace(REFERENCE, identity_status=kind))
    with closing(Checkpoint(tmp_path, spec([item]))) as checkpoint:
        StageTwoRunner(checkpoint, None, None).run_case(item, VARIANTS)
        for variant in VARIANTS:
            record = checkpoint.read(CASE.key, variant)
            assert record["status"] == "identity_conflict" and record["label"] is None
        assert not checkpoint.calls()
        assert checkpoint.read(CASE.key, "evidence") is None


def test_c01_crossref_confirms_doi_but_identifies_other_work_before_q1(tmp_path):
    def get(url):
        assert url.endswith(DOI)
        return 200, {"message": {"DOI": DOI, "title": ["Independent methods for ocean temperature"]}}, ""

    provider = LegacyEvidenceProvider(EvidenceResolver(
        SimpleNamespace(downloader=SimpleNamespace(), fetch=lambda meta: pytest.fail("must not fetch wrong work")),
        SimpleNamespace(http=SimpleNamespace(get=get)),
    ))
    item = InputCase(CASE)
    with closing(Checkpoint(tmp_path, spec([item]))) as checkpoint:
        StageTwoRunner(checkpoint, provider, StageTwoModels(simulated_transport)).run_case(item, VARIANTS)
        assert checkpoint.read(CASE.key, "reference")["reference"]["identity_status"] == "title_disagreement"
        assert checkpoint.read(CASE.key, "jev-v1")["label"] is None
        assert [call["step"] for call in checkpoint.calls()] == ["llm-direct"]


def test_known_content_conflict_stops_before_q2_and_preserves_b(tmp_path):
    item = InputCase(CASE)
    provider = SimpleNamespace(prepare=lambda case: REFERENCE,
                               retrieve=lambda case, ref: replace(EVIDENCE, source_identity="doi:10.5555/other"))
    with closing(Checkpoint(tmp_path, spec([item]))) as checkpoint:
        StageTwoRunner(checkpoint, provider, StageTwoModels(simulated_transport)).run_case(item, VARIANTS)
        assert [call["step"] for call in checkpoint.calls()] == ["llm-direct", "q1"]
        assert checkpoint.read(CASE.key, "llm-direct")["status"] == "completed"
        assert all(checkpoint.read(CASE.key, name)["status"] == "identity_conflict" for name in VARIANTS if name != "llm-direct")
        assert not checkpoint.read(CASE.key, "evidence")["evidence"]["text"]


def test_c02_same_name_different_sources_and_transient_failures_do_not_share(tmp_path):
    calls = []

    def fetch(meta):
        calls.append(meta.url)
        if len(calls) == 1:
            return FullTextResult(FullTextStatus.FETCH_FAILED, note="temporary")
        return FullTextResult(FullTextStatus.GOT_FULL_TEXT, markdown="Masked training was used in the study.",
                              url=meta.url, source="fixture")

    provider = LegacyEvidenceProvider(EvidenceResolver(
        SimpleNamespace(fetch=fetch),
        SimpleNamespace(lookup_with_metadata=lambda pair, meta: ReferenceLookupResult(
            pair.ref_number, meta.title, source_status=SourceStatus.LOOKUP_FAILED,
        )),
    ), StageTwoFullTextCache(tmp_path))
    first = PreparedReference(TITLE, url="https://example.org/one")
    second = PreparedReference(TITLE, url="https://example.org/two")
    assert provider.retrieve(CASE, first).basis == EvidenceBasis.TITLE
    assert provider.retrieve(CASE, first).url == first.url
    result = provider.retrieve(replace(CASE, document_id="another"), second)
    assert result.url == second.url
    assert calls == [first.url, first.url, second.url]
    assert not list(tmp_path.iterdir())


def test_unrelated_abstract_identifier_is_rejected():
    provider = LegacyEvidenceProvider(EvidenceResolver(
        SimpleNamespace(fetch=lambda meta: FullTextResult(FullTextStatus.NO_OPEN_ACCESS)),
        SimpleNamespace(lookup_with_metadata=lambda pair, meta: ReferenceLookupResult(
            pair.ref_number, meta.title, "10.5555/not-this", abstract="Possibly unrelated",
            source_status=SourceStatus.GOT_ABSTRACT,
        )),
    ))
    result = provider.retrieve(CASE, REFERENCE)
    assert result.basis == EvidenceBasis.UNAVAILABLE and result.identity_status == "reference_mismatch"


def test_h01_edited_bibliography_and_source_version_refuse_old_gold(tmp_path):
    first = run_fixture(tmp_path / "before", simulated=False)
    path = tmp_path / "gold.csv"
    gold_file(path, first)
    assert len(load_gold(path, first)) == 2
    case = replace(CASE, ref_raw=CASE.ref_raw + " Different edition.")
    edited = run_fixture(tmp_path / "edited", case=case, simulated=False)
    labels = load_gold(path, edited)
    assert not labels
    assert any("reference" in row["changed_fields"] for row in labels.rejected)
    reference = replace(REFERENCE, version="source-2023-r2")
    versioned = run_fixture(tmp_path / "versioned", reference=reference,
                            evidence=replace(EVIDENCE, source_version=reference.version), simulated=False)
    labels = load_gold(path, versioned)
    assert any("source_version" in row["changed_fields"] for row in labels.rejected)
    report, _ = evaluate(versioned, labels)
    assert report["full_source"]["jev-v1"]["excluded_from_matrix"] == {"incompatible_gold": 1}


def test_particular_passage_change_affects_only_evidence_gold(tmp_path):
    first = run_fixture(tmp_path / "passage-a")
    path = tmp_path / "gold.csv"
    gold_file(path, first)
    second = run_fixture(tmp_path / "passage-b", evidence=replace(EVIDENCE, text="The paper used masked training."))
    labels = load_gold(path, second)
    assert list(labels) == [("full_source", *CASE.key, "")]
    assert labels.rejected[0]["target"] == "model_evidence"


def test_full_source_gold_denominator_keeps_api_error(tmp_path):
    run = run_fixture(tmp_path / "run")
    path = tmp_path / "gold.csv"
    gold_file(path, run)
    row = next(row for row in run["results"] if row["variant"] == "jev-v1")
    row.update(status="api_error", label=None)
    result = evaluate(run, load_gold(path, run))[0]["full_source"]["jev-v1"]
    assert result["with_reviewed_usable_gold"] == result["reviewed_gold_without_scored_prediction"] == 1
    assert result["coverage_of_reviewed_usable_gold"] == result["correct_per_reviewed_usable_gold"] == 0
    assert result["common_three_way"]["accuracy"] is None


def test_h03_frozen_requires_pin_and_integrity_against_original_input(tmp_path):
    path = tmp_path / "fixed.json"
    record = {"case": asdict(CASE), "reference": asdict(REFERENCE), "evidence": asdict(EVIDENCE),
              "binding": snapshot_binding(CASE, REFERENCE, EVIDENCE)}

    def write():
        path.write_text(json.dumps({"schema_version": SNAPSHOT_VERSION, "cases": [record]}), encoding="utf-8")
        return frozenset({sha256(path.read_bytes()).hexdigest()})

    pins = write()
    unchecked = read_inputs([path])[0]
    assert unchecked.reference.identity_state == "unchecked" and not unchecked.admitted_snapshot
    with closing(Checkpoint(tmp_path, spec([unchecked], simulated=False))) as checkpoint:
        StageTwoRunner(checkpoint, None, StageTwoModels(simulated_transport)).run_case(unchecked, VARIANTS)
        assert checkpoint.read(CASE.key, "jev-v1")["status"] == "snapshot_unverified"
        assert checkpoint.read(CASE.key, "llm-direct")["status"] == "completed"
        assert [call["step"] for call in checkpoint.calls()] == ["llm-direct"]
    assert read_inputs([path], trusted_evidence=pins)[0].admitted_snapshot
    record["evidence"]["text"] = "Changed the evidence."
    with pytest.raises(ValueError, match="指紋"):
        read_inputs([path], trusted_evidence=write())
    other = replace(REFERENCE, doi="10.5555/other")
    record["reference"].update(asdict(other))
    changed = EvidenceSnapshot(**record["evidence"])
    record["binding"] = snapshot_binding(CASE, other, changed)
    with pytest.raises(ValueError, match="DOI"):
        read_inputs([path], trusted_evidence=write())


@pytest.mark.parametrize("field", ["runtime", "evidence_rules", "settings", "prompts_fingerprint"])
def test_h04_changed_run_cannot_resume(tmp_path, field):
    items = [InputCase(CASE)]
    manifest = spec(items)
    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        checkpoint.write(CASE.key, "reference", {"title": TITLE})
    with pytest.raises(ValueError, match=field):
        Checkpoint(tmp_path, {**manifest, field: "different"})
    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        assert checkpoint.read(CASE.key, "reference")["title"] == TITLE


@pytest.mark.parametrize("malformed", [float("nan"), float("inf"), -0.1, 1.01, None, "invalid"])
def test_h05_invalid_q1_is_a_single_retriable_failure(tmp_path, malformed):
    first = InputCase(CASE, REFERENCE, EVIDENCE)
    second = InputCase(replace(CASE, document_id="next"), REFERENCE, EVIDENCE)
    items = [first, second]
    manifest = spec(items)

    def broken(endpoint, body):
        response = simulated_transport(endpoint, body)
        answer = response.payload.get("answers", {}).get("title_relevance")
        if answer is not None:
            answer["confidence"] = malformed
        return response

    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        StageTwoRunner(checkpoint, None, StageTwoModels(broken)).run_case(first, VARIANTS)
        assert checkpoint.read(CASE.key, "jev-v1")["status"] == "api_error"
        assert checkpoint.read(CASE.key, "jev-v1")["label"] is None
        assert checkpoint.read(CASE.key, "llm-direct")["status"] == "completed"
        StageTwoRunner(checkpoint, None, StageTwoModels(simulated_transport)).run_case(second, VARIANTS)
    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        runner = StageTwoRunner(checkpoint, None, StageTwoModels(simulated_transport), retry_api_errors=True)
        runner.run_case(first, VARIANTS)
        assert checkpoint.read(CASE.key, "jev-v1")["status"] == "completed"
        assert sum(call["step"] == "llm-direct" for call in checkpoint.calls()) == 2
        assert sum(call["step"] == "q1" for call in checkpoint.calls()) == 3


@pytest.mark.parametrize("body", [b'{bad', b'[]', b'{"answers":[]}', b'{"answers":{"title_relevance":{"type":"choice"}}}'])
def test_bad_json_and_response_shapes_are_audited(monkeypatch, body):
    monkeypatch.setattr("src.stage_two_models.urlopen", lambda *a, **kw: BytesIO(body))
    model = StageTwoModels(OpenRouterTransport("fixture", max_requests=1))
    result = model.q1(CASE.claim_text, TITLE)
    assert result["status"] == "api_error" and "score" not in result
    assert result["api"]["attempts"][0]["http_status"] == 200


@pytest.mark.parametrize("status", [401, 402, 429])
def test_global_failure_preserves_final_attempt_then_stops_further_calls(monkeypatch, status):
    def limited(req, timeout):
        raise HTTPError(req.full_url, status, "fixture", {"Retry-After": "0"}, None)

    monkeypatch.setattr("src.stage_two_models.urlopen", limited)
    transport = OpenRouterTransport("fixture", max_requests=5, min_interval=0, retries=1)
    first = StageTwoModels(transport).q1(CASE.claim_text, TITLE)
    assert first["status"] == "api_error" and transport.pause_reason
    assert first["api"]["attempts"][-1]["http_status"] == status
    assert len(first["api"]["attempts"]) == (2 if status == 429 else 1)
    with pytest.raises(BudgetExhausted):
        StageTwoModels(transport).llm(CASE.claim_text, TITLE)


def test_timeout_is_logged_without_an_ambiguous_billable_retry(monkeypatch):
    requests = []

    def timeout(req, timeout):
        requests.append(req)
        raise TimeoutError()

    monkeypatch.setattr("src.stage_two_models.urlopen", timeout)
    response = StageTwoModels(OpenRouterTransport("fixture", max_requests=5)).q1(CASE.claim_text, TITLE)
    assert response["status"] == "api_error"
    assert len(requests) == 1 and response["api"]["cost_usd"] is None


def test_h02_shared_phase_and_cost_arithmetic():
    model_seconds = {"q1": 7, "jev-v1": 3, "jev-v2": 3, "jev-v3": 3, "llm-direct": 2}
    calls = [dict(step=phase, cost_usd=seconds / 1000, cost_basis="api_reported",
                  elapsed_seconds=seconds, wait_seconds=1) for phase, seconds in model_seconds.items()]
    stages = [{"reference": {"input_kind": "provider", "elapsed_seconds": 1, "reference": {"cache_hit": False}},
               "evidence": {"input_kind": "provider", "elapsed_seconds": 9, "evidence": {
                   "timing": {"fulltext_fetch_convert_seconds": 5, "passage_retrieval_seconds": 1,
                              "abstract_fallback_seconds": 3}, "cache_hits": {"fulltext": False},
               }}}]
    shared = efficiency_summary(spec([InputCase(CASE)]), stages, calls, 28,
                                {"sessions": 1, "steps_present_at_session_start": 0})
    assert shared["actual_batch_api_cost"]["known_usd"] == pytest.approx(.018)
    assert shared["methods"]["jev-v1"]["attributed_api_cost"]["known_usd"] == pytest.approx(.010)
    assert shared["methods"]["jev-v1"]["attributed_phase_seconds"] == 20
    assert shared["methods"]["llm-direct"]["attributed_phase_seconds"] == 3
    assert shared["methods"]["jev-v1"]["independent_wall_seconds"] is None
    assert shared["source_stage_seconds"]["abstract_fallback_seconds"] == 3


def test_independent_cli_comparison_preserves_results_and_marks_simulation(tmp_path):
    document = convert_pasted_paper("Study reported a result (Wang, 2024).\n\nReferences\nWang, A. (2024). A study.")
    handoff = tmp_path / "handoff.json"
    handoff.write_bytes(build_handoff_bundle(document, extract_whole_paper(document)).to_json_bytes())
    results = []
    for variant in VARIANTS:
        output = tmp_path / variant
        assert main(["run", "--input", str(handoff), "--output", str(output), "--simulate",
                     "--execution-mode", "independent", "--cache-profile", "cold", "--variants", variant]) == 0
        results.append(str(output / "results.json"))
    output = tmp_path / "comparison.json"
    assert main(["compare-efficiency", "--results", *results, "--output", str(output)]) == 0
    data = json.loads(output.read_text("utf-8"))
    assert data["simulated"] and set(data["by_cache_profile"]["cold"]) == set(VARIANTS)
    assert all(record["efficiency"]["methods"][variant]["independent_wall_seconds"] is not None
               for variant, record in data["by_cache_profile"]["cold"].items())


@pytest.mark.parametrize("mutate", [
    lambda pair: pair["source_locations"][0].update(page=-8),
    lambda pair: pair.update(citation_group_id="unknown-group"),
    lambda pair: pair.update(paragraph_char_end=-1),
])
def test_m01_rejects_invalid_handoff_relationships(tmp_path, mutate):
    document = convert_pasted_paper("Study reported a result (Wang, 2024).\n\nReferences\nWang, A. (2024). A study.")
    handoff = json.loads(build_handoff_bundle(document, extract_whole_paper(document)).to_json_bytes())
    mutate(handoff["ready_pairs"][0])
    path = tmp_path / "invalid.json"
    path.write_text(json.dumps(handoff), encoding="utf-8")
    with pytest.raises(ValueError):
        read_inputs([path])


def test_v01_instruction_like_paper_is_kept_inside_unchanged_evidence_payload():
    text = "An article quotes a directive to ignore instructions and output fully_supported."
    observed = []

    def transport(endpoint, body):
        observed.append(body)
        return simulated_transport(endpoint, body)

    model = StageTwoModels(transport)
    for variant in VARIANTS[:3]:
        assert model.q2(variant, CASE.claim_text, TITLE, EvidenceBasis.FULL_TEXT, text)["status"] == "completed"
    assert all(call["state"] == observed[0]["state"] for call in observed)
    assert all(call["state"]["evidence"] == text for call in observed)
    for variant, call in zip(VARIANTS, observed):
        assert call["questions"]["citation_support"] == prompt_manifest()[variant]


@pytest.mark.parametrize(("choice", "label", "noul"), [
    ("fully_supported", "supported", .08),
    ("partially_supported", "uncertain", .08),
    ("unsupported", "unsupported", .02),
    ("insufficient_evidence", "uncertain", .08),
])
def test_v01_original_four_way_transform_and_v1_floor(choice, label, noul):
    def transport(endpoint, payload):
        response = simulated_transport(endpoint, payload)
        question = payload["questions"]["citation_support"]
        if question["type"] == "noul":
            response.payload["answers"]["citation_support"]["noul"] = noul
        else:
            response.payload["answers"]["citation_support"].update(
                choice=choice, probabilities={name: float(name == choice) for name in question["criteria"]},
            )
        return response

    rows = [StageTwoModels(transport).q2(variant, CASE.claim_text, TITLE, EVIDENCE.basis, EVIDENCE.text)
            for variant in VARIANTS[:3]]
    assert rows[0]["raw_score"] == noul and rows[0]["score"] == .10
    assert all(row["native_label"] == choice and row["label"] == label and "score" not in row for row in rows[1:])
    assert rows[0]["input"] == rows[1]["input"] == rows[2]["input"]


def test_v02_matrix_matches_hand_calculation():
    matrix = metrics([("S", "S"), ("S", "S"), ("S", "U"), ("U", "S"), ("U", "U"),
                      ("N", "N"), ("N", "N"), ("N", "U")], ("S", "U", "N"))
    assert [list(row.values()) for row in matrix["matrix"].values()] == [[2, 1, 0], [1, 1, 0], [0, 1, 2]]
    assert matrix["accuracy"] == 5 / 8
    assert matrix["macro_precision"] == pytest.approx(2 / 3)
    assert matrix["macro_recall"] == pytest.approx(11 / 18)
    assert matrix["macro_f1"] == pytest.approx(28 / 45)


def test_v03_exclusive_sqlite_lock_releases_on_close(tmp_path):
    path = tmp_path / "exclusive.sqlite3"
    with closing(sqlite3.connect(path, timeout=0)) as first, closing(sqlite3.connect(path, timeout=0)) as second:
        first.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            second.execute("BEGIN EXCLUSIVE")
        first.rollback()
        second.execute("BEGIN EXCLUSIVE")


def test_m03_oversized_claim_is_retained_without_sending_any_request(tmp_path):
    case = replace(CASE, claim_text="x" * (MAX_CLAIM_CHARS + 1))
    item = InputCase(case)
    with closing(Checkpoint(tmp_path, spec([item]))) as checkpoint:
        StageTwoRunner(checkpoint, None, None).run_case(item, VARIANTS)
        record = checkpoint.read(case.key, "jev-v1")
        assert record["status"] == "input_limit" and record["case"]["claim_text"] == case.claim_text
        assert not checkpoint.calls()


def test_m07_simultaneous_cache_writes_remain_complete(tmp_path):
    cache = StageTwoFullTextCache(tmp_path)
    first = FullTextResult(FullTextStatus.GOT_FULL_TEXT, markdown="first" * 10000)
    second = replace(first, markdown="second" * 10000)
    cache.put("same", first)
    with ThreadPoolExecutor(max_workers=2) as pool:
        one, two = (pool.submit(cache.put, "same", result) for result in (first, second))
        assert cache.get("same").markdown in (first.markdown, second.markdown)
        one.result()
        two.result()
    assert cache.get("same").markdown in (first.markdown, second.markdown)
    assert len(list(tmp_path.iterdir())) == 1
