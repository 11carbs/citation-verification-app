"""Compare predictions with reviewed labels for full sources or frozen evidence."""

from __future__ import annotations

from collections import Counter
import csv
import json
from pathlib import Path
from statistics import fmean

from src.stage_two_inputs import PreparedReference, fingerprint
from src.stage_two_models import COMMON_LABELS, FOUR_TO_COMMON
from src.stage_two_run import _write_json, cost_summary, write_csv


GOLD_COLUMNS = (
    "target", "document_id", "pair_id", "ref_id", "evidence_id", "claim_text", "reference",
    "source_identity", "source_version", "source_identity_state", "annotation_fingerprint",
    "human_label", "label_basis", "human_evidence", "evidence_location", "annotator", "reviewed",
    "unverifiable_reason",
)
HUMAN_LABELS = frozenset((*COMMON_LABELS, *FOUR_TO_COMMON, "unverifiable"))


class GoldLabels(dict):
    def __init__(self) -> None:
        super().__init__()
        self.rejected: list[dict] = []


def read_results(path: Path) -> dict:
    result = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(result, dict) or result.get("schema_version") != "stage-two-results.v1":
        raise ValueError("評估輸入須為 stage-two-results.v1。")
    if (not isinstance(result.get("manifest"), dict) or not isinstance(result.get("summary"), dict)
            or not all(isinstance(result.get(name), list) for name in ("cases", "results", "stages"))):
        raise ValueError("評估輸入缺少必要欄位。")
    try:
        cases = {_case_key(case): case for case in result["cases"]}
        records = {(row["variant"], *_case_key(row["case"])) for row in result["results"]}
        if (len(cases) != len(result["cases"]) or len(records) != len(result["results"])
                or any(row["case"] != cases[_case_key(row["case"])] or row["variant"] not in result["manifest"]["variants"]
                       for row in result["results"])):
            raise ValueError("評估結果有重複或互相矛盾的配對。")
    except (TypeError, KeyError) as error:
        raise ValueError("評估結果的案例、方法或書目欄位不符。") from error
    return result


def _case_key(case: dict) -> tuple[str, str]:
    return case["document_id"], case["pair_id"]


def annotation_rows(run: dict) -> list[dict]:
    rows = {}
    references = {}
    for stage in run.get("stages", []):
        state = (stage.get("reference") or {}).get("reference")
        if state:
            references[_case_key(stage)] = PreparedReference(**state)
    for case in run["cases"]:
        key = _case_key(case)
        prepared = references.get(key)
        row = {
            "target": "full_source", "document_id": case["document_id"], "pair_id": case["pair_id"],
            "ref_id": case["ref_id"], "claim_text": case["claim_text"], "reference": case["ref_raw"],
            "source_identity": prepared.source_identity if prepared else "",
            "source_version": prepared.version if prepared else "",
            "source_identity_state": prepared.identity_state if prepared else "unchecked",
        }
        row["annotation_fingerprint"] = fingerprint(row)
        rows[(*key, "")] = row
    for record in run["results"]:
        if not record["evidence_id"]:
            continue
        case = record["case"]
        key = (*_case_key(case), record["evidence_id"])
        rows[key] = {
            **rows[(*_case_key(case), "")], "target": "model_evidence", "evidence_id": record["evidence_id"],
            "annotation_fingerprint": fingerprint([rows[(*_case_key(case), "")]["annotation_fingerprint"],
                                                   record["evidence_id"]]),
            "human_evidence": record["model_result"]["input"]["evidence"],
            "evidence_location": json.dumps(record["evidence"]["locations"], ensure_ascii=False),
        }
    return [rows[key] for key in sorted(rows)]


