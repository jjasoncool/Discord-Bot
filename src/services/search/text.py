"""搜尋用的文字處理：公告 HTML 與外部網頁轉純文字，以及建索引與查詢**共用**的正規化。

架構定位：服務層（`services/search`），只依賴 BeautifulSoup、基礎層（讀網頁走 `utils.safe_fetch`）與同一層的來源登記表
（`sources.page_refs`／`stored_page`：讀網頁時才 import，`sources` 在 import 時就要用這個模組）。上層：搜尋索引
（`sources` 公告轉文字、`index`／`rerank` 正規化與切詞、評估）、search-mcp 的讀網頁工具（`llm.mcp_server.read_webpage`）、
夜間資料庫核對網頁佐證與本地補寫讀網頁（`llm.ambient.ambient_knowledge.fetch_page`）。

介面：
- `html_to_text(html)`：公告的 HTML → 純文字，每個區塊一行。
- `page_text(data, content_type, cut=)`：抓回來的網頁（位元組）→（標題, 內文）；去掉腳本、導覽列等非內文，HTML 表格與 CSV
  每列一行。`page_excerpt(text, limit)` 取前一段時不切斷表格的列。
- `read_page(session, url, settings=)` → `WebPage`：讀一頁外人寫的網址（標頭、大小上限、時限、解碼都是這一份）；
  `READABLE_TYPES` 收的內容類型。官網公告、官方 FB、PTT、巴哈的網址先讀 scraper 資料庫存的那份（`settings.articles_db_path`，
  唯讀；回的 `WebPage.stored` 是 True），沒存才上網。維基百科、萌娘百科、Fandom 的條目改讀它們的 MediaWiki API
  （`wiki_api(url)` → `WikiApi` 或 None：打哪個 api.php、帶什麼參數；`wiki_headers(settings)`：表明身分的識別字串）。
- `normalize(text)`／`bigram_tokens(text)`／`normalizer_id()`／`has_chinese_converter()`：索引與查詢共用的正規化與切詞。

規則：
- 正規化一定要兩邊用同一套：文件存進索引前做、查詢字也做，比對才會一致。
- `html_to_text` 的輸出會進索引（內容雜湊跟著它算），改它等於整份公告重建；外部網頁要多拿掉的部分加在 `page_text`。
- 讀網頁只有 `read_page` 一份：Hermes 用讀網頁工具讀到的頁面，夜間程式核對引文時要拿到同一份內文（同樣的標頭、上限、
  解碼與抽內文），兩邊各寫一份的話，一邊讀得到的引文另一邊會對不上。網址的群友名字檢查留給呼叫端（兩邊拿到的名字不同）。
- 走 API 的頁面、讀存的那份的頁面回的 `WebPage.url` 都是原本的頁面網址（不是 api.php）：夜間核對照它數幾個不同網站、
  搜尋摘要的備援照它對網址。
  API 讀不到就照實回種類，不退回瀏覽器標頭再試一次。同一個行程對每個站最多同時 `SearchSettings.wiki_max_connections` 個連線。
- 讀存的那份、改讀 API 這兩條路不經 `safe_fetch` 的每一跳檢查，所以網址先過同一個 `public_url`：不過的（帶帳密、
  非預設埠、主機前有反斜線：照主機名稱認得出是哪一站，瀏覽器開的卻可能是別的網站）兩條都不走，交給 `safe_fetch` 回 refused。
- `read_page` 不因為網址寫得怪而丟例外：夜間核對一次讀一批，一頁丟例外整批的結果都拿不到。

例外與決策：
- 四種來源先讀存的那份：官網公告頁要跑程式才看得到內文，上網讀只拿到空殼；Hermes 用情報搜尋（`search`／`fetch`）看到的
  就是存的那份，引了那個網址，核對時也要讀同一份才對得上（轉文字跟讀全文同一套，見 `sources.stored_page`）。存的
  資料庫讀不到（檔案不在、讀壞了）、照網址認出來的編號查的時候出錯，都記一行、照舊上網讀。
- 不是這四種來源的網址在 event loop 上就答完（`sources.page_refs` 只拆字串），認得才丟執行緒讀資料庫：每個網址都多一趟
  執行緒來回的話，同時讀好幾頁時誰先走到連線要看執行緒回來的先後。
- 這三個站用瀏覽器標頭讀一定被擋（維基照識別字串回 429、萌娘與 Fandom 的頁面在 Cloudflare 的驗證後面回 403），API
  對表明身分的自動程式開放；假裝瀏覽器去打 API 反而被維基擋。維基與 Fandom 讀 `action=parse`（整頁 HTML）；萌娘不給
  未登入的程式用它，改讀 TextExtracts 的 `prop=extracts`（表格、資訊框會被它拿掉）。認不出是哪個條目的網址（首頁、特殊頁、
  差異、編輯、歷史）照一般網頁讀。
- 中文站照網址指定的字形變體讀，沒指定讀台灣正體：給模型讀的是繁體；引文比對兩邊都先 `normalize` 簡轉繁，不受變體影響。
- API 的回應是 JSON，讀到大小上限被截斷時整份解析不了：只取條目 HTML 讀到的那段（`_salvage`），跟一般網頁只讀前段
  同一個道理，長條目的內文在前面。
"""
from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import re
import sqlite3
import unicodedata
import weakref
from dataclasses import dataclass
from functools import lru_cache
from html import escape
from typing import Any, Collection, Iterable, Optional
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

