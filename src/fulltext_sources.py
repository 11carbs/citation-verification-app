"""第二人：被引文獻的開放存取全文取得與轉 Markdown。

取全文分三條路，依被引文獻的識別碼決定走哪一條：

1. arXiv ID → arXiv 官方 HTML 版（``arxiv.org/html/{id}``），沒有 HTML 版才退回 PDF
2. PubMed Central → Europe PMC 的 JATS XML（``/{PMCID}/fullTextXML``）
3. 其他 → 用 OpenAlex 查 OA 位置，**先試 landing page 的 HTML，再試 PDF**（分工要求
   優先使用 HTML、XML；HTML 不經過版面還原，比從 PDF 轉準確）

轉檔優先序是 XML > HTML > PDF，因為 XML 和 HTML 不經過版面還原，誤差最小：

- JATS XML：本模組自己解析（只用標準函式庫，沒有額外相依）
- HTML：有裝 trafilatura 就用，沒有就用內建的簡化解析
- PDF：用 PyMuPDF（`requirements.txt` 就有，線上也會有）；有裝 docling 時
  當退路處理沒有文字層的掃描檔，兩邊都交不出東西才回報「缺少轉檔工具」

**狀態一定要分開，不可以混成一種失敗。** 這是本專案反覆出過的錯：

- ``NO_OPEN_ACCESS``：查得到這篇，但沒有開放存取全文
- ``FETCH_FAILED``：連線、限流（429）或 HTTP 錯誤，**不代表沒有全文**
- ``CONVERT_FAILED``：檔案拿到了但轉不出文字
- ``NO_CONVERTER``：本機沒裝對應的轉檔工具，**不是文獻的問題**
- ``INTERNAL_ERROR``：我們自己的程式出錯，不可以和限流、連線失敗算在同一桶
- ``TOO_SHORT``：轉出來的內容短到不像全文（擋爬蟲頁、同意書頁），不可以當成拿到全文

拿不到全文時由呼叫端退回查摘要（``reference_lookup``），兩邊都沒有才標「無法查核」。

OpenAlex 額度（2026-11-26 實測免費金鑰）：每日 US$1 ＝ 10,000 credits。
用 DOI 直查 0 credits，用篇名查 10 credits，所以 ``FullTextCache`` 預設開著，
重跑評估時不要重查。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
import hashlib
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from typing import Protocol
from urllib.parse import quote, urljoin, urlsplit
from xml.etree import ElementTree

import requests

from src.abstract_sources import AbstractHTML, abstract_problem, acl_anthology_paper, doi_value
from src.reference_lookup import TITLE_MATCH, normalize_title, title_similarity
from src.reference_metadata import ReferenceMetadata, reference_cache_key, url_identifies_work

OPENALEX_BASE = "https://api.openalex.org"
EUROPE_PMC_BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest"
ARXIV_HTML = "https://arxiv.org/html"
ARXIV_PDF = "https://arxiv.org/pdf"
OPENALEX_FULLTEXT_SELECT = "id,doi,display_name,best_oa_location,locations"
ARXIV_API = "https://export.arxiv.org/api/query"
# 用篇名查 arXiv 時最多看前幾筆。arXiv 的 ti: 是詞組比對，相符的幾乎都在第一筆，
# 多看幾筆是為了副標題寫法不同的情況。
ARXIV_SEARCH_RESULTS = 5

# 單篇全文的大小上限；超過這個值多半是掃描檔或資料附錄，不是論文本文。
# 2026-11-26 調高：原本 25 MB，實測 112 筆被引文獻有 3 筆（2.7%）被它擋掉，
# 三筆都是 arXiv 上的視覺／圖學論文（33.7、34.2、36.4 MB），圖多所以檔案大，不是異常檔。
MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024
DEFAULT_MIN_INTERVAL = 1.0
# arXiv 條款只寫「須遵守速率限制」，沒有公開數字；論壇與二手來源都說每 3 秒 1 次，取保守值
HOST_MIN_INTERVAL = {"arxiv.org": 3.1, "export.arxiv.org": 3.1}
DEFAULT_RETRY_AFTER = 8.0
MAX_TRACE_RECORDS = 500
DEFAULT_CACHE_FOLDER = Path(".cache/fulltext")
# 存進快取的是「結論」，不只是下載的位元組。判斷規則改了就要讓舊檔失效，
# 否則同一筆 ref 會因為有沒有快取而得到不同的來源狀態。
# 5 而不是 3 或 4：兩條分支各自推過版本號（整合分支 4、取全文分支 5），
# 合併時一律取最大值。換轉檔器、改判斷規則都等於換快取語意，版本號沒往上推的話，
# 舊檔會讓新規則無聲失效——同一筆 ref 會因為有沒有快取而得到不同的內容。
CACHE_SCHEMA_VERSION = 11
# 轉出來比這還短就不是全文，是擋爬蟲頁、同意書頁或 JS 版面殼。
# 這種東西長得像成功，但送去比對只會得到「找不到相關段落」，而且來源欄會寫「拿到全文」。
MIN_FULL_TEXT_CHARS = 1000
# 出版社的著陸頁（標題＋摘要＋書目）轉出來大約一兩千字，過得了上面那道門檻，
# 於是來源欄會寫「拿到全文」，判斷端卻只拿到摘要。引用句的主張寫在內文而不在
# 摘要時，這會變成「找不到支持」→ 假的「不支持」。
LANDING_PAGE_MAX_CHARS = 3000
# 頁面已用 citation_pdf_url 指出全文在另一個檔案時，可以放寬長度再判斷是不是書目頁。
RECORD_PAGE_MAX_CHARS = 10_000
# 著陸頁的正面特徵：有「Abstract」這個標題、全篇卻短，而且沒有參考文獻段。
# 不可以反過來用「沒有章節標題就不是全文」，有些轉檔器轉出來的全文只有段落沒有標題。
# 這條只對 HTML 那兩個轉檔器成立。PDF（docling）與手動上傳（passthrough）的短檔案
# 多半是兩頁的 workshop paper、poster 或使用者自己抄的一段，寫成「出版社的著陸頁」
# 是把失敗原因歸錯因；JATS 是全文庫的結構化內容，本來就不會回著陸頁。
_LANDING_PAGE_CONVERTERS = ("trafilatura", "builtin_html")
# 付費牆的試閱頁：標題加正文第一段，後面接訂閱選項。它跟著陸頁不同——
# 著陸頁給的是一份完整的摘要，試閱給的是被切斷的正文開頭，缺的部分正是
# 引用句的主張可能所在的地方。當成證據會得到假的「不支持」，所以不採用，
# 照原路往下試，最後退回查摘要或記「無法查核」。
_PAYWALL_SIGNALS = (
    "access options", "subscribe to this journal", "rent or buy this article",
    "buy this article", "purchase access", "get full journal access",
    "this is a preview of subscription content", "institutional subscriptions",
    "prices may be subject to local taxes", "sign in to read", "log in to view",
    "to read this article", "unlock this article",
)
_ABSTRACT_HEADING_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:#{1,6}[ \t]*)?(?:\d+\.?[ \t]*)?\**[ \t]*"
    r"(?:graphical[ \t]+|structured[ \t]+)?abstract\**[ \t]*[:.]?[ \t]*(?:\n|$)",
    re.IGNORECASE)
# 要求它自己是一行標題。少了行尾這個條件，「References to earlier work are plentiful.」
# 這種句子開頭就算有參考文獻段，整條著陸頁判斷會被無聲關掉。
_REFERENCE_SECTION_RE = re.compile(
    r"(?:^|\n)[ \t]*(?:#{1,6}[ \t]*)?(?:\d+\.?[ \t]*)?\**[ \t]*"
    r"(?:references?(?:[ \t]+list)?|bibliography|works[ \t]+cited|literature[ \t]+cited"
    r"|notes|參考文獻|参考文献)\**[ \t]*[:.]?[ \t]*(?:\n|$)",
    re.IGNORECASE)
# 著陸頁的摘要不一定是標題，大學典藏系統把它放在表格列裡（`| Abstract | Despite …`）。
# 只認標題的話那種頁面整段躲過檢查，被當成全文。
_ABSTRACT_ROW_RE = re.compile(r"(?:^|\n)[ \t]*\|[ \t]*\**[ \t]*abstract\**[ \t]*\|[ \t]*\S",
                              re.IGNORECASE)
# 目錄頁／書目著錄頁：整頁只有後設資料欄位與下載連結，沒有任何論文內容。
# 實測踩到 NeurIPS 的 proceedings.com 頁面，轉出來長這樣：
#   - **DOI:** …   - **Author(s):** …   - **Pages:** 24824-24837
#   - **Format:** PDF Paper Download   ## Members/Attendees   ## Tab 4
# 1,158 字過了全文門檻，又沒有 Abstract 標題，所以舊規則放行，當成全文送去判斷。
# 送進 Jev 的是選單與下載資訊，分數一律掉到 0.10～0.40，看起來像「引用不實」，
# 實際上是我們餵錯東西。
_RECORD_LABEL_RE = re.compile(
    r"(?:^|\n)[ \t]*[-*|][ \t]*\**[ \t]*"
    r"(doi|authors?\(s\)|author\(s\)|authors?|pages?|number of pages|publisher|journal"
    r"|volume|issue|publication date|date/location|document type|conference|series|format"
    r"|isbn|issn|language|organisations?|published at)"
    r"\**[ \t]*[:|]",
    re.IGNORECASE)
# 要幾個**不同**欄位才算著錄頁。設 4 是因為真正的短篇全文也可能帶一兩行後設資料；
# 四個以上同時出現、頁面又短、又沒有參考文獻，才合理判定整頁只有著錄資料。
_MIN_RECORD_LABELS = 4
# 用篇名查 OpenAlex 時，回來的篇名要像到這個程度才算同一篇。與 reference_lookup 同一個門檻，
# 兩條路（摘要、全文）的證據標準必須一致，否則 Jev 和一般 LLM 拿到的東西會不一樣。
# 每頁重複的頁尾，整行就是它才刪。條件跟 reference_metadata 那條同源：
# 期刊名 + 直槓 + 網址、月 日, 年、頁碼 x / y，三個訊號都要在。
_RUNNING_FOOTER_LINE_RE = re.compile(
    r"[A-Z][\w .&'-]{1,40}\s*\|\s*https?://\S+\s+"
    r"[A-Z][a-z]{2,9}\.?\s+\d{1,2},\s*\d{4}\s+\d{1,4}\s*/\s*\d{1,4}")
_PMCID = re.compile(r"\bPMC\d+\b", re.IGNORECASE)


class FullTextStatus(StrEnum):
    """全文取得的結果；失敗原因一定要分開，評估時不能混在一起算。"""

    GOT_FULL_TEXT = "拿到全文"
    NO_OPEN_ACCESS = "沒有開放存取全文"
    FETCH_FAILED = "全文下載失敗"
    CONVERT_FAILED = "全文轉檔失敗"
    NO_CONVERTER = "缺少轉檔工具"
    NO_IDENTIFIER = "書目沒有可查的識別碼或篇名"
    INTERNAL_ERROR = "程式內部錯誤"
    TOO_SHORT = "轉出來的內容不像全文"
    ABSTRACT_PAGE_ONLY = "只取到著陸頁的摘要"
    PENDING = "待查詢"


# 這兩種都是「拿到東西但不是全文」：要留著當退路，也要讓後面的路線繼續試。
_KEEP_AS_FALLBACK = (FullTextStatus.TOO_SHORT, FullTextStatus.ABSTRACT_PAGE_ONLY)


class _Unset:
    """區分「沒給 cache」（用預設快取）和「明寫 cache=None」（不要快取）。"""


_UNSET = _Unset()


@dataclass(frozen=True, slots=True)
class FullTextResult:
    """一筆被引文獻的全文取得結果。

    ``source`` 與 ``converter`` 是給評估用的：第三人要靠它們分辨
    「判斷錯」和「證據根本沒拿到」，不要省略。
    """

    status: FullTextStatus = FullTextStatus.PENDING
    markdown: str = ""
    source: str = ""        # arxiv_html / arxiv_pdf / europe_pmc_xml / oa_pdf / oa_html / manual_upload
    url: str = ""
    converter: str = ""     # jats / trafilatura / builtin_html / pymupdf / docling / passthrough
    note: str = ""
    attempts: tuple[dict, ...] = ()
    cache_hit: bool = False
    resolved_url: str = ""
    # PDF 首頁原文。轉檔會拿掉每頁重複的頁首，而「Published as a conference paper at
    # ICLR 2022」正好印在那裡；只用來核對身分，不送模型。
    first_page: str = ""

    @property
    def ok(self) -> bool:
        return self.status is FullTextStatus.GOT_FULL_TEXT and bool(self.markdown.strip())


@dataclass(frozen=True, slots=True)
class ManualUpload:
    """使用者手動提供的被引文獻檔案（分工：手動上傳備援）。

    只帶檔名與位元組，不碰磁碟：瀏覽器上傳的檔案本來就沒有路徑，寫成暫存檔
    只會多一層會失敗、要清理的東西。``name`` 用來判副檔名，``label`` 是表格
    「摘要來源網址」欄要顯示的字串，留空就用 ``name``。
    """

    name: str
    data: bytes
    label: str = ""

    def fetch_with(self, fetcher: FullTextFetcher) -> FullTextResult:
        return fetcher.fetch_upload(self.name, self.data, label=self.label or self.name)


# --------------------------------------------------------------------------
# 下載層
# --------------------------------------------------------------------------

@dataclass(slots=True)
class Download:
    """一次下載的結果；``status`` 為 None 表示請求從頭到尾沒成功。"""

    status: int | None = None
    content_type: str = ""
    body: bytes = b""
    error: str = ""
    resolved_url: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300 and bool(self.body)

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    @property
    def looks_like_pdf(self) -> bool:
        return self.body[:1024].lstrip()[:5].startswith(b"%PDF")

    @property
    def looks_like_html(self) -> bool:
        head = self.body[:1024].lstrip().lower()
        return head.startswith(b"<!doctype html") or head.startswith(b"<html")

    def json(self) -> dict:
        try:
            data = json.loads(self.text)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}


class Downloader(Protocol):
    def get(self, url: str, params: dict | None = None, *, accept: str = "") -> Download:
        ...


class DownloadSchedule:
    """每個站台的請求時間與 429 冷卻，由所有下載器共用。

    速率限制是**站台**的限制，不是物件的限制。同時查核多筆時每條執行緒各有
    一個 ``RequestsDownloader``（原因見 ``src/parallel_review.py``），間隔若記在
    各自的物件裡，四條執行緒就是四倍請求率——而 arXiv 那 3.1 秒等於完全失效。

    只保護「登記送出時間」這一步，下載本身在鎖外面：限制的是請求**速率**，
    不是同時有幾個連線。整段包起來的話，一個 60 秒的 PDF 會把其他執行緒全部
    擋住，並行就沒意義了。
    """

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.last_call: dict[str, float] = {}
        self.cooldown: dict[str, float] = {}

    def reserve(self, host: str, interval: float) -> float:
        """登記下一次對 ``host`` 的送出時間並回傳它（可能在未來，呼叫端自己等）。"""
        with self.lock:
            slot = max(time.monotonic(), self.last_call.get(host, 0.0) + interval)
            self.last_call[host] = slot
            return slot

    def in_cooldown(self, host: str) -> bool:
        with self.lock:
            return self.cooldown.get(host, 0.0) > time.monotonic()

    def hold(self, host: str, delay: float) -> None:
        with self.lock:
            self.cooldown[host] = max(self.cooldown.get(host, 0.0), time.monotonic() + delay)


# 模組層級，與 ``reference_lookup`` 的 ScholarRequestSchedule 同樣的道理：
# 一個行程裡不管建了幾個下載器，對同一個站台的請求都要排同一條隊。
DOWNLOAD_SCHEDULE = DownloadSchedule()


class RequestsDownloader:
    """照每個主機的速率限制下載；429 之後該主機進入冷卻，不再硬送。"""

    def __init__(self, *, timeout: float = 30.0, retries: int = 2,
                 min_interval: float = DEFAULT_MIN_INTERVAL,
                 max_bytes: int = MAX_DOWNLOAD_BYTES,
                 session: requests.Session | None = None,
                 schedule: DownloadSchedule | None = None) -> None:
        self.timeout = timeout
        self.retries = max(1, retries)
        self.min_interval = min_interval
        self.max_bytes = max_bytes
        self.session = session or requests.Session()
        self.attempts: list[dict] = []
        self.wait_seconds = 0.0
        self.retry_attempts = 0
        self.download_seconds = 0.0
        # 預設用模組層級那一份，所以多條執行緒各建一個下載器仍然共用同一條隊。
        # 測試要互不影響時自己傳一個新的 DownloadSchedule 進來。
        self.schedule = schedule or DOWNLOAD_SCHEDULE

    def get(self, url: str, params: dict | None = None, *, accept: str = "") -> Download:
        started = time.monotonic()
        try:
            return self._get(url, params, accept=accept)
        finally:
            self.download_seconds += time.monotonic() - started

    def _get(self, url: str, params: dict | None, *, accept: str) -> Download:
        host = urlsplit(url).netloc
        if self.schedule.in_cooldown(host):
            self._trace(url, sent=False, reason="cooldown_after_429")
            return Download(error="上一筆收到 HTTP 429，暫緩下載")

        headers = {"Accept": accept} if accept else {}
        interval = HOST_MIN_INTERVAL.get(host, self.min_interval)
        error = ""
        for attempt in range(self.retries):
            if attempt:
                self.retry_attempts += 1
            # 先登記送出時間再等：這樣幾條執行緒同時要下載時，彼此的送出時間
            # 仍然相隔 interval，請求速率不會因為並行而變成好幾倍。
            slot = self.schedule.reserve(host, interval)
            wait = slot - time.monotonic()
            if wait > 0:
                started = time.monotonic()
                time.sleep(wait)
                self.wait_seconds += time.monotonic() - started
            event = self._trace(url, sent=True)
            try:
                response = self.session.get(url, params=params, headers=headers,
                                            timeout=self.timeout, allow_redirects=True, stream=True)
            except requests.RequestException as exc:
                error = f"連線失敗：{type(exc).__name__}"
                event.update(reason=type(exc).__name__)
                continue
            with response:
                event.update(status=response.status_code)
                if response.status_code == 429:
                    delay = max(interval, _retry_after_seconds(response.headers.get("Retry-After", "")))
                    self.schedule.hold(host, delay)
                    event["cooldown_seconds"] = delay
                    if attempt + 1 < self.retries and 0 < delay <= 3:
                        self.wait_seconds += delay
                        time.sleep(delay)
                        if not self.schedule.in_cooldown(host):
                            continue
                    return Download(status=429, error="HTTP 429，資料庫要求暫停下載")
                if response.status_code >= 500:
                    error = f"HTTP {response.status_code}"
                    continue
                if not response.ok:
                    return Download(status=response.status_code, error=f"HTTP {response.status_code}")
                try:
                    body = self._read(response)
                except requests.RequestException as exc:
                    # 大檔讀到一半斷線是常態，不可以讓例外逃到呼叫端
                    error = f"讀取中斷：{type(exc).__name__}"
                    event.update(reason=type(exc).__name__)
                    continue
                if body is None:
                    event["reason"] = "too_large"
                    return Download(status=response.status_code,
                                    error=f"檔案超過 {self.max_bytes // (1024 * 1024)} MB 上限")
                event["bytes"] = len(body)
                response_url = getattr(response, "url", "")
                final = urlsplit(response_url if isinstance(response_url, str) else "")
                resolved = f"{final.scheme}://{final.hostname}{final.path}" if final.hostname else ""
                return Download(status=response.status_code,
                                content_type=str(response.headers.get("Content-Type", "")),
                                body=body, resolved_url=resolved)
        return Download(error=error or "下載失敗")

    def _read(self, response: requests.Response) -> bytes | None:
        chunks: list[bytes] = []
        total = 0
        for chunk in response.iter_content(chunk_size=65536):
            if not chunk:
                continue
            total += len(chunk)
            if total > self.max_bytes:
                return None
            chunks.append(chunk)
        return b"".join(chunks)

    def _trace(self, url: str, **details) -> dict:
        target = urlsplit(url)
        record = {"endpoint": f"{target.scheme}://{target.netloc}{target.path}", **details}
        self.attempts.append(record)
        if len(self.attempts) > MAX_TRACE_RECORDS:  # 整批跑幾百篇時不要無上限長大
            del self.attempts[:-MAX_TRACE_RECORDS]
        return record


def _retry_after_seconds(value: str) -> float:
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER


# --------------------------------------------------------------------------
# 轉檔層
# --------------------------------------------------------------------------

def jats_to_markdown(xml_text: str) -> str:
    """把 JATS XML（Europe PMC fullTextXML）轉成 Markdown。

    只用標準函式庫，不經過版面還原，所以沒有 PDF 轉檔的斷行與雙欄問題。
    圖表內容不輸出，只留圖說，避免表格被攤平成雜訊。
    """

    try:
        root = ElementTree.fromstring(xml_text)
    except ElementTree.ParseError:
        return ""
    for element in root.iter():
        if isinstance(element.tag, str) and "}" in element.tag:
            element.tag = element.tag.rsplit("}", 1)[1]

    lines: list[str] = []
    title = root.find(".//front//article-title")
    if title is not None:
        text = _element_text(title)
        if text:
            lines.append(f"# {text}")

    for abstract in root.findall(".//front//abstract"):
        lines.append("## Abstract")
        _emit_section(abstract, lines, level=3)

    body = root.find(".//body")
    if body is not None:
        _emit_section(body, lines, level=2)

    return "\n\n".join(line for line in lines if line.strip())


def _emit_section(node: ElementTree.Element, lines: list[str], *, level: int) -> None:
    for child in node:
        tag = child.tag
        if tag == "sec":
            heading = child.find("title")
            if heading is not None:
                text = _element_text(heading)
                if text:
                    lines.append(f"{'#' * min(level, 6)} {text}")
            _emit_section(child, lines, level=level + 1)
        elif tag == "p":
            text = _element_text(child)
            if text:
                lines.append(text)
        elif tag in ("list", "boxed-text"):
            _emit_section(child, lines, level=level)
        elif tag == "list-item":
            text = _element_text(child)
            if text:
                lines.append(f"- {text}")
        elif tag in ("fig", "table-wrap"):
            caption = child.find("caption")
            if caption is not None:
                text = _element_text(caption)
                if text:
                    lines.append(f"> {text}")
        elif tag == "title":
            continue


def _element_text(node: ElementTree.Element) -> str:
    return " ".join("".join(node.itertext()).split())


class _TextHTML(HTMLParser):
    """沒有 trafilatura 時的後備：丟掉腳本與版面元素，保留標題與段落。"""

    _DROP = {"script", "style", "nav", "header", "footer", "aside", "form", "noscript"}
    _BLOCK = {"p", "div", "section", "article", "li", "br", "tr", "td", "th", "blockquote"}
    _HEADING = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._depth = 0
        self._heading = 0
        self._list_item = False
        self._parts: list[str] = []
        self._buffer: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._DROP:
            self._depth += 1
        elif tag in self._HEADING:
            self._flush()
            self._heading = self._HEADING[tag]
        elif tag in self._BLOCK:
            self._flush()
            if tag == "li":
                self._list_item = True

    def handle_endtag(self, tag: str) -> None:
        if tag in self._DROP:
            self._depth = max(0, self._depth - 1)
        elif tag in self._HEADING or tag in self._BLOCK:
            self._flush()
            if tag == "li":
                self._list_item = False

    def handle_data(self, data: str) -> None:
        if self._depth == 0 and data.strip():
            self._buffer.append(data)

    def _flush(self) -> None:
        text = " ".join("".join(self._buffer).split())
        self._buffer.clear()
        if not text:
            self._heading = 0
            return
        prefix = f"{'#' * self._heading} " if self._heading else "- " if self._list_item else ""
        self._parts.append(prefix + text)
        self._heading = 0

    @property
    def markdown(self) -> str:
        self._flush()
        return "\n\n".join(self._parts)


def html_to_markdown(html: str) -> tuple[str, str]:
    """回傳 (markdown, 用了哪個轉檔器)。有裝 trafilatura 就優先用。"""

    try:
        import trafilatura  # type: ignore[import-not-found]
    except ImportError:
        pass
    else:
        extracted = trafilatura.extract(html, output_format="markdown", include_tables=True)
        if extracted and extracted.strip():
            return extracted.strip(), "trafilatura"
    parser = _TextHTML()
    parser.feed(html)
    return parser.markdown, "builtin_html"


def _first_page(data: bytes) -> str:
    """The untouched text of page one, for identity checks only."""
    import pymupdf
    from src.document_conversion import _PYMUPDF_LOCK
    try:
        with _PYMUPDF_LOCK, pymupdf.open(stream=data, filetype="pdf") as pdf:
            return pdf[0].get_text() if len(pdf) else ""
    except Exception:  # 核對用的附加資訊，讀不到就當沒有，不可以讓取全文失敗
        return ""


def pdf_to_markdown(data: bytes, *, name: str = "source.pdf") -> tuple[str, str, str]:
    """把 PDF 轉成 Markdown，回傳 (markdown, 轉檔器, 錯誤)。

    **PyMuPDF 優先，docling 只當退路。** 理由是部署環境而不是品質：
    ``docling`` 在 ``requirements-fulltext.txt``（選用相依），Streamlit 部署只裝
    ``requirements.txt``，所以**線上根本沒有 docling**，PDF 這條路等於不存在。
    ``PyMuPDF`` 本來就在 ``requirements.txt`` 裡，換過去這條路才在線上真的能跑。

    2026-11-30 用十篇真實 PDF 實測兩者：PyMuPDF 快 31 倍（10 秒 vs 305 秒），
    字數 6 篇較多、4 篇較少（0.77～0.86 倍），參考文獻段十篇都抓得到。
    唯一明顯較差的是頁尾殘留（PLOS 每篇 11～21 處，docling 是 0），所以下面要清。

    docling 留著當退路，因為沒有文字層的掃描 PDF 只有它處理得了；線上沒裝它時
    這一步自然跳過，不影響。
    """

    markdown, error = _pymupdf_markdown(data, name)
    if markdown:
        return markdown, "pymupdf", ""
    fallback, converter, fallback_error = _docling_markdown(data, name)
    if fallback:
        return fallback, converter, ""
    # 兩邊都沒結果時，兩個原因都要留著。只報一個的話，看輸出的人會以為只試過一條路，
    # 而「PyMuPDF 說檔案壞掉」跟「docling 沒裝」是完全不同的處理方向。
    reasons = [part for part in (error, f"docling：{fallback_error}" if fallback_error else "")
               if part]
    return "", converter or "pymupdf", "；".join(reasons)


def _pymupdf_markdown(data: bytes, name: str) -> tuple[str, str]:
    """用轉檔層（PyMuPDF）轉 PDF。回傳 (markdown, 錯誤)。

    用的是 ``document_conversion.convert_document``，也就是輸入論文那條路同一個函式
    （它的 docstring 本來就寫 "for both the input paper and cited source documents"）。
    共用同一個轉檔器，被引文獻和被查論文的文字處理方式才會一致。
    """

    from src.document_conversion import ConversionError, convert_document

    try:
        document = convert_document(data, name if name.lower().endswith(".pdf") else "source.pdf")
    except ConversionError as error:
        return "", error.args[0] if error.args else "ConversionError"
    except Exception as error:  # 轉檔層的例外型別沒有公開保證，不可以逃到呼叫端
        return "", type(error).__name__
    # Preserve source locations and mark geometrically adjacent text. Retrieval
    # still requires a linguistic continuation before joining the blocks.
    markdown = document.markdown or ""
    markers = {}
    previous = None
    for block in getattr(document, "blocks", ()):
        if not block.page:
            previous = None
            continue
        marker = f"<!-- {block.block_id} page:{block.page}"
        box = getattr(block, "bbox", None)
        before = getattr(previous, "bbox", None)
        if box and before:
            aligned = abs(box[0] - before[0]) <= 18
            same_column = min(box[2], before[2]) - max(box[0], before[0]) >= 40
            continuous = (aligned and same_column and block.page == previous.page
                          and -2 <= box[1] - before[3] <= 14)
            # Across a page break, permit only a hyphenated continuation in
            # the same horizontal alignment, never a column or heading jump.
            if block.page == previous.page + 1:
                continuous = (aligned and same_column and box[1] < before[1]
                              and previous.markdown.rstrip().endswith("-"))
            marker += f" flow:{int(continuous)}"
        markers[block.block_id] = marker + " -->"
        previous = block
    if markers:
        markdown = re.sub(
            r"<!-- (block_\d+) -->",
            lambda match: markers.get(match[1], match[0]),
            markdown,
        )
    return _strip_running_footers(markdown), ""


def _strip_running_footers(markdown: str) -> str:
    """拿掉每頁重複的頁尾。

    PyMuPDF 保留版面上的所有文字，所以 PLOS 那種「期刊名 | DOI | 日期 | 頁碼」的頁尾
    會在全文裡出現一、二十次（docling 會自己丟掉）。它不是論文內容，留著只會讓
    證據檢索多出重複雜訊，也正是「無關內容被送去判斷」那類問題。

    只刪整行就是頁尾的行，不在句子中間動手，所以漏刪的風險遠大於誤刪。
    """

    kept = [line for line in markdown.splitlines()
            if not _RUNNING_FOOTER_LINE_RE.fullmatch(line.strip())]
    return "\n".join(kept).strip()


def _pymupdf_lock():
    """轉檔層那把序列化 PDF 的鎖。延後 import，避免模組載入順序打架。"""
    from src.document_conversion import _PYMUPDF_LOCK

    return _PYMUPDF_LOCK


def _docling_markdown(data: bytes, name: str) -> tuple[str, str, str]:
    """退路：docling。沒裝回 ("", "", "")，自己炸掉回 ("", "docling", 錯誤型別)。"""

    try:
        from docling.document_converter import DocumentConverter  # type: ignore[import-not-found]
    except ImportError:
        return "", "", ""
    import tempfile

    try:
        # docling 沒有公開保證可以多執行緒同時用，而且它是重 CPU 的工作，並行
        # 也換不到什麼。跟 PyMuPDF 共用同一把鎖，PDF 轉檔整條路都是序列的。
        with _pymupdf_lock(), tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / name
            path.write_bytes(data)
            document = DocumentConverter().convert(str(path)).document
            return (document.export_to_markdown() or "").strip(), "docling", ""
    except Exception as exc:  # docling 的例外型別沒有公開保證，只能全攔
        return "", "docling", type(exc).__name__


# --------------------------------------------------------------------------
# 快取
# --------------------------------------------------------------------------

class FullTextCache:
    """把轉好的 Markdown 存成檔案，重跑評估時不要重新下載也不要重查 OpenAlex。"""

    def __init__(self, folder: Path | str | None = None) -> None:
        self.folder = Path(folder if folder is not None else DEFAULT_CACHE_FOLDER)

    def _path(self, key: str) -> Path:
        return self.folder / f"{hashlib.sha1(key.encode('utf-8')).hexdigest()}.json"

    def get(self, key: str) -> FullTextResult | None:
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(record, dict) or "status" not in record:
            return None
        # 判斷規則改過之後，舊檔存的結論可能已經不成立（例如著陸頁當初被存成
        # 「拿到全文」）。版本不符就當作沒有快取，重新取一次。
        if record.get("schema") != CACHE_SCHEMA_VERSION:
            return None
        try:
            status = FullTextStatus(record["status"])
        except ValueError:
            return None
        return FullTextResult(
            status=status,
            markdown=str(record.get("markdown", "")),
            source=str(record.get("source", "")),
            url=str(record.get("url", "")),
            converter=str(record.get("converter", "")),
            note=str(record.get("note", "")),
            cache_hit=True,
            resolved_url=str(record.get("resolved_url", "")),
            first_page=str(record.get("first_page", "")),
        )

    def put(self, key: str, result: FullTextResult) -> None:
        # 只快取成功的結果：失敗多半是限流或暫時性錯誤，存下來會讓下次永遠失敗
        if not result.ok:
            return
        # 先寫暫存檔再 os.replace：同時處理多筆配對時，兩篇相同的被引文獻可能
        # 算出同一把 key 而同時寫入。直接 write_text 會留下寫一半的 JSON，
        # 之後每次讀都失敗（get 解析不了就當沒快取），等於這把 key 永久失效。
        temp = None
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.folder,
                                             delete=False) as handle:
                temp = Path(handle.name)
                json.dump({
                    "key": key,
                    "schema": CACHE_SCHEMA_VERSION,
                    "status": result.status.value,
                    "markdown": result.markdown,
                    "source": result.source,
                    "url": result.url,
                    "converter": result.converter,
                    "note": result.note,
                    "resolved_url": result.resolved_url,
                    "first_page": result.first_page,
                }, handle, ensure_ascii=False)
            os.replace(temp, self._path(key))
            temp = None
        except OSError:
            return
        finally:
            if temp is not None:
                try:
                    temp.unlink(missing_ok=True)
                except OSError:
                    pass


# --------------------------------------------------------------------------
# 取全文
# --------------------------------------------------------------------------

@dataclass(slots=True)
class _Run:
    """一次取全文的過程；沿路把做了什麼記下來，失敗時要看得出原因。"""

    notes: list[str] = field(default_factory=list)
    had_error: bool = False
    publisher_pdfs: dict[str, str] = field(default_factory=dict)
    expected: ReferenceMetadata | None = None
    # 拿到了檔案但轉不出文字（缺工具或轉檔失敗）。這不是「沒有開放存取全文」，
    # 收尾時要優先用它當結論，否則本機沒裝 docling 會被誤報成文獻沒有全文。
    fallback: FullTextResult | None = None

    def note(self, text: str) -> None:
        self.notes.append(text)

    def keep(self, result: FullTextResult) -> None:
        if self.fallback is None or (result.status is FullTextStatus.ABSTRACT_PAGE_ONLY
                                    and self.fallback.status is not FullTextStatus.ABSTRACT_PAGE_ONLY):
            self.fallback = result

    @property
    def text(self) -> str:
        return "；".join(self.notes)


class _ReportLinks(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()

    def handle_starttag(self, tag, attrs):
        if tag == "a" and (href := dict(attrs).get("href")):
            self.links.add(href)


class FullTextFetcher:
    """依識別碼分流取得開放存取全文，轉成 Markdown。

    用法::

        fetcher = FullTextFetcher(openalex_key=st.secrets.get("OPENALEX_API_KEY"))
        result = fetcher.fetch(extract_reference_metadata(pair.ref_raw))
        if not result.ok:
            ...  # 退回 reference_lookup 查摘要
    """

    def __init__(self, openalex_key: str | None = None, *,
                 downloader: Downloader | None = None,
                 cache: FullTextCache | None | _Unset = _UNSET) -> None:
        self.openalex_key = openalex_key or None
        self.downloader = downloader or RequestsDownloader()
        # 預設就開快取：同一份全文要給方法 A 和方法 B 共用，重跑評估也不該重新下載，
        # 而且 OpenAlex 的篇名查每次 10 credits，每天只有 1,000 次。
        # 真的不要快取（例如單元測試）就明寫 cache=None。
        self.cache: FullTextCache | None = FullTextCache() if cache is _UNSET else cache
        self.conversion_seconds = 0.0

    # ---- 對外 ----
    def fetch(self, meta: ReferenceMetadata) -> FullTextResult:
        key = reference_cache_key(meta)
        if not key:
            # 失敗原因要分開寫。書目**有**網址、只是那個網址指不到特定一篇（被 PDF
            # 切斷的 https://doi.org/10），跟書目根本沒有識別碼是兩回事；
            # 混成同一句的話，之後看輸出的人會以為是解析沒抽到東西。
            why = ("書目沒有 DOI、arXiv ID，也沒有篇名，無法定位全文"
                   if not meta.url else
                   f"書目只有一個指不到特定一篇的網址（{' '.join(meta.url.split())}），無法定位全文")
            return FullTextResult(status=FullTextStatus.NO_IDENTIFIER, note=why)
        if self.cache is not None:
            cached = self.cache.get(key)
            if cached is not None:
                return cached

        trace = getattr(self.downloader, "attempts", None)
        start = len(trace) if isinstance(trace, list) else 0
        run = _Run(expected=meta)
        result = self._route(meta, run)
        result = _with_note(result, run)
        if isinstance(trace, list):
            result = _replace_attempts(result, tuple(trace[start:]))
        if self.cache is not None:
            self.cache.put(key, result)
        return result

    def fetch_file(self, path: Path | str) -> FullTextResult:
        """手動上傳的被引文獻走同一條轉檔路（分工：手動上傳備援）。

        檔案已經在磁碟上時用這個。瀏覽器上傳的檔案只有位元組、沒有路徑，
        用 :meth:`fetch_upload`，兩者走的是同一段轉檔程式。
        """

        path = Path(path)
        try:
            data = path.read_bytes()
        except OSError as exc:
            return FullTextResult(status=FullTextStatus.FETCH_FAILED,
                                  source="manual_upload", url=str(path),
                                  note=f"讀不到檔案：{type(exc).__name__}")
        return self.fetch_upload(path.name, data, label=str(path))

    def fetch_upload(self, name: str, data: bytes, *, label: str = "",
                     min_chars: int = MIN_FULL_TEXT_CHARS) -> FullTextResult:
        """同 :meth:`fetch_file`，但直接吃位元組，給瀏覽器上傳用。

        ``name`` 只用來看副檔名，``label`` 是要寫進 ``url`` 欄的識別字串
        （留空就用 ``name``）。表格看到的 ``source`` 一律是 ``manual_upload``。

        **長度門檻手動上傳也要套**（2026-11-28 改，原本是 ``min_chars=0``）。
        使用者很容易把出版社的付費牆頁面存成 HTML 上傳，那種頁面轉出來只有幾十字
        的「請購買後閱讀」。放行的話證據欄會寫「拿到全文」，判斷端拿到的是垃圾，
        於是給出一個有自信的「不支持」——那是假的，而且會永久壓掉自動那條路本來
        抓得到的真全文。自動路徑一直有這道門檻，手動路徑沒有道理豁免。
        擋下來時回 ``TOO_SHORT``，取證層會照常往自動那條路走，原因留在 note 裡。
        真的要放行短檔案（例如使用者自己抄下來的一段）就明寫 ``min_chars=0``。
        """

        label = label or name
        suffix = Path(name).suffix.casefold()
        text_like = (".md", ".markdown", ".txt", ".xml", ".nxml", ".jats", ".html", ".htm")
        if suffix == ".docx":
            from src.document_conversion import ConversionError, convert_document
            try:
                document = convert_document(data, name)
            except (ConversionError, ValueError, OSError):
                return FullTextResult(status=FullTextStatus.CONVERT_FAILED,
                                      source="manual_upload", url=label, note="無法讀取 .docx，請確認文件完整且未加密")
            return _converted(document.markdown, "manual_upload", label, "docx",
                              "手動上傳 DOCX", min_chars=min_chars)
        if suffix in text_like:
            text, problem = _decode_upload(data)
            if problem:
                return FullTextResult(status=FullTextStatus.CONVERT_FAILED,
                                      source="manual_upload", url=label, note=problem)
        if suffix in (".md", ".markdown", ".txt"):
            return _converted(text.strip(), "manual_upload", label, "passthrough",
                              "手動上傳，原檔已是純文字", min_chars=min_chars)
        if suffix in (".xml", ".nxml", ".jats"):
            return _converted(jats_to_markdown(text), "manual_upload", label, "jats",
                              "手動上傳 JATS XML", min_chars=min_chars)
        if suffix in (".html", ".htm"):
            markdown, converter = html_to_markdown(text)
            return _converted(markdown, "manual_upload", label, converter, "手動上傳 HTML",
                              min_chars=min_chars)
        if suffix == ".pdf":
            run = _Run()
            return _with_note(self._from_pdf(data, "manual_upload", label, run), run)
        return FullTextResult(status=FullTextStatus.CONVERT_FAILED,
                              source="manual_upload", url=label,
                              note=f"不支援的副檔名「{suffix or '（無）'}」")

    # ---- 分流 ----
    def organization_report(self, meta: ReferenceMetadata) -> FullTextResult | None:
        """Prefer the cited organization's own linked report over an inferred preprint."""
        if (meta.doi or meta.arxiv_id or not meta.publication_year or not meta.title
                or not re.fullmatch(r"[A-Za-z0-9-]{3,}", meta.first_author or "")):
            return None
        author = meta.first_author.casefold()
        page = urlsplit(meta.url)
        domain = (page.hostname or "").removeprefix("www.")
        if (page.scheme != "https" or page.query or page.fragment or page.netloc != page.hostname
                or not re.fullmatch(re.escape(author) + r"\.(com|org|net|edu)", domain)
                or not url_identifies_work(meta.url)):
            return None
        start = len(getattr(self.downloader, "attempts", ()))
        landing = self.downloader.get(meta.url)
        if not landing.ok or not landing.looks_like_html:
            return None
        final = urlsplit(landing.resolved_url)
        if (final.scheme != "https" or final.hostname != page.hostname
                or final.path.rstrip("/") != page.path.rstrip("/")):
            return None
        slug = re.sub(r"[^a-z0-9]+", "-", meta.title.casefold()).strip("-")
        if not slug or final.path.rstrip("/").split("/")[-1].casefold() != slug:
            return None
        parser = _ReportLinks()
        parser.feed(landing.text)
        parser.close()
        candidates = set()
        for href in parser.links:
            if not href.casefold().endswith(".pdf"):
                continue
            link = urljoin(meta.url, href)
            target = urlsplit(link)
            if (target.scheme == "https" and target.netloc in {domain, "www." + domain, "cdn." + domain}
                    and target.path.split("/")[-1].casefold() == slug + ".pdf"):
                candidates.add(link)
        if len(candidates) != 1:
            return None
        url = candidates.pop()
        pdf = self.downloader.get(url, accept="application/pdf")
        if not pdf.ok or not pdf.looks_like_pdf or pdf.resolved_url != url:
            return None
        result = self._from_pdf(pdf.body, "organization_pdf", url, _Run())
        lines = [line.strip() for line in result.markdown.splitlines()
                 if line.strip() and not line.lstrip().startswith("<!--")]
        if (not result.ok or len(lines) < 3 or lines[0].casefold() != meta.title.casefold()
                or lines[1].strip("*∗ ").casefold() != author
                or re.findall(r"\b\d{4}\b", lines[2]) != [str(meta.publication_year)]):
            return None
        return replace(result, resolved_url=url, note="書目機構官網直接連結，已核對報告篇名、機構及年份",
                       attempts=tuple(getattr(self.downloader, "attempts", ())[start:]))

    def _route(self, meta: ReferenceMetadata, run: _Run) -> FullTextResult:
        if meta.arxiv_id:
            result = self._from_arxiv(meta.arxiv_id, run)
            if result.ok:
                return result
            run.note("arXiv 沒拿到全文，改用 OpenAlex 找其他開放存取位置")

        locations = self._openalex_locations(meta, run)
        if meta.doi and not meta.arxiv_id and not meta.doi.startswith("10.48550/"):
            eligible = [loc for loc in locations if loc.get("version") not in
                        {"submittedVersion", "acceptedVersion"}]
            if len(eligible) != len(locations):
                run.note("略過未確認等同出版版的投稿稿或接受稿")
            locations = eligible
        pmcid = _first_pmcid(locations)
        if pmcid:
            result = self._from_europe_pmc(pmcid, run)
            if result.ok:
                return result

        # HTML 先於 PDF（分工：優先使用 HTML、XML）。HTML 不經過版面還原，比從 PDF 轉準確：
        # 實測 Nature 那篇的 landing page 轉出 33,967 字乾淨內容，PDF 那條則要靠 docling。
        # 取捨：這樣可能用到次佳位置的 HTML 而不是最佳位置的 PDF，但格式的差距比位置大。
        # landing page 是只有書目的空殼時，TOO_SHORT 門檻會擋下來，再往下試 PDF。
        for location in locations:
            landing = _clean_url(location.get("landing_page_url"))
            if landing and str(location.get("version") or "") != "submittedVersion":
                result = self._from_html_url(landing, run)
                if result.ok:
                    return result
        pdf_urls = dict.fromkeys(filter(None, (_clean_url(location.get("pdf_url")) for location in locations)))
        pdf_urls.update(dict.fromkeys(run.publisher_pdfs.values()))
        for pdf_url in pdf_urls:
            result = self._from_pdf_url(pdf_url, run)
            if result.ok:
                return result

        # 最後一條路：用篇名查 arXiv 的預印本。
        # 實測動機（2026-11-26，112 筆被引文獻）：7 筆被 OpenAlex 判為「沒有開放存取位置」，
        # 幾乎都是 IEEE／ACM 的會議論文（ICRA、ICCV、IEEE Micro）。會議版 DOI 沒有 OA 位置，
        # 但同一篇的 arXiv 預印本通常存在，只是掛在另一筆 OpenAlex 紀錄上。
        # 放在最後而不是前面：它多花一次 arXiv 查詢（每 3 秒 1 次），前面任何一條路成功就不必跑。
        # 四個條件都成立才跑，否則是把額度花在必然查不到的地方：
        #   1. 有篇名可查
        #   2. 書目本身沒有 arXiv ID——有的話那條路剛才就試過同一篇了
        #   3. OpenAlex 給的位置裡沒有 arxiv.org——有的話上面兩個迴圈已經要過同一組網址
        #   4. 過程中沒有出過錯。OpenAlex 被限流時，我們連「它認不認得這個篇名」都不知道，
        #      這時查到的東西不可信；而且會把一次限流放大成每一筆 ref 都多打一次 arXiv，
        #      反而更容易觸發 arXiv 自己的 429（冷卻是 per-host，會波及後面的 ref）
        if (meta.title and not meta.arxiv_id and not run.had_error
                and not _has_arxiv_location(locations)):
            result = self._from_arxiv_title_search(meta, run)
            if result is not None and result.ok:
                return result

        # 書目自己寫的網址放在所有權威來源之後（見 _from_bibliography_url）
        tried = {_clean_url(location.get(field))
                 for location in locations for field in ("landing_page_url", "pdf_url")}
        from_bibliography = self._from_bibliography_url(meta, run, tried)
        if from_bibliography is not None and from_bibliography.ok:
            return from_bibliography

        # 收尾優先序：拿到檔案卻轉不出來 > 過程中出過錯 > 真的沒有 OA 全文。
        # 前兩種都不是「這篇沒有開放存取全文」，不可以當成實質結論。
        if run.fallback is not None:
            return run.fallback
        if run.had_error:
            return FullTextResult(
                status=FullTextStatus.FETCH_FAILED,
                note="過程中有下載或查詢失敗，沒有查成功，不代表這篇沒有開放存取全文")
        return FullTextResult(
            status=FullTextStatus.NO_OPEN_ACCESS,
            note="沒有可用的開放存取位置" if not locations else "開放存取位置都試過了，沒有一個拿得到全文")

    # ---- 各條路 ----
    def _from_arxiv(self, arxiv_id: str, run: _Run) -> FullTextResult:
        clean = quote(arxiv_id.strip(), safe="./")
        url = f"{ARXIV_HTML}/{clean}"
        download = self.downloader.get(url, accept="text/html")
        if download.ok:
            result = self._convert_html(download, url, run, source="arxiv_html")
            if result.ok and re.search(r"v\d+$", arxiv_id, re.I):
                # Never count an unversioned redirect or another edition as this version.
                header = re.search(r"(?im)^arXiv:([^\s]+)\s+\[", result.markdown[:1500])
                if (download.resolved_url != url
                        or (header and header[1].casefold() != arxiv_id.casefold())):
                    run.note("arXiv HTML 的最終網址或正文版次不符，改試指定版本 PDF")
                else:
                    run.note("用 arXiv 官方 HTML 版取得全文")
                    return result
            elif result.ok:
                run.note("用 arXiv 官方 HTML 版取得全文")
                return result
        elif _is_absence(download):
            run.note("這篇沒有 arXiv HTML 版")
        else:
            run.had_error = True
            run.note(f"arXiv HTML 下載失敗（{_reason(download)}）")

        result = self._from_pdf_url(f"{ARXIV_PDF}/{clean}", run, source="arxiv_pdf")
        if result.ok:
            run.note("改用 arXiv PDF 取得全文")
        return result

    def _from_arxiv_title_search(self, meta: ReferenceMetadata, run: _Run) -> FullTextResult | None:
        """用篇名查 arXiv 的預印本，查不到回 ``None``（代表這條路沒結論，不是失敗）。

        篇名不夠像就不採用。arXiv 的 ``ti:`` 名目上是詞組比對，但實測畸形輸入（例如書目裡
        有未閉合的引號）會讓它退化成模糊搜尋，回五筆毫不相關的論文；**拿錯論文的全文去比對
        會被判成「引用與來源不符」，那是假的不支持**，所以篇名這一關不能省。

        門檻跟著書目有沒有識別碼走，與 ``reference_lookup`` 查摘要那條路一致：沒有 DOI、
        arXiv ID 時要求完全相符。兩條路標準不同的話，同一筆 ref 的全文與摘要會來自不同論文。
        """

        query = meta.title.replace('"', " ").strip()
        if not query:
            return None
        download = self.downloader.get(
            ARXIV_API,
            {"search_query": f'ti:"{query}"', "start": 0, "max_results": ARXIV_SEARCH_RESULTS},
            accept="application/atom+xml")
        if not download.ok:
            # 這是查詢端點，不是某一篇的網址，所以不套 _is_absence：這裡的 404 代表端點或
            # 參數有問題，不代表這篇沒有預印本。端點壞掉是全批一致的，若記成「沒有開放存取
            # 全文」會讓整批 ref 都被誤判。
            run.had_error = True
            run.note(f"arXiv 用篇名查預印本失敗（{_reason(download)}）")
            return None
        threshold = TITLE_MATCH if meta.has_identifier else 1.0
        arxiv_id, problem = _best_arxiv_match(download.text, meta.title, threshold)
        if problem:
            # 讀不出來不是「查無」。arXiv 過載時會回 HTTP 200 的 HTML 頁，
            # 當成查無的話收尾會寫成「這篇沒有開放存取全文」，那是假結論。
            run.had_error = True
            run.note(f"arXiv 的查詢回應讀不出來（{problem}）")
            return None
        if not arxiv_id:
            run.note("arXiv 用篇名查不到篇名相符的預印本")
            return None
        run.note(f"OpenAlex 沒有可用位置，改用 arXiv 篇名查到預印本 {arxiv_id}")
        return self._from_arxiv(arxiv_id, run)

    def _from_europe_pmc(self, pmcid: str, run: _Run) -> FullTextResult:
        url = f"{EUROPE_PMC_BASE}/{pmcid}/fullTextXML"
        download = self.downloader.get(url, accept="application/xml")
        if not download.ok:
            if _is_absence(download):
                run.note("Europe PMC 沒有這篇的開放存取全文 XML")
                return FullTextResult(status=FullTextStatus.NO_OPEN_ACCESS,
                                      source="europe_pmc_xml", url=url)
            run.had_error = True
            run.note(f"Europe PMC 全文下載失敗（{_reason(download)}）")
            return FullTextResult(status=FullTextStatus.FETCH_FAILED,
                                  source="europe_pmc_xml", url=url)
        started = time.monotonic()
        markdown = jats_to_markdown(download.text)
        self.conversion_seconds += time.monotonic() - started
        if not markdown.strip():
            run.note("Europe PMC 的 JATS XML 解析不出內文")
            result = FullTextResult(status=FullTextStatus.CONVERT_FAILED,
                                    source="europe_pmc_xml", url=url, converter="jats")
            run.keep(result)
            return result
        result = _converted(markdown, "europe_pmc_xml", url, "jats", "")
        if result.status in _KEEP_AS_FALLBACK:
            run.note(f"Europe PMC 的 XML {result.note}")
            run.keep(result)
            return result
        run.note("用 Europe PMC 的 JATS XML 取得全文")
        return replace(result, resolved_url=download.resolved_url)

    def _from_pdf_url(self, url: str, run: _Run, *, source: str = "oa_pdf") -> FullTextResult:
        download = self.downloader.get(url, accept="application/pdf")
        if not download.ok:
            # 只有明確的 404／410 才算「沒有這個檔」；403（擋爬蟲）、429、連線中斷
            # 都是沒查成功，必須記成錯誤，否則最後會被寫成「沒有開放存取全文」
            run.had_error |= not _is_absence(download)
            run.note(f"PDF 下載失敗（{_reason(download)}）")
            return FullTextResult(status=FullTextStatus.FETCH_FAILED, source=source, url=url)
        if download.looks_like_html and not download.looks_like_pdf:
            run.note("標示為 PDF 的連結實際回傳 HTML，改用 HTML 解析")
            return self._convert_html(download, url, run, source="oa_html")
        return replace(self._from_pdf(download.body, source, url, run), resolved_url=download.resolved_url)

    def _from_pdf(self, data: bytes, source: str, url: str, run: _Run) -> FullTextResult:
        started = time.monotonic()
        markdown, converter, error = pdf_to_markdown(data)
        self.conversion_seconds += time.monotonic() - started
        if not converter:
            run.note("本機沒有安裝 docling，PDF 轉不了（不是文獻的問題）")
            result = FullTextResult(status=FullTextStatus.NO_CONVERTER, source=source, url=url)
            run.keep(result)
            return result
        if error:
            run.note(f"docling 轉檔失敗（{error}）")
            result = FullTextResult(status=FullTextStatus.CONVERT_FAILED, source=source, url=url,
                                    converter=converter)
            run.keep(result)
            return result
        if not markdown.strip():
            run.note("docling 轉出來是空的，可能是掃描檔")
            result = FullTextResult(status=FullTextStatus.CONVERT_FAILED, source=source, url=url,
                                    converter=converter)
            run.keep(result)
            return result
        result = _converted(markdown, source, url, converter, "")
        if result.status in _KEEP_AS_FALLBACK:
            run.note(f"{url}：{result.note}")
            run.keep(result)
        return replace(result, first_page=_first_page(data)) if result.ok else result

    def _from_html_url(self, url: str, run: _Run, *, source: str = "oa_html",
                       pdf_source: str = "oa_pdf", label: str = "出版社頁面") -> FullTextResult:
        download = self.downloader.get(url, accept="text/html")
        if not download.ok:
            run.had_error |= not _is_absence(download)
            run.note(f"{label}下載失敗（{_reason(download)}）")
            return FullTextResult(status=FullTextStatus.FETCH_FAILED, source=source, url=url)
        if download.looks_like_pdf:
            run.note(f"{label}直接回傳 PDF")
            return replace(self._from_pdf(download.body, pdf_source, url, run), resolved_url=download.resolved_url)
        result = self._convert_html(download, url, run, source=source)
        if result.ok:
            run.note(f"用{label}的 HTML 取得全文")
        return result

    def _from_bibliography_url(self, meta: ReferenceMetadata, run: _Run,
                               tried: set[str]) -> FullTextResult | None:
        """最後一條路：書目自己寫的網址。回 ``None`` 表示這條路不適用或不採用。

        編號制書目常引用沒有 DOI 的東西（產品網站、廠商部落格、release note），
        OpenAlex 與 Crossref 都查不到它們，網址是唯一取得內容的路。

        排在所有權威來源之後，因為網址是作者手打的：可能寫錯、失效，或重導到首頁。
        所以有篇名時一定要核對，不符就不採用——拿到別篇的內容卻標成「拿到全文」，
        下游會變成假的「引用與來源不符」，那是最難查的一種錯。
        """

        url = _clean_url(meta.url)
        if not url:
            return None
        if not url_identifies_work(url):
            # 被 PDF 切斷的殘段（https://doi.org/10）或單純的首頁。抓下來一定不是
            # 這一篇：DOI 解析器會回錯誤頁，首頁會回站台首頁。而這條路在沒有篇名時
            # 不做核對就採用，所以放行等於直接產生假證據。
            run.note(f"書目寫的網址指不到特定一篇（{url}），不拿它當全文來源")
            return None
        if url in tried:
            # OpenAlex 給的位置裡已經有同一個網址，剛才的迴圈試過了
            run.note("書目寫的網址與剛才試過的開放存取位置相同，不重複下載")
            return None

        result = self._from_html_url(url, run, source="bib_url_html",
                                     pdf_source="bib_url_pdf", label="書目寫的網址")
        if not result.ok and (pdf_url := run.publisher_pdfs.get(url)) and pdf_url not in tried:
            result = self._from_pdf_url(pdf_url, run, source="bib_url_pdf")
        if not result.ok:
            return result
        if not meta.title:
            # 部落格、產品頁、release note 沒有可核對的篇名。證據仍然可用，
            # 但強度跟核對過的不一樣，要讓看輸出的人知道
            run.note("用書目寫的網址取得內容；書目沒有篇名，未經篇名核對")
            return result
        if _page_title_matches(result.markdown, meta.title):
            run.note("用書目寫的網址取得全文，篇名核對通過")
            return result
        run.note(f"{url} 的內容與書目篇名不符，不採用（可能是網址寫錯或重導到首頁）")
        return None

    def _convert_html(self, download: Download, url: str, run: _Run, *, source: str) -> FullTextResult:
        started = time.monotonic()
        markdown, converter = html_to_markdown(download.text)
        self.conversion_seconds += time.monotonic() - started
        # Publisher record pages can exceed the length threshold because the
        # same abstract is repeated in BibTeX/MODS/correction forms. Use the
        # existing explicit publisher abstract parser, never that repeated UI.
        record = AbstractHTML(download.text)
        metadata = {name.casefold(): value for name, value in record.metadata.items()}
        expected = run.expected
        if expected and (
                (expected.doi and metadata.get("citation_doi")
                 and doi_value(metadata["citation_doi"]) != doi_value(expected.doi))
                or (expected.title and metadata.get("citation_title")
                    and title_similarity(expected.title, metadata["citation_title"]) < TITLE_MATCH)):
            run.note("網頁標示的 DOI 或篇名不符，未採用網頁內容或附檔")
            return FullTextResult(FullTextStatus.TOO_SHORT, source=source, url=url, note=run.notes[-1])
        abstract = record.publisher_abstract or metadata.get("citation_abstract", "") or metadata.get("abstract", "")
        # A publisher's abstract can also appear on genuine full-text HTML.
        # Require an actual prose paragraph under a body section in that case.
        has_body = bool(re.search(
            r"(?im)^#{1,6}\s+(?:\d+(?:\.\d+)*[.)]?\s+)?"
            r"(?:introduction|background|(?:materials and )?methods?|results?|discussion|"
            r"conclusions?|evaluation|implementation)\s*[:.]?\s*\n"
            r"(?:\s*\n)*[^#\n-][^\n]{50,}[.!?]", markdown))
        repository_record = any(re.fullmatch(r"/items/[0-9a-f-]{36}/?", urlsplit(locator).path, re.I)
                                for locator in (url, download.resolved_url) if locator)
        # Follow explicit PDF metadata even when the landing page has no abstract.
        link = metadata.get("citation_pdf_url")
        if not link and len(record.pdf_links) == 1:
            link = next(iter(record.pdf_links))
        if link and not has_body:
            target = _clean_url(urljoin(download.resolved_url or url, link))
            if target and target not in (url, download.resolved_url):
                run.publisher_pdfs[url] = target
        if blocked_page(markdown):
            result = FullTextResult(FullTextStatus.TOO_SHORT, source=source, url=url,
                                    note="防機器人驗證、登入或下載失敗頁" +
                                    ("；短到不像全文" if len(markdown) < MIN_FULL_TEXT_CHARS else ""))
            run.note(result.note)
            run.keep(result)
            return result
        # A table of contents can list every section even when none is present.
        # Only an explicit Abstract heading with a bounded end is usable here.
        section = re.search(
            r"(?ims)^#{1,6}[ \t]+abstract[ \t]*\n(.+?)"
            r"(?=^#{1,6}[ \t]+(?:key\s*words|cite this article|article information|metrics|related articles)\b)",
            markdown)
        if not abstract and not has_body and section and not re.search(r"(?m)^#+ ", section[1]):
            abstract = section[1].strip()
        if repository_record and not abstract:
            metadata = {key.casefold(): value for key, value in record.metadata.items()}
            abstract = metadata.get("dc.description.abstract", "") or metadata.get("dcterms.abstract", "")
        if abstract and not abstract_problem(abstract) and (repository_record or not has_body):
            result = FullTextResult(
                FullTextStatus.ABSTRACT_PAGE_ONLY, "## Abstract\n\n" + abstract.strip(), source, url, converter,
                "官方書目頁明確摘要欄位；書目匯出、選單及重複摘要不算全文",
                resolved_url=download.resolved_url,
            )
            run.note(result.note)
            run.keep(result)
            return result
        download_list = re.search(r"(?im)^\d+ files?\s*\||^#* *downloads?\s*$", markdown)
        catalogue = re.search(
            r"(?im)^#* *(?:citation|export citation|bibliographic information|metrics|related articles|"
            r"sign in for access|purchase this article|citation formats|database record)\s*$", markdown)
        prose = re.search(r"(?m)^[^#\n-][^\n]{300,}[.!?]\s*$", markdown)
        toc = re.search(r"(?im)^#+\s+table of contents?\s*$", markdown)
        repository_index = re.search(
            r"(?i)\b(?:institutional repository|repositorio institucional|record details|"
            r"bibliographic record|record metadata|exportar cita|file[s]? in this item)\b", markdown[:2000])
        # PMLR 這類書目頁把摘要重複放進 BibTeX、EndNote，過得了長度門檻也有長段落。
        # 頁面自己指向 PDF、篇幅短、沒有章節也沒有參考文獻段，就是書目頁，該去拿 PDF。
        record_page = (url in run.publisher_pdfs and len(markdown) < RECORD_PAGE_MAX_CHARS
                       and not _REFERENCE_SECTION_RE.search(markdown))
        if repository_record or (not has_body and (
                record_page or repository_index or download_list or toc or ((url in run.publisher_pdfs or catalogue) and not prose))):
            # An item UUID identifies a repository catalogue record, not the
            # attached full-text bitstream. Without an explicit abstract field,
            # continue to PDF/abstract lookup rather than assert full text.
            result = FullTextResult(
                FullTextStatus.TOO_SHORT, source=source, url=url, converter=converter,
                note="典藏書目紀錄頁；未辨識明確摘要欄位，不能當作全文",
                resolved_url=download.resolved_url,
            )
            run.note(result.note)
            run.keep(result)
            return result
        if not markdown.strip():
            run.note(f"{url} 解析不出內文")
            result = FullTextResult(status=FullTextStatus.CONVERT_FAILED, source=source,
                                    url=url, converter=converter)
            run.keep(result)
            return result
        result = _converted(markdown, source, url, converter, "")
        if result.status in _KEEP_AS_FALLBACK:
            run.note(f"{url}：{result.note}")
            run.keep(result)
        return replace(result, resolved_url=download.resolved_url)

    # ---- OpenAlex 路由 ----
    def _openalex_locations(self, meta: ReferenceMetadata, run: _Run) -> list[dict]:
        key = {"api_key": self.openalex_key} if self.openalex_key else {}
        if meta.doi:
            # DOI 直查是 singleton，0 credits
            url = f"{OPENALEX_BASE}/works/doi:{quote(meta.doi, safe='/')}"
            download = self.downloader.get(url, {**key, "select": OPENALEX_FULLTEXT_SELECT})
            if download.ok:
                work = download.json()
                if not work:
                    run.had_error = True
                    run.note("OpenAlex 用 DOI 查到的回應不是 JSON，無法判讀")
                    return []
                if work.get("doi") and doi_value(work["doi"]) != doi_value(meta.doi):
                    run.note("OpenAlex 回傳 DOI 不符")
                    return []
                locations = _open_locations(work)
                if not locations:
                    run.note("OpenAlex 用 DOI 查到這篇，但沒有開放存取位置")
                return locations
            if not _is_absence(download):
                run.had_error = True
                run.note(f"OpenAlex 用 DOI 查 OA 位置失敗（{_reason(download)}）")
                return []
            run.note("OpenAlex 查無此 DOI，改用篇名查")

        if not meta.title:
            run.note("書目沒有篇名，沒有再向 OpenAlex 查詢")
            return []

        # 篇名查屬 search，每次 10 credits，額度有限，所以要靠 FullTextCache
        url = f"{OPENALEX_BASE}/works"
        download = self.downloader.get(url, {**key, "search": meta.title, "per_page": 3,
                                             "select": OPENALEX_FULLTEXT_SELECT})
        if not download.ok:
            run.had_error |= not _is_absence(download)
            run.note(f"OpenAlex 用篇名查 OA 位置失敗（{_reason(download)}）")
            return []
        results = download.json().get("results")
        candidates = [item for item in results if isinstance(item, dict)] if isinstance(results, list) else []
        if not candidates:
            run.note("OpenAlex 用篇名查無相符文獻")
            return []
        # 門檻跟著書目有沒有識別碼走，與 reference_lookup 查摘要那條路一致：沒有 DOI、
        # arXiv ID 時要求完全相符。原本這裡一律用 TITLE_MATCH，比查摘要那條路鬆，
        # 同一筆 ref 的全文與摘要有可能來自不同論文。
        threshold = TITLE_MATCH if meta.has_identifier else 1.0
        matched_without_locations = False
        for work in candidates:
            if meta.doi and doi_value(work.get("doi")) != doi_value(meta.doi):
                continue
            if title_similarity(meta.title, str(work.get("display_name") or "")) >= threshold:
                locations = _open_locations(work)
                if locations:
                    return locations
                # 篇名對上但這一筆沒有 OA 位置。同一篇常常有「預印本紀錄」和「期刊紀錄」
                # 兩筆，先命中的那筆沒有位置不代表這篇沒有，要繼續看下一個候選。
                matched_without_locations = True
        if matched_without_locations:
            run.note("OpenAlex 用篇名核對到這篇，但沒有開放存取位置")
            return []
        # search 是模糊比對，一定會回「最接近的」而不是「相符的」。篇名不夠像就不能用：
        # 拿錯論文的全文去比對，會被判成「引用與來源不符」，那是假的不支持。
        closest = str(candidates[0].get("display_name") or "")[:60]
        run.note(f"OpenAlex 用篇名查到的結果篇名不符（最接近的是「{closest}」），不採用")
        return []


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

