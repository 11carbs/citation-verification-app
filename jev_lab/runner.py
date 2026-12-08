"""Prepare once using the formal runner, then run and export independent lab Q2s."""
from contextlib import closing, contextmanager
from dataclasses import asdict
import json
from pathlib import Path
import sqlite3
import time

from src.direct_requests import DirectRequests
from src.fulltext_sources import FullTextCache
from src.jev_adapter import DEFAULT_MODEL, DecisionError, _probability
from src.reference_lookup import RequestsClient, SCHOLAR_REQUEST_SCHEDULE
from src.schemas import EvidenceBasis
from src.source_evidence import EvidenceResolver
from src.stage_two_inputs import _from_batch, audit_json, fingerprint
from src.stage_two_models import (
    ApiResponse, BudgetExhausted, OpenRouterTransport, StageTwoModels, _answer,
)
from src.stage_two_run import Checkpoint, StageTwoRunner, _write_json, cost_summary, make_manifest
from src.hybrid_retrieval import HybridRetriever, RetrievalCache, VERSION
from src.stage_two_web import UploadEvidenceProvider

from jev_lab.config import BASELINE_ID, INPUT_FIELDS, classify, defaults


CONTENT = {EvidenceBasis.FULL_TEXT.value, EvidenceBasis.ABSTRACT.value}
REASONS = {
    "pending_preparation": "尚未執行前置流程",
    "pending_q2": "已準備證據，尚未執行本組 Q2",
    "outside_limit": "超出本批查核筆數",
    "review_required": "引用與書目配對待核對",
    "q1_stopped": "Q1 判為不相關",
    "title_only": "未取得全文段落或摘要",
    "unverifiable": "未取得可用來源證據",
    "identity_conflict": "書目或證據身分衝突",
    "identity_unverified": "來源證據身分尚未核實",
    "missing_title": "缺少篇名",
    "input_limit": "超過正式流程的輸入字數上限",
    "retrieval_error": "取證失敗",
    "api_error": "模型 API 或回應格式錯誤",
    "request_unknown": "請求結果未確認，未自動重送",
}


class PreparationModels(StageTwoModels):
    """Run production Q1. Mark the point where the production runner would send Q2."""

    def q2(self, variant, claim, title, basis, evidence):
        return {"status": "completed", "input": {"evidence": evidence}}


class LabRequests(DirectRequests):
    def peek(self, key):
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT result FROM requests WHERE key=?", (key,)).fetchone()
        return row is not None, json.loads(row[0]) if row and row[0] is not None else None


def formal_provider(config, cache, retriever=None):
    return UploadEvidenceProvider(EvidenceResolver.from_keys(
        openalex_key=config.get("OPENALEX_API_KEY"),
        s2_key=config.get("S2_API_KEY"),
        cache=FullTextCache(cache),
        http=RequestsClient(scholar_schedule=SCHOLAR_REQUEST_SCHEDULE,
                            request_source="jev-lab"),
    ), None, retriever=retriever)


def _audited_transport(transport):
    def call(endpoint, body):
        response = transport(endpoint, body)
        actual = response.payload.get("model") if isinstance(response.payload, dict) else None
        return ApiResponse(response.payload, {**response.audit, "returned_model": actual}, response.error)
    return call


def _state(row):
    return {"claim": row["case"]["claim_text"], "evidence": row["evidence"]["text"],
            "evidence_type": row["decision_basis"], "verified_source_title": row["reference"]["title"]}


def _project(group, state):
    fields = INPUT_FIELDS if group.baseline else group.fields
    return {key: state[key] for key in fields}


def _step(group, state, question):
    return "lab-q2:" + fingerprint([1, DEFAULT_MODEL, group.baseline, state, question,
                                    list(group.criteria), list(_project(group, state))])


def _eligible_status(row):
    if not row:
        return "pending_preparation"
    if row["status"] != "completed":
        return row["status"]
    if row["decision_basis"] not in CONTENT:
        return "title_only"
    if row["evidence"].get("identity_status") != "linked_to_checked_reference":
        return "identity_unverified"
    return "pending_q2"


