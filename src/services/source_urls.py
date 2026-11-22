"""來源文章的原文網址與官網公告的圖片網址：這幾種網址全專案只在這裡組。

架構定位：服務層（`services.source_urls`），只依賴標準庫與 bs4；不 import discord（情報搜尋跑在獨立的行程，
  不該為了組一個網址把整個 bot 拖進來）。
  上層：公告與巴哈的轉發、自動建活動、社群稽查、情報搜尋、讀圖。下層：無。

介面：
- `official_article_url(article_id)`：官方公告的原文網址。
- `bahamut_floor_url(board_id, sn)`：巴哈某一樓的網址。
- `official_image_urls(html)`：官網公告 HTML 裡的圖片網址，照出現順序。
- 常數 `OFFICIAL_ARTICLE_URL`、`BAHAMUT_FLOOR_URL`、`OFFICIAL_MEDIA_BASE`、`OFFICIAL_MEDIA_HOSTS`（官方的圖放在哪幾台主機）。

規則：
- 別處不自己寫這些網域，也不自己從公告 HTML 找 `<img>`（守衛擋）。

例外與決策：
- 公告的 HTML 是官方 API 給什麼就存什麼，圖片網址幾乎都是完整的；`//` 開頭補 https、其餘相對寫法補官方媒體站，
  是給少數例外用的。補完仍不是能下載的網址（例如存成內部分享路徑的）照樣回傳，要不要用由呼叫端判斷。
"""
from __future__ import annotations

from typing import Optional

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
