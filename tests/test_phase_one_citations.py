from src.document_conversion import ConvertedDocument, DocumentBlock, convert_pasted_paper
from src.whole_paper import extract_whole_paper


def test_cjk_pdf_wrap_recovers_claim_without_following_sentence():
    blocks = (
        DocumentBlock("a", "這段文字重組成同一個引用", "page:1/block:1", 1, (114, 100, 500, 113)),
        DocumentBlock("b", "陳述 (Smith, 2020)。下一句另有含意。", "page:1/block:2",
                      1, (90, 120, 489, 134)),
        DocumentBlock("c", "參考資料", "page:2/block:1", 2, (90, 100, 165, 113)),
        DocumentBlock("d", "Smith, A. (2020). Document parsing.", "page:2/block:2",
                      2, (90, 120, 420, 134)),
    )
    result = extract_whole_paper(ConvertedDocument(
        "fixture", "paper.pdf", "pdf", "", blocks, (), "fixture",
    ))
    assert len(result.pairs) == 1
    pair = result.pairs[0]
    assert pair.claim_text == "這段文字重組成同一個引用陳述 (Smith, 2020)。"
    assert pair.block_ids == ("a", "b")
    assert pair.reference.title == "Document parsing"


def test_apa_ranges_and_initials_do_not_select_a_similar_but_different_source():
    result = extract_whole_paper(convert_pasted_paper(
        "上一個句子。就本文而言，R. Ma et al. (2026)使用另一套方法。"
        "其他方法見 Chen, Miller, and Smith (2020)，也可參考 Fanelli (2010, 2012)。\n\n"
        "參考文獻\n"
        "Ma, L., King, J., & Tan, K. (2026). First methods.\n"
        "Ma, R., King, J., & Tan, K. (2026). Second methods.\n"
        "Chen, A., Miller, A., & Smith, A. (2020). Third methods.\n"
        "Chen, A., Olsen, B., & Smith, A. (2020). Other methods.\n"
        "Fanelli, F. (2010). Early work.\n"
        "Fanelli, F. (2012). Later work."
    ))
    assert [p.reference.title for p in result.pairs] == [
        "Second methods", "Third methods", "Early work", "Later work",
    ]
    assert result.pairs[0].citation_marker == "R. Ma et al. (2026)"


def test_apa_reference_wraps_accept_editors_and_organization_without_confusing_pages():
    result = extract_whole_paper(convert_pasted_paper(
        "Researchers studied outcomes (e.g., Science Research Association, n.d.; Miller & Chen, 2012).\n\n"
        "References\n"
        "Science Research Association. (n.d.). Replication reports.\n"
        "678. doi:10.1000/report\n"
        "Miller, T., & Chen, A. (2012). The first paper.\n"
        "Miller, T., & Chen, A. (Eds.). (2012). The second paper.\n"
    ))
    assert len(result.references) == 3
    assert result.references[0].doi == "10.1000/report"
    assert [p.match_status for p in result.pairs] == ["matched", "ambiguous"]
    assert len(result.pairs[1].candidate_ref_ids) == 2


def test_numbered_chinese_thesis_website_and_wrapped_arxiv_id():
    result = extract_whole_paper(convert_pasted_paper(
        "前句不含引文。甲來自[1]；乙來自[2]。丙見[3]。\n\n"
        "參考資料\n"
        "[1] 王小明，論文分類之研究，碩士論文，大學，2003。\n"
        "[2] 科學資源網站，https://example.org/ [Access: Jun. 28, 2008]\n"
        "[3] B. Author, “A technical study,” 2023. https://arxiv.org/abs/2304.12749\n"
    ))
    assert [p.reference.title for p in result.pairs] == [
        "論文分類之研究", "科學資源網站", "A technical study",
    ]
    assert result.references[0].year == "2003"
    assert not result.references[1].year
    assert result.references[2].url == "https://arxiv.org/abs/2304.12749"


def test_pdf_keyword_in_middle_of_block_is_prose_rather_than_a_section():
    blocks = (
        DocumentBlock("body", "The procedure confirms\nresults\n(Miller, 2021).",
                      "page:1/block:1", 1, (50, 100, 280, 130)),
        DocumentBlock("heading", "References", "page:1/block:2", 1, (50, 143, 190, 154)),
        DocumentBlock("entry", "Miller, A. (2021). The study.",
                      "page:1/block:3", 1, (50, 160, 240, 171)),
    )
    result = extract_whole_paper(ConvertedDocument(
        "fixture", "paper.pdf", "pdf", "", blocks, (), "fixture",
    ))
    assert result.pairs[0].claim_text == "The procedure confirms results (Miller, 2021)."
    assert result.pairs[0].match_status == "matched"