def load_gold(path: Path, run: dict) -> dict:
    allowed = {(r["target"], r["document_id"], r["pair_id"], r.get("evidence_id", "")): r
               for r in annotation_rows(run)}
    labels = GoldLabels()
    seen = set()
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if not set(GOLD_COLUMNS).issubset(reader.fieldnames or ()):
            raise ValueError("人工標註 CSV 欄位不足，請使用 annotation template。")
        for line, row in enumerate(reader, 2):
            key = tuple((row[name] or "").strip() for name in ("target", "document_id", "pair_id", "evidence_id"))
            target = allowed.get(key)
            immutable = ("ref_id", "claim_text", "reference", "source_identity", "source_version",
                         "source_identity_state", "annotation_fingerprint")
            changed = [field for field in immutable if target and row[field] != target[field]]
            reason = ""
            if key in seen:
                labels.pop(key, None)
                reason = "duplicate_gold"
            elif target is None:
                reason = "case_or_evidence_version_changed"
            elif changed:
                reason = "annotation_binding_changed"
            seen.add(key)
            if reason:
                labels.rejected.append({"line": line, "target": key[0], "document_id": key[1],
                                        "pair_id": key[2], "evidence_id": key[3], "reason": reason,
                                        "changed_fields": changed})
                continue
            label = (row["human_label"] or "").strip()
            reviewed = (row["reviewed"] or "").strip().casefold() in {"true", "yes", "1", "是"}
            if label and label not in HUMAN_LABELS:
                raise ValueError(f"人工標註第 {line} 列的人工作答無效。")
            if reviewed and (not label or not (row["annotator"] or "").strip()):
                raise ValueError(f"人工標註第 {line} 列已複核，但缺少標籤或標註者。")
            if reviewed and label == "unverifiable" and not (row["unverifiable_reason"] or "").strip():
                raise ValueError(f"人工標註第 {line} 列需填寫無法查證原因。")
            if reviewed and label != "unverifiable" and not (row["label_basis"] or "").strip():
                raise ValueError(f"人工標註第 {line} 列需填寫人工判斷依據。")
            if (reviewed and label != "unverifiable" and not run["manifest"]["simulated"]
                    and (target["source_identity_state"] != "checked" or not target["source_version"])):
                labels.rejected.append({"line": line, "target": key[0], "document_id": key[1],
                                        "pair_id": key[2], "evidence_id": key[3],
                                        "reason": "source_identity_or_version_unverified", "changed_fields": []})
                continue
            labels[key] = {**row, "human_label": label, "reviewed": reviewed}
    return labels


def _common(label: str) -> str:
    return FOUR_TO_COMMON.get(label, label)


def metrics(examples: list[tuple[str, str]], labels: tuple[str, ...]) -> dict:
    matrix = {actual: dict.fromkeys(labels, 0) for actual in labels}
    for actual, predicted in examples:
        matrix[actual][predicted] += 1
    classes = {}
    for label in labels:
        true_positive = matrix[label][label]
        actual_count = sum(matrix[label].values())
        predicted_count = sum(matrix[actual][label] for actual in labels)
        precision = true_positive / predicted_count if predicted_count else 0.0
        recall = true_positive / actual_count if actual_count else 0.0
        classes[label] = {
            "support": actual_count, "predicted": predicted_count,
            "precision": precision, "recall": recall,
            "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0,
        }
    aggregate = {f"macro_{metric}": fmean(row[metric] for row in classes.values()) if examples else None
                 for metric in ("precision", "recall", "f1")}
    return {
        "evaluated": len(examples), "matrix": matrix, "classes": classes, **aggregate,
        "accuracy": sum(matrix[label][label] for label in labels) / len(examples) if examples else None,
    }


