"""Compare uploaded sources against an immutable Jev Lab batch."""
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, replace
from hashlib import sha256
import json
from pathlib import Path
import re
import time
from types import SimpleNamespace

import pymupdf

from src.abstract_sources import doi_value
from src.fulltext_sources import FullTextFetcher, FullTextResult, FullTextStatus, ManualUpload, _pymupdf_lock
from src.hybrid_retrieval import VERSION
from src.jev_adapter import DEFAULT_MODEL
from src.reference_lookup import title_similarity
from src.reference_metadata import _ARXIV_RE, _DOI_RE
from src.schemas import EvidenceBasis
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, PreparedReference, fingerprint, snapshot_binding
from src.stage_two_models import BudgetExhausted
from src.stage_two_run import _runtime, _write_json, cost_summary
from src.stage_two_web import _matches_front_matter

from jev_lab.config import classify, defaults
from jev_lab.runner import LabRequests, _audited_transport, _project, _state, _step, lab_checkpoint, run_lab_q2


MAX_UPLOAD_BYTES = 50 * 1024 * 1024
FULL_TEXT = EvidenceBasis.FULL_TEXT.value
UNFINISHED = {"pending_preparation", "pending_q2", "not_run"}
ELIGIBLE_A = {"completed", "title_only", "unverifiable", "identity_unverified", "retrieval_error",
              "api_error", "request_unknown"}


def _read_reference(snapshot):
    ref = snapshot.get("reference") or {}
    return PreparedReference(**{key: value for key, value in ref.items() if key in PreparedReference.__dataclass_fields__})


def _has_fulltext(snapshot):
    evidence = snapshot.get("evidence") or {}
    return evidence.get("basis") == FULL_TEXT or evidence.get("fulltext_status") == "got_full_text"


@dataclass(frozen=True)
class FrozenBatch:
    report: dict
    digest: str
    snapshots: dict
    references: dict
    rows: dict
    groups: dict
    actual_model: str | None

    @classmethod
    def read(cls, data):
        try:
            report = json.loads(data)
            if report["schema_version"] != "jev-lab.v1" or not isinstance(report["preparation"]["simulated"], bool):
                raise ValueError
            if report["preparation"]["models"]["jev"] != DEFAULT_MODEL:
                raise ValueError
            snapshots = {}
            references = defaultdict(list)
            for snapshot in report["snapshots"]:
                case = CitationCase(**snapshot["case"])
                if case.key in snapshots:
                    raise ValueError
                if snapshot.get("evidence") and snapshot.get("reference"):
                    binding = snapshot_binding(case, _read_reference(snapshot), EvidenceSnapshot(**snapshot["evidence"]))
                    if binding != snapshot.get("binding") or fingerprint(binding) != snapshot.get("evidence_id"):
                        raise ValueError
                snapshots[case.key] = snapshot
                if case.ref_id:
                    references[(case.document_id, case.ref_id)].append(snapshot)
            rows = {}
            for row in report["results"]:
                key = row["document_id"], row["pair_id"]
                snapshot = snapshots[key]
                binding = row["group_id"], key
                if (binding in rows or row["claim"] != snapshot["case"]["claim_text"]
                        or row["ref_id"] != snapshot["case"]["ref_id"]
                        or row.get("evidence_id") != snapshot.get("evidence_id")):
                    raise ValueError
                rows[binding] = row
            groups = {}
            presets = {group.id: group for group in defaults()}
            for item in report["settings"]:
                group = presets.get(item["id"])
                if group and _same_setting(item, group) and all((group.id, key) in rows for key in snapshots):
                    if any(rows[group.id, key]["status"] in UNFINISHED for key in snapshots):
                        continue
                    groups[group.id] = group
            if not snapshots or not groups:
                raise ValueError
            resolved = {call.get("returned_model") for call in report["api_calls"]
                        if call.get("cost_basis") != "simulated" and call.get("returned_model")
                        and call.get("requested_model") == DEFAULT_MODEL}
            actual = next(iter(resolved)) if len(resolved) == 1 else None
        except (TypeError, KeyError, ValueError, AttributeError) as error:
            raise ValueError("請選擇已完成、含凍結證據且至少有一個相符 V1～V9 設定的 Jev Lab JSON。") from error
        return cls(report, sha256(data).hexdigest(), snapshots, dict(references), rows, groups, actual)


