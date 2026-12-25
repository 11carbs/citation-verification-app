"""第二人：用整條原始書目去 Crossref 比對，再獨立驗證回傳的是不是同一篇。

**為什麼需要這一層**

``reference_metadata`` 用 regex 抽篇名，但作者年份制沒有統一標準。拿 218 份
開放存取論文全文抽出的 7,294 筆真實書目實測，regex 只抽得到 27%：
APA／Harvard 括號年份（佔 32%）能抽到 34%，Vancouver 那種「年份在句尾」
（佔 23%）只有 1%，而且愈想多抽就愈容易抽錯。

**抽錯比抽不到更糟**：錯的篇名會讓系統去取到別篇論文的全文，產生假的
「引用與來源不符」，那正是本研究要偵測的東西。

所以這一層換個方向：不猜篇名，把**整條原文**丟給 Crossref 的
``query.bibliographic``（官方文件說它就是給 citation look up 用的，
最佳匹配排第一），篇名由權威紀錄提供。

**驗證必須獨立**

只看 Crossref 的分數不夠。驗證用的第一作者姓氏與年份是
``reference_metadata`` 從原文**自己抽出來**的，跟 Crossref 無關；兩邊各自
取得、互相印證才算驗證。只採用 Crossref 的回答等於把判斷外包出去。

**門檻怎麼定的**

校準數據、採用規則與已知限制都寫在 ``CROSSREF_MIN_SCORE`` 與
``REJECTED_CROSSREF_TYPES`` 常數旁邊，以及 ``MatchDecision`` 的 docstring。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from enum import StrEnum

from src.reference_lookup import CROSSREF_BASE, HttpClient, crossref_main_title, crossref_title, fold_text, normalize_title, same_name, title_similarity
from src.reference_metadata import ReferenceMetadata


# Crossref 回傳的相關性分數。校準樣本見模組 docstring：分數低於 60 的那一段
# 在樣本裡**沒有一筆**篇名對得上，所以低分不是「比較不確定」，是「錯的」。
# 門檻來自 298 筆校準（218 筆有 regex 篇名可對照、80 筆 regex 失敗）。
# 語料是 218 份開放存取論文全文裡的真實書目，跨領域跨出版社。
#
# Crossref 分數的分層一致率（200 筆那輪）：
#   0–40 0%、40–60 3%、60–70 31%、70–90 57%、90–120 90%、120–200 93%、200+ 100%
#
# 規則比較（採用率／篇名幾乎相同／判定為同一篇，後者容許副標題完整度不同）：
#   不驗證           100% / 63% / —
#   score>=70        70% / 88% / —
#   score>=70＋作者＋年份  58% / 90% / 97%
#   score>=90＋作者＋年份  53% / 92% / 99%   ← 採用這條
#
# 兩個數字差在哪：不一致的 12 筆裡多數不是配錯論文，是副標題完整度不同
# （`3DTV at Home: Eulerian-Lagrangian...` 對上 Crossref 的 `3DTV at home`）。
# 真正配到不同論文的只有 2 筆（126 筆中），例如 Megatron-LM 配到同一群作者的
# 另一篇 GPU 訓練論文。
#
# ⚠️ 兩個先前被推翻的結論，留著避免有人再走一次：
#   1. 45 筆小樣本看起來「>=120 全數正確、可免核對作者」，200 筆重測是 93%，不成立
#   2. 「作者相符」原本會拒絕掉 100% 需要救援的書目，因為舊版的 first_author
#      只在篇名抽到時才有值。已改成獨立抽取
#
# ⚠️ 對照組是本機 regex 抽的篇名，不是人工標註的黃金標準，所以這是一致率不是精確率。
CROSSREF_MIN_SCORE = 90.0
# 送出去的字串長度上限。整條書目通常 100–300 字元；超長多半是解析時把好幾筆
# 黏在一起了，送出去只會拿到雜訊。
MAX_QUERY_CHARS = 600

# Crossref 收錄的不只論文，還有審稿意見、圖表元件、整本期刊這些附屬紀錄，
# 它們的作者與年份跟正篇一樣，分數還可能更高，但**不是可以比對引用的來源文本**。
#
# 2026-11-28 實測（SciCiteVal 24 筆）：scite 那篇拿到全場最高的 216.2 分，
# 作者、年份、篇名全對，但 DOI 是 `10.1162/qss_a_00146/v2/response1`
# （type=peer-review，正篇是 `10.1162/qss_a_00146`，type=journal-article）。
# 取全文時只抓到 14 字，退回摘要，證據從 55,292 字掉到 1,354 字。
#
# 用排除法而不是允許清單：Crossref 之後新增型別時，寧可放行再補規則，
# 也不要默默把正常的論文全部拒掉。
REJECTED_CROSSREF_TYPES = frozenset({
    "peer-review",      # 審稿意見與作者回覆
    "component",        # 論文裡的單張圖表
    "journal",          # 整份期刊
    "journal-issue",    # 整期
    "journal-volume",   # 整卷
    "book-series",
    "book-set",
    "proceedings-series",
    "grant",
    "report-component",
})

# 姓氏前綴（van、da、de 這些）單獨拿來比對幾乎一定誤中，不當候選。
# 任一候選對上就算相符，所以多一個雜訊候選就等於少一道驗證。
_NAME_PARTICLES = frozenset({
    "af", "al", "av", "bin", "da", "das", "de", "del", "della", "den", "der",
    "des", "di", "do", "dos", "du", "el", "ibn", "la", "le", "ten", "ter",
    "van", "von", "y", "zu",
})


class MatchStatus(StrEnum):
    """比對的結果。四種要分開，不可以混成「查不到」。"""

    CONFIRMED = "比對並驗證通過"
    LOW_SCORE = "有候選但相關性不足"
    AUTHOR_MISMATCH = "有候選但第一作者對不上"
    YEAR_MISMATCH = "有候選但年份對不上"
    WRONG_TYPE = "候選不是可比對的來源文本"
    TITLE_DISAGREEMENT = "篇名或副標題無法確認"
    NO_CANDIDATE = "Crossref 查無候選"
    NOT_ATTEMPTED = "未送出比對"
    LOOKUP_FAILED = "比對查詢失敗"


@dataclass(frozen=True, slots=True)
class MatchDecision:
    """一筆書目的比對結果。

    ``title`` 只有在 ``status is CONFIRMED`` 時才有值。其餘狀態一律留空，
    呼叫端不可以拿沒驗證過的候選來用。
    """

    status: MatchStatus = MatchStatus.NOT_ATTEMPTED
    title: str = ""
    doi: str = ""
    score: float = 0.0
    candidate_title: str = ""   # 沒通過驗證時也留著，給人看為什麼被拒絕
    note: str = ""
    main_title: str = ""        # 書籍與會議論文的主標題；期刊沒有 DOI 時省略副標題不足以確認身分

    @property
    def confirmed(self) -> bool:
        return self.status is MatchStatus.CONFIRMED


def _surname_candidates(first_author: str) -> set[str]:
    """姓氏在哪一個位置，不同格式不一樣，所以頭尾都當候選。

    - `Abalkina, A.`（逗號制）→ 姓在前
    - `Anna Abalkina`（APA／ACL）→ 姓在後
    - `Rumble SM`（Vancouver）→ 姓在前，後面是縮寫

    任一個對得上就算相符。縮寫（兩個字母以內、或全大寫的短字串）不當候選，
    否則「SM」「A」這種幾乎一定會誤中。
    """

    name = first_author.strip().strip(".,;")
    if not name:
        return set()
    if "," in name:
        name = name.split(",", 1)[0].strip()
    tokens = [t.strip(".,;()[]\u2019\'") for t in name.split()]
    return {
        t.casefold() for t in tokens
        if len(t) >= 2
        and any(ch.isalpha() for ch in t)
        and not _is_initials(t)
        and t.casefold() not in _NAME_PARTICLES
    }


def _is_initials(token: str) -> bool:
    """``SM``、``A``、``JR`` 是縮寫；``Ho``、``Wu`` 是姓氏。

    靠「全大寫且很短」判斷，不靠長度：舊版用 ``len > 2`` 排除縮寫，結果連
    ``Ho``、``Wu``、``Li``、``Ng``、``Xu`` 一起排除，對東亞與東南亞姓氏整類失效
    （2026-11-28 實測：``Xanh Ho`` 的候選 114.6 分、篇名完全正確，卻被判
    「第一作者對不上」）。全大寫的長字串（``ABALKINA``）是把姓氏寫成大寫，要留著。
    """

    return token.isupper() and len(token) <= 3


def edition_number(text: str) -> str:
    match = re.search(r"\b(\d+|first|second|third|fourth|fifth)(?:st|nd|rd|th)?\s+(?:ed\.|edition\b)|第\s*(\d+)\s*版", text, re.I)
    if not match:
        return ""
    value = (match[1] or match[2]).lower()
    return dict(first="1", second="2", third="3", fourth="4", fifth="5").get(value, value)


def publication_conflict(raw, record, meta):
    kind = str(record.get("type") or "").lower()
    if kind and re.search(r"\b(?:in proceedings of|in proc\.|proceedings of the [^,.\n]{0,80}(?:conference|symposium|workshop))\b", raw, re.I) and kind != "proceedings-article":
        return "出版類型不符"
    if kind in {"book", "monograph", "edited-book", "proceedings-article"}:
        years = _publication_years(record)
        if years and meta.publication_year and meta.publication_year not in years:
            return "出版年份不符"
        authors = record.get("author") or []
        if authors and meta.first_author:
            family = authors[0].get("family") or authors[0].get("name")
            if family and not first_author_matches(meta.first_author, authors[0]):
                return "第一作者不符"
    edition = edition_number(raw)
    actual = str(record.get("edition-number") or "").strip()
    if edition and (kind and kind not in {"book", "monograph", "edited-book", "book-chapter"}
                    or actual and edition != (edition_number(actual + " edition") or actual)):
        return "書籍版本不符"
    return ""


def first_author_matches(name, author):
    """Compare a cited first author with a Crossref author record.

    Entries write the same person as ``Dai``, ``Z. Dai``, ``Zihang Dai`` (ACL) or
    ``Dai Z`` (Vancouver), while Crossref keeps the family name in its own field.
    The whole family name must match. A given name present on both sides must also
    agree on its initial, so ``Jun Li`` is not accepted for ``Wei Li``.
    """
    family = author.get("family") or author.get("name") or ""
    if same_name(name, family):
        return True
    written = re.findall(r"[^\s.]+", name or "")
    given = fold_text(author.get("given") or "")
    for german in (False, True):
        words = [fold_text(word, german=german) for word in written]
        target = fold_text(family, german=german)
        for size in range(1, len(words)):
            if " ".join(words[-size:]) == target:
                return not given or not words[0] or words[0][0] == given[0]
            if " ".join(words[:size]) == target and all(_is_initials(word) for word in written[size:]):
                return not given or not words[size] or words[size][0] == given[0]
    return False


def _publication_years(record):
    return {parts[0][0] for key in ("issued", "published-print", "published-online")
            if (parts := (record.get(key) or {}).get("date-parts")) and parts[0]}


def matches_main_title(meta, record):
    """A missing subtitle requires independent anchors, even for a high-scoring hit."""
    if not record.get("subtitle") or not same_name(meta.title, crossref_main_title(record)):
        return False
    if not meta.doi and record.get("type") not in {"book", "monograph", "edited-book", "proceedings-article"}:
        return False
    authors = record.get("author") or []
    first = authors[0] if authors and isinstance(authors[0], dict) else {}
    if not first_author_matches(meta.first_author, first):
        return False
    years = _publication_years(record)
    return bool(meta.publication_year and meta.publication_year in years)


def _candidate_year(item: dict) -> int | None:
    parts = (item.get("issued") or {}).get("date-parts") or []
    if parts and isinstance(parts[0], list) and parts[0]:
        value = parts[0][0]
        return value if isinstance(value, int) else None
    return None


def _candidate_surnames(item: dict) -> set[str]:
    """候選的作者姓氏，拆成 token 集合。

    **一定要拆 token，不可以用子字串比對。** 兩個字母的姓氏一旦允許，
    ``"ho" in "thomson schneider"`` 就會是 ``True``，驗證等於沒做。
    複姓（``van der Berg``、``da Silva``）本身也要拆開，否則對不上。
    """

    authors = item.get("author")
    if not isinstance(authors, list):
        return set()
    joined = " ".join(
        str(a.get("family") or "") for a in authors if isinstance(a, dict)
    )
    return {t.strip(".,;()[]\u2019\'").casefold()
            for t in joined.split() if any(ch.isalpha() for ch in t)}


def match_reference(
    raw_reference: str,
    meta: ReferenceMetadata,
    http: HttpClient,
    *,
    min_score: float = CROSSREF_MIN_SCORE,
) -> MatchDecision:
    """把整條書目丟給 Crossref，再用 ``meta`` 的作者與年份獨立驗證。

    ``meta`` 必須是從 ``raw_reference`` 本身解析出來的，不能是別處來的，
    否則驗證就不是獨立的。
    """

    query = " ".join(raw_reference.split())[:MAX_QUERY_CHARS]
    if len(query) < 20:
        return MatchDecision(
            status=MatchStatus.NOT_ATTEMPTED, note="書目太短，不送出比對",
        )

    status_code, payload, error = http.get(
        CROSSREF_BASE,
        {"query.bibliographic": query, "rows": 1,
         "select": "DOI,title,subtitle,author,issued,score,type"},
    )
    if error or status_code != 200 or not isinstance(payload, dict):
        # 查詢失敗跟「查無此文獻」是兩件事，不可以混：前者重跑可能有結果
        return MatchDecision(
            status=MatchStatus.LOOKUP_FAILED,
            note=f"Crossref 比對失敗（HTTP {status_code}{'；' + error if error else ''}）",
        )

    items = ((payload.get("message") or {}).get("items") or [])
    item = items[0] if items and isinstance(items[0], dict) else None
    if not item:
        return MatchDecision(status=MatchStatus.NO_CANDIDATE, note="Crossref 沒有回傳候選")

    candidate_title = crossref_title(item)
    score = float(item.get("score") or 0.0)
    doi = str(item.get("doi") or item.get("DOI") or "").lower()
    base = MatchDecision(candidate_title=candidate_title, score=score, doi=doi,
                         main_title=crossref_main_title(item) if matches_main_title(meta, item) else "")

    # 型別先篩，再看分數：審稿回覆這類附屬紀錄的作者、年份、篇名都跟正篇一樣，
    # 分數還可能是全場最高，分數與作者核對都擋不住它
    record_type = str(item.get("type") or "").casefold()
    manuscript = re.search(r"\b(?:manuscript submitted for publication|unpublished manuscript)\b", raw_reference, re.I)
    if conflict := publication_conflict(raw_reference, item, meta):
        return replace(base, status=MatchStatus.WRONG_TYPE, doi="", note=f"Crossref 候選與書目不符：{conflict}")
    if (record_type in REJECTED_CROSSREF_TYPES
            or (meta.venue and record_type and record_type != "journal-article")
            or (manuscript and record_type in {"journal-article", "book", "proceedings-article"})):
        return replace(
            base, status=MatchStatus.WRONG_TYPE, doi="",
            note=f"候選的 Crossref 型別是 {record_type}，不是論文本體",
        )

    if score < min_score:
        return replace(
            base, status=MatchStatus.LOW_SCORE,
            note=f"相關性 {score:.1f} 低於門檻 {min_score:.0f}",
        )
    if not candidate_title:
        return replace(
            base, status=MatchStatus.NO_CANDIDATE,
            note="候選紀錄沒有篇名",
        )

    year = _candidate_year(item)
    if meta.publication_year is not None and year is not None and abs(year - meta.publication_year) > 1:
        # 差一年放行：線上先行出版與正式出版年份常常差一年
        return replace(
            base, status=MatchStatus.YEAR_MISMATCH,
            note=f"書目寫 {meta.publication_year}，候選是 {year}",
        )

    # 分數再高也要作者相符。分數是 Crossref 自己給的，拿它驗證它自己的答案
    # 不叫驗證；作者是我們從原文獨立抽出來的，那才是另一個證據來源。
    surnames = _surname_candidates(meta.first_author)
    # Du、Le、Do 既是歐語姓氏前綴也是常見的東亞姓氏，會被當成雜訊濾掉。
    # 完整姓名已與候選的第一作者相符時，不需要再靠單一 token 比對。
    authors = item.get("author")
    first = authors[0] if isinstance(authors, list) and authors and isinstance(authors[0], dict) else {}
    same_first_author = first_author_matches(meta.first_author, first)
    if not surnames and not same_first_author:
        return replace(
            base, status=MatchStatus.AUTHOR_MISMATCH,
            note="抽不到第一作者，沒有獨立證據可以核對這個候選",
        )
    found = _candidate_surnames(item)
    organization = meta.first_author.strip(" .").casefold()
    group_match = any(isinstance(a, dict) and str(a.get("name", "")).strip(" .").casefold() == organization
                      for a in item.get("author") or ())
    if (not base.main_title and not group_match and not same_first_author
            and not any(name in found for name in surnames)):
        return replace(
            base, status=MatchStatus.AUTHOR_MISMATCH,
            note=f"第一作者「{meta.first_author}」不在候選的作者清單裡",
        )

    if item.get("subtitle") and same_name(meta.title, crossref_main_title(item)) and not base.main_title:
        return replace(base, status=MatchStatus.TITLE_DISAGREEMENT, doi="", note="省略副標題且無法核對出版版本")

    note = f"Crossref 相關性 {score:.1f}"
    if meta.title and title_similarity(meta.title, candidate_title) < 0.85:
        # 兩條路給出不同篇名時要留痕跡，之後查得出是哪一邊錯
        note += f"；與本機解析的篇名不同（本機：{meta.title[:60]}）"
    return MatchDecision(
        status=MatchStatus.CONFIRMED, title=candidate_title, doi=doi,
        score=score, candidate_title=candidate_title, note=note, main_title=base.main_title,
    )


_DASH = r"\s*[-‐‑–—]+\s*"
_VOLUME = re.compile(r"\bvol(?:ume)?\.?\s*(\d+)", re.I)
_PAGES = re.compile(r"\bpp?\.?\s*(\d+)" + _DASH + r"(\d+)", re.I)
# Styles without "vol." and "pp." print "19, 821–834", "19(4), 821–834" or "19(4):821–834".
_VOLUME_PAGES = re.compile(r"(?<![\d.])(\d{1,4})\s*(?:\([^)]*\))?\s*[,:]\s*(?:pp?\.?\s*)?(\d+)" + _DASH + r"(\d+)", re.I)
_ORDINAL = re.compile(r"[ivx]+|\d+")
_BOOK_TYPES = frozenset({"book", "monograph", "edited-book"})


def _full_range(first: str, last: str) -> tuple[int, int]:
    """Expand a shortened end page: 364–77 is 364–377."""
    return int(first), int(first[:-len(last)] + last if len(last) < len(first) else last)


def _printed_anchor(published: str, item: dict) -> bool | None:
    """Compare printed volume and page range: True if both agree, False if either differs, None if unknown."""
    volume, pages = _VOLUME.search(published), _PAGES.search(published)
    volume, pages = volume and volume[1], pages and pages.groups()
    compact = _VOLUME_PAGES.search(published)
    if compact and not 1900 <= int(compact[1]) <= 2100:  # "Dublin, 2024, pp. 215–219" prints a year there.
        volume, pages = volume or compact[1], pages or compact.groups()[1:]
    indexed_volume = str(item.get("volume") or "")
    indexed_pages = re.fullmatch(r"(\d+)" + _DASH + r"(\d+)", str(item.get("page") or ""))
    same_volume = int(volume) == int(indexed_volume) if volume and indexed_volume.isdecimal() else None
    same_pages = _full_range(*pages) == _full_range(*indexed_pages.groups()) if pages and indexed_pages else None
    if same_volume is False or same_pages is False:
        return False
    return True if same_volume and same_pages else None


def _printed_venue(published: str, item: dict) -> bool:
    """The entry names the place of publication: the same title often exists as a paper and as an article."""
    names = [*(item.get("container-title") or []), *(item.get("short-container-title") or [])]
    if item.get("type") in _BOOK_TYPES:
        names.append(item.get("publisher"))
    text = f" {fold_text(published)} "
    return any(f" {fold_text(name)} " in text for name in names if name and fold_text(name))


def _identical_title(left: str, right: str) -> bool:
    # Folding drops accents, which are part of the letter in Japanese, and symbols, which tell C++ from C#.
    fold = fold_text if (left + right).isascii() or not re.search(r"[\u3040-\u9fff\uac00-\ud7af]", left + right) else normalize_title
    return fold(left) == fold(right) and _symbols(left) == _symbols(right)


def _symbols(title: str) -> list[str]:
    return re.findall(r"[+#*]", title)


def _cited_name(name: str, raw: str, authors: list) -> str:
    """APA parsing keeps the surname alone; restore the initial printed in "Zhang, J." or "Zhang, Jing"."""
    if not name or "," in name or "." in name:
        return name
    after = r"(?<!\w)" + re.escape(name) + r",\s*"
    if len(name.split()) > 1:
        # "van der Berg, W." holds a surname. "Shengmin Xu, J. Ning" lists two people.
        found = re.search(after + r"([A-Z])\.(?:[\s-]*[A-Z]\.)*\s*(?:[,&(;.]|and\b|et\b|$)", raw[:300])
        return f"{found[1]}. {name}" if found else name
    found = re.search(after + r"([A-Z][\w-]*)", raw[:300])
    # In "Zhang, Wang, and Li" the next word is another author, not a given name.
    if not found or len(found[1]) > 1 and any(same_name(found[1], a.get("family") or "") for a in authors[1:]):
        return name
    return f"{found[1][0]}. {name}"


def _same_work(raw: str, published: str, meta: ReferenceMetadata, item: dict) -> tuple[bool, bool] | None:
    """(volume and pages agree, title and author agree exactly), or None when the record is another work."""
    title, kind = crossref_title(item), str(item.get("type") or "").casefold()
    authors = [author for author in item.get("author") or [] if isinstance(author, dict)]
    if not item.get("DOI") or not title or not authors or kind in REJECTED_CROSSREF_TYPES or publication_conflict(raw, item, meta):
        return None
    if (kind == "posted-content" and not re.search(r"preprint|rxiv|ssrn", raw, re.I)
            or kind == "dissertation" and not re.search(r"thesis|dissertation", raw, re.I)
            or kind == "dataset" and not re.search(r"data\s?set|\[data\]", raw, re.I)):
        return None
    anchor = _printed_anchor(published, item)
    if anchor is False or meta.publication_year not in _publication_years(item):
        return None
    if not anchor and not _printed_venue(published, item):
        return None
    same_title = _identical_title(meta.title, title)
    if not same_title:
        parts = [[word for word in fold_text(text).split() if _ORDINAL.fullmatch(word)] for text in (meta.title, title)]
        if not anchor or parts[0] != parts[1] or _symbols(meta.title) != _symbols(title) or not (
                title_similarity(meta.title, title) >= 0.90 or matches_main_title(meta, item)):
            return None
    name, family = _cited_name(meta.first_author, raw, authors), authors[0].get("family") or authors[0].get("name") or ""
    same_author = first_author_matches(name, authors[0])
    if not same_author and not (anchor and first_author_matches(name, {"family": family})):
        return None
    return bool(anchor), same_title and same_author


def match_unregistered_doi(raw: str, meta: ReferenceMetadata, http: HttpClient) -> tuple[MatchDecision, dict]:
    """Find the work behind a misprinted DOI by title, first author and year.

    The entry must also name the venue on record, or print its volume and page range. When the title is
    only nearly identical, or the given name differs, volume and pages are required: sibling papers of one
    group share most of a title, and a common surname proves little.
    """
    if not (meta.title and meta.first_author and meta.publication_year) or len(fold_text(meta.title)) < 12:
        return MatchDecision(note="書目缺少可核對的篇名、第一作者或年份，不改用篇名查詢"), {}
    if edition_number(raw):
        return MatchDecision(note="書目指定書籍版次，篇名查詢無法核對版次，不採用"), {}
    code, payload, error = http.get(CROSSREF_BASE, {
        "query.bibliographic": f"{meta.title} {meta.first_author}"[:MAX_QUERY_CHARS], "rows": 5,
        "select": "DOI,title,subtitle,author,issued,published-print,published-online,type,volume,page,"
                  "container-title,short-container-title,publisher,score"})
    if error or code != 200 or not isinstance(payload, dict):
        return MatchDecision(MatchStatus.LOOKUP_FAILED, note=f"篇名查詢失敗（HTTP {code}），未能確認是哪一篇"), {}
    entry = " ".join(raw.split())
    at = entry.casefold().find(meta.title.casefold())
    published = entry[at + len(meta.title):] if at >= 0 else entry
    published = re.sub(r"\S*10\.\d{4,9}/\S+", " ", published)
    found = {}
    items = (payload.get("message") or {}).get("items")
    for item in items if isinstance(items, list) else []:
        try:
            same = _same_work(raw, published, meta, item)
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue  # One malformed record must not hide the others.
        if same:
            found[str(item["DOI"]).lower()] = (*same, item)
    best = [doi for doi in found if found[doi][0]] or list(found)
    if not best:
        return MatchDecision(MatchStatus.NO_CANDIDATE, note="改用篇名查詢，沒有篇名、第一作者、年份及出處都相符的紀錄"), {}
    if len(best) > 1:
        return MatchDecision(MatchStatus.TITLE_DISAGREEMENT, note="改用篇名查詢，有多筆相符，無法確定是哪一筆"), {}
    _, exact, item = found[best[0]]
    title = crossref_title(item)
    note = "篇名、第一作者、年份及出處相符" if exact else "篇名或作者縮寫略有出入，但第一作者姓氏、年份、卷號及頁碼相符"
    return MatchDecision(MatchStatus.CONFIRMED, title=title, doi=best[0], score=float(item.get("score") or 0),
                         candidate_title=title, note=note), item
