"""來源文章的原文網址與官網公告的圖片網址：這幾種網址全專案只在這裡組。

架構定位：服務層（`services.source_urls`），只依賴標準庫與 bs4；不 import discord（情報搜尋跑在獨立的行程，
  不該為了組一個網址把整個 bot 拖進來）。
  上層：公告與巴哈的轉發、自動建活動、社群稽查、情報搜尋（讀全文、原站網址讀存的那份）、讀圖。下層：無。

介面：
- `official_article_url(article_id)`：官方公告的原文網址；`official_article_id(url)` 反過來，原文網址（手機版也收）→ 公告編號。
- `bahamut_floor_url(board_id, sn)`：巴哈某一樓的網址；`bahamut_page(url)` → `BahamutPage`：巴哈文章的網址是哪個看板的
  哪一樓（Co.php）或哪一串的第 1 頁（C.php）。
- `facebook_post_id(url)`：FB 貼文的網址 → 貼文的識別碼；`ptt_article(url)`：PTT 文章的網址 →（看板, 文章編號）。
  這兩種網址是 scraper 存的原樣，這裡只認不組。
- `official_image_urls(html)`：官網公告 HTML 裡的圖片網址，照出現順序。
- 常數 `OFFICIAL_ARTICLE_URL`、`BAHAMUT_FLOOR_URL`、`OFFICIAL_MEDIA_BASE`、`OFFICIAL_MEDIA_HOSTS`（官方的圖放在哪幾台主機）。

規則：
- 別處不自己寫這些網域，也不自己從公告 HTML 找 `<img>`（守衛擋）。認網址（反過來）也寫在這裡：組網址的格式一改，
  認網址的要跟著改。
- 認網址的四個函式收外人寫的網址（群友貼的、模型交的）：認不得一律回 None、不丟例外；認出來的編號都是有長度上限的
  ASCII 字元（`_ID`、`_FB_ID`、`_PTT_PATH`），數字的編號轉成整數、綁進資料庫的整數欄位都不會出錯。
- 只看主機與路徑對不對，不擋帶帳密、非預設埠、主機前有反斜線的寫法（瀏覽器開的可能是別的網站）：拿認出來的編號去讀
  資料的呼叫端先過 `utils.safe_fetch.public_url`。

例外與決策：
- 巴哈整串的網址（C.php）只認第 1 頁，而且不能帶會改變顯示哪幾樓的參數（`_BAHAMUT_VIEW_PARAMS`）：認出來是要讀
  資料庫存的樓層，存的樓層順序是 scraper 照抓到的連續編的（刪掉的樓不佔號），跟網頁的頁次越後面差越多（長串差到幾百樓），
  第 2 頁起讀到的不是網頁上那一頁，寧可不認、讓呼叫端上網讀。
- 重複的參數取第一個（頁碼例外：有一個不是 1 就不認）：沒有自然出現的寫法，認到的也是同一個看板真的有的那一樓。
- 公告的 HTML 是官方 API 給什麼就存什麼，圖片網址幾乎都是完整的；`//` 開頭補 https、其餘相對寫法補官方媒體站，
  是給少數例外用的。補完仍不是能下載的網址（例如存成內部分享路徑的）照樣回傳，要不要用由呼叫端判斷。
"""
from __future__ import annotations

import re
from typing import NamedTuple, Optional
from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup

OFFICIAL_ARTICLE_URL = "https://wutheringwaves.kurogames.com/zh-tw/main/news/detail/{article_id}"

# Co.php?bsn=…&sn=… 直接跳到那一樓；scraper 存的 C.php?snA=… 只到討論串
BAHAMUT_FLOOR_URL = "https://forum.gamer.com.tw/Co.php?bsn={board_id}&sn={sn}"

# 官網公告內文圖片所在的媒體站：內文寫相對路徑時補上它
OFFICIAL_MEDIA_BASE = "https://hw-media-cdn-mingchao.kurogame.com"

