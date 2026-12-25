"""Run the four stage-two methods with separate Q1, evidence and result checkpoints."""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, replace
import csv
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
from io import StringIO
import os
from pathlib import Path
import platform
import sqlite3
import threading
import time

from src.direct_requests import DirectRequests
from src.complete_source import COMPLETE_SOURCE, reference_number
from src.whole_paper import citation_target
from src.reference_metadata import ReferenceMetadata, extract_reference_metadata
from src.stage_two_evidence import LegacyEvidenceProvider, _identifier_conflicts
from src.schemas import EvidenceBasis
from src.stage_two_inputs import (
    CONFLICT_STATUSES, MAX_CLAIM_CHARS, MAX_EVIDENCE_CHARS, MAX_TITLE_CHARS, SNAPSHOT_VERSION, EvidenceSnapshot, InputCase,
    PreparedReference, VERIFIED_PUBLICATION, audit_json, canonical, fingerprint, snapshot_binding,
)
from src.stage_two_models import BudgetExhausted, VARIANTS, WEB_GPT, WEB_JEV, prompt_manifest


_TRANSIENT_REFERENCE = frozenset({"internal_error", "lookup_failed", "network_error", "http_error"})
_TRANSIENT_FULLTEXT = frozenset({"internal_error", "fetch_failed"})


def _transient_reference(reference: dict | None) -> bool:
    return (reference or {}).get("identity_status") in _TRANSIENT_REFERENCE


def _transient_evidence(evidence: dict | None) -> bool:
    evidence = evidence or {}
    return bool(evidence.get("basis") == EvidenceBasis.UNAVAILABLE and (
        evidence.get("fulltext_status") in _TRANSIENT_FULLTEXT
        or evidence.get("abstract_status") == "lookup_failed"))


def _unknown_charge(record: dict) -> bool:
    result = record.get("model_result") or record
    attempts = (result.get("api") or {}).get("attempts") or []
    error = str(result.get("error") or record.get("error", "")).lower()
    return (any(word in error for word in ("結果不明", "逾時", "timeout", "timed out", "http 504", "http 408"))
            or bool(attempts and attempts[-1].get("http_status") in (None, 408, 504)))


def _retryable(record: dict) -> bool:
    """失敗來自連線、限流或服務故障，再查一次可能有結果；「確定沒有來源」不算。"""
    if record["status"] == "api_error":
        return not _unknown_charge(record)
    if record["status"] == "retrieval_error":
        return True
    return (record["status"] in {"unverifiable", "snapshot_unverified", "missing_title", "source_input_limit"}
            and (_transient_reference(record.get("reference")) or _transient_evidence(record.get("evidence"))))


