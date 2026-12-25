"""Conservative title extraction from bibliography entries of the input paper."""

from __future__ import annotations

import re


_NUMBER = re.compile(r"^\s*(?:\[\d+\]|\d+[.)])\s*")
_QUOTED = re.compile(r"[“\"](?P<title>[^”\"]{3,300})[”\"]|‘‘(?P<single>.+?)’’")
_YEAR_AFTER_AUTHORS = re.compile(
    r"\b(?:19|20)\d{2}[a-z]?\.\s+(?!doi\b|https?://|url\b|available\b)(?=\S)",
    re.I,
)
_APA_YEAR = re.compile(r"[（(](?:(?:18|19|20)\d{2}[a-z]?|n\.\s*d\.)(?:,\s*[^()（）]+)?[）)][.。]\s*(?=\S)", re.I)
_BYLINE_END = re.compile(
    r"\.\s+(?=(?:[A-ZÀ-ÖØ-Þ][a-zà-öø-ÿ\w’'-]{1,}|A\s+[a-z]))"
    r"|(?<=[A-Z])\.\s+(?=[a-z][a-z-]{4,})"
)
_VENUE = re.compile(
    r"\.\s+(?=(?:In\s|arXiv\b|ArXiv\b|Preprint\b|Proceedings\b|"
    r"Journal\b|Proc\.\s|Advances in\b))",
    re.I,
)
_AFTER_QUESTION_VENUE = re.compile(
    r"(?<=[?!])\s+(?=(?:In\s|(?i:arxiv)\b|CoRR\b|[\w-]+(?:\.[\w-]+)+/|[A-Z][A-Za-z& -]{3,80}"
    r"(?:,\s*\d|\.\s*(?:19|20)\d{2})))"
)
_DATE_TAIL = re.compile(r",?\s+(?:(?:January|February|March|April|May|June|July|August|"
                        r"September|October|November|December)\s+)?(?:19|20)\d{2}[a-z]?\.?$", re.I)


def apa_periodical(raw: str) -> tuple[str, str]:
    """Anchor at a journal + volume, not the first punctuation in a title."""
    import unicodedata
    text = " ".join(unicodedata.normalize("NFKC", raw.replace("\u00ad", "")).split())
    year = _APA_YEAR.search(text)
    if not year:
        return "", ""
    rest = text[year.end():]
    boundary = re.search(
        r"(?:\.|(?<=[?!]))\s+([A-ZÀ-Þ][^.!?:\n]{2,110}?),\s*\d+(?:\s*\([^)]+\))?\s*(?:[,;:]|\.(?=\s*(?:https?://|doi:)))", rest)
    if not boundary:
        return "", ""
    return _clean(re.sub(r"[\x00-\x1f\ufffd]", "�", rest[:boundary.start()])), boundary[1]


def extract_reference_title(raw: str, *, ref_id: str, year: str = "") -> str:
    """Return a title only when a recognizable bibliography boundary is present.

    This is a parser output, never an inferred title from an external search.
    Unrecognized entries remain empty rather than supplying a wrong search key.
    """
    text = _NUMBER.sub("", " ".join(raw.split()))
    apa = _APA_YEAR.search(text) if not ref_id.startswith("ref_n_") else None
    if apa and (journal_title := apa_periodical(text)[0]):
        return journal_title
    from src.reference_metadata import quote_led_title
    if led := quote_led_title(text):
        return led
    quoted = _QUOTED.search(text) if not apa else None
    if quoted:
        return _clean(quoted.group("title") or quoted.group("single"))

    start = None
    if ref_id.startswith("ref_n_"):
        if thesis := re.match(
            r"^[\u3400-\u9fff、及和與，, ]+?[，,]\s*(.+?)[，,]\s*"
            r"(?:碩士|博士|硕士)論?文", text,
        ):
            return _clean(thesis[1])
        if website := re.fullmatch(
            r"([^，,]{2,160})[，,]\s*https?://\S+(?:\s+\[(?:Access|Retrieved)[^]]+\])?",
            text, re.I,
        ):
            return _clean(website[1])
        # Unquoted book: initials + family names, title. Publisher, year.
        # Use the publisher boundary, allowing commas inside the title.
        person = r"(?:[A-ZÀ-Þ]\.\s*){1,5}[A-ZÀ-Þ][\w’'-]+"
        if book := re.fullmatch(
            rf"{person}(?:(?:,\s+(?:and\s+)?|\s+and\s+){person})*,\s+"
            r"(?P<title>(?![A-Z]\.\s)[^.\n]{4,240})\.\s+"
            r"[A-ZÀ-Þ][\w&’' -]{2,100},\s*(?:18|19|20)\d{2}\.?", text,
        ):
            return _clean(book["title"])
        if book := re.fullmatch(
            r"[^,]+,(?!\s*(?:and\s+)?[A-ZÀ-Þ]\.\s)\s*([^,]{5,}),\s*[^,]+,\s*(?:18|19|20)\d{2}\.?", text,
        ):
            return _clean(book[1])
        # An initial followed by a family name is not a title boundary.
        if re.match(r"^(?:[A-ZÀ-Þ]\.\s*)+[A-ZÀ-Þ]", text):
            split = re.search(r"(?<=[^\W\d_][^\W\d_])\.\s+(?!\d{4}\b)(?=\S)", text)
            if not split:
                return ""
            byline = text[:split.start()]
            if (re.search(r",\s*(?:19|20)\d{2}", byline)
                    or re.search(r"\b(?:Jr|Sr)$", byline)
                    or re.search(r",\s+(?!(?:and\s+)?[A-ZÀ-Þ]\.|and\s+|et al\b|Jr\.|Sr\.)", byline)):
                return ""
            start = split.end()
        # Do this before the author-year fallback: a Vancouver reference can
        # end with "2005. https://...", which is not its title.
        if start is None and (match := _BYLINE_END.search(text)):
            start = match.end()
    elif apa:
        start = apa.end()
    elif match := _YEAR_AFTER_AUTHORS.search(text):
        # ACL-style: authors. 2024. Title. Venue.
        start = match.end()
    else:
        # PMLR: authors with initials, title, venue, year at the end.
        if match := _BYLINE_END.search(text):
            start = match.end()
    if start is None:
        return ""
    remainder = text[start:]
    # Edition and report identifiers belong to the raw entry. Internal periods
    # in these parentheticals must not leave a partial word in the title.
    if apa and (suffix := re.search(
        r"\s+\((?:(?:Tech\.\s*)?Rep\.\s*No\.\s*[^()]+|\d+(?:st|nd|rd|th)\s+ed\.)\)\.",
        remainder, re.I,
    )):
        remainder = remainder[:suffix.start()]
    if match := _AFTER_QUESTION_VENUE.search(remainder):
        title = remainder[:match.start()]
    elif match := _VENUE.search(remainder):
        title = remainder[:match.start()]
    else:
        title = remainder.split(". ", 1)[0]
    title = _DATE_TAIL.sub("", title)
    title = re.sub(r"\s+(?:19|20)\d{2}[a-z]?\.?$", "", title, flags=re.I)
    title = _clean(title)
    if (len(title) < 4 or not re.search(r"[A-Za-zÀ-ÖØ-öø-ÿ\u3400-\u9fff]", title)
            or re.match(r"^(?:https?://|doi:|PMID:)", title, re.I)):
        return ""
    return title


def _clean(value: str) -> str:
    return value.strip(" \t\r\n,.;:‘’“\"”) ")
