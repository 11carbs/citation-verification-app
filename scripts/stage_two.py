"""CLI for the third person's stage-two experiments."""

from __future__ import annotations

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time
from uuid import uuid4

from src.fulltext_sources import FullTextCache
from src.jev_adapter import DEFAULT_MODEL
from src.method_b import DEFAULT_METHOD_B_MODEL
from src.reference_lookup import RequestsClient, SCHOLAR_REQUEST_SCHEDULE
from src.schemas import EvidenceBasis
from src.source_evidence import EvidenceResolver
from src.stage_two_evaluation import (
    GOLD_COLUMNS, annotation_rows, evaluate, load_gold, read_results, write_evaluation,
)
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import EvidenceSnapshot, PreparedReference, read_inputs, sample_cases
from src.stage_two_models import (
    ApiResponse, BudgetExhausted, OpenRouterTransport, StageTwoModels, VARIANTS, prompt_manifest,
)
from src.stage_two_run import Checkpoint, StageTwoRunner, export_results, make_manifest, write_csv


class OfflineProvider:
    """Allow handoff smoke tests without any bibliographic API or model requests."""

    def prepare(self, case) -> PreparedReference:
        from src.reference_metadata import extract_reference_metadata

        metadata = extract_reference_metadata(case.ref_raw)
        return PreparedReference(case.title or metadata.title, case.doi or metadata.doi, case.url or metadata.url,
                                 "simulated_local_parse", "離線連接測試，只解析原書目")

    def retrieve(self, case, reference) -> EvidenceSnapshot:
        return EvidenceSnapshot(EvidenceBasis.TITLE, reference.title, note="離線模式不抓取外部文獻")


def simulated_transport(endpoint: str, body: dict) -> ApiResponse:
    trace = uuid4().hex
    audit = {
        "trace_id": trace, "request_id": f"simulated-{trace}", "requested_model": body["model"],
        "model": f"simulated:{body['model']}", "usage": {}, "elapsed_seconds": 0.0, "attempts": [],
        "cost_usd": None, "cost_basis": "simulated",
    }
    if "questions" not in body:
        return ApiResponse({"choices": [{"finish_reason": "stop",
                                        "message": {"content": '{"classification":"uncertain"}'}}]}, audit)
    name, question = next(iter(body["questions"].items()))
    if question["type"] == "noul":
        answer = {"type": "noul", "noul": 0.55}
    else:
        choice = "related" if name == "title_relevance" else "insufficient_evidence"
        answer = {"type": "choice", "choice": choice, "confidence": 0.6,
                  "probabilities": {label: float(label == choice) for label in question["criteria"]}}
    return ApiResponse({"answers": {name: answer}}, audit)


def _run(args: argparse.Namespace) -> int:
    inputs = sample_cases(read_inputs(args.input), seed=args.seed, documents=args.sample_documents,
                          per_document=args.sample_pairs_per_document)
    variants = tuple(args.variants)
    manifest = make_manifest(inputs, variants, seed=args.seed, documents=args.sample_documents,
                             per_document=args.sample_pairs_per_document, jev_model=args.jev_model,
                             llm_model=args.llm_model, simulated=args.simulate)
    if args.simulate:
        provider = OfflineProvider()
        transport = simulated_transport
    else:
        if args.max_requests is None or args.max_requests < 1:
            raise ValueError("真實 API 驗證請使用 --max-requests 指定此次請求上限。")
        transport = OpenRouterTransport(os.environ.get("OPENROUTER_API_KEY", ""), max_requests=args.max_requests)
        provider = LegacyEvidenceProvider(EvidenceResolver.from_keys(
            openalex_key=os.environ.get("OPENALEX_API_KEY"), s2_key=os.environ.get("S2_API_KEY"),
            http=RequestsClient(scholar_schedule=SCHOLAR_REQUEST_SCHEDULE, request_source="stage-two-cli"),
            cache=FullTextCache(args.fulltext_cache),
        ))
    models = StageTwoModels(transport, jev_model=args.jev_model, llm_model=args.llm_model)
    args.output.mkdir(parents=True, exist_ok=True)
    # One process owns a run, including during API calls. SQLite releases this lock on exit.
    with closing(sqlite3.connect(args.output / ".run-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            raise ValueError("此輸出目錄正在執行另一個批次。") from error
        with closing(Checkpoint(args.output, manifest)) as checkpoint:
            runner = StageTwoRunner(checkpoint, provider, models, retry_api_errors=args.retry_api_errors)
            reason = ""
            start = time.monotonic()
            try:
                for item in inputs:
                    runner.run_case(item, variants)
            except BudgetExhausted as error:
                reason = str(error)
            except KeyboardInterrupt:
                reason = "收到中斷，已保存完成階段。"
            finally:
                checkpoint.add_session(time.monotonic() - start)
                summary = export_results(args.output, inputs, manifest, checkpoint, paused_reason=reason)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 2 if reason else 0


def _annotations(args: argparse.Namespace) -> int:
    if args.output.exists():
        raise ValueError("人工標註檔已存在，請指定新的路徑。")
    rows = annotation_rows(read_results(args.results))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    write_csv(args.output, GOLD_COLUMNS, rows)
    print(f"已輸出 {len(rows)} 列未標註資料。")
    return 0


def _evaluate(args: argparse.Namespace) -> int:
    run = read_results(args.results)
    report, rows = evaluate(run, load_gold(args.gold, run), include_title_only=args.include_title_only)
    write_evaluation(args.output, report, rows)
    print(json.dumps({
        "simulated": report["simulated"],
        "full_source": {variant: result["common_three_way"]["evaluated"]
                        for variant, result in report["full_source"].items()},
        "model_evidence": {variant: result["common_three_way"]["evaluated"]
                           for variant, result in report["model_evidence"].items()},
    }, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="執行或續跑同一批次")
    run.add_argument("--input", type=Path, nargs="+", required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--variants", nargs="+", choices=VARIANTS, default=VARIANTS)
    run.add_argument("--jev-model", default=DEFAULT_MODEL)
    run.add_argument("--llm-model", default=DEFAULT_METHOD_B_MODEL)
    run.add_argument("--seed", type=int, default=20261128)
    run.add_argument("--sample-documents", type=int)
    run.add_argument("--sample-pairs-per-document", type=int)
    run.add_argument("--max-requests", type=int)
    run.add_argument("--fulltext-cache", type=Path)
    run.add_argument("--retry-api-errors", action="store_true")
    run.add_argument("--simulate", action="store_true")
    run.set_defaults(handler=_run)
    gold = sub.add_parser("annotation-template", help="匯出待人工標註的表格")
    gold.add_argument("--results", type=Path, required=True)
    gold.add_argument("--output", type=Path, required=True)
    gold.set_defaults(handler=_annotations)
    evaluate_run = sub.add_parser("evaluate", help="以人工複核結果計算各方法指標")
    evaluate_run.add_argument("--results", type=Path, required=True)
    evaluate_run.add_argument("--gold", type=Path, required=True)
    evaluate_run.add_argument("--output", type=Path, required=True)
    evaluate_run.add_argument("--include-title-only", action="store_true",
                              help="在全文人工金標比較中納入篇名備援。預設單獨統計。")
    evaluate_run.set_defaults(handler=_evaluate)
    prompts = sub.add_parser("prompts", help="輸出實際使用的英文題目與輸出規格")
    prompts.set_defaults(handler=lambda args: print(json.dumps(prompt_manifest(), ensure_ascii=False, indent=2)) or 0)
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (OSError, ValueError) as error:
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
