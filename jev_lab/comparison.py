"""Report the LOCARD all-citations-correct assumption across the nine presets."""
from collections import Counter


NOUL_TO_ACCURACY = {"supported": "accurate", "uncertain": "minor_error", "unsupported": "major_error"}
ASSUMPTION = "假設 LOCARD 每一筆引用都正確。比例以已有該項判定的配對為分母，未判定配對另列。此結果未經人工標註驗證。"
MAPPING = "V1／V2／V4／V6 的 supported、uncertain、unsupported 依序換算為 accurate、minor_error、major_error。"
METRICS = (
    ("three_class", "accurate", ("accurate", "minor_error", "major_error")),
    ("strict_binary", "correct", ("correct", "suspected_error")),
    ("lenient_binary", "acceptable", ("acceptable", "major_error")),
)


def _labels(row):
    original = row["label"]
    if not original:
        return None, None, None
    if row["group_id"] == "preset-v8":
        return None, original, None
    if row["group_id"] == "preset-v9":
        return None, None, original
    three = NOUL_TO_ACCURACY[original] if row["kind"] == "noul" else original
    strict = "correct" if three == "accurate" else "suspected_error"
    lenient = "major_error" if three == "major_error" else "acceptable"
    return three, strict, lenient


def with_comparison(report):
    rows = [{**row, **dict(zip((metric[0] for metric in METRICS), _labels(row)))}
            for row in report["results"]]
    summary = []
    for setting in report["settings"]:
        group_id = setting["id"]
        own = [row for row in rows if row["group_id"] == group_id]
        scores = []
        for metric, positive, options in METRICS:
            if group_id == "preset-v8" and metric != "strict_binary":
                continue
            if group_id == "preset-v9" and metric != "lenient_binary":
                continue
            counts = Counter(row[metric] for row in own if row[metric] is not None)
            judged = sum(counts.values())
            scores.append({"metric": metric, "counts": {key: counts[key] for key in options},
                           "assumed_correct": counts[positive], "judged": judged,
                           "not_judged": len(own) - judged, "total": len(own),
                           "assumed_correct_ratio": counts[positive] / judged if judged else None})
        summary.append({"group_id": group_id, "group_name": setting["name"], "metrics": scores})
    return {**report, "results": rows,
            "comparison": {"assumption": ASSUMPTION, "noul_mapping": MAPPING, "groups": summary}}
