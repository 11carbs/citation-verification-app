"""Conservative title extraction from bibliography entries of the input paper."""

from __future__ import annotations

import re


_NUMBER = re.compile(r"^\s*(?:\[\d+\]|\d+[.)])\s*")
_QUOTED = re.compile(r"[“\"](?P<title>[^”\"]{3,300})[”\"]|‘‘(?P<single>.+?)’’")
_YEAR_AFTER_AUTHORS = re.compile(
    r"\b(?:19|20)\d{2}[a-z]?\.\s+(?!doi\b|https?://|url\b|available\b)(?=\S)",
    re.I,
)
_APA_YEAR = re.compile(r"\((?:19|20)\d{2}[a-z]?\)\.\s+(?=\S)", re.I)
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
    r"(?<=[?!])\s+(?=(?:In\s|[A-Z][A-Za-z& -]{3,80}"
    r"(?:,\s*\d|\.\s*(?:19|20)\d{2})))"
)
_DATE_TAIL = re.compile(r",?\s+(?:(?:January|February|March|April|May|June|July|August|"
                        r"September|October|November|December)\s+)?(?:19|20)\d{2}[a-z]?\.?$", re.I)


def extract_reference_title(raw: str, *, ref_id: str, year: str = "") -> str:
    """Return a title only when a recognizable bibliography boundary is present.

    This is a parser output, never an inferred title from an external search.
    Unrecognized entries remain empty rather than supplying a wrong search key.
    """
    text = _NUMBER.sub("", " ".join(raw.split()))
    quoted = _QUOTED.search(text)
    if quoted:
        return _clean(quoted.group("title") or quoted.group("single"))

    start = None
    if ref_id.startswith("ref_n_"):
        # Do this before the author-year fallback: a Vancouver reference can
        # end with "2005. https://...", which is not its title.
        if match := _BYLINE_END.search(text):
            start = match.end()
    elif match := _APA_YEAR.search(text):
        start = match.end()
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
    if match := _AFTER_QUESTION_VENUE.search(remainder):
        title = remainder[:match.start()]
    elif match := _VENUE.search(remainder):
        title = remainder[:match.start()]
    else:
        title = remainder.split(". ", 1)[0]
    title = _DATE_TAIL.sub("", title)
    title = re.sub(r"\s+(?:19|20)\d{2}[a-z]?\.?$", "", title, flags=re.I)
    title = _clean(title)
    if (len(title) < 4 or not re.search(r"[A-Za-zÀ-ÖØ-öø-ÿ]", title)
            or re.match(r"^(?:https?://|doi:|PMID:)", title, re.I)):
        return ""
    return title


def _clean(value: str) -> str:
    return value.strip(" \t\r\n,.;:‘’“\"”) ")
