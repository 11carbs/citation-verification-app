"""Connect the whole-paper page to the existing stage-two judge and checkpoint."""
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4
import sqlite3
import re
import time

from src.abstract_sources import doi_value
from src.fulltext_sources import FullTextCache, ManualUpload
from src.complete_source import COMPLETE_SOURCE
from src.jev_adapter import DEFAULT_MODEL
from src.method_b import DEFAULT_METHOD_B_MODEL
from src.parallel_review import run_cases_concurrently
from src.reference_lookup import RequestsClient, SCHOLAR_REQUEST_SCHEDULE, fold_text, title_similarity
from src.reference_matching import edition_number
from src.reference_metadata import extract_reference_metadata
from src.source_evidence import EvidenceResolver
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, InputCase, _from_batch, arxiv_locator, arxiv_version_relation, fingerprint
from src.schemas import ReferenceMatchStatus
from src.stage_two_models import BudgetExhausted, OpenRouterTransport, StageTwoModels, WEB_GPT, WEB_JEV, prompt_manifest
from src.stage_two_run import Checkpoint, StageTwoRunner, cost_summary, export_results, make_manifest


class UploadEvidenceProvider(LegacyEvidenceProvider):
    """Accept manual files only when front matter binds them to the chosen bibliography."""

    def __init__(self, resolver, upload, *, retriever=None, private_scope="", complete_source=False):
        super().__init__(resolver, retriever=retriever, private_scope=private_scope, complete_source=complete_source)
        self.upload = upload

    def _fetch_fulltext(self, meta, case, reference):
        if isinstance(self.upload, dict):
            file = self.upload.get(case.ref_id)
        else:
            file = self.upload[1] if self.upload and self.upload[0] == case.ref_id else None
        if file is None:
            return super()._fetch_fulltext(meta, case, reference)
        try:
            uploaded = file.fetch_with(self.resolver.fulltext)
            matched = ""
            if uploaded.ok and not _page_conflict(uploaded.markdown, reference, case.ref_raw):
                matched = _front_matter_match(uploaded.markdown, reference, case.ref_raw)
                # Inspect a PDF's raw title page only when conversion did not
                # already establish the title and identifier together.
                if matched != "identifier" and file.name.lower().endswith(".pdf"):
                    page = _identity_page(file, uploaded.markdown)
                    if _page_conflict(page, reference, case.ref_raw):
                        matched = ""
                    else:
                        matched = _front_matter_match(page, reference, case.ref_raw) or matched
            if matched:
                how = "" if matched == "identifier" else "（首頁或書目沒有識別碼，以篇名與第一作者核對）"
                return replace(uploaded, note=f"手動上傳：{file.name}{how}")
            reason = "篇名、第一作者、出版版本或識別碼無法核對" if uploaded.ok else uploaded.note or uploaded.status.value
        except (ValueError, OSError, RuntimeError) as error:
            reason = type(error).__name__
        automatic = super()._fetch_fulltext(meta, case, reference)
        return replace(automatic, note="；".join(filter(None, (
            f"手動上傳（{file.name}）未採用：{reason}，改用自動取證", automatic.note,
        ))))


def _identity_page(file, markdown):
    # The normal converter may strip front matter. Inspect the actual title
    # page for identity only. Never replace the submitted body with this page.
    if not file.name.lower().endswith(".pdf"):
        return markdown
    import pymupdf
    from src.document_conversion import _PYMUPDF_LOCK
    with _PYMUPDF_LOCK, pymupdf.open(stream=file.data, filetype="pdf") as pdf:
        return pdf[0].get_text() if len(pdf) else ""


def _matches_front_matter(markdown, reference):
    return bool(_front_matter_match(markdown, reference))


