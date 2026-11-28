"""搜尋用的文字處理：公告 HTML 與外部網頁轉純文字，以及建索引與查詢**共用**的正規化。

架構定位：服務層（`services/search`），只依賴 BeautifulSoup 與基礎層。上層：搜尋索引（`sources` 公告轉文字、
`index`／`rerank` 正規化與切詞、評估）、search-mcp 的讀網頁工具（`llm.mcp_server.read_webpage` 用 `page_text`）。

介面：
- `html_to_text(html)`：公告的 HTML → 純文字，每個區塊一行。
- `page_text(data, content_type, cut=)`：抓回來的網頁（位元組）→（標題, 內文）；去掉腳本、導覽列、側欄、頁首頁尾這類
  不是內文的部分。
- `normalize(text)`／`bigram_tokens(text)`／`normalizer_id()`／`has_chinese_converter()`：索引與查詢共用的正規化與切詞。

規則：
- 正規化一定要兩邊用同一套：文件存進索引前做、查詢字也做，比對才會一致。
- `html_to_text` 的輸出會進索引（內容雜湊跟著它算），改它等於整份公告重建；外部網頁要多拿掉的部分加在 `page_text`。
"""
from __future__ import annotations

import logging
import re
import unicodedata
from functools import lru_cache
from typing import Collection

from bs4 import BeautifulSoup, CData, NavigableString, Tag
from bs4.dammit import EncodingDetector

from utils.chinese_text import opencc_converter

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
_CHARSET = re.compile(r"charset=[\"']?([\w.:-]+)", re.IGNORECASE)


#: 算內文的字串種類（同 `get_text` 的預設）：註解、腳本、樣式、ruby 的注音這類都不算
_TEXT_STRING_TYPES = (NavigableString, CData)


def _text_lines(root: Tag, block_tags: Collection[str], *, drop: Collection[str] = (),
                drop_outside: Collection[str] = (), unless_inside: Collection[str] = ()) -> list[str]:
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


def page_text(data: bytes, content_type: str = "", *, cut: bool = False) -> tuple[str, str]:
    """抓回來的網頁 →（標題, 內文）。編碼先看 Content-Type 的 charset、再看網頁自己的 meta，都沒寫時解得開 UTF-8 就當
    UTF-8，再不行才猜；純文字直接解碼。
    有 <main> 只取它（內文都在裡面）；沒有就取整個 <body>，頁首頁尾不在 <article>／<main> 裡的拿掉。每行連續的空白併成一個。
    `cut`：網頁讀到大小上限被截斷了，最後一個字可能只讀到一半，先拿掉那半個字。"""
    if cut:
        data = _drop_partial_tail(data)
    declared = _CHARSET.search(content_type or "")
    encodings = [declared.group(1)] if declared else []
    if (content_type or "").lower().startswith("text/plain"):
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
    lines = (" ".join(line.split()) for line in _text_lines(
        root, _PAGE_BLOCK_TAGS, drop=_PAGE_DROP_TAGS, drop_outside=_PAGE_FRAME_TAGS, unless_inside=_CONTENT_TAGS))
    return " ".join(title.split()), "\n".join(line for line in lines if line)


def _kept(tag: Tag) -> bool:
    """這個標籤會不會留在內文裡：上層沒有一定不是內文的標籤，也沒有不在內文裡的頁首頁尾。"""
    for parent in tag.parents:
        if parent.name in _PAGE_DROP_TAGS:
            return False
        if parent.name in _PAGE_FRAME_TAGS and parent.find_parent(_CONTENT_TAGS) is None:
            return False
    return True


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
        except (LookupError, UnicodeDecodeError):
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