def _judge(models, group, question, full_state):
    state = _project(group, full_state)
    if group.baseline:
        return models.q2(BASELINE_ID, state["claim"], state["verified_source_title"],
                         state["evidence_type"], state["evidence"])
    response = models._ask(state, "citation_support", question)
    result = {"input": state, "api": response.audit}
    if response.error:
        return {**result, "status": "api_error", "error": response.error}
    try:
        answer = _answer(response, "citation_support", question["type"])
        result["raw_response"] = audit_json(answer)
        if group.kind == "noul":
            confidence = answer.get("confidence")
            return {**result, "status": "completed", "raw_score": _probability(answer.get("noul")),
                    "confidence": _probability(confidence) if confidence is not None else None}
        choice, values = answer.get("choice"), answer.get("probabilities")
        if not isinstance(choice, str) or choice not in group.criteria or not isinstance(values, dict):
            raise DecisionError("Jev 回傳未定義的選項或機率。")
        if values.keys() != group.criteria.keys():
            raise DecisionError("Jev 回傳的機率欄位和選項不一致。")
        probabilities = {key: _probability(value) for key, value in values.items()}
        if abs(sum(probabilities.values()) - 1) > .01 + 1e-12:
            raise DecisionError("Jev 回傳的選項機率總和有誤。")
        confidence = answer.get("confidence")
        return {**result, "status": "completed", "native_label": choice, "probabilities": probabilities,
                "confidence": _probability(confidence) if confidence is not None else None}
    except DecisionError as error:
        return {**result, "status": "api_error", "error": str(error)}


def _audited_judgment(transport, group, question, state):
    exchange = {}

    def capture(endpoint, body):
        response = transport(endpoint, body)
        exchange.update(request_body=audit_json(body), request_json=json.dumps(body, ensure_ascii=False),
                        response_payload=audit_json(response.payload))
        return response

    result = _judge(StageTwoModels(capture), group, question, state)
    return {**result, **exchange}


def _retryable(result):
    if not result or result.get("status") != "api_error":
        return False
    attempts = (result.get("api") or {}).get("attempts") or []
    return bool(attempts) and all(call.get("http_status") in {401, 402, 429} for call in attempts)


def _settings(groups, limit):
    if not groups or len({g.id for g in groups}) != len(groups) or type(limit) is not int or limit < 1:
        raise ValueError("請選擇不重複的實驗組，且查核上限須至少為一筆。")
    baseline = defaults()[0]
    groups = [baseline if group.baseline else group for group in groups]
    return groups, {group.id: group.question() for group in groups}