from bs4 import BeautifulSoup, CData, NavigableString, Tag
from bs4.dammit import EncodingDetector

from sys_settings.search_settings import SEARCH_SETTINGS
from utils.chinese_text import opencc_converter
from utils.safe_fetch import PAGE_ACCEPT, browser_headers, fetch, public_url

logger = logging.getLogger(__name__)


_BLOCK_TAGS = ["p", "div", "li", "br", "tr", "table", "ul", "ol", "section",
               "h1", "h2", "h3", "h4", "h5", "h6"]
#: 外部網頁多斷行的區塊（表格的格子、引文、程式碼、圖說）：公告不需要，網頁不斷的話相鄰兩格的字會黏在一起
_PAGE_BLOCK_TAGS = _BLOCK_TAGS + ["article", "main", "header", "footer", "blockquote", "pre", "td", "th", "dd", "dt",
                                  "figcaption"]
#: 外部網頁裡一定不是內文的：腳本、樣式、圖示、內嵌框、表單的按鈕與選項、導覽列、側欄。
#: <form> 本身不拿掉：ASP.NET 的網頁（政府、新聞網站常見）整頁的內容都包在一個 <form> 裡
_PAGE_DROP_TAGS = ["script", "style", "noscript", "template", "svg", "iframe", "button", "select", "textarea",
                   "datalist", "nav", "aside"]
#: 頁首頁尾：不在內文（<article>、<main>）裡的是網站的選單與版權宣告
_PAGE_FRAME_TAGS = ("header", "footer")
_CONTENT_TAGS = ("article", "main")
_CSV_TYPES = ("text/csv", "application/csv")
_CHARSET = re.compile(r"charset\s*=\s*[\"']?([\w.:-]+)", re.IGNORECASE)


def _media_type(content_type: str) -> str:
    return (content_type or "").split(";", 1)[0].strip().lower()


#: 算內文的字串種類（同 `get_text` 的預設）：註解、腳本、樣式、ruby 的注音這類都不算
_TEXT_STRING_TYPES = (NavigableString, CData)


def _text_lines(root: Tag, block_tags: Collection[str], *, drop: Collection[str] = (),
                drop_outside: Collection[str] = (), unless_inside: Collection[str] = (),
                table_rows: bool = False) -> list[str]:
    """每個區塊一行、去掉頭尾空白與空行。只在區塊標籤後面換行：行內標籤（<b>、<span>）若也斷行，「深塔<b>海墟</b>」
    會被拆開而搜不到。`drop` 的標籤連內容一起略過；`drop_outside` 的標籤不在 `unless_inside` 裡面（含 `root` 本身）
    才略過。
    照文件順序走一次、不改動樹：`insert_after` 加換行、`decompose` 拿掉標籤都要先在上層的子節點裡找自己的位置，
    同一層有上萬個節點（PTT 熱門文的推文、刻意做的網頁）時整頁要算十幾秒到幾小時。"""
    blocks, dropped = frozenset(block_tags), frozenset(drop)
    outside, inside = frozenset(drop_outside), frozenset(unless_inside)
    pieces: list[str] = []
    depth_inside = 1 if root.name in inside else 0
    stack = [(root, iter(root.contents))]
    while stack:
        tag, children = stack[-1]
        child = next(children, None)
        if child is None:
            stack.pop()
            if stack:                   # root 自己不加換行
                if tag.name in blocks:
                    pieces.append("\n")
                if tag.name in inside:
                    depth_inside -= 1
        elif isinstance(child, Tag):
            if child.name in dropped or (child.name in outside and not depth_inside):
                continue
            if table_rows and child.name == "tr":
                pieces.extend(("\n", _html_row(child), "\n"))
                continue
            if child.name in inside:
                depth_inside += 1
            stack.append((child, iter(child.contents)))
        elif type(child) in _TEXT_STRING_TYPES:
            pieces.append(child)
    lines = (line.strip() for line in "".join(pieces).splitlines())
    return [line for line in lines if line]