def _is_absence(download: Download) -> bool:
    """只有 404／410 算「這個東西不存在」；其餘失敗一律是沒查成功。"""

    return download.status in (404, 410)


def _reason(download: Download) -> str:
    return download.error or f"HTTP {download.status}"


def _has_arxiv_location(locations: list[dict]) -> bool:
    """OpenAlex 給的位置裡有沒有 arxiv.org；有的話前面的迴圈已經要過同一組網址了。"""

    for location in locations:
        for field in ("pdf_url", "landing_page_url"):
            if "arxiv.org" in _clean_url(location.get(field)).casefold():
                return True
    return False


# 試過並退回的做法（2026-11-26）：曾經放寬成「資料庫篇名以書目篇名開頭也算同一篇」，
# 動機是 OpenAlex 對 IEEE 紀錄的 display_name 會接會議資訊，例如
# `...RT-X Models : Open X-Embodiment Collaboration 0`，相似度只有 0.78 而被判為查不到。
# 退回原因：「書目篇名是另一篇論文篇名的前綴」在學術文獻裡是結構性常見，不是邊角案例——
# `Generative Adversarial Networks` → `...: An Overview`（0.84）、
# `Attention is all you need` → `... in speech separation`（0.70）、
# `A Survey of Large Language Models` → `... for Healthcare`（0.82）等六個反例全部會誤中，
# 抓到的是別篇論文的全文，而且 status 是「拿到全文」、note 裡沒有任何警告，下游看不出來。
# 加上 reference_lookup 在沒有 DOI 時要求篇名完全相符，放寬全文這一條會讓兩條路標準不一致。
# IEEE 的 display_name 污染因此仍是已知限制：沒有 DOI 的 IEEE 會議論文可能查不回來。

