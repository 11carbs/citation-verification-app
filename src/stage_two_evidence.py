"""Bridge the whole-paper IDs to existing bibliographic and evidence services."""

from __future__ import annotations

from dataclasses import replace
import re
from typing import Protocol
from urllib.parse import quote

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from src.abstract_sources import doi_value
from src.evidence_retrieval import find_evidence
from src.fulltext_sources import ARXIV_API, FullTextResult, FullTextStatus
from src.reference_lookup import CROSSREF_BASE, TITLE_MATCH, title_similarity
from src.reference_matching import REJECTED_CROSSREF_TYPES, match_reference
from src.reference_metadata import ReferenceMetadata, extract_reference_metadata, reference_cache_key
from src.schemas import CitationPair, EvidenceBasis, SourceStatus
from src.source_evidence import EvidenceResolver
from src.stage_two_inputs import CitationCase, EvidenceSnapshot, PreparedReference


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


class LegacyEvidenceProvider:
    """Use existing services while keeping source IDs and Q1 separate from downloads."""

    def __init__(self, resolver: EvidenceResolver) -> None:
        self.resolver = resolver
        self._references: dict[tuple, PreparedReference] = {}
        self._slots: dict[tuple[str, str], int] = {}
        self._fulltext: dict[str, FullTextResult] = {}

    def prepare(self, case: CitationCase) -> PreparedReference:
        parsed = extract_reference_metadata(case.ref_raw)
        year = re.fullmatch(r"(\d{4})[a-z]?", case.year, re.I)
        meta = replace(
            parsed,
            title=parsed.title or case.title.strip(), doi=parsed.doi or doi_value(case.doi),
            url=parsed.url or case.url, first_author=parsed.first_author or next(iter(case.authors), ""),
            publication_year=parsed.publication_year or (int(year[1]) if year else None),
        )
        raw_key = " ".join(re.sub(r"^\s*\[\d+\]\s*", "", case.ref_raw).split())
        cache_key = (meta.doi or meta.arxiv_id or raw_key, meta.title, meta.first_author,
                     meta.publication_year, meta.url)
        cached = self._references.get(cache_key)
        if cached is not None:
            return replace(cached, requests=())
        http = self.resolver.lookup.http
        downloader = self.resolver.fulltext.downloader
        http_start, downloader_start = (len(getattr(client, "attempts", ())) for client in (http, downloader))
        try:
            prepared = self._prepare_title(case.ref_raw, meta)
        except (TypeError, ValueError, KeyError, AttributeError, OSError) as error:
            prepared = replace(self._as_prepared(meta), identity_status="lookup_failed",
                               note=f"書目查證失敗（{type(error).__name__}）")
        prepared = replace(prepared, requests=_attempts_since(http, http_start) +
                           _attempts_since(downloader, downloader_start))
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
        if meta.doi and not meta.title:
            code, payload, _ = self.resolver.lookup.http.get(f"{CROSSREF_BASE}/{quote(meta.doi, safe='/')}")
            record = payload.get("message") if isinstance(payload, dict) else None
            if code == 200 and isinstance(record, dict):
                if doi_value(record.get("DOI")) != meta.doi or str(record.get("type", "")).casefold() in REJECTED_CROSSREF_TYPES:
                    return replace(reference, identity_status="identifier_conflict", note="DOI 或文獻類型核對失敗")
                titles = record.get("title")
                if isinstance(titles, list) and titles and isinstance(titles[0], str) and titles[0].strip():
                    return replace(reference, title=titles[0].strip(), identity_status="crossref_doi",
                                   note="篇名由相同 DOI 的 Crossref 紀錄補入")
            reference = replace(reference, note=f"Crossref DOI 未取得篇名（HTTP {code}）")
        if meta.arxiv_id and not reference.title:
            return self._arxiv_title(reference)
        if not meta.has_identifier and self.resolver.match_references:
            decision = match_reference(raw, meta, self.resolver.lookup.http)
            if decision.confirmed:
                if meta.title and title_similarity(meta.title, decision.title) < TITLE_MATCH:
                    return replace(reference, identity_status="title_disagreement", note=decision.note)
                return replace(reference, title=decision.title, doi=decision.doi or reference.doi,
                               identity_status="crossref_match", note=decision.note)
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
                    expected = re.sub(r"v\d+$", "", reference.arxiv_id, flags=re.I)
                    title = " ".join(entry.findtext(f"{atom}title", "").split())
                    if re.sub(r"v\d+$", "", identifier, flags=re.I).casefold() == expected.casefold() and title:
                        return replace(reference, title=title, identity_status="arxiv_id",
                                       note="篇名由相同 arXiv ID 的紀錄補入")
            except (ParseError, DefusedXmlException):
                return replace(reference, note="arXiv 書目紀錄無法解析")
        return replace(reference, note=f"arXiv ID 未取得篇名（HTTP {download.status}）")

    def _fetch_fulltext(self, meta: ReferenceMetadata, case: CitationCase) -> FullTextResult:
        key = reference_cache_key(meta) or "raw:" + " ".join(case.ref_raw.split())
        if key in self._fulltext:
            return replace(self._fulltext[key], attempts=(), cache_hit=True)
        try:
            result = self.resolver.fulltext.fetch(meta)
        except Exception as error:
            result = FullTextResult(status=FullTextStatus.INTERNAL_ERROR,
                                    note=f"取全文時發生錯誤（{type(error).__name__}）")
        self._fulltext[key] = result
        return result

    def retrieve(self, case: CitationCase, reference: PreparedReference) -> EvidenceSnapshot:
        meta = _metadata(reference)
        full = self._fetch_fulltext(meta, case)
        full_status = full.status.name.lower()
        notes = [full.note] if full.note else []
        retrieval_status = "not_attempted"
        base = dict(fulltext_status=full_status, fulltext_requests=full.attempts)
        if full.ok:
            selected = find_evidence(case.claim_text, full.markdown, source_label=EvidenceBasis.FULL_TEXT.value)
            retrieval_status = selected.status.name.lower()
            if selected.note:
                notes.append(selected.note)
            # Weak hits still reach Q2. A warning string alone is not a source passage.
            if selected.passages:
                passages = tuple({"section": p.section, "text": p.text} for p in selected.passages)
                return EvidenceSnapshot(
                    EvidenceBasis.FULL_TEXT, "\n\n".join(p.text for p in selected.passages),
                    full.source, full.url, passages, retrieval_status=retrieval_status,
                    note="；".join(notes), converter=full.converter, **base,
                )

        ref_number = self._slots.setdefault((case.document_id, case.ref_id), len(self._slots) + 1)
        pair = CitationPair(case.pair_id, case.claim_text, case.citation_marker, ref_number, case.ref_raw)
        abstract_status = "lookup_failed"
        try:
            abstract = self.resolver.lookup.lookup_with_metadata(pair, meta)
        except Exception as error:
            notes.append(f"摘要查詢失敗（{type(error).__name__}）")
            abstract = None
        if abstract is not None:
            if abstract.ref_number != ref_number:
                notes.append("摘要回傳的書目識別不符，未採用")
                abstract_status = "reference_mismatch"
            else:
                abstract_status = SourceStatus(abstract.source_status).name.lower()
                if abstract.source_note or abstract.error_message:
                    notes.append(abstract.source_note or abstract.error_message)
                if abstract.source_status == SourceStatus.GOT_ABSTRACT and abstract.abstract.strip():
                    return EvidenceSnapshot(
                        EvidenceBasis.ABSTRACT, abstract.abstract, abstract.abstract_source, abstract.abstract_url,
                        ({"section": "Abstract"},), abstract_status=abstract_status,
                        retrieval_status=retrieval_status, note="；".join(notes),
                        abstract_requests=abstract.attempts, **base,
                    )
        # Preserve title-only as a separately traceable legacy Q2 mode.
        return EvidenceSnapshot(
            EvidenceBasis.TITLE, reference.title, url=reference.url, abstract_status=abstract_status,
            retrieval_status=retrieval_status, note="；".join(notes),
            abstract_requests=abstract.attempts if abstract is not None else (), **base,
        )
