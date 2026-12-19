"""Final acceptance regressions using offline inputs, not model evaluation."""
from contextlib import closing
from dataclasses import replace
import csv
import json
from types import SimpleNamespace

import pytest

from scripts.stage_two import simulated_transport
from src.fulltext_sources import FullTextResult, FullTextStatus
from src.schemas import EvidenceBasis
from src.source_evidence import EvidenceResolver
from src.stage_two_evaluation import evaluate
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, InputCase, PreparedReference
from src.stage_two_models import StageTwoModels, VARIANTS
from src.stage_two_run import Checkpoint, StageTwoRunner, export_results, make_manifest


CLAIM = "The study used masked training [1]."
TITLE = "An assessment of masked training"
CASE = CitationCase("doc-1", "pair-1", "ref_n_1", "claim-1", "claim-1", CLAIM, "[1]",
                    f'A. Writer, "{TITLE}," 2023, arXiv:2301.12345v1.')
REF = PreparedReference(TITLE, identity_status="arxiv_id", arxiv_id="2301.12345v1", version="2301.12345v1")
TEXT = "The study used masked training in all its experiments."


def test_resume_preserves_b_if_jev_later_finds_evidence_conflict(tmp_path):
    inputs = [InputCase(CASE)]
    manifest = make_manifest(inputs, VARIANTS, seed=1, documents=None, per_document=None,
                             jev_model="fixture", llm_model="fixture", simulated=True)
    provider = SimpleNamespace(prepare=lambda case: REF, retrieve=lambda case, ref: EvidenceSnapshot(
        EvidenceBasis.UNAVAILABLE, identity_status="source_mismatch", note="Retrieved a different version",
    ))
    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        StageTwoRunner(checkpoint, provider, StageTwoModels(simulated_transport)).run_case(inputs[0], ("llm-direct",))
        original = checkpoint.read(CASE.key, "llm-direct")["model_result"]
    with closing(Checkpoint(tmp_path, manifest)) as checkpoint:
        runner = StageTwoRunner(checkpoint, provider, StageTwoModels(simulated_transport))
        runner.run_case(inputs[0], VARIANTS)
        runner.run_case(inputs[0], VARIANTS)
        record = checkpoint.read(CASE.key, "llm-direct")
        assert record["status"] == "completed" and record["label"] == "uncertain"
        assert record["model_result"] == original
        assert checkpoint.read(CASE.key, "jev-v1")["status"] == "identity_conflict"
        assert [call["step"] for call in checkpoint.calls()] == ["llm-direct", "q1"]
        export_results(tmp_path, inputs, manifest, checkpoint)
    run = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    gold = {("full_source", *CASE.key, ""): {"reviewed": True, "human_label": "supported"}}
    metrics, _ = evaluate(run, gold)
    assert metrics["full_source"]["llm-direct"]["common_three_way"]["evaluated"] == 1
    with (tmp_path / "results.csv").open(encoding="utf-8-sig", newline="") as handle:
        rows = {row["variant"]: row for row in csv.DictReader(handle)}
    assert rows["llm-direct"]["status"] == "completed"
    assert rows["llm-direct"]["label"] == "uncertain"
    assert rows["llm-direct"]["score"] == "" and rows["llm-direct"]["native_label"] == "U"


def _provider(full):
    return LegacyEvidenceProvider(EvidenceResolver(
        SimpleNamespace(fetch=lambda metadata: full),
        SimpleNamespace(lookup_with_metadata=lambda *args, **kw: pytest.fail("Unexpected abstract lookup")),
    ))


def test_same_arxiv_work_wrong_version_is_not_used_as_evidence():
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, TEXT, "arxiv_html", "https://arxiv.org/html/2301.12345v2")
    result = _provider(full).retrieve(CASE, REF)
    assert result.basis == EvidenceBasis.UNAVAILABLE and result.identity_status == "source_mismatch"
    assert result.text == ""


def test_unversioned_locator_for_explicit_arxiv_is_unchecked():
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, TEXT, "arxiv_html", "https://arxiv.org/html/2301.12345")
    result = _provider(full).retrieve(CASE, REF)
    assert result.basis == EvidenceBasis.FULL_TEXT
    assert result.identity_status == "source_version_unverified"


def test_arxiv_without_version_in_bibliography_accepts_versioned_locator():
    case = replace(CASE, ref_raw=CASE.ref_raw.replace("12345v1", "12345"))
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, TEXT, "arxiv_html", "https://arxiv.org/html/2301.12345v2")
    result = _provider(full).retrieve(case, REF)
    assert result.basis == EvidenceBasis.FULL_TEXT
    assert result.identity_status not in {"source_mismatch", "source_version_unverified"}


@pytest.mark.parametrize(("final_version", "status"), [
    ("v1", "linked_to_checked_reference"), ("v2", "source_mismatch"), ("", "source_version_unverified"),
])
def test_explicit_arxiv_uses_actual_destination_not_requested_url(final_version, status):
    full = FullTextResult(FullTextStatus.GOT_FULL_TEXT, TEXT, "arxiv_html",
                          "https://arxiv.org/html/2301.12345v1",
                          resolved_url=f"https://arxiv.org/html/2301.12345{final_version}")
    assert _provider(full).retrieve(CASE, REF).identity_status == status