@contextmanager
def lab_checkpoint(path, manifest):
    with closing(sqlite3.connect(path / "lab-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            raise ValueError("這批實驗正在執行，請等候完成。") from error
        with closing(Checkpoint(path, manifest)) as checkpoint:
            yield checkpoint


def run_lab_q2(cp, requests, key, group, question, state, transport, *, expected_model=None):
    step = _step(group, state, question)
    cached = (cp.read(key, step) or {}).get("model_result")
    if cached and not _retryable(cached):
        return
    request_key = fingerprint([key, step])
    _, prior = requests.peek(request_key)
    owned, response = requests.reserve(request_key, retry_errors=_retryable(prior))
    if owned:
        try:
            response = _audited_judgment(transport, group, question, state)
        except BudgetExhausted:
            requests.finish(request_key, None)
            raise
        attempts = (response.get("api") or {}).get("attempts") or []
        if response["status"] == "api_error" and attempts and attempts[-1].get("http_status") is None:
            response["status"] = "request_unknown"
        if (response["status"] == "completed" and expected_model
                and response["api"].get("returned_model") != expected_model):
            response.update(status="model_mismatch", error="回傳模型與原批次不同，保留原判定。")
        requests.finish(request_key, response)
    if response is not None:
        cp.write(key, step, {"model_result": response})


class Lab:
    def __init__(self, root: Path, bundle: dict, *, simulated: bool):
        self.items = _from_batch(bundle)
        if not self.items:
            raise ValueError("這份文件沒有可查核或待核對的引用配對。")
        self.originals = {p["pair_id"]: p["claim_text"] for p in bundle["ready_pairs"] + bundle["review_pairs"]}
        self.manifest = make_manifest(
            self.items, (BASELINE_ID,), seed=0, documents=None, per_document=None,
            jev_model=DEFAULT_MODEL, llm_model="not_run", simulated=simulated,
            settings={"entrypoint": "jev_lab", "preparation_protocol": 1, "execution_mode": "shared"},
        )
        self.path = root / fingerprint(self.manifest)[:24]
        self.path.mkdir(parents=True, exist_ok=True)

    def _checkpoint(self):
        return lab_checkpoint(self.path, self.manifest)

    def _selected(self, limit):
        ready = (item for item in self.items if item.case.match_status == "matched")
        return {item.case.key for item in list(ready)[:limit]}

    def run(self, groups, limit, transport, provider, *, progress=None):
        groups, questions = _settings(groups, limit)
        selected = self._selected(limit)
        transport_call = _audited_transport(transport)
        reason = ""
        with self._checkpoint() as cp:
            prep = StageTwoRunner(cp, provider, PreparationModels(transport_call))
            requests = LabRequests(self.path / "q2-requests.sqlite3")
            start, saved = time.monotonic(), cp.saved_steps()
            try:
                chosen = [item for item in self.items if item.case.key in selected]
                for item in chosen:
                    prep.retry_api_errors = _retryable(cp.read(item.case.key, "q1"))
                    prep.run_case(item, (BASELINE_ID,))
                    if getattr(transport, "pause_reason", ""):
                        raise BudgetExhausted(transport.pause_reason)
                for done, item in enumerate(chosen, 1):
                    key = item.case.key
                    row = cp.read(key, BASELINE_ID)
                    if _eligible_status(row) == "pending_q2":
                        state = _state(row)
                        for group in groups:
                            run_lab_q2(cp, requests, key, group, questions[group.id], state, transport_call)
                            if getattr(transport, "pause_reason", ""):
                                raise BudgetExhausted(transport.pause_reason)
                    if progress:
                        progress(done, len(selected))
            except BudgetExhausted as error:
                reason = str(error)
            except KeyboardInterrupt:
                reason = "執行中斷，已保存完成項目。"
            finally:
                cp.add_session(time.monotonic() - start, saved)
            return self._report(cp, groups, questions, selected, reason)

    def report(self, groups, limit):
        """Reclassify saved responses. This path has no transport or evidence provider."""
        groups, questions = _settings(groups, limit)
        with self._checkpoint() as cp:
            return self._report(cp, groups, questions, self._selected(limit), "")

    def _report(self, cp, groups, questions, selected, reason):
        records, snapshots = [], []
        reservations = LabRequests(self.path / "q2-requests.sqlite3")
        for item in self.items:
            case = item.case
            key = case.key
            row = cp.read(key, BASELINE_ID)
            stage = cp.read(key, "evidence") or {}
            snapshot = stage.get("binding")
            evidence_id = fingerprint(snapshot) if snapshot else None
            if case.match_status != "matched":
                status = "review_required"
            elif key not in selected:
                status = "outside_limit"
            else:
                status = _eligible_status(row)
            snapshots.append({"case": asdict(case), "original_claim": self.originals[case.pair_id],
                              "reference": (row or {}).get("reference"), "q1": cp.read(key, "q1"),
                              "evidence": stage.get("evidence"), "binding": snapshot,
                              "evidence_id": evidence_id})
            for group in groups:
                result, step = {}, None
                if status == "pending_q2":
                    step = _step(group, _state(row), questions[group.id])
                    result = (cp.read(key, step) or {}).get("model_result") or {}
                    if not result or _retryable(result):
                        exists, previous = reservations.peek(fingerprint([key, step]))
                        if exists:
                            result = previous or {"status": "request_unknown"}
                outcome = result.get("status", status)
                label = classify(group, result)
                records.append({
                    "document_id": case.document_id, "pair_id": case.pair_id, "ref_id": case.ref_id,
                    "group_id": group.id, "group_name": group.name, "kind": group.kind, "status": outcome,
                    "reason": result.get("error") or REASONS.get(outcome, "") or (
                        "Choice 信心不足或未回傳信心值" if outcome == "completed" and label is None else ""),
                    "preparation_note": (row or {}).get("error") or case.error_message,
                    "original_claim": self.originals[case.pair_id], "claim": case.claim_text,
                    "citation_marker": case.citation_marker, "reference_title": ((row or {}).get("reference") or {}).get("title") or case.title,
                    "evidence_id": evidence_id, "evidence_basis": (row or {}).get("decision_basis"),
                    "q1_choice": ((row or {}).get("q1") or {}).get("choice"),
                    "label": label, "request_key": fingerprint([key, step]) if step else None,
                    "request_id": (result.get("api") or {}).get("request_id"), "model_result": result or None,
                })
        calls = cp.calls()
        audit = {"schema_version": "jev-lab.v1", "preparation": self.manifest, "settings": [
            {**asdict(g), "question": questions[g.id], "choice_order": list(g.criteria)} for g in groups],
            "selected_pair_keys": sorted(selected), "snapshots": snapshots, "results": records,
            "api_calls": calls, "summary": {"api": cost_summary(calls), "paused_reason": reason,
                                             "active_seconds": cp.active_seconds()}}
        ident = fingerprint([audit["settings"], audit["selected_pair_keys"]])
        _write_json(self.path / f"results-{ident[:24]}.json", audit)
        return audit


def live_components(config, request_cap, cache):
    if type(request_cap) is not int or request_cap < 1:
        raise ValueError("真實實驗須設定正整數的請求上限。")
    transport = OpenRouterTransport(config.get("OPENROUTER_API_KEY", ""), max_requests=request_cap, retries=0)
    retriever = HybridRetriever(transport, RetrievalCache(cache / f"{VERSION}.sqlite3"))
    return transport, formal_provider(config, cache, retriever)