_ARXIV_ABS_RE = re.compile(r"arxiv\.org/abs/(?P<id>.+?)(?:v\d+)?\s*$", re.IGNORECASE)


def _best_arxiv_match(atom_xml: str, title: str,
                      threshold: float = TITLE_MATCH) -> tuple[str, str]:
    """從 arXiv 的 Atom 回應挑出篇名相符的那一筆，回傳 ``(arxiv_id, 讀不出來的原因)``。

    三種結果必須分開，不可以壓成「回空字串」一種：

    - ``("2310.08864", "")``：找到了
    - ``("", "")``：回應讀得懂，但沒有篇名相符的預印本
    - ``("", "<原因>")``：回應讀不出來（arXiv 過載時會回 HTTP 200 的 HTML 頁，
      或回它自己的錯誤 feed）

    把第三種當成第二種，收尾會寫成「這篇沒有開放存取全文」，下游就變成假的「沒有來源支持」。
    """

    namespace = "{http://www.w3.org/2005/Atom}"
    try:
        feed = ElementTree.fromstring(atom_xml)
    except ElementTree.ParseError:
        return "", "回應不是 XML"
    # 光是解析成功不夠：HTML 頁面也可能是合法的 XML（實測 `<html><body>…</body></html>`
    # 解得開，root tag 是 html），findall 找不到 entry 就會被誤認成「查無預印本」。
    if feed.tag != f"{namespace}feed":
        return "", f"回應不是 Atom feed（root 是 {feed.tag}）"
    for entry in feed.findall(f"{namespace}entry"):
        identifier = (entry.findtext(f"{namespace}id") or "").strip()
        if "arxiv.org/api/errors" in identifier.casefold():
            return "", "arXiv 回報查詢本身有問題"
        # arXiv 的 <title> 常常帶換行與多餘空白，不正規化會讓相似度偏低
        found = " ".join((entry.findtext(f"{namespace}title") or "").split())
        if not found or title_similarity(title, found) < threshold:
            continue
        match = _ARXIV_ABS_RE.search(identifier)
        if match:
            return match.group("id"), ""
    return "", ""


