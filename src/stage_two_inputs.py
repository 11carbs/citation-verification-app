"""Inputs and frozen evidence for the stage-two citation experiment."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
import random

from src.schemas import EvidenceBasis


def canonical(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)


def fingerprint(value: object) -> str:
    return sha256(canonical(value).encode("utf-8")).hexdigest()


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


@dataclass(frozen=True)
class InputCase:
    case: CitationCase
    reference: PreparedReference | None = None
    evidence: EvidenceSnapshot | None = None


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
        ref, ref_id, ref_raw = {}, "", ""
    else:
        raise ValueError("引用配對狀態無效。")
    return CitationCase(
        document_id, _required_string(pair, "pair_id"), ref_id,
        _required_string(pair, "claim_id"), _required_string(pair, "citation_group_id"),
        _required_string(pair, "claim_text"), _required_string(pair, "citation_marker"), ref_raw,
        title=_string(ref, "title"), doi=_string(ref, "doi"), url=_string(ref, "url"),
        authors=_array(ref, "authors", str), year=_string(ref, "year"), context=_string(pair, "context"),
        source_locations=_array(pair, "source_locations", dict),
        reference_locations=_array(ref, "source_locations", dict),
        match_status=match_status, error_message=_string(pair, "error_message"),
        candidate_ref_ids=candidate_ids,
    )


def _from_batch(payload: dict) -> list[InputCase]:
    document_id = _required_string(payload, "document_id")
    refs = _array(payload, "references", dict, required=True)
    bibliography = {_required_string(ref, "ref_id"): ref for ref in refs}
    if len(bibliography) != len(refs):
        raise ValueError("交接參考文獻 ID 重複。")
    cases = []
    for group in ("ready_pairs", "review_pairs"):
        for pair in _array(payload, group, dict, required=True):
            case = _handoff_case(pair, document_id, bibliography)
            if (case.match_status == "matched") != (group == "ready_pairs"):
                raise ValueError("配對放在錯誤的交接群組。")
            cases.append(InputCase(case))
    return cases


def _from_frozen(payload: dict) -> list[InputCase]:
    cases = []
    for item in _array(payload, "cases", dict, required=True):
        data = item.get("case")
        if not isinstance(data, dict):
            raise ValueError("固定測資缺少 case 物件。")
        for key in ("document_id", "pair_id", "claim_id", "citation_group_id", "claim_text", "citation_marker"):
            _required_string(data, key)
        case = CitationCase(**data)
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
        cases.append(InputCase(case, reference, evidence))
    return cases


def read_inputs(paths: list[Path]) -> list[InputCase]:
    unique = {}
    for path in paths:
        try:
            payload = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(payload, dict):
                raise ValueError("頂層資料須為物件。")
            schema = payload.get("schema_version")
            if schema == "citation-batch.v1":
                cases = _from_batch(payload)
            elif schema == "stage-two-evidence.v1":
                cases = _from_frozen(payload)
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