class Checkpoint:
    """進度檔。同時處理多筆配對時，所有讀寫都走同一把鎖。

    sqlite3 的連線預設只允許建立它的那個執行緒使用，而且同一條連線上的交易
    不可以交錯。這裡改成 ``check_same_thread=False`` 並自己用一把 ``RLock``
    把每個方法包起來：單執行緒時這把鎖從不競爭，行為與之前完全相同。
    """

    def __init__(self, output: Path, manifest: dict, *, direct_cache: Path | None = None) -> None:
        self.shared_source = WEB_GPT in manifest.get("variants", ())
        self.simulated = bool(manifest.get("simulated"))
        self.retry_direct_errors = None
        self.direct_origin = fingerprint(str(output.resolve()))
        self.direct_requests = (DirectRequests(direct_cache or output / "direct-requests.sqlite3")
                                if "llm-direct" in manifest.get("variants", ()) else None)
        self._lock = threading.RLock()
        self.db = sqlite3.connect(output / "checkpoint.sqlite3", check_same_thread=False)
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK(id=1), spec TEXT NOT NULL)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS records (document TEXT, pair TEXT, step TEXT, data TEXT NOT NULL, "
                "PRIMARY KEY (document, pair, step))",
            )
            self.db.execute("CREATE TABLE IF NOT EXISTS calls (trace TEXT PRIMARY KEY, data TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS sessions (seconds REAL NOT NULL, reused_steps INTEGER NOT NULL)")
            row = self.db.execute("SELECT spec FROM run WHERE id=1").fetchone()
            if row is None:
                self.db.execute("INSERT INTO run VALUES (1, ?)", (canonical(manifest),))
        if row is not None and row[0] != canonical(manifest):
            self.db.close()
            previous = json.loads(row[0])
            changed = sorted(key for key in previous.keys() | manifest.keys()
                             if previous.get(key) != manifest.get(key))
            raise ValueError("批次版本不同，請指定新的輸出目錄。差異欄位：" + "、".join(changed))
        self.complete_source = manifest.get("settings", {}).get("source_input") == COMPLETE_SOURCE

    def close(self) -> None:
        with self._lock:
            self.db.close()

    def read(self, key: tuple[str, str], step: str) -> dict | None:
        with self._lock:
            row = self.db.execute(
                "SELECT data FROM records WHERE document=? AND pair=? AND step=?", (*key, step),
            ).fetchone()
        return json.loads(row[0]) if row else None

    def write(self, key: tuple[str, str], step: str, data: dict) -> None:
        data = audit_json(data)
        model_result = data if step == "q1" else data.get("model_result")
        audit = model_result.get("api") if model_result else None
        with self._lock, self.db:
            self.db.execute("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?)", (*key, step, canonical(data)))
            if audit and audit.get("trace_id"):
                self.db.execute("INSERT OR IGNORE INTO calls VALUES (?, ?)", (audit["trace_id"], canonical({
                    "document_id": key[0], "pair_id": key[1], "step": step, **audit,
                })))

    def discard_transient_sources(self, key: tuple[str, str], *, fallback_only=False) -> None:
        """Forget only failed lookups before a retry; keep the old attempt for audit."""
        with self._lock:
            reference = self.read(key, "reference")
            evidence = self.read(key, "evidence")
            abstract = self.read(key, "source-length-abstract")
            stale = {}
            if not fallback_only and reference and _transient_reference(reference.get("reference")):
                # Evidence is bound to the reference version, so it has to be fetched again too.
                stale.update(reference=reference, evidence=evidence)
                stale["source-length-abstract"] = abstract
            if not fallback_only and evidence and _transient_evidence(evidence.get("evidence")):
                stale["evidence"] = evidence
            if _transient_evidence(abstract):
                stale["source-length-abstract"] = abstract
            with self.db:
                for step, data in stale.items():
                    if data is None:
                        continue
                    self.db.execute("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?)",
                                    (*key, "superseded:" + step, canonical(data)))
                    self.db.execute("DELETE FROM records WHERE document=? AND pair=? AND step=?", (*key, step))

    def add_session(self, seconds: float, reused_steps: int = 0) -> None:
        with self._lock, self.db:
            self.db.execute("INSERT INTO sessions VALUES (?, ?)", (seconds, reused_steps))

    def record_retrieval_call(self, key: tuple[str, str], audit: dict) -> None:
        if audit.get("trace_id"):
            with self._lock, self.db:
                self.db.execute("INSERT OR IGNORE INTO calls VALUES (?, ?)", (audit["trace_id"], canonical(audit_json({
                    "document_id": key[0], "pair_id": key[1], "step": "retrieval", **audit,
                }))))

    def hold_predictions(self, item: InputCase, variants: tuple[str, ...], reference: dict, error: str) -> None:
        """Invalidate every method for a known conflict without deleting model history.

        整段在同一把鎖內完成：讀出舊結果與寫回「暫停」之間若被其他執行緒插入
        新的判斷結果，那一筆就會留在原處而沒有被一起作廢。
        """
        key = item.case.key
        with self._lock:
            evidence = (self.read(key, "evidence") or {}).get("evidence")
            q1 = self.read(key, "q1")
            records = []
            for variant in variants:
                previous = self.read(key, variant) or {}
                records.append((*key, variant, canonical(audit_json({
                    "case": asdict(replace(item.case, claim_text=item.original_claim)
                                   if item.original_claim and variant in (WEB_JEV, WEB_GPT, "llm-direct")
                                   else item.case), "variant": variant, "status": "identity_conflict",
                    "label": None, "error": error, "reference": reference, "q1": q1,
                    "evidence": evidence if variant.startswith("jev-") or variant == WEB_GPT else None,
                    "decision_basis": None, "evidence_id": None, "model_result": None,
                    "superseded_model_result": previous.get("model_result") or previous.get("superseded_model_result"),
                }))))
            with self.db:
                self.db.executemany("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?)", records)

    def saved_steps(self) -> int:
        with self._lock:
            return self.db.execute("SELECT COUNT(*) FROM records").fetchone()[0]

    def resume_summary(self) -> dict:
        with self._lock:
            count, steps = self.db.execute(
                "SELECT COUNT(*), COALESCE(SUM(reused_steps), 0) FROM sessions").fetchone()
        return {"sessions": count, "steps_present_at_session_start": steps}

    def calls(self) -> list[dict]:
        with self._lock:
            return [json.loads(row[0]) for row in self.db.execute("SELECT data FROM calls ORDER BY rowid")]

    def active_seconds(self) -> float:
        with self._lock:
            return self.db.execute("SELECT COALESCE(SUM(seconds), 0) FROM sessions").fetchone()[0]


def _runtime() -> dict:
    root = Path(__file__).resolve().parents[1]
    paths = [*root.joinpath("src").glob("*.py"), root / "scripts" / "stage_two.py"]
    dependencies = {}
    for name in ("requests", "urllib3", "defusedxml", "docling", "trafilatura", "PyMuPDF"):
        try:
            dependencies[name] = version(name)
        except PackageNotFoundError:
            dependencies[name] = None
    return {
        "code_fingerprint": fingerprint({path.relative_to(root).as_posix():
                                         sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
                                         for path in sorted(paths)}),
        "python": platform.python_version(), "platform": platform.system(), "dependencies": dependencies,
        "sqlite": sqlite3.sqlite_version,
    }


def make_manifest(inputs: list[InputCase], variants: tuple[str, ...], *,
                  seed: int, documents: int | None, per_document: int | None,
                  jev_model: str, llm_model: str, simulated: bool, settings: dict | None = None) -> dict:
    if not inputs or not variants or len(set(variants)) != len(variants) or any(v not in (*VARIANTS, WEB_JEV, WEB_GPT) for v in variants):
        raise ValueError("請提供有效輸入與不重複的實驗版本。")
    complete_source = (settings or {}).get("source_input") == COMPLETE_SOURCE
    if WEB_GPT in variants and set(variants) != {WEB_JEV, WEB_GPT}:
        raise ValueError("共同來源模式須同時選擇 JEV 與 GPT 文獻查核")
    if WEB_JEV in variants and not complete_source:
        raise ValueError("網站 Choice 判斷只接受完整來源流程")
    evidence_rules = {"snapshot_version": SNAPSHOT_VERSION,
                      "pipeline": COMPLETE_SOURCE if complete_source else "title-fulltext-passages-abstract",
                      "limits_chars": {"claim": MAX_CLAIM_CHARS, "title": MAX_TITLE_CHARS}}
    if not complete_source:
        from src.hybrid_retrieval import retrieval_manifest
        evidence_rules["fulltext_retrieval"] = retrieval_manifest()
        evidence_rules["limits_chars"]["model_evidence"] = MAX_EVIDENCE_CHARS
    return {
        "schema_version": "stage-two-run.v2",
        "runtime": _runtime(),
        "settings": settings or {},
        "evidence_rules": evidence_rules,
        "inputs_fingerprint": fingerprint([asdict(item) for item in inputs]),
        "prompts_fingerprint": fingerprint(prompt_manifest()),
        "prompt_versions": {name: fingerprint(prompt) for name, prompt in prompt_manifest().items()},
        "variants": list(variants), "seed": seed, "sample_documents": documents, "sample_pairs_per_document": per_document,
        "models": {"jev": jev_model, "llm": llm_model}, "simulated": simulated,
        "sample": [{"document_id": item.case.document_id, "pair_id": item.case.pair_id,
                    "ref_id": item.case.ref_id, "match_status": item.case.match_status} for item in inputs],
    }


