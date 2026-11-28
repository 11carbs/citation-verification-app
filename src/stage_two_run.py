"""Run the four stage-two methods with separate Q1, evidence and result checkpoints."""

from __future__ import annotations

from dataclasses import asdict, replace
import csv
import json
import os
from pathlib import Path
import sqlite3
import time

from src.schemas import EvidenceBasis
from src.stage_two_inputs import EvidenceSnapshot, InputCase, PreparedReference, canonical, fingerprint
from src.stage_two_models import VARIANTS, prompt_manifest


class Checkpoint:
    def __init__(self, output: Path, manifest: dict) -> None:
        self.db = sqlite3.connect(output / "checkpoint.sqlite3")
        with self.db:
            self.db.execute("CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK(id=1), spec TEXT NOT NULL)")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS records (document TEXT, pair TEXT, step TEXT, data TEXT NOT NULL, "
                "PRIMARY KEY (document, pair, step))",
            )
            self.db.execute("CREATE TABLE IF NOT EXISTS calls (trace TEXT PRIMARY KEY, data TEXT NOT NULL)")
            self.db.execute("CREATE TABLE IF NOT EXISTS sessions (seconds REAL NOT NULL)")
            row = self.db.execute("SELECT spec FROM run WHERE id=1").fetchone()
            if row is None:
                self.db.execute("INSERT INTO run VALUES (1, ?)", (canonical(manifest),))
        if row is not None and row[0] != canonical(manifest):
            self.db.close()
            raise ValueError("此目錄的輸入、抽樣、模型或 Prompt 已不同，請指定新的輸出目錄。")

    def close(self) -> None:
        self.db.close()

    def read(self, key: tuple[str, str], step: str) -> dict | None:
        row = self.db.execute(
            "SELECT data FROM records WHERE document=? AND pair=? AND step=?", (*key, step),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def write(self, key: tuple[str, str], step: str, data: dict) -> None:
        model_result = data if step == "q1" else data.get("model_result")
        audit = model_result.get("api") if model_result else None
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO records VALUES (?, ?, ?, ?)", (*key, step, canonical(data)))
            if audit and audit.get("trace_id"):
                self.db.execute("INSERT OR IGNORE INTO calls VALUES (?, ?)", (audit["trace_id"], canonical({
                    "document_id": key[0], "pair_id": key[1], "step": step, **audit,
                })))

    def add_session(self, seconds: float) -> None:
        with self.db:
            self.db.execute("INSERT INTO sessions VALUES (?)", (seconds,))

    def calls(self) -> list[dict]:
        return [json.loads(row[0]) for row in self.db.execute("SELECT data FROM calls ORDER BY rowid")]

    def active_seconds(self) -> float:
        return self.db.execute("SELECT COALESCE(SUM(seconds), 0) FROM sessions").fetchone()[0]


def make_manifest(inputs: list[InputCase], variants: tuple[str, ...], *,
                  seed: int, documents: int | None, per_document: int | None,
                  jev_model: str, llm_model: str, simulated: bool) -> dict:
    if not inputs or not variants or len(set(variants)) != len(variants) or any(v not in VARIANTS for v in variants):
        raise ValueError("請提供有效輸入與不重複的實驗版本。")
    return {
        "schema_version": "stage-two-run.v1",
        "inputs_fingerprint": fingerprint([asdict(item) for item in inputs]),
        "prompts_fingerprint": fingerprint(prompt_manifest()),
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

    def run_case(self, item: InputCase, variants: tuple[str, ...]) -> None:
        case = item.case
        pending = []
        for variant in variants:
            cached = self.checkpoint.read(case.key, variant)
            if cached is None or (self.retry_api_errors and cached["status"] == "api_error"):
                pending.append(variant)
        if not pending:
            return
        if case.match_status != "matched":
            for variant in pending:
                self._record(item, variant, status="review_required", error=case.error_message)
            return

        reference = self._reference(item)
        if not reference.title:
            for variant in pending:
                self._record(item, variant, reference, status="missing_title",
                             error=reference.note or "查無可用篇名")
            return

        jev_variants = [variant for variant in pending if variant.startswith("jev-")]
        if jev_variants:
            self._run_jev(item, reference, jev_variants)
        if "llm-direct" in pending:
            result = self.models.llm(case.claim_text, reference.title)
            self._record(item, "llm-direct", reference, model_result=result)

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
        })
        return reference

    def _evidence(self, item: InputCase, reference: PreparedReference) -> EvidenceSnapshot:
        cached = self.checkpoint.read(item.case.key, "evidence")
        if cached is not None:
            return EvidenceSnapshot(**cached["evidence"])
        started = time.monotonic()
        try:
            evidence = item.evidence or self.provider.retrieve(item.case, reference)
        except Exception as error:
            evidence = EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, fulltext_status="internal_error",
                                        note=f"取證模組未能交回證據（{type(error).__name__}）")
        if evidence.basis == EvidenceBasis.UNAVAILABLE and evidence.fulltext_status != "internal_error":
            evidence = replace(evidence, basis=EvidenceBasis.TITLE, text=reference.title, url=reference.url)
        self.checkpoint.write(item.case.key, "evidence", {
            "evidence": asdict(evidence), "elapsed_seconds": time.monotonic() - started,
        })
        return evidence

    def _run_jev(self, item: InputCase, reference: PreparedReference, variants: list[str]) -> None:
        case = item.case
        q1 = self.checkpoint.read(case.key, "q1")
        if q1 is None or (self.retry_api_errors and q1["status"] == "api_error"):
            q1 = self.models.q1(case.claim_text, reference.title)
            self.checkpoint.write(case.key, "q1", q1)
        if q1["status"] != "completed":
            for variant in variants:
                self._record(item, variant, reference, q1=q1, status="api_error", error=q1.get("error", ""))
            return
        if q1["choice"] == "unrelated":
            for variant in variants:
                self._record(item, variant, reference, q1=q1, status="q1_stopped", label="unsupported")
            return
        evidence = self._evidence(item, reference)
        if evidence.basis == EvidenceBasis.UNAVAILABLE:
            status = "retrieval_error" if evidence.fulltext_status == "internal_error" else "unverifiable"
            for variant in variants:
                self._record(item, variant, reference, q1=q1, evidence=evidence, status=status, error=evidence.note)
            return

        if evidence.basis == EvidenceBasis.TITLE:
            # This legacy fallback has the same input and prompt for all three variants.
            cached = self.checkpoint.read(case.key, "title_fallback")
            result = cached["model_result"] if cached else None
            if result is None or (self.retry_api_errors and result["status"] == "api_error"):
                result = self.models.q2("jev-v1", case.claim_text, reference.title, evidence.basis, evidence.text)
                self.checkpoint.write(case.key, "title_fallback", {"model_result": result})
            for variant in variants:
                self._record(item, variant, reference, q1=q1, evidence=evidence, model_result=result)
            return
        for variant in variants:
            result = self.models.q2(variant, case.claim_text, reference.title, evidence.basis, evidence.text)
            self._record(item, variant, reference, q1=q1, evidence=evidence, model_result=result)

    def _record(self, item: InputCase, variant: str, reference: PreparedReference | None = None,
                *, q1: dict | None = None, evidence: EvidenceSnapshot | None = None,
                model_result: dict | None = None, status: str = "", error: str = "", label: str | None = None) -> None:
        case = item.case
        evidence_id = None
        if model_result is not None:
            status, label = model_result["status"], model_result.get("label")
            error = model_result.get("error", "")
            if evidence and evidence.basis in {EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT}:
                evidence_id = fingerprint(model_result["input"])
            elif evidence and evidence.basis == EvidenceBasis.TITLE and status == "completed":
                status = "title_only"
        self.checkpoint.write(case.key, variant, {
            "case": asdict(case), "variant": variant, "status": status, "label": label, "error": error,
            "reference": asdict(reference) if reference else None,
            "evidence": asdict(evidence) if evidence else None, "evidence_id": evidence_id,
            "decision_basis": evidence.basis if evidence else (
                EvidenceBasis.TITLE if status == "q1_stopped" or variant == "llm-direct" and model_result else None
            ),
            "q1": q1, "model_result": model_result,
        })


