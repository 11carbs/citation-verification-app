"""Synthetic evidence and answers for testing the page without network access."""
from dataclasses import replace

from scripts.stage_two import OfflineProvider, simulated_transport
from src.schemas import EvidenceBasis
from src.stage_two_inputs import EvidenceSnapshot


class DemoProvider(OfflineProvider):
    def prepare(self, case):
        return replace(super().prepare(case), identity_status="verified")

    def retrieve(self, case, reference):
        return EvidenceSnapshot(
            EvidenceBasis.ABSTRACT, "【離線模擬】此文字僅供測試輸入與輸出流程。",
            source="lab-demo", identity_status="linked_to_checked_reference",
            source_identity=reference.source_identity, acquisition="simulated",
        )


def demo_transport(endpoint, body):
    response = simulated_transport(endpoint, body)
    question = body["questions"].get("citation_support", {})
    if question.get("type") == "choice":
        criteria = question["criteria"]
        selected = next(iter(criteria))
        response.payload["answers"]["citation_support"].update(
            choice=selected, confidence=0.8,
            probabilities={key: 0.8 if key == selected else 0.2 / (len(criteria) - 1) for key in criteria},
        )
    return response