class StageTwoRunner:
    def __init__(self, checkpoint: Checkpoint, provider, models, *, retry_api_errors: bool = False) -> None:
        self.checkpoint = checkpoint
        self.provider = provider
        self.models = models
        self.retry_api_errors = retry_api_errors

    @staticmethod
    def _call(method, *args) -> dict:
        start = time.monotonic()
        try:
            result = method(*args)
        except BudgetExhausted:
            raise
        except Exception as error:
            result = {"status": "api_error", "error": f"判斷介面回應異常（{type(error).__name__}）"}
        if not isinstance(result, dict) or result.get("status") not in {"completed", "api_error", "input_limit"}:
            result = {"status": "api_error", "error": "判斷介面回應結構不符"}
        return {**result, "stage_seconds": time.monotonic() - start}

    def run_case(self, item: InputCase, variants: tuple[str, ...]) -> None:
        case = item.case
        if "llm-direct" in variants:
            self._run_direct(item)
        variants = tuple(variant for variant in variants if variant != "llm-direct")
        if not variants or self._hold_if_conflicted(item, variants):
            return
        pending = []
        for variant in variants:
            cached = self.checkpoint.read(case.key, variant)
            if (cached is None or cached["status"] == "q1_stopped"
                    or (self.retry_api_errors and _retryable(cached))
                    or (variant == WEB_GPT and self.checkpoint.retry_direct_errors
                        and cached["status"] == "api_error" and not _unknown_charge(cached))):
                pending.append(variant)
        if not pending:
            return
        if case.match_status != "matched":
            for variant in pending:
                self._record(item, variant, status="review_required", error=case.error_message)
            return
        if len(case.claim_text) > MAX_CLAIM_CHARS:
            for variant in pending:
                self._record(item, variant, status="input_limit", error="原始引用句超過可驗證字數上限")
            return

        # A completed method was judged on the stored source. Keep it, so both methods still share one input.
        if self.retry_api_errors and not any(
                (self.checkpoint.read(case.key, variant) or {}).get("status") == "completed" for variant in variants):
            self.checkpoint.discard_transient_sources(case.key)
        elif self.retry_api_errors and _transient_evidence(self.checkpoint.read(case.key, "source-length-abstract")):
            # Retry only the fallback lookup, retaining the original shared full text.
            self.checkpoint.discard_transient_sources(case.key, fallback_only=True)
        reference = self._reference(item)
        if self._hold_if_conflicted(item, variants):
            return
        if item.evidence is not None and not item.admitted_snapshot and not self.checkpoint.simulated:
            for variant in pending:
                self._record(item, variant, reference, evidence=item.evidence, status="snapshot_unverified",
                             error="固定證據未經核對或未提供可信檔案指紋，僅可離線模擬")
            return
        if not reference.title:
            for variant in pending:
                self._record(item, variant, reference, status="missing_title",
                             error=reference.note or "查無可用篇名")
            return
        if len(reference.title) > MAX_TITLE_CHARS:
            for variant in pending:
                self._record(item, variant, reference, status="input_limit", error="篇名超過可驗證字數上限")
            return

        jev_variants = [variant for variant in pending if variant.startswith("jev-") or variant == WEB_GPT]
        if jev_variants:
            self._run_jev(item, reference, jev_variants)
            if self._hold_if_conflicted(item, variants):
                return

    def _run_direct(self, item: InputCase) -> None:
        case = item.case
        if item.original_claim:
            case = replace(case, claim_text=item.original_claim)
        variant = "llm-direct"
        if item.reference and item.reference.identity_state == "conflict":
            self._record(item, variant, item.reference, status="identity_conflict",
                         error=item.reference.note or "被引文獻書目身分衝突")
            return
        retry = self.checkpoint.retry_direct_errors
        retry = self.retry_api_errors if retry is None else retry
        cached = self.checkpoint.read(case.key, variant)
        if cached is not None and cached["status"] != "request_unknown":
            if not (retry and cached["status"] == "api_error"):
                return
        if case.match_status != "matched":
            self._record(item, variant, status="review_required", error=case.error_message)
            return
        metadata = extract_reference_metadata(case.ref_raw)
        if _identifier_conflicts(metadata, ReferenceMetadata(title=case.title, doi=case.doi)):
            self._record(item, variant, status="identity_conflict", error="配對書目與原書目的識別資料衝突")
            return
        title = (case.title.strip() or metadata.title.strip())
        reference = PreparedReference(title, identity_status="parsed_metadata", title_source="bibliography")
        if not title:
            self._record(item, variant, reference, status="missing_title", error="原書目缺少可用篇名")
            return
        if not case.claim_text.strip() or not case.ref_id.strip():
            self._record(item, variant, reference, status="review_required", error="缺少引用句或指定文獻")
            return
        if len(case.claim_text) > MAX_CLAIM_CHARS or len(title) > MAX_TITLE_CHARS:
            self._record(item, variant, reference, status="input_limit", error="引用句或篇名超過字數上限")
            return
        requests = self.checkpoint.direct_requests
        number = citation_target(case)
        if number is None:
            self._record(item, variant, reference, status="review_required", error="無法唯一核對指定引用標記")
            return
        state = {"claim": case.claim_text, "title": title, "reference_number": number}
        key = fingerprint([case.key, case.ref_id, self.checkpoint.simulated, self.models.direct_request_body(state)])
        owned, previous = requests.reserve(key, retry_errors=retry)
        if not owned:
            if previous is None:
                self._record(item, variant, reference, status="request_unknown",
                             error="先前請求仍在進行或未能確認結果，未自動重送")
            else:
                result = dict(previous)
                origin = result.pop("_direct_origin", None)
                if origin != self.checkpoint.direct_origin:
                    result["api"] = {**result.get("api", {}), "reused": True}
                self._record(item, variant, reference, model_result=result)
            return
        try:
            result = self._call(self.models.llm, case.claim_text, title, number)
        except BudgetExhausted:
            requests.finish(key, previous)
            raise
        attempts = (result.get("api") or {}).get("attempts") or []
        last_http_status = attempts[-1].get("http_status") if attempts else None
        if result["status"] == "api_error" and (
            (not attempts and not result.get("api"))
            or (attempts and (last_http_status is None or 500 <= last_http_status < 600))
        ):
            result = {**result, "status": "request_unknown"}
        requests.finish(key, {**result, "_direct_origin": self.checkpoint.direct_origin})
        self._record(item, variant, reference, model_result=result)

    def _hold_if_conflicted(self, item: InputCase, variants: tuple[str, ...]) -> bool:
        key = item.case.key
        state = self.checkpoint.read(key, "reference") or {}
        reference = PreparedReference(**state["reference"]) if "reference" in state else item.reference
        evidence = (self.checkpoint.read(key, "evidence") or {}).get("evidence") or (
            asdict(item.evidence) if item.evidence else {}
        )
        problem = (asdict(reference) if reference and reference.identity_state == "conflict" else
                   evidence if evidence.get("identity_status") in CONFLICT_STATUSES else None)
        if problem is None:
            return False
        # Include prior variants even if the continuation was originally requested for a subset.
        affected = tuple(variant for variant in (*VARIANTS, WEB_JEV, WEB_GPT) if variant != "llm-direct"
                         and (variant in variants or self.checkpoint.read(key, variant)))
        details = {**asdict(reference), "identity_state": reference.identity_state,
                   "source_identity": reference.source_identity} if reference else {}
        self.checkpoint.hold_predictions(item, affected, details,
                                         problem.get("note") or "文獻或證據身分衝突，需人工核對")
        return True

    def _reference(self, item: InputCase) -> PreparedReference:
        decision = self.checkpoint.read(item.case.key, "reference")
        if decision is not None:
            return PreparedReference(**decision["reference"])
        started = time.monotonic()
        try:
            reference = item.reference or self.provider.prepare(item.case)
        except Exception as error:
            reference = PreparedReference("", identity_status="internal_error",
                                          note=f"書目準備失敗（{type(error).__name__}）")
        self.checkpoint.write(item.case.key, "reference", {
            "reference": asdict(reference), "elapsed_seconds": time.monotonic() - started,
            "input_kind": "fixed" if item.reference else "provider",
        })
        return reference

    def _evidence(self, item: InputCase, reference: PreparedReference) -> EvidenceSnapshot:
        cached = self.checkpoint.read(item.case.key, "evidence")
        if cached is not None:
            return EvidenceSnapshot(**cached["evidence"])
        started = time.monotonic()
        try:
            if item.evidence:
                evidence = item.evidence
            elif (not self.checkpoint.complete_source and isinstance(self.provider, LegacyEvidenceProvider)
                  and self.provider.retriever is not None):
                evidence = self.provider.retrieve(
                    item.case, reference, audit=lambda call: self.checkpoint.record_retrieval_call(item.case.key, call),
                )
            else:
                evidence = self.provider.retrieve(item.case, reference)
        except BudgetExhausted:
            raise
        except Exception as error:
            evidence = EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, fulltext_status="internal_error",
                                        note=f"取證模組未能交回證據（{type(error).__name__}）")
        if (evidence.identity_status in CONFLICT_STATUSES
                or evidence.source_identity and evidence.source_identity != reference.source_identity
                or evidence.source_version and reference.version and evidence.source_version != reference.version):
            evidence = replace(evidence, basis=EvidenceBasis.UNAVAILABLE, text="", locations=(),
                               identity_status="source_mismatch",
                               note=evidence.note or "證據身分或版本與已準備書目不符")
        elif not self.checkpoint.complete_source and len(evidence.text) > MAX_EVIDENCE_CHARS:
            evidence = replace(evidence, basis=EvidenceBasis.UNAVAILABLE, text="", locations=(),
                               fulltext_status="internal_error", note="證據超出模型輸入字數上限")
        elif (not self.checkpoint.complete_source and evidence.basis == EvidenceBasis.UNAVAILABLE
              and evidence.fulltext_status != "internal_error"
              and evidence.retrieval_status != "hybrid_retrieval_error"):
            evidence = replace(evidence, basis=EvidenceBasis.TITLE, text=reference.title, url=reference.url)
        self.checkpoint.write(item.case.key, "evidence", {
            "evidence": asdict(evidence), "elapsed_seconds": time.monotonic() - started,
            "binding": snapshot_binding(item.case, reference, evidence),
            "input_kind": "fixed" if item.evidence else "provider",
        })
        return evidence

    def _run_jev(self, item: InputCase, reference: PreparedReference, variants: list[str]) -> None:
        case = item.case
        if (WEB_JEV in variants or WEB_GPT in variants) and item.original_claim:
            case = replace(case, claim_text=item.original_claim)
            if len(case.claim_text) > MAX_CLAIM_CHARS:
                for variant in variants:
                    self._record(item, variant, reference, status="input_limit", error="原始引用句過長")
                return
        q1 = self.checkpoint.read(case.key, "q1")
        if q1 is None or (self.retry_api_errors and q1["status"] == "api_error" and not _unknown_charge(q1)):
            q1 = self._call(self.models.q1, case.claim_text, reference.title)
            self.checkpoint.write(case.key, "q1", q1)
        if q1["status"] != "completed" and not self.checkpoint.shared_source:
            for variant in variants:
                self._record(item, variant, reference, q1=q1, status="api_error", error=q1.get("error", ""))
            return
        # Title relevance is a screening hint, not evidence of contradiction.
        # Even an "unrelated" title must pass through evidence retrieval: a
        # false negative here would otherwise become an unsupported verdict.
        evidence = self._evidence(item, reference)
        if evidence.basis == EvidenceBasis.UNAVAILABLE:
            if evidence.identity_status in CONFLICT_STATUSES:
                # run_case will atomically put all variants, including historical results, on hold.
                return
            failed = (evidence.fulltext_status == "internal_error"
                      or evidence.retrieval_status == "hybrid_retrieval_error")
            status = "retrieval_error" if failed else "unverifiable"
            for variant in variants:
                self._record(item, variant, reference, q1=q1, evidence=evidence, status=status, error=evidence.note)
            return

        if self.checkpoint.shared_source:
            self._judge_shared(item, reference, variants, q1, evidence)
            return
        if self.checkpoint.complete_source:
            self._judge_complete_source(item, reference, variants, q1, evidence)
            return
        if evidence.basis == EvidenceBasis.TITLE:
            # This legacy fallback has the same input and prompt for all three variants.
            cached = self.checkpoint.read(case.key, "title_fallback")
            result = cached["model_result"] if cached else None
            if result is None or (self.retry_api_errors and result["status"] == "api_error"):
                result = self._call(self.models.q2, "jev-v1", case.claim_text, reference.title,
                                    evidence.basis, evidence.text)
                self.checkpoint.write(case.key, "title_fallback", {"model_result": result})
            for variant in variants:
                self._record(item, variant, reference, q1=q1, evidence=evidence, model_result=result)
            return
        for variant in variants:
            result = self._call(self.models.q2, variant, case.claim_text, reference.title, evidence.basis, evidence.text)
            self._record(item, variant, reference, q1=q1, evidence=evidence, model_result=result)

    def _verified_source(self, evidence, reference):
        return self.checkpoint.simulated or (
            evidence.identity_status == "linked_to_checked_reference"
            and (reference.identity_state == "checked"
                 or (reference.identity_status == "low_score" and evidence.source in {"openalex", "organization_pdf"})
                 or (reference.identity_state != "conflict" and evidence.source == "manual_upload")
                 or (reference.identity_state == "check_failed" and evidence.acquisition == VERIFIED_PUBLICATION))
            and evidence.source_identity == reference.source_identity
            and evidence.source_version == reference.version
            and bool(evidence.text.strip())
        )

    def _judge_shared(self, item, reference, variants, q1, evidence):
        """One verified snapshot per pair. Commit each response before the next call."""
        case = item.case
        claim = item.original_claim or case.claim_text
        target = citation_target(replace(case, claim_text=claim))
        key = case.key
        cp = self.checkpoint

        def fail(status, reason):
            for variant in variants:
                self._record(item, variant, reference, q1=q1, evidence=evidence,
                             status=status, error=reason)

        if target is None:
            return fail("review_required", "無法唯一核對指定引用標記")
        if evidence.basis not in (EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT):
            return fail("unverifiable", "未取得共同查核所需的全文或摘要")
        if not self._verified_source(evidence, reference):
            return fail("snapshot_unverified", "來源身分或版本無法確認，未送出內容判斷")

        # JEV has the smaller context. Ask it first, without shortening the source.
        # A persisted rejection also applies when resuming after a budget stop.
        rejected = cp.read(key, "shared-fulltext-limit")
        if not rejected:
            for variant in (WEB_JEV, WEB_GPT):
                if variant not in variants:
                    continue
                result = self._shared_call(variant, claim, target, reference, evidence)
                if result["status"] == "input_limit" and evidence.basis == EvidenceBasis.FULL_TEXT:
                    rejected = {"variant": variant, "model_result": result}
                    cp.write(key, "shared-fulltext-limit", rejected)
                    break
                self._record(item, variant, reference, q1=q1, evidence=evidence, model_result=result)
            if not rejected:
                return

        name = "JEV" if rejected["variant"] == WEB_JEV else "GPT"
        note = f"全文超過 {name} 輸入上限"
        cached = cp.read(key, "source-length-abstract")
        if cached is None:
            abstract = EvidenceSnapshot(EvidenceBasis.UNAVAILABLE)
            if isinstance(self.provider, LegacyEvidenceProvider):
                try:
                    abstract = self.provider.retrieve(case, reference, prefer_abstract=True)
                except (ValueError, OSError):
                    abstract = replace(abstract, abstract_status="lookup_failed", note="查詢摘要失敗")
            abstract = replace(abstract, fulltext_status=evidence.fulltext_status,
                               fulltext_requests=evidence.fulltext_requests,
                               note="；".join(filter(None, (note, abstract.note))))
            cp.write(key, "source-length-abstract", asdict(abstract))
        else:
            abstract = EvidenceSnapshot(**cached)
        if abstract.basis != EvidenceBasis.ABSTRACT or not self._verified_source(abstract, reference):
            # Preserve a completed full-text result if only the other model rejected it.
            for variant in (WEB_JEV, WEB_GPT):
                prior = cp.read(key, variant)
                if not prior or prior["status"] != "completed":
                    self._record(item, variant, reference, q1=q1, evidence=abstract,
                                 status="source_input_limit",
                                 error=note + "，沒有已核對的完整摘要，無法進行共同來源查核")
            return

        for variant in (WEB_JEV, WEB_GPT):
            prior = cp.read(key, variant)
            if prior and prior["decision_basis"] == EvidenceBasis.ABSTRACT and variant not in variants:
                continue
            if prior and prior["decision_basis"] == EvidenceBasis.FULL_TEXT:
                cp.write(key, "superseded:" + variant, prior)
            result = self._shared_call(variant, claim, target, reference, abstract)
            self._record(item, variant, reference, q1=q1, evidence=abstract, model_result=result)

    def _shared_call(self, variant, claim, target, reference, evidence):
        state = {"claim": claim, "evidence_type": evidence.basis, "evidence": evidence.text,
                 "reference_number": target, "verified_source_title": reference.title}
        if variant == WEB_JEV:
            result = self._call(self.models.q2, WEB_JEV, claim, reference.title,
                                evidence.basis, evidence.text, target)
        else:
            result = self._call(self.models.gpt_source, state.copy())
        if result.get("input") != state:
            return {**result, "status": "api_error", "label": None,
                    "error": result.get("error") or "模型輸入與共同來源不一致"}
        result["input_sha256"] = fingerprint(state)
        result["source_sha256"] = sha256(evidence.text.encode("utf-8")).hexdigest()
        return result

    def _judge_complete_source(self, item, reference, variants, q1, evidence):
        case = item.case
        if evidence.basis not in {EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT}:
            for variant in variants:
                self._record(item, variant, reference, q1=q1, evidence=evidence, status="unverifiable",
                             error=evidence.note or "未取得可用的全文或摘要")
            return
        for variant in variants:
            actual = evidence
            if variant == WEB_JEV and not self._verified_source(actual, reference):
                self._record(item, variant, reference, q1=q1, evidence=actual, status="snapshot_unverified",
                             error="來源身分或版本無法確認，未送出內容判斷")
                continue
            claim = item.original_claim if variant == WEB_JEV and item.original_claim else case.claim_text
            args = (variant, claim, reference.title)
            number = (citation_target(replace(case, claim_text=claim)) if variant == WEB_JEV
                      else reference_number(case.ref_id))
            if number is None:
                self._record(item, variant, reference, q1=q1, evidence=actual,
                             status="review_required", error="無法唯一核對指定引用標記")
                continue
            rejected = (self.checkpoint.read(case.key, f"fulltext-limit:{variant}") or {}).get("model_result")
            result = rejected or self._call(self.models.q2, *args, actual.basis, actual.text, number)
            if result["status"] == "input_limit" and actual.basis == EvidenceBasis.FULL_TEXT:
                if rejected is None:
                    self.checkpoint.write(case.key, f"fulltext-limit:{variant}", {"model_result": result})
                cached = self.checkpoint.read(case.key, "source-length-abstract")
                if cached is None:
                    if isinstance(self.provider, LegacyEvidenceProvider):
                        actual = self.provider.retrieve(case, reference, prefer_abstract=True)
                    else:
                        actual = EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, note="未取得可用的完整摘要")
                    actual = replace(actual, fulltext_status=evidence.fulltext_status,
                                     fulltext_requests=evidence.fulltext_requests,
                                     note="；".join(filter(None, ("已取得全文，但全文超過 JEV 輸入上限", actual.note))))
                    self.checkpoint.write(case.key, "source-length-abstract", asdict(actual))
                else:
                    actual = EvidenceSnapshot(**cached)
                if actual.basis != EvidenceBasis.ABSTRACT:
                    self._record(item, variant, reference, q1=q1, evidence=actual,
                                 status="source_input_limit", error=actual.note + "；沒有可用的完整摘要")
                    continue
                if variant == WEB_JEV and not self._verified_source(actual, reference):
                    self._record(item, variant, reference, q1=q1, evidence=actual, status="snapshot_unverified",
                                 error="全文超限且摘要身分無法確認")
                    continue
                result = self._call(self.models.q2, *args, actual.basis, actual.text, number)
            self._record(item, variant, reference, q1=q1, evidence=actual, model_result=result)

    def _record(self, item: InputCase, variant: str, reference: PreparedReference | None = None,
                *, q1: dict | None = None, evidence: EvidenceSnapshot | None = None,
                model_result: dict | None = None, status: str = "", error: str = "", label: str | None = None) -> None:
        case = item.case
        if variant in (WEB_JEV, WEB_GPT, "llm-direct") and item.original_claim:
            case = replace(case, claim_text=item.original_claim)
        evidence_id = None
        # Preserve the original Crossref attempt in the preparation checkpoint.
        # Only the result using this independently checked source is upgraded.
        if (self.checkpoint.complete_source and variant in ("jev-v1", WEB_JEV, WEB_GPT) and reference
                and evidence and (reference.identity_status == "low_score"
                                  or (evidence.source == "manual_upload"
                                      and reference.identity_state in {"check_failed", "unchecked"})
                                  or (evidence.acquisition == VERIFIED_PUBLICATION
                                      and reference.identity_state == "check_failed"))
                and evidence.identity_status == "linked_to_checked_reference"
                and (evidence.source in {"openalex", "organization_pdf", "manual_upload"}
                     or evidence.acquisition == VERIFIED_PUBLICATION)
                and evidence.text and evidence.source_identity == reference.source_identity):
            reference = replace(reference, identity_status="verified",
                                note=f"{reference.note}；已由 {evidence.source} 獨立核對")
        if model_result is not None:
            status, label = model_result["status"], model_result.get("label")
            error = model_result.get("error", "")
            if variant != "llm-direct" and self.checkpoint.complete_source and status == "input_limit":
                status = "source_input_limit"
                name = "GPT" if variant == WEB_GPT else "JEV"
                error = "；".join(filter(None, (evidence.note if evidence else "", f"完整摘要超過 {name} 輸入上限")))
            if (status == "completed" and evidence and evidence.basis in {EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT}
                    and model_result.get("input", {}).get("evidence") == evidence.text):
                evidence_id = fingerprint([model_result["input"], snapshot_binding(case, reference, evidence)])
            elif evidence and evidence.basis == EvidenceBasis.TITLE and status == "completed":
                status = "title_only"
        self.checkpoint.write(case.key, variant, {
            "case": asdict(case), "variant": variant, "status": status, "label": label, "error": error,
            "reference": {**asdict(reference), "identity_state": reference.identity_state,
                          "source_identity": reference.source_identity} if reference else None,
            "evidence": asdict(evidence) if evidence else None, "evidence_id": evidence_id,
            "decision_basis": evidence.basis if evidence else (
                EvidenceBasis.TITLE if status == "q1_stopped" or variant == "llm-direct" and model_result else None
            ),
            "q1": q1, "model_result": model_result,
        })