def html_to_text(html: str | None) -> str:
    """官網公告存的是 HTML：去掉標籤，每個區塊一行，去空行。"""
    if not html:
        return ""
    return "\n".join(_text_lines(BeautifulSoup(html, "html.parser"), _BLOCK_TAGS, drop=("script", "style")))


def _table_row(cells: Iterable[str]) -> str:
    """一列只佔一行。保留空欄，欄內的分隔符號與換行不能讓後面的數字落到別欄。"""
    return "|" + "|".join(" ".join(cell.split()).replace("|", "｜") for cell in cells) + "|"


def _page_lines(root: Tag, *, table_rows: bool) -> list[str]:
    return _text_lines(root, _PAGE_BLOCK_TAGS, drop=_PAGE_DROP_TAGS, drop_outside=_PAGE_FRAME_TAGS,
                       unless_inside=_CONTENT_TAGS, table_rows=table_rows)


def _html_row(row: Tag) -> str:
    # 儲存格內的巢狀表格攤成文字。合併格保留標記，不照網站指定的行列數複製內容。
    cells = []
    for cell in row.children:
        if isinstance(cell, Tag) and cell.name in ("th", "td"):
            text = " ".join(_page_lines(cell, table_rows=False))
            if any(cell.get(key, "1") != "1" for key in ("colspan", "rowspan")):
                text += "（合併格）"
            cells.append(text)
    return _table_row(cells) if cells else ""


def _csv_text(data: bytes, encodings: list[str], cut: bool) -> str:
    """CSV 只取文字。下載到上限時略過最後一段，跨行引號沒收齊的列由讀取器擋下。"""
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16", errors="replace")
        if cut:
            text = text[:max(text.rfind("\n"), text.rfind("\r")) + 1]
    else:
        # Big5 在一個字中間截斷也會整份解碼失敗，先退到上一行再判斷編碼。
        if cut:
            data = data[:max(data.rfind(b"\n"), data.rfind(b"\r")) + 1]
        if data.startswith(b"\xef\xbb\xbf"):
            encodings = ["utf-8-sig"]
        text = _decode(data, encodings or ["utf-8", "cp950"])
    if "\x00" in text:
        return ""
    rows = io.StringIO()
    try:
        for row in csv.reader(io.StringIO(text, newline=""), strict=True):
            if len(row) > csv.field_size_limit():
                return ""
            if row:
                rows.write(_table_row(row) + "\n")
    except csv.Error:
        if not cut:
            return ""
    return rows.getvalue().rstrip("\n")


def page_excerpt(text: str, limit: int) -> str:
    """截斷表格的最後一欄可能把 19.5 變成 19，整列留不下就退回上一列。"""
    if len(text) <= limit:
        return text
    last_break = text.rfind("\n", 0, limit)
    if text.startswith("|", last_break + 1) and text[limit] != "\n":
        return text[:max(0, last_break)]
    return text[:limit]