def _same_setting(saved, group):
    fields = ("kind", "lower", "upper", "confidence_min")
    return (all(saved.get(key) == getattr(group, key) for key in fields)
            and saved.get("fields") == list(group.fields)
            and saved.get("choice_order") == list(group.criteria)
            and saved.get("question") == group.question())


@dataclass(frozen=True)
class ConvertedUpload:
    name: str
    digest: str
    fulltext: FullTextResult
    title_candidates: tuple[str, ...]
    dois: tuple[str, ...]
    arxiv_ids: tuple[str, ...]


def _first_page_identity(data):
    """Collect visible title candidates and identifiers without inspecting later pages."""
    try:
        with _pymupdf_lock(), pymupdf.open(stream=data, filetype="pdf") as pdf:
            text = pdf[0].get_text()[:30_000]
    except (ValueError, RuntimeError, IndexError):
        return (), (), ()
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    end = next((index for index, line in enumerate(lines) if re.fullmatch(
        r"(?:\d+\.?\s+)?(?:references|bibliography|works cited)", line.casefold())), len(lines))
    opening = lines[:min(end, 60)]
    titles = tuple(dict.fromkeys(
        " ".join(opening[start:start + length])
        for start in range(len(opening)) for length in range(1, min(4, len(opening) - start) + 1)
    ))
    first_page = "\n".join(lines[:end])
    dois = tuple(sorted({doi_value(match[1]) for match in _DOI_RE.finditer(first_page)} - {""}))
    arxiv_ids = tuple(sorted({match["id"].casefold() for match in _ARXIV_RE.finditer(first_page)}))
    return titles, dois, arxiv_ids


def inspect_pdf(name, data):
    identifier = sha256(data).hexdigest()
    if (Path(name).suffix.casefold() != ".pdf" or not data[:1024].lstrip().startswith(b"%PDF")
            or len(data) > MAX_UPLOAD_BYTES):
        result = FullTextResult(FullTextStatus.CONVERT_FAILED, note="檔案須為 50 MB 以下的有效 PDF。")
    else:
        result = ManualUpload(name, data).fetch_with(FullTextFetcher())
    return ConvertedUpload(name, identifier, result, *(_first_page_identity(data) if result.ok else ((), (), ())))


def _matches(upload, snapshot):
    reference = _read_reference(snapshot)
    if not upload.fulltext.ok or reference.identity_state != "checked" or not upload.title_candidates:
        return False
    # Ambiguous first-page identifiers require a different copy for this comparison.
    if ((reference.doi and len(upload.dois) != 1) or
            (reference.arxiv_id and len(upload.arxiv_ids) != 1)):
        return False
    title = max(upload.title_candidates, key=lambda candidate: title_similarity(candidate, reference.title))
    identifiers = [f"DOI: {doi}" for doi in upload.dois if reference.doi]
    identifiers.extend(f"arXiv:{item}" for item in upload.arxiv_ids if reference.arxiv_id)
    return _matches_front_matter("\n".join([title, *identifiers]), reference)


def matching_references(batch, upload):
    return [key for key, snapshots in batch.references.items()
            if any(_matches(upload, snapshot) for snapshot in snapshots)]


class FrozenSourceProvider(LegacyEvidenceProvider):
    """Use the formal selection path with no automatic lookup or disk cache."""

    def __init__(self, fulltext, retriever=None, private_scope=""):
        super().__init__(SimpleNamespace(fulltext=None, lookup=self), retriever=retriever,
                         private_scope=private_scope)
        self.fulltext = fulltext

    def _fetch_fulltext(self, meta, case, reference):
        # The existing first-page matcher requires this exact arXiv version when pinned.
        url = f"https://arxiv.org/abs/{reference.arxiv_id}" if reference.arxiv_id else ""
        return replace(self.fulltext, resolved_url=url)

    def lookup_with_metadata(self, *args, **kwargs):
        return None