# 沒有任何標題可比時才看篇名有沒有出現在開頭。範圍要小：篇名只要出現在
# 這一頁的參考文獻列表裡就會誤中，而那代表「這頁引用了該篇」，不是「這頁就是該篇」。
_TITLE_IN_OPENING_CHARS = 1500
_MIN_TITLE_TOKENS_FOR_SUBSTRING = 4


def _page_title_matches(markdown: str, title: str) -> bool:
    """這一頁的內容看起來是不是這一篇。

    有標題就以標題為準：網站把自己的名字放在 h1、文章篇名放在 h2 很常見，
    所以要看前面幾個而不是只看第一個；但都不相符就是不相符，不可以再退到
    字串比對去放行——那樣等於沒有核對。

    只有在轉檔器完全沒輸出標題時才退到開頭那一段的字串比對，
    而且篇名太短（少於四個詞）就寧可不採用：短篇名誤中的機會太大。
    """

    headings = [line.strip().lstrip("#").strip()
                for line in markdown.splitlines()[:40] if line.strip().startswith("#")]
    headings = [heading for heading in headings if heading]
    if headings:
        return any(title_similarity(title, heading) >= TITLE_MATCH for heading in headings)
    normalized = normalize_title(title)
    if len(normalized.split()) < _MIN_TITLE_TOKENS_FOR_SUBSTRING:
        return False
    return normalized in normalize_title(markdown[:_TITLE_IN_OPENING_CHARS])