def page_text(data: bytes, content_type: str = "", *, cut: bool = False) -> tuple[str, str]:
    """抓回來的網頁 →（標題, 內文）。編碼先看 Content-Type 的 charset、再看網頁自己的 meta，都沒寫時解得開 UTF-8 就當
    UTF-8，再不行才猜；純文字直接解碼。
    有 <main> 只取它（內文都在裡面）；沒有就取整個 <body>，頁首頁尾不在 <article>／<main> 裡的拿掉。每行連續的空白併成一個。
    `cut`：網頁讀到大小上限被截斷了，最後一個字可能只讀到一半，先拿掉那半個字。"""
    declared = _CHARSET.search(content_type or "")
    encodings = [declared.group(1)] if declared else []
    media_type = _media_type(content_type)
    if media_type in _CSV_TYPES:
        return "", _csv_text(data, encodings, cut)
    if cut:
        data = _drop_partial_tail(data)
    if media_type == "text/plain":
        text = _decode(data, encodings)
        return "", "\n".join(" ".join(line.split()) for line in text.splitlines() if line.strip())
    encoding = encodings[0] if encodings else EncodingDetector.find_declared_encoding(data, is_html=True)
    if not encoding and _is_utf8(data):
        # 都沒寫編碼時先認 UTF-8：交給猜的話，重複的中文字常被猜成西歐編碼，整頁變亂碼
        encoding = "utf-8"
    soup = BeautifulSoup(data, "html.parser", from_encoding=encoding)
    title_tag = soup.find("title")
    title = title_tag.get_text(" ", strip=True) if title_tag else ""
    if not title:
        og = soup.find("meta", attrs={"property": "og:title"})
        title = str(og.get("content") or "").strip() if og else ""
    root = next((tag for tag in soup.find_all("main") if _kept(tag)), None) or soup.find("body") or soup
    body = _page_lines(root, table_rows=True)
    if cut and body and body[-1].startswith("|"):
        body.pop()  # HTML 解析器會自動補齊標籤，無法保證最後一列完整
    lines = (" ".join(line.split()) for line in body)
    return " ".join(title.split()), "\n".join(line for line in lines if line)


def _kept(tag: Tag) -> bool:
    """這個標籤會不會留在內文裡：上層沒有一定不是內文的標籤，也沒有不在內文裡的頁首頁尾。"""
    for parent in tag.parents:
        if parent.name in _PAGE_DROP_TAGS:
            return False
        if parent.name in _PAGE_FRAME_TAGS and parent.find_parent(_CONTENT_TAGS) is None:
            return False
    return True


#: 沒標類型的照網頁讀。試算表只收文字 CSV，不依網址副檔名放行二進位檔。
READABLE_TYPES = ("text/html", "application/xhtml+xml", "text/plain", *_CSV_TYPES)


@dataclass(frozen=True)
class WebPage:
    """讀回來的一頁：轉址後的網址、標題、全文（沒截字）。讀不到或不是網頁時 `kind` 寫種類（`safe_fetch` 的
    gone／retry／refused／too_big，或 not_page）、`reason` 寫原因，`title` 與 `text` 是空的。`stored`：內文是 scraper
    資料庫存的那份、不是上網讀的（短文件也是完整的，呼叫端不能照「字太少＝要跑程式才看得到」判成沒內文）。"""
    url: str
    title: str = ""
    text: str = ""
    kind: str = ""
    reason: str = ""
    stored: bool = False
    truncated: bool = False


async def read_page(session: Any, url: str, *, settings: Optional[Any] = None) -> WebPage:
    """讀一頁外人寫的網址：瀏覽器標頭、只讀前 `webpage_max_bytes`（網頁的內文多半在前面）、整次與兩段資料之間的時限
    （`SearchSettings`），再照 `page_text` 抽內文（解析丟執行緒：大網頁要算一兩秒）。`session` 用
    `safe_fetch.public_only_session()` 開：只連公開網路、每一跳都檢查。官網公告、官方 FB、PTT、巴哈先讀 scraper 資料庫存的
    那份（`_stored_page`，回原本的網址、`stored` 是 True）；維基百科、萌娘百科、Fandom 的條目改讀 API（`wiki_api`），上限、
    時限、抽內文同一套。這兩條路只給過了 `public_url` 的網址走。"""
    settings = settings or SEARCH_SETTINGS
    # 存的那份與 API 都是照主機名稱認的、不經 safe_fetch 的檢查：它不收的網址兩條都不走，往下由它回 refused
    if public_url(url):
        stored = await _stored_page(url, settings.articles_db_path)
        if stored is not None:
            return WebPage(url, *stored, stored=True)
        api = wiki_api(url)
        if api is not None:
            return await _read_wiki(session, url, api, settings)
    got = await fetch(session, url, max_bytes=settings.webpage_max_bytes, timeout=settings.webpage_timeout_seconds,
                      read_timeout=settings.webpage_read_timeout_seconds, headers=browser_headers(accept=PAGE_ACCEPT),
                      truncate=True)
    final = got.final_url or url
    if got.data is None:
        return WebPage(final, kind=got.kind or "retry", reason=got.reason)
    media_type = _media_type(got.content_type)
    if media_type and media_type not in READABLE_TYPES:
        return WebPage(final, kind="not_page", reason=media_type)
    cut = len(got.data) >= settings.webpage_max_bytes
    title, text = await asyncio.to_thread(page_text, got.data, got.content_type, cut=cut)
    return WebPage(final, title, text, truncated=cut)


