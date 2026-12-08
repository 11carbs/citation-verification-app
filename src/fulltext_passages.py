"""Map searchable sentences back to verbatim slices of converted source text."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
import re
import unicodedata

from src.document_conversion import _pdf_keep_hyphen

from src.evidence_retrieval import (
    _ABBREVIATIONS, _MARKDOWN_HEADING, _SKIP_SECTIONS, _TABLE_ROW, _TABLE_SEPARATOR,
    _clean, _usable,
)


_COMMENTS = re.compile(r"<!--[\s\S]*?-->")
_BLOCK_MARKER = re.compile(r"<!--\s*(block_\d+)(?:\s+page:(\d+))?(?:\s+flow:([01]))?\s*-->")
_SECTION_NUMBER = re.compile(r"^(?:(?:\d+\.)*\d+[.)]?\s+|[IVXLCDM]+\.\s+)", re.I)
_BARE_SECTION = re.compile(
    r"(?:abstract|introduction|background|related work|literature review|(?:materials and )?"
    r"methods?(?:ology)?|(?:experimental )?results(?: and discussion)?|experiments?|"
    r"(?:performance )?evaluation|discussion|conclusions?|appendix(?: [A-Z0-9])?)", re.I,
)
_NOISE = re.compile(
    r"\s*(?:page\s+\d+(?:\s+(?:of|/)\s*\d+)?|\d{1,4}|\[page break\]|</?page(?:\s+[^>]*)?>|"
    r"</?(?:div|span|section|article|body|html)(?:\s+[^>]*)?>|\[image\]|[-=_*]{3,}|"
    r"(?:license:|skip to main|arxiv is now an independent nonprofit|authors[’'] contact information:|"
    r"(?:acm reference format|additional key words and phrases|ccs concepts):|"
    r"permission to make digital or hard copies|copyrights? for components|"
    r"abstracting with credit is permitted|copyright|©).*)\s*", re.I,
)
_RUNNING_NUMBER = re.compile(r"\bpage\s+\d+(?:\s+of\s+\d+)?\b|\s+[|·]\s*\d+\s*$", re.I)
_NAVIGATION_TAIL = re.compile(r"skip to (?:main content|main navigation)\s*$", re.I)
_FENCE = re.compile(r"^\s*(?:```|~~~)")
_LIST = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+)")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9“\"(])|(?<=[。！？])\s*(?=\S)")
_ABBREVIATION = re.compile(
    "|".join(rf"(?<![A-Za-z]){re.escape(word)}" for word in _ABBREVIATIONS), re.I,
)
_MAX_SENTENCE_CHARS = 2000
_KEYWORDS = re.compile(r"(?:research\s+)?key\s*words?|index\s+terms", re.I)
_KEYWORD_LINE = re.compile(r"^(?:research\s+)?(?:key\s*words?|index\s+terms)\s*[:—–-]\s*(.*)$", re.I)
_KEYWORD_ITEMS = re.compile(r"[\w][\w\s&/()+-]{0,90}(?:[,;•，；]\s*[\w][\w\s&/()+-]{0,90})*", re.U)
_PROSE_START = re.compile(
    r"(?:the|this|these|that|those|our|we|it|they|however|there)\s+\S+\s+\S+\s+\S+", re.I,
)
_EXPORT_HEADING = re.compile(r"cite this(?: article| paper| work)?|citation formats?|bibtex|ris", re.I)
_ACK_HEADING = re.compile(r"acknowledg(?:e)?ments?", re.I)
_RECORD_HEADING = re.compile(
    r"publisher.s copyright statement|access (?:to (?:the )?document|output)|other access options|"
    r"permanent link|other files and links|(?:research )?fingerprint|un sdgs|related projects",
    re.I,
)
_RECORD_FIELD = re.compile(
    r"original language|pages \(from.to\)|number of pages|journal|volume|issue number|dois?|publication status",
    re.I,
)
_RECORD_LINE = re.compile(
    r"(?:corresponding author for this work|(?:department|school|faculty) of [\w &-]+|"
    r"\d+\s*downloads?\s*\([^)]*\)|published\s*[-–]\s*\w+ \d{4}|"
    r"https?://\S+|doi:\s*\S+)", re.I,
)
_SITE_SUFFIX = re.compile(r"Skip to main content| - [^\n]*Scholars$", re.I)
_ACK_PROSE = re.compile(
    r"(?:the authors?|we)\s+(?:(?:also |would like to )?thank\b|(?:also )?acknowledge and thank\b|"
    r"(?:are )?grateful to\b)", re.I,
)
_BIB_ENTRY = re.compile(r"@\w+\s*[{(]", re.I)
_BIB_FIELD = re.compile(
    r'(?:abstract|address|annote|author|booktitle|doi|editor|eprint|file|howpublished|institution|'
    r'isbn|issn|journal|keywords?|language|month|note|number|pages|publisher|school|series|title|'
    r'type|url|volume|year)\s*=\s*["{]', re.I,
)
_RIS_FIELD = re.compile(r"(?:[A-Z][0-9]|[A-Z]{2}) {1,3}-\s")
_CAPTION = re.compile(r"(?:fig(?:ure)?\.?|table|algorithm)\s+[A-Z]?\d", re.I)
_HYPHEN_END = re.compile(r"\b([^\W\d_]{2,30})-$")
_LOWER_WORD = re.compile(r"([^\W\d_]+)")
_TERMINAL = re.compile(r"""[.!?。！？:;]["'”’)\]]*$""")
_DISPLAY_MATH = re.compile(r"^\s*(?:[\w∂∇∑]+(?:\s*[\[(][^)\]]{0,30}[)\]])?)\s*[=≈←]")
_TITLE_WORD = re.compile(r"[^\W_]+")
_WRAPPER = re.compile(r"^[#>*_\s]+|[*_\s]+$")