def _open_locations(work: dict) -> list[dict]:
    """把 best_oa_location 排在最前面，其餘只留標示為 OA 的位置。"""

    locations: list[dict] = []
    best = work.get("best_oa_location")
    if isinstance(best, dict):
        locations.append(best)
    others = work.get("locations")
    if isinstance(others, list):
        for item in others:
            if isinstance(item, dict) and item.get("is_oa") and item not in locations:
                locations.append(item)
            elif isinstance(item, dict) and (paper_id := acl_anthology_paper(item.get("landing_page_url"))
                                             or acl_anthology_paper(item.get("pdf_url"))):
                # ACL Anthology 全部開放存取，但 OpenAlex 把舊網域的紀錄標成非 OA。
                locations.append({"is_oa": True, "version": "publishedVersion",
                                  "pdf_url": f"https://aclanthology.org/{paper_id}.pdf"})
    return locations


def _first_pmcid(locations: list[dict]) -> str:
    for location in locations:
        for value in (location.get("pdf_url"), location.get("landing_page_url")):
            if isinstance(value, str):
                found = _PMCID.search(value)
                if found:
                    return found.group(0).upper()
    return ""


def _clean_url(value: object) -> str:
    return value.strip() if isinstance(value, str) and value.strip().startswith("http") else ""