async def _stored_page(url: str, path: Any) -> Optional[tuple[str, str]]:
    """官網公告、官方 FB、PTT、巴哈的網址在 scraper 資料庫裡存的那份（標題, 內文）；不是這幾種、沒存、資料庫讀不到回 None。
    不是這幾種網址時不讓出 event loop（不丟執行緒）。"""
    from services.search.sources import page_refs, stored_page     # sources 在 import 時就要用這個模組

    try:
        if not page_refs(url):
            return None
        return await asyncio.to_thread(stored_page, url, path)
    except (OSError, sqlite3.Error) as exc:
        logger.warning("讀網頁：scraper 資料庫讀不到，改上網讀：%s", exc)
    except (ValueError, OverflowError) as exc:
        # 第二層：認網址時該擋掉的編號（不是數字、大到資料庫放不下）漏了進來。例外的字裡可能有網址的一段，只記種類
        logger.warning("讀網頁：照網址認出來的編號查不了存的那份（%s），改上網讀", type(exc).__name__)
    return None


# ---------- 維基百科、萌娘百科、Fandom：讀 MediaWiki API ----------

_WIKIPEDIA_HOST = re.compile(r"([a-z][a-z0-9-]*)\.(?:m\.)?wikipedia\.org")
_MOEGIRL_HOSTS = frozenset({"zh.moegirl.org.cn", "mzh.moegirl.org.cn"})
_FANDOM_HOST = re.compile(r"([a-z0-9][a-z0-9-]*)\.fandom\.com")
#: 主機名稱的第一段是這些的不是哪個語言或哪個 wiki（入口網站、Fandom 的公司網站）
_NOT_A_WIKI = frozenset({"www", "m"})
#: Fandom 非英文版的網址前面多一段語言（`/zh/wiki/標題`、`/pt-br/index.php`），API 也在那一段底下
_FANDOM_LANGUAGE = re.compile(r"/([a-z]{2,3}(?:-[a-z0-9]+)?)(/(?:wiki/.*|index\.php))", re.DOTALL)
#: 中文站的字形變體：網址開頭（`/zh-tw/標題`）或 `?variant=`
_ZH_VARIANTS = frozenset({"zh", "zh-hans", "zh-hant", "zh-cn", "zh-hk", "zh-mo", "zh-my", "zh-sg", "zh-tw"})
_VARIANT_PATH = re.compile(r"/(zh(?:-[a-z]+)?)/(.+)", re.DOTALL)
_DEFAULT_VARIANT = "zh-tw"
#: 特殊頁（搜尋、最近更改這類程式產生的頁）沒有條目可讀，API 也不給
_SPECIAL_NAMESPACES = frozenset({"special", "特殊", "特別", "spezial", "spécial", "especial", "media", "媒體", "媒体"})
_WIKI_CLIENT = "DiscordBotWebReader/1.0"
#: API 回這些錯誤＝這一頁不存在
_WIKI_GONE = frozenset({"missingtitle", "nosuchpageid", "nosuchrevid", "invalidtitle", "pagecannotexist"})
#: 這些是暫時的：請求太多、資料庫同步落後、維護中
_WIKI_RETRY = frozenset({"ratelimited", "maxlag", "readonly"})


@dataclass(frozen=True)
class WikiApi:
    """一頁條目改讀 API：`site` 是限制同時連線數用的站名，`url` 是 api.php 加上參數，`field` 是回應裡放條目 HTML 的
    欄位（`text`：`action=parse`；`extract`：TextExtracts 的 `prop=extracts`）。"""
    site: str
    url: str
    field: str = "text"


