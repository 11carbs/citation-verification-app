"""Bridge the whole-paper IDs to existing bibliographic and evidence services."""

from __future__ import annotations

from contextlib import suppress
from dataclasses import replace
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Protocol
from urllib.parse import quote, unquote

from defusedxml.ElementTree import fromstring
from defusedxml.common import DefusedXmlException
from xml.etree.ElementTree import ParseError

from src.abstract_sources import ARXIV_ID, AbstractHTML, abstract_problem, acl_anthology_id, acl_anthology_paper, doi_value
from src.complete_source import complete_text
from src.evidence_retrieval import find_evidence
from src.fulltext_sources import FullTextFetcher, ARXIV_API, CACHE_SCHEMA_VERSION, FullTextCache, FullTextResult, FullTextStatus
from src.reference_lookup import CROSSREF_BASE, TITLE_MATCH, ReferenceLookupAdapter, crossref_main_title, crossref_title, cited_first_author, distinctive_title, fold_text, normalize_title, same_name, same_person, title_similarity
from src.reference_matching import REJECTED_CROSSREF_TYPES, edition_number, match_reference, first_author_matches, matches_main_title as _matches_main_title, publication_conflict
from src.reference_metadata import ReferenceMetadata, extract_reference_metadata
from src.schemas import CitationPair, EvidenceBasis, SourceStatus
from src.reference_matching import match_unregistered_doi
from src.source_evidence import EvidenceResolver
from src.stage_two_inputs import (
    CitationCase, EvidenceSnapshot, MAX_EVIDENCE_CHARS, PreparedReference, arxiv_locator,
    arxiv_version_relation, fingerprint, VERIFIED_PUBLICATION,
)


MAX_FULLTEXT_CHARS = 8_000_000
DOI_HANDLES = "https://doi.org/api/handles"
# 書目印的 DOI 不存在時，改用篇名查 Crossref。設為 False 就回到「查不到 DOI 即停止」。
SEARCH_TITLE_WHEN_DOI_UNREGISTERED = True
# Older arXiv editions to compare when a paper was renamed after being cited.
MAX_ARXIV_EDITIONS = 5
# True：書目資料庫未能確認、首頁也沒印出版資訊的 arXiv 全文，只要首頁印有完整篇名、
# 且第一作者列在作者欄第一位，就當成書目那一篇，並註明是 arXiv 版本。
# False：這種全文一律維持「來源身分無法確認」。
ACCEPT_ARXIV_FRONT_PAGE = True
# These venues publish without Crossref records, so a failed Crossref match says
# nothing about the paper. Their PDFs print the venue and year on page one instead.
# Each entry pairs the bibliography wording with that printed statement.
_PRINTED_VENUES = tuple((re.compile(cited, re.I), re.compile(printed, re.I)) for cited, printed in (
    (r"\blearning representations\b|\bICLR\b",
     r"\bpublished as a conference paper at ICLR (\d{4})\b"),
    (r"\bneural information processing systems\b|\bNeurIPS\b|\bNIPS\b",
     r"(?<!submitted to )\b\d+(?:st|nd|rd|th) conference on neural information processing systems "
     r"\((?:NeurIPS|NIPS) (\d{4})\)"),
    (r"\bjournal of machine learning research\b|\bJMLR\b",
     r"\bjournal of machine learning research \d+ \((\d{4})\)"),
    (r"\btransactions on machine learning research\b|\bTMLR\b",
     r"\bpublished in transactions on machine learning research \(\d{1,2}/(\d{4})\)"),
    (r"\binternational conference on machine learning\b|\bICML\b",
     r"\bproceedings of the [\w -]{1,40}international conference on machine learning, .{0,120}?PMLR \d+, (\d{4})\b"),
))


class StageTwoFullTextCache(FullTextCache):
    """Write successful full text atomically under the bridge's qualified key."""

    # On Windows, reads can briefly fail while another thread replaces the file.
    _lock = threading.Lock()

    def get(self, key: str) -> FullTextResult | None:
        with self._lock:
            return super().get(key)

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
                           "note": result.note, "resolved_url": result.resolved_url,
                           "first_page": result.first_page}, handle, ensure_ascii=False)
            with self._lock:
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
        and not _same_work_without_subtitle(expected, candidate)
    )


