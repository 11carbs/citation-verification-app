"""Downloads keep each pair identifiable across all experiment configurations."""
import csv
from io import StringIO
import json


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False).encode("utf-8")


def group_json(report, group_id):
    rows = [row for row in report["results"] if row["group_id"] == group_id]
    traces = {(row["model_result"].get("api") or {}).get("trace_id")
              for row in rows if row["model_result"]}
    scoped = {
        **report,
        "settings": [group for group in report["settings"] if group["id"] == group_id],
        "results": rows,
        "api_calls": [call for call in report["api_calls"]
                      if call["step"] == "q1" or call["trace_id"] in traces],
        "summary": {**report["summary"], "scope": "batch"},
    }
    if comparison := report.get("comparison"):
        scoped["comparison"] = {**comparison, "groups": [
            group for group in comparison["groups"] if group["group_id"] == group_id
        ]}
    return json_bytes(scoped)


def group_csv(report, group_id):
    return results_csv(report, group_id)


def results_csv(report, group_id=None):
    settings = {group["id"]: group for group in report["settings"]}
    fields = ("document_id", "pair_id", "ref_id", "group_id", "group_name", "kind", "status",
              "reason", "preparation_note", "original_claim", "claim", "citation_marker",
              "reference_title", "evidence_id", "evidence_basis", "q1_choice", "label",
              "request_key", "request_id", "native_label", "raw_score", "score", "probabilities",
              "confidence", "actual_input", "settings", "requested_model", "returned_model",
              "cost_usd", "elapsed_seconds", "simulated")
    if "comparison" in report:
        fields += ("three_class", "strict_binary", "lenient_binary")
    output = StringIO(newline="")
    writer = csv.DictWriter(output, fields)
    writer.writeheader()
    for row in report["results"]:
        if group_id is not None and row["group_id"] != group_id:
            continue
        model = row["model_result"] or {}
        api = model.get("api") or {}
        entry = {key: row.get(key) for key in fields}
        for key in ("raw_score", "score", "native_label", "confidence"):
            entry[key] = model.get(key)
        for key in ("requested_model", "returned_model", "cost_usd", "elapsed_seconds"):
            entry[key] = api.get(key)
        for key, value in (("actual_input", model.get("input")), ("probabilities", model.get("probabilities")),
                           ("settings", settings[row["group_id"]])):
            entry[key] = json.dumps(value, ensure_ascii=False) if value is not None else ""
        entry["simulated"] = report["preparation"]["simulated"]
        # Keep CSV cells containing uploaded or model-supplied text inert in spreadsheets.
        writer.writerow({
            key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
            else value for key, value in entry.items()
        })
    return output.getvalue().encode("utf-8-sig")


def comparison_csv(report):
    output = StringIO(newline="")
    fields = ["document_id", "pair_id", "ref_id", "group_id", "claim", "reference_title",
              "status", "reason", "classification_changed", "coverage_improved", "simulated", "q1_choice"]
    details = ["input", "evidence", "source", "source_url", "source_basis", "label", "status",
               "raw_score", "score", "confidence", "probabilities"]
    columns = fields + [f"{side}_{detail}" for side in ("before", "after") for detail in details]
    writer = csv.DictWriter(output, columns)
    writer.writeheader()
    for record in report["results"]:
        row = {key: record.get(key) for key in fields}
        row["simulated"] = report["simulated"]
        row["q1_choice"] = (record["q1"] or {}).get("choice")
        for side in ("before", "after"):
            result = record[side]
            snapshot = record["evidence_" + side] or {}
            model = result.get("model_result") or {}
            state = model.get("input") or {}
            row.update({side + "_" + key: model.get(key) for key in ("raw_score", "score", "confidence")})
            row.update({side + "_" + key: result.get(key) for key in ("label", "status")})
            row.update({f"{side}_input": json.dumps(state, ensure_ascii=False) if state else "",
                        f"{side}_evidence": state.get("evidence"), f"{side}_source": snapshot.get("source"),
                        f"{side}_source_url": snapshot.get("url"), f"{side}_source_basis": snapshot.get("basis"),
                        f"{side}_probabilities": json.dumps(model["probabilities"], ensure_ascii=False)
                        if model.get("probabilities") is not None else ""})
        writer.writerow({key: "'" + value if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@"))
                         else value for key, value in row.items()})
    return output.getvalue().encode("utf-8-sig")