def _names_first_author(byline, reference):
    """Match the first byline entry, not an affiliation, later author or citation."""
    name = (getattr(reference, "first_author", "") or "").split(",", 1)[0]
    first = re.split(r"[,;，；、&\n]|\band\b", byline.strip(), maxsplit=1, flags=re.I)[0]
    first = re.sub(r"^(?:(?:by|authors?)\b|作者)\s*[:：]?\s*", "", first, flags=re.I)
    first = re.sub(r"[\d*†‡¹²³]+$", "", first.strip()).strip()
    if not name or not first or re.search(r"\b(?:university|department|affiliation|edited|editor|cites?|thanks|correspondence|according|institute)\b", first, re.I):
        return False
    for german in (False, True):
        target = fold_text(name, german=german).split()
        actual = fold_text(first, german=german).split()
        if not target or not actual:
            continue
        if target == actual:
            return True
        if not re.fullmatch(r"[\w.'’ -]+", first) or not 2 <= len(actual) <= 4:
            continue
        if len(target) == 1 and actual[-1] == target[0]:
            if all(word[0].isupper() for word in first.split()[:-1]):
                return True
        if len(target) >= 2 and actual[-1] == target[-1] and target[0][0] == actual[0][0]:
            if len(target[0]) == 1 or len(actual[0]) == 1:
                return True
    return False


