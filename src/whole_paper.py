"""First-pass whole-paper citation extraction from a converted document.

Only explicit numeric and author-year citations are matched. Unclear matches stay
unresolved; this module never searches for substitute sources or judges support.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from src.citation_parser import CitationParseError, extract_citation_groups, split_claim_segments
from src.document_conversion import ConvertedDocument, _pdf_keep_hyphen
from src.document_handoff import CitationHandoff, ReferenceCandidate, SourceLocation
from src.reference_title import extract_reference_title


@dataclass(frozen=True)
class ExtractionIssue:
    code: str
    message: str


@dataclass(frozen=True)
class WholePaperOutcome:
    document_id: str
    section_found: bool
    references: tuple[ReferenceCandidate, ...]
    pairs: tuple[CitationHandoff, ...]
    issues: tuple[ExtractionIssue, ...]


@dataclass(frozen=True)
class _Line:
    text: str
    block_id: str
    locator: str
    line_number: int
    page: int | None
    bbox: tuple[float, ...] | None


@dataclass(frozen=True)
class _Paragraph:
    text: str
    block_ids: tuple[str, ...]
    source_locations: tuple[SourceLocation, ...]
    lines: tuple[_Line, ...]


@dataclass(frozen=True)
class _Mention:
    marker: str
    start: int = 0
    number: int | None = None
    note_key: str = ""
    target_id: str = ""
    first_author: str = ""
    coauthors: tuple[str, ...] = ()
    first_initials: str = ""
    year: str = ""
    author_form: str = ""
    author_marker: str = ""
    unparsed: bool = False
    uncertain_numeric: bool = False


_REF_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*)?(?:(?:\d+|[IVX]+)[.)]\s+)?"
    r"(?:references|bibliography|bibliographical references|works cited|參考文獻|参考文献|參考資料|参考资料)(?:\*\*)?\s*:?\s*$",
    re.I,
)
_NUMERIC_REF = re.compile(r"^\s*(?:\[(?P<bracket>\d+)\]|(?P<plain>[1-9]\d{0,2})[.)])(?:\s+(?P<entry>\S.*))?\s*$")
_PDF_LICENSE_FOOTER = re.compile(
    r"^(?:Authorized licensed use limited to:|Downloaded on .+ from IEEE Xplore\.|"
    r"Restrictions apply\.|PLOS ONE\s*\|\s*https?://doi\.org/)",
    re.I,
)
_PDF_FRONTMATTER = re.compile(
    r"^(?:Citation|Editor|Received|Accepted|Published|Copyright|"
    r"Funding|Competing interests|Data Availability):", re.I,
)
_REFERENCE_END_HEADING = re.compile(
    r"^(?:author biographies|biographies|about the authors|author information|作者簡介|著者簡介)$",
    re.I,
)
_REFERENCE_END_NOTICE = re.compile(r"^How to cite this article\s*:", re.I)
_TABLE_CAPTION = re.compile(r"^\s*Table\s+\d+[.:]", re.I)
_APPENDIX_HEADING = re.compile(r"^[A-Z]\.?(?:\d+\.)?\s+[A-Z][A-Za-z][A-Za-z ]{4,80}$")
_AUTHOR_BIO_START = re.compile(
    r"^[A-Z][A-Za-z .'-]{2,80}(?:\s*\([^)]{1,45}\))?\s+received\s+(?:his|her|the|a)\b",
    re.I,
)
_NOTE_REF = re.compile(r"^\s*\[\^(?P<key>[A-Za-z0-9_-]+)\]:\s*(?P<entry>\S.*)$")
_NOTE_MARKER = re.compile(r"\[\^(?P<key>[A-Za-z0-9_-]+)\](?!:)")
_STRUCT_REF = re.compile(r"^\s*\[@(?P<key>[A-Za-z0-9_-]+)\](?:\s+(?P<entry>\S.*))?\s*$")
_STRUCT_MARKER = re.compile(r"\[@(?P<key>[A-Za-z0-9_-]+)\]")
_SUPERSCRIPT = re.compile(r"\^\{(?P<body>\d+(?:\s*[,;–-]\s*\d+)*)\}")
_PAREN_NUMERIC = re.compile(r"\((?P<body>\d{1,3}(?:\s*[-–—]\s*\d{1,3})?"
                            r"(?:\s*[,;]\s*\d{1,3}(?:\s*[-–—]\s*\d{1,3})?)*)\)")
_UNICODE_SUP = re.compile(r"(?<=[.!?。！？])(?P<body>[⁰¹²³⁴⁵⁶⁷⁸⁹]+)(?=[.,;:!?。！？\s]|$)")
_SUP_TRANSLATION = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹", "0123456789")
_YEAR = r"(?:(?:18|19|20)\d{2}[a-z]?|n\.\s*d\.)"
_AUTHOR_REF = re.compile(
    rf"^\s*(?P<authors>[A-ZÀ-ÖØ-Þ\u3400-\u9fff][^()（）\n]{{1,650}}?)(?:\s*\(Eds?\.\)\.?)?\s*"
    rf"[（(](?P<year>{_YEAR})(?:,\s*[^()（）]+)?[）)]\s*[.,。]?\s*(?=\S)",
    re.I,
)
_APA_PERSON_START = re.compile(
    r"^(?:(?i:van|von|de|da|di|del|la|le|der)\s+)*"
    r"[A-ZÀ-ÖØ-Þ][a-zA-ZÀ-ÖØ-öø-ÿĀ-ɏ'’\-]+"
    r"(?:\s+[a-zA-ZÀ-ÖØ-öø-ÿĀ-ɏ'’\-]+){0,5},\s*[A-ZÀ-ÖØ-Þ](?:\.|\s*[-–])"
)
_CJK = r"[\u3400-\u9fff]"
_PDF_PROSE_START = re.compile(r"^[a-zà-öø-ÿ\u3400-\u9fff（(“「]")
_AUTHOR_LIST_START = re.compile(r"^[A-ZÀ-ÖØ-Þ][\w'’\-]+,\s*[A-Z](?:\.|[A-Z]?\.)")
_ACL_REF = re.compile(
    r"^\s*(?P<authors>[A-ZÀ-ÖØ-Þ][^\n]{2,450}?)\.\s+"
    r"(?P<year>(?:19|20)\d{2}[a-z]?)\.\s+\S",
)
_SURNAME = (
    r"(?:(?i:van(?:\s+der)?|von|de(?:\s+la)?|del|da|di|le|la)\s+)?"
    r"[A-ZÀ-ÖØ-Þ][a-zA-ZÀ-ÖØ-öø-ÿĀ-ɏ'’\-]+"
)
_INITIAL = r"[A-ZÀ-ÖØ-Þ]\.(?:[-–][A-ZÀ-ÖØ-Þ]\.)?"
_CITE_NAME = rf"(?:{_INITIAL}\s*)*{_SURNAME}"
_AUTHOR_JOIN = r"(?:\s*[,，]\s*(?:(?i:and)\s+|&\s*)?|\s+(?i:and)\s+|\s*&\s*|、)"
_AUTHOR_CITE = rf"(?:{_CITE_NAME})(?:{_AUTHOR_JOIN}(?:{_CITE_NAME}))*|{_CJK}{{2,4}}(?<![等])"
_ET_AL = r"(?:,?\s+(?i:et\s+al\.)|\s*等人)"
_YEAR_LIST = rf"{_YEAR}(?:\s*[,，]\s*{_YEAR})*"
_PAREN_CITATION = re.compile(r"(?:\((?P<body>[^()（）]{1,1200})\)|（(?P<wide_body>[^()（）]{1,1200})）)")
_CITATION_INTRO = re.compile(r"^\s*(?:(?:see(?: also)?|cf\.|e\.g\.,?)\s+)+", re.I)
_ORGANIZATION = r"[A-Z][A-Za-z]+(?:\s+(?:[A-Z][A-Za-z]+|on|in|the|of|for)){1,12}"
_PERIODICAL_ISSUE = re.compile(
    rf"^(?P<title>{_ORGANIZATION}),\s*\d+(?:\(\d+\))?\.\s+Special Issue\b", re.I,
)
_ORG_ITEM = re.compile(
    rf"^(?P<authors>(?:{_CITE_NAME}\s*&\s*)?{_ORGANIZATION})\s*[,，]\s*(?P<years>{_YEAR_LIST})$"
)
_PAREN_ITEM = re.compile(
    rf"^\s*(?P<authors>{_AUTHOR_CITE})(?P<etal>{_ET_AL})?"
    rf"\s*[,，]\s*(?P<years>{_YEAR_LIST})(?:\s*[,，].*)?$",
)
_NARRATIVE = re.compile(
    rf"(?<![a-zA-ZÀ-ÖØ-öø-ÿĀ-ɏ])(?P<authors>{_AUTHOR_CITE})(?P<etal>{_ET_AL})?"
    rf"\s*[（(](?P<years>{_YEAR_LIST})[）)]",
)
_QUOTED_EXAMPLE = re.compile(r'(?:“[^”]*”|"[^"]*"|‘[^’]*’)', re.S)
_EXAMPLE_PREFIX = re.compile(r"(?:for example|e\.g\.|such as|like)\s*,?\s*$", re.I)
_DOI = re.compile(r"\b10\.\d{4,9}/[^\s,;]+", re.I)
_URL = re.compile(r"https?://[^\s<>]+", re.I)
_LIKELY_AUTHOR_YEAR = re.compile(r"^[A-ZÀ-ÖØ-Þ][\w'’\-]+(?:\s+et\s+al\.)?\s+(?:19|20)\d{2}[a-z]?$", re.I)
_NUMERIC_LIKE = re.compile(
    r"\[\s*\d+(?:\s*[-–—]\s*\d+)?"
    r"(?:\s*[,;]\s*\d+(?:\s*[-–—]\s*\d+)?)*\s*\]"
    r"(?:\s*[-–—]\s*\[\s*\d+\s*\])?"
)
_SECTION_NAME = (
    r"Abstract|Summary|Background|Introduction|Related Work|Literature Review|"
    r"Methods?|Materials and Methods|Methodology|Results?|Results and Discussion|"
    r"Discussion|Conclusions?|Evaluation|Limitations|Future Work|"
    r"摘要|背景|前言|引言|緒論|相關研究|文獻探討|研究方法|方法|結果|討論|結論|限制"
)
_SECTION_HEADING = re.compile(
    rf"^(?:#{{1,6}}\s*)?(?:\d+(?:\.\d+)*[.)]?\s+)?(?:{_SECTION_NAME})\s*[:：]?\s*$",
    re.I,
)
_LETTERED_PDF_HEADING = re.compile(r"^[A-Z]\.\s+[A-Z][A-Z0-9 /&()\-]{4,90}$")
_PDF_SPACED_NUMERIC = re.compile(
    r"\[(?P<body>\d+(?:\s*[-–—]\s*\d+)?"
    r"(?:\s*[,;]\s*\d+(?:\s*[-–—]\s*\d+)?)*"
    r"\s+\d+(?:\s*[-–—]\s*\d+)?)\]"
)
_INLINE_SECTION_LABEL = re.compile(
    rf"^(?:{_SECTION_NAME})\s*[:：]\s+(?=\S)", re.I,
)


def _lines(document: ConvertedDocument) -> list[_Line]:
    return [
        _Line(line, block.block_id, block.locator, number, block.page, block.bbox)
        for block in document.blocks
        for number, line in enumerate(block.markdown.splitlines(), 1)
    ]


def _chart_blocks(document):
    """Mark small legend blocks surrounded by a vertical run of axis labels."""
    if document.source_format != "pdf":
        return set()
    ticks = {}
    for block in document.blocks:
        if block.bbox and re.fullmatch(r"[−-]?\d+(?:[.-]\d+)?", block.markdown.strip()):
            x, y, right, bottom = block.bbox
            if right - x <= 32 and bottom - y <= 14:
                ticks.setdefault(block.page, []).append((x, y))
    legends = set()
    for block in document.blocks:
        if not block.bbox or not re.search(r"\[\d+\]", block.markdown):
            continue
        x, y, right, bottom = block.bbox
        lines = block.markdown.splitlines()
        if right - x > 145 or len(lines) < 3 or max(map(len, lines)) > 42:
            continue
        nearby = [(a, b) for a, b in ticks.get(block.page, ())
                  if x - 145 < a < x and y - 75 <= b <= bottom + 75]
        if any(len({round(b) for a, b in nearby if abs(a-axis) < 4}) >= 3
               for axis, _ in nearby):
            legends.add(block.block_id)
    return legends


def _table_block_ids(document: ConvertedDocument) -> set[str]:
    """Exclude PDF table cells when overlapping text blocks lead to a caption."""
    excluded = {block.block_id for block in document.blocks if block.locator.endswith("/table")}
    if document.source_format != "pdf":
        return excluded
    blocks = [block for block in document.blocks if block.page and block.bbox]
    for caption in blocks:
        if not _TABLE_CAPTION.match(caption.markdown):
            continue
        candidates = [
            block for block in blocks if block.page == caption.page
            and block.block_id != caption.block_id
            and caption.bbox[1] - 450 <= block.bbox[1] < caption.bbox[1]
            and block.bbox[3] <= caption.bbox[1] + 4
        ]
        neighbors: dict[str, set[str]] = {block.block_id: set() for block in candidates}
        for index, left in enumerate(candidates):
            for right in candidates[index + 1:]:
                horizontal = min(left.bbox[2], right.bbox[2]) - max(left.bbox[0], right.bbox[0])
                vertical = min(left.bbox[3], right.bbox[3]) - max(left.bbox[1], right.bbox[1])
                if horizontal > 5 and vertical > 5:
                    neighbors[left.block_id].add(right.block_id)
                    neighbors[right.block_id].add(left.block_id)
        by_id = {block.block_id: block for block in candidates}
        seen: set[str] = set()
        for block in candidates:
            if block.block_id in seen or not neighbors[block.block_id]:
                continue
            component = {block.block_id}
            seen.add(block.block_id)
            pending = [block.block_id]
            while pending:
                for item in neighbors[pending.pop()] - seen:
                    seen.add(item)
                    component.add(item)
                    pending.append(item)
            if max(by_id[item].bbox[3] for item in component) >= caption.bbox[1] - 50:
                excluded.update(component)
    return excluded


def _locations(lines: list[_Line]) -> tuple[SourceLocation, ...]:
    locations: list[SourceLocation] = []
    for line in lines:
        if locations and locations[-1].block_id == line.block_id:
            last = locations[-1]
            locations[-1] = SourceLocation(last.block_id, last.locator, last.line_start,
                                           line.line_number, last.page, last.bbox)
        else:
            locations.append(SourceLocation(line.block_id, line.locator, line.line_number,
                                            line.line_number, line.page, line.bbox))
    return tuple(locations)


def _open_citation(text: str) -> bool:
    return (
        text.count("(") > text.count(")") or text.count("（") > text.count("）")
        or bool(re.search(r"\bet\s+al\.$", text, re.I))
    )


def _paragraphs(lines: list[_Line]) -> list[_Paragraph]:
    paragraphs: list[_Paragraph] = []
    current: list[_Line] = []
    for original in [*lines, _Line("", "", "", 0, None, None)]:
        heading = bool(
            (original.page is None or original.line_number == 1
             or (current and re.search(r"[.!?。！？]\s*$", current[-1].text)))
            and (_SECTION_HEADING.fullmatch(original.text.strip())
                 or (original.page is not None
                     and (_LETTERED_PDF_HEADING.fullmatch(original.text.strip())
                          or re.fullmatch(r"\d+(?:\.\d+){1,4}\s+[\u3400-\u9fff][^。！？；\[\]()]{1,45}",
                                          original.text.strip()))))
        )
        previous = current[-1] if current else None
        citation_continues = bool(previous and previous.page and _open_citation(
            " ".join(item.text.strip() for item in current[-8:]),
        ))
        bridge_blocks = bool(
            previous and original.text.strip() and not heading
            and original.block_id != previous.block_id
            and previous.page is not None and previous.page == original.page
            and previous.bbox and original.bbox
            and abs(previous.bbox[0] - original.bbox[0]) < 30
            and -3 <= original.bbox[1] - previous.bbox[3] <= 19
            and (not re.search(_CJK, original.text)
                 or original.bbox[0] <= previous.bbox[0] + 5)
            and not _SECTION_HEADING.fullmatch(previous.text.strip())
            and (citation_continues or _PDF_PROSE_START.match(original.text.strip())
                 or (re.search(_CJK, previous.text)
                     and re.match(r"^[A-ZÀ-ÖØ-Þ]", original.text.strip())))
            and (citation_continues or not re.search(r"[.!?。！？]\s*$", previous.text.strip()))
            and not re.match(r"^(?:Table|Figure|Fig\.|Source|Note)\b", original.text.strip(), re.I)
        )
        if (not original.text.strip() or heading
                or (current and original.block_id != current[-1].block_id
                    and not bridge_blocks)):
            if current:
                paragraphs.append(_Paragraph(
                    _join_prose_lines(current),
                    tuple(dict.fromkeys(item.block_id for item in current)), _locations(current),
                    tuple(current),
                ))
                current = []
        if original.text.strip() and not heading:
            line = original
            if not current:
                cleaned = _INLINE_SECTION_LABEL.sub("", line.text.strip())
                if cleaned != line.text.strip():
                    line = _Line(cleaned, line.block_id, line.locator, line.line_number,
                                 line.page, line.bbox)
            current.append(line)
    # A figure can occupy the top of the right column while a sentence at the
    # bottom of the left column resumes below it.  Join that continuation
    # before considering the next page; otherwise a lower-case fragment such
    # as "graph traversal ... [4]–[7]" becomes a claim with no subject.
    remove: set[int] = set()
    for index, paragraph in enumerate(paragraphs):
        last = paragraph.lines[-1]
        citation_continues = _open_citation(paragraph.text)
        if (last.page is None or last.bbox is None or last.bbox[3] < 680
                or last.bbox[0] >= 200
                or (not citation_continues and re.search(r"[.!?。！？]\s*$", paragraph.text))):
            continue
        continuation = next((j for j in range(index + 1, len(paragraphs))
                             if j not in remove
                             and paragraphs[j].lines[0].page == last.page
                             and paragraphs[j].lines[0].bbox
                             and paragraphs[j].lines[0].bbox[0] >= last.bbox[0] + 150
                             # Diagram labels also sit in the right column and
                             # can start with a lower-case word.  A prose
                             # continuation must occupy a column-sized block.
                             and (paragraphs[j].lines[0].bbox[2]
                                  - paragraphs[j].lines[0].bbox[0]) >= 160
                             and paragraphs[j].lines[0].bbox[1] < last.bbox[1] - 10
                             and len(paragraphs[j].text) > 20
                             and (re.match(r"^[a-zà-öø-ÿ]", paragraphs[j].text)
                                  or (citation_continues and re.match(
                                      rf"^(?:{_SURNAME}[,;]|[（(]?(?:{_YEAR}))", paragraphs[j].text))
                                  or (paragraph.text.endswith("-")
                                      and re.match(r"^[A-Za-zÀ-ÖØ-öø-ÿ]", paragraphs[j].text)))), None)
        if continuation is None:
            continue
        merged_lines = paragraph.lines + paragraphs[continuation].lines
        next_text = paragraphs[continuation].text
        if paragraph.text.endswith("-"):
            left = re.search(r"([A-Za-zÀ-ÖØ-öø-ÿ]+)-$", paragraph.text)
            right = re.match(r"([A-Za-zÀ-ÖØ-öø-ÿ]+)", next_text)
            keep = bool(left and right and _pdf_keep_hyphen(left[1], right[1], set()))
            combined = paragraph.text + next_text if keep else paragraph.text[:-1] + next_text
        else:
            combined = _join_prose_lines(list(merged_lines))
        paragraphs[index] = _Paragraph(
            combined,
            tuple(dict.fromkeys(line.block_id for line in merged_lines)),
            _locations(list(merged_lines)), merged_lines,
        )
        remove.add(continuation)
    paragraphs = [paragraph for index, paragraph in enumerate(paragraphs) if index not in remove]

    # In two-column PDFs a sentence may resume on the next page after a
    # figure/table.  Bridge only a clear grammatical continuation; retain
    # both pages in the source locations.
    remove: set[int] = set()
    for index, paragraph in enumerate(paragraphs):
        last = paragraph.lines[-1]
        hyphenated = paragraph.text.endswith("-")
        citation_continues = _open_citation(paragraph.text)
        url_wrap = paragraph.text.endswith(("https://", "http://"))
        grammatical = bool(re.search(
            r"\b(?:are|is|were|was|with|and|of|to|the|for)\s*$",
            paragraph.text, re.I))
        top_of_page = bool(last.bbox and last.bbox[3] >= 680)
        if (not last.bbox or last.page is None or last.bbox[3] < 680
                or (not citation_continues and re.search(r"[.!?。！？]\s*$", paragraph.text))
                or not (hyphenated or grammatical or top_of_page)):
            continue
        next_page = last.page + 1
        continuation = next((j for j in range(index + 1, len(paragraphs))
                             if j not in remove
                             and paragraphs[j].lines[0].page == next_page
                             and (hyphenated or grammatical or (
                                 url_wrap and paragraphs[j].lines[0].bbox
                                 and paragraphs[j].lines[0].bbox[1] < 140
                                 and re.match(r"[\w.-]+\.[a-z]{2,}\b", paragraphs[j].text)
                             ) or (
                                 paragraphs[j].lines[0].bbox
                                 and paragraphs[j].lines[0].bbox[1] < 140
                                 and abs(paragraphs[j].lines[0].bbox[0] - last.bbox[0]) < 35))
                             and (len(paragraphs[j].text) > 20
                                  and (re.match(r"^[a-zà-öø-ÿ]", paragraphs[j].text)
                                       or (citation_continues and re.match(
                                           rf"^(?:{_SURNAME}[,;]|[（(]?(?:{_YEAR}))", paragraphs[j].text))
                                  or (citation_continues and re.match(
                                      rf"^(?:{_SURNAME}[,;]|[（(]?(?:{_YEAR}))", paragraphs[j].text))
                                       or (re.search(_CJK, paragraph.text)
                                           and _PDF_PROSE_START.match(paragraphs[j].text)))
                                  or (grammatical and last.bbox[0] >= 200
                                      and paragraphs[j].lines[0].bbox
                                      and paragraphs[j].lines[0].bbox[0] < 190
                                      and paragraphs[j].lines[0].bbox[1] < 140
                                      and re.match(r"^[A-Z][a-z]+\s+\[\d+\]", paragraphs[j].text)))), None)
        if continuation is None:
            continue
        merged_lines = paragraph.lines + paragraphs[continuation].lines
        next_text = paragraphs[continuation].text
        if url_wrap:
            combined = paragraph.text + next_text
        elif hyphenated:
            left = re.search(r"([A-Za-zÀ-ÖØ-öø-ÿ]+)-$", paragraph.text)
            right = re.match(r"([A-Za-zÀ-ÖØ-öø-ÿ]+)", next_text)
            keep = bool(left and right and _pdf_keep_hyphen(left[1], right[1], set()))
            combined = paragraph.text + next_text if keep else paragraph.text[:-1] + next_text
        else:
            combined = _join_prose_lines(list(merged_lines))
        paragraphs[index] = _Paragraph(
            combined,
            tuple(dict.fromkeys(line.block_id for line in merged_lines)),
            _locations(list(merged_lines)), merged_lines,
        )
        remove.add(continuation)
    return [paragraph for index, paragraph in enumerate(paragraphs) if index not in remove]


def _join_prose_lines(lines: list[_Line]) -> str:
    text = ""
    for line in lines:
        part = " ".join(line.text.split())
        if text and part:
            if (line.page is None
                    or not re.search(rf"{_CJK}$", text)
                    or not re.match(_CJK, part)):
                text += " "
        text += part
    return text


def _segment_locations(paragraph: _Paragraph, start: int | None,
                       end: int | None) -> tuple[SourceLocation, ...]:
    if start is None or end is None:
        return paragraph.source_locations
    selected: list[_Line] = []
    offset = 0
    for line in paragraph.lines:
        normalized = " ".join(line.text.split())
        line_start = paragraph.text.find(normalized, offset)
        if line_start < 0:
            return paragraph.source_locations
        line_end = line_start + len(normalized)
        if start < line_end and end > line_start:
            selected.append(line)
        offset = line_end
    return _locations(selected) or paragraph.source_locations


def _authors(prefix: str) -> tuple[str, ...]:
    # APA entries usually have "Surname, I." for every author.
    names = re.findall(rf"\b({_SURNAME}),\s*[A-Z]\.", prefix, re.I)
    if names:
        if organization := re.search(rf"&\s*({_ORGANIZATION})\.?\s*$", prefix):
            names.append(organization[1])
    elif re.fullmatch(rf"{_ORGANIZATION}\.?", prefix):
        return (prefix.rstrip("."),)
    if not names:
        names = re.findall(r"\b([A-ZÀ-ÖØ-Þ][\w'’\-]+)\b", prefix, re.I)
        names = [name for name in names if name.casefold() not in {"and", "et", "al"}]
    return tuple(names)


def _acl_authors(prefix: str) -> tuple[str, ...]:
    names = []
    for person in re.split(r"\s*,\s*|\s+and\s+", prefix):
        words = re.findall(r"[A-ZÀ-ÖØ-Þ][\w'’\-]+", person, re.I)
        if words:
            names.append(words[-1])
    return tuple(names)


def _reference(raw: str, ref_id: str, locations: tuple[SourceLocation, ...],
               author_prefix: str = "", year: str = "", acl: bool = False) -> ReferenceCandidate:
    if not author_prefix and ref_id.startswith("ref_n_"):
        # Numbered Vancouver/PLOS entries can still be cited narratively as
        # "Hartig (1997)".  Derive only an unambiguous first surname/year.
        plain = re.match(r"^\d+[.)]\s+([A-ZÀ-ÖØ-Þ][\w'’\-]+)\s+[A-Z]", raw)
        if plain:
            author_prefix = plain[1]
            bibliography = re.split(r"https?://|\bdoi:\s*", raw, maxsplit=1,
                                    flags=re.I)[0]
            years = re.findall(r"(?<!\d)(?:19|20)\d{2}(?=[;.,])", bibliography)
            year = years[-1] if years else ""
    title = extract_reference_title(raw, ref_id=ref_id, year=year)
    if issue := _PERIODICAL_ISSUE.match(raw):
        title = issue["title"]
    names = ((_acl_authors(author_prefix) if acl else _authors(author_prefix))
             if author_prefix else ())
    if not names and ref_id.startswith("ref_n_") and title:
        text = re.sub(r"^(?:\[\d+\]|\d+[.)])\s*", "", raw)
        prefix, separator, tail = text.partition(title)
        prefix = prefix.strip(" ,，.。‘“\"")
        if separator and prefix:
            names = tuple(name.strip() for name in re.split(
                r"[,，、]\s*|\s+and\s+|\s*&\s*|(?<=[\u3400-\u9fff])[及與](?=[\u3400-\u9fff])",
                prefix,
            ) if name.strip())
        if not year:
            content = re.split(r"\[?Access(?:ed)?\s*:|\bdoi:", tail, maxsplit=1, flags=re.I)[0]
            content = _URL.sub("", content)
            years = re.findall(r"(?<![\w/.–—-])(?:18|19|20)\d{2}(?![\d/–—-]|\.\d)", content)
            year = years[-1] if years else ""
    doi_match = _DOI.search(raw)
    url_match = _URL.search(raw)
    return ReferenceCandidate(
        ref_id=ref_id, raw_text=raw,
        title=title, authors=names,
        year=year, doi=doi_match.group().rstrip(".,)") if doi_match else "",
        url=url_match.group().rstrip(".,)") if url_match else "",
        source_locations=locations,
    )


def _repair_pdf_reference_url_gaps(raw: str) -> str:
    """Join URL fragments separated only by PDF line breaks."""
    raw = re.sub(r"\b10\s*\.\s*(?=\d{4,9}/)", "10.", raw)
    raw = re.sub(r"(\b10\.\d{4,9}/)\s+(?=[A-Za-z0-9])", r"\1", raw)
    # PDF sometimes inserts a space inside a numeric DOI component, including
    # the publisher item ID (1093740 4.2016) or the final three digits.
    raw = re.sub(r"(\b10\.\d{4,9}/[^\s,;]*\d)\s+(?=\d{1,6}\.)", r"\1", raw)
    raw = re.sub(r"(\b10\.\d{4,9}/[^\s,;]*\.\d{3})\s+(?=\d{3}(?:\b|$))", r"\1", raw)
    # A line can wrap immediately after a DOI dot.  Require a continuation
    # shape so a final DOI period is not joined to ordinary prose or PMID.
    raw = re.sub(
        r"(\b10\.\d{4,9}/[^\s,;]*\.)\s+"
        r"(?=(?:\d{5,}(?!\d)|\d{4}\.[A-Za-z0-9]|[a-z][a-z0-9-]*\.\s*[A-Za-z0-9]))",
        r"\1", raw,
    )
    # A DOI can contain more than one spaced dot (j. jbusres. 2017.12.043).
    raw = re.sub(
        r"(\b10\.\d{4,9}/[^\s,;]*\.)\s+"
        r"(?=(?:\d{5,}(?!\d)|\d{4}\.[A-Za-z0-9]|[a-z][a-z0-9-]*\.\s*[A-Za-z0-9]))",
        r"\1", raw,
    )
    raw = re.sub(r"(https?://(?:www\.)?arxiv\.org/(?:abs|pdf)/\d{4})\s*\.\s*(?=\d{4,5}\b)",
                 r"\1.", raw, flags=re.I)
    raw = re.sub(r"\bhtt-\s+ps://", "https://", raw, flags=re.I)
    raw = re.sub(r"(https?://\S*[/])\s+(?=[A-Za-z0-9])", r"\1", raw, flags=re.I)
    raw = re.sub(r"(https?://\S*[-])\s+(?=[A-Za-z0-9])", r"\1", raw, flags=re.I)
    raw = re.sub(
        r"(https?://\S+\.)\s+(?=(?:com|org|net|edu|gov|io|ai|app|dev)(?:/|\b)|[A-Za-z0-9-]+\.[A-Za-z]{2,}(?:/|\b))",
        r"\1", raw, flags=re.I,
    )
    raw = re.sub(r"(https?://(?:www)?)\s+(?=\.?[a-z0-9-]+\.)", r"\1", raw, flags=re.I)
    raw = re.sub(r"(https?://\S+)\s+(?=\.pdf\b|~\w+/)", r"\1", raw, flags=re.I)
    raw = re.sub(r"(\b10\.\d{4,9}/\S+)\s+(?=\.(?:\d|[a-z]+\d))", r"\1", raw, flags=re.I)
    return raw


def _join_reference_lines(lines: list[_Line]) -> str:
    """Join PDF reference lines after their entry boundary is known."""
    result = ""
    known = {f"{left}-{right}".casefold() for line in lines
             for left, right in re.findall(r"\b([A-Za-z]{2,})-([A-Za-z]{2,})\b",
                                           line.text)}
    for line in lines:
        part = line.text.strip()
        if not part:
            continue
        ending = re.search(r"(?P<left>[A-Za-zÀ-ÖØ-öø-ÿ0-9]{1,30})-$", result)
        beginning = re.match(r"(?P<right>[A-Za-zÀ-ÖØ-öø-ÿ0-9]{1,30})", part)
        if line.page is not None and ending and beginning:
            left, right = ending["left"], beginning["right"]
            url = re.search(r"https?://\S*$", result[:ending.start()], re.I)
            separator = "-" if url or left.lower().endswith("ly") or _pdf_keep_hyphen(left, right, known) else ""
            result = result[:-1] + separator + part
        else:
            result = f"{result} {part}" if result else part
    return result


def _parse_references(lines: list[_Line]) -> tuple[ReferenceCandidate, ...]:
    entries: list[ReferenceCandidate] = []
    current: list[_Line] = []
    current_id = ""
    authors = ""
    year = ""
    acl = False
    layout = False
    footer_block_ids = {
        line.block_id for line in lines
        if re.match(r"^PLOS ONE\s*\|\s*https?://doi\.org/", line.text.strip(), re.I)
    }
    numbers = [_NUMERIC_REF.match(line.text.strip()) for line in lines[:35]]
    numbers = [match for match in numbers if match and re.match(
        r"^(?!doi\b|https?://)\D", match["entry"] or "", re.I,
    )]
    first = next((line.text.strip() for line in lines if line.text.strip()), "")
    numeric_style = bool(
        _NUMERIC_REF.match(first) and (first.startswith("[") or first in {"1.", "1)"}
                                      or re.match(r"^\d+[.)]\s+(?!doi\b|https?://)\D", first, re.I))
        or len(numbers) >= 2
    )
    apa_style = not numeric_style and sum(
        bool(_APA_PERSON_START.match(line.text.strip())) for line in lines[:45]
    ) >= 2 and any(
        re.search(rf"[（(]{_YEAR}[）)]", line.text, re.I) for line in lines
    )
    structural_style = sum(bool(_STRUCT_REF.match(line.text.strip())) for line in lines[:30]) >= 2
    acl_style = any(_ACL_REF.match(line.text.strip()) for line in lines[:3])
    first_x = next((line.bbox[0] for line in lines if line.bbox and line.line_number == 1), None)
    starts = [line.bbox[0] for line in lines if line.bbox and line.line_number == 1]
    column_bases = [first_x] if first_x is not None else []
    if first_x is not None:
        far = [position for position in starts if abs(position - first_x) > 150]
        if far:
            left = sorted(position for position in far if position < first_x)
            frequent_left = [position for position in left if sum(
                abs(other - position) < 3 for other in left) >= 4]
            candidate = (frequent_left[0] if first_x > 200 and frequent_left else
                         max(far, key=lambda position: sum(
                             abs(other - position) < 4 for other in far)))
            if sum(abs(position - candidate) < 4 for position in far) >= 4:
                column_bases.append(candidate)
    layout_style = bool(
        first_x is not None and not (numeric_style or structural_style or acl_style or apa_style)
        and sum(bool(line.bbox and line.line_number == 1
                     and abs(line.bbox[0] - first_x) < 3) for line in lines[:45]) >= 4
        and sum(bool(line.bbox and line.line_number == 1
                     and line.bbox[0] > first_x + 7) for line in lines[:45]) >= 2
    )
    last_numeric_index = (max(
        (index for index, line in enumerate(lines) if _NUMERIC_REF.match(line.text.strip())),
        default=-1,
    ) if numeric_style else -1)

    def flush() -> None:
        if current:
            raw = _join_reference_lines(current)
            if any(line.page is not None for line in current):
                raw = _repair_pdf_reference_url_gaps(raw)
            entry_year = year
            entry_authors = authors
            entry_acl = acl or layout
            if layout:
                bibliography = re.split(r"\b(?:URL|doi:)\s+", raw, maxsplit=1, flags=re.I)[0]
                author_year = re.match(
                    r"^(?P<authors>.{2,1500}?)\.\s+"
                    r"(?P<year>(?:19|20)\d{2}[a-z]?)\.\s+", bibliography,
                )
                if author_year:
                    entry_authors = author_year["authors"]
                    entry_year = author_year["year"]
                    entry_acl = True
                else:
                    years = re.findall(
                        r"(?<![\d:/.])(?:19|20)\d{2}[a-z]?(?!\d)", bibliography,
                    )
                    entry_year = years[-1] if years else ""
                    if _AUTHOR_LIST_START.match(raw):
                        # PMLR often puts the year after the title/venue.
                        # Preserve both surnames in a two-author citation.
                        entry_authors = raw
                        entry_acl = False
            entries.append(_reference(raw, current_id, _locations(current), entry_authors,
                                      entry_year, entry_acl))

    for index, line in enumerate(lines):
        text = line.text.strip()
        if not text:
            continue
        if line.block_id in footer_block_ids:
            continue
        if (line.page is not None and line.bbox and re.fullmatch(r"\d{1,5}", text)
                and (line.bbox[1] > 740
                     or text == str(line.page) and line.bbox[1] > 700)):
            continue  # Printed page number at the bottom margin.
        if _PDF_LICENSE_FOOTER.match(text):
            # A repeated PDF download/license line is never bibliography text.
            # After the final numbered item, it also marks the end of the list.
            if index > last_numeric_index:
                break
            continue
        if _REFERENCE_END_HEADING.fullmatch(text):
            break
        if _REFERENCE_END_NOTICE.match(text) or (
            current and re.match(r"^(?:Received|Accepted)\s+[A-Z][a-z]+\s+\d", text)
        ):
            break
        next_line = lines[index + 1] if index + 1 < len(lines) else None
        if (entries and line.page is not None and (
                _APPENDIX_HEADING.fullmatch(text)
                or (re.fullmatch(r"[A-Z]", text) and next_line
                    and next_line.block_id == line.block_id
                    and _APPENDIX_HEADING.fullmatch(text + " " + next_line.text.strip())))):
            break
        if (numeric_style and index > last_numeric_index and current and line.page
                and current[-1].page and line.page > current[-1].page
                and _AUTHOR_BIO_START.match(text)):
            break
        secondary_heading = re.match(r"^\d+[.)]\s+Language Resource References\s*$", text, re.I)
        if (not secondary_heading and re.fullmatch(r"\d+[.)]", text)
                and index + 1 < len(lines)
                and re.fullmatch(r"Language Resource References", lines[index + 1].text.strip(), re.I)):
            secondary_heading = True
        if secondary_heading:
            flush()
            current = []
            continue
        number = _NUMERIC_REF.match(text) if numeric_style else None
        if number and 1900 <= int(number["bracket"] or number["plain"]) <= 2099:
            number = None  # A broken year/DOI line is not a bibliography number.
        if number and number["plain"] and (number["entry"] or "").lower().startswith(("http://", "https://")):
            number = None  # A DOI/URL line fragment is not a new reference.
        structural = None if number else _STRUCT_REF.match(text)
        author = None
        if not (numeric_style or structural_style or acl_style or number or structural):
            if not apa_style or _APA_PERSON_START.match(text) or (
                _AUTHOR_REF.match(text) and re.match(
                    rf"^(?!{_INITIAL}\s*[（(])[^(),，]{{3,150}}\.\s*[（(]{_YEAR}", text, re.I,
                )
            ) or re.match(rf"^{_CJK}{{2,12}}\s*[（(]{_YEAR}", text, re.I):
                author = _AUTHOR_REF.match(text)
                if not author and _APA_PERSON_START.match(text):
                    window = [line]
                    for item in lines[index + 1:index + 16]:
                        if _APA_PERSON_START.match(item.text.strip()) and not (
                            window[-1].text.rstrip().endswith((",", "&", "…"))
                        ):
                            break
                        window.append(item)
                        author = _AUTHOR_REF.match(_join_reference_lines(window))
                        if author:
                            break
        acl_window = [line]
        for next_line in lines[index + 1:index + 40]:
            if (line.page is not None and next_line.bbox and line.bbox
                    and next_line.line_number == 1
                    and next_line.block_id != line.block_id
                    and (next_line.page != line.page
                         or next_line.bbox[0] <= line.bbox[0] + 5)):
                break  # The next outdented PDF block begins another entry.
            acl_window.append(next_line)
        acl_lookahead = _join_reference_lines(acl_window)
        if (author and current and year == author["year"]
                and not re.search(r"\((?:19|20)\d{2}[a-z]?\)",
                                  " ".join(item.text for item in current), re.I)):
            author = None  # The year belongs to an author list spanning lines.
        acl_author = None
        if not (numeric_style or structural_style or apa_style or number or structural or author
                or text.lower().endswith("references")):
            continuation_indent = bool(
                line.bbox and current and current[-1].bbox
                and line.page == current[-1].page
                and line.bbox[1] >= current[-1].bbox[1] - 5
                and line.bbox[0] > current[-1].bbox[0] + 5
            )
            can_start = not continuation_indent and (line.page is None or line.line_number == 1)
            acl_author = _ACL_REF.match(text) if can_start else None
            # ACL bibliographies often end an author/year block with a period,
            # then put the title in the next PDF block.  A new entry is also
            # commonly outdented from the previous entry's continuation.
            outdented = bool(
                line.bbox and current and current[-1].bbox
                and line.page == current[-1].page
                and line.bbox[0] + 5 < current[-1].bbox[0]
            )
            year_line = bool(re.search(r"\b(?:19|20)\d{2}[a-z]?\.\s*$", text))
            next_year_line = bool(
                index + 1 < len(lines)
                and re.match(r"^(?:19|20)\d{2}[a-z]?\.(?:\s+\S.*)?$",
                             lines[index + 1].text.strip())
            )
            if not acl_author and can_start and (
                    not text.endswith(".") or year_line or next_year_line
                    or outdented or not current):
                acl_author = _ACL_REF.match(acl_lookahead)
            if (acl_author and current and len(current) <= 2 and year == acl_author["year"]
                    and not _ACL_REF.match(current[0].text)):
                acl_author = None  # Continuation of an author list split by a PDF block.
        layout_start = bool(
            layout_style and line.bbox and line.line_number == 1
            and any(abs(line.bbox[0] - base) < 4 for base in column_bases)
        )
        issue_entry = apa_style and _PERIODICAL_ISSUE.match(text)
        if number or structural or author or acl_author or layout_start or issue_entry:
            flush()
            current = [line]
            layout = bool(layout_start and not (number or structural or author or acl_author))
            if number:
                base_id = "ref_n_" + (number["bracket"] or number["plain"])
                duplicates = sum(ref.ref_id == base_id or ref.ref_id.startswith(base_id + "_dup")
                                 for ref in entries)
                current_id = base_id if duplicates == 0 else f"{base_id}_dup{duplicates + 1}"
                authors, year, acl = "", "", False
            elif structural:
                base_id = "ref_struct_" + structural["key"]
                duplicates = sum(ref.ref_id == base_id or ref.ref_id.startswith(base_id + "_dup")
                                 for ref in entries)
                current_id = base_id if duplicates == 0 else f"{base_id}_dup{duplicates + 1}"
                authors, year, acl = "", "", False
            else:
                current_id = f"ref_a_{len(entries) + 1:03d}"
                match = author or acl_author
                if match:
                    authors, year, acl = match["authors"], match["year"], bool(acl_author)
                else:
                    first_author = text.split(",", 1)[0].split(".", 1)[0]
                    first_author = re.sub(r"\s+et\s+al$", "", first_author, flags=re.I)
                    first_author = re.sub(r"(?<=[A-Za-z])(?:˘|´|`|˜)(?=[A-Za-z])", "", first_author)
                    authors, year, acl = first_author, "", False
        elif current:
            current.append(line)
    flush()
    return tuple(entries)


def _parse_note_references(lines: list[_Line]) -> tuple[ReferenceCandidate, ...]:
    notes: list[ReferenceCandidate] = []
    for line in lines:
        if match := _NOTE_REF.match(line.text):
            base_id = "ref_note_" + match["key"]
            duplicates = sum(ref.ref_id == base_id or ref.ref_id.startswith(base_id + "_dup")
                             for ref in notes)
            ref_id = base_id if duplicates == 0 else f"{base_id}_dup{duplicates + 1}"
            notes.append(_reference(match["entry"], ref_id, _locations([line])))
    return tuple(notes)


def _mentions(segment: str, *, allow_parenthesized_numeric: bool = True,
              allow_bracket_numeric: bool = True,
              repair_pdf_numeric_gap: bool = False) -> tuple[list[_Mention], list[str], list[str]]:
    found: list[_Mention] = []
    seen: set[tuple] = set()
    duplicates: list[str] = []
    invalid: list[str] = []

    def add(mention: _Mention) -> None:
        key = (mention.unparsed, mention.marker if mention.unparsed else "",
               mention.number, mention.note_key, mention.target_id,
               mention.first_author.casefold(),
               tuple(name.casefold() for name in mention.coauthors), mention.first_initials,
               mention.year, mention.author_form)
        if key not in seen:
            found.append(mention)
            seen.add(key)
        else:
            duplicates.append(mention.marker)

    try:
        numeric_groups = extract_citation_groups(segment) if allow_bracket_numeric else []
    except CitationParseError:
        numeric_groups = []
        for marker in _NUMERIC_LIKE.finditer(segment):
            try:
                for group in extract_citation_groups(marker.group()):
                    for number in group.numbers:
                        add(_Mention(group.marker, start=marker.start() + group.start,
                                     number=number))
            except CitationParseError:
                add(_Mention(marker.group(), start=marker.start(), unparsed=True))
                invalid.append(marker.group())
    for group in numeric_groups:
        for number in group.numbers:
            add(_Mention(group.marker, start=group.start, number=number))
    if repair_pdf_numeric_gap and allow_bracket_numeric:
        for match in _PDF_SPACED_NUMERIC.finditer(segment):
            # A PDF can lose a comma inside a list, e.g. [2-4, 6 13].
            # Keep the original marker and offsets for source tracing.
            body = match["body"]
            if not re.search(r"[-–—,;]", body):
                continue
            repaired = re.sub(r"(?<=\d)\s+(?=\d)", ", ", body)
            try:
                groups = extract_citation_groups("[" + repaired + "]")
            except CitationParseError:
                continue
            for group in groups:
                for number in group.numbers:
                    add(_Mention(match.group(), start=match.start(), number=number))
    for match in _SUPERSCRIPT.finditer(segment):
        before = segment[:match.start()].rstrip()
        if re.search(r"(?:^|\W)[A-Za-z]$", before):
            continue  # Common mathematical exponent, e.g. x^{2}.
        try:
            for group in extract_citation_groups("[" + match["body"] + "]"):
                for number in group.numbers:
                    add(_Mention(match.group(), start=match.start(), number=number,
                                 uncertain_numeric=True))
        except CitationParseError:
            add(_Mention(match.group(), start=match.start(), unparsed=True))
            invalid.append(match.group())
    for match in _UNICODE_SUP.finditer(segment):
        add(_Mention(match.group(), start=match.start(),
                     number=int(match["body"].translate(_SUP_TRANSLATION)),
                     uncertain_numeric=True))
    for match in _PAREN_NUMERIC.finditer(segment) if allow_parenthesized_numeric else ():
        if (re.search(r"\b(?:Eq(?:uation)?|Fig(?:ure)?|Table)\.?\s*$",
                      segment[:match.start()], re.I)
                or re.search(r"(?:χ\s*[²2]|chi[- ]square)\s*$",
                             segment[:match.start()], re.I)
                or re.match(r"\s*=", segment[match.end():])):
            continue
        before, after = segment[:match.start()], segment[match.end():]
        # Volume(issue):pages, tabulated counts, and descriptive statistics.
        if (re.search(r"\d$", before) and re.match(r"\s*[:：,]\s*\d", after)
                or re.search(r"\b(?:IQR|CI|median|quartiles?|range|SD)\s*[:=]?\s*$", before, re.I)
                or (re.search(r"\d\s*$", before) and (
                    re.search(r"\b(?:IQR|median|CI|quartiles?|range|SD)\b|四分位|中位數", segment, re.I)
                    or len(re.findall(r"\d\s*\(\d+(?:\.\d+)?\)", segment)) >= 2
                    or re.match(r"\s*(?:%|years?\b|days?\b|歲|天)", after)))):
            continue
        if re.search(r"\d\s*$", before):
            # A lone value followed by a numeric marker is ambiguous. Do not
            # expand a possible confidence interval into dozens of calls.
            add(_Mention(match.group(), start=match.start(), unparsed=True))
            continue
        try:
            for group in extract_citation_groups("[" + match["body"] + "]"):
                for number in group.numbers:
                    add(_Mention(match.group(), start=match.start(), number=number,
                                 uncertain_numeric=True))
        except CitationParseError:
            add(_Mention(match.group(), start=match.start(), unparsed=True))
            invalid.append(match.group())
    for match in _NOTE_MARKER.finditer(segment):
        add(_Mention(match.group(), start=match.start(), note_key=match["key"]))
    for match in _STRUCT_MARKER.finditer(segment):
        add(_Mention(match.group(), start=match.start(), target_id=match["key"]))
    def add_authors(parsed: re.Match, marker: str, start: int, *, organization: bool = False) -> None:
        first, *others = re.split(_AUTHOR_JOIN, parsed["authors"])
        initials = "".join(re.findall(r"[A-ZÀ-ÖØ-Þ](?=\.)", first))
        first = re.sub(rf"^(?:{_INITIAL}\s*)+", "", first)
        year_parts = re.split(r"\s*[,，]\s*", parsed["years"])
        for year in year_parts:
            byline = parsed["authors"] + (parsed.groupdict().get("etal") or "")
            target = (marker if len(year_parts) == 1 and parsed.re is _NARRATIVE
                      else f"{byline}, {year.strip()}")
            add(_Mention(marker, start=start, first_author=first, coauthors=tuple(others),
                         author_marker=target,
                         first_initials=initials, year=re.sub(r"\s+", "", year),
                         author_form="organization" if organization else
                         "et_al" if parsed["etal"] else
                         "two" if len(others) == 1 else "listed" if others else "single"))

    for match in _PAREN_CITATION.finditer(segment):
        items = re.split(
            rf"[;；]|(?<=[0-9]),\s+and\s+(?=[A-Z][^;；]*,\s*{_YEAR})",
            match["body"] or match["wide_body"],
        )
        for item in items:
            item = _CITATION_INTRO.sub("", item.strip())
            item = re.sub(r"^special issues? of\s+", "", item, flags=re.I)
            if parsed := _PAREN_ITEM.fullmatch(item):
                add_authors(parsed, match.group(), match.start())
            elif parsed := _ORG_ITEM.fullmatch(item):
                add_authors(parsed, match.group(), match.start(), organization=True)
            elif (_LIKELY_AUTHOR_YEAR.fullmatch(item.strip())
                  and not item.strip().split()[0].isupper()):
                add(_Mention(item.strip(), start=match.start(), unparsed=True))
                invalid.append(item.strip())
    for match in _NARRATIVE.finditer(segment):
        if any(parent.start() <= match.start() < parent.end()
               for parent in _PAREN_CITATION.finditer(segment)):
            continue
        if any(mention.number is not None and mention.marker.startswith("[")
               and mention.start >= match.end()
               and re.fullmatch(r"[\w\s-]{0,40}", segment[match.end():mention.start])
               and len(segment[match.end():mention.start].split()) <= 3
               for mention in found):
            # "Wadden et al. (2020) [8]" and "Jurgens et al. (2018)
            # taxonomy [13]" each point to one numbered bibliography entry.
            continue
        add_authors(match, match.group(), match.start())
    illustrative_spans = [
        (quote.start(), quote.end()) for quote in _QUOTED_EXAMPLE.finditer(segment)
        if _EXAMPLE_PREFIX.search(segment[:quote.start()])
    ]
    found = [mention for mention in found if not any(
        start <= mention.start < end for start, end in illustrative_spans
    )]
    return sorted(found, key=lambda mention: mention.start), duplicates, invalid


def _candidates(mention: _Mention, refs: tuple[ReferenceCandidate, ...]) -> list[ReferenceCandidate]:
    if mention.target_id:
        base_id = "ref_struct_" + mention.target_id
        return [ref for ref in refs if ref.ref_id == base_id
                or ref.ref_id.startswith(base_id + "_dup")]
    if mention.note_key:
        base_id = "ref_note_" + mention.note_key
        return [ref for ref in refs if ref.ref_id == base_id
                or ref.ref_id.startswith(base_id + "_dup")]
    if mention.number is not None:
        base_id = f"ref_n_{mention.number}"
        return [ref for ref in refs if ref.ref_id == base_id
                or ref.ref_id.startswith(base_id + "_dup")]
    # ACL entries may give a full name ("Teixeira da Silva") while the
    # in-text citation uses only the family name ("da Silva").
    first = re.sub(r"['’]s$", "", mention.first_author.casefold().split()[-1])
    coauthors = tuple(name.casefold().split()[-1] for name in mention.coauthors)
    matches = [ref for ref in refs if re.sub(r"\s+", "", ref.year.casefold()) == mention.year.casefold()
               and ref.authors and ref.authors[0].casefold().split()[-1] == first
               and tuple(name.casefold().split()[-1]
                         for name in ref.authors[1:1 + len(coauthors)]) == coauthors]
    if mention.author_form == "organization":
        cited = tuple(name.casefold() for name in (mention.first_author, *mention.coauthors))
        matches = [ref for ref in matches if all(
            (actual.casefold() == expected or
             actual.casefold().split()[-1] == expected and index == 0 and len(cited) > 1)
            for index, (actual, expected) in enumerate(zip(ref.authors, cited, strict=False))
        )]
    if mention.first_initials:
        identified = []
        for ref in matches:
            byline = re.match(r"^[^,]+,\s*((?:[A-ZÀ-ÖØ-Þ]\.[\s\-–]*)+)", ref.raw_text)
            if byline and not "".join(re.findall(r"[A-ZÀ-ÖØ-Þ]", byline[1])).startswith(
                    mention.first_initials):
                continue
            identified.append(ref)
        matches = identified
    if len(matches) > 1:
        exact = [ref for ref in matches if
                 (mention.author_form == "two" and len(ref.authors) == 2)
                 or (mention.author_form == "et_al" and len(ref.authors) >= 3)]
        if len(exact) == 1:
            return exact
    return matches


def citation_target(case) -> int | str | None:
    """Resolve only the already matched in-text marker, never a bibliography ordinal."""
    marker = case.citation_marker.strip()
    if case.match_status != "matched" or not marker or marker not in case.claim_text:
        return None
    mentions, _, _ = _mentions(marker, repair_pdf_numeric_gap=True)
    numbers = {m.number for m in mentions if m.number is not None}
    if numbers:
        numbered = re.fullmatch(r"(?:ref_(?:n_)?)?(\d+)", case.ref_id)
        if numbered:
            number = int(numbered[1])
            return number if number in numbers else None
        return next(iter(numbers)) if len(numbers) == 1 else None
    reference = ReferenceCandidate(case.ref_id, case.ref_raw, authors=tuple(case.authors), year=case.year)
    candidates = [m for m in mentions if m.author_marker and _candidates(m, (reference,))]
    # In a group containing both "A & B" and "A et al." for the same
    # year, match the explicit two-author byline before the abbreviated one.
    if len(reference.authors) == 2 and any(m.author_form == "two" for m in candidates):
        candidates = [m for m in candidates if m.author_form == "two"]
    targets = {m.author_marker for m in candidates}
    return next(iter(targets)) if len(targets) == 1 else None


_BODY_HEADING = re.compile(
    r"^\s*(?:#{1,6}\s*)?(?:\*\*)?(?:(?:chapter\s+)?(?:\d+(?:\.\d+)*|[IVX]+)[.):：]?\s+)?"
    r"(?:abstract|introduction|background|related work|literature review|(?:materials and )?methods?|"
    r"methodology|results?|discussion|conclusions?|摘要|緒論|绪论|前言|導論|文獻探討|文獻回顧|研究方法|結論|结论)"
    r"(?:\*\*)?\s*[:：]?\s*$"
    r"|^\s*(?:#{1,6}\s*)?(?:chapter\s+(?:\d+|[IVX]+)|第\s*[一二三四五六七八九十\d]+\s*章)\b.*$",
    re.I,
)


def _looks_like_bibliography(lines: list[_Line]) -> bool:
    """Tell a real reference list from a contents-page entry followed by the paper body.

    Body sentences such as "Smith and Jones (2019) argue" and table columns named
    "references" also parse as entries, so stop at the first body heading and require
    most entries to have a title and the shape of an entry.
    """
    stop = next((i for i, line in enumerate(lines) if _BODY_HEADING.match(line.text)), len(lines))
    entries = _parse_references(lines[:stop])
    return bool(entries) and 2 * sum(map(_looks_like_entry, entries)) >= len(entries)


def _looks_like_entry(ref: ReferenceCandidate) -> bool:
    raw = ref.raw_text.strip()
    if not ref.title:
        # Physics and chemistry styles print no titles: "[1] A. Smith, Phys. Rev. Lett. 12, 345 (2019)."
        return ref.ref_id.startswith("ref_n_") and bool(re.search(rf"\b{_YEAR}\b", raw, re.I))
    cited_year = re.search(rf"[（(]{_YEAR}(?:[,，][^()（）]*)?[)）]", raw, re.I)
    # In prose the year runs straight into the sentence: "Masic (2013, p. 150) suggests".
    return (not ref.ref_id.startswith("ref_a_") or not cited_year or bool(_APA_PERSON_START.match(raw))
            or bool(re.match(r"\s*[.,:;。，：]", raw[cited_year.end():])))


def extract_whole_paper(document: ConvertedDocument) -> WholePaperOutcome:
    """Extract explicit cited claims and their own bibliography entries."""
    all_lines = _lines(document)
    if document.source_format == "pdf":
        # A narrow vertical margin notice can span many paragraphs. Keep the
        # original conversion available while ignoring it in the citing paper.
        block_text = {block.block_id: block.markdown for block in document.blocks}
        all_lines = [
            line for line in all_lines if not line.bbox or not (
                (line.bbox[0] < 45 and line.bbox[2] - line.bbox[0] < 15
                 and line.bbox[3] - line.bbox[1] > 150)
                or (line.bbox[1] < 65 and re.fullmatch(r"\d{1,4}\s+[A-Z][A-Z ]+",
                    block_text[line.block_id]))
            )
        ]
    note_lines = [line for line in all_lines if _NOTE_REF.match(line.text)]
    lines = [line for line in all_lines if not _NOTE_REF.match(line.text)]
    headings = [index for index, line in enumerate(lines) if _REF_HEADING.fullmatch(line.text)]
    note_references = _parse_note_references(note_lines)
    section_found = bool(headings or note_references)
    # Ignore a contents-page heading. Never bind main text to a later appendix.
    regions = [(start, stop) for start, stop in zip(headings, headings[1:] + [len(lines)])
               if _looks_like_bibliography(lines[start + 1:stop])] if len(headings) > 1 else []
    boundary, region_end = regions[0] if regions else (headings[-1] if headings else len(lines), len(lines))
    table_blocks = _table_block_ids(document)
    charts = _chart_blocks(document)
    metadata_blocks = {
        line.block_id for line in lines[:boundary]
        if document.source_format == "pdf" and line.page == 1 and line.bbox
        and line.bbox[0] < 190 and _PDF_FRONTMATTER.match(line.text.strip())
    }
    body = _paragraphs([line for line in lines[:boundary]
                        if line.block_id not in table_blocks | metadata_blocks])
    reference_lines = lines[boundary + 1:region_end] if headings else []
    for index, line in enumerate(reference_lines):
        if (re.match(r"^\s*(?:APPENDIX\b|APPENDICES\b)", line.text, re.I)
                or _APPENDIX_HEADING.fullmatch(line.text.strip())):
            reference_lines = reference_lines[:index]
            break
    # Column transitions can insert the next column's figure/table between
    # two complete numbered entries. Require a publication-year terminator,
    # an intervening grid of numeric cells, and consecutive entry numbers.
    positions = [(i, int(m["bracket"])) for i, line in enumerate(reference_lines)
                 if (m := _NUMERIC_REF.match(line.text)) and m["bracket"]]
    for (left, n), (right, next_n) in reversed(list(zip(positions, positions[1:]))):
        if next_n != n + 1 or document.source_format != "pdf":
            continue
        for i in range(left, right - 1):
            if not re.search(r"(?:19|20)\d{2}\.$", reference_lines[i].text.strip()):
                continue
            gap = reference_lines[i+1:right]
            if (sum(bool(re.fullmatch(r"[-−]?\d+(?:[.-]\d+)?", line.text.strip()))
                    for line in gap) >= 4 and any(
                        line.block_id in table_blocks or _TABLE_CAPTION.match(line.text) for line in gap)):
                del reference_lines[i+1:right]
                break
    parsed_references = (_parse_references(reference_lines) if headings else ()) + note_references
    incomplete_references = tuple(
        ref for ref in parsed_references
        if re.fullmatch(r"(?:\[\d+\]|\[@[A-Za-z0-9_-]+\])", ref.raw_text.strip())
    )
    references = tuple(ref for ref in parsed_references if ref not in incomplete_references)
    # Parenthesized numerals are valid in Vancouver-style papers, but in a
    # bibliography labelled [1], [2] they are usually list steps or ranges.
    parenthesized_numeric_references = any(
        re.match(r"^[1-9]\d{0,2}[.)]\s+", ref.raw_text)
        for ref in references if ref.ref_id.startswith("ref_n_")
    )
    issues: list[ExtractionIssue] = []
    if len(regions) > 1:
        issues.append(ExtractionIssue("MULTIPLE_BIBLIOGRAPHIES",
            "偵測到多份書目，只查核第一份書目前的正文。其餘章節請分檔核對。"))
    if table_blocks:
        issues.append(ExtractionIssue(
            "TABLE_BLOCKS_EXCLUDED",
            f"已排除 {len(table_blocks)} 個表格文字區塊，避免將資料集範例當成本文引用。",
        ))
    pairs: list[CitationHandoff] = []
    for ref in references:
        if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", ref.raw_text):
            issues.append(ExtractionIssue(
                "REFERENCE_ENCODING", f"{ref.ref_id} 的書目含無法還原的字元，請核對原文。",
            ))
    for ref in incomplete_references:
        issues.append(ExtractionIssue(
            "INCOMPLETE_REFERENCE_ENTRY",
            f"{ref.ref_id} 只有引用標記、沒有書目內容，已排除自動配對；請核對原始文件。",
        ))
    if not section_found:
        issues.append(ExtractionIssue("NO_REFERENCE_SECTION", "找不到獨立的參考文獻標題；引用會標示為缺少 ref。"))
    elif not references:
        issues.append(ExtractionIssue("NO_PARSED_REFERENCES", "找到參考文獻區，但未辨識出可配對的條目。"))

    claim_number = 0
    for paragraph in body:
        cursor = 0
        for segment in split_claim_segments(paragraph.text):
            # Formula labels and isolated table-cell numbers are not claims.
            if not re.search(r"[A-Za-zÀ-ÖØ-öø-ÿ\u4e00-\u9fff]", segment):
                continue
            start = paragraph.text.find(segment, cursor)
            end = start + len(segment) if start >= 0 else None
            if end is not None:
                cursor = end
            mentions, duplicates, invalid = _mentions(
                segment, allow_parenthesized_numeric=parenthesized_numeric_references,
                allow_bracket_numeric=(not references or any(
                    ref.ref_id.startswith("ref_n_") for ref in references)),
                repair_pdf_numeric_gap=document.source_format == "pdf",
            )
            if document.source_format == "pdf" and _PDF_SPACED_NUMERIC.search(segment):
                issues.append(ExtractionIssue(
                    "REPAIRED_PDF_CITATION_SEPARATOR",
                    "PDF 引用清單疑似缺少逗號；已依空白分開數字，請核對原文標記。",
                ))
            numeric = [mention for mention in mentions if mention.number is not None]
            if len(numeric) == 1:
                linked = _candidates(numeric[0], references)
                if len(linked) == 1 and linked[0].authors:
                    linked_surname = linked[0].authors[0].casefold().split()[-1]
                    for mention in list(mentions):
                        surname = re.sub(r"['’]s$", "", mention.first_author.casefold().split()[-1]) if mention.first_author else ""
                        if mention is numeric[0] or surname != linked_surname:
                            continue
                        mentions.remove(mention)
                        if mention.year and linked[0].year and mention.year != linked[0].year:
                            issues.append(ExtractionIssue(
                                "CITATION_YEAR_MISMATCH",
                                f"{mention.marker} 的年份與明確標記 {numeric[0].marker} "
                                f"所指 {linked[0].ref_id} 的書目年份 {linked[0].year} 不同。",
                            ))
            for marker in dict.fromkeys(duplicates):
                issues.append(ExtractionIssue("REPEATED_REFERENCE_IN_CLAIM",
                                              f"同一引用陳述重複出現 {marker}，已合併為一筆配對。"))
            for marker in dict.fromkeys(invalid):
                issues.append(ExtractionIssue("UNPARSED_CITATION",
                                              f"無法安全解析引用標記 {marker}，需人工確認。"))
            if not mentions:
                continue
            assertion = segment
            spans = {(mention.start, mention.start + len(mention.marker))
                     for mention in mentions if segment.startswith(mention.marker, mention.start)}
            for left, right in sorted(spans, reverse=True):
                assertion = assertion[:left] + " " + assertion[right:]
            marker_only = not any(char.isalpha() for char in assertion)
            if marker_only:
                issues.append(ExtractionIssue(
                    "CITATION_WITHOUT_CLAIM", "發現引用標記，但無法確認對應的正文陳述。",
                ))
            claim_number += 1
            claim_id = f"claim_{claim_number:04d}"
            claim_locations = _segment_locations(paragraph, start if start >= 0 else None, end)
            legend = any(loc.block_id in charts for loc in claim_locations)
            for mention in mentions:
                candidates = [] if mention.unparsed else _candidates(mention, references)
                if legend:
                    status, reference, candidate_ids = "unparsed", None, ()
                    message = "疑似圖例中的編號，缺少正文陳述，請人工核對。"
                elif marker_only:
                    status, reference, candidate_ids = "unparsed", None, ()
                    message = "引用標記附近沒有可確認的查核陳述。"
                elif mention.unparsed:
                    status, reference, candidate_ids = "unparsed", None, ()
                    message = f"無法判定 {mention.marker} 的引用格式或對應 ref。"
                elif len(candidates) == 1:
                    status, reference, candidate_ids, message = "matched", candidates[0], (), ""
                elif candidates:
                    status, reference = "ambiguous", None
                    candidate_ids = tuple(ref.ref_id for ref in candidates)
                    message = f"{mention.marker} 對應多筆 ref，需人工確認。"
                elif mention.uncertain_numeric:
                    status, reference, candidate_ids = "unparsed", None, ()
                    message = f"{mention.marker} 可能是上標、註腳、公式或數字型引用；無可確認的 ref。"
                else:
                    status, reference, candidate_ids = "missing_reference", None, ()
                    message = f"ref 清單找不到 {mention.marker}。"
                pairs.append(CitationHandoff(
                    document_id=document.document_id, claim_id=claim_id,
                    pair_id=f"pair_{len(pairs) + 1:04d}", citation_group_id=claim_id,
                    claim_text=segment, context=paragraph.text,
                    citation_marker=mention.marker,
                    block_ids=tuple(location.block_id for location in claim_locations),
                    match_status=status, reference=reference,
                    candidate_ref_ids=candidate_ids, error_message=message,
                    source_locations=claim_locations,
                    paragraph_char_start=start if start >= 0 else None,
                    paragraph_char_end=end,
                ))
    if not pairs:
        issues.append(ExtractionIssue("NO_SUPPORTED_CITATIONS", "正文中未偵測到可解析的數字型或作者年份型引用。"))
    return WholePaperOutcome(document.document_id, section_found, references,
                             tuple(pairs), tuple(issues))