@dataclass(frozen=True, slots=True)
class SourceSentence:
    start: int
    end: int
    line: int
    section: str
    paragraph: int
    block: str
    page: int | None
    search_text: str


def _title_tokens(text):
    return " ".join(_TITLE_WORD.findall(unicodedata.normalize("NFKC", text).casefold()))


def _document_titles(lines, title):
    titles = {title}
    # HTML often repeats the full title before a heading split over multiple lines.
    for offset, raw, is_marker in lines:
        if offset > 700:
            break
        text = raw.strip()
        if not is_marker and (text.startswith("# ") or offset == 0 and (
                "Skip to main content" in text or not re.search(r"[.!?]$", text)
                and any(item[1].lstrip().startswith("# ") for item in lines[1:12]))):
            titles.add(_SITE_SUFFIX.split(text, maxsplit=1)[0])
    return {key for raw in titles if len((key := _title_tokens(raw)).split()) >= 3}


def _title_fragment(line, titles):
    if len(line) > 270:
        return False
    key = _title_tokens(_SITE_SUFFIX.split(line, maxsplit=1)[0])
    return (key in titles or len(key.split()) >= 3
            and any(f" {key} " in f" {title} " for title in titles))


def _keyword_items(line):
    items = _LIST.sub("", line.strip()).strip()
    if _PROSE_START.match(items):
        return False
    if items.endswith("."):
        if not re.search(r"[,;•，；]", items):
            return False
        items = items[:-1]
    return bool(_KEYWORD_ITEMS.fullmatch(items)
                and all(len(item.split()) <= 7 for item in re.split(r"[,;•，；]", items)))


def _diagram_blocks(source):
    """Labels are short PDF blocks clustered immediately before a figure caption."""
    markers = [match for match in _COMMENTS.finditer(source) if _BLOCK_MARKER.fullmatch(match[0])]
    labels, pending = set(), []
    for index, marker in enumerate(markers):
        page = _BLOCK_MARKER.fullmatch(marker[0])[2]
        end = markers[index + 1].start() if index + 1 < len(markers) else len(source)
        text = source[marker.end():end].strip()
        label = re.split(r"\n\s*e\.g\.", text, maxsplit=1, flags=re.I)[0]
        if pending and page != pending[-1][1]:
            pending.clear()
        if _CAPTION.match(text):
            if page and len(pending) >= 3:
                labels.update(offset for offset, _ in pending)
            pending.clear()
        elif (page and 1 <= len(label.split()) <= 12 and len(label) <= 115
              and not re.search(r"[.!?。=≠≤≥+:]|^\(?\d", label)
              and not _heading(label)):
            pending.append((marker.start(), page))
        else:
            pending.clear()
    return labels


def _pdf_continues(previous, following, old_block, new_block):
    if old_block is None or new_block is None or not old_block[2] or not new_block[2]:
        return False
    if new_block[3] == "0":
        return False
    word = _LOWER_WORD.match(following)
    if (not word or not word[0][0].islower() or _TERMINAL.search(previous)
            or _CAPTION.match(previous) or _heading(following)
            or _DISPLAY_MATH.match(previous) or _DISPLAY_MATH.match(following)
            or len(following.split()) < 5 or len(previous.split()) < 5):
        return False
    if new_block[3] == "1":
        return True
    # Older source caches carry page and original block numbers but no bounding boxes.
    old_page, new_page = int(old_block[2]), int(new_block[2])
    step = int(new_block[1][6:]) - int(old_block[1][6:])
    return ((old_page == new_page and step == 1)
            or (new_page == old_page + 1 and 0 < step <= 4 and bool(_HYPHEN_END.search(previous))))