def _decode_upload(data: bytes) -> tuple[str, str]:
    """把上傳的位元組解成文字。回傳 ``(文字, 失敗原因)``，成功時原因是空字串。

    一定要先認 BOM：Windows 的「另存為文字檔」預設是 UTF-16，直接用 UTF-8 讀會得到
    一堆 NUL 夾雜替代字元的亂碼。那串亂碼字數很多，過得了長度門檻，於是被標成
    「拿到全文」送進判斷——判斷端看不懂，給出來的低分是假的。

    解不出來就當**轉檔失敗**，不是「拿到一份很爛的全文」：這兩件事在評估時必須分開。
    """

    for encoding in ("utf-8-sig", "utf-16", "utf-32"):
        if encoding != "utf-8-sig" and not data[:4].startswith(
                (b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff")):
            continue
        try:
            text = data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
        if "\x00" not in text:
            return text, ""
    text = data.decode("utf-8", errors="replace")
    if "\x00" in text:
        return "", "檔案裡有 NUL 位元組，看起來不是文字檔（可能是二進位檔改了副檔名）"
    broken = text.count("\ufffd")
    if broken and broken > len(text) * 0.02:
        return "", f"有 {broken} 個字解不出來（約 {broken / len(text):.0%}），編碼可能不是 UTF-8"
    return text, ""


def blocked_page(text: str) -> bool:
    return bool(re.search(
        r"making sure you.re not a bot|protected by anubis|verify (?:that )?you are (?:a )?human|"
        r"complete (?:the )?captcha|checking your browser|just a moment\.\.\.|"
        r"(?m:^#*\s*(?:access denied|download failed|404 not found|sign in to (?:continue|access)|"
        r"log in to (?:continue|access)|authentication required|purchase access)\b)",
        text[:1500], re.I))


def _converted(markdown: str, source: str, url: str, converter: str, note: str,
               *, min_chars: int = MIN_FULL_TEXT_CHARS) -> FullTextResult:
    body = markdown.strip()
    if blocked_page(body):
        return FullTextResult(FullTextStatus.TOO_SHORT, source=source, url=url, note="非論文頁面")
    if not body:
        return FullTextResult(status=FullTextStatus.CONVERT_FAILED, source=source, url=url,
                              converter=converter, note=note)
    # References and figure captions can make a subscription preview arbitrarily
    # long. This explicit publisher notice is stronger than length or References.
    # Vague subscription links in an OA paper's footer are not enough to reject it.
    preview = re.search(
            r"(?:^|\n)[ \t]*(?:#{1,6}[ \t]*)?this is a preview of subscription content\b",
            body, re.I)
    if min_chars > 0 and converter in _LANDING_PAGE_CONVERTERS and preview:
        abstract_heading = _ABSTRACT_HEADING_RE.search(body[:preview.start()])
        if abstract_heading:
            abstract = body[abstract_heading.end():preview.start()].strip()
            abstract = re.split(r"\n[ \t]*#{1,6}[ \t]+", abstract, maxsplit=1)[0].strip()
            if abstract and not abstract_problem(abstract):
                return FullTextResult(
                    FullTextStatus.ABSTRACT_PAGE_ONLY, "## Abstract\n\n" + abstract,
                    source, url, converter,
                    "；".join(p for p in (note, "訂閱預覽著陸頁只保留明確摘要，後面的參考文獻不算全文") if p),
                )
        return FullTextResult(
            status=FullTextStatus.TOO_SHORT, markdown=body, source=source, url=url, converter=converter,
            note="；".join(p for p in (note, "出版社明確標示為訂閱預覽；即使含長篇參考文獻也不是全文") if p),
        )
    if len(body) < min_chars:
        # 擋爬蟲頁、同意書頁、JS 版面殼都會轉出幾十到幾百字。放行的話來源欄會寫
        # 「拿到全文」，實際上判斷端拿到的是垃圾，看起來卻像有憑有據。
        short = f"轉出來只有 {len(body)} 字，短到不像全文（門檻 {min_chars}）"
        return FullTextResult(status=FullTextStatus.TOO_SHORT, markdown=body, source=source,
                              url=url, converter=converter,
                              note="；".join(part for part in (note, short) if part))
    short_html_page = (min_chars > 0    # 明寫 min_chars=0 是放行開關，這條不可以蓋掉它
                       and converter in _LANDING_PAGE_CONVERTERS
                       and len(body) < LANDING_PAGE_MAX_CHARS
                       and not _REFERENCE_SECTION_RE.search(body))
    has_abstract = bool(_ABSTRACT_HEADING_RE.search(body) or _ABSTRACT_ROW_RE.search(body))
    if short_html_page and has_abstract:
        # 擋下來之後照常往下一條路走（通常是 PDF）。這裡的內容是真的摘要，
        # 所以回一個自己的狀態而不是 TOO_SHORT：取證層會把它當摘要證據用，
        # 不會把手上這一兩千字丟掉。它仍然不是全文，``ok`` 照樣是 False。
        landing = (f"轉出來 {len(body)} 字，只有摘要段、沒有參考文獻，"
                   f"看起來是出版社的著陸頁；內容當摘要用，不算全文")
        return FullTextResult(status=FullTextStatus.ABSTRACT_PAGE_ONLY, markdown=body,
                              source=source, url=url, converter=converter,
                              note="；".join(part for part in (note, landing) if part))
    if short_html_page and not has_abstract:
        labels = {match.group(1).casefold() for match in _RECORD_LABEL_RE.finditer(body)}
        if len(labels) >= _MIN_RECORD_LABELS:
            # 與著陸頁不同，這種頁面連摘要都沒有，整頁只有欄位與下載連結。
            # 所以**不**留成摘要證據：留著等於把選單當成被引文獻的內容。
            record = (f"轉出來 {len(body)} 字，只有 {len(labels)} 種書目著錄欄位"
                      f"（{'、'.join(sorted(labels)[:4])} 等）、沒有摘要也沒有參考文獻，"
                      f"是目錄頁不是全文")
            return FullTextResult(status=FullTextStatus.TOO_SHORT, markdown=body,
                                  source=source, url=url, converter=converter,
                                  note="；".join(part for part in (note, record) if part))
    if min_chars > 0 and converter in _LANDING_PAGE_CONVERTERS and len(body) < LANDING_PAGE_MAX_CHARS:
        folded = body.casefold()
        hit = next((signal for signal in _PAYWALL_SIGNALS if signal in folded), "")
        if hit:
            paywall = (f"轉出來 {len(body)} 字，頁面上有訂閱或購買選項（「{hit}」），"
                       f"是付費牆的試閱片段不是全文")
            return FullTextResult(status=FullTextStatus.TOO_SHORT, markdown=body,
                                  source=source, url=url, converter=converter,
                                  note="；".join(part for part in (note, paywall) if part))
    return FullTextResult(status=FullTextStatus.GOT_FULL_TEXT, markdown=body,
                          source=source, url=url, converter=converter, note=note)


def _with_note(result: FullTextResult, run: _Run) -> FullTextResult:
    # 被留成退路的結果，它的 note 在 run 裡已經記過一次（_convert_html 會 run.note
    # 再 run.keep）。兩邊都接上去會讓同一句印兩次，人工查核讀起來吃力。
    parts = [part for part in (run.text, result.note) if part]
    if len(parts) == 2 and parts[1] in parts[0]:
        parts.pop()
    note = "；".join(parts)
    return replace(result, note=note)


def _replace_attempts(result: FullTextResult, attempts: tuple[dict, ...]) -> FullTextResult:
    return replace(result, attempts=attempts)
