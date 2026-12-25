"""DBLP-style arXiv entries and titles that contain a question or exclamation mark."""

import pytest

from src.reference_metadata import extract_reference_metadata
from src.reference_title import extract_reference_title


@pytest.mark.parametrize("tail, expected", [
    ("ArXiv preprint, abs/2212.08037.", "2212.08037"),
    ("arXiv preprint abs/2212.08037v2.", "2212.08037v2"),
    ("ArXiv, abs/2210.03629.", "2210.03629"),
    ("CoRR, abs/1706.03762.", "1706.03762"),
    ("CoRR, abs/cs/0112017.", "cs/0112017"),
    ("arXiv preprint arXiv:2212.08061.", "2212.08061"),
])
def test_arxiv_identifier_is_read_from_dblp_style(tail, expected):
    raw = f"Bernd Bohnet and Vinh Q Tran. 2022. Attributed question answering. {tail}"
    assert extract_reference_metadata(raw).arxiv_id == expected


@pytest.mark.parametrize("tail", [
    "Journal of Absences, abs/2212.08037.",
    "https://example.org/abs/2212.08037",
    "In Proceedings of ACL, pages 2212–8037.",
])
def test_abs_without_arxiv_or_corr_is_not_an_identifier(tail):
    raw = f"Bernd Bohnet and Vinh Q Tran. 2022. Attributed question answering. {tail}"
    assert extract_reference_metadata(raw).arxiv_id == ""


@pytest.mark.parametrize("title, tail", [
    ("Can’t remember details in long documents? you need some r&r", ". ArXiv preprint, abs/2403.05004."),
    ("Did aristotle use a laptop? a question answering benchmark with implicit reasoning strategies",
     ". TACL, 9:346–361."),
    ("On second thought, let’s not think step by step! bias and toxicity in zero-shot reasoning",
     ". arXiv preprint arXiv:2212.08061."),
    ("Loogle: Can long-context language models understand long contexts", "? ArXiv preprint, abs/2311.04939."),
    ("Loogle: Can long-context language models understand long contexts", "? arXiv preprint arXiv:2311.04939."),
    ("Loogle: Can long-context language models understand long contexts", "? CoRR, abs/2311.04939."),
    ("How long can open-source llms truly promise on context length", "? lmsys.org/blog."),
    ("How long can open-source llms truly promise on context length", "? In Proceedings of ACL."),
])
def test_both_title_parsers_agree_around_question_marks(title, tail):
    raw = f"Jiaqi Li, Mengmeng Wang, and Muhan Zhang. 2023b. {title}{tail}"
    assert extract_reference_metadata(raw).title.rstrip("?") == title
    assert extract_reference_title(raw, ref_id="ref_a_030", year="2023").rstrip("?") == title


def test_parenthesised_year_title_keeps_its_second_half():
    raw = "Geva, M., & Berant, J. (2021). Did aristotle use a laptop? a benchmark with implicit reasoning. TACL."
    assert extract_reference_metadata(raw).title == "Did aristotle use a laptop? a benchmark with implicit reasoning"


def test_title_that_opens_with_a_quotation_keeps_the_part_after_the_colon():
    raw = ("Orion Weller and Benjamin Van Durme. 2024. “according to . . . ”: Prompting language models improves "
           "quoting from pre-training data. In Proceedings of EACL, pages 2288–2301.")
    title = "“according to . . . ”: Prompting language models improves quoting from pre-training data"
    found = extract_reference_metadata(raw)
    assert (found.title, found.first_author, found.publication_year) == (title, "Orion Weller", 2024)
    assert extract_reference_title(raw, ref_id="ref_a_037", year="2024") == title


def test_fully_quoted_title_is_unchanged():
    raw = "[3] A. Author, “Deep learning: a review,” in Proc. ACL, 2024, pp. 1–5."
    assert extract_reference_metadata(raw).title == "Deep learning: a review"