def _same_work_without_subtitle(expected: ReferenceMetadata, candidate: ReferenceMetadata) -> bool:
    """The same DOI with and without its subtitle is one work, not a conflict."""
    if not (expected.doi and candidate.doi and doi_value(expected.doi) == doi_value(candidate.doi)):
        return False
    short, long = sorted((fold_text(expected.title), fold_text(candidate.title)), key=len)
    return bool(short) and long.startswith(short + " ")


def _record_conflict(meta, record):
    """Check independent APA journal anchors in addition to DOI and title."""
    if not meta.venue:
        return ""
    if record.get("type") and record["type"] != "journal-article":
        return "出版類型不符"
    years = {parts[0][0] for key in ("issued", "published-print", "published-online")
             if (parts := (record.get(key) or {}).get("date-parts")) and parts[0]}
    if years and meta.publication_year not in years:
        return "出版年份不符"
    authors = record.get("author") or []
    if authors and meta.first_author:
        author = authors[0]
        surname = author.get("family") or author.get("name")
        if surname and not same_name(surname, meta.first_author):
            return "第一作者不符"
    venues = (record.get("container-title") or []) + (record.get("short-container-title") or [])
    if venues and max(title_similarity(fold_text(meta.venue), fold_text(v)) for v in venues) < TITLE_MATCH:
        return "出版來源不符"
    return ""


def _omitted_subtitle(raw, meta, record):
    """Allow a missing subtitle only with matching independent publication details."""
    if not (meta.venue and meta.first_author and meta.publication_year and record.get("author")
            and record.get("container-title") and record.get("issued") and record.get("subtitle")):
        return False
    if normalize_title(meta.title) != normalize_title(record["title"][0]):
        return False
    volume, pages = record.get("volume"), record.get("page")
    if not volume or not pages:
        return False
    compact = re.sub(r"[\s–—]+", lambda m: "-" if m[0].strip() else "", raw)
    return bool(re.search(r"," + re.escape(str(volume)) + r"(?:\([^)]+\))?,"
                          + re.escape(str(pages)) + r"(?=[.,;]|$)", compact))


def _document_problem(meta, raw, full):
    from src.fulltext_sources import blocked_page

    # The converter puts a marker between blocks. Left in, it splits every title set on two blocks.
    front = complete_text(full.markdown[:8000])[:6000]
    if blocked_page(front):
        return "驗證頁或錯誤頁"
    thesis = r"\b(?:a (?:thesis|dissertation) submitted|requirements for the degree|master.s thesis|doctoral dissertation)\b"
    if re.search(thesis, front[:2200], re.I) and not re.search(r"thesis|dissertation|學位論文", raw, re.I):
        return "取得學位論文，與指定版本不符"
    if meta.doi and re.search(r"(?im)^(?:#+\s*)?(?:preprint\b|author.s accepted manuscript|accepted manuscript|bioRxiv preprint|medRxiv preprint)", front[:1200]) and not re.search("preprint|arxiv", raw, re.I):
        return "非指定正式出版版本"
    declared = re.search(r"(?im)^\s*(?:doi\s*:\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/\S+)", front[:1600])
    if meta.doi and declared and doi_value(declared[1].rstrip(".,;")) != doi_value(meta.doi):
        return "來源首頁 DOI 不符"
    if full.source in {"oa_pdf", "oa_html", "bib_url_pdf", "bib_url_html"} and meta.title and meta.first_author:
        # Do not trust a repository link solely because an index listed it under a DOI.
        folded = fold_text(front)
        if fold_text(meta.title).replace(" ", "") not in folded.replace(" ", ""):
            return "來源首頁未能核對完整篇名"
        spellings = [(folded, fold_text(meta.first_author).split()),
                     (fold_text(front, german=True), fold_text(meta.first_author, german=True).split())]
        # Affiliation marks may be glued to the name as digits or Greek letters ("Shahamτ").
        if not any(author and re.search(r"\b" + re.escape(author[-1]) + r"(?![a-z])", text)
                   for text, author in spellings):
            return "來源首頁未能核對作者"
    return ""