def cost_summary(calls: list[dict]) -> dict:
    reused = sum(bool(call.get("reused")) for call in calls)
    calls = [call for call in calls if not call.get("reused")]
    known = [call["cost_usd"] for call in calls if call.get("cost_basis") == "api_reported"]
    return {
        "model_calls": len(calls),
        **({"reused_model_calls": reused} if reused else {}),
        "http_attempts": sum(len(call.get("attempts", ())) for call in calls),
        "known_usd": sum(known),
        **({"estimated_unreported_usd": sum(call.get("estimated_cost_usd", 0) for call in calls)}
           if any("estimated_cost_usd" in call for call in calls) else {}),
        "calls_with_cost": len(known),
        "calls_without_live_cost": len(calls) - len(known),
        "simulated_calls": sum(call.get("cost_basis") == "simulated" for call in calls),
        "incomplete_cost": any(
            call.get("cost_basis") not in {"api_reported", "simulated"}
            or len(call.get("attempts", ())) > 1 for call in calls
        ),
    }


def efficiency_summary(manifest: dict, stages: list[dict], calls: list[dict], active: float,
                       checkpoint_summary: dict) -> dict:
    settings = manifest["settings"]
    mode = settings.get("execution_mode", "shared")
    scope = {}
    fixed = sum((stage.get("evidence") or {}).get("input_kind") == "fixed" for stage in stages)
    seconds = Counter()
    observed = Counter()
    hits = Counter()
    source_retries = Counter()
    for stage in stages:
        reference, source = (stage[name] or {} for name in ("reference", "evidence"))
        if reference.get("input_kind") == "provider":
            seconds["bibliography_title_seconds"] += reference["elapsed_seconds"]
            observed["bibliography_title_seconds"] += 1
            hits["bibliography"] += int(reference["reference"].get("cache_hit", False))
            for name, value in (reference["reference"].get("timing") or {}).items():
                if name.endswith("_retry_attempts"):
                    source_retries[name] += value
                else:
                    seconds[name] += value
        if source.get("input_kind") == "provider":
            evidence = source["evidence"]
            seconds["evidence_pipeline_seconds"] += source["elapsed_seconds"]
            for name, elapsed in (evidence.get("timing") or {}).items():
                if name.endswith("_retry_attempts"):
                    source_retries[name] += elapsed
                else:
                    seconds[name] += elapsed
                    observed[name] += 1
            for name, hit in (evidence.get("cache_hits") or {}).items():
                if hit is not None:
                    hits[name] += int(hit)
    api_seconds = Counter()
    waited = Counter()
    for call in calls:
        if call.get("reused"):
            continue
        api_seconds[call["step"]] += call.get("elapsed_seconds", 0)
        waited[call["step"]] += call.get("wait_seconds", 0)
    for variant in manifest["variants"]:
        steps = {variant} if variant == "llm-direct" else {variant, "q1", "title_fallback", "retrieval"}
        bibliographic = 0.0 if variant == "llm-direct" else seconds["bibliography_title_seconds"]
        evidence_seconds = 0.0 if variant == "llm-direct" else seconds["evidence_pipeline_seconds"]
        model_seconds = sum(api_seconds[step] for step in steps if step != "retrieval")
        scope[variant] = {
            "measurement": "independent_measured" if mode == "independent" else "shared_stage_estimate",
            "independent_wall_seconds": active if mode == "independent" else None,
            "attributed_phase_seconds": bibliographic + evidence_seconds + model_seconds,
            "bibliography_title_seconds": bibliographic, "evidence_pipeline_seconds": evidence_seconds,
            "q1_seconds": api_seconds["q1"] if variant != "llm-direct" else None,
            "q2_seconds": api_seconds[variant] + api_seconds["title_fallback"] if variant != "llm-direct" else None,
            "llm_seconds": api_seconds[variant] if variant == "llm-direct" else None,
            "model_wait_seconds_included": sum(waited[step] for step in steps),
            "attributed_api_cost": cost_summary([call for call in calls if call["step"] in steps]),
        }
    return {
        "execution_mode": mode, "cache_profile_requested": settings.get("cache_profile", "unspecified"),
        "resumed": checkpoint_summary["steps_present_at_session_start"] > 0,
        "checkpoint": checkpoint_summary, "simulated": manifest["simulated"], "fixed_evidence_cases": fixed,
        "actual_batch_wall_seconds": active, "actual_batch_api_cost": cost_summary(calls),
        "observed_source_stage_counts": dict(observed), "source_stage_seconds": dict(seconds),
        "source_retry_attempts": dict(source_retries),
        "source_wait_seconds_included": {name: value for name, value in seconds.items()
                                         if name.endswith("_wait_seconds")},
        "source_cache_hits": dict(hits),
        "model_and_retry_seconds": dict(api_seconds), "model_wait_seconds_included": dict(waited),
        "methods": scope,
    }


