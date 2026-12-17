"""Orchestrate adapters without coupling the website to either implementation."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from src.adapters import (
    JevAdapter,
    JevJudgmentResult,
    JudgmentStatus,
    ReferenceLookupAdapter,
    ReferenceLookupResult,
)
from src.complete_source import complete_text
from src.reference_metadata import extract_reference_metadata
from src.source_evidence import EvidenceResolver, SourceEvidence
from src.schemas import (
    AnalysisRow,
    CitationPair,
    EvidenceBasis,
    MethodResult,
    ReferenceMatchStatus,
    SourceStatus,
    SupportBand,
)


def run_method_a_pipeline(
    pairs: list[CitationPair],
    reference_adapter: ReferenceLookupAdapter | None,
    jev_adapter: JevAdapter,
    *,
    prepare_reference: Callable[[CitationPair], ReferenceLookupResult] | None = None,
    evidence_resolver: EvidenceResolver | None = None,
) -> list[AnalysisRow]:
    """Read local metadata first and defer every abstract lookup until Q1 passes.

    傳 ``evidence_resolver`` 時改走現行架構第 5 點：先由第二人的取證層拿到同一份
    證據（全文優先、退摘要），再交給 adapter 判定。Q1 仍然會問，但它已經不決定
    要不要取證。不傳的話維持原本的分階段查摘要，既有呼叫端不受影響。
    """

    rows: list[AnalysisRow] = []
    batch_error = ""
    for pair in pairs:
        if pair.match_status is ReferenceMatchStatus.MISSING_REFERENCE:
            rows.append(AnalysisRow(pair=pair))
            continue

        if batch_error:
            reference = ReferenceLookupResult(pair.ref_number, "")
            judgment = JevJudgmentResult(status=JudgmentStatus.BATCH_STOPPED, error_message=batch_error)
        else:
            if evidence_resolver is not None:
                reference, judgment = _judge_with_evidence(
                    pair, evidence_resolver, jev_adapter,
                )
            else:
                reference, judgment = _judge_pair(
                    pair, reference_adapter, jev_adapter, prepare_reference,
                )
            if judgment.stop_batch:
                batch_error = judgment.error_message
        source_status = reference.source_status
        stopped = judgment.status is JudgmentStatus.STOPPED
        if stopped and source_status is SourceStatus.PENDING:
            source_status = SourceStatus.SKIPPED
        method_a = MethodResult(
            support_score=judgment.support_score,
            evidence_basis=judgment.evidence_basis,
            source_status=source_status,
            band_override=(
                SupportBand.UNSUPPORTED if stopped
                else SupportBand.UNVERIFIABLE
                if judgment.status is JudgmentStatus.UNVERIFIABLE
                else None
            ),
        )
        rows.append(
            AnalysisRow(
                pair=pair,
                method_a=method_a,
                judgment=judgment,
                reference=reference,
            )
        )
    return rows


def _judge_with_evidence(
    pair: CitationPair,
    resolver: EvidenceResolver,
    jev_adapter: JevAdapter,
) -> tuple[ReferenceLookupResult, JevJudgmentResult]:
    """先取證、再判定。取證失敗不可以變成判斷結果。"""

    try:
        evidence = resolver.resolve(pair)
    except Exception as error:
        # 取證層自己壞掉，與「這篇沒有開放存取全文」是兩回事，不可以混
        return ReferenceLookupResult(pair.ref_number, ""), JevJudgmentResult(
            status=JudgmentStatus.REFERENCE_ERROR,
            error_message=f"取得來源內容時發生錯誤（{type(error).__name__}）。",
        )
    metadata = extract_reference_metadata(pair.ref_raw)
    reference = evidence.reference or ReferenceLookupResult(pair.ref_number, metadata.title)
    if not reference.title.strip():
        # Q1 要篇名。取證層交回的紀錄沒有篇名時補上本機解析出來的
        reference = replace(reference, title=metadata.title)
    if reference.ref_number != pair.ref_number:
        # 取證層交回別筆 ref 的結果，拿去比對會產生假的「引用與來源不符」
        return ReferenceLookupResult(pair.ref_number, ""), JevJudgmentResult(
            status=JudgmentStatus.REFERENCE_ERROR,
            error_message=f"取得的來源 ref 編號（{reference.ref_number}）與這一筆不符。",
        )
    reference = _with_evidence_provenance(reference, evidence)
    try:
        text = complete_text(evidence.text) if evidence.basis is EvidenceBasis.FULL_TEXT else evidence.text
        kwargs = {"evidence_text": text, "evidence_basis": evidence.basis}
        if evidence.basis is EvidenceBasis.FULL_TEXT and getattr(jev_adapter, "complete_source", False):
            def fetch_fallback_abstract():
                nonlocal reference
                found = resolver.resolve_abstract(pair)
                if found.source_status is SourceStatus.GOT_ABSTRACT:
                    reference = replace(reference, abstract=found.abstract,
                                        abstract_source=found.abstract_source, abstract_url=found.abstract_url,
                                        source_status=found.source_status, attempts=found.attempts)
                return found

            kwargs["fallback_abstract"] = fetch_fallback_abstract
        judgment = jev_adapter.judge(pair, reference, **kwargs)
        if evidence.note and not judgment.error_message:
            judgment = replace(judgment, error_message=evidence.note)
    except Exception as error:  # noqa: BLE001
        # 一筆壞掉不可以炸掉整批。實測過：使用者上傳一個編碼壞掉的檔案，
        # 切句那一步丟 IndexError，整個 run 沒有任何結果，連其他 ref 本來
        # 拿得到的證據也一起沒了。這裡記成錯誤，不是記成判斷結果。
        return reference, JevJudgmentResult(
            status=JudgmentStatus.SUPPORT_ERROR,
            error_message=f"判斷這一筆時發生錯誤（{type(error).__name__}）。",
        )
    return reference, judgment


def _with_evidence_provenance(
    reference: ReferenceLookupResult, evidence: SourceEvidence,
) -> ReferenceLookupResult:
    """把證據的來源與取得過程寫進輸出表看得到的欄位。

    不做的話，手動上傳與全文那兩條路在表上完全沒有痕跡：「摘要查詢紀錄」
    「摘要來源網址」「方法 A 摘要來源」三欄都是空的，評估時分不出哪幾列的證據
    是使用者給的、哪幾列是系統自己找到的，手動上傳失敗的原因也看不到。
    這兩件事都是這個專案列出的常犯錯誤。

    ``source_note``（輸出表的「摘要查詢紀錄」）用**接的**，不是只在空的時候補：
    退摘要那條路上查詢層已經寫了自己的紀錄，只在空的時候補的話，手動上傳為什麼
    沒能用就永遠寫不進去——而「退摘要」正是最常見的 fallback。

    不碰 ``abstract_source`` 與 ``abstract_url``：那兩欄在共用輸出格式裡指的是
    摘要的來源，把全文網址或上傳的檔名塞進去會讓欄位含義變掉（「摘要來源網址」
    還是用 LinkColumn 渲染的，填檔名會變成點不開的死連結）。證據的來源與檔名
    已經寫在 note 裡。
    """

    if not evidence.note or evidence.note in reference.source_note:
        return reference
    note = "；".join(part for part in (evidence.note, reference.source_note) if part)
    return replace(reference, source_note=note)


def _judge_pair(
    pair: CitationPair,
    reference_adapter: ReferenceLookupAdapter | None,
    jev_adapter: JevAdapter,
    prepare_reference: Callable[[CitationPair], ReferenceLookupResult] | None,
) -> tuple[ReferenceLookupResult, JevJudgmentResult]:
    try:
        if prepare_reference is None:
            metadata = extract_reference_metadata(pair.ref_raw)
            reference = ReferenceLookupResult(
                ref_number=pair.ref_number,
                title=metadata.title,
                doi=metadata.doi,
                url=metadata.url,
                source_note=metadata.parse_note,
            )
        else:
            reference = _validate_reference(pair, prepare_reference(pair))
    except Exception as error:
        return ReferenceLookupResult(pair.ref_number, ""), JevJudgmentResult(
            status=JudgmentStatus.REFERENCE_ERROR,
            error_message=f"無法讀取本筆書目資料（{type(error).__name__}）。",
        )
    if reference_adapter is None:
        judgment = jev_adapter.judge(pair, reference)
        if judgment.status is JudgmentStatus.UNVERIFIABLE and not judgment.error_message:
            # 這一輪根本沒接摘要查詢（離線批次、單元測試）。不寫清楚的話，
            # 輸出會是「無法查核 ＋ 來源狀態待查詢 ＋ 原因全空」，
            # 看的人分不出是查過查不到、還是沒查。
            judgment = replace(
                judgment,
                error_message="本次未接上摘要查詢，沒有可用的內容證據。",
            )
        return reference, judgment

    def lookup_abstract() -> ReferenceLookupResult:
        nonlocal reference
        try:
            found = _validate_reference(pair, reference_adapter.lookup(pair))
            reference = replace(
                found,
                title=reference.title or found.title,
                doi=reference.doi or found.doi,
                url=reference.url or found.url,
            )
        except Exception as error:
            reference = replace(
                reference,
                abstract="",
                abstract_source="",
                source_status=SourceStatus.LOOKUP_FAILED,
                error_message=f"摘要查詢失敗，無法確認摘要（{type(error).__name__}）。",
            )
        if reference.source_status is SourceStatus.NOT_FOUND and not reference.error_message:
            reference = replace(
                reference, error_message="摘要查詢未找到可確認的文獻。",
            )
        return reference

    judgment = jev_adapter.judge(pair, reference, lookup_abstract=lookup_abstract)
    return reference, judgment


def _validate_reference(pair: CitationPair, reference: ReferenceLookupResult) -> ReferenceLookupResult:
    """Validate the handoff before using evidence from another module."""
    if not isinstance(reference, ReferenceLookupResult):
        raise TypeError("Expected ReferenceLookupResult")
    if type(reference.ref_number) is not int or reference.ref_number != pair.ref_number:
        raise ValueError("Reference number does not match the citation pair")
    if not isinstance(reference.source_status, SourceStatus) or any(
        not isinstance(value, str)
        for value in (
            reference.title,
            reference.doi,
            reference.url,
            reference.abstract,
            reference.error_message,
            reference.source_note,
            reference.abstract_source,
        )
    ):
        raise TypeError("Invalid reference fields")
    has_abstract = bool(reference.abstract.strip())
    if reference.source_status is SourceStatus.GOT_ABSTRACT and not has_abstract:
        raise ValueError("The source reported an abstract but supplied none")
    if reference.source_status is SourceStatus.NO_ABSTRACT and has_abstract:
        raise ValueError("The source reported no abstract but supplied one")
    return reference

