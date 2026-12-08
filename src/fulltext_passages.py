"""Map searchable sentences back to verbatim slices of converted source text."""

from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass
import re

from src.evidence_retrieval import (
    _ABBREVIATIONS, _MARKDOWN_HEADING, _SKIP_SECTIONS, _TABLE_ROW, _TABLE_SEPARATOR,
    _clean, _usable,
)


_COMMENTS = re.compile(r"<!--[\s\S]*?-->")
_BLOCK_MARKER = re.compile(r"<!--\s*(block_\d+)(?:\s+page:(\d+))?\s*-->")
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
    if markdown or ignored or _BARE_SECTION.fullmatch(label):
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


def source_sentences(source: str) -> list[SourceSentence]:
    lines = list(_source_lines(source))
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
    paragraph_id = 0

    def flush(table=False):
        nonlocal paragraph_id
        if not paragraph:
            return
        start, end = paragraph[0][0], paragraph[-1][1]
        paragraph.clear()
        paragraph_id += 1
        body = source[start:end]
        for left, right in _sentence_ranges(body, table):
            # Oversized extracted sentences (e.g. missing punctuation) stay contiguous.
            while left < right:
                stop = min(right, left + _MAX_SENTENCE_CHARS)
                if stop < right:
                    whitespace = body.rfind(" ", left + _MAX_SENTENCE_CHARS // 2, stop)
                    if whitespace >= 0:
                        stop = whitespace
                raw = body[left:stop]
                content = raw.strip()
                if content:
                    offset = start + left + len(raw) - len(raw.lstrip())
                    search = _clean(content.replace("\x00", " ").replace("<br>", " "))
                    if _usable(search, table_row=table) or sum("\u3400" <= c <= "\u9fff" for c in search) >= 6:
                        sentences.append(SourceSentence(
                            offset, offset + len(content), bisect_right(newline_offsets, offset) + 1,
                            section, paragraph_id, block, page, search,
                        ))
                left = stop

    for offset, raw, marker in lines:
        line = raw.strip()
        if marker:
            flush()
            match = _BLOCK_MARKER.fullmatch(raw)
            if match:
                block = match[1]
                page = int(match[2]) if match[2] else None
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
            if skip_level is None or level <= skip_level:
                skip_level = level if ignored else None
                section = title
            continue
        if (skip_level is not None or not line or _NOISE.fullmatch(line)
                or _NAVIGATION_TAIL.search(line) or _TABLE_SEPARATOR.fullmatch(line)
                or repeated[_running_key(line)] >= 2):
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