# 官方的圖放在這幾台主機上（官網公告、玩家轉貼的官方圖；照 scraper 資料庫裡實際出現過的列）。讀圖只下載固定名單上的
# 主機：寫成「某個網域底下都算」的話，那個網域只要有一台主機會轉址、或被別人接手，貼文就能讓 bot 連到任何地方。
# dev- 開頭的看名字是測試用的 CDN，但官網公告的內文真的引用它們（11-23 查資料庫：兩台共 21 處，全是 https）；
# 這種主機下線後若留著指向雲端儲存的設定、被別人接手，上面的圖讀出來的字會被當成官方公告的內容（只影響還沒讀過的圖）
OFFICIAL_MEDIA_HOSTS = frozenset({
    "hw-media-cdn-mingchao.kurogame.com", "media-cdn-mingchao.kurogame.com",
    "dev-hw-media-cdn-mingchao.kurogame.com", "dev-media-cdn-mingchao.kurogame.com",
})


def official_article_url(article_id) -> Optional[str]:
    """官方公告原文網址；article_id 缺失時回 None（embed url 傳 None 等同不設）。"""
    if article_id in (None, "", "unknown"):
        return None
    return OFFICIAL_ARTICLE_URL.format(article_id=article_id)


def bahamut_floor_url(board_id, sn) -> Optional[str]:
    """巴哈某一樓的網址；缺 board_id 或 sn 時回 None，由呼叫端退回討論串網址。"""
    if not board_id or not sn:
        return None
    return BAHAMUT_FLOOR_URL.format(board_id=board_id, sn=sn)


def _split(url) -> Optional[tuple[str, str, dict[str, list[str]]]]:
    """（主機（小寫）, 路徑, 查詢參數）；壞網址、不是 http／https 回 None。"""
    try:
        parts = urlsplit(str(url or "").strip())
        host = (parts.hostname or "").lower()
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not host:
        return None
    return host, parts.path, parse_qs(parts.query)


#: 編號（公告、看板、樓層、討論串）：ASCII 數字、最多 12 位（現有的最長 6 位）。`str.isdigit()` 與 `\d` 連上標、圈號、
#: 全形數字都收，`int()` 對其中幾種丟例外；位數不設限的話，19 位以上綁進資料庫的整數欄位會溢位
_ID = r"[0-9]{1,12}"
_ID_ONLY = re.compile(_ID)


def _is_id(value: str) -> bool:
    return _ID_ONLY.fullmatch(value) is not None


_ARTICLE_TEMPLATE = urlsplit(OFFICIAL_ARTICLE_URL.format(article_id="0"))
# 手機版的路徑前面多一段 /m，編號跟桌機版是同一個
_ARTICLE_PATH = re.compile(r"(?:/m)?" + re.escape(_ARTICLE_TEMPLATE.path[:-1]) + rf"({_ID})/?")


def official_article_id(url) -> Optional[str]:
    """官方公告的原文網址（`official_article_url` 那種與手機版的 `/m/…`，可以帶查詢參數與 #）→ 公告編號；別的網址回 None。
    只認 `OFFICIAL_ARTICLE_URL` 的那個語言版：別的語言版同一個編號是別種語言寫的。"""
    split = _split(url)
    if split is None or split[0] != _ARTICLE_TEMPLATE.hostname:
        return None
    match = _ARTICLE_PATH.fullmatch(split[1])
    return match.group(1) if match else None


class BahamutPage(NamedTuple):
    """巴哈文章的一頁：單一樓層（`sn`，Co.php）或整串的第 1 頁（`thread_id` 是 C.php 的 snA）。"""
    board_id: str
    sn: Optional[str] = None
    thread_id: Optional[str] = None


_BAHAMUT_HOST = urlsplit(BAHAMUT_FLOOR_URL).hostname
#: 手機版的論壇在另一台主機、路徑前面多一段 /forum
_BAHAMUT_MOBILE_HOST = "m.gamer.com.tw"
#: C.php 帶這幾個參數（有值）時，網頁顯示的不是從頭數的那一頁：跳到最後一頁、跳到某一樓、只看某個人的樓
_BAHAMUT_VIEW_PARAMS = ("last", "to", "s_author")


