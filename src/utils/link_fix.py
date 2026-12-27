"""挑出要轉貼的 X 多圖、影片與 bilibili 影片，並先確認替代網址真的做得出預覽。

架構定位：基礎層（`utils`），只用標準庫、aiohttp、`utils.safe_fetch` 與 `utils.owner_alerts`，不碰 Discord。
  - 上層（誰呼叫）：轉貼流程 `services.relay.link_repost`（挑網址、組轉貼內文）；給模型看 X 貼文的
    `llm.preprocess.tweet_context`（`fetch_tweet`、`tweet_ids`）；收圖的 `llm.preprocess.vision_image`
    （`TWEET_LINK_RE` 認出 X 貼文的嵌入）；組聊天行的 `llm.preprocess.chat_line`（`is_repost_text` 認出自動轉貼、
    `TWEET_LINK_RE` 在等預覽時跳過 X 連結）；狀態面板 `commands.admin_status`（`lookup_health`、`probe_lookup`）。
  - 下層（呼叫誰）：X 的 syndication CDN（查貼文類型）、替代網址本身（預檢）、`utils.owner_alerts`（查詢連續問不到時通知群主）。

介面：
- `RULES`：每個平台一條 `LinkRule`（認哪種網址、換成哪些替代網址、轉之前的判斷 `Verdict`：不轉、轉、限制級）。
- `find_fixable_links(content)`：訊息裡可以轉的連結與它們的替代網址（純字串，不連網）。
- `select_fixed_links(content, session=None)` → `LinkSelection`：預檢過的替代網址、拿不到的限制級原網址、要逐張下載的多圖貼文。
- `repost_text(fixed)`：轉貼訊息的內文（原連結在暴雷裡就照包 `||`）。
- `is_repost_text(text)`、`is_photo_repost_text(text)`：認出替代網址與圖片附件回覆的來源文字。
- `tweet_media(data)`：轉貼與模型共用的影片、動圖和照片清單。
- `probe_preview(session, url)`：用 Discord 爬蟲的身分抓一次，做不做得出影片或圖片預覽（頁面標籤或 Mastodon 相容 API）。
- `fetch_tweet(session, tweet_id)`、`tweet_ids(text)`：查 X 貼文；查詢要帶的 `get_token(tweet_id)`、
  `tweet_signature(tweet_id)`。
- `lookup_health()` → `LookupHealth`：查詢最近問不問得到（只讀記下的）；`probe_lookup()`：實際問一篇固定的公開貼文
  （狀態面板的重測）；`ALERT_KIND`、`ALERT_KEY`、`LOOKUP_ALERT_AFTER`：通知群主的種類、key 與門檻；
  `reset_lookup_health()`：清掉記下的現況（測試用）。

規則：
- 流程不分平台：認網址、組替代網址、轉之前的判斷、預檢、認自動轉貼都照 `RULES` 跑。加一個平台＝加一條 `LinkRule`
  （加測試）；認自動轉貼的網域清單從各條規則的替代網址組出來，不另外維護。
- X 只轉 `/status/<id>` 的貼文，影片（含 GIF）或查詢服務問不到時用替代網址。一般純多圖用原圖附件，
  單張與指定某一張的網址留原預覽。確定不存在（404、有說明文字的 tombstone）不轉。
- X 的限制級貼文（tombstone 是空的）不論影片或圖都交給預檢：Discord 原生預覽只有一行「需要登入」。轉貼標
  `FixedLink.restricted`、做不出預覽的放進 `LinkSelection.restricted_unavailable`；這一層不知道頻道，包不包暴雷、
  要不要跟群友講由呼叫端決定。
- bilibili 只轉 `bilibili.com/video/BV…`（www.、m.、/en/ 這類語言路徑都認）；短網址 b23.tv 不轉。保留分 P（`p`）與
  時間點（`t`），其他追蹤參數拿掉；不加語言前綴（vxbilibili 已經把標題轉成繁體）。
- 已經是替代網域的連結不轉（各條規則的正規式要求 `https://` 後面直接接原網域）。
- 替代網址依序預檢，第一個過的才用；全部不過就不轉，群友保留 Discord 原生的預覽。

例外與決策：
- 查類型走 X 自家的 syndication CDN（免金鑰）；顯示走 fixupx，預檢不過才換 vxtwitter。
  查詢逾時、5xx、被拒（4xx）、怪回應照轉（fail-open），反正還有預檢把關。
- 查詢照 X 官方嵌入頁的請求送：查詢參數帶 token 與照貼文編號算的簽章，標頭的來源寫嵌入頁的網域；不帶簽章回 403。
  這不是公開給程式用的介面，X 換規則時所有貼文會一起查不到；被拒記 WARNING。
- 查詢整個壞掉時每一篇都照轉、不出錯，只記 log 沒人會發現：上一次問到確定答案（有內容、限制級、不存在）之後，
  連續 `LOOKUP_ALERT_AFTER` 篇不同的貼文問不到就通知群主，再問到一篇就重算、講一行恢復了。同一篇重複問只算一篇
  （插話每一輪都會再問），WARNING 也只記第一次。警報只在跨過門檻時發一次、不每小時重送：之後的現況看狀態面板。
- fixupx 的頁面標籤只有標題，影片放在 Mastodon 相容的 API：頁面上的 `application/activity+json` 連結指出貼文 id，
  Discord 讀的是 `/api/v1/statuses/<id>` 的 `media_attachments`。預檢照 Discord 的讀法，標籤沒有就讀那份。
- bilibili 自家 API 對伺服器回 412（風控），不能先查；`/video/BV…` 一定是影片，只靠預檢。
- 預檢帶 Discordbot 的 UA：這些服務看 UA 決定回預覽頁還是轉址到原站。逾時、非 200 當成做不出預覽——
  轉了卻沒預覽、原預覽又被壓掉，群友就什麼都看不到。
- 預檢走 `utils.safe_fetch.fetch`：替代網址的主機是程式組的，但轉址的目標、頁面上指的 API 網址是對方給的，
  每一跳都要重新檢查、只連公開網路。不給 session 時自開的也是 `public_only_session`。
- 查 X 貼文要自己帶 UA：`public_only_session` 不帶，syndication CDN 對不帶 UA 的請求回 400。帶 aiohttp 預設的那串
  （syndication CDN 收這串）。
- token 與簽章的演算法移植自 vercel/react-tweet，要跟 JS 算出來的整串相同，錯一個字就被拒。JS 把數字轉成字串的
  規則跟 Python 不同，各寫成一個小函式（`_js_number`、`_js_string`、`_js_fixed2`、`_js_radix36`），不用內建的轉法。
"""