def _one_evaluation(run: dict, gold: dict, variant: str, target: str, include_title_only: bool) -> tuple[dict, list[dict]]:
    by_case = {_case_key(record["case"]): record for record in run["results"] if record["variant"] == variant}
    common, native, joined = [], [], []
    reasons = Counter()
    statuses = Counter()
    non_native = Counter()
    timings = []
    valid_gold = correct = 0
    rejected_cases = {(row["target"], row["document_id"], row["pair_id"])
                      for row in getattr(gold, "rejected", [])}
    for case in run["cases"]:
        key = _case_key(case)
        record = by_case.get(key, {})
        status = record.get("status", "pending")
        prediction = record.get("label") if status != "identity_conflict" else None
        result = record.get("model_result") or {}
        actual = None
        evidence_id = record.get("evidence_id") or ""
        reason = ""
        statuses[status] += 1
        api = result.get("api") or {}
        if type(api.get("elapsed_seconds")) in (int, float):
            timings.append((api.get("trace_id", ""), api["elapsed_seconds"]))
        if target == "model_evidence" and not evidence_id:
            reason = "no_content_evidence_sent"
        else:
            window = evidence_id if target == "model_evidence" else ""
            human = gold.get((target, *key, window))
            if not human and (target, *key) in rejected_cases:
                reason = "incompatible_gold"
            elif not human or not human["reviewed"]:
                reason = "human_label_pending"
            elif human["human_label"] == "unverifiable":
                actual = "unverifiable"
                reason = "human_unverifiable"
            else:
                actual = human["human_label"]
                valid_gold += 1
                if status == "title_only" and not include_title_only:
                    reason = "title_only_separate"
                elif (not run["manifest"]["simulated"] and record.get("evidence")
                      and record["evidence"].get("basis") in ("全文", "摘要")
                      and record["evidence"].get("identity_status") != "linked_to_checked_reference"
                      and prediction in COMMON_LABELS):
                    reason = "evidence_identity_unverified"
                elif prediction not in COMMON_LABELS:
                    reason = status
                else:
                    common.append((_common(actual), prediction))
                    correct += (_common(actual) == prediction)
                    if variant in ("jev-v2", "jev-v3"):
                        if actual not in FOUR_TO_COMMON:
                            non_native["human_label_has_no_four_way_equivalent"] += 1
                        elif result.get("classification_scheme") != "four_choices":
                            non_native["no_four_way_model_prediction"] += 1
                        else:
                            native.append((actual, result["native_label"]))
        if reason:
            reasons[reason] += 1
        joined.append({
            "target": target, "variant": variant, "document_id": key[0], "pair_id": key[1],
            "ref_id": case["ref_id"], "evidence_id": evidence_id, "human_label": actual,
            "status": status, "prediction": prediction, "native_prediction": result.get("native_label"),
            "reason": reason, "correct": None if reason else (_common(actual) == prediction),
        })
    total = len(run["cases"])
    times = list(dict(timings).values())
    distinct_calls = [call for call in run.get("api_calls", ()) if call["step"] == variant]
    unavailable_statuses = ("review_required", "missing_title", "unverifiable", "title_only",
                            "retrieval_error", "identity_conflict", "snapshot_unverified", "input_limit")
    unavailable = sum(statuses[s] for s in unavailable_statuses) + reasons["evidence_identity_unverified"]
    report = {
        "total": total, "status_counts": dict(statuses), "excluded_from_matrix": dict(reasons),
        "with_reviewed_usable_gold": valid_gold, "predictions_with_label": sum(
            row.get("label") in COMMON_LABELS for row in by_case.values()
        ),
        "unverifiable_rate": unavailable / total if total else None,
        "unverifiable_counts": {status: statuses[status] for status in unavailable_statuses},
        "unverified_content_count": reasons["evidence_identity_unverified"],
        "reviewed_gold_without_scored_prediction": valid_gold - len(common),
        "pending_rate": statuses["pending"] / total if total else None,
        "api_error_rate": statuses["api_error"] / total if total else None,
        "coverage_of_reviewed_usable_gold": len(common) / valid_gold if valid_gold else None,
        "correct_per_reviewed_usable_gold": correct / valid_gold if valid_gold else None,
        "mean_model_call_seconds": fmean(times) if times else None,
        "model_call_seconds_on_final_rows": sum(times),
        "exclusive_api_cost": cost_summary(distinct_calls),
        "common_three_way": metrics(common, COMMON_LABELS),
    }
    if variant in ("jev-v2", "jev-v3"):
        report["original_four_way"] = metrics(native, tuple(FOUR_TO_COMMON))
        report["four_way_exclusion_within_common_denominator"] = dict(non_native)
    return report, joined