def _page_conflict(text, reference, raw):
    opening = re.split(r"(?im)^\s*#*\s*(?:abstract|introduction|摘要|緒論|references|methods)\b",
                       text[:3000], maxsplit=1)[0]
    year = getattr(reference, "publication_year", None)
    header = opening.replace(reference.title, "")
    years = re.findall(r"(?<![\d./])(?:18|19|20)\d{2}(?!\d|\.\d)", header)
    published = re.findall(r"(?i)\bpublished\b[^\n]{0,32}?\b((?:18|19|20)\d{2})\b", header)
    if published:
        years = published
    if year and years and str(year) not in years:
        return True
    edition = edition_number(opening)
    if edition and edition != edition_number(raw or reference.title):
        return True
    if re.search(r"(?im)^\s*#*\s*(?:preprint|accepted manuscript|author.s accepted manuscript|doctoral dissertation|master.s thesis)\b", opening) and not (
            reference.arxiv_id or re.search(r"preprint|manuscript|thesis|dissertation", raw, re.I)):
        return True
    if reference.doi and any(doi_value(v.rstrip(".,;")) != doi_value(reference.doi)
                             for v in re.findall(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", opening, re.I)):
        return True
    identity = extract_reference_metadata(opening)
    locator = identity.arxiv_id or arxiv_locator(identity.url)
    return bool(locator and (not reference.arxiv_id or arxiv_version_relation(reference.arxiv_id, locator) != "matched"))


def _front_matter_match(markdown, reference, raw=""):
    """Return how the file was bound: "identifier", "title_author" or "" when it was not.

    A printed identifier that disagrees always rejects the file. Older papers and entries
    without a DOI print none, so those need the full title and the first author instead.
    """
    lines = [line.lstrip("# ").strip() for line in markdown.lstrip().splitlines()
             if line.strip() and not line.lstrip().startswith("<!--")]
    if not lines or not reference.title or _page_conflict(markdown, reference, raw):
        return ""
    front = re.split(r"(?im)^\s*(?:references|bibliography|參考文獻)\s*$",
                     "\n".join(lines)[:8000], maxsplit=1)[0]
    opening = re.split(r"(?im)^\s*(?:(?:\d+|[IVX]+)[.)]?\s+)?(?:abstract|a b s t r a c t|introduction|summary|摘要|緒論|前言)\b",
                       front, maxsplit=1)[0]
    title_lines = opening.splitlines()
    span = next(((i, j) for i in range(min(10, len(title_lines))) for j in range(i+1, min(i+4, 10, len(title_lines))+1)
                 if title_similarity(" ".join(title_lines[i:j]), reference.title) >= .95), None)
    if span is None:
        return ""
    byline = "\n".join(title_lines[span[1]:])[:400]
    dois = {doi_value(v.rstrip(".,;")) for v in re.findall(r"10\.\d{4,9}/[-._;()/:A-Za-z0-9]+", front, re.I)}
    identity = extract_reference_metadata(front)
    locator = identity.arxiv_id or arxiv_locator(identity.url)
    if reference.doi and dois and dois != {doi_value(reference.doi)}:
        return ""
    if reference.arxiv_id:
        if locator and arxiv_version_relation(reference.arxiv_id, locator) != "matched":
            return ""
        # A journal DOI on the page means another edition than the cited preprint.
        if not locator and not reference.doi and any(not doi.startswith("10.48550/") for doi in dois):
            return ""
    elif reference.doi and not dois:
        # The automatic route does not equate a preprint with the published version either.
        heading = extract_reference_metadata(opening[:3000])
        if heading.arxiv_id or arxiv_locator(heading.url):
            return ""
    if reference.doi and dois or reference.arxiv_id and locator:
        return "identifier"
    if reference.arxiv_id and not locator:
        return ""
    if fold_text(" ".join(title_lines[slice(*span)])) != fold_text(reference.title):
        return ""
    if not _names_first_author(byline, reference):
        return ""
    # APA metadata often retains only the family name. Check an available
    # given-name initial in the original bibliography against the byline.
    surname = reference.first_author.strip()
    initial = re.search(r"^\s*(?:\[\d+\]\s*)?" + re.escape(surname) + r",\s*([A-Z])\.", raw)
    first = re.sub(r"^(?:(?:by|authors?)\b|作者)\s*[:：]?\s*", "", byline, flags=re.I)
    if initial and not first.startswith(surname) and fold_text(first)[:1] != initial[1].lower():
        return ""
    return "title_author"


def run_web_review(bundle, variants, limit, output_root, config, *, simulated, upload=None,
                   retry_errors=False, progress=None, request_cap=None, fulltext_cache=True,
                   workers=1, direct_cache=None, retry_direct_errors=None):
    """Run a local batch from a validated bundle; retain output across page reruns.

    ``workers`` 是同時處理幾筆配對。預設 1 等於原本的逐筆序列執行；大於 1 時
    改走 ``parallel_review``，每條執行緒配自己的取證連線（原因見該模組）。

    ``workers`` 刻意**不**寫進 manifest：manifest 的指紋決定輸出資料夾，寫進去
    之後只要改一次同時筆數就會變成另一個批次，已經跑完的進度全部作廢。同時
    筆數只影響跑多快，不影響送給模型的輸入，所以不是批次版本的一部分。
    """
    if type(limit) is not int or limit < 1:
        raise ValueError("查核筆數必須至少為 1。")
    # Preserve review rows as explicit non-call statuses.
    items = _from_batch(bundle)
    if WEB_JEV in variants or "llm-direct" in variants:
        originals = {p["pair_id"]: p["claim_text"] for p in bundle["ready_pairs"]}
        items = [replace(item, original_claim=originals.get(item.case.pair_id, "")) for item in items]
    if not items:
        raise ValueError("沒有可顯示的引用配對。")
    ready = [item for item in items if item.case.match_status == "matched"][:limit]
    selected = ready + [item for item in items if item.case.match_status != "matched"]
    return run_review_items(selected, variants, limit, output_root, config, simulated=simulated,
                            upload=upload, retry_errors=retry_errors, progress=progress,
                            request_cap=request_cap, fulltext_cache=fulltext_cache, workers=workers, direct_cache=direct_cache,
                            retry_direct_errors=retry_direct_errors)


def _latest_batch(root, output, manifest):
    """Find the newest batch that differs only in its supplements, and the refs whose file changed."""
    def without_uploads(value):
        return {**value, "settings": {**value.get("settings", {}), "manual_upload": []}}

    wanted = fingerprint(without_uploads(manifest))
    current = {row[0]: row[1:] for row in manifest["settings"]["manual_upload"]}
    candidates = [path for path in root.glob("*/checkpoint.sqlite3") if path.parent != output]
    for path in sorted(candidates, key=lambda p: p.stat().st_mtime_ns, reverse=True):
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                row = db.execute("SELECT spec FROM run WHERE id=1").fetchone()
                if not row or not db.execute("SELECT 1 FROM records LIMIT 1").fetchone():
                    continue
            previous = json.loads(row[0])
            if fingerprint(without_uploads(previous)) != wanted:
                continue
            before = {row[0]: row[1:] for row in previous["settings"]["manual_upload"]}
        except (sqlite3.Error, ValueError, KeyError, TypeError, IndexError):
            continue
        return path, {key for key in before.keys() | current.keys() if before.get(key) != current.get(key)}
    return None, set()


def run_review_items(selected, variants, limit, output_root, config, *, simulated, upload=None,
                     retry_errors=False, progress=None, request_cap=None, fulltext_cache=True,
                     workers=1, direct_cache=None, retry_direct_errors=None):
    upload = dict(upload) if isinstance(upload, dict) else dict([upload]) if upload else {}
    manual = [[key, f.name, sha256(f.data).hexdigest()] for key, f in sorted(upload.items())]
    manifest = make_manifest(selected, tuple(variants), seed=0, documents=None, per_document=limit,
                             jev_model=DEFAULT_MODEL, llm_model=DEFAULT_METHOD_B_MODEL, simulated=simulated,
                             settings={"execution_mode": "shared", "entrypoint": "local_whole_paper",
                                       "manual_upload": manual, "cache_profile": "local_checkpoint",
                                       "source_input": COMPLETE_SOURCE})
    output = Path(output_root) / fingerprint(manifest)[:24]
    output.mkdir(parents=True, exist_ok=True)
    if simulated:
        from scripts.stage_two import OfflineProvider, simulated_transport
        shared = OfflineProvider()
        # OfflineProvider 沒有可變狀態，多條執行緒可以共用同一個。
        provider_factory = lambda: shared  # noqa: E731
        transport = simulated_transport
    else:
        # Every entry point (including pasted text) has a finite per-click limit.
        from os import getenv
        try:
            ceiling = int(getenv("CITATION_REQUEST_LIMIT", "1500"))
        except ValueError:
            raise ValueError("管理者須設定正整數請求上限。") from None
        if ceiling < 1:
            raise ValueError("管理者須設定正整數請求上限。")
        transport = OpenRouterTransport(config.get("OPENROUTER_API_KEY", ""),
                                        max_requests=min(request_cap or ceiling, ceiling))
        # 全文快取預設開著。關掉的話，續跑與重跑會把每一篇被引文獻的全文重新
        # 下載一次——實測每篇取證約 48 秒，整篇論文等於白等十幾分鐘。
        # 只快取成功的結果，失敗不會被存成永久的失敗（見 FullTextCache.put）。
        # 快取物件只記資料夾路徑，寫入是先寫暫存檔再 os.replace，可以共用。
        cache = FullTextCache() if fulltext_cache else None
        # 429 的冷卻要跨執行緒共用，否則每條執行緒都要自己先撞一次才知道要退讓。
        # Crossref、arXiv、Semantic Scholar 走共用的 ScholarRequestSchedule，本來
        # 就有共用冷卻；這個 dict 管的是其餘站台（OpenAlex、Europe PMC 等）。
        cooldowns: dict[str, float] = {}

        def provider_factory():
            # 每條執行緒一個 provider：連線、節流與請求紀錄都不共用，審計欄位
            # 才不會把別筆配對的 HTTP 請求寫成自己的。
            return UploadEvidenceProvider(EvidenceResolver.from_keys(
                openalex_key=config.get("OPENALEX_API_KEY"), s2_key=config.get("S2_API_KEY"),
                cache=cache,
                http=RequestsClient(scholar_schedule=SCHOLAR_REQUEST_SCHEDULE, cooldowns=cooldowns,
                                    request_source="stage-two-local-ui"),
            ), upload, complete_source=True)
    if tuple(variants) == ("llm-direct",):
        provider_factory = lambda: None
    models = StageTwoModels(transport)
    with closing(sqlite3.connect(output / ".run-lock.sqlite3", timeout=0)) as lock:
        try:
            lock.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError as error:
            if error.sqlite_errorcode in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                raise ValueError("同一批次正在查核。") from error
            raise ValueError("無法寫入本機查核進度。請確認資料夾權限及路徑長度。") from error
        cache_path = Path(direct_cache) if direct_cache else Path(output_root) / "direct-requests.sqlite3"
        with closing(Checkpoint(output, manifest, direct_cache=cache_path)) as checkpoint:
            if not checkpoint.saved_steps():
                # Same document, code, settings, session and batch only. Never
                # seed a server checkpoint from a user-supplied replay file.
                prior, changed = _latest_batch(Path(output_root), output, manifest)
                if prior is not None:
                    with closing(sqlite3.connect(prior.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                        db.execute("BEGIN")
                        for item in selected:
                            if item.case.ref_id in changed:
                                continue
                            rows = db.execute("SELECT step,data FROM records WHERE document=? AND pair=?",
                                              item.case.key).fetchall()
                            saved_steps = dict(rows)
                            if all(v in saved_steps for v in variants):
                                for step, data in rows:
                                    record = json.loads(data)
                                    result = record if step == "q1" else record.get("model_result")
                                    if result and result.get("api"):
                                        result["api"].update(reused=True, cost_usd=0.0,
                                                             cost_basis="prior_checkpoint")
                                    checkpoint.write(item.case.key, step, record)
            checkpoint.retry_direct_errors = retry_direct_errors
            start = time.monotonic()
            saved = checkpoint.saved_steps()
            reason = ""
            try:
                if workers > 1:
                    reason = run_cases_concurrently(
                        selected, tuple(variants), checkpoint=checkpoint,
                        provider_factory=provider_factory, models=models,
                        retry_errors=retry_errors, workers=workers, progress=progress,
                    )
                else:
                    runner = StageTwoRunner(checkpoint, provider_factory(), models,
                                            retry_api_errors=retry_errors)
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


def pasted_items(pairs):
    document = fingerprint([(p.pair_id, p.claim_text, p.ref_raw, p.match_status.value) for p in pairs])
    items = [
        InputCase(CitationCase(
            document, p.pair_id, p.ref_id or f"ref_{p.ref_number}", p.pair_id,
            p.claim_group_id or p.pair_id, p.claim_text, p.citation_marker, p.ref_raw,
            match_status="matched" if p.match_status is ReferenceMatchStatus.MATCHED else "missing_reference",
            error_message=p.error_message,
        ))
        for p in pairs
    ]
    return items


def run_pasted_review_items(pairs, output_root, config, *, simulated, uploads, direct_cache, retry_direct_errors):
    items = [replace(item, original_claim=p.original_claim_text or p.claim_text)
             for item, p in zip(pasted_items(pairs), pairs)]
    files = {item.case.ref_id: uploads[p.ref_number] for item, p in zip(items, pairs)
             if p.ref_number in uploads}
    result, _ = run_review_items(items, (WEB_JEV, WEB_GPT), len(items), output_root, config,
                                 simulated=simulated, upload=files, direct_cache=direct_cache,
                                 retry_direct_errors=retry_direct_errors)
    return result


def run_pasted_direct(pairs, output_root, config, *, simulated, direct_cache=None, retry_errors=False):
    items = pasted_items(pairs)
    if not items:
        return {}
    result, _ = run_review_items(items, ("llm-direct",), len(items), output_root, config,
                                 simulated=simulated, direct_cache=direct_cache, retry_errors=retry_errors)
    return {row["case"]["pair_id"]: row for row in result["results"]}


def direct_cache_path(session_state, query_params):
    token = session_state.get("direct_review_token") or query_params.get("direct_review")
    if not isinstance(token, str) or len(token) != 32 or any(char not in "0123456789abcdef" for char in token):
        token = uuid4().hex
    session_state["direct_review_token"] = token
    if query_params.get("direct_review") != token:
        query_params["direct_review"] = token
    return Path("output") / "method-b" / token / "direct-requests.sqlite3"


def checked_replay(raw, bundle):
    """Only replay case rows whose original claim and bibliography match the PDF handoff."""
    if len(raw) > 64 * 1024 * 1024:
        raise ValueError("結果檔超過 64 MiB。")
    payload = json.loads(raw)
    if not isinstance(payload, dict) or payload.get("schema_version") != "stage-two-results.v1":
        raise ValueError("請使用批次匯出的 stage-two-results.v1 JSON。")
    if not all(isinstance(payload.get(key), list) and all(isinstance(row, dict) for row in payload[key])
               for key in ("results", "cases", "stages", "api_calls")):
        raise ValueError("保存的批次結果結構不符。")
    if not all(isinstance(row, dict) for key in ("results", "cases", "stages", "api_calls")
               for row in payload[key]):
        raise ValueError("保存的結果列格式錯誤。")
    if any(not isinstance(payload.get(key, {}), dict) for key in ("manifest", "summary")):
        raise ValueError("無法辨識設定或摘要。")
    expected = {(item.case.document_id, item.case.pair_id): item.case for item in _from_batch(bundle)}
    selected = []
    seen = set()
    for row in payload.get("results", []):
        if any(row.get(k) is not None and not isinstance(row.get(k), dict)
               for k in ("case", "model_result", "reference", "evidence", "q1")):
            raise ValueError("結果缺少可辨識的引用或來源資料。")
        case = row.get("case") or {}
        key = (case.get("document_id"), case.get("pair_id"))
        if key not in expected:
            continue
        variant = row.get("variant")
        match = expected[key]
        version = (payload.get("manifest") or {}).get("prompt_versions", {}).get("llm-direct")
        if variant in (WEB_JEV, WEB_GPT) or (variant == "llm-direct" and (
                version == fingerprint(prompt_manifest()["llm-direct"]) or
                (row.get("model_result") or {}).get("classification_scheme") == "direct_tfu")):
            originals = {p["pair_id"]: p["claim_text"] for p in bundle["ready_pairs"]}
            original = originals.get(match.pair_id, match.claim_text)
            # Old conflict records stored the exact scoped claim. Only upgrade
            # that known representation, never an arbitrary different claim.
            if (row.get("status") == "identity_conflict" and not row.get("model_result")
                    and case.get("claim_text") == match.claim_text):
                case["claim_text"] = original
            match = replace(match, claim_text=original)
        model_input = (row.get("model_result") or {}).get("input")
        if (variant in (WEB_JEV, WEB_GPT) or (row.get("model_result") or {}).get("classification_scheme") == "direct_tfu") and model_input:
            if not isinstance(model_input, dict) or model_input.get("claim") != match.claim_text:
                raise ValueError("模型輸入的引用句與原始論文不符。")
            if variant in (WEB_JEV, WEB_GPT) and model_input.get("evidence") != (row.get("evidence") or {}).get("text"):
                raise ValueError("模型輸入與保存的來源文字不同。")
        if any(case.get(field) != getattr(match, field) for field in ("claim_text", "ref_id", "ref_raw")):
            raise ValueError("結果的原始引用句或書目與上傳論文不符。")
        if (key, variant) in seen:
            raise ValueError("結果出現同一配對及方法的重複列。")
        seen.add((key, variant))
        selected.append(row)
    if WEB_GPT in (payload.get("manifest") or {}).get("variants", []) or any(
            row["variant"] == WEB_GPT for row in selected):
        versions = payload["manifest"].get("prompt_versions", {})
        shared = {}
        for row in selected:
            variant = row["variant"]
            if variant not in (WEB_JEV, WEB_GPT) or versions.get(variant) != fingerprint(prompt_manifest()[variant]):
                raise ValueError("共同來源查核版本不符")
            model = row.get("model_result") or {}
            state = model.get("input")
            if not state and row.get("status") != "completed":
                continue
            if (not state or not state.get("evidence") or fingerprint(state) != model.get("input_sha256")
                    or sha256(state["evidence"].encode()).hexdigest() != model.get("source_sha256")):
                raise ValueError("共同來源查核輸入指紋不符")
            pair = row["case"]["document_id"], row["case"]["pair_id"]
            if shared.setdefault(pair, state) != state:
                raise ValueError("兩種方法使用的來源或引用不同")
    if not selected:
        raise ValueError("這份結果與目前論文沒有可識別的相同配對。")
    calls = [call for call in payload["api_calls"] if (call.get("document_id"), call.get("pair_id")) in expected]
    same_scope = all((case.get("document_id"), case.get("pair_id")) in expected for case in payload["cases"])
    same_scope = same_scope and len(calls) == len(payload["api_calls"]) and len(selected) == len(payload["results"])
    summary = dict(payload.get("summary") or {}) if same_scope else {}
    summary.update(saved_results=len(selected), api=cost_summary(calls), replayed=True,
                   direct_requests_unconfirmed=sum(row.get("variant") == "llm-direct"
                                                   and row.get("status") == "request_unknown" for row in selected))
    return {
        **payload, "results": selected,
        "summary": summary,
        "cases": [case for case in payload.get("cases", []) if (case.get("document_id"), case.get("pair_id")) in expected],
        "stages": [stage for stage in payload.get("stages", [])
                   if (stage.get("document_id"), stage.get("pair_id")) in expected],
        "api_calls": calls,
    }