def _select(snapshot, upload, allow_existing, retriever=None, scope="", attempts=None):
    case = CitationCase(**snapshot["case"])
    q1 = snapshot.get("q1") or {}
    if case.match_status != "matched" or q1.get("status") != "completed" or q1.get("choice") not in {"related", "uncertain"}:
        return None, "原配對或 Q1 未通過，沿用原結果。"
    if not allow_existing and _has_fulltext(snapshot):
        return None, "原批次已取得全文，預設沿用原結果。"
    reference = _read_reference(snapshot)
    if not _matches(upload, snapshot):
        return None, "PDF 首頁的篇名、DOI／arXiv 版次未與已核實書目吻合。"
    calls = []
    if attempts is None:
        attempts = []
    try:
        result = FrozenSourceProvider(upload.fulltext, retriever, scope).retrieve(
            case, reference, audit=calls.append,
        )
    except BudgetExhausted as error:
        attempts.append({"key": case.key, "status": "pending_retrieval", "api_calls": calls})
        return None, str(error)
    if result.retrieval:
        attempts.append({"key": case.key, "status": result.retrieval_status, "api_calls": calls,
                         "timing": result.timing, "cache_hits": result.cache_hits, "note": result.note})
    if result.basis != FULL_TEXT or result.identity_status != "linked_to_checked_reference":
        return None, "補件無可採用的全文段落或版次未核實。" + (f" {result.note}" if result.note else "")
    return {**asdict(result), "evidence_id": fingerprint(snapshot_binding(case, reference, result))}, ""


def make_plan(batch, uploads, assignments, *, allow_existing=False, retriever=None, private_scope=""):
    """Apply explicit assignments without changing any frozen records."""
    if _runtime()["code_fingerprint"] != batch.report["preparation"]["runtime"]["code_fingerprint"]:
        raise ValueError("原批次的正式解析／取證程式版本不同，請使用和原批次相同的版本。")
    names = Counter(ref for ref in assignments.values() if ref is not None)
    files, replacement, reasons = [], {}, {}
    for upload in uploads:
        ref = assignments.get(upload.digest)
        entry = {"name": upload.name, "sha256": upload.digest, "reference": ref}
        files.append(entry)
        if not upload.fulltext.ok:
            entry.update(status="failed", reason=upload.fulltext.note or "檔案無法轉為可用全文。")
        elif ref not in batch.references:
            entry.update(status="unassigned", reason="未確認對應書目。")
        elif names[ref] > 1:
            entry.update(status="failed", reason="同一書目有多個補件，請保留一個。")
        else:
            attempts = []
            for snapshot in batch.references[ref]:
                key = snapshot["case"]["document_id"], snapshot["case"]["pair_id"]
                candidate, reason = _select(snapshot, upload, allow_existing, retriever,
                                            private_scope or batch.digest, attempts)
                if candidate and not any(batch.rows[group_id, key]["status"] in ELIGIBLE_A
                                         for group_id in batch.groups):
                    candidate, reason = None, "原配對的查核狀態不允許執行 Q2。"
                if candidate:
                    replacement[key] = candidate
                else:
                    reasons[key] = reason
            succeeded = sum(key in replacement for key in (
                (s["case"]["document_id"], s["case"]["pair_id"]) for s in batch.references[ref]
            ))
            details = [reasons[(s["case"]["document_id"], s["case"]["pair_id"])] for s in batch.references[ref]
                       if (s["case"]["document_id"], s["case"]["pair_id"]) in reasons]
            entry.update(status="accepted" if succeeded else "failed", prepared_pairs=succeeded,
                         reason="；".join(dict.fromkeys(details)))
            if retriever is not None:
                entry.update(retrieval_version=VERSION, retrieval_attempts=attempts)
        if entry["status"] == "failed" and ref in batch.references:
            for snapshot in batch.references[ref]:
                key = snapshot["case"]["document_id"], snapshot["case"]["pair_id"]
                reasons.setdefault(key, entry["reason"])
    return files, replacement, reasons


def _model_state(snap, evidence):
    return _state({"case": snap["case"], "evidence": evidence, "decision_basis": evidence["basis"],
                   "reference": snap["reference"]})


def _judged(row):
    return row["status"] == "completed" and row.get("label") is not None


def require_live_batch(batch):
    if (batch.report["preparation"]["simulated"] or not batch.actual_model
            or batch.actual_model == DEFAULT_MODEL):
        raise ValueError("原批次沒有可核對的實際模型版本，僅能離線演練。")