def test_pdf_apa_year_on_next_block_stays_with_reference_marker():
    blocks = (
        DocumentBlock("first", "The comparison cited both authors (White, 2012; Gray,",
                      "page:1/block:1", 1, (50, 100, 280, 114)),
        DocumentBlock("next", "2013). The next sentence is unrelated.",
                      "page:1/block:2", 1, (50, 120, 275, 134)),
        DocumentBlock("heading", "References", "page:1/block:3", 1, (50, 143, 190, 154)),
        DocumentBlock("entries", "White, A. (2012). First study.\nGray, B. (2013). Second study.",
                      "page:1/block:4", 1, (50, 160, 240, 195)),
    )
    result = extract_whole_paper(ConvertedDocument(
        "fixture", "paper.pdf", "pdf", "", blocks, (), "fixture",
    ))
    assert {pair.claim_text for pair in result.pairs} == {
        "The comparison cited both authors (White, 2012; Gray, 2013).",
    }
    assert [pair.reference.title for pair in result.pairs] == ["First study", "Second study"]


def test_pdf_table_rows_are_extended_only_by_repeated_matching_borders():
    from types import SimpleNamespace

    from pymupdf import Rect

    from src.document_conversion import _pdf_table_boxes

    box = (70, 195, 490, 235)
    horizontal = [
        {"rect": Rect(left, y, right, y + 1)}
        for y in (195, 235, 314, 390)
        for left, right in ((70, 210), (211, 350), (351, 490))
    ]
    unrelated = {"rect": Rect(70, 425, 490, 426)}
    page = SimpleNamespace(
        find_tables=lambda: SimpleNamespace(tables=[SimpleNamespace(bbox=box)]),
        get_drawings=lambda: [*horizontal, unrelated],
    )
    assert _pdf_table_boxes(page) == [(70, 195, 490, 391)]


def test_book_title_and_publication_year_are_not_confused_with_initials_or_pages():
    outcome = extract_whole_paper(convert_pasted_paper(
        "Sources [1, 2].\nReferences\n"
        "[1] Sam A. James and John B. King, Modern Retrieval, Academic Press, 1986.\n"
        "[2] A. Lee, “Research methods,” p. 1994–2009, Jan. 2024. https://example.org/2005"
    ))
    assert [r.year for r in outcome.references] == ["1986", "2024"]
    assert outcome.references[0].title == "Modern Retrieval"


def test_listed_coauthor_before_et_al_and_undated_special_issue():
    outcome = extract_whole_paper(convert_pasted_paper(
        "Liu, Sun, et al. (2026) studied usage. "
        "Several examples exist (e.g., special issues of Some Journal, 2001, and Brown & King, 2001).\n"
        "References\n"
        "Liu, A., Sun, C., & Wang, F. (2026). First study.\n"
        "Liu, A., Green, C., & Wang, F. (2026). Other study.\n"
        "Some Journal, 26. Special Issue. Retrieved from https://example.org/\n"
        "Brown, A., & King, E. (2001). Last study."
    ))
    assert len(outcome.references) == 4
    assert outcome.references[2].title == "Some Journal"
    assert [p.match_status for p in outcome.pairs] == ["matched", "missing_reference", "matched"]
    assert outcome.pairs[0].reference.title == "First study"


def test_report_and_edition_suffixes_do_not_leave_unfinished_titles():
    outcome = extract_whole_paper(convert_pasted_paper(
        "Results (Jones, 1994).\nReferences\n"
        "Jones, T. (1994). A useful book (2nd ed.). Publisher.\n"
        "Lee, R. (1992). Detailed results (Tech. Rep. No. 15). Research Center.\n"
        "Wang, P. (1993). Damaged \x02 text. Journal."
    ))
    assert [ref.title for ref in outcome.references[:2]] == ["A useful book", "Detailed results"]
    assert any(issue.code == "REFERENCE_ENCODING" for issue in outcome.issues)
