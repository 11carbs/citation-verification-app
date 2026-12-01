"""Opt-in Q2 candidate; existing prompts, runner, retrieval and defaults stay intact."""
from copy import deepcopy
from pathlib import Path
import json

from src.jev_adapter import DEFAULT_MODEL, DecisionError, _probability
from src.schemas import EvidenceBasis
from src.stage_two_inputs import audit_json, fingerprint
from src.stage_two_models import StageTwoModels, _answer, prompt_manifest
from src.stage_two_run import StageTwoRunner, make_manifest

CANDIDATE = "jev-q2-accuracy-choice-candidate-v1"
BASELINE = "jev-v1"
VARIANTS = (BASELINE, CANDIDATE)
PROMPT_PATH = Path(__file__).resolve().parents[1] / "prompts/q2_accuracy_choice_candidate_v1.json"
QUESTION = json.loads(PROMPT_PATH.read_text(encoding="utf-8"))
LABELS = ("accurate", "minor_error", "major_error")
assert QUESTION["type"] == "choice" and tuple(QUESTION["criteria"]) == LABELS


def candidate_prompts():
    return {**deepcopy(prompt_manifest()), CANDIDATE: deepcopy(QUESTION)}


def candidate_manifest(inputs, *, simulated, seed, per_document=None, settings=None):
    # Validate the original baseline with the existing manifest builder, then add
    # the opt-in candidate without changing the global VARIANTS or any old prompt.
    manifest = make_manifest(inputs, (BASELINE,), seed=seed, documents=None,
                             per_document=per_document, jev_model=DEFAULT_MODEL,
                             llm_model="not_run", simulated=simulated, settings=settings)
    prompts = candidate_prompts()
    manifest.update(variants=list(VARIANTS), prompts_fingerprint=fingerprint(prompts),
                    prompt_versions={name: fingerprint(prompt) for name, prompt in prompts.items()},
                    candidate_version=CANDIDATE, candidate_labels=list(LABELS),
                    candidate_protocol="pdf-only-paired-q2.v1")
    return manifest


class CandidateModels(StageTwoModels):
    def __init__(self, transport):
        super().__init__(transport, jev_model=DEFAULT_MODEL)

    def q2(self, variant, claim, title, basis, evidence):
        if variant != CANDIDATE:
            return super().q2(variant, claim, title, basis, evidence)
        if basis not in {EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT} or not evidence.strip():
            return {"status": "api_error", "prompt_version": CANDIDATE,
                    "error": "候選 Q2 僅接受原取證流程取得的全文或摘要，不以篇名分類。"}
        # Exactly the same source state as baseline Q2; no gold/normalized fields.
        state = {"claim": claim, "evidence_type": basis, "evidence": evidence,
                 "verified_source_title": title}
        response = self._ask(state, "citation_support", deepcopy(QUESTION))
        result = {"prompt_version": CANDIDATE, "input": state, "api": response.audit,
                  "classification_scheme": "citation_accuracy_three_choices"}
        if response.error:
            return {**result, "status": "api_error", "error": response.error}
        try:
            answer = _answer(response, "citation_support", "choice")
            result["raw_response"] = audit_json(answer)
            probabilities = answer.get("probabilities")
            choice = answer.get("choice")
            if choice not in LABELS or not isinstance(probabilities, dict) or set(probabilities) != set(LABELS):
                raise DecisionError("候選 Q2 選項或三分類機率欄位不符。")
            probabilities = {label: _probability(probabilities[label]) for label in LABELS}
            if abs(sum(probabilities.values()) - 1) > .01 + 1e-12:
                raise DecisionError("候選 Q2 三分類機率總和有誤。")
            return {**result, "status": "completed", "native_label": choice, "label": choice,
                    "probabilities": probabilities, "confidence": _probability(answer.get("confidence"))}
        except (DecisionError, TypeError) as error:
            return {**result, "status": "api_error", "error": str(error)}


class CandidateRunner(StageTwoRunner):
    # Inherit Q1, evidence acquisition, scoping, limits and baseline Q2 unchanged.
    def _record(self, item, variant, reference=None, *, q1=None, evidence=None,
                model_result=None, status="", error="", label=None):
        if variant == CANDIDATE:
            if model_result and model_result.get("prompt_version") != CANDIDATE:
                # Existing runner may share its legacy TITLE fallback. That remains
                # baseline-only and must never masquerade as a candidate Q2 result.
                model_result, status, label = None, "title_only", None
            if status == "q1_stopped":
                label = None  # Preserve Q1's stop; do not invent a candidate Q2 label.
        super()._record(item, variant, reference, q1=q1, evidence=evidence,
                        model_result=model_result, status=status, error=error, label=label)

    def _hold_if_conflicted(self, item, variants):
        held = super()._hold_if_conflicted(item, variants)
        if held and (CANDIDATE in variants or self.checkpoint.read(item.case.key, CANDIDATE)):
            # Parent's legacy variant registry is intentionally unchanged. Extend
            # its existing conflict invalidation to this independent candidate.
            baseline = self.checkpoint.read(item.case.key, BASELINE) or {}
            reference = baseline.get("reference") or (self.checkpoint.read(item.case.key, CANDIDATE) or {}).get("reference") or {}
            self.checkpoint.hold_predictions(item, (CANDIDATE,), reference,
                                            baseline.get("error") or "文獻或證據身分衝突，需人工核對")
        return held