import asyncio
import functools
import json
import logging
import math
import re
import time
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from enum import Enum
from typing import Any, Awaitable, Callable, Iterable, NamedTuple
from urllib.parse import parse_qsl, urlencode, urlsplit

from utils import owner_alerts
from utils.safe_fetch import fetch, public_only_session

logger = logging.getLogger(__name__)

# 只比對貼文連結（含 /status/<id>），個人首頁、搜尋這類轉了也沒意義。涵蓋 x.com 與 twitter.com（含 www./mobile.）。
TWITTER_STATUS_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x|twitter)\.com/"
    r"(?P<path>(?P<user>[A-Za-z0-9_]+)/status/(?P<id>\d+)(?P<part>/(?:photo|video)/\d+)?)"
    r"(?P<query>\?[^\s|]*)?",
    re.IGNORECASE,
)

# bilibili 影片頁：www.／m.、語言路徑（/en/、/ja/、/zh-tw/）都認；`https://` 後面要直接接 bilibili.com，vxbilibili 不會中。
BILIBILI_VIDEO_RE = re.compile(
    r"https?://(?:(?:www|m)\.)?bilibili\.com/(?:[a-z]{2}(?:-[a-z]{2,4})?/)?video/(?P<bv>BV[0-9A-Za-z]{10})/?"
    r"(?P<query>\?[^\s|]*)?",
    re.IGNORECASE,
)

#: bilibili 網址裡要留下來的參數：分 P、時間點
_BILIBILI_KEEP_PARAMS = ("p", "t")

# 認得的貼文連結（給展開內容用）：x.com／twitter.com 本身，加上 fixupx 這類嵌入服務改寫後的網址——
# bot 自己轉貼的就是替代網域，群友回覆它時要從這裡認出是哪一篇。
TWEET_LINK_RE = re.compile(
    r"https?://(?:www\.|mobile\.)?(?:x|twitter|fixupx|fxtwitter|vxtwitter|fixvx)\.com/"
    r"[A-Za-z0-9_]+/status/(?P<id>\d+)",
    re.IGNORECASE,
)

#: Discord 不替尖括號裡的網址長預覽。
WRAPPED_URL_RE = re.compile(r"<https?://[^\s>]+>", re.IGNORECASE)
_SPOILER_RE = re.compile(r"\|\|(.+?)\|\|", re.DOTALL)

# Twitter 自家 syndication CDN（查類型用，免金鑰）。
_SYNDICATION_URL = "https://cdn.syndication.twimg.com/tweet-result"
_SYNDICATION_TIMEOUT = 8  # 秒；查不到就走 fail-open，不要卡太久
#: 查詢要帶的來源：X 官方嵌入頁的網域，查詢服務只收它
_EMBED_ORIGIN = "https://platform.twitter.com"
#: 查詢被拒時 log 記回應開頭這麼多
_REFUSAL_HEAD_BYTES = 200

#: 查詢連續問不到時群主通知的種類與 key（狀態面板「X 貼文查詢」那一項）
ALERT_KIND = "tweet_lookup"
ALERT_KEY = "lookup"
#: 連續幾篇不同的貼文問不到才通知群主：一兩篇可能是那幾篇自己的問題
LOOKUP_ALERT_AFTER = 3
#: 重測時問的那一篇：很早的公開貼文，一直都在
PROBE_TWEET_ID = "20"
#: 問不到的貼文最多記幾篇（只拿來認「這一篇問過了」；篇數另外算）
_FAILED_KEEP = 200
#: 記時刻用的時鐘（測試換掉）
_now = time.time