def cost_summary(calls: list[dict]) -> dict:
    known = [call["cost_usd"] for call in calls if call.get("cost_basis") == "api_reported"]
    return {
        "model_calls": len(calls),
        "http_attempts": sum(len(call.get("attempts", ())) for call in calls),
        "known_usd": sum(known),
        "calls_with_cost": len(known),
        "calls_without_live_cost": len(calls) - len(known),
        "simulated_calls": sum(call.get("cost_basis") == "simulated" for call in calls),
        "incomplete_cost": any(
            call.get("cost_basis") not in {"api_reported", "simulated"}
            or len(call.get("attempts", ())) > 1 for call in calls
        ),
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
    "variant", "status", "label", "native_label", "classification_scheme", "raw_score", "score",
    "probabilities", "confidence", "title", "doi", "url", "identity_status", "q1_choice", "q1_probabilities",
    "q1_confidence", "q1_request_id", "basis", "evidence_id", "evidence_sent", "evidence_locations",
    "evidence_source", "evidence_url", "fulltext_status", "abstract_status", "retrieval_status", "evidence_note",
    "model", "prompt_version", "request_id", "raw_response", "elapsed_seconds", "usage", "cost_usd", "cost_basis",
    "error",
)


def _csv_row(record: dict) -> dict:
    case = record["case"]
    output = {name: case[name] for name in _CSV_COLUMNS if name in case}
    output.update({name: record[name] for name in ("variant", "status", "label", "evidence_id", "error")})
    reference, q1, evidence, result = (record.get(name) or {} for name in (
        "reference", "q1", "evidence", "model_result",
    ))
    for name in ("title", "doi", "url", "identity_status"):
        output[name] = reference.get(name)
    for name in ("basis", "fulltext_status", "abstract_status", "retrieval_status"):
        output[name] = evidence.get(name)
    for name in ("native_label", "classification_scheme", "raw_score", "score", "confidence", "prompt_version"):
        output[name] = result.get(name)
    api = result.get("api") or {}
    for name in ("model", "request_id", "elapsed_seconds", "cost_usd", "cost_basis"):
        output[name] = api.get(name)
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