def run_comparison(root, batch, group_ids, plan, *, simulated, transport=None, allow_existing=False):
    files, replacement, reasons = plan
    groups = [batch.groups[group_id] for group_id in dict.fromkeys(group_ids)]
    if not groups:
        raise ValueError("請勾選至少一組原批次中的實驗設定。")
    if not simulated:
        require_live_batch(batch)
    manifest = {"schema_version": "jev-lab-supplement.v1", "pdf_identity_protocol": 2,
                "frozen_report_sha256": batch.digest,
                "simulated": simulated, "expected_model": batch.actual_model, "allow_existing": allow_existing,
                "files": [{key: value for key, value in file.items() if key != "retrieval_attempts"}
                          for file in files],
                "evidence_ids": sorted([*key, ev["evidence_id"]] for key, ev in replacement.items())}
    path = root / "supplements" / fingerprint(manifest)[:24]
    path.mkdir(parents=True, exist_ok=True)
    records = []
    candidates = []
    for key, snap in batch.snapshots.items():
        evidence = replacement.get(key)
        for group in groups:
            before = batch.rows[group.id, key]
            issue = reasons.get(key, "未補傳此篇文獻，沿用原結果。")
            record = {"document_id": key[0], "pair_id": key[1], "ref_id": before["ref_id"],
                      "claim": before["claim"], "reference_title": before["reference_title"],
                      "group_id": group.id, "before": before, "after": before, "q1": snap.get("q1"),
                      "evidence_before": snap.get("evidence"), "evidence_after": snap.get("evidence"),
                      "supplement_evidence": evidence, "status": "preserved", "reason": issue,
                      "classification_changed": None, "coverage_improved": False}
            records.append(record)
            if not evidence:
                continue
            if before["status"] not in ELIGIBLE_A:
                record["reason"] = "原組別的配對未達執行條件，沿用原結果。"
                continue
            state = _model_state(snap, evidence)
            before_model = before.get("model_result") or {}
            if before_model.get("input") == _project(group, state):
                record.update(evidence_after=evidence,
                              after={**before, "evidence_basis": evidence["basis"], "evidence_id": evidence["evidence_id"]},
                              reason="實際模型輸入相同，沿用原判定。")
                continue
            candidates.append((key, group, state, record))
    paused = ""
    sent = _audited_transport(transport) if transport else None
    with lab_checkpoint(path, manifest) as cp:
        for file in files:
            for attempt in file.get("retrieval_attempts", ()):
                for call in attempt["api_calls"]:
                    cp.record_retrieval_call(tuple(attempt["key"]), call)
        requests = LabRequests(path / "q2-requests.sqlite3")
        start = time.monotonic()
        try:
            for key, group, state, record in candidates:
                question = group.question()
                if sent and not paused:
                    try:
                        run_lab_q2(cp, requests, key, group, question, state, sent,
                                   expected_model=None if simulated else batch.actual_model)
                        paused = getattr(transport, "pause_reason", "")
                    except (BudgetExhausted, KeyboardInterrupt) as error:
                        paused = str(error) or "執行中斷，已保存完成項目。"
                step = _step(group, state, question)
                result = (cp.read(key, step) or {}).get("model_result")
                if not result:
                    exists, previous = requests.peek(fingerprint([key, step]))
                    if exists:
                        result = previous or {"status": "request_unknown", "error": "先前請求結果未確認。"}
                if not result or result["status"] != "completed":
                    record.update(status=(result or {}).get("status", "pending_q2"),
                                  reason=(result or {}).get("error", "全文段落已備妥，尚未執行 Q2。"),
                                  q2_attempt=result)
                    if record["status"] == "model_mismatch":
                        paused = record["reason"]
                    continue
                evidence = record["supplement_evidence"]
                before = record["before"]
                after = {**before, "status": "completed", "reason": "", "label": classify(group, result),
                         "model_result": result, "evidence_basis": evidence["basis"],
                         "evidence_id": evidence["evidence_id"], "request_key": fingerprint([key, step]),
                         "request_id": result["api"].get("request_id")}
                record.update(status="rejudged", reason="", after=after, evidence_after=evidence,
                              classification_changed=(before["label"] != after["label"]
                                                      if _judged(before) and _judged(after) else None),
                              coverage_improved=not _judged(before) and _judged(after))
        finally:
            if transport:
                cp.add_session(time.monotonic() - start)
        call_audit = cp.calls()
        summary = {"status_counts": dict(Counter(record["status"] for record in records)),
                   "classification_changed": sum(record["classification_changed"] is True for record in records),
                   "coverage_improved": sum(record["coverage_improved"] for record in records),
                   "api": cost_summary(call_audit), "new_q1_calls": 0, "paused_reason": paused}
        report = {**manifest, "files": files, "settings": [s for s in batch.report["settings"] if s["id"] in group_ids],
                  "frozen_preparation": batch.report["preparation"], "summary": summary,
                  "results": records, "api_calls": call_audit}
        report_path = path / f"comparison-{fingerprint(sorted(group_ids))[:16]}.json"
        _write_json(report_path, report)
    return report
