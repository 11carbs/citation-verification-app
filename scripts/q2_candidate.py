"""Opt-in paired baseline/candidate Q2 run from original PDF inputs only."""
import argparse
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import time

from scripts.stage_two import OfflineProvider, simulated_transport
from src.document_conversion import convert_document
from src.handoff_bundle import build_handoff_bundle
from src.q2_candidate import CandidateModels, CandidateRunner, VARIANTS, candidate_manifest, candidate_prompts
from src.q2_candidate_audit import AuditedJevTransport, Journal, RecordingTransport
from src.reference_lookup import RequestsClient, SCHOLAR_REQUEST_SCHEDULE
from src.source_evidence import EvidenceResolver
from src.stage_two_evidence import LegacyEvidenceProvider, StageTwoFullTextCache
from src.stage_two_inputs import _from_batch, sample_cases
from src.stage_two_models import BudgetExhausted
from src.stage_two_run import Checkpoint, _write_json, export_results
from src.whole_paper import extract_whole_paper


def pdf_inputs(paths):
    items, sources, bundles = [], [], []
    seen = set()
    for path in paths:
        if path.suffix.lower() != ".pdf":
            raise ValueError("候選入口僅接受原始 PDF，不接受 CNCV JSONL、人工句子或證據／標籤檔。")
        raw = path.read_bytes()
        if not raw.startswith(b"%PDF"):
            raise ValueError("輸入不是 PDF。")
        document = convert_document(raw, path.name)
        bundle = json.loads(build_handoff_bundle(document, extract_whole_paper(document)).to_json_bytes())
        cases = _from_batch(bundle)
        for item in cases:
            if item.case.key in seen:
                raise ValueError("重複的 PDF／引用配對。")
            seen.add(item.case.key)
        items.extend(cases)
        sources.append({"filename": path.name, "sha256": sha256(raw).hexdigest(), "document_id": document.document_id})
        bundles.append(bundle)
    return items, sources, bundles


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prompts", help="顯示原版與候選 Prompt，不發出請求")
    run = commands.add_parser("run")
    run.add_argument("--pdf", type=Path, nargs="+", required=True)
    run.add_argument("--output", type=Path, required=True)
    run.add_argument("--limit", type=int, default=1, help="每篇最多幾筆；預設 1")
    run.add_argument("--seed", type=int, default=20261201)
    run.add_argument("--live", action="store_true", help="明確啟用真實 API；預設只離線連接測試")
    run.add_argument("--max-requests", type=int)
    run.add_argument("--fulltext-cache", type=Path)
    args = parser.parse_args(argv)
    if args.command == "prompts":
        print(json.dumps(candidate_prompts(), ensure_ascii=False, indent=2))
        return 0
    if args.limit < 1:
        parser.error("--limit 必須至少為 1")
    if args.live and (args.max_requests is None or args.max_requests < 1):
        parser.error("真實 API 須明確提供 --max-requests；不會自動執行大量實驗")
    all_items, sources, bundles = pdf_inputs(args.pdf)
    items = sample_cases(all_items, seed=args.seed, per_document=args.limit)
    manifest = candidate_manifest(items, simulated=not args.live, seed=args.seed, per_document=args.limit,
                                  settings={"execution_mode": "shared", "entrypoint": "q2-candidate-pdf-only",
                                            "source_pdfs": sources, "persistent_cache": str(args.fulltext_cache.resolve()) if args.fulltext_cache else "",
                                            "gold_fields_read": False, "method_b_run": False})
    args.output.mkdir(parents=True, exist_ok=True)
    # Same locking/checkpoint rules as the original CLI. Check manifest BEFORE
    # creating transport/journal, so mismatched continuation cannot contact APIs.
    with closing(sqlite3.connect(args.output / ".run-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            raise ValueError("此輸出目錄正在執行另一個批次。") from error
        with closing(Checkpoint(args.output, manifest)) as checkpoint:
            journal = Journal(args.output / "api-exchanges.jsonl")
            if args.live:
                delegate = AuditedJevTransport(os.environ.get("OPENROUTER_API_KEY", ""), journal,
                                              max_requests=args.max_requests)
                # Preserve the original CLI's retrieval, cache and source settings.
                provider = LegacyEvidenceProvider(EvidenceResolver.from_keys(
                    openalex_key=os.environ.get("OPENALEX_API_KEY"), s2_key=os.environ.get("S2_API_KEY"),
                    http=RequestsClient(scholar_schedule=SCHOLAR_REQUEST_SCHEDULE, request_source="stage-two-cli"),
                    cache=None,
                ), StageTwoFullTextCache(args.fulltext_cache / "stage-two-v2") if args.fulltext_cache else None)
            else:
                delegate, provider = simulated_transport, OfflineProvider()
            transport = RecordingTransport(delegate, journal)
            runner = CandidateRunner(checkpoint, provider, CandidateModels(transport))
            reason, start, saved = "", time.monotonic(), checkpoint.saved_steps()
            _write_json(args.output / "input-pdf-handoffs.json", bundles)
            try:
                for item in items:
                    runner.run_case(item, VARIANTS)
                    reason = transport.pause_reason
                    if reason:
                        break
            except BudgetExhausted as error:
                reason = str(error)
            except KeyboardInterrupt:
                reason = "收到中斷，已保存完成階段。"
            finally:
                checkpoint.add_session(time.monotonic() - start, saved)
                summary = export_results(args.output, items, manifest, checkpoint, paused_reason=reason)
                _write_json(args.output / "prompts.json", candidate_prompts())
    print(json.dumps({**summary, "simulated": not args.live,
                      "note": "離線模式僅測試接線；篇名不產生候選三分類，也不代表準確率。"}, ensure_ascii=False, indent=2))
    return 2 if reason else 0


if __name__ == "__main__":
    raise SystemExit(main())