def evaluate(run: dict, gold: dict, *, include_title_only: bool = False) -> tuple[dict, list[dict]]:
    report = {
        "simulated": run["manifest"]["simulated"],
        "active_seconds": run["summary"]["active_seconds"],
        "efficiency": run["summary"].get("efficiency"),
        "total_api_cost": cost_summary(run.get("api_calls", [])),
        "shared_q1_api_cost": cost_summary([call for call in run.get("api_calls", []) if call["step"] == "q1"]),
        "shared_title_fallback_api_cost": cost_summary([
            call for call in run.get("api_calls", []) if call["step"] == "title_fallback"
        ]),
        "include_title_only_in_full_source_matrix": include_title_only,
        "full_source": {},
        "model_evidence": {},
        "paired_common_three_way": {},
        "rejected_gold": getattr(gold, "rejected", []),
    }
    all_rows = []
    for target in ("full_source", "model_evidence"):
        scored_by_variant = {}
        for variant in run["manifest"]["variants"]:
            if variant == "llm-direct" and target == "model_evidence":
                continue
            report[target][variant], rows = _one_evaluation(run, gold, variant, target, include_title_only)
            all_rows.extend(rows)
            scored_by_variant[variant] = {
                (row["document_id"], row["pair_id"]): (_common(row["human_label"]), row["prediction"])
                for row in rows if not row["reason"]
            }
        if scored_by_variant:
            shared_keys = set.intersection(*(set(items) for items in scored_by_variant.values()))
            report["paired_common_three_way"][target] = {
                variant: metrics([items[key] for key in sorted(shared_keys)], COMMON_LABELS)
                for variant, items in scored_by_variant.items()
            }
    return report, all_rows


def write_evaluation(output: Path, report: dict, rows: list[dict]) -> None:
    output.mkdir(parents=True, exist_ok=True)
    _write_json(output / "evaluation.json", report)
    write_csv(output / "evaluation_rows.csv",
              ("target", "variant", "document_id", "pair_id", "ref_id", "evidence_id", "human_label",
               "status", "prediction", "native_prediction", "reason", "correct"), rows)
    details = []
    for target in ("full_source", "model_evidence"):
        for variant, result in report[target].items():
            for scheme in ("common_three_way", "original_four_way"):
                matrix = result.get(scheme, {}).get("matrix", {})
                details.extend({"target": target, "variant": variant, "scheme": scheme,
                                "actual": actual, "predicted": predicted, "count": count}
                               for actual, columns in matrix.items() for predicted, count in columns.items())
    write_csv(output / "confusion_matrices.csv", ("target", "variant", "scheme", "actual", "predicted", "count"), details)


def compare_independent(runs: list[dict]) -> dict:
    fields = ("runtime", "models", "prompts_fingerprint", "inputs_fingerprint", "simulated", "evidence_rules")
    manifest = runs[0]["manifest"]
    results = {}
    snapshots = {}
    for run in runs:
        summary, current = run["summary"], run["manifest"]
        efficiency = summary.get("efficiency") or {}
        if any(current.get(name) != manifest.get(name) for name in fields):
            raise ValueError("獨立量測必須使用相同資料、程式、模型和 Prompt。")
        if (efficiency.get("execution_mode") != "independent" or len(current["variants"]) != 1
                or summary.get("paused_reason") or summary["expected_results"] != summary["saved_results"]):
            raise ValueError("請提供已執行完畢的獨立方法結果。")
        variant = current["variants"][0]
        profile = efficiency["cache_profile_requested"]
        group = results.setdefault(profile, {})
        if variant in group:
            raise ValueError("同一快取設定的獨立結果有重複方法。")
        group[variant] = {"efficiency": efficiency,
                          "statuses": dict(Counter(row["status"] for row in run["results"])),
                          "served_models": sorted({call["model"] for call in run.get("api_calls", [])
                                                   if call.get("model")})}
        if variant != "llm-direct":
            for row in run["results"]:
                key = (profile, *_case_key(row["case"]))
                if row.get("evidence_id"):
                    snapshots.setdefault(key, set()).add(row["evidence_id"])
    drift = [{"cache_profile": key[0], "document_id": key[1], "pair_id": key[2]}
             for key, identities in sorted(snapshots.items()) if len(identities) > 1]
    return {"measurement": "independent", "simulated": manifest["simulated"], "by_cache_profile": results,
            "evidence_differences_between_jev_runs": drift}
