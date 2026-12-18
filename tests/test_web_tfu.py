import csv
from io import StringIO
from types import SimpleNamespace

import pytest

from src.adapters import ReferenceLookupResult
from src.fulltext_sources import FullTextResult, FullTextStatus
from src.result_table import build_result_rows, rows_to_csv_bytes
from src.results_dashboard import classify_results
from src.schemas import SourceStatus
from src.stage_two_inputs import PreparedReference
from src.stage_two_models import ApiResponse, WEB_JEV, TFU_QUESTION
from src.stage_two_web import run_web_review, UploadEvidenceProvider
from test_stage_two_web import multi_citation_bundle


@pytest.mark.parametrize("choice,expected", [
    ("T", "支持"), ("F", "不支持"), ("U", "資訊不足"), ("unknown", "無法查核"),
    ("unverified", "無法查核"), ("limit", "資訊不足"),
])
def test_direct_choice_with_unrelated_title(monkeypatch, tmp_path, choice, expected):
    bundle = multi_citation_bundle()
    claim = bundle["ready_pairs"][0]["claim_text"]
    verified = choice != "unverified"
    full = "Article " * 12000 + "last line"
    summary = "Summary " * 500 + "last sentence"
    seen = []
    ref = PreparedReference("Source paper", identity_status="verified" if verified else "unverified")
    monkeypatch.setattr(UploadEvidenceProvider, "prepare", lambda *_: ref)
    monkeypatch.setattr(UploadEvidenceProvider, "_fetch_fulltext",
                        lambda *_: FullTextResult(FullTextStatus.GOT_FULL_TEXT, full))
    lookup = SimpleNamespace(lookup_with_metadata=lambda pair, meta: ReferenceLookupResult(
        pair.ref_number, ref.title, abstract=summary, source_status=SourceStatus.GOT_ABSTRACT))
    monkeypatch.setattr("src.stage_two_web.EvidenceResolver.from_keys",
                        lambda **kw: SimpleNamespace(fulltext=SimpleNamespace(downloader=None), lookup=lookup))

    def post(self, endpoint, body):
        name, question = next(iter(body["questions"].items()))
        assert body["state"]["claim"] == claim
        if name == "title_relevance":
            answer = {"type": "choice", "choice": "unrelated", "confidence": 1,
                      "probabilities": {"unrelated": 1, "uncertain": 0, "related": 0}}
        else:
            assert question == TFU_QUESTION and set(question["criteria"]) == set("TFU")
            seen.append(body["state"]["evidence"])
            if choice == "limit" and len(seen) == 1:
                return ApiResponse({"error": {"code": "max_tokens_exceeded"}}, {})
            answer = {"type": "choice", "choice": "U" if choice == "limit" else choice,
                      "confidence": 0.01, "probabilities": {"T": .33, "F": .33, "U": .34}}
        return ApiResponse({"answers": {name: answer}}, {"model": "fixture", "request_id": name})

    monkeypatch.setattr("src.stage_two_models.OpenRouterTransport.__call__", post)
    args = (bundle, (WEB_JEV,), 1, tmp_path, {"OPENROUTER_API_KEY": "mock"})
    result, _ = run_web_review(*args, simulated=False)
    run_web_review(*args, simulated=False)
    assert seen == ([] if not verified else [full, summary] if choice == "limit" else [full])
    records = result["results"]
    outcomes = classify_results(records, WEB_JEV)
    data = rows_to_csv_bytes(build_result_rows(records, WEB_JEV, outcomes))
    [row] = csv.DictReader(StringIO(data.decode("utf-8-sig")))
    assert row["判斷結果"] == expected and "分數" not in row
    assert row["篇名相關性"] == "不相關"
    if not verified:
        assert row["來源文字"] == "" and row["原因"]
    if choice == "limit":
        assert row["來源文字"] == summary and row["依據"] == "摘要"
