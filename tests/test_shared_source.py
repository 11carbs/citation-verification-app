import json
from dataclasses import replace

import pytest

from scripts.stage_two import simulated_transport
from scripts.tfu_experiment import prompt
from src.complete_source import COMPLETE_SOURCE, SOURCE_LIMIT
from src.schemas import EvidenceBasis as Basis
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, InputCase, PreparedReference
from src.stage_two_models import WEB_JEV, WEB_GPT, StageTwoModels, ApiResponse, BudgetExhausted
from src.stage_two_run import Checkpoint, StageTwoRunner

PAIR = (WEB_JEV, WEB_GPT)
CASE = CitationCase("doc", "pair", "ref_n_2", "c", "c", "Short [2].", "[2]", "Author. Report.")
REF = PreparedReference("Report", identity_status="verified")
FULL = EvidenceSnapshot(Basis.FULL_TEXT, "Body " * 6000 + "end", identity_status="linked_to_checked_reference",
                        source_identity=REF.source_identity)
ABS = replace(FULL, basis=Basis.ABSTRACT, text="All abstract.")
ITEM = InputCase(CASE, REF, FULL, True, "Original sentence [2].")


class Sources(LegacyEvidenceProvider):
    def __init__(self):
        self.backup = ABS

    def retrieve(self, case, reference, *, prefer_abstract):
        assert prefer_abstract
        return self.backup


@pytest.fixture
def session(tmp_path):
    cp = Checkpoint(tmp_path, {"variants": list(PAIR), "settings": {"source_input": COMPLETE_SOURCE}})
    cp.write(CASE.key, "q1", {"status": "completed", "choice": "unrelated"})
    sent = []
    failures = {}

    def wire(url, body):
        if "state" in body:
            assert body["questions"]["citation_support"] == prompt("A", "v3")
            variant, state = WEB_JEV, body["state"]
        else:
            assert body["messages"][0]["content"] == prompt("C", "v3")
            variant, state = WEB_GPT, json.loads(body["messages"][1]["content"])
        assert state["claim"] == ITEM.original_claim and state["reference_number"] == 2
        assert state["verified_source_title"] == REF.title
        sent.append((variant, state))
        error = failures.get((variant, state["evidence_type"]))
        if error == "pause":
            raise BudgetExhausted("pause")
        if error:
            return ApiResponse({}, {}, error)
        return simulated_transport(url, body)

    provider = Sources()
    runner = StageTwoRunner(cp, provider, StageTwoModels(wire))

    def run(item=ITEM):
        runner.run_case(item, PAIR)
        return [cp.read(CASE.key, v) for v in PAIR]

    yield run, sent, failures, provider
    cp.close()


@pytest.mark.parametrize("reject", [None, WEB_JEV, WEB_GPT])
def test_shared_input_and_common_fallback(session, reject):
    run, sent, failures, provider = session
    if reject:
        failures[reject, Basis.FULL_TEXT] = SOURCE_LIMIT
    a, b = run()
    assert a["status"] == b["status"] == "completed"
    assert sent[-2][1] == sent[-1][1]
    assert sent[-1][1]["evidence"] == (ABS.text if reject else FULL.text)
    for k in ("source_sha256", "input_sha256"):
        assert a["model_result"][k] == b["model_result"][k]
    n = len(sent)
    run()
    assert len(sent) == n


@pytest.mark.parametrize("basis", [EvidenceSnapshot(Basis.UNAVAILABLE), replace(FULL, source_identity="wrong")])
def test_unavailable_or_conflict(session, basis):
    run, sent, _, _ = session
    assert all(r["status"] != "completed" for r in run(replace(ITEM, evidence=basis)))
    assert not sent


def test_limit_without_verified_backup(session):
    run, sent, failures, provider = session
    failures[WEB_JEV, Basis.FULL_TEXT] = SOURCE_LIMIT
    provider.backup = replace(ABS, source_identity="wrong")
    assert all(r["status"] == "source_input_limit" for r in run())
    assert len(sent) == 1


@pytest.mark.parametrize("variant", PAIR)
def test_isolated_failure(session, variant):
    run, _, failures, _ = session
    failures[variant, Basis.FULL_TEXT] = "timeout"
    results = run()
    assert {r["status"] for r in results} == {"completed", "api_error"}
    assert not results[PAIR.index(variant)]["label"]


def test_resume_shared_abstract(session):
    run, sent, failures, _ = session
    failures[WEB_GPT, Basis.FULL_TEXT] = SOURCE_LIMIT
    failures[WEB_GPT, Basis.ABSTRACT] = "pause"
    with pytest.raises(BudgetExhausted):
        run()
    failures.clear()
    a, b = run()
    assert a["decision_basis"] == b["decision_basis"] == Basis.ABSTRACT
    assert [v for v, s in sent if s["evidence_type"] == Basis.FULL_TEXT] == list(PAIR)
