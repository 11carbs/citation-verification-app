"""Inputs and frozen evidence for the stage-two citation experiment."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import json
import math
from pathlib import Path
import random
import re
from urllib.parse import unquote, urlsplit

from src.abstract_sources import doi_value
from src.claim_scope import apply_scoped_claims
from src.reference_metadata import extract_reference_metadata
from src.schemas import EvidenceBasis


SNAPSHOT_VERSION = "stage-two-evidence.v2"
# The acquired PDF or its publisher page confirmed the cited publication without Crossref.
VERIFIED_PUBLICATION = "verified_publication"
MAX_INPUT_BYTES = 64 * 1024 * 1024
MAX_EVIDENCE_CHARS = 60_000
MAX_CLAIM_CHARS = 20_000
MAX_TITLE_CHARS = 2_000
CONFLICT_STATUSES = frozenset({"identifier_conflict", "title_disagreement", "identity_conflict",
                               "source_mismatch", "reference_mismatch", "contradicted"})
VERIFIED_STATUSES = frozenset({"crossref_doi", "crossref_match", "arxiv_id", "verified"})
FAILED_STATUSES = frozenset({"internal_error", "lookup_failed", "network_error", "http_error",
                             "missing_title", "no_match", "not_found", "unresolved", "no_candidate",
                             "low_score", "author_mismatch", "year_mismatch", "wrong_type"})


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def fingerprint(value: object) -> str:
    return sha256(canonical(value).encode("utf-8")).hexdigest()


def arxiv_locator(url: str) -> str:
    try:
        target = urlsplit(url)
        host = target.hostname
    except ValueError:
        return ""
    if host not in {"arxiv.org", "www.arxiv.org", "export.arxiv.org"}:
        return ""
    match = re.fullmatch(r"/(?:abs|html|pdf)/(.+?)(?:\.pdf)?/?", unquote(target.path), re.I)
    if not match:
        return ""
    identifier = match[1].casefold()
    return identifier if re.fullmatch(r"(?:\d{4}\.\d{4,5}|[a-z.-]+/\d{7})(?:v\d+)?", identifier) else ""


def arxiv_version_relation(expected: str, candidate: str) -> str:
    if not expected or not candidate:
        return "unverified"
    expected, candidate = expected.casefold(), candidate.casefold()
    work = lambda value: re.sub(r"v\d+$", "", value)
    if work(expected) != work(candidate):
        return "conflict"
    if re.search(r"v\d+$", expected):
        if not re.search(r"v\d+$", candidate):
            return "unverified"
        return "matched" if expected == candidate else "conflict"
    return "matched"


def audit_json(value: object):
    """Preserve malformed response values as diagnostic strings in JSON audit fields."""
    if isinstance(value, float) and not math.isfinite(value):
        return f"<non-finite:{value}>"
    if isinstance(value, dict):
        return {key: audit_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [audit_json(item) for item in value]
    return value


@dataclass(frozen=True)
class CitationCase:
    document_id: str
    pair_id: str
    ref_id: str
    claim_id: str
    citation_group_id: str
    claim_text: str
    citation_marker: str
    ref_raw: str
    title: str = ""
    doi: str = ""
    url: str = ""
    authors: tuple[str, ...] = ()
    year: str = ""
    context: str = ""
    source_locations: tuple[dict, ...] = ()
    reference_locations: tuple[dict, ...] = ()
    match_status: str = "matched"
    error_message: str = ""
    candidate_ref_ids: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str]:
        return self.document_id, self.pair_id


@dataclass(frozen=True)
class EvidenceSnapshot:
    basis: str
    text: str = ""
    source: str = ""
    url: str = ""
    locations: tuple[dict, ...] = ()
    fulltext_status: str = "not_attempted"
    abstract_status: str = "not_attempted"
    retrieval_status: str = "not_attempted"
    note: str = ""
    fulltext_requests: tuple[dict, ...] = ()
    abstract_requests: tuple[dict, ...] = ()
    converter: str = ""
    identity_status: str = ""
    source_identity: str = ""
    source_version: str = ""
    acquisition: str = ""
    timing: dict | None = None
    cache_hits: dict | None = None
    retrieval: dict | None = None

    def __post_init__(self) -> None:
        supported = {EvidenceBasis.TITLE, EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT, EvidenceBasis.UNAVAILABLE}
        if self.basis not in supported or not isinstance(self.text, str):
            raise ValueError("無效的證據種類或文字。")
        if bool(self.text.strip()) != (self.basis != EvidenceBasis.UNAVAILABLE):
            raise ValueError("證據種類與文字是否存在不一致。")
        if not isinstance(self.locations, (list, tuple)) or not all(
            isinstance(location, dict) for location in self.locations
        ):
            raise ValueError("證據位置須為物件陣列。")
        if self.retrieval is not None and (
                not isinstance(self.retrieval, dict) or not isinstance(self.retrieval.get("version"), str)):
            raise ValueError("檢索紀錄須包含版本。")


@dataclass(frozen=True)
class PreparedReference:
    title: str
    doi: str = ""
    url: str = ""
    identity_status: str = "unverified"
    note: str = ""
    arxiv_id: str = ""
    first_author: str = ""
    publication_year: int | None = None
    requests: tuple[dict, ...] = ()
    version: str = ""
    title_source: str = "bibliography"
    cache_hit: bool = False
    timing: dict | None = None
    unregistered_doi: str = ""  # 書目印的 DOI 不存在、改用篇名查到 ``doi`` 時，保留原本印的那個

    @property
    def identity_state(self) -> str:
        if self.identity_status in CONFLICT_STATUSES:
            return "conflict"
        if self.identity_status in VERIFIED_STATUSES:
            return "checked"
        if self.identity_status in FAILED_STATUSES:
            return "check_failed"
        return "unchecked"

    @property
    def source_identity(self) -> str:
        if self.doi:
            return f"doi:{doi_value(self.doi)}"
        if self.arxiv_id:
            return f"arxiv:{self.arxiv_id.lower()}"
        if self.url:
            return self.url
        return "bibliography:" + fingerprint([self.title, self.first_author, self.publication_year])


@dataclass(frozen=True)
class InputCase:
    case: CitationCase
    reference: PreparedReference | None = None
    evidence: EvidenceSnapshot | None = None
    admitted_snapshot: bool = False
    original_claim: str = ""


def snapshot_binding(case: CitationCase, reference: PreparedReference, evidence: EvidenceSnapshot) -> dict:
    return {
        "version": SNAPSHOT_VERSION,
        "bibliography_fingerprint": fingerprint([case.document_id, case.pair_id, case.ref_id, case.ref_raw,
                                                  case.claim_text, case.doi, case.url, case.title]),
        "reference_fingerprint": fingerprint([reference.source_identity, reference.title,
                                               reference.identity_status, reference.version,
                                               *([reference.unregistered_doi] if reference.unregistered_doi else [])]),
        "content_fingerprint": fingerprint(evidence.text),
        "evidence_fingerprint": fingerprint([evidence.basis, evidence.text, evidence.source, evidence.url,
                                              evidence.locations, evidence.source_identity, evidence.source_version,
                                              evidence.identity_status, evidence.acquisition, evidence.converter]),
        **({"retrieval_version": evidence.retrieval["version"],
            "retrieval_source_sha256": evidence.retrieval.get("source_sha256")} if evidence.retrieval else {}),
    }


def _required_string(obj: dict, key: str) -> str:
    value = obj.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} 必須是非空字串。")
    return value


def _array(obj: dict, key: str, item_type: type, *, required: bool = False) -> tuple:
    values = obj.get(key, None if required else [])
    if not isinstance(values, list) or not all(isinstance(item, item_type) for item in values):
        raise ValueError(f"{key} 的資料型別不符。")
    return tuple(values)


def _string(obj: dict, key: str) -> str:
    value = obj.get(key, "")
    if not isinstance(value, str):
        raise ValueError(f"{key} 必須是字串。")
    return value


def _locations(obj: dict) -> tuple[dict, ...]:
    locations = _array(obj, "source_locations", dict, required=True)
    if not locations:
        raise ValueError("交接項目缺少原文位置。")
    for location in locations:
        _required_string(location, "block_id")
        _required_string(location, "locator")
        start, end, page = (location.get(field) for field in ("line_start", "line_end", "page"))
        if (type(start) is not int or type(end) is not int or not 1 <= start <= end
                or page is not None and (type(page) is not int or page < 1)):
            raise ValueError("交接項目的行號或頁碼無效。")
        box = location.get("bbox")
        if box is not None and (not isinstance(box, list) or len(box) != 4 or not all(
                type(v) in (int, float) and math.isfinite(v) for v in box
        ) or box[0] > box[2] or box[1] > box[3]):
            raise ValueError("交接項目的座標無效。")
    return locations


def _handoff_case(pair: dict, document_id: str, bibliography: dict) -> CitationCase:
    if pair.get("schema_version") != "citation-handoff.v1" or pair.get("document_id") != document_id:
        raise ValueError("引用配對的 schema 或文件 ID 不符。")
    match_status = _required_string(pair, "match_status")
    ref = pair.get("reference")
    candidate_ids = _array(pair, "candidate_ref_ids", str)
    if match_status == "matched":
        if not isinstance(ref, dict):
            raise ValueError("已配對引用缺少書目。")
        ref_id = _required_string(ref, "ref_id")
        if bibliography.get(ref_id) != ref or candidate_ids or pair.get("error_message"):
            raise ValueError(f"引用 {pair.get('pair_id')} 的書目或配對狀態不一致。")
        ref_raw = _required_string(ref, "raw_text")
    elif match_status in {"missing_reference", "ambiguous", "unparsed"} and ref is None:
        if match_status == "ambiguous" and (
            len(set(candidate_ids)) < 2 or any(candidate not in bibliography for candidate in candidate_ids)
        ):
            raise ValueError("歧義配對的候選書目不一致。")
        _required_string(pair, "error_message")
        if match_status != "ambiguous" and candidate_ids:
            raise ValueError("待核對配對的候選或原因不一致。")
        ref, ref_id, ref_raw = {}, "", ""
    else:
        raise ValueError("引用配對狀態無效。")
    locations = _locations(pair)
    if tuple(p["block_id"] for p in locations) != _array(pair, "block_ids", str, required=True):
        raise ValueError("引用配對的位置與區塊不一致。")
    claim, context = _required_string(pair, "claim_text"), _string(pair, "context")
    start, end = pair.get("paragraph_char_start"), pair.get("paragraph_char_end")
    if (start is not None or end is not None) and (
        type(start) is not int or type(end) is not int or not 0 <= start < end <= len(context)
        or context[start:end] != claim
    ):
        raise ValueError("引用句與原文字元範圍不一致。")
    if pair.get("citation_group_id") != pair.get("claim_id"):
        raise ValueError("引用群組與主張 ID 不一致。")
    return CitationCase(
        document_id, _required_string(pair, "pair_id"), ref_id,
        _required_string(pair, "claim_id"), _required_string(pair, "citation_group_id"),
        claim, _required_string(pair, "citation_marker"), ref_raw,
        title=_string(ref, "title"), doi=_string(ref, "doi"), url=_string(ref, "url"),
        authors=_array(ref, "authors", str), year=_string(ref, "year"), context=context,
        source_locations=locations, reference_locations=_locations(ref) if ref else (),
        match_status=match_status, error_message=_string(pair, "error_message"),
        candidate_ref_ids=candidate_ids,
    )


def _validated_batch_cases(payload: dict) -> list[InputCase]:
    document_id = _required_string(payload, "document_id")
    refs = _array(payload, "references", dict, required=True)
    bibliography = {_required_string(ref, "ref_id"): ref for ref in refs}
    if len(bibliography) != len(refs):
        raise ValueError("交接參考文獻 ID 重複。")
    cases = []
    groups = {}
    for group in ("ready_pairs", "review_pairs"):
        for pair in _array(payload, group, dict, required=True):
            case = _handoff_case(pair, document_id, bibliography)
            if (case.match_status == "matched") != (group == "ready_pairs"):
                raise ValueError("配對放在錯誤的交接群組。")
            original = (case.claim_text, case.context, tuple(pair["block_ids"]))
            if groups.setdefault(case.claim_id, original) != original:
                raise ValueError("共引配對的原句、上下文或區塊不一致。")
            cases.append(InputCase(case))
    return cases


def _from_batch(payload: dict) -> list[InputCase]:
    # Scoping rewrites spans and group IDs, so it must not repair malformed input.
    _validated_batch_cases(payload)
    payload, _ = apply_scoped_claims(payload)
    return _validated_batch_cases(payload)


def _from_frozen(payload: dict, *, pinned: bool) -> list[InputCase]:
    cases = []
    for item in _array(payload, "cases", dict, required=True):
        data = item.get("case")
        if not isinstance(data, dict):
            raise ValueError("固定測資缺少 case 物件。")
        for key in ("document_id", "pair_id", "claim_id", "citation_group_id", "claim_text", "citation_marker"):
            _required_string(data, key)
        case = CitationCase(**data)
        for field in ("title", "doi", "url", "year", "context", "error_message"):
            _string(data, field)
        for field in ("authors", "candidate_ref_ids"):
            _array(data, field, str)
        for field in ("source_locations", "reference_locations"):
            _array(data, field, dict)
        if case.match_status not in {"matched", "missing_reference", "ambiguous", "unparsed"}:
            raise ValueError("固定測資的配對狀態無效。")
        if case.match_status != "matched":
            if item.get("reference") is not None or item.get("evidence") is not None:
                raise ValueError("待核對資料不可附上已選定的證據。")
            cases.append(InputCase(case))
            continue
        _required_string(data, "ref_id")
        _required_string(data, "ref_raw")
        reference_data, evidence_data = item.get("reference"), item.get("evidence")
        if not isinstance(reference_data, dict) or not isinstance(evidence_data, dict):
            raise ValueError("固定測資缺少 reference 或 evidence 物件。")
        reference = PreparedReference(**reference_data)
        evidence = EvidenceSnapshot(**evidence_data)
        if not isinstance(reference.title, str) or not reference.title.strip():
            raise ValueError("固定的證據快照須有篇名。")
        if evidence.basis == EvidenceBasis.TITLE and evidence.text != reference.title:
            raise ValueError("篇名備援文字必須與記錄的篇名一致。")
        if len(evidence.text) > MAX_EVIDENCE_CHARS:
            raise ValueError("固定證據超過可審查的字數上限。")
        for field in ("title", "doi", "url", "arxiv_id", "identity_status", "version", "title_source",
                      "unregistered_doi"):
            _string(reference_data, field)
        if reference.publication_year is not None and type(reference.publication_year) is not int:
            raise ValueError("固定證據的出版年份須為整數或空值。")
        for field in ("source", "url", "source_identity", "source_version", "identity_status", "acquisition"):
            _string(evidence_data, field)
        parsed = extract_reference_metadata(case.ref_raw)
        expected_dois = {doi_value(value) for value in (case.doi, parsed.doi) if doi_value(value)}
        if expected_dois and expected_dois != {doi_value(reference.unregistered_doi or reference.doi)}:
            raise ValueError("固定證據的 DOI 與原始書目衝突。")
        expected_arxiv = parsed.arxiv_id.casefold() or arxiv_locator(case.url)
        actual_arxiv = reference.arxiv_id.casefold()
        if expected_arxiv and (
            expected_arxiv != actual_arxiv if re.search(r"v\d+$", expected_arxiv)
            else expected_arxiv != re.sub(r"v\d+$", "", actual_arxiv)
        ):
            raise ValueError("固定證據的 arXiv ID 與原始書目衝突。")
        from src.reference_lookup import TITLE_MATCH, title_similarity

        if any(title_similarity(title, reference.title) < TITLE_MATCH for title in (parsed.title, case.title) if title):
            raise ValueError("固定證據的篇名與原始書目衝突。")
        current = payload["schema_version"] == SNAPSHOT_VERSION
        if current and item.get("binding") != snapshot_binding(case, reference, evidence):
            raise ValueError("固定證據的內容或來源指紋不符。")
        if evidence.source_identity and evidence.source_identity != reference.source_identity:
            raise ValueError("固定證據的來源身分與書目不符。")
        if evidence.source_version and reference.version and evidence.source_version != reference.version:
            raise ValueError("固定證據的來源版本與書目不符。")
        source_metadata = extract_reference_metadata(evidence.url)
        if (source_metadata.doi and reference.doi
                and doi_value(source_metadata.doi) != doi_value(reference.doi)):
            raise ValueError("固定證據網址的 DOI 與書目衝突。")
        source_arxiv = arxiv_locator(evidence.url)
        if arxiv_version_relation(expected_arxiv or reference.arxiv_id, source_arxiv) == "conflict":
            raise ValueError("固定證據網址的 arXiv ID 與書目衝突。")
        admitted = bool(current and pinned and reference.identity_state == "checked" and reference.version
                        and evidence.basis in {EvidenceBasis.FULL_TEXT, EvidenceBasis.ABSTRACT}
                        and evidence.identity_status == "linked_to_checked_reference"
                        and evidence.source_identity == reference.source_identity
                        and evidence.source_version == reference.version and evidence.acquisition
                        and evidence.source and evidence.url
                        and (not re.search(r"v\d+$", expected_arxiv)
                             or arxiv_version_relation(expected_arxiv, source_arxiv) == "matched"))
        if not admitted:
            if reference.identity_state != "conflict":
                reference = replace(reference, identity_status="fixed_unverified", title_source="supplied_snapshot")
            if evidence.identity_status not in CONFLICT_STATUSES:
                evidence = replace(evidence, identity_status="fixed_unverified")
        cases.append(InputCase(case, reference, evidence, admitted))
    return cases


def read_inputs(paths: list[Path], *, trusted_evidence: frozenset[str] = frozenset()) -> list[InputCase]:
    unique = {}
    for path in paths:
        try:
            if path.stat().st_size > MAX_INPUT_BYTES:
                raise ValueError("單一輸入檔超過 64 MiB，請拆成多個批次。")
            raw = path.read_bytes()
            payload = json.loads(raw.decode("utf-8-sig"))
            canonical(payload)
            if not isinstance(payload, dict):
                raise ValueError("頂層資料須為物件。")
            schema = payload.get("schema_version")
            if schema == "citation-batch.v1":
                cases = _from_batch(payload)
            elif schema == "citation-dataset-import.v1":
                from src.stage_two_datasets import read_dataset_inputs
                cases = read_dataset_inputs(payload)
            elif schema in ("stage-two-evidence.v1", SNAPSHOT_VERSION):
                cases = _from_frozen(payload, pinned=sha256(raw).hexdigest() in trusted_evidence)
            else:
                raise ValueError(f"未支援的輸入版本 {schema!r}。")
            for item in cases:
                if item.case.key in unique:
                    raise ValueError(f"重複的 document_id／pair_id：{item.case.key}")
                unique[item.case.key] = item
        except (TypeError, ValueError) as error:
            raise ValueError(f"{path}：{error}") from error
    return sorted(unique.values(), key=lambda item: item.case.key)


def sample_cases(inputs: list[InputCase], *, seed: int, documents: int | None = None,
                 per_document: int | None = None) -> list[InputCase]:
    rng = random.Random(seed)
    groups: dict[str, list[InputCase]] = {}
    for item in sorted(inputs, key=lambda item: item.case.key):
        groups.setdefault(item.case.document_id, []).append(item)
    selected = list(groups)
    if documents is not None:
        if not 1 <= documents <= len(selected):
            raise ValueError("抽樣篇數超出範圍。")
        selected = sorted(rng.sample(selected, documents))
    result = []
    for document_id in selected:
        cases = groups[document_id]
        if per_document is not None:
            if per_document < 1:
                raise ValueError("每篇抽樣筆數至少為一。")
            cases = sorted(rng.sample(cases, min(len(cases), per_document)), key=lambda item: item.case.key)
        result.extend(cases)
    return result
