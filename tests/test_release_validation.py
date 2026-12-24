from src.document_conversion import convert_pasted_paper
from src.whole_paper import extract_whole_paper
from src.reference_title import extract_reference_title


def parse(s):
    return extract_whole_paper(convert_pasted_paper(s))


def test_two_reference_sections():
    paper = parse("Main work [1].\n\nReferences\n[1] A. Jones. Main title. Journal, 2020.\n\nAppendix\nOther [1].\n\nReferences\n[1] S. Wrong. Other title. Journal, 2019.")
    assert len(paper.pairs) == 1 and "Jones" in paper.pairs[0].reference.raw_text
    assert any(i.code == "MULTIPLE_BIBLIOGRAPHIES" for i in paper.issues)


def test_stats_vs_citation():
    for value in ("Median 6 (1-3) years.", "Journal 12(2):35-60.", "Age 5 (2) 31 (1)"):
        paper = parse(value + "\n\nFindings agree (1, 2).\n\nReferences\n1. First source.\n2. Second source.")
        assert [p.citation_marker for p in paper.pairs] == ["(1, 2)"] * 2


def test_initials():
    for authors in ["R. B. Jones", "R. B. Jones, M. M. King, and S. Chen"]:
        assert extract_reference_title("[3] " + authors + ". Rapid R-CNN. Journal, 2020.", ref_id="ref_n_3") == "Rapid R-CNN"
