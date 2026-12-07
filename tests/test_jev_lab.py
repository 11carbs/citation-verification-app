import csv
from dataclasses import replace
from io import StringIO
import json

import pytest
from streamlit.testing.v1 import AppTest

from jev_lab.comparison import with_comparison
from jev_lab.config import Group, defaults
from jev_lab.exports import group_csv, group_json, json_bytes
from jev_lab.offline import DemoProvider, demo_transport
from jev_lab.runner import Lab, formal_provider
from src.schemas import EvidenceBasis
from src.stage_two_inputs import EvidenceSnapshot, _from_batch
from src.stage_two_models import ApiResponse, BudgetExhausted, prompt_manifest
from test_stage_two_claim_scope import multi_bundle
from test_stage_two_web import bundle_for, paper_bytes


class ObservedProvider(DemoProvider):
    prepared = 0
    retrieved = 0

    def prepare(self, case):
        self.prepared += 1
        return super().prepare(case)

    def retrieve(self, case, reference):
        self.retrieved += 1
        return super().retrieve(case, reference)


def test_groups_share_preparation_and_reclassify_without_requests(tmp_path):
    bundle = multi_bundle()
    lab = Lab(tmp_path, bundle, simulated=True)
    provider = ObservedProvider()
    baseline = defaults()[0]
    n = Group("n", "Noul", "Example Noul", fields=("claim", "evidence"))
    a = Group("binary", "Two", "Binary", "choice", fields=("claim", "verified_source_title"),
              criteria={"yes": "Supports", "no": "Contradicts"})
    b = replace(a, id="ternary", name="Three", criteria={**a.criteria, "unsure": "Uncertain"})
    sent = []

    def transport(endpoint, body):
        sent.append(body)
        return demo_transport(endpoint, body)

    report = lab.run([baseline, n, a, b], 2, transport, provider)
    assert provider.prepared == provider.retrieved == 2
    assert len(sent) == 10
    assert report["summary"]["api"]["simulated_calls"] == 10
    assert len(report["results"]) == 4 * 4
    assert sum(row["status"] == "outside_limit" for row in report["results"]) == 8
    assert set(snapshot["case"]["claim_text"] for snapshot in report["snapshots"]) == {
        item.case.claim_text for item in _from_batch(bundle)
    }
    for pair in report["selected_pair_keys"]:
        result = [row for row in report["results"] if row["pair_id"] == pair[1]]
        assert len({row["evidence_id"] for row in result}) == 1
        assert all(row["q1_choice"] == "related" for row in result)
        assert result[0]["model_result"]["request_body"]["questions"]["citation_support"] == prompt_manifest()["jev-v1"]
        assert result[1]["model_result"]["input"]["evidence"] == result[0]["model_result"]["input"]["evidence"]
        assert set(result[2]["model_result"]["input"]) == {"claim", "verified_source_title"}
        assert set(result[3]["model_result"]["probabilities"]) == {"yes", "no", "unsure"}
        assert result[3]["model_result"]["confidence"] == .8
    changed = lab.report([replace(n, upper=.50), replace(a, confidence_min=.85)], 2)
    selected = [row for row in changed["results"] if row["status"] == "completed"]
    assert {row["label"] for row in selected} == {"supported", None}
    assert len(sent) == 10
    assert json.loads(json_bytes(changed))["settings"][0]["upper"] == .50
    parsed = list(csv.DictReader(StringIO(group_csv(changed, "n").decode("utf-8-sig"))))
    assert len(parsed) == 4 and parsed[0]["raw_score"] == "0.55" and parsed[-1]["reason"]
    lab.run([replace(n, upper=.50), replace(a, confidence_min=.85)], 2, transport, provider)
    assert len(sent) == 10 and provider.retrieved == 2
    lab.run([replace(n, prompt="Changed")], 2, transport, provider)
    assert len(sent) == 12 and provider.prepared == provider.retrieved == 2


def test_budget_pause_and_resume_keeps_q1_and_prepared_evidence(tmp_path):
    lab = Lab(tmp_path, bundle_for("pdf"), simulated=True)
    provider = ObservedProvider()
    calls = []

    def budget(endpoint, body):
        if calls:
            raise BudgetExhausted("limit")
        calls.append(body)
        return demo_transport(endpoint, body)

    report = lab.run(defaults()[:1], 2, budget, provider)
    assert report["summary"]["paused_reason"] == "limit"
    assert report["results"][0]["status"] == "pending_q2"
    resumed = lab.run(defaults()[:1], 2, demo_transport, provider)
    assert resumed["results"][0]["status"] == "completed"
    assert resumed["summary"]["api"]["model_calls"] == 2
    assert provider.retrieved == 1
    assert formal_provider({}, tmp_path / "cache")