def _write_json(path: Path, payload: object) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2, allow_nan=False)
        handle.write("\n")
    os.replace(temp, path)


def write_csv(path: Path, columns, rows) -> None:
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=columns)
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temp, path)


_CSV_COLUMNS = (
    "document_id", "pair_id", "ref_id", "claim_id", "citation_group_id", "claim_text", "ref_raw",
    "input_sha256", "source_sha256",
    "variant", "status", "label", "native_label", "classification_scheme", "raw_score", "score",
    "probabilities", "confidence", "title", "doi", "url", "identity_status", "q1_choice", "q1_probabilities",
    "q1_confidence", "q1_request_id", "basis", "evidence_id", "evidence_sent", "evidence_locations",
    "evidence_source", "evidence_url", "fulltext_status", "abstract_status", "retrieval_status", "evidence_note",
    "model", "prompt_version", "request_id", "raw_response", "elapsed_seconds", "usage", "cost_usd", "cost_basis",
    "identity_state", "source_identity", "reference_version", "title_source",
    "snapshot_identity_status", "snapshot_acquisition", "error",
    "requested_model", "returned_model", "reused", "title_sent", "model_input", "citation_target",
)


def _csv_row(record: dict) -> dict:
    case = record["case"]
    output = {name: case[name] for name in _CSV_COLUMNS if name in case}
    output.update({name: record[name] for name in ("variant", "status", "label", "evidence_id", "error")})
    reference, q1, evidence, result = (record.get(name) or {} for name in (
        "reference", "q1", "evidence", "model_result",
    ))
    for name in ("title", "doi", "url", "identity_status", "identity_state", "source_identity", "title_source"):
        output[name] = reference.get(name)
    output["model_input"] = result.get("input")
    output["citation_target"] = (result.get("input") or {}).get("reference_number")
    output.update(reference_version=reference.get("version"), snapshot_identity_status=evidence.get("identity_status"),
                  snapshot_acquisition=evidence.get("acquisition"))
    for name in ("basis", "fulltext_status", "abstract_status", "retrieval_status"):
        output[name] = evidence.get(name)
    for name in ("input_sha256", "source_sha256", "native_label", "classification_scheme", "raw_score", "score", "confidence", "prompt_version"):
        output[name] = result.get(name)
    api = result.get("api") or {}
    for name in ("model", "request_id", "elapsed_seconds", "cost_usd", "cost_basis"):
        output[name] = api.get(name)
    if record["variant"] == "llm-direct":
        output.update(requested_model=api.get("requested_model"), returned_model=api.get("returned_model"),
                      reused=api.get("reused", False) if api else None,
                      title_sent=(result.get("input") or {}).get("title"))
    output.update(
        q1_choice=q1.get("choice"), q1_probabilities=q1.get("probabilities"), q1_confidence=q1.get("confidence"),
        q1_request_id=(q1.get("api") or {}).get("request_id"),
        evidence_source=evidence.get("source"), evidence_url=evidence.get("url"), evidence_note=evidence.get("note"),
        evidence_sent=(result.get("input") or {}).get("evidence"),
        evidence_locations=evidence.get("locations"), raw_response=result.get("raw_response"),
        probabilities=result.get("probabilities"), usage=api.get("usage"),
    )
    output["basis"] = output["basis"] or record.get("decision_basis")
    if output["basis"] is None and record["variant"] == "llm-direct" and result:
        output["basis"] = EvidenceBasis.TITLE
    return {name: canonical(value) if isinstance(value, (list, dict, tuple)) else value for name, value in output.items()}


