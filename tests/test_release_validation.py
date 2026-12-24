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


def test_public_defaults_and_no_demo_text(tmp_path, monkeypatch):
    from pathlib import Path
    from streamlit.testing.v1 import AppTest
    monkeypatch.delenv("CITATION_TEST_MODE")
    monkeypatch.chdir(tmp_path)
    for page in ("app.py", "pages/1_Document_conversion.py"):
        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / page), default_timeout=60).run()
        assert not app.exception
        assert not app.toggle
        assert not any("模擬" in c.label for c in app.checkbox)
        assert not any(c.value for c in app.text_area)


def test_review_and_pending_export():
    from src.result_table import complete_rows, rows_to_csv_bytes
    import csv
    import io
    paper = parse("Findings [1]. Missing [9].\n\nReferences\n[1] A. Writer. Article title. Journal, 2020.")
    data = rows_to_csv_bytes(complete_rows([], paper.pairs, "jev-tfu"))
    rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
    assert [r["查核狀態"] for r in rows] == ["尚未執行", "待人工核對"]
    assert all(r["原因"] and r["原句"] for r in rows)


def test_manual_title_page_and_wrong_identifier():
    from types import SimpleNamespace
    from src.stage_two_web import _matches_front_matter
    ref = SimpleNamespace(title="Digital Methods for Applied Science", doi="10.5555/abc", arxiv_id="")
    page = "ORIGINAL ARTICLE\nDigital Methods for\nApplied Science\nAbstract\nExample\n10.5555/abc"
    assert _matches_front_matter(page, ref)
    assert not _matches_front_matter(page.replace("abc", "other"), ref)
    assert not _matches_front_matter("Another paper\nReferences\n" + page, ref)
    assert not _matches_front_matter(page + "\n10.5555/conflict", ref)


def test_manual_docx_full_body():
    import io
    from docx import Document
    from src.fulltext_sources import FullTextFetcher
    doc = Document()
    doc.add_paragraph("A complete source")
    doc.add_paragraph("Methods and results. " * 120 + "Final material.")
    stream = io.BytesIO()
    doc.save(stream)
    result = FullTextFetcher(cache=None).fetch_upload("reference.docx", stream.getvalue())
    assert result.ok and "Final material." in result.markdown


def test_two_author_target_and_abbreviated_group():
    from types import SimpleNamespace
    from src.whole_paper import citation_target
    marker = "(Smith & Cole, 2020; Smith et al., 2020)"
    case = SimpleNamespace(citation_marker=marker, claim_text="Research " + marker,
                           match_status="matched", ref_id="ref_a_1", ref_raw="Smith, A., & Cole, S. (2020).",
                           authors=["Smith", "Cole"], year="2020")
    assert citation_target(case) == "Smith & Cole, 2020"
    case.authors = ["Smith", "Stone", "Reed"]
    assert citation_target(case) == "Smith et al., 2020"


def test_author_only_does_not_become_title():
    assert not extract_reference_title("[5] S. A. Smith.", ref_id="ref_n_5")


def test_chart_legend_is_not_prose():
    from types import SimpleNamespace
    from src.whole_paper import _chart_blocks
    def block(key, x, y, value):
        return SimpleNamespace(page=1, block_id=key, bbox=(x,y,x+20,y+9), markdown=value)
    legend = block("legend", 100, 70, "Baseline [1]\nModel [2]\nProposed")
    paragraph = block("prose", 100, 80, "Others used a different approach [3].")
    document = SimpleNamespace(source_format="pdf", blocks=[legend,paragraph])
    assert not _chart_blocks(document)
    document.blocks.extend(block(str(i), 45, 50+15*i, str(i)) for i in range(5))
    assert _chart_blocks(document) == {"legend"}


def test_unquoted_book_title_with_commas():
    raw = "[6] D. Young and T. Bloom, Time, Data, and Space. University Press, 2004."
    assert extract_reference_title(raw, ref_id="ref_n_6") == "Time, Data, and Space"