@pytest.mark.parametrize("http_status, expected_requests", [(429, 1), (None, 0)])
def test_retry_definitive_rejection_but_not_unknown_requests(tmp_path, http_status, expected_requests):
    lab = Lab(tmp_path, bundle_for("pdf"), simulated=True)
    groups = defaults()[:1]

    def failed(endpoint, body):
        response = demo_transport(endpoint, body)
        if "title_relevance" in body["questions"]:
            return response
        return ApiResponse({}, {**response.audit, "attempts": [{"http_status": http_status}]}, "test failure")

    initial = lab.run(groups, 1, failed, DemoProvider())
    assert initial["results"][0]["status"] == ("api_error" if http_status else "request_unknown")
    calls = []

    def capture(endpoint, body):
        calls.append(body)
        return demo_transport(endpoint, body)

    report = lab.run(groups, 1, capture, DemoProvider())
    assert len(calls) == expected_requests
    assert report["results"][0]["status"] == ("completed" if http_status else "request_unknown")


@pytest.mark.parametrize("evidence, expected", [
    (EvidenceSnapshot(EvidenceBasis.TITLE, "Title"), "title_only"),
    (EvidenceSnapshot(EvidenceBasis.ABSTRACT, "Unlinked", identity_status="source_unchecked"), "identity_unverified"),
    (EvidenceSnapshot(EvidenceBasis.ABSTRACT, "Mismatch", source_identity="wrong"), "identity_conflict"),
])
def test_ineligible_evidence_exports_reason_without_q2(tmp_path, evidence, expected):
    class Provider(DemoProvider):
        def retrieve(self, case, reference):
            return evidence

    def only_q1(endpoint, body):
        assert set(body["questions"]) == {"title_relevance"}
        return demo_transport(endpoint, body)

    lab = Lab(tmp_path, bundle_for("pdf"), simulated=True)
    report = lab.run(defaults()[:1], 1, only_q1, Provider())
    row, = report["results"]
    assert row["status"] == expected and row["reason"] and row["model_result"] is None


def test_experiment_page_pdf_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("JEV_LAB_OUTPUT_DIR", str(tmp_path))
    app = AppTest.from_string("from jev_lab.ui import render; render()").run()
    assert not app.exception
    next(e for e in app.text_input if e.label == "組別名稱").set_value("測試組")
    next(e for e in app.text_area if e.label == "Q2 Prompt").set_value("Test Q2 instructions")
    next(e for e in app.button if e.label == "儲存設定").click().run()
    assert not app.exception
    catalog, = tmp_path.glob("*/groups.json")
    custom = next(g["id"] for g in json.loads(catalog.read_text(encoding="utf-8")) if g["name"] == "測試組")
    app.multiselect(key="lab_selected").set_value(["jev-v1", custom]).run()
    app.file_uploader[0].set_value(("paper.pdf", paper_bytes("pdf"), "application/pdf")).run()
    assert not app.exception and not app.error
    next(e for e in app.button if e.label == "執行／續跑實驗").click().run()
    assert not app.exception
    report, = tmp_path.glob("*/*/results-*.json")
    outcome = json.loads(report.read_text(encoding="utf-8"))
    assert [row["label"] for row in outcome["results"]] == ["uncertain", "uncertain"]
    assert outcome["summary"]["api"]["model_calls"] == 3
    assert len(app.get("download_button")) == 5


def test_locard_presets_and_binary_reporting(tmp_path):
    groups = defaults()
    assert len(groups) == 9
    assert [g.kind for g in groups] == ["noul", "noul", "choice", "noul", "choice",
                                         "noul", "choice", "choice", "choice"]
    assert [len(g.fields) for g in groups] == [4, 4, 4, 2, 2, 2, 2, 2, 2]
    assert all((g.lower, g.upper, g.confidence_min) == (.4, .7, 0) for g in groups)
    assert list(groups[7].criteria) == ["correct", "suspected_error"]
    assert list(groups[8].criteria) == ["acceptable", "major_error"]
    lab = Lab(tmp_path, multi_bundle(), simulated=True)
    report = with_comparison(lab.run(groups, 1, demo_transport, DemoProvider()))
    first = {row["group_id"]: row for row in report["results"] if row["status"] == "completed"}
    assert first["jev-v1"]["label"] == "uncertain"
    assert first["jev-v1"]["three_class"] == "minor_error"
    assert first["jev-v1"]["strict_binary"] == "suspected_error"
    assert first["jev-v1"]["lenient_binary"] == "acceptable"
    assert first["preset-v8"]["three_class"] is None and first["preset-v8"]["lenient_binary"] is None
    assert first["preset-v9"]["three_class"] is None and first["preset-v9"]["strict_binary"] is None
    metrics = json.loads(group_json(report, "preset-v8"))["comparison"]["groups"][0]["metrics"]
    assert len(metrics) == 1 and metrics[0]["metric"] == "strict_binary"
    assert (metrics[0]["judged"], metrics[0]["not_judged"]) == (1, 3)
    parsed = list(csv.DictReader(StringIO(group_csv(report, "preset-v8").decode("utf-8-sig"))))
    assert len(parsed) == 4 and parsed[0]["strict_binary"] == "correct"