def wiki_api(url: str) -> Optional[WikiApi]:
    """維基百科、萌娘百科、Fandom 的條目網址 → 讀它的 MediaWiki API。
    收 `/wiki/標題`、變體路徑 `/zh-tw/標題`、`index.php?title=`、`?curid=`（頁面 id）、`?oldid=`（某一版）、手機版主機；
    百分比編碼解開、`#` 後面不看、`_` 當空白。其他網址與認不出是哪個條目的（首頁、特殊頁、差異、編輯、歷史）回 None。
    萌娘百科不給未登入的程式用 `action=parse`（回 action-notallowed），條目內文只開放 TextExtracts，改讀 `prop=extracts`
    （表格、資訊框這類它會拿掉）；`converttitles` 讓繁體寫的標題也找得到簡體存的條目。"""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower().rstrip(".")
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    query = parse_qs(parts.query)
    if "diff" in query or query.get("action", ["view"])[-1] != "view":
        return None
    path = unquote(parts.path)
    wikipedia, fandom = _WIKIPEDIA_HOST.fullmatch(host), _FANDOM_HOST.fullmatch(host)
    if wikipedia and wikipedia.group(1) not in _NOT_A_WIKI:
        lang = wikipedia.group(1)
        site, api, article, index, chinese = ("wikipedia", f"https://{lang}.wikipedia.org/w/api.php", "/wiki/",
                                              "/w/index.php", lang == "zh")
    elif host in _MOEGIRL_HOSTS:
        site, api, article, index, chinese = "moegirl", "https://zh.moegirl.org.cn/api.php", "/", "/index.php", True
    elif fandom and fandom.group(1) not in _NOT_A_WIKI:
        language = _FANDOM_LANGUAGE.fullmatch(path)
        lang = language.group(1) if language else ""
        path = language.group(2) if language else path
        base = f"https://{host}" + (f"/{lang}" if lang else "")
        site, api, article, index, chinese = "fandom", f"{base}/api.php", "/wiki/", "/index.php", lang[:2] == "zh"
    else:
        return None
    variant = (query.get("variant") or [""])[-1].lower()
    curid, oldid, title = (query.get("curid") or [""])[-1], (query.get("oldid") or [""])[-1], ""
    if not oldid.isdigit() and not curid.isdigit():
        variant_path = _VARIANT_PATH.fullmatch(path) if chinese else None
        if path == index:
            title = (query.get("title") or [""])[-1]
        elif variant_path and variant_path.group(1) in _ZH_VARIANTS:
            variant, title = variant or variant_path.group(1), variant_path.group(2)
        elif path.startswith(article):
            title = path[len(article):]
        else:
            return None
        title = title.replace("_", " ").strip()
        namespace = title.split(":", 1)[0].strip().lower() if ":" in title else ""
        if not title or namespace in _SPECIAL_NAMESPACES or title.split("/", 1)[0].endswith(".php"):
            return None
    if site == "moegirl":
        field = "extract"
        params = {"action": "query", "format": "json", "formatversion": "2", "prop": "extracts", "redirects": "1",
                  "converttitles": "1"}
        params.update({"revids": oldid} if oldid.isdigit() else {"pageids": curid} if curid.isdigit()
                      else {"titles": title})
    else:
        field = "text"
        params = {"action": "parse", "format": "json", "formatversion": "2", "prop": "text|displaytitle",
                  "disableeditsection": "1", "disabletoc": "1", "disablelimitreport": "1"}
        params.update({"oldid": oldid} if oldid.isdigit() else {"pageid": curid, "redirects": "1"} if curid.isdigit()
                      else {"page": title, "redirects": "1"})
    if chinese:
        params["variant"] = variant if variant in _ZH_VARIANTS else _DEFAULT_VARIANT
    try:
        return WikiApi(site, f"{api}?{urlencode(params)}", field)
    except ValueError:      # 標題裡有編不出來的字（模型交的 JSON 裡沒配對的代理字元）：不是讀得到的條目
        return None


@lru_cache(maxsize=1)
def _aiohttp_version() -> str:
    from importlib.metadata import version
    return version("aiohttp")