def export_results(output: Path, inputs: list[InputCase], manifest: dict, checkpoint: Checkpoint,
                   *, paused_reason: str = "") -> dict:
    results, fixed, stages = [], [], []
    for item in inputs:
        key = item.case.key
        reference = checkpoint.read(key, "reference")
        evidence = checkpoint.read(key, "evidence")
        if reference and evidence:
            fixed.append({"case": asdict(item.case), "reference": reference["reference"], "evidence": evidence["evidence"]})
        elif item.case.match_status != "matched":
            fixed.append({"case": asdict(item.case)})
        stages.append({
            "document_id": key[0], "pair_id": key[1], "reference": reference, "evidence": evidence,
            "q1": checkpoint.read(key, "q1"),
        })
        for variant in manifest["variants"]:
            record = checkpoint.read(key, variant)
            if record is not None:
                results.append(record)
    calls = checkpoint.calls()
    summary = {
        "expected_results": len(inputs) * len(manifest["variants"]), "saved_results": len(results),
        "active_seconds": checkpoint.active_seconds(), "api": cost_summary(calls), "paused_reason": paused_reason,
    }
    _write_json(output / "results.json", {
        "schema_version": "stage-two-results.v1", "manifest": manifest, "summary": summary,
        "cases": [asdict(item.case) for item in inputs], "stages": stages, "results": results, "api_calls": calls,
    })
    _write_json(output / "evidence.json", {"schema_version": "stage-two-evidence.v1", "cases": fixed})
    _write_json(output / "prompts.json", prompt_manifest())
    write_csv(output / "results.csv", _CSV_COLUMNS, (_csv_row(record) for record in results))
    return summary