def _printed_publication(meta, raw, full):
    """Return the venue statement when the PDF itself says it is the cited publication.

    Title, first author, venue and year must all be printed on page one. An edition that
    does not say where it was published stays unverified, however similar it looks.
    """
    year = meta.publication_year
    if meta.doi or meta.arxiv_id or not (meta.title and meta.first_author and year and full.first_page):
        return ""
    page = " ".join(full.first_page.split())
    opening = fold_text(re.split(r"\babstract\b", page, maxsplit=1, flags=re.I)[0])
    author = fold_text(meta.first_author).split()
    if (fold_text(meta.title).replace(" ", "") not in opening.replace(" ", "")
            or not author or not re.search(r"\b" + re.escape(author[-1]) + r"(?![a-z])", opening)):
        return ""
    entry = " ".join(raw.split())
    at = entry.casefold().find(meta.title.casefold())
    cited = entry[at + len(meta.title):] if at >= 0 else ""
    if re.search(r"\bworkshop\b", cited, re.I):
        return ""
    for venue, statement in _PRINTED_VENUES:
        if venue.search(cited):
            return next((found[0] for found in statement.finditer(page) if int(found[1]) == year), "")
    return ""


_FRONT_END = re.compile(r"^\W*(?:(?:\d+|[IVX]+)[.)]?\s+)?(?:abstract|a b s t r a c t|introduction|summary|related work|background|"
                        r"keywords?|references|摘要|緒論|前言)\b", re.I)
_REVIEW = re.compile(r"\b(?:book reviews?|reviewed by|(?:comment(?:s|ary)?|notes?) on|(?:review|discussion|replication|reproduction|summary) of|"
                     r"replication|reproducibility|supplement(?:ary|al)?|appendix|reply to|response to|erratum|corrigendum|retraction)\b", re.I)


def _arxiv_front_page(meta, raw, full):
    """True when an arXiv PDF is the cited work, for entries that no registry confirms.

    A mention is not enough: reviews, comments and citing papers print the same title and names.
    The full title has to stand on its own lines, followed by a byline that starts with the first author.
    """
    if not ACCEPT_ARXIV_FRONT_PAGE or meta.doi or meta.arxiv_id or not meta.publication_year:
        return False
    posted = re.match(r"(\d{2})\d{2}\.", arxiv_locator(full.resolved_url or full.url))
    # Papers are cited from the year before posting to a few years after it, when the venue publishes them.
    if not posted or not -1 <= meta.publication_year - (2000 + int(posted[1])) <= 3:
        return False
    if re.search(r"\bworkshop\b", full.first_page or full.markdown[:3000], re.I) and not re.search(r"\bworkshop\b", raw, re.I):
        return False
    author = cited_first_author(meta.first_author or "", raw)
    title = fold_text(meta.title).replace(" ", "")
    if not author or not distinctive_title(meta.title):
        return False
    lines = [line.strip(" #*_\t") for line in re.sub(r"<!--.*?-->", "\n", full.markdown[:12_000], flags=re.S)[:6000].splitlines()]
    opening = []
    for line in filter(None, lines):
        if opening and _FRONT_END.match(line):
            break
        opening.append(line)
    opening = opening[:60]
    header = "\n".join(opening)
    if _REVIEW.search(header) and not _REVIEW.search(meta.title):
        return False
    edition = edition_number(header)
    if edition != edition_number(raw):
        return False
    # The title comes first on a paper; further down the same words are a heading or a citation.
    for start in range(min(len(opening), 10)):
        for end in range(start + 1, min(start + 5, len(opening)) + 1):
            text = " ".join(opening[start:end])
            # Folding drops "+" and "#", which tell C++ from C#.
            if (fold_text(text).replace(" ", "") == title and re.findall(r"[+#]", text) == re.findall(r"[+#]", meta.title)
                    and _byline_starts_with(author, opening[end:end + 6])):
                return True
    return False