#: 預檢用的 UA：跟 Discord 抓預覽時一樣，替代服務才會回預覽頁
DISCORDBOT_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
_PROBE_HEADERS = {"User-Agent": DISCORDBOT_UA}
_PROBE_TIMEOUT = 8  # 秒；Discord 自己抓預覽也不會等太久，太慢的服務當成做不出來
#: 預覽標籤都在 <head>，只讀開頭這麼多
_PROBE_MAX_BYTES = 256 * 1024
#: 有這些標籤之一（內容不是空的）才算做得出影片或圖片預覽；只有標題的不算
_MEDIA_META_KEYS = frozenset({
    "og:video", "og:video:url", "og:video:secure_url", "twitter:player:stream",
    "og:image", "og:image:url", "og:image:secure_url", "twitter:image",
})
_META_TAG_RE = re.compile(r"<meta\b[^>]*>", re.IGNORECASE)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_STATUS_ID_RE = re.compile(r"/statuses/([A-Za-z0-9]+)")
_ATTR_RE = re.compile(r"""([a-zA-Z:_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)')""")

_BASE36 = "0123456789abcdefghijklmnopqrstuvwxyz"
_U32 = 0xFFFFFFFF
#: `_js_number` 收的寫法：不帶正負號與指數的十進位，小數點前後至少一邊有數字
_JS_DECIMAL_RE = re.compile(r"[0-9]+\.?[0-9]*|\.[0-9]+")
#: JS 物件裡算整數索引的鍵（列舉時排在最前面）
_JS_INDEX_RE = re.compile(r"0|[1-9][0-9]*")


@dataclass(frozen=True)
class PhotoPost:
    """一篇貼文的圖片要一起送，缺圖時整篇退回替代網址。"""

    source: str
    urls: tuple[str, ...]
    spoiler: bool
    fallback: str


class Verdict(Enum):
    """`LinkRule.should_fix` 的判斷：不轉、轉、限制級（轉，但呼叫端要另外處理）。"""

    SKIP = "skip"
    FIX = "fix"
    RESTRICTED = "restricted"


@dataclass(frozen=True)
class LinkRule:
    """一個平台的轉址規則。平台之間只差這幾樣，流程照 `RULES` 跑。

    - `pattern`：認原網址的正規式（命名群組給 `targets` 用）。
    - `targets`：替代網址的範本（`str.format`），依序預檢、第一個做得出預覽的才用。
    - `fields`：範本要的值；不給就用正規式的命名群組（沒對到的當空字串）。
    - `should_fix`：轉之前的額外判斷（會連網），回 `Verdict` 或 `PhotoPost`；不給就是都轉。
    """

    name: str
    pattern: re.Pattern[str]
    targets: tuple[str, ...]
    fields: Callable[[re.Match[str]], dict[str, str]] | None = None
    should_fix: Callable[[Any, "FixableLink"], Awaitable[Verdict | PhotoPost]] | None = None

    def candidates(self, match: re.Match[str]) -> tuple[str, ...]:
        values = self.fields(match) if self.fields else {k: v or "" for k, v in match.groupdict().items()}
        return tuple(t.format(**values) for t in self.targets)

    def hosts(self) -> tuple[str, ...]:
        """替代網址的網域（不含 www.），認自動轉貼用。"""
        return tuple(urlsplit(t).netloc.removeprefix("www.") for t in self.targets)


@dataclass(frozen=True)
class FixableLink:
    """訊息裡一個可以轉的連結。"""

    rule: LinkRule
    match: re.Match[str]
    candidates: tuple[str, ...]   # 依序預檢的替代網址
    spoiler: bool                 # 原連結在 `||…||` 裡
    wrapped: bool = False         # 群友用尖括號關掉預覽


@dataclass(frozen=True)
class FixedLink:
    """預檢過、要轉貼出去的替代網址。"""

    url: str
    spoiler: bool
    restricted: bool = False      # 限制級貼文：呼叫端照頻道決定包不包暴雷


@dataclass(frozen=True)
class LinkSelection:
    """`select_fixed_links` 的結果：要轉貼的，與替代網址都做不出預覽的限制級原網址（群友什麼都看不到，要跟他講）。"""

    fixed: tuple[FixedLink, ...] = ()
    restricted_unavailable: tuple[str, ...] = ()
    photos: tuple[PhotoPost, ...] = ()
    keep_preview: bool = False


def _js_number(text: str) -> float:
    """JS 的 `Number(字串)`。只收簽章會餵進來的寫法：空字串是 0、不帶正負號與指數的十進位，其他都是 NaN。"""
    if text == "":
        return 0.0
    return float(text) if _JS_DECIMAL_RE.fullmatch(text) else math.nan