def wiki_headers(settings: Optional[Any] = None) -> dict[str, str]:
    """打這幾個站的 API 用的標頭：老實寫是自動程式、留聯絡網址與程式庫（Wikimedia 的識別字串規定）。"""
    settings = settings or SEARCH_SETTINGS
    agent = (f"{_WIKI_CLIENT} ({settings.webpage_contact_url}; personal hobby bot, low volume) "
             f"aiohttp/{_aiohttp_version()}")
    return {"User-Agent": agent, "Accept": "application/json"}


#: 每個 event loop 一組、每個站一個（測試每個用例各有自己的 loop，綁在別的 loop 上的號誌不能用）
_wiki_slots: "weakref.WeakKeyDictionary[Any, dict[str, asyncio.Semaphore]]" = weakref.WeakKeyDictionary()


def _wiki_slot(site: str, limit: int) -> asyncio.Semaphore:
    slots = _wiki_slots.setdefault(asyncio.get_running_loop(), {})
    if site not in slots:
        slots[site] = asyncio.Semaphore(max(1, limit))
    return slots[site]


async def _read_wiki(session: Any, url: str, api: WikiApi, settings: Any) -> WebPage:
    """打 API 讀一頁條目；回的網址是原本的頁面網址。讀不到照實回，不退回瀏覽器標頭：那條路一定被擋，多打一次只更像惡意程式。"""
    async with _wiki_slot(api.site, settings.wiki_max_connections):
        got = await fetch(session, api.url, max_bytes=settings.webpage_max_bytes,
                          timeout=settings.webpage_timeout_seconds, read_timeout=settings.webpage_read_timeout_seconds,
                          headers=wiki_headers(settings), truncate=True)
    if got.data is None:
        return WebPage(url, kind=got.kind or "retry", reason=f"API {got.reason}")
    return await asyncio.to_thread(_wiki_page, url, got.data, api.field,
                                   len(got.data) >= settings.webpage_max_bytes)


def _wiki_page(url: str, data: bytes, field: str, cut: bool) -> WebPage:
    """API 的回應 → `WebPage`：條目的 HTML 包成一頁交給 `page_text`，跟一般網頁同一套抽內文。"""
    try:
        body = json.loads(data)
    except ValueError:
        salvaged = _salvage(data, field) if cut else None
        # 沒截斷卻不是 JSON：多半是擋自動程式的驗證頁
        heading, content, kind, reason = salvaged or ("", "", "too_big" if cut else "refused", "API 回的不是 JSON")
    else:
        heading, content, kind, reason = _wiki_content(body, field)
    if kind:
        return WebPage(url, kind=kind, reason=reason)
    document = (f"<html><head><title>{escape(heading)}</title></head>"
                f"<body><main>{content}</main></body></html>")
    title, text = page_text(document.encode("utf-8", errors="replace"), "text/html; charset=utf-8", cut=cut)
    return WebPage(url, title, text, truncated=cut)


def _wiki_content(body: Any, field: str) -> tuple[str, str, str, str]:
    """解析過的 API 回應 →（標題, 條目 HTML, 讀不到的種類, 原因）；讀得到時種類是空的。"""
    if not isinstance(body, dict):
        return "", "", "refused", "API 回的不是條目內容"
    error = body.get("error")
    if isinstance(error, dict):
        code = str(error.get("code") or "")
        kind = ("gone" if code in _WIKI_GONE
                else "retry" if code in _WIKI_RETRY or code.startswith("internal_api_error") else "refused")
        return "", "", kind, f"API {code}"
    heading = ""
    if field == "text":
        found = body.get("parse")
        if isinstance(found, dict):
            # displaytitle 是 HTML、照變體轉過字形；title 是存的寫法（中文站可能是簡體）
            heading = BeautifulSoup(str(found.get("displaytitle") or ""), "html.parser").get_text()
    else:
        pages = body.get("query", {}).get("pages") if isinstance(body.get("query"), dict) else None
        found = pages[0] if isinstance(pages, list) and pages and isinstance(pages[0], dict) else None
        if found is not None and (found.get("missing") or found.get("invalid")):
            return "", "", "gone", "API missing"
    if not isinstance(found, dict) or not isinstance(found.get(field), str):
        return "", "", "refused", "API 沒回條目內容"
    return heading or str(found.get("title") or ""), found[field], "", ""