def bahamut_page(url) -> Optional[BahamutPage]:
    """巴哈文章的網址 → `BahamutPage`：`Co.php?bsn=&sn=`（`bahamut_floor_url` 那種；手機版的單樓寫成 `snB=`）是一樓、
    `C.php?bsn=&snA=`（scraper 存的那種）是整串的第 1 頁；手機版的主機也收。整串只認第 1 頁（`page` 缺、空、1）：第 2 頁起、
    帶 `_BAHAMUT_VIEW_PARAMS` 的回 None（理由在模組說明）。看板或編號不是 `_ID`、別的網址回 None。"""
    split = _split(url)
    if split is None:
        return None
    host, path, query = split
    prefix = {_BAHAMUT_HOST: "", _BAHAMUT_MOBILE_HOST: "/forum"}.get(host)
    if prefix is None:
        return None
    # `parse_qs` 不留空值：參數在 `query` 裡就是有值
    first = {key: values[0] for key, values in query.items()}
    board = first.get("bsn", "")
    if not _is_id(board):
        return None
    if path == f"{prefix}/Co.php":
        sn = first.get("sn") or first.get("snB", "")
        return BahamutPage(board, sn=sn) if _is_id(sn) else None
    if path == f"{prefix}/C.php":
        thread = first.get("snA", "")
        first_page = (all(page == "1" for page in query.get("page", ()))
                      and not any(key in query for key in _BAHAMUT_VIEW_PARAMS))
        if _is_id(thread) and first_page:
            return BahamutPage(board, thread_id=thread)
    return None


#: FB 貼文的識別碼：pfbid 開頭的英數字或一串數字（現有的最長 72 個字）
_FB_ID = re.compile(r"[0-9A-Za-z]{1,200}")


def facebook_post_id(url) -> Optional[str]:
    """FB 貼文的網址 → 貼文的識別碼：`/<粉專>/posts/…/<識別碼>` 的最後一段（pfbid 開頭的或數字），或 `story_fbid=`。
    同一篇有好幾種網址（scraper 存的 `url` 與 `pfbid_url`、手機版、帶追蹤參數的），識別碼都一樣；別的網址、識別碼不是
    `_FB_ID` 的回 None。"""
    split = _split(url)
    if split is None or not (split[0] == "facebook.com" or split[0].endswith(".facebook.com")):
        return None
    _host, path, query = split
    segments = [seg for seg in path.split("/") if seg]
    post_id = (query.get("story_fbid") or [""])[0] or (
        segments[-1] if len(segments) >= 3 and segments[1] == "posts" else "")
    return post_id if _FB_ID.fullmatch(post_id) else None


# 看板是 ASCII 的英數字、底線、連字號；文章編號是 M.<發文時刻的秒數>.A.<十六進位>
_PTT_PATH = re.compile(r"/bbs/([0-9A-Za-z_-]{1,32})/(M\.[0-9]{1,12}\.A\.[0-9A-Fa-f]{1,8})\.html")


def ptt_article(url) -> Optional[tuple[str, str]]:
    """PTT 文章的網址（`https://www.ptt.cc/bbs/<看板>/<文章編號>.html`）→（看板, 文章編號）；別的網址回 None。"""
    split = _split(url)
    match = _PTT_PATH.fullmatch(split[1]) if split is not None and split[0] in ("www.ptt.cc", "ptt.cc") else None
    return (match.group(1), match.group(2)) if match else None


def official_image_urls(html: Optional[str]) -> list[str]:
    """官網公告 HTML 裡每個 `<img>` 的網址，照出現順序；沒有 src 的略過，相對路徑補成完整網址。"""
    if not html:
        return []
    urls: list[str] = []
    for img in BeautifulSoup(html, "html.parser").find_all("img"):
        src = img.get("src")
        if not src:
            continue
        if src.startswith("//"):
            src = "https:" + src
        elif src.startswith("/"):
            src = OFFICIAL_MEDIA_BASE + src
        elif not src.startswith("http"):
            src = f"{OFFICIAL_MEDIA_BASE}/" + src.lstrip("/")
        urls.append(src)
    return urls