def _csv_columns(complete_source):
    if complete_source:
        return tuple(name for name in _CSV_COLUMNS if name not in {"evidence_locations", "retrieval_status"})
    return _CSV_COLUMNS


def results_csv_bytes(records, *, complete_source=False):
    stream = StringIO()
    writer = csv.DictWriter(stream, fieldnames=_csv_columns(complete_source), extrasaction="ignore")
    writer.writeheader()
    writer.writerows(_csv_row(record) for record in records)
    return stream.getvalue().encode("utf-8-sig")


def export_results(output: Path, inputs: list[InputCase], manifest: dict, checkpoint: Checkpoint,
                   *, paused_reason: str = "") -> dict:
    results, fixed, stages = [], [], []
    for item in inputs:
        key = item.case.key
        reference = checkpoint.read(key, "reference")
        evidence = checkpoint.read(key, "evidence")
        if reference and evidence:
            fixed.append({"case": asdict(item.case), "reference": reference["reference"],
                          "evidence": evidence["evidence"], "binding": evidence["binding"]})
        elif item.case.match_status != "matched":
            fixed.append({"case": asdict(item.case)})
        stages.append({
            "document_id": key[0], "pair_id": key[1], "reference": reference, "evidence": evidence,
            "q1": checkpoint.read(key, "q1"), "title_fallback": checkpoint.read(key, "title_fallback"),
        })
        for variant in manifest["variants"]:
            record = checkpoint.read(key, variant)
            if record is not None:
                results.append(record)
    calls = checkpoint.calls()
    active = checkpoint.active_seconds()
    summary = {
        "expected_results": len(inputs) * len(manifest["variants"]), "saved_results": len(results),
        "active_seconds": active, "api": cost_summary(calls), "paused_reason": paused_reason,
        "direct_requests_unconfirmed": sum(row["variant"] == "llm-direct" and row["status"] == "request_unknown"
                                           for row in results),
        "efficiency": efficiency_summary(manifest, stages, calls, active, checkpoint.resume_summary()),
    }
    _write_json(output / "results.json", {
        "schema_version": "stage-two-results.v1", "manifest": manifest, "summary": summary,
        "cases": [{**asdict(item.case), "claim_text": item.original_claim,
                   "scoped_claim": item.case.claim_text}
                  if item.original_claim and checkpoint.complete_source else asdict(item.case)
                  for item in inputs], "stages": stages, "results": results, "api_calls": calls,
    })
    _write_json(output / "evidence.json", {"schema_version": SNAPSHOT_VERSION, "cases": fixed})
    _write_json(output / "prompts.json", prompt_manifest())
    columns = _csv_columns(checkpoint.complete_source)
    write_csv(output / "results.csv", columns,
              ({name: value for name, value in _csv_row(record).items() if name in columns} for record in results))
    return summary