def _byline_starts_with(author, lines):
    """The first author leads the byline; the name may carry affiliation marks: "Dai12", "Shahamτ"."""
    byline = re.sub(r"^\W*(?:authors?|(?:alphabetic(?:al)? )?author list)\b\s*:?[\s*∗]*", "", " \n ".join(lines), flags=re.I)
    first = re.split(r"[,;，；、&\n\d*∗⋆†‡§¶♠♣♥♦⇤]|\band\b", byline.strip(" *∗"), maxsplit=1)[0].strip()
    if re.search(r"^by\b|\bet\s+al\b", first, re.I):
        return False  # "T, by the cited author" and "Author et al." name a work under discussion.
    # A letter used as an affiliation mark sticks to the name: "HonovichT", "Shahamτ".
    words = [re.sub(r"(?<=[a-zß-ÿ])[A-Z\u0370-\u03ff]$", "", word) for word in first.split()]
    known = set(fold_text(author).split())
    for size in range(1, min(len(words), 5) + 1):
        name = " ".join(words[:size])
        if same_name(author, name):
            return True
        # Without a separator the next author follows directly: "Jane Doe Alice Smith". Only one unknown
        # given name may precede the surname; any other word has to be an initial or part of the cited name.
        middle = [fold_text(word) for word in words[1:size - 1]]
        if size > 1 and same_person(author, name) and all(len(word) <= 1 or word in known for word in middle):
            return True
    return False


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
        self._arxiv_abstracts: dict[str, str] = {}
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
                     meta.publication_year, meta.url, meta.venue, raw_key)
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
                if official := crossref_title(record):
                    if problem := publication_conflict(raw, record, meta) or _record_conflict(meta, record):
                        return replace(reference, identity_status="identifier_conflict", note=problem)
                    restore = _omitted_subtitle(raw, meta, record) or _matches_main_title(meta, record)
                    if not restore and meta.title and (title_similarity(meta.title, official) < TITLE_MATCH
                            or record.get("subtitle") and same_name(meta.title, crossref_main_title(record))):
                        return replace(reference, identity_status="title_disagreement",
                                       note="原書目篇名與 DOI 的 Crossref 正式篇名衝突")
                    reference = replace(reference, title=official if restore or "�" in meta.title else meta.title or official, identity_status="crossref_doi",
                                        note="已核對 Crossref 紀錄的 DOI 與正式篇名",
                                        title_source="bibliography" if meta.title else "crossref",
                                        version=fingerprint([meta.doi, official, record.get("issued"),
                                                             record.get("update-to")]))
                    return self._arxiv_title(reference) if meta.arxiv_id else reference
            reference = replace(reference, identity_status="lookup_failed",
                                note=f"Crossref DOI 未取得可核對的篇名（HTTP {code}）")
            if (SEARCH_TITLE_WHEN_DOI_UNREGISTERED and self.complete_source and code == 404
                    and not meta.arxiv_id and self.resolver.match_references):
                return self._unregistered_doi(raw, meta, reference)
        if meta.arxiv_id:
            return self._arxiv_title(reference)
        if not meta.has_identifier and self.resolver.match_references:
            decision = match_reference(raw, meta, self.resolver.lookup.http)
            if decision.confirmed:
                if meta.title and max(
                        title_similarity(meta.title, decision.title),
                        0 if meta.venue else title_similarity(meta.title, decision.main_title)) < TITLE_MATCH:
                    # Crossref deposits can garble a title with markup. The publisher's page decides.
                    if self._anthology_record(acl_anthology_id(decision.doi), meta):
                        return replace(reference, doi=decision.doi, identity_status="crossref_match",
                                       note=decision.note + "；Crossref 篇名有誤，已由 ACL Anthology 官方頁核對篇名、作者及年份",
                                       version=fingerprint([decision.doi, meta.title, meta.publication_year]))
                    return replace(reference, identity_status="title_disagreement", note=decision.note)
                return replace(reference, title=decision.title, doi=decision.doi or reference.doi,
                               identity_status="crossref_match", note=decision.note, title_source="crossref",
                               version=fingerprint([decision.doi, decision.title, meta.publication_year]))
            return replace(reference, identity_status=decision.status.name.lower(), note=decision.note)
        return reference

    def _unregistered_doi(self, raw: str, meta: ReferenceMetadata, reference: PreparedReference) -> PreparedReference:
        """The printed DOI does not exist: look the work up by title instead."""
        http = self.resolver.lookup.http
        # Crossref only knows its own DOIs. arXiv, Zenodo and others are registered elsewhere and stay as printed.
        code, _, _ = http.get(f"{DOI_HANDLES}/{quote(meta.doi, safe='/')}")
        if code != 404:
            return reference
        decision, record = match_unregistered_doi(raw, meta, http)
        problem = _record_conflict(meta, record) if decision.confirmed else ""
        if not decision.confirmed or problem:
            return replace(reference, note=f"書目所列 DOI {meta.doi} 未登記；{problem or decision.note}")
        # The printed DOI link leads nowhere, so it must not be fetched as a source.
        linked = extract_reference_metadata(unquote(meta.url)).doi
        url = "" if linked and linked != decision.doi else meta.url
        return replace(reference, title=decision.title, doi=decision.doi, url=url, identity_status="crossref_match",
                       note=f"書目所列 DOI {meta.doi} 未登記，改用篇名查到 {decision.doi}；{decision.note}",
                       title_source="crossref", unregistered_doi=meta.doi,
                       version=fingerprint([decision.doi, decision.title, meta.publication_year]))

    def _anthology_record(self, paper_id: str, meta: ReferenceMetadata) -> bool:
        """Check title, first author and year against the official ACL Anthology page."""
        if not (paper_id and meta.title and meta.first_author and meta.publication_year):
            return False
        page = self.resolver.fulltext.downloader.get(f"https://aclanthology.org/{paper_id}/", accept="text/html")
        if not page.ok or not page.looks_like_html:
            return False
        record = AbstractHTML(page.text)
        author = " ".join(record.authors[0].split()) if record.authors else ""
        given, _, family = author.rpartition(" ")
        return bool(
            title_similarity(meta.title, record.metadata.get("citation_title", "")) >= TITLE_MATCH
            and (same_name(meta.first_author, author)
                 or first_author_matches(meta.first_author, {"given": given, "family": family}))
            and record.metadata.get("citation_publication_date", "")[:4] == str(meta.publication_year)
        )

    def _renamed_arxiv_edition(self, reference: PreparedReference, latest: str) -> PreparedReference | None:
        """Find the earlier edition that carried the cited title, if the paper was renamed."""
        work, _, version = latest.rpartition("v")
        if not self.complete_source or not work or not version.isdigit() or re.search(r"v\d+$", reference.arxiv_id, re.I):
            return None
        for number in range(1, min(int(version), MAX_ARXIV_EDITIONS + 1)):
            found = self._arxiv_record(replace(reference, arxiv_id=f"{work}v{number}"))
            if found.identity_state == "checked":
                return replace(found, note=f"論文後來改名，已由 arXiv 官方書目頁核對第 {number} 版的識別碼及篇名")
        return None

    def _arxiv_title(self, reference: PreparedReference) -> PreparedReference:
        atom = "{http://www.w3.org/2005/Atom}"
        download = self.resolver.fulltext.downloader.get(
            ARXIV_API, {"id_list": reference.arxiv_id}, accept="application/atom+xml",
        )
        if (self.complete_source and not download.ok and
                (download.status in (None, 429, 408) or (download.status or 0) >= 500)):
            # export.arxiv.org can be cooling down while arxiv.org is available.
            # Never override a returned Atom identity or version conflict.
            return self._arxiv_record(reference)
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
                            return self._renamed_arxiv_edition(reference, identifier) or replace(
                                reference, identity_status="title_disagreement",
                                note="原書目篇名與 arXiv 紀錄衝突")
                        return replace(reference, title=reference.title or title, identity_status="arxiv_id",
                                       title_source=reference.title_source if reference.title else "arxiv",
                                       arxiv_id=identifier, version=identifier,
                                       note="已核對 arXiv 紀錄的識別碼及篇名")
            except (ParseError, DefusedXmlException):
                return replace(reference, identity_status="lookup_failed", note="arXiv 書目紀錄無法解析")
        return replace(reference, identity_status="lookup_failed",
                       note=f"arXiv ID 未取得可核對的篇名（HTTP {download.status}）")

    def _arxiv_record(self, reference: PreparedReference) -> PreparedReference:
        """Use a versioned official record only when the Atom service is unavailable."""
        wanted = reference.arxiv_id
        failure = replace(reference, identity_status="lookup_failed",
                          note="arXiv 書目 API 暫時不可用，官方書目頁也未能確認篇名及版次")
        if (not ARXIV_ID.fullmatch(wanted) or not reference.title.strip()
                or (reference.doi and reference.doi.lower() != "10.48550/arxiv." + _arxiv_work(wanted))):
            return failure
        url = "https://arxiv.org/abs/" + wanted
        download = self.resolver.fulltext.downloader.get(url, accept="text/html")
        if not download.ok or not download.looks_like_html or download.resolved_url != url:
            return failure
        fields = AbstractHTML(download.text).metadata
        title = " ".join(fields.get("citation_title", "").split())
        declared = fields.get("citation_arxiv_id", "").strip()
        version_url = fields.get("og:url", "")
        version = arxiv_locator(version_url)
        if (not title or not ARXIV_ID.fullmatch(declared) or not re.search(r"v[1-9]\d*$", version)
                or version_url.casefold() != "https://arxiv.org/abs/" + version):
            return failure
        if any(arxiv_version_relation(key, version) != "matched" for key in (wanted, declared)):
            return replace(reference, identity_status="identifier_conflict",
                           note="arXiv 官方書目頁的識別碼或版次與指定文獻不符")
        if title_similarity(reference.title, title) < TITLE_MATCH:
            return replace(reference, identity_status="title_disagreement",
                           note="原書目篇名與 arXiv 官方書目頁衝突")
        abstract = fields.get("citation_abstract", "").strip()
        self._arxiv_abstracts[version] = "" if abstract_problem(abstract) else abstract
        return replace(reference, identity_status="arxiv_id", arxiv_id=version, version=version,
                       note="arXiv 書目 API 暫時不可用，已由官方書目頁核對識別碼、版次及篇名")

    @staticmethod
    def _cache_scope(case: CitationCase, reference: PreparedReference) -> tuple[str, bool]:
        shareable = (reference.identity_state == "checked" and bool(reference.version)
                     and bool(reference.doi or reference.arxiv_id))
        binding = ["verified-document-v2", reference.source_identity, reference.version, reference.title, reference.url]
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
        # An edition selected via the official record must not be paired with
        # an unversioned cache entry, redirect, or alternate repository edition.
        official = self._arxiv_abstracts.get(reference.version)
        if (reference.version in self._arxiv_abstracts and full.ok and full.source != "manual_upload"
                and arxiv_version_relation(reference.version, arxiv_locator(full.resolved_url)) != "matched"):
            notes.append("全文最終網址未能確認官方書目指定版次，改查摘要")
            full = FullTextResult(FullTextStatus.NO_OPEN_ACCESS)
            base["fulltext_status"] = "source_version_unverified"
        has_content = full.ok or full.status is FullTextStatus.ABSTRACT_PAGE_ONLY
        problem = _document_problem(meta, case.ref_raw, full) if self.complete_source and full.ok else ""
        if has_content and (full_relation == "conflict" or _identifier_conflicts(meta, extract_reference_metadata(full_url))):
            if not (self.complete_source and meta.doi and not requested_version):
                return EvidenceSnapshot(EvidenceBasis.UNAVAILABLE, url=full_url, identity_status="source_mismatch",
                                        note="全文來源的識別碼或明列版次與書目衝突", acquisition="live_fulltext", **base)
            problem = "全文來源的識別碼與書目衝突"
        if problem:
            notes.append(problem + "，改查摘要")
            full = FullTextResult(FullTextStatus.NO_OPEN_ACCESS)
            base["fulltext_status"] = "source_version_unverified"
            has_content = False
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
                if full.source == "manual_upload" and reference.identity_state != "conflict":
                    # UploadEvidenceProvider has matched the file itself to this bibliography entry.
                    counted_as = "linked_to_checked_reference"
                acquisition = "manual_upload" if full.source == "manual_upload" else "live_fulltext"
                if reference.identity_state == "check_failed" and full.source == "oa_pdf":
                    paper_id = "" if meta.doi or meta.arxiv_id else acl_anthology_paper(full_url)
                    if printed := _printed_publication(meta, case.ref_raw, full):
                        notes.append(f"論文首頁已核對篇名、第一作者及出版資訊（{printed}）")
                    elif paper_id and self._anthology_record(paper_id, meta):
                        notes.append("已由 ACL Anthology 官方頁核對篇名、第一作者及年份")
                    else:
                        paper_id = ""
                    preprint = not printed and not paper_id and _arxiv_front_page(meta, case.ref_raw, full)
                    if preprint:
                        notes.append("書目資料庫未能確認這條書目，已用首頁的完整篇名與第一作者核對；"
                                     "來源為 arXiv 版本，未確認與書目所列出版版本完全相同")
                    if printed or paper_id or preprint:
                        counted_as, acquisition = "linked_to_checked_reference", VERIFIED_PUBLICATION
                if requested_version and (not full.resolved_url or full_relation != "matched"):
                    counted_as = "source_version_unverified"
                    notes.append("全文未提供足以核對 arXiv 版次的最終來源資訊")
                return EvidenceSnapshot(
                    EvidenceBasis.FULL_TEXT, complete_text(full.markdown), full.source, full_url,
                    note="；".join(notes), converter=full.converter, identity_status=counted_as,
                    acquisition=acquisition, **base,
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

        if (official and reference.identity_status == "arxiv_id" and reference.version == reference.arxiv_id
                and (not requested_version or requested_version.casefold() == reference.version)):
            return EvidenceSnapshot(
                EvidenceBasis.ABSTRACT, official, "arxiv", "https://arxiv.org/abs/" + reference.version,
                abstract_status="got_abstract", identity_status=linked, acquisition="live_abstract",
                note="；".join([*notes, "使用已核對版次的 arXiv 官方完整摘要"]), **base,
            )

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