def _js_string(value: float) -> str:
    """JS 的 `String(數字)`：最短能還原的有效數字，1e21 以上（與小於 1e-6）才用指數寫法。"""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    # repr 給的就是最短能還原的有效數字；point 是小數點的位置（值＝0.digits × 10^point）
    shortest = Decimal(repr(abs(value))).as_tuple()
    digits = "".join(map(str, shortest.digits))
    point = len(digits) + int(shortest.exponent)
    digits = digits.rstrip("0")
    if len(digits) <= point <= 21:
        return sign + digits + "0" * (point - len(digits))
    if 0 < point <= 21:
        return f"{sign}{digits[:point]}.{digits[point:]}"
    if -6 < point <= 0:
        return f"{sign}0.{'0' * -point}{digits}"
    exponent = point - 1
    mantissa = digits[0] + (f".{digits[1:]}" if len(digits) > 1 else "")
    return f"{sign}{mantissa}e{'+' if exponent >= 0 else '-'}{abs(exponent)}"


def _js_fixed2(value: float) -> str:
    """JS 的 `數字.toFixed(2)`：照浮點數的精確值四捨五入到小數兩位（不是照印出來的十進位）。"""
    return format(Decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _js_radix36(value: float) -> str:
    """JS 的 `數字.toString(36)`，照 V8 的做法：小數只算到剛好能還原這個浮點數的位數，最後一位四捨五入、會往前進位。"""
    if math.isnan(value):
        return "NaN"
    if math.isinf(value):
        return "Infinity" if value > 0 else "-Infinity"
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    value = abs(value)
    integer = float(math.floor(value))
    fraction = value - integer
    # 離下一個浮點數的一半：小數算到比它小就停
    delta = max(0.5 * (math.nextafter(value, math.inf) - value), math.nextafter(0.0, math.inf))
    places: list[int] = []
    if fraction >= delta:
        while True:
            fraction *= 36
            delta *= 36
            digit = int(fraction)
            places.append(digit)
            fraction -= digit
            if (fraction > 0.5 or (fraction == 0.5 and digit & 1)) and fraction + delta > 1:
                # 進位：最後一位加一；是 z 就拿掉、再進前一位，一路進到小數點就加到整數
                while places:
                    last = places.pop()
                    if last + 1 < 36:
                        places.append(last + 1)
                        break
                else:
                    integer += 1
                break
            if fraction < delta:
                break
    whole = ""
    # 除以 36 之後還超過浮點數能精確表示的整數（2**53）：那一位 V8 補 0
    while integer >= 2 ** 53 * 36:
        integer /= 36
        whole = "0" + whole
    while True:
        remainder = math.fmod(integer, 36)
        whole = _BASE36[int(remainder)] + whole
        integer = (integer - remainder) / 36
        if integer <= 0:
            break
    return sign + whole + ("." + "".join(_BASE36[d] for d in places) if places else "")


def get_token(tweet_id: str) -> str:
    """查詢要帶的 token，照 vercel/react-tweet 的 getToken：(id / 1e15 × π) 轉成 36 進位，再拿掉所有的 0 與小數點。
    純計算、免金鑰、同一個 id 永遠算出同一個 token。
    """
    return re.sub(r"(0+|\.)", "", _js_radix36(_js_number(tweet_id) / 1e15 * math.pi))


def tweet_signature(tweet_id: str) -> dict[str, str]:
    """查詢要多帶的幾組參數（名稱 → 值），照貼文編號算；照 vercel/react-tweet 的 getSignature 逐步移植。

    位元運算在 JS 是 32 位元的，這裡每一步取 2**32 的餘數；每叫一次 `rand` 用掉一個亂數，呼叫的順序不能換。
    """
    seed = 9
    for char in tweet_id:
        seed = ((seed ^ ord(char)) * 9 ** 9) & _U32
    seed ^= seed >> 9

    def rand() -> float:
        nonlocal seed
        seed = (seed + 0x6D2B79F5) & _U32
        h = seed
        h = ((h ^ (h >> 15)) * (h | 1)) & _U32
        h ^= (h + (h ^ (h >> 7)) * (h | 61)) & _U32
        return ((h ^ (h >> 14)) & _U32) / 2 ** 32

    def byte() -> int:
        return math.floor(rand() * 256)

    def between(low: int, high: int) -> float:
        return _js_number(_js_fixed2(byte() * (high - low) / 255 + low))

    number = _js_number(tweet_id)
    params: dict[str, str] = {}
    index = 0
    while index < between(4, 10):       # 每一圈都重算上限，各用掉一個亂數
        name = _js_radix36(rand())[2:8]
        product = _js_string(number * byte())
        digits = product[-int(between(7, 15)):].split("e")[0] or "-1"
        reversed_digits = digits[::-1].replace("0", "")
        params[name] = _js_radix36(_js_number(reversed_digits) * math.pi).replace(".", "8", 1)
        index += 1
    # JS 物件列舉時整數索引的鍵先照數值排，其餘照寫入的順序；查詢參數照這個順序送
    indexes = sorted((name for name in params if _JS_INDEX_RE.fullmatch(name)), key=int)
    return {name: params[name] for name in (*indexes, *(name for name in params if name not in indexes))}


def _spoiler_spans(content: str) -> list[tuple[int, int]]:
    return [(m.start(1), m.end(1)) for m in _SPOILER_RE.finditer(content)]


def _bilibili_fields(match: re.Match[str]) -> dict[str, str]:
    """只留分 P 與時間點，其他（spm_id_from、vd_source、trackid、share_*）都是追蹤用的。"""
    kept = [(k, v) for k, v in parse_qsl((match.group("query") or "").lstrip("?")) if k in _BILIBILI_KEEP_PARAMS]
    return {"bv": match.group("bv"), "query": f"?{urlencode(kept)}" if kept else ""}


class TweetMedia(NamedTuple):
    video: dict | None
    photo_urls: tuple[str, ...]
    only_photos: bool


def tweet_media(data: dict) -> TweetMedia:
    """影片含動圖，混合貼文優先按影片處理。缺網址的照片保留位置，少一張也不能當成已經齊了。"""
    media = data.get("mediaDetails") or []
    if not isinstance(media, list):
        media = []
    items = [m for m in media if isinstance(m, dict)]
    video = next((m for m in items if m.get("type") in ("video", "animated_gif")), None)
    if video is None and data.get("video"):
        video = {"type": "video"}
    photos = tuple(url if isinstance(url, str) else "" for url in
                   (m.get("media_url_https") for m in items if m.get("type") == "photo"))
    return TweetMedia(video, photos, bool(photos) and len(photos) == len(media) and video is None)


_PHOTO_URL = re.compile(r"https://pbs\.twimg\.com/media/[\w-]+(?:\.\w+)?(?:\?[\w=&.-]+)?", re.ASCII)


def is_photo_url(url: str) -> bool:
    """只抓 X 的貼文圖，連同每次轉址都檢查完整網址。"""
    return _PHOTO_URL.fullmatch(url) is not None


def _original_photo(url: str) -> str:
    """圖床預設會縮小，保留格式參數、指定原尺寸。網址陌生就交給整篇備援。"""
    if not is_photo_url(url):
        return ""
    parts = urlsplit(url)
    params = dict(parse_qsl(parts.query))
    params["name"] = "orig"
    return parts._replace(query=urlencode(params)).geturl()


async def _judge_tweet(session, link: FixableLink) -> Verdict | PhotoPost:
    match = link.match
    status, data = await fetch_tweet(session, match.group("id"))
    if status == "unknown" and (link.wrapped or (match.group("part") or "").lower().startswith("/photo/")):
        return Verdict.SKIP
    if status == "restricted":
        return Verdict.RESTRICTED
    if not data:
        return Verdict.FIX if status == "unknown" else Verdict.SKIP
    media = tweet_media(data)
    if media.video:
        return Verdict.FIX
    if not media.only_photos or len(media.photo_urls) < 2 or match.group("part") or link.wrapped:
        return Verdict.SKIP
    if data.get("possibly_sensitive"):
        return Verdict.RESTRICTED
    urls = tuple(_original_photo(url) for url in media.photo_urls)
    return PhotoPost(f"https://x.com/{match.group('path')}", urls, link.spoiler, link.candidates[0])


RULES: tuple[LinkRule, ...] = (
    # 範本只用 path：追蹤用的 query string 拿掉，連結比較乾淨，也不影響預覽
    LinkRule("x", TWITTER_STATUS_RE, ("https://fixupx.com/{path}", "https://vxtwitter.com/{path}"),
             should_fix=_judge_tweet),
    LinkRule("bilibili", BILIBILI_VIDEO_RE, ("https://www.vxbilibili.com/video/{bv}{query}",),
             fields=_bilibili_fields),
)



@functools.lru_cache(maxsize=4)
def _repost_url_re(rules: tuple[LinkRule, ...]) -> re.Pattern[str]:
    """bot 的自動轉貼只會用到這些網域：從規則表組出來，加平台時不用另外記。"""
    hosts = "|".join(re.escape(h) for rule in rules for h in rule.hosts())
    return re.compile(rf"https?://(?:www\.)?(?:{hosts})/\S+", re.IGNORECASE)


def find_fixable_links(content: str) -> list[FixableLink]:
    """訊息裡可以轉的連結，照出現順序、同一個替代網址只算一次。純字串處理，不連網。"""
    if not content:
        return []
    spans = _spoiler_spans(content)
    wrapped = {m.start() + 1 for m in WRAPPED_URL_RE.finditer(content)}

    def in_spoiler(pos: int) -> bool:
        return any(start <= pos < end for start, end in spans)

    found: list[tuple[int, FixableLink]] = []
    for rule in RULES:
        for m in rule.pattern.finditer(content):
            found.append((m.start(), FixableLink(rule, m, rule.candidates(m), in_spoiler(m.start()), m.start() in wrapped)))

    out: dict[str, FixableLink] = {}
    for _pos, link in sorted(found, key=lambda item: item[0]):
        key = link.candidates[0]
        # 同一篇還有一個沒包尖括號的網址，照那個網址的暴雷設定轉。
        if key not in out or (out[key].wrapped and not link.wrapped):
            out[key] = link
    return list(out.values())


def repost_text(fixed: Iterable[FixedLink]) -> str:
    """轉貼訊息的內文：一行一個網址；原連結在暴雷裡就照包 `||`，不然會把群友遮起來的東西直接秀出來。"""
    return "\n".join(f"||{f.url}||" if f.spoiler else f.url for f in fixed)


def is_repost_text(text: str) -> bool:
    """這段文字是不是只有替代網址（暴雷的 `||` 不算內容）——bot 的自動轉貼就長這樣。"""
    tokens = (text or "").replace("||", " ").split()
    pattern = _repost_url_re(RULES)
    return bool(tokens) and all(pattern.fullmatch(t) for t in tokens)


def is_photo_repost_text(text: str) -> bool:
    """附件回覆只寫尖括號包住的 X 原文網址，避免 Discord 又嵌入一張合併圖。"""
    if spoiler := _SPOILER_RE.fullmatch(text):
        text = spoiler.group(1)
    if not text.startswith("<https://x.com/") or not text.endswith(">"):
        return False
    match = TWITTER_STATUS_RE.fullmatch(text[1:-1])
    return bool(match and not match.group("part") and not match.group("query"))


def has_media_meta(html: str) -> bool:
    """頁面上有沒有影片或圖片的預覽標籤（`property=` 與 `name=` 兩種寫法都認，vxtwitter 用 `name=`）。"""
    for tag in _META_TAG_RE.findall(html or ""):
        attrs = {name.lower(): (dq or sq) for name, dq, sq in _ATTR_RE.findall(tag)}
        key = (attrs.get("property") or attrs.get("name") or "").lower()
        if key in _MEDIA_META_KEYS and (attrs.get("content") or "").strip():
            return True
    return False


def status_api_url(html: str) -> str | None:
    """頁面上的 `application/activity+json` 連結 → 同一站的 Mastodon 相容 API（`/api/v1/statuses/<id>`）；沒有回 None。"""
    for tag in _LINK_TAG_RE.findall(html or ""):
        attrs = {name.lower(): (dq or sq) for name, dq, sq in _ATTR_RE.findall(tag)}
        if (attrs.get("rel") or "").lower() != "alternate" or (attrs.get("type") or "").lower() != "application/activity+json":
            continue
        href = attrs.get("href") or ""
        try:
            parts = urlsplit(href)
        except ValueError:      # 頁面是對方寫的：壞網址當成沒有這個連結
            continue
        found = _STATUS_ID_RE.search(parts.path)
        if parts.scheme in ("http", "https") and parts.netloc and found:
            return f"{parts.scheme}://{parts.netloc}/api/v1/statuses/{found.group(1)}"
    return None


async def _status_has_media(session, api_url: str, *, photos: int = 0) -> bool:
    got = await fetch(session, api_url, max_bytes=_PROBE_MAX_BYTES, timeout=_PROBE_TIMEOUT, headers=_PROBE_HEADERS)
    if got.data is None:
        logger.info("預檢讀 %s 失敗：%s", api_url, got.reason)
        return False
    try:
        data = json.loads(got.data)
    except ValueError:
        return False
    attachments = data.get("media_attachments") if isinstance(data, dict) else None
    if not isinstance(attachments, list):   # 回應是對方給的：格式不對就當沒有
        return False
    if photos:
        urls = {a["url"] for a in attachments if isinstance(a, dict) and a.get("type") == "image"
                and isinstance(a.get("url"), str) and a["url"]}
        return len(urls) == photos
    return any(isinstance(a, dict) and a.get("url") for a in attachments)


async def probe_preview(session, url: str, *, photos: int = 0) -> bool:
    """用 Discord 爬蟲的身分抓一次替代網址，看做不做得出影片或圖片預覽。逾時、非 200、連不上都算做不出來。

    先看頁面標籤（vxtwitter、vxbilibili）；沒有就照頁面上的 activity+json 連結讀 Mastodon 相容 API（fixupx）。
    """
    got = await fetch(session, url, max_bytes=_PROBE_MAX_BYTES, timeout=_PROBE_TIMEOUT, headers=_PROBE_HEADERS,
                      truncate=True)
    if got.data is None:
        logger.info("預檢 %s 失敗，當成做不出預覽：%s", url, got.reason)
        return False
    html = got.data.decode("utf-8", errors="replace")
    if not photos and has_media_meta(html):
        return True
    api_url = status_api_url(html)
    if api_url and await _status_has_media(session, api_url, photos=photos):
        return True
    logger.info("預檢 %s 沒有影片或圖片，當成做不出預覽", url)
    return False


def tweet_ids(text: str) -> list[str]:
    """給模型展開的貼文 id，照順序去重。原文與自動轉貼裡被遮住的網址都不展開。"""
    visible = _SPOILER_RE.sub(" ", text or "")
    return list(dict.fromkeys(m.group("id") for m in TWEET_LINK_RE.finditer(visible)))


class _Lookup(NamedTuple):
    """問一次查詢服務的結果。`reason` 只在問不到（unknown）時有字，給群主看；`detail` 是多記進 log 的細節。"""

    status: str
    data: dict | None = None
    reason: str = ""
    detail: str = ""


@dataclass(frozen=True)
class LookupHealth:
    """查詢服務的現況：上一次問到確定答案之後，有幾篇問不到。"""

    asked: bool = False                  # 這個行程問過貼文沒
    failed: int = 0                      # 問不到的有幾篇（同一篇只算一次）
    reason: str = ""                     # 最後一次問不到的原因
    failed_since: float | None = None    # 這一串問不到從什麼時候開始
    answered_at: float | None = None     # 最近一次問到確定答案的時刻


_health = LookupHealth()
#: 上一次問到確定答案之後問不到的貼文（認「這一篇問過了」）；只在 event loop 上讀寫
_failed_ids: dict[str, None] = {}


def lookup_health() -> LookupHealth:
    """查詢服務的現況；只讀記下的，不連網。"""
    return _health


def reset_lookup_health() -> None:
    """清掉記下的現況（測試用）。"""
    global _health
    _health = LookupHealth()
    _failed_ids.clear()


def _alert_text(health: LookupHealth) -> str:
    # 明確被拒是簽章或來源不被接受；其他（逾時、5xx、被限流、怪回應）多半自己會好
    refused = health.reason.startswith("HTTP 4") and health.reason != "HTTP 429"
    cause = ("多半是 X 改了查詢的規則，要更新簽章的算法（utils/link_fix.py 的 tweet_signature）。" if refused
             else "多半是網路或 X 那邊一時的問題，問得到之後會再通知。")
    return (f"X 貼文查詢連續 {health.failed} 篇查不到，最後一次的原因：{health.reason}。"
            "查不到的期間認不出限制級貼文，一般頻道的轉貼不會包暴雷；模型看不到貼文內容，只看到連結。" + cause)


def _recovered_text(before: LookupHealth) -> str:
    was = f"；之前連續 {before.failed} 篇查不到（最後一次：{before.reason}）" if before.failed else ""
    return f"X 貼文查詢恢復了，剛剛有一篇問到了{was}。"


def _note_lookup(tweet_id: str, result: _Lookup, *, announce: bool = True) -> None:
    """記這一次問到沒：問不到的累計到門檻就通知群主，問到確定答案就重算、警報還在的話講一行恢復了
    （`announce=False` 不講：重測的人自己看得到結果）。"""
    global _health
    if result.status != "unknown":
        before = _health
        _health = LookupHealth(asked=True, answered_at=_now())
        _failed_ids.clear()
        if announce and owner_alerts.is_active(ALERT_KIND, ALERT_KEY):
            owner_alerts.inform(ALERT_KIND, ALERT_KEY, _recovered_text(before))
        return
    first = tweet_id not in _failed_ids
    # 同一篇會被問很多次（插話每一輪）：只有第一次記 WARNING，壞掉的那幾天 log 才不會被洗掉
    logger.log(logging.WARNING if first else logging.DEBUG, "查詢 tweet %s 問不到（%s）%s",
               tweet_id, result.reason, f"：{result.detail}" if result.detail else "")
    _failed_ids[tweet_id] = None
    if len(_failed_ids) > _FAILED_KEEP:
        del _failed_ids[next(iter(_failed_ids))]
    _health = replace(_health, asked=True, failed=_health.failed + (1 if first else 0), reason=result.reason,
                      failed_since=_health.failed_since if _health.failed_since is not None else _now())
    # 警報還在就不再發：壞著的期間每小時重送一則沒有幫助
    if _health.failed >= LOOKUP_ALERT_AFTER and not owner_alerts.is_active(ALERT_KIND, ALERT_KEY):
        owner_alerts.emit(ALERT_KIND, ALERT_KEY, _alert_text(_health))


async def _lookup_tweet(session, tweet_id: str) -> _Lookup:
    """問一次查詢服務，不記現況。狀態的意思見 `fetch_tweet`。"""
    import aiohttp

    query = {"id": tweet_id, "lang": "en", "token": get_token(tweet_id), **tweet_signature(tweet_id)}
    url = f"{_SYNDICATION_URL}?{urlencode(query)}"
    headers = {"User-Agent": aiohttp.http.SERVER_SOFTWARE, "Origin": _EMBED_ORIGIN}
    try:
        timeout = aiohttp.ClientTimeout(total=_SYNDICATION_TIMEOUT)
        async with session.get(url, timeout=timeout, headers=headers) as resp:
            if resp.status == 404:
                return _Lookup("not_found")
            if resp.status >= 500:
                return _Lookup("unknown", reason=f"HTTP {resp.status}")
            if resp.status != 200:
                # 被拒：簽章或來源不對時每一篇都這樣，回應開頭記進 log
                head = (await resp.content.read(_REFUSAL_HEAD_BYTES)).decode("utf-8", errors="replace")
                return _Lookup("unknown", reason=f"HTTP {resp.status}", detail=" ".join(head.split()))

            try:
                data = await resp.json(content_type=None)
            except Exception:
                # 空 body / 非 JSON（常見於被限流）→ 當服務問題，fail-open。
                return _Lookup("unknown", reason="回應不是 JSON")

            if not isinstance(data, dict) or not data:
                return _Lookup("unknown", reason="回應沒有貼文內容")

            if data.get("__typename") == "TweetTombstone" or "tombstone" in data:
                # 限制級的 tombstone 是空的；刪掉的會帶一段說明文字
                if data.get("tombstone") == {}:
                    return _Lookup("restricted")
                return _Lookup("not_found")

            # 沒有任何貼文主體欄位（例如限流回 {}）→ 視為服務問題，fail-open。
            if not any(k in data for k in ("mediaDetails", "text", "id_str")):
                return _Lookup("unknown", reason="回應沒有貼文內容")

            return _Lookup("ok", data)
    except asyncio.TimeoutError:
        return _Lookup("unknown", reason="逾時")
    except Exception as exc:
        return _Lookup("unknown", reason=type(exc).__name__, detail=str(exc))


async def fetch_tweet(session, tweet_id: str) -> tuple[str, dict | None]:
    """查 syndication CDN 取單則貼文。回傳 `(狀態, 資料)`，狀態是：

        "ok"         → 有貼文主體，資料是 CDN 回的 dict（內文、作者、mediaDetails…）
        "restricted" → 限制級：tombstone 是空的（X 不給沒登入的人看），存在但查不到內容
        "not_found"  → 服務明確回 404 / 有說明文字的 tombstone（作者刪了這類，確定不存在）
        "unknown"    → 逾時 / 5xx / 被拒（4xx）/ 內容無法解析 / 沒有貼文主體（服務問題，無法判斷）

    判斷要不要轉（`_judge_tweet`）與給 AI 看的貼文內容（`llm.preprocess.tweet_context`）共用這支。
    每次的結果記進現況（`lookup_health`），連續問不到會通知群主。
    """
    result = await _lookup_tweet(session, tweet_id)
    _note_lookup(tweet_id, result)
    return result.status, result.data


async def probe_lookup(session=None) -> tuple[bool, str]:
    """實際問一篇固定的公開貼文（狀態面板的重測），回 `(問到內容沒, 問不到的原因)`。結果照樣記進現況。"""
    own_session = session is None
    if own_session:
        session = public_only_session()
    try:
        result = await _lookup_tweet(session, PROBE_TWEET_ID)
    finally:
        if own_session:
            await session.close()
    if result.status not in ("ok", "unknown"):
        # 這一篇是公開的：被說成限制級或不存在，查詢服務的回答就不能信
        result = _Lookup("unknown", reason=f"公開貼文被回成 {result.status}")
    _note_lookup(PROBE_TWEET_ID, result, announce=False)
    return result.status == "ok", result.reason


async def select_fixed_links(content: str, session=None) -> LinkSelection:
    """挑出要轉貼的替代網址與多圖貼文。

    先用 regex 擋格式（本地、免網路），沒有可轉的連結就直接回空、不開 session（多數訊息走這條）；
    多圖直接交給轉貼端下載，不先問替代服務。其餘需要轉的依序預檢，第一個做得出預覽的才用。

    session 可由呼叫端注入（方便測試、共用連線池）；不給就自開自關（`public_only_session`）。
    """
    links = find_fixable_links(content)
    if not links:
        return LinkSelection()

    own_session = session is None
    if own_session:
        session = public_only_session()
    try:
        photos: list[PhotoPost] = []
        fixed: list[FixedLink] = []
        unavailable: list[str] = []
        for link in links:
            verdict = Verdict.FIX if link.rule.should_fix is None else await link.rule.should_fix(session, link)
            if isinstance(verdict, PhotoPost):
                photos.append(verdict)
                continue
            if verdict is Verdict.SKIP:
                continue
            restricted = verdict is Verdict.RESTRICTED
            for url in link.candidates:
                if await probe_preview(session, url):
                    fixed.append(FixedLink(url, link.spoiler, restricted))
                    break
            else:
                logger.warning("替代網址都做不出預覽，不轉：%s", ", ".join(link.candidates))
                if restricted:
                    unavailable.append(link.match.group(0))
    finally:
        if own_session:
            await session.close()
    # Discord 只能整則關閉預覽，不能因為多圖送到了就一併藏掉旁邊沒轉的連結。
    visible = WRAPPED_URL_RE.sub(" ", content)
    keep = bool(photos) and len(re.findall(r"https?://", visible, re.IGNORECASE)) > len(fixed) + len(photos)
    return LinkSelection(tuple(fixed), tuple(unavailable), tuple(photos), keep)