def passage_text(source, start, end):
    """Return display text and the contributing original ranges, excluding PDF markers."""
    parts, spans, cursor = [], [], start
    for marker in _COMMENTS.finditer(source, start, end):
        if not _BLOCK_MARKER.fullmatch(marker[0]):
            continue
        left = len(source[cursor:marker.start()].rstrip())
        if left:
            parts.append(source[cursor:cursor + left])
            spans.append((cursor, cursor + left))
        cursor = marker.end()
        cursor += len(source[cursor:end]) - len(source[cursor:end].lstrip())
    if cursor < end:
        parts.append(source[cursor:end])
        spans.append((cursor, end))
    if not parts:
        return "", []
    stitched = parts[0]
    for part in parts[1:]:
        hyphen, word = _HYPHEN_END.search(stitched), _LOWER_WORD.match(part)
        if hyphen and word and word[0][0].islower():
            if not _pdf_keep_hyphen(hyphen[1], word[0], set()):
                stitched = stitched[:-1]
            stitched += part
        else:
            stitched += " " + part
    return stitched, spans


def _source_lines(source):
    """Yield lines and marker events with offsets into the untouched source."""
    offset = 0
    for comment in _COMMENTS.finditer(source):
        yield from _lines(source, offset, comment.start())
        yield comment.start(), comment.group(), True
        offset = comment.end()
    yield from _lines(source, offset, len(source))


def _lines(source, start, end):
    offset = start
    for raw in source[start:end].splitlines(keepends=True):
        line = raw.rstrip("\r\n\f\v\x85\u2028\u2029")
        yield offset, line, False
        offset += len(raw)


def _running_key(line):
    return " ".join(_RUNNING_NUMBER.sub("", line).casefold().split())


def _heading(line, *, inside_excluded=False):
    markdown = _MARKDOWN_HEADING.fullmatch(line)
    label = (markdown[2] if markdown else line).strip(" #*_:")
    numbered = _SECTION_NUMBER.match(label)
    if numbered:
        label = label[numbered.end():]
    ignored = bool(_SKIP_SECTIONS.fullmatch(label))
    if (markdown or ignored or _BARE_SECTION.fullmatch(label) or _KEYWORDS.fullmatch(label)
            or _ACK_HEADING.fullmatch(label) or _EXPORT_HEADING.fullmatch(label)
            or _RECORD_HEADING.fullmatch(label)):
        return len(markdown[1]) if markdown else 2, label, ignored
    if numbered and not inside_excluded and re.fullmatch(r"[A-Z][\w (),:–/-]{2,72}", label):
        level = 2 + numbered[0].rstrip(". )").count(".")
        return level, label, False
    return None


def _sentence_ranges(body, table):
    if table:
        yield 0, len(body)
        return
    guarded = _ABBREVIATION.sub(lambda hit: hit[0][:-1] + "_", body)
    start = 0
    for boundary in _SENTENCE_BREAK.finditer(guarded):
        yield start, boundary.start()
        start = boundary.end()
    yield start, len(body)


