"""書目資料庫沒收錄、首頁也沒印出版資訊的 arXiv 全文：只憑首頁的篇名與作者欄核對。

守住的重點是「提到這篇」不等於「就是這篇」：評論、書評、引用它的論文都印著同樣的篇名與姓名。
"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.fulltext_sources import FullTextResult, FullTextStatus
from src.reference_lookup import cited_first_author, distinctive_title, same_person
from src.stage_two_evidence import LegacyEvidenceProvider
from src.stage_two_inputs import CitationCase, PreparedReference
from src.stage_two_run import StageTwoRunner

TITLE = "Deep residual learning for image recognition"
PAGE = "<!-- block_1 -->\nDeep Residual Learning\n\n<!-- block_2 -->\nfor Image Recognition\n\nKaiming He, Jian Sun\n\nAbstract\n\n"
BODY = "Body text. " * 300


def retrieve(page=PAGE, *, title=TITLE, author="Kaiming He", year=2016, url="https://arxiv.org/pdf/1512.03385v1",
             source="oa_pdf", status="low_score", raw=None, first_page="", **changes):
    raw = raw or f"{author}. {year}. {title}. In Some Conference."
    reference = PreparedReference(title, first_author=author, publication_year=year, identity_status=status, **changes)
    case = CitationCase("doc", "p", "ref_1", "claim", "g", "Some claim.", "[1]", raw)
    fetcher = SimpleNamespace(downloader=None, fetch=lambda meta: FullTextResult(
        FullTextStatus.GOT_FULL_TEXT, page + BODY, source, url, resolved_url=url, first_page=first_page))
    lookup = SimpleNamespace(lookup_with_metadata=Mock(side_effect=ValueError))
    found = LegacyEvidenceProvider(SimpleNamespace(fulltext=fetcher, lookup=lookup), complete_source=True).retrieve(case, reference)
    return found, StageTwoRunner(Mock(simulated=False), Mock(), Mock())._verified_source(found, reference)


def test_front_page_with_title_and_first_author_is_judged_and_disclosed():
    found, judged = retrieve()
    assert judged
    assert "來源為 arXiv 版本" in found.note


def test_switch_restores_the_strict_rule(monkeypatch):
    monkeypatch.setattr("src.stage_two_evidence.ACCEPT_ARXIV_FRONT_PAGE", False)
    assert not retrieve()[1]


@pytest.mark.parametrize("byline", [
    "Kaiming He Xiangyu Zhang Shaoqing Ren", "Kaiming He∗1‡ Xiangyu Zhang2", "Kaiming Heτ Jian Sunτ",
    "Kaiming He and Jian Sun", "Alphabetic author list:∗\n\nKaiming He, Jian Sun", "K. He, J. Sun",
])
def test_byline_styles(byline):
    assert retrieve(f"{TITLE}\n\n{byline}\n\n", raw=f"Kaiming He, Xiangyu Zhang, and Jian Sun. 2016. {TITLE}. In CVPR.")[1]
    assert retrieve(f"Deep Residual Learning\n\nfor Image Recognition∗\n\n{byline}\n\nAbstract\n\n")[1]


@pytest.mark.parametrize("title, author, page", [
    ("Deep Learning", "Ian Goodfellow", "Book Review\n\nDeep Learning\n\nIan Goodfellow\n\nReviewed by Jane Doe"),
    ("Deep Learning", "Ian Goodfellow", "Deep Learning, by Ian Goodfellow\n\nJane Doe"),
    (TITLE, "Kaiming He", f"A Comment on '{TITLE}' by He et al.\n\nJane Doe"),
    (TITLE, "Kaiming He", f"{TITLE} in Chest X-rays\n\nJane Doe\n\nThe model of Kaiming He is used."),
    ("Deep Learning", "Yann LeCun", "Forecasting rainfall\n\nJane Doe\n\nIntroduction\n\nDeep learning\n\nYann LeCun and others"),
    (TITLE, "Kaiming He", f"{TITLE}\n\nJane Doe\n\nThe patient said he agreed."),
    (TITLE, "Kaiming He", f"{TITLE}\n\nJane Doe, Kaiming He"),
    (TITLE, "Kaiming He", f"{TITLE}\n\nKai He"),
    (TITLE, "Smith A", f"{TITLE}\n\nJane Doe\n\nThis is a study."),
    (TITLE, "Kaiming He", f"{TITLE}\n\nThird Edition\n\nKaiming He"),
    ("Introduction", "Kaiming He", "Introduction\n\nKaiming He"),
    (TITLE, "", PAGE), (TITLE, None, PAGE),
    (TITLE, "Kaiming He", f"A Replication Study of\n\n{TITLE}\n\nby Kaiming He et al.\n\nJane Doe"),
    (TITLE, "Kaiming He", f"Discussion of\n\n{TITLE}\n\nby Kaiming He\n\nJane Doe"),
    (TITLE, "Kaiming He", f"An essay about\n\n{TITLE}\n\nby Kaiming He\n\nJane Doe"),
    (TITLE, "Kaiming He", f"Supplementary Material for\n\n{TITLE}\n\nKaiming He, Jian Sun"),
    (TITLE, "Kaiming He", f"{TITLE} 2\n\nKaiming He, Jian Sun"),
    ("Deep learning", "LeCun", "Forecasting rainfall\n\nJane Doe\n\nWe study rain.\n\nRelated work\n\nDeep learning\n\nLeCun et al. introduced nets"),
    ("Deep learning", "LeCun", "Forecasting rainfall\n\nJane Doe\n\nDeep learning\n\nLeCun et al. introduced nets"),
    ("Programming in C++", "Kaiming He", "Programming in C#\n\nKaiming He"),
])
def test_a_page_that_is_not_the_work_is_not_judged(title, author, page):
    assert not retrieve(page + "\n\n", title=title, author=author)[1]


@pytest.mark.parametrize("changes", [
    {"url": "https://example.org/a.pdf"},                    # 只放寬 arXiv 官方檔案
    {"year": 2010}, {"year": 2024}, {"year": None},          # 年份與投稿時間對不上
    {"status": "title_disagreement"},                        # 書目衝突不可被救回
    {"doi": "10.1109/CVPR.2016.90"},                         # 有出版 DOI 時不採用 arXiv 版
    {"first_page": "Published as a workshop paper at ICLR 2016"},
])
def test_limits(changes):
    assert not retrieve(**changes)[1]


@pytest.mark.parametrize("cited, printed, same", [
    ("Dai, Z.", "Zihang Dai", True), ("Dai ZH", "Zihang Dai", True), ("van der Berg", "Anna van der Berg", True),
    ("Zi-Hang Dai", "Zihang Dai", True), ("John Smith Jr.", "John Smith", True),
    ("Jing Zhang", "Jie Zhang", False), ("John Smith Jr.", "James Brown Jr.", False),
    ("John Smith et al.", "J. Brown et al.", False), ("", "Dai", False), ("Dai", None, False),
])
def test_same_person(cited, printed, same):
    assert same_person(cited, printed) is same


def test_printed_initial_is_restored():
    assert cited_first_author("Zhang", "Zhang, J., & Li, K. (2020). A survey.") == "Zhang, J"
    assert cited_first_author("Zhang", "Zhang, Jing. 2020. A survey.") == "Zhang, Jing"
    assert cited_first_author("Zhang J", "Zhang J, Li K. A survey.") == "Zhang J"
    assert cited_first_author("van der Berg", "van der Berg, J., & Li, K. (2020). A survey.") == "van der Berg, J"
    for name in ("Jack W Rae", "K. He"):
        assert cited_first_author(name, f"{name}, Anna Potapenko, X. Zhang. 2020. A survey.") == name
    assert distinctive_title("Deep learning") and not distinctive_title("Introduction")


@pytest.mark.parametrize("raw, author, byline, judged", [
    (f"Smith, J., & Doe, A. (2016). {TITLE}. CVPR.", "Smith", "Jane Doe Alice Smith", False),
    (f"Smith et al. (2016). {TITLE}. CVPR.", "Smith", "Jane Doe Alice Smith", False),
    (f"Smith, J., & Doe, A. (2016). {TITLE}. CVPR.", "Smith", "John Smith Alice Doe", True),
    (f"Smith, J., & Doe, A. (2016). {TITLE}. CVPR.", "Smith", "John B. Smith, Alice Doe", True),
    (f"Zhang, Jing. 2016. {TITLE}. CVPR.", "Zhang", "Jie Zhang", False),
    (f"Zhang, Jing. 2016. {TITLE}. CVPR.", "Zhang", "Jing Zhang", True),
    (f"He, K. (2016). {TITLE} (3rd ed.). Springer.", "He", "Kaiming He", False),
])
def test_names_and_editions_from_the_printed_entry(raw, author, byline, judged):
    assert retrieve(f"{TITLE}\n\n{byline}\n\nAbstract\n\n", raw=raw, author=author)[1] is judged


def test_title_that_ends_in_a_number():
    title = TITLE + " 2"
    assert retrieve(f"{title}\n\nKaiming He\n\n", title=title)[1]
