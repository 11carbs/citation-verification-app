"""Connect the whole-paper page to the existing stage-two judge and checkpoint."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time

from src.abstract_sources import doi_value
from src.fulltext_sources import FullTextCache, ManualUpload
from src.jev_adapter import DEFAULT_MODEL
from src.method_b import DEFAULT_METHOD_B_MODEL
from src.reference_lookup import RequestsClient, SCHOLAR_REQUEST_SCHEDULE, title_similarity
from src.reference_metadata import extract_reference_metadata
from src.source_evidence import EvidenceResolver
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import _from_batch, arxiv_locator, arxiv_version_relation, fingerprint
from src.stage_two_models import BudgetExhausted, OpenRouterTransport, StageTwoModels
from src.stage_two_run import Checkpoint, StageTwoRunner, cost_summary, export_results, make_manifest


class UploadEvidenceProvider(LegacyEvidenceProvider):
    """Accept manual files only when front matter binds them to the chosen bibliography."""

    def __init__(self, resolver, upload):
        super().__init__(resolver)
        self.upload = upload

    def _fetch_fulltext(self, meta, case, reference):
        if self.upload is None or self.upload[0] != case.ref_id:
            return super()._fetch_fulltext(meta, case, reference)
        _, file = self.upload
        try:
            uploaded = file.fetch_with(self.resolver.fulltext)
            if uploaded.ok and _matches_front_matter(uploaded.markdown, reference):
                return uploaded
            reason = "篇名或識別碼無法核對" if uploaded.ok else uploaded.note or uploaded.status.value
        except (ValueError, OSError, RuntimeError) as error:
            reason = type(error).__name__
        automatic = super()._fetch_fulltext(meta, case, reference)
        return replace(automatic, note="；".join(filter(None, (
            f"手動檔 {file.name} 未採用（{reason}），改用自動取證", automatic.note,
        ))))


def _matches_front_matter(markdown, reference):
    # Require the opening title and the cited identifier in the same front matter.
    lines = markdown.lstrip().splitlines()
    if not lines or not reference.title:
        return False
    first = lines[0].lstrip("#").strip()
    if title_similarity(first, reference.title) < .95:
        return False
    boundary = next((i for i, line in enumerate(lines[1:20], 1) if line.startswith("#")), 20)
    front = "\n".join(lines[:boundary])[:2500]
    identity = extract_reference_metadata(front)
    if reference.doi and doi_value(identity.doi) != doi_value(reference.doi):
        return False
    if reference.arxiv_id:
        locator = identity.arxiv_id or arxiv_locator(identity.url)
        if arxiv_version_relation(reference.arxiv_id, locator) != "matched":
            return False
    return bool(reference.doi or reference.arxiv_id)


def run_web_review(bundle, variants, limit, output_root, config, *, simulated, upload=None,
                   retry_errors=False, progress=None, request_cap=None, fulltext_cache=True):
    """Run a local batch from a validated bundle; retain output across page reruns."""
    if type(limit) is not int or limit < 1:
        raise ValueError("查核筆數必須至少為 1。")
    # Preserve review rows as explicit non-call statuses.
    items = _from_batch(bundle)
    if not items:
        raise ValueError("沒有可顯示的引用配對。")
    ready = [item for item in items if item.case.match_status == "matched"][:limit]
    selected = ready + [item for item in items if item.case.match_status != "matched"]
    manual = []
    if upload:
        ref_id, file = upload
        manual = [ref_id, file.name, sha256(file.data).hexdigest()]
    manifest = make_manifest(selected, tuple(variants), seed=0, documents=None, per_document=limit,
                             jev_model=DEFAULT_MODEL, llm_model=DEFAULT_METHOD_B_MODEL, simulated=simulated,
                             settings={"execution_mode": "shared", "entrypoint": "local_whole_paper",
                                       "manual_upload": manual, "cache_profile": "local_checkpoint"})
    output = Path(output_root) / fingerprint(manifest)[:24]
    output.mkdir(parents=True, exist_ok=True)
    if simulated:
        from scripts.stage_two import OfflineProvider, simulated_transport
        provider = OfflineProvider()
        transport = simulated_transport
    else:
        transport = OpenRouterTransport(config.get("OPENROUTER_API_KEY", ""), max_requests=request_cap)
        # 全文快取預設開著。關掉的話，續跑與重跑會把每一篇被引文獻的全文重新
        # 下載一次——實測每篇取證約 48 秒，整篇論文等於白等十幾分鐘。
        # 只快取成功的結果，失敗不會被存成永久的失敗（見 FullTextCache.put）。
        provider = UploadEvidenceProvider(EvidenceResolver.from_keys(
            openalex_key=config.get("OPENALEX_API_KEY"), s2_key=config.get("S2_API_KEY"),
            cache=FullTextCache() if fulltext_cache else None,
            http=RequestsClient(scholar_schedule=SCHOLAR_REQUEST_SCHEDULE, request_source="stage-two-local-ui"),
        ), upload)
    models = StageTwoModels(transport)
    with closing(sqlite3.connect(output / ".run-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ValueError("同一批次正在查核。") from error
            raise ValueError("無法寫入本機查核進度。請確認資料夾權限及路徑長度。") from error
        with closing(Checkpoint(output, manifest)) as checkpoint:
            start = time.monotonic()
            saved = checkpoint.saved_steps()
            runner = StageTwoRunner(checkpoint, provider, models, retry_api_errors=retry_errors)
            reason = ""
            try:
                for index, item in enumerate(selected, 1):
                    runner.run_case(item, tuple(variants))
                    if progress:
                        progress(index, len(selected))
                    reason = getattr(transport, "pause_reason", "")
                    if reason:
                        break
            except BudgetExhausted as error:
                reason = str(error)
            except KeyboardInterrupt:
                reason = "收到中斷，已保留完成的資料"
            finally:
                checkpoint.add_session(time.monotonic() - start, saved)
                export_results(output, selected, manifest, checkpoint, paused_reason=reason)
        return json.loads((output / "results.json").read_text("utf-8")), (output / "results.csv").read_bytes()


def checked_replay(raw, bundle):
    """Only replay case rows whose original claim and bibliography match the PDF handoff."""
    if len(raw) > 16 * 1024 * 1024:
        raise ValueError("結果檔超過 16 MiB。")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("schema_version") != "stage-two-results.v1":
        raise ValueError("請使用批次匯出的 stage-two-results.v1 JSON。")
    if not all(isinstance(payload.get(key), list) and all(isinstance(row, dict) for row in payload[key])
               for key in ("results", "cases", "stages", "api_calls")):
        raise ValueError("保存的批次結果結構不符。")
    expected = {(item.case.document_id, item.case.pair_id): item.case for item in _from_batch(bundle)}
    selected = []
    seen = set()
    for row in payload.get("results", []):
        case = row.get("case", {})
        key = (case.get("document_id"), case.get("pair_id"))
        if key not in expected:
            continue
        variant = row.get("variant")
        match = expected[key]
        if any(case.get(field) != getattr(match, field) for field in ("claim_text", "ref_id", "ref_raw")):
            raise ValueError("結果的原始引用句或書目與上傳論文不符。")
        if (key, variant) in seen:
            raise ValueError("結果出現同一配對及方法的重複列。")
        seen.add((key, variant))
        selected.append(row)
    if not selected:
        raise ValueError("這份結果與目前論文沒有可識別的相同配對。")
    calls = [call for call in payload["api_calls"] if (call.get("document_id"), call.get("pair_id")) in expected]
    return {
        **payload, "results": selected,
        "summary": {"saved_results": len(selected), "api": cost_summary(calls), "replayed": True},
        "cases": [case for case in payload.get("cases", []) if (case.get("document_id"), case.get("pair_id")) in expected],
        "stages": [stage for stage in payload.get("stages", [])
                   if (stage.get("document_id"), stage.get("pair_id")) in expected],
        "api_calls": calls,
    }