def _salvage(data: bytes, field: str) -> Optional[tuple[str, str, str, str]]:
    """讀到大小上限被截斷、整份解析不了的 API 回應 → 標題與條目 HTML 讀到的那段（同 `_wiki_content` 的形狀）；找不到
    那個欄位回 None。字串裡的引號都跳脫過，`"欄位":"` 只會是欄位名稱。截在跳脫字元中間（`\\`、`\\u00`）的往前退幾個字再解。"""
    key = f'"{field}":"'.encode()
    start = data.find(key)
    if start < 0:
        return None
    raw = _drop_partial_tail(data[start + len(key):]).decode("utf-8", errors="ignore")
    decoder = json.JSONDecoder()
    # 第一個：條目 HTML 已經讀完、截在後面的欄位；其餘：截在條目 HTML 裡，補上結尾的引號
    for candidate in ['"' + raw] + ['"' + raw[:len(raw) - back] + '"' for back in range(6)]:
        try:
            content, _ = decoder.raw_decode(candidate)
        except ValueError:
            continue
        titles = re.findall(r'"title":("(?:[^"\\]|\\.)*")', data[:start].decode("utf-8", errors="ignore"))
        return (json.loads(titles[-1]) if titles else ""), content, "", ""
    return None


def _drop_partial_tail(data: bytes) -> bytes:
    """拿掉結尾不完整的 UTF-8 字：半個字會讓編碼判斷認不出 UTF-8、整份改猜別的編碼，中文全變亂碼。
    結尾是完整的字或 ASCII 就原樣。"""
    for back in range(1, min(4, len(data)) + 1):
        byte = data[-back]
        if byte & 0xC0 == 0x80:         # 接續的位元組：再往前找這個字的開頭
            continue
        if byte < 0x80:
            return data
        need = 2 if byte & 0xE0 == 0xC0 else 3 if byte & 0xF0 == 0xE0 else 4 if byte & 0xF8 == 0xF0 else 1
        return data[:-back] if back < need else data
    return data


def _is_utf8(data: bytes) -> bool:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _decode(data: bytes, encodings: list[str]) -> str:
    for encoding in encodings:
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeError):
            continue
    return data.decode("utf-8", errors="replace")


@lru_cache(maxsize=1)
def _converter():
    """簡轉繁的轉換器；沒裝 opencc 時回 None，搜尋照常可用，只是簡體內容會漏。"""
    converter = opencc_converter("s2t.json")
    if converter is None:
        logger.warning("沒有安裝 opencc：簡體字不會轉成繁體，搜尋簡體寫的內容會漏")
    return converter


def has_chinese_converter() -> bool:
    return _converter() is not None


def normalizer_id() -> str:
    """正規化方式的代號。索引記著建立時用的代號，代號變了（例如裝上 opencc）就整份重建。"""
    return "nfkc+s2t" if has_chinese_converter() else "nfkc"


def normalize(text: str | None) -> str:
    """全形轉半形（NFKC）＋簡轉繁。不轉大小寫：全文索引與 LIKE 本來就不分英文大小寫。"""
    if not text:
        return ""
    text = unicodedata.normalize("NFKC", text)
    converter = _converter()
    return converter.convert(text) if converter else text


# 中日韓文字（含假名、諺文）連成一串的部分；其餘取英數字
_CJK_RUN = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]+")
_TOKEN = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]+|[0-9a-z]+")


def bigram_tokens(text: str | None) -> list[str]:
    """中文切成「兩個字一組」（相鄰重疊），英數字整串當一個詞。

    為什麼是兩個字：中文沒有空格，又不想為了斷詞引進詞典（角色名、暱稱一直在增加）。兩字一組是
    傳統中文全文搜尋的做法——「卜靈是什麼身分」切成 卜靈／靈是／是什／什麼／麼身／身分，交給 BM25
    之後，到處都有的「什麼」權重很低、少見的「卜靈」權重很高，不必斷詞也排得對。
    只有一個字、前後都不是中文的（例如單獨出現的「椿」）保留那一個字。輸入要先 `normalize`。
    """
    tokens = []
    for run in _TOKEN.findall((text or "").lower()):
        if _CJK_RUN.fullmatch(run):
            tokens += [run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)]
        else:
            tokens.append(run)
    return tokens