def source_sentences(source: str, *, title: str = "") -> list[SourceSentence]:
    lines = list(_source_lines(source))
    titles = _document_titles(lines, title)
    publication_record = bool(re.search(r"(?im)^#{1,6}\s+cite this(?: article| paper| work)?\s*$", source))
    diagram = _diagram_blocks(source) if "page:" in source else set()
    newline_offsets = [match.start() for match in re.finditer(r"\n", source)]
    # Short isolated repeats and page-number variants are characteristic of running heads.
    repeated = Counter(
        _running_key(line) for index, (_, line, marker) in enumerate(lines)
        if not marker and 0 < len(line.strip()) <= 140 and not _TABLE_ROW.match(line)
        and not _heading(line) and not re.search(r"[.!?。]\s*$", line)
        and (line != _RUNNING_NUMBER.sub("", line)
             or index == 0 or lines[index - 1][2] or not lines[index - 1][1].strip()
             or index + 1 == len(lines) or lines[index + 1][2] or not lines[index + 1][1].strip())
    )
    sentences = []
    paragraph = []
    section = block = ""
    page = skip_level = None
    in_code = False
    in_export = False
    drop_block = False
    drop_ack = False
    record_value = False
    active_marker = None
    joined = []
    paragraph_id = 0

    def flush(table=False):
        nonlocal paragraph_id
        if not paragraph:
            return
        start, end = paragraph[0][0], paragraph[-1][1]
        locations = list(joined)
        paragraph.clear()
        joined.clear()
        paragraph_id += 1
        body = source[start:end]
        markers = [match.span() for match in _COMMENTS.finditer(body)] if locations else []
        masked = _COMMENTS.sub(lambda match: " " * len(match[0]), body) if locations else body
        for left, right in _sentence_ranges(masked, table):
            # Oversized extracted sentences (e.g. missing punctuation) stay contiguous.
            while left < right:
                stop = min(right, left + _MAX_SENTENCE_CHARS)
                if stop < right:
                    whitespace = masked.rfind(" ", left + _MAX_SENTENCE_CHARS // 2, stop)
                    if whitespace >= 0:
                        stop = whitespace
                    for marker_start, marker_end in markers:
                        if left < marker_start < stop < marker_end:
                            stop = marker_start
                            break
                raw = masked[left:stop]
                content = raw.strip()
                if content:
                    offset = start + left + len(raw) - len(raw.lstrip())
                    last = offset + len(content)
                    sentence_block, sentence_page = block, page
                    if locations:
                        content, _ = passage_text(source, offset, last)
                        for boundary, original_block, original_page in locations:
                            if offset < boundary:
                                sentence_block, sentence_page = original_block, original_page
                                break
                    search = _clean(content.replace("\x00", " ").replace("<br>", " "))
                    if _usable(search, table_row=table) or sum("\u3400" <= c <= "\u9fff" for c in search) >= 6:
                        sentences.append(SourceSentence(
                            offset, last, bisect_right(newline_offsets, offset) + 1,
                            section, paragraph_id, sentence_block, sentence_page, search,
                        ))
                left = stop

    for index, (offset, raw, marker) in enumerate(lines):
        line = raw.strip()
        if marker:
            match = _BLOCK_MARKER.fullmatch(raw)
            next_line = next((item[1].strip() for item in lines[index + 1:index + 6]
                              if item[1].strip()), "")
            if (paragraph and offset not in diagram and not _title_fragment(next_line, titles)
                    and _pdf_continues(source[slice(*paragraph[-1])].strip(), next_line,
                                       active_marker, match)):
                joined.append((offset, block, page))
            else:
                flush()
            if match:
                block = match[1]
                page = int(match[2]) if match[2] else None
                active_marker = match
                drop_block = offset in diagram
            drop_ack = False
            continue
        if _FENCE.match(line):
            flush()
            in_code = not in_code
            continue
        if in_code:
            continue
        heading = _heading(line, inside_excluded=skip_level is not None) if line else None
        if heading:
            flush()
            level, title, ignored = heading
            ignored = ignored or bool(_ACK_HEADING.fullmatch(title) or _EXPORT_HEADING.fullmatch(title)
                                      or _RECORD_HEADING.fullmatch(title)
                                      or (publication_record and title.casefold() == "projects"))
            in_export = False
            record_value = False
            if skip_level is None or level <= skip_level:
                skip_level = level if ignored else None
                section = title
            continue
        if not line:
            drop_ack = False
        if not line and paragraph:
            next_event = next((item for item in lines[index + 1:index + 6] if item[1].strip()), None)
            if ((joined and paragraph[-1][1] < joined[-1][0])
                    or (active_marker and next_event and next_event[2]
                        and _BLOCK_MARKER.fullmatch(next_event[1]))):
                # Converter blank lines surround the marker, which decides if
                # this paragraph can continue.
                continue
        inline_keywords = _KEYWORD_LINE.match(_WRAPPER.sub("", line))
        if (_BIB_ENTRY.match(line) and line.endswith(("}", ")"))
                and line.count("{") == line.count("}") and line.count("(") == line.count(")")):
            flush()
            continue
        if _BIB_ENTRY.match(line) or re.match(r"TY {1,3}-\s", line):
            in_export = True
        if in_export:
            flush()
            if re.fullmatch(r"[})],?|ER {1,3}-\s*", line):
                in_export = False
            continue
        if _ACK_PROSE.match(line):
            drop_ack = True
        record_field = publication_record and bool(_RECORD_FIELD.fullmatch(line))
        if line and (record_value or record_field):
            flush()
            record_value = record_field
            continue
        if (skip_level is not None or not line or _NOISE.fullmatch(line)
                or _NAVIGATION_TAIL.search(line) or _TABLE_SEPARATOR.fullmatch(line)
                or repeated[_running_key(line)] >= 2 or drop_block
                or _title_fragment(line, titles) or _BIB_FIELD.match(line) or _RIS_FIELD.match(line)
                or drop_ack
                or _RECORD_LINE.fullmatch(_LIST.sub("", line))
                or bool(inline_keywords and _keyword_items(inline_keywords[1]))
                or bool(_KEYWORDS.fullmatch(section) and _keyword_items(line))):
            flush()
            continue
        standalone = _TABLE_ROW.match(line) or _LIST.match(line)
        if standalone:
            flush()
        paragraph.append((offset, offset + len(raw)))
        if standalone:
            flush(table=bool(_TABLE_ROW.match(line)))
    flush()
    return sentences
