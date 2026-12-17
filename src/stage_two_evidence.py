"""Bridge the whole-paper IDs to existing bibliographic and evidence services."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Protocol
from urllib.parse import quote

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from src.abstract_sources import doi_value
from src.complete_source import complete_text
from src.evidence_retrieval import find_evidence
from src.fulltext_sources import FullTextFetcher, ARXIV_API, CACHE_SCHEMA_VERSION, FullTextCache, FullTextResult, FullTextStatus
from src.reference_lookup import CROSSREF_BASE, TITLE_MATCH, ReferenceLookupAdapter, title_similarity
from src.reference_matching import REJECTED_CROSSREF_TYPES, match_reference
from src.reference_metadata import ReferenceMetadata, extract_reference_metadata
from src.schemas import CitationPair, EvidenceBasis, SourceStatus
from src.source_evidence import EvidenceResolver
from src.stage_two_inputs import (
    CitationCase, EvidenceSnapshot, MAX_EVIDENCE_CHARS, PreparedReference, arxiv_locator,
    arxiv_version_relation, fingerprint,
)


MAX_FULLTEXT_CHARS = 8_000_000


class StageTwoFullTextCache(FullTextCache):
    """Write successful full text atomically under the bridge's qualified key."""

    def put(self, key: str, result: FullTextResult) -> None:
        if not result.ok or len(result.markdown) > MAX_FULLTEXT_CHARS:
            return
        temp = None
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.folder, delete=False) as handle:
                temp = Path(handle.name)
                json.dump({"schema": CACHE_SCHEMA_VERSION, "status": result.status.value, "markdown": result.markdown,
                           "source": result.source, "url": result.url, "converter": result.converter,
                           "note": result.note, "resolved_url": result.resolved_url}, handle, ensure_ascii=False)
            os.replace(temp, self._path(key))
        except OSError:
            pass
        finally:
            if temp is not None:
                with suppress(OSError):
                    temp.unlink(missing_ok=True)


class EvidenceProvider(Protocol):
    def prepare(self, case: CitationCase) -> PreparedReference: ...

    def retrieve(self, case: CitationCase, reference: PreparedReference) -> EvidenceSnapshot: ...


def _metadata(reference: PreparedReference) -> ReferenceMetadata:
    return ReferenceMetadata(
        title=reference.title, doi=reference.doi, url=reference.url,
        arxiv_id=reference.arxiv_id, parse_note=reference.note,
        first_author=reference.first_author, publication_year=reference.publication_year,
    )


def _attempts_since(client, start: int) -> tuple[dict, ...]:
    return tuple(getattr(client, "attempts", ())[start:])


def _telemetry(*clients) -> tuple[float, int]:
    return (sum(getattr(client, "wait_seconds", 0.0) for client in clients),
            sum(getattr(client, "retry_attempts", 0) for client in clients))


def _record_telemetry(timing: dict, stage: str, before: tuple[float, int], *clients) -> None:
    waited, retries = _telemetry(*clients)
    timing[f"{stage}_wait_seconds"] = waited - before[0]
    timing[f"{stage}_retry_attempts"] = retries - before[1]


def _arxiv_work(value: str) -> str:
    return re.sub(r"v\d+$", "", value.casefold())


def _identifier_conflicts(expected: ReferenceMetadata, candidate: ReferenceMetadata) -> bool:
    return bool(
        expected.doi and candidate.doi and doi_value(expected.doi) != doi_value(candidate.doi)
        or expected.arxiv_id and candidate.arxiv_id and _arxiv_work(expected.arxiv_id) != _arxiv_work(candidate.arxiv_id)
        or expected.title and candidate.title and title_similarity(expected.title, candidate.title) < TITLE_MATCH
    )


