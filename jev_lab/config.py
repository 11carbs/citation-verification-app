from dataclasses import dataclass, field
import math

from src.stage_two_models import prompt_manifest
from jev_lab import presets


BASELINE_ID = "jev-v1"
INPUT_FIELDS = ("claim", "evidence", "evidence_type", "verified_source_title")


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    prompt: str = ""
    kind: str = "noul"
    fields: tuple[str, ...] = INPUT_FIELDS
    criteria: dict[str, str] = field(default_factory=dict)
    lower: float = 0.4
    upper: float = 0.7
    confidence_min: float = 0.0

    def __post_init__(self):
        if self.kind not in {"noul", "choice"}:
            raise ValueError("題型必須為 Noul 或 Choice。")
        if not self.fields or len(set(self.fields)) != len(self.fields) or set(self.fields) - set(INPUT_FIELDS):
            raise ValueError("請選擇至少一個不重複的有效輸入欄位。")
        if not all(type(v) in (int, float) and math.isfinite(v) and 0 <= v <= 1
                   for v in (self.lower, self.upper, self.confidence_min)) or self.lower >= self.upper:
            raise ValueError("門檻須介於 0 與 1，且低門檻須小於高門檻。")
        if self.kind == "choice" and (
            len(self.criteria) not in (2, 3)
            or not all(isinstance(k, str) and k.strip() and k == k.strip()
                       and isinstance(v, str) and v.strip() for k, v in self.criteria.items())
        ):
            raise ValueError("Choice 須提供二或三個不重複的選項與定義。")

    @property
    def baseline(self):
        return self.id == BASELINE_ID

    def question(self):
        if self.baseline:
            return prompt_manifest()[BASELINE_ID]
        if not self.prompt.strip():
            raise ValueError(f"{self.name} 尚未填寫 Prompt。")
        question = {"type": self.kind, "instructions": self.prompt}
        if self.kind == "choice":
            question["criteria"] = self.criteria
        return question


def defaults():
    two = ("claim", "evidence")
    return [
        Group(BASELINE_ID, "V1 正式 jev-v1（唯讀基準）", prompt_manifest()[BASELINE_ID]["instructions"]),
        Group("preset-v2", "V2 極簡 Noul", presets.MINIMAL_NOUL),
        Group("preset-v3", "V3 極簡 Choice", presets.MINIMAL_CHOICE, "choice",
              criteria=dict(presets.MINIMAL_CRITERIA)),
        Group("preset-v4", "V4 極簡 Noul，減少輸入", presets.MINIMAL_NOUL, fields=two),
        Group("preset-v5", "V5 極簡 Choice，減少輸入", presets.MINIMAL_CHOICE, "choice", two,
              dict(presets.MINIMAL_CRITERIA)),
        Group("preset-v6", "V6 改良 Noul", presets.IMPROVED_NOUL, fields=two),
        Group("preset-v7", "V7 詳細規範 Choice", presets.DETAILED_CHOICE, "choice", two,
              dict(presets.DETAILED_CRITERIA)),
        Group("preset-v8", "V8 直接嚴格二分類", presets.BINARY_CHOICE, "choice", two,
              dict(presets.STRICT_CRITERIA)),
        Group("preset-v9", "V9 直接寬鬆二分類", presets.BINARY_CHOICE, "choice", two,
              dict(presets.LENIENT_CRITERIA)),
    ]


def classify(group, response):
    if response.get("status") != "completed":
        return None
    if group.baseline:
        return response["label"]
    if group.kind == "choice":
        confidence = response.get("confidence")
        if group.confidence_min and (confidence is None or confidence < group.confidence_min):
            return None
        return response["native_label"]
    score = response["raw_score"]
    if score >= group.upper:
        return "supported"
    return "uncertain" if score >= group.lower else "unsupported"