class LegacyEvidenceProvider:
    """Use existing services while keeping source IDs and Q1 separate from downloads."""

    def __init__(self, resolver: EvidenceResolver, cache: StageTwoFullTextCache | None = None, *,
                 retriever=None, private_scope: str = "", complete_source: bool = False) -> None:
        self.retriever = retriever
        self.private_scope = private_scope
        self.complete_source = complete_source
        self.resolver = resolver
        self.cache = cache
        self._references: dict[tuple, PreparedReference] = {}
        self._slots: dict[tuple[str, str], int] = {}
        self._fulltext: dict[str, FullTextResult] = {}

    def prepare(self, case: CitationCase) -> PreparedReference:
        parsed = extract_reference_metadata(case.ref_raw)
        linked_url = extract_reference_metadata(case.url)
        supplied = ReferenceMetadata(title=case.title, doi=doi_value(case.doi) or linked_url.doi,
                                     url=case.url, arxiv_id=linked_url.arxiv_id or arxiv_locator(case.url))
        if _identifier_conflicts(parsed, supplied):
            return replace(self._as_prepared(parsed), identity_status="identifier_conflict",
                           note="交接書目與原始書目的 DOI 或篇名衝突")
        year = re.fullmatch(r"(\d{4})[a-z]?", case.year, re.I)
        meta = replace(
            parsed,
            title=parsed.title or case.title.strip(), doi=parsed.doi or doi_value(case.doi),
            url=parsed.url or case.url, arxiv_id=parsed.arxiv_id or arxiv_locator(parsed.url) or supplied.arxiv_id,
            first_author=parsed.first_author or next(iter(case.authors), ""),
            publication_year=parsed.publication_year or (int(year[1]) if year else None),
        )
        raw_key = " ".join(re.sub(r"^\s*\[\d+\]\s*", "", case.ref_raw).split())
        cache_key = (meta.doi or meta.arxiv_id or raw_key, meta.title, meta.first_author,
                     meta.publication_year, meta.url)
        cached = self._references.get(cache_key)
        if cached is not None:
            return replace(cached, requests=(), cache_hit=True, timing={})
        http = getattr(self.resolver.lookup, "http", None)
        downloader = self.resolver.fulltext.downloader
        before = _telemetry(http, downloader)
        http_start, downloader_start = (len(getattr(client, "attempts", ())) for client in (http, downloader))
        try:
            prepared = self._prepare_title(case.ref_raw, meta)
        except (TypeError, ValueError, KeyError, AttributeError, OSError) as error:
            prepared = replace(self._as_prepared(meta), identity_status="lookup_failed",
                               note=f"書目查證失敗（{type(error).__name__}）")
        timing = {}
        _record_telemetry(timing, "bibliography", before, http, downloader)
        prepared = replace(prepared, requests=_attempts_since(http, http_start) +
                           _attempts_since(downloader, downloader_start), timing=timing)
        if prepared.identity_state in {"checked", "conflict"}:
            self._references[cache_key] = prepared
        return prepared

    @staticmethod
    def _as_prepared(meta: ReferenceMetadata) -> PreparedReference:
        return PreparedReference(
            meta.title, meta.doi, meta.url, "parsed_metadata" if meta.title else "missing_title",
            meta.parse_note, meta.arxiv_id, meta.first_author, meta.publication_year,
        )

    def _prepare_title(self, raw: str, meta: ReferenceMetadata) -> PreparedReference:
        reference = self._as_prepared(meta)
        if meta.doi:
            code, payload, _ = self.resolver.lookup.http.get(f"{CROSSREF_BASE}/{quote(meta.doi, safe='/')}")
            record = payload.get("message") if isinstance(payload, dict) else None
            if code == 200 and isinstance(record, dict):
                if doi_value(record.get("DOI")) != meta.doi or str(record.get("type", "")).casefold() in REJECTED_CROSSREF_TYPES:
                    return replace(reference, identity_status="identifier_conflict", note="DOI 或文獻類型核對失敗")
                titles = record.get("title")
                if isinstance(titles, list) and titles and isinstance(titles[0], str) and titles[0].strip():
                    official = titles[0].strip()
                    if meta.title and title_similarity(meta.title, official) < TITLE_MATCH:
                        return replace(reference, identity_status="title_disagreement",
                                       note="原書目篇名與 DOI 的 Crossref 正式篇名衝突")
                    reference = replace(reference, title=meta.title or official, identity_status="crossref_doi",
                                        note="已核對 Crossref 紀錄的 DOI 與正式篇名",
                                        title_source="bibliography" if meta.title else "crossref",
                                        version=fingerprint([meta.doi, official, record.get("issued"),
                                                             record.get("update-to")]))
                    return self._arxiv_title(reference) if meta.arxiv_id else reference
            reference = replace(reference, identity_status="lookup_failed",
                                note=f"Crossref DOI 未取得可核對的篇名（HTTP {code}）")
        if meta.arxiv_id:
            return self._arxiv_title(reference)
        if not meta.has_identifier and self.resolver.match_references:
            decision = match_reference(raw, meta, self.resolver.lookup.http)
            if decision.confirmed:
                if meta.title and title_similarity(meta.title, decision.title) < TITLE_MATCH:
                    return replace(reference, identity_status="title_disagreement", note=decision.note)
                return replace(reference, title=decision.title, doi=decision.doi or reference.doi,
                               identity_status="crossref_match", note=decision.note, title_source="crossref",
                               version=fingerprint([decision.doi, decision.title, meta.publication_year]))
            return replace(reference, identity_status=decision.status.name.lower(), note=decision.note)
        return reference

    def _arxiv_title(self, reference: PreparedReference) -> PreparedReference:
        atom = "{http://www.w3.org/2005/Atom}"
        download = self.resolver.fulltext.downloader.get(
            ARXIV_API, {"id_list": reference.arxiv_id}, accept="application/atom+xml",
        )
        if download.ok:
            try:
                root = fromstring(download.text)
                for entry in root.findall(f"{atom}entry"):
                    identifier = entry.findtext(f"{atom}id", "").partition("/abs/")[2].strip()
                    expected = _arxiv_work(reference.arxiv_id)
                    title = " ".join(entry.findtext(f"{atom}title", "").split())
                    if _arxiv_work(identifier) == expected and title:
                        if (re.search(r"v\d+$", reference.arxiv_id, re.I) and
                                identifier.casefold() != reference.arxiv_id.casefold()):
                            return replace(reference, identity_status="identifier_conflict",
                                           note="arXiv 回傳的版本與書目指定版本不同")
                        if reference.title and title_similarity(reference.title, title) < TITLE_MATCH:
                            return replace(reference, identity_status="title_disagreement",
                                           note="原書目篇名與 arXiv 紀錄衝突")
                        return replace(reference, title=reference.title or title, identity_status="arxiv_id",
                                       title_source=reference.title_source if reference.title else "arxiv",
                                       arxiv_id=identifier, version=identifier,
                                       note="已核對 arXiv 紀錄的識別碼及篇名")
            except (ParseError, DefusedXmlException):
                return replace(reference, identity_status="lookup_failed", note="arXiv 書目紀錄無法解析")
        return replace(reference, identity_status="lookup_failed",
                       note=f"arXiv ID 未取得可核對的篇名（HTTP {download.status}）")

    @staticmethod
    def _cache_scope(case: CitationCase, reference: PreparedReference) -> tuple[str, bool]:
        shareable = (reference.identity_state == "checked" and bool(reference.version)
                     and bool(reference.doi or reference.arxiv_id))
        binding = [reference.source_identity, reference.version, reference.title, reference.url]
        return fingerprint(binding if shareable else [*case.key, case.ref_raw, *binding]), shareable

    def _fetch_fulltext(self, meta: ReferenceMetadata, case: CitationCase,
                        reference: PreparedReference) -> FullTextResult:
        key, shareable = self._cache_scope(case, reference)
        requested = _requested_arxiv_version(case)
        if key in self._fulltext:
            return replace(self._fulltext[key], attempts=(), cache_hit=True)
        disk = self.cache.get(key) if shareable and self.cache is not None else None
        if disk is not None and (not requested or arxiv_version_relation(
                requested, arxiv_locator(disk.resolved_url)) == "matched"):
            return disk
        try:
            fetcher = self.resolver.fulltext
            result = None
            if (self.complete_source and reference.identity_status == "low_score"
                    and isinstance(fetcher, FullTextFetcher) and meta.url and not requested):
                with suppress(ValueError, OSError, RuntimeError):
                    result = fetcher.organization_report(meta)
            if result is None:
                result = fetcher.fetch(meta)
        except Exception as error:
            result = FullTextResult(status=FullTextStatus.INTERNAL_ERROR,
                                    note=f"取全文時發生錯誤（{type(error).__name__}）")
        version_relation = arxiv_version_relation(requested, arxiv_locator(result.resolved_url))
        if (result.ok and len(result.markdown) <= MAX_FULLTEXT_CHARS and version_relation != "conflict"
                and not _identifier_conflicts(meta, extract_reference_metadata(result.resolved_url or result.url))):
            if len(self._fulltext) >= 4:
                self._fulltext.pop(next(iter(self._fulltext)))
            self._fulltext[key] = result
            if shareable and self.cache is not None and (not requested or version_relation == "matched"):
                self.cache.put(key, result)
        return result

    def retrieve(self, case: CitationCase, reference: PreparedReference, *, audit=None,
                 prefer_abstract: bool = False) -> EvidenceSnapshot:
        meta = _metadata(reference)
        requested_version = _requested_arxiv_version(case)
        fetcher = self.resolver.fulltext
        downloader = getattr(self.resolver.fulltext, "downloader", None)
        download_start = getattr(downloader, "download_seconds", None)
        conversion_start = getattr(fetcher, "conversion_seconds", None)
        before = _telemetry(downloader)
        start = time.monotonic()
        full = (FullTextResult(FullTextStatus.GOT_FULL_TEXT) if prefer_abstract
                else self._fetch_fulltext(meta, case, reference))
        timing = {"fulltext_fetch_convert_seconds": time.monotonic() - start}
        if download_start is not None:
            timing["fulltext_download_seconds"] = downloader.download_seconds - download_start
        if conversion_start is not None:
            timing["markdown_conversion_seconds"] = fetcher.conversion_seconds - conversion_start
        _record_telemetry(timing, "fulltext", before, downloader)
        full_status = full.status.name.lower()
        notes = [full.note] if full.note else []
        retrieval_status = "not_attempted"
        base = dict(fulltext_status=full_status, fulltext_requests=full.attempts,
                    source_identity=reference.source_identity, source_version=reference.version, timing=timing,
                    cache_hits={"fulltext": full.cache_hit, "abstract": None})
        linked = "linked_to_checked_reference" if reference.identity_state == "checked" else "source_unchecked"
        full_url = full.resolved_url or full.url
        actual_arxiv = arxiv_locator(full_url)
        full_relation = arxiv_version_relation(requested_version or _arxiv_work(meta.arxiv_id), actual_arxiv)
        has_content = full.ok or full.status is FullTextStatus.ABSTRACT_PAGE_ONLY
        if has_content and (full_relation == "conflict" or _identifier_conflicts(meta, extract_reference_metadata(full_url))):
            return EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, url=full_url, identity_status="source_mismatch",
                                    note="全文來源的識別碼或明列版次與書目衝突", acquisition="live_fulltext", **base)
        # A publication DOI identifies the work, not an inferred preprint edition.
        # Check after cache reads too, before either HTML abstracts or PDF content.
        publication_only = (self.complete_source and meta.doi and not meta.arxiv_id
                            and not meta.doi.lower().startswith("10.48550/arxiv.")
                            and not arxiv_locator(meta.url))
        if publication_only and has_content and (actual_arxiv or arxiv_locator(full.url)):
            notes.append("書目指定出版 DOI，未能確認 arXiv 與出版版本相同，改查出版摘要")
            full = FullTextResult(FullTextStatus.NO_OPEN_ACCESS)
            base["fulltext_status"] = "source_version_unverified"
        # Follow the second person's explicit downgrade, without reclassifying a
        # catalogue/paywall as evidence or discarding a real landing-page abstract.
        if (full.status is FullTextStatus.ABSTRACT_PAGE_ONLY
                and full.markdown.strip() and (self.complete_source or len(full.markdown) <= MAX_EVIDENCE_CHARS)):
            counted_as = linked
            if requested_version and full_relation != "matched":
                counted_as = "source_version_unverified"
                notes.append("摘要頁未提供足以核對 arXiv 版次的最終來源資訊")
            return EvidenceSnapshot(
                EvidenceBasis.ABSTRACT, full.markdown, full.source, full_url,
                (), abstract_status="got_abstract_from_landing",
                retrieval_status="not_applicable_abstract", note="；".join(notes),
                converter=full.converter, identity_status=counted_as, acquisition="live_abstract_page", **base,
            )
        if self.complete_source:
            if full.ok and not prefer_abstract:
                counted_as = linked
                if full.source == "organization_pdf" and reference.identity_status == "low_score":
                    counted_as = "linked_to_checked_reference"
                if requested_version and (not full.resolved_url or full_relation != "matched"):
                    counted_as = "source_version_unverified"
                    notes.append("全文未提供足以核對 arXiv 版次的最終來源資訊")
                return EvidenceSnapshot(
                    EvidenceBasis.FULL_TEXT, complete_text(full.markdown), full.source, full_url,
                    note="；".join(notes), converter=full.converter, identity_status=counted_as,
                    acquisition="manual_upload" if full.source == "manual_upload" else "live_fulltext", **base,
                )
        elif full.ok and len(full.markdown) > MAX_FULLTEXT_CHARS:
            retrieval_status = "fulltext_size_limit"
            notes.append("全文超出檢索字數上限，嘗試摘要")
        elif full.ok:
            start = time.monotonic()
            if self.retriever is None:
                selected = find_evidence(case.claim_text, full.markdown, source_label=EvidenceBasis.FULL_TEXT.value)
                retrieval_status = selected.status.name.lower()
                passages = tuple({"section": p.section, "text": p.text} for p in selected.passages)
                text = "\n\n".join(p.text for p in selected.passages)
            else:
                scope = self.private_scope or case.document_id
                selected = self.retriever.retrieve(case.claim_text, full.markdown,
                                                   title=reference.title,
                                                   scope=scope if full.source == "manual_upload" else "",
                                                   audit=audit)
                retrieval_status, text, passages = selected.status, selected.text, selected.locations
                timing.update(selected.timing)
                base["cache_hits"].update(selected.cache_hits)
                base["retrieval"] = {**selected.details, "api_calls": selected.api_calls}
            timing["passage_retrieval_seconds"] = time.monotonic() - start
            if selected.note:
                notes.append(selected.note)
            if retrieval_status == "hybrid_retrieval_error":
                return EvidenceSnapshot(
                    EvidenceBasis.UNAVAILABLE, url=full_url, source=full.source,
                    converter=full.converter, identity_status=linked,
                    retrieval_status=retrieval_status, note="；".join(notes),
                    acquisition="manual_upload" if full.source == "manual_upload" else "live_fulltext", **base,
                )
            if text and len(text) <= MAX_EVIDENCE_CHARS:
                counted_as = linked
                if requested_version and (not full.resolved_url or full_relation != "matched"):
                    counted_as = "source_version_unverified"
                    notes.append("全文未提供足以核對 arXiv 版次的最終來源資訊")
                return EvidenceSnapshot(
                    EvidenceBasis.FULL_TEXT, text,
                    full.source, full_url, passages, retrieval_status=retrieval_status,
                    note="；".join(notes), converter=full.converter, identity_status=counted_as,
                    acquisition="manual_upload" if full.source == "manual_upload" else "live_fulltext", **base,
                )
            if text:
                retrieval_status = "passage_size_limit"
                notes.append("全文選段超出模型輸入字數上限，嘗試摘要")

        ref_number = self._slots.setdefault((case.document_id, case.ref_id), len(self._slots) + 1)
        pair = CitationPair(case.pair_id, case.claim_text, case.citation_marker, ref_number, case.ref_raw)
        abstract_status = "lookup_failed"
        start = time.monotonic()
        http = getattr(self.resolver.lookup, "http", None)
        before = _telemetry(http)
        try:
            lookup = self.resolver.lookup
            cache_options = {"cache_scope": self._cache_scope(case, reference)[0]} if isinstance(
                lookup, ReferenceLookupAdapter
            ) else {}
            abstract = lookup.lookup_with_metadata(pair, meta, **cache_options)
        except Exception as error:
            notes.append(f"摘要查詢失敗（{type(error).__name__}）")
            abstract = None
        timing["abstract_fallback_seconds"] = time.monotonic() - start
        _record_telemetry(timing, "abstract", before, http)
        if abstract is not None:
            if cache_options:
                base["cache_hits"]["abstract"] = "沿用本次查詢結果" in abstract.source_note
            abstract_relation = arxiv_version_relation(requested_version or _arxiv_work(meta.arxiv_id),
                                                       arxiv_locator(abstract.abstract_url))
            if abstract.ref_number != ref_number or (abstract.source_status == SourceStatus.GOT_ABSTRACT and (
                abstract_relation == "conflict"
                or
                _identifier_conflicts(meta, ReferenceMetadata(title=abstract.title, doi=abstract.doi))
                or _identifier_conflicts(meta, extract_reference_metadata(abstract.abstract_url))
            )):
                return EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, url=abstract.abstract_url,
                                        identity_status="reference_mismatch", abstract_status="reference_mismatch",
                                        note="摘要回傳的書目識別不符，未採用", retrieval_status=retrieval_status,
                                        abstract_requests=abstract.attempts, acquisition="live_abstract", **base)
            else:
                abstract_status = SourceStatus(abstract.source_status).name.lower()
                if abstract.source_note or abstract.error_message:
                    notes.append(abstract.source_note or abstract.error_message)
                if (abstract.source_status == SourceStatus.GOT_ABSTRACT
                        and (self.complete_source or len(abstract.abstract) <= MAX_EVIDENCE_CHARS)
                        and abstract.abstract.strip()):
                    if publication_only and (arxiv_locator(abstract.abstract_url)
                                             or abstract.abstract_source.casefold().startswith("arxiv")):
                        return EvidenceSnapshot(
                            EvidenceBasis.UNAVAILABLE, url=abstract.abstract_url,
                            identity_status="source_version_unverified", abstract_status="source_version_unverified",
                            note="；".join([*notes, "摘要僅來自未核對出版版次的預印本"]),
                            abstract_requests=abstract.attempts, acquisition="live_abstract", **base)
                    counted_as = linked
                    if (self.complete_source and reference.identity_status == "low_score"
                            and abstract.abstract_source == "openalex"
                            and getattr(abstract, "abstract_identity_checked", False)):
                        counted_as = "linked_to_checked_reference"
                    if requested_version:
                        counted_as = "source_version_unverified"
                        notes.append("摘要介面未提供可獨立核對的 arXiv 版次")
                    return EvidenceSnapshot(
                        EvidenceBasis.ABSTRACT, abstract.abstract, abstract.abstract_source, abstract.abstract_url,
                        (), abstract_status=abstract_status,
                        retrieval_status=retrieval_status, note="；".join(notes),
                        abstract_requests=abstract.attempts, identity_status=counted_as, acquisition="live_abstract", **base,
                    )
                if len(abstract.abstract) > MAX_EVIDENCE_CHARS:
                    abstract_status = "abstract_size_limit"
                    notes.append("摘要超出模型輸入字數上限")
        if self.complete_source:
            return EvidenceSnapshot(
                EvidenceBasis.UNAVAILABLE, url=reference.url, abstract_status=abstract_status,
                note="；".join(notes) or "未取得可用的全文或摘要",
                abstract_requests=abstract.attempts if abstract is not None else (), **base)
        # Historical experiment mode.
        return EvidenceSnapshot(
            EvidenceBasis.TITLE, reference.title, url=reference.url, abstract_status=abstract_status,
            retrieval_status=retrieval_status, note="；".join(notes),
            abstract_requests=abstract.attempts if abstract is not None else (), acquisition="title_fallback",
            identity_status=reference.identity_status, **base,
        )


def _requested_arxiv_version(case: CitationCase) -> str:
    metadata = extract_reference_metadata(case.ref_raw)
    identifier = metadata.arxiv_id or arxiv_locator(metadata.url) or arxiv_locator(case.url)
    return identifier if re.search(r"v\d+$", identifier, re.I) else ""
