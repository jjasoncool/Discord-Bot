"""SearXNG 的 HTTP 客戶端：查一次、把結果整理成 `WebResult`、記下沒回應與被擋的引擎；失敗不丟例外。

架構定位：LLM 技術層（`llm/retrievers/web`），只依賴 aiohttp 與基礎層，不 import discord。上層：`search.search_web`
（守衛擋別處直接呼叫 `fetch_web_results`）、`tools`（工具與 Claude 網搜備援的結果格式）、網路搜尋的評估（`url_key`）。
下層：SearXNG（`AskAIWebSettings.searxng_url`）。

介面：
- `await fetch_web_results(question, *, settings, engines=, categories=, limit=, time_range=, language=, logger_override=)`
  → `WebRetrievalOutcome`：查一次。失敗（逾時、HTTP 錯誤、連不上）不丟例外，回空結果、原因在 `meta["error"]`。
- `WebResult`（一筆結果）、`WebRetrievalOutcome`（結果、直接答案、觀測用的 meta）。
- `IMAGE_SEARCH` 只用圖片類別與嚴格過濾，保留來源頁、原圖和縮圖網址。網站能否安全連線仍由下載端逐跳核對。
- `url_key(url)`：比對「是不是同一頁」用的鍵；`merge_results(*groups)`：幾份結果合成一份，同一頁只留一筆
  （一次查詢裡、新聞的兩路、補查合併、Claude 網搜備援的結果都用它；只有網址時用 `url_key`，守衛擋自己比網址字串）。
- `snippet_date(snippet, now)`：Yahoo 摘要開頭的日期 →（ISO 日期, 拿掉日期的摘要）。
- `text_date(text, now)`：整段是日期或相對時間的一小段字（結果頁上標的「8 小時前」「5 hours ago」）→ ISO 日期；
  讀不懂回 None。瀏覽器備援（`browser_search`）讀結果頁上的時間用它，往回算與組日期跟 `snippet_date` 同一份。
- `service_broken(outcome)`／`worth_retry(outcome)`：這次是不是壞了、值不值得過幾秒重查。
- `blocked_engines()`／`reset_blocked()`：暫避中的引擎、清掉暫避表（這個行程的那份；查 SearXNG 的是 search-mcp，
  bot 的狀態面板經它回報的快照看、重測時請它清）。
- `format_web_context_lines(results, answers)`：關鍵字模式塞進 prompt 的那幾行。

規則：
- 服務壞掉（`service_broken`）只有這一份判斷：連不上、逾時、回錯，或這次要用的引擎全都沒回應（被擋的引擎全擋時照樣送，
  所以也落在這裡）；有結果或直接答案就不算，引擎都回了卻查不到也不算。Claude 網搜備援只在這種時候用。
  只認條目名稱的引擎（`_TITLE_ONLY_ENGINES`：維基）不算數：其他引擎全沒回應時只拿到它的一筆也算壞了，
  其他引擎全被擋時也不會只送它。
- 壞的原因看起來是一時的（`worth_retry`：逾時、連不上、5xx、有引擎只是慢）時由 `search.search_web` 隔幾秒重查一次：
  逾時的引擎會被 SearXNG 暫停幾秒，馬上重查一定又沒回應（秒數見 `AskAIWebSettings.retry_delay_seconds`）。
- 網路搜尋（這個資料夾）的 log：INFO、WARNING 只記筆數、耗時、引擎狀態、原因，查詢字另記一行 DEBUG；出錯時只記例外的
  種類（`_error_kind`），例外本身只進 DEBUG：aiohttp 的例外字串常帶整個網址，網址裡的 q= 就是查詢字。search-mcp 替
  Hermes 查的字（乾爹串、/askai 高階）也從這裡過，這裡不把它們記進正式的 log（INFO 以上）。給了 `logger_override` 的
  記在那個 logger 底下（工具模式與 search-mcp 是 `llm.retrievers.web.tools`；/askai 關鍵字模式是
  `commands.llm_commands`，它自己本來就在 INFO 記查詢字）。怎麼臨時開 DEBUG 見 `llm.mcp_server` 的模組說明。

例外與決策：
- 被擋的引擎：SearXNG 在回應的 `unresponsive_engines` 寫出哪個引擎沒回應、為什麼。真人驗證、限流、拒絕存取這類
  「對方擋了我們」的記一行 WARNING，接下來 `blocked_engine_cooldown_seconds` 先不問它：只記 0 筆的話，引擎被擋幾個小時
  都看不出來；逾時這類一時的不暫避。
- 直接答案：匯率、天氣引擎的答案在回應的 `answers`、不在 `results`，整理成一行行文字放 `WebRetrievalOutcome.answers`。
  SearXNG 外掛產生的答案不收（查詢以 ip 開頭時 self_info 會回主機 IP）。
- 維基摘要：wikipedia 引擎把整串查詢字當條目名稱讀那個條目的開頭一段，放在回應的 `infoboxes`、不在 `results`。
  每張換成一筆結果（條目網址、條目名稱、開頭一段）排在最前面：名稱對上才有，最直接回答「這是什麼」；排前面，別的引擎
  回的同一頁（`url_key` 相同）併進來時留下的是這段較完整的開頭。維基的 `/wiki/`、`/zh-tw/`、手機版網址 `url_key` 不當成
  同一頁，會各佔一筆。名稱對上的不一定是聊天裡講的意思（流行語可能對到字面意思的條目），交給模型跟其他結果一起看。
- Yahoo 的日期：Yahoo 不給日期欄，日期寫在摘要開頭（「Nov 20, 2026 · …」「5 days ago · …」）。有 Yahoo 參與、
  SearXNG 又沒給日期的結果，從摘要開頭讀出日期當結果的日期、摘要拿掉那一段；相對時間照現在的時刻往回算。
  讀不懂的照原樣、當成沒有日期。
"""

from __future__ import annotations

import asyncio
import errno
import logging
import math
import re
import time
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

import aiohttp

from sys_settings.time_settings import APP_TZ
from utils.safe_fetch import public_url

logger = logging.getLogger(__name__)

IMAGE_SEARCH = "images"
MAX_IMAGE_RESULTS = 12


def _now() -> datetime:
    """讀相對日期（「5 days ago」）時的現在時刻；測試換成固定的。"""
    return datetime.now(APP_TZ)


#: 被擋的引擎 → 暫避到的時刻（`time.monotonic()`），整個行程共用
_blocked_until: dict[str, float] = {}
#: 這些原因代表對方擋了我們，不是一時連不上（逾時、連線錯誤照常重試）。SearXNG 自己暫停的會寫「Suspended: 原因」
#: ——逾時、HTTP 錯誤也會被它暫停幾秒（Suspended: timeout），所以看原因本身，不能看到 Suspended 就算被擋
_BLOCK_MARKERS = ("captcha", "too many requests", "access denied")
#: 只在查詢字剛好是條目名稱時才回東西的引擎：不是全文搜尋，它回了不代表這次查得成
_TITLE_ONLY_ENGINES = frozenset({"wikipedia"})


def _error_kind(exc: BaseException) -> str:
    """WARNING 那行記的錯誤：例外的種類，加上不含網址的原因（HTTP 狀態、系統錯誤代碼）。系統錯誤的說明文字不用：
    aiohttp 送請求失敗時會把整個網址寫進去。"""
    kind = type(exc).__name__
    if isinstance(exc, aiohttp.ClientResponseError) and exc.status:
        return f"{kind}（HTTP {exc.status}）"
    if isinstance(exc, OSError) and exc.errno in errno.errorcode:
        return f"{kind}（{errno.errorcode[exc.errno]}）"
    return kind


def _usable_engines(engines: str) -> tuple[str, list[str]]:
    """拿掉還在暫避的引擎，回傳 (要送的 engines, 這次略過的)。全被擋時照原樣送：總比不查好，也讓 SearXNG 回報最新狀況。
    只剩只認條目名稱的引擎也算全被擋：只送它的話，它一回應就算查得成、輪不到備援。"""
    names = [name.strip() for name in engines.split(",") if name.strip()]
    now = time.monotonic()
    skipped = [name for name in names if _blocked_until.get(name, 0.0) > now]
    usable = [name for name in names if name not in skipped]
    if not set(usable) - _TITLE_ONLY_ENGINES:
        return engines, []
    return ",".join(usable), skipped


def _note_unresponsive(items: Any, settings: Any, log: logging.Logger) -> list[list[str]]:
    """記下這次沒回應的引擎；被擋的開始暫避（第一次才記 WARNING，暫避期間不重複記）。"""
    reported: list[list[str]] = []
    now = time.monotonic()
    for item in items or []:
        if not isinstance(item, (list, tuple)) or not item:
            continue
        name = str(item[0])
        reason = str(item[1]) if len(item) > 1 else ""
        reported.append([name, reason])
        if any(marker in reason.lower() for marker in _BLOCK_MARKERS):
            if _blocked_until.get(name, 0.0) <= now:
                log.warning("SearXNG 引擎 %s 被擋（%s），接下來 %d 分鐘先不問它",
                            name, reason, int(settings.blocked_engine_cooldown_seconds // 60))
            _blocked_until[name] = now + settings.blocked_engine_cooldown_seconds
        else:
            log.info("SearXNG 引擎 %s 這次沒回應：%s", name, reason)
    return reported


def service_broken(outcome: "WebRetrievalOutcome") -> str | None:
    """SearXNG 這次是不是壞了（不是查不到）：回原因，沒壞回 None。只認條目名稱的引擎（`_TITLE_ONLY_ENGINES`）給的結果
    與它有沒有回應都不算數，只指定了它的時候才看它。"""
    if outcome.answers or any(result.engine not in _TITLE_ONLY_ENGINES for result in outcome.results):
        return None
    meta = outcome.meta or {}
    if meta.get("error"):
        return str(meta["error"])
    engines = {name.strip() for name in str(meta.get("engines") or "").split(",") if name.strip()}
    silent = {str(item[0]) for item in meta.get("unresponsive_engines") or [] if item}
    counted = engines - _TITLE_ONLY_ENGINES or engines
    if counted and counted <= silent:
        return "引擎全沒回應"
    return None


def worth_retry(outcome: "WebRetrievalOutcome") -> bool:
    """壞了（`service_broken`）而且可能是一時的：逾時、連不上、SearXNG 回 5xx，或沒回應的引擎裡有不是被擋的。
    SearXNG 回 4xx、要用的引擎全被擋（真人驗證、限流、拒絕存取）時再問一次也一樣，不重試；只認條目名稱的引擎
    只是慢也不算（重查時其他引擎還是被擋）。"""
    if service_broken(outcome) is None:
        return False
    meta = outcome.meta or {}
    error = str(meta.get("error") or "")
    if error:
        return not error.startswith("http_4")
    silent = [item for item in meta.get("unresponsive_engines") or [] if item]
    counted = [item for item in silent if str(item[0]) not in _TITLE_ONLY_ENGINES] or silent
    reasons = [str(item[1]).lower() if len(item) > 1 else "" for item in counted]
    return any(not any(marker in reason for marker in _BLOCK_MARKERS) for reason in reasons)


def blocked_engines() -> dict[str, float]:
    """還在暫避的引擎 → 剩幾秒（給狀態面板顯示；到點的不列）。"""
    now = time.monotonic()
    return {name: until - now for name, until in _blocked_until.items() if until > now}


def reset_blocked() -> list[str]:
    """清掉暫避表（群主要「現在試」時）；回原本在暫避的引擎。"""
    names = sorted(blocked_engines())
    _blocked_until.clear()
    return names


@dataclass(frozen=True)
class WebResult:
    """正規化後的單筆搜尋結果。"""

    title: str
    url: str
    snippet: str
    engine: str
    published_date: str | None = None
    image_url: str = ""
    thumbnail_url: str = ""


def merge_results(*groups: Iterable[WebResult]) -> list[WebResult]:
    """幾份結果照順序合成一份，同一頁（`url_key` 相同）只留第一次出現的那筆、位置不變；後來那筆有日期或摘要、
    先到的沒有時補上（新聞引擎的那份有日期，一般引擎的那份可能沒有）。"""
    merged: dict[str, WebResult] = {}
    for group in groups:
        for result in group:
            # 圖庫同一篇能有多張原圖，轉載到其他頁的同一張只佔一個名額。
            key = url_key(result.image_url or result.url)
            kept = merged.get(key)
            if kept is None:
                merged[key] = result
            elif (result.published_date and not kept.published_date) or (result.snippet and not kept.snippet):
                merged[key] = replace(kept, published_date=kept.published_date or result.published_date,
                                      snippet=kept.snippet or result.snippet)
    return list(merged.values())


#: 只用來追蹤點擊的查詢參數：同一篇文章帶不帶它都是同一頁
_TRACKING_PARAM = re.compile(r"^(utm_\w+|fbclid|gclid|yclid|igshid|mc_cid|mc_eid)$", re.IGNORECASE)


def url_key(url: str) -> str:
    """比對「是不是同一頁」用的鍵：不分 http／https、主機不分大小寫也不看開頭的 www.、不看結尾的斜線、`#` 後面的錨點
    與追蹤參數（utm_*、fbclid…）、百分比編碼與原字。其餘查詢參數照原順序留著：論壇的文章編號就在查詢參數裡
    （巴哈的 bsn、snA）。拆不開的網址原樣當鍵。"""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return url
    host = (parts.hostname or "").lower().removeprefix("www.")
    if port is not None and port not in (80, 443):
        host = f"{host}:{port}"
    query = "&".join(item for item in parts.query.split("&")
                     if item and not _TRACKING_PARAM.match(item.split("=", 1)[0]))
    key = host + unquote(parts.path).rstrip("/")
    return f"{key}?{unquote(query)}" if query else key


_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
#: Yahoo 摘要開頭的日期：「Nov 20, 2026 · 」或「5 days ago · 」，後面接「·」（U+00B7）再接內文。
#: 相對時間最多 4 位數：摘要是網頁寫的，「200000 weeks ago」照算會早於西元 1 年、丟出 OverflowError
_YAHOO_DATE = re.compile(
    r"^\s*(?:(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),\s*(?P<year>\d{4})"
    r"|(?P<count>\d{1,4})\s+(?P<unit>minute|hour|day|week)s?\s+ago)\s*·\s*")
_AGO = {"minute": timedelta(minutes=1), "hour": timedelta(hours=1), "day": timedelta(days=1), "week": timedelta(weeks=1)}


def _ago_stamp(count: str, unit: str, now: datetime) -> str:
    """相對時間（幾個 `_AGO` 的單位之前）照 `now` 往回算，回到秒的 ISO 格式。"""
    return (now - int(count) * _AGO[unit]).replace(microsecond=0).isoformat()


def _day_stamp(year: str, month: int | None, day: str) -> str | None:
    """年月日 → YYYY-MM-DD；月份不認得、沒有這一天回 None。"""
    try:
        return date(int(year), month, int(day)).isoformat() if month else None
    except ValueError:
        return None


def snippet_date(snippet: str, now: datetime) -> tuple[str | None, str]:
    """Yahoo 摘要開頭的日期 → （ISO 格式的日期，拿掉日期那段的摘要）；開頭不是日期回 (None, 原摘要)。
    絕對日期回 YYYY-MM-DD；相對時間照 `now` 往回算，回到秒。"""
    match = _YAHOO_DATE.match(snippet or "")
    if not match:
        return None, snippet
    if match["count"]:
        stamp = _ago_stamp(match["count"], match["unit"], now)
    else:
        stamp = _day_stamp(match["year"], _MONTHS.get(match["month"].lower()), match["day"])
    if stamp is None:
        return None, snippet
    return stamp, snippet[match.end():]


#: 相對時間的中文單位 → `_AGO` 的鍵（英文的去掉複數 s、縮寫照 `_EN_UNIT` 換）
_ZH_UNIT = {"分鐘": "minute", "分钟": "minute", "小時": "hour", "小时": "hour", "天": "day", "日": "day",
            "週": "week", "周": "week"}
_EN_UNIT = {"min": "minute", "hr": "hour"}
#: 整段是日期或相對時間的三種寫法：「5 hours ago」「8 小時前」、「Nov 20, 2026」、「2026年11月20日」「2026/11/20」。
#: 相對時間的數字最多 4 位，理由同 `_YAHOO_DATE`；「個月前」「年前」沒有對應的單位，不認（不猜是哪一天）
_TEXT_DATE = re.compile(
    r"\s*(?:(?P<count>\d{1,4})\s*(?P<unit>minute|min|hour|hr|day|week)s?\s+ago"
    r"|(?P<zh_count>\d{1,4})\s*(?P<zh_unit>分鐘|分钟|小時|小时|天|日|週|周)前"
    r"|(?P<month>[A-Za-z]{3})[a-z]*\.?\s+(?P<day>\d{1,2}),\s*(?P<year>\d{4})"
    r"|(?P<y>\d{4})\s*[年/.\-]\s*(?P<m>\d{1,2})\s*[月/.\-]\s*(?P<d>\d{1,2})\s*日?)\s*", re.IGNORECASE)


def text_date(text: str, now: datetime) -> str | None:
    """整段是日期或相對時間的一小段字 → ISO 格式；讀不懂回 None，不猜。相對時間（中英文）照 `now` 往回算、回到秒；
    絕對日期回 YYYY-MM-DD。"""
    match = _TEXT_DATE.fullmatch(text or "")
    if not match:
        return None
    if match["count"]:
        unit = match["unit"].lower()
        return _ago_stamp(match["count"], _EN_UNIT.get(unit, unit), now)
    if match["zh_count"]:
        return _ago_stamp(match["zh_count"], _ZH_UNIT[match["zh_unit"]], now)
    if match["month"]:
        return _day_stamp(match["year"], _MONTHS.get(match["month"].lower()), match["day"])
    return _day_stamp(match["y"], int(match["m"]), match["d"])


def _engines_of(item: dict[str, Any]) -> set[str]:
    """這筆結果是哪些引擎給的：SearXNG 把幾個引擎的同一頁併成一筆，`engines` 列全部、`engine` 只有第一個。"""
    names = item.get("engines")
    found = {str(name) for name in names} if isinstance(names, list) else set()
    if item.get("engine"):
        found.add(str(item["engine"]))
    return found


#: 每筆結果的標題、摘要最多幾個字（一般結果與維基摘要同一套）
_TITLE_CHARS = 160
_SNIPPET_CHARS = 400


def _infobox_results(data: dict[str, Any]) -> list[WebResult]:
    """`infoboxes`（維基摘要）→ 每張一筆結果：網址是條目網址（`id`，沒有就拿 `urls` 的第一個）、標題是條目名稱、
    摘要是條目開頭一段。沒有網址，或名稱與內容都沒有的跳過。"""
    found: list[WebResult] = []
    for box in data.get("infoboxes") or []:
        if not isinstance(box, dict):
            continue
        links = [box.get("id"), *(link.get("url") for link in box.get("urls") or [] if isinstance(link, dict))]
        url = next((link.strip() for link in links
                    if isinstance(link, str) and link.strip().startswith(("https://", "http://"))), "")
        title = str(box.get("infobox") or "").strip()
        snippet = str(box.get("content") or "").strip()
        if not url or not (title or snippet):
            continue
        found.append(WebResult(title=title[:_TITLE_CHARS], url=url, snippet=snippet[:_SNIPPET_CHARS],
                               engine=str(box.get("engine") or "").strip()))
    return found


@dataclass(frozen=True)
class WebRetrievalOutcome:
    """一次搜尋的完整輸出（含結果與觀測用 meta）。`answers`：SearXNG 的直接答案（匯率、天氣），整理成文字。"""

    results: list[WebResult]
    meta: dict[str, Any]
    answers: list[str] = field(default_factory=list)


#: 一次最多留幾則直接答案、每則最多幾個字（含天氣的逐時預報）
_MAX_ANSWERS = 3
_MAX_ANSWER_CHARS = 600
#: 天氣預報最多整理幾天
_WEATHER_DAYS = 3


def _value(item: Any) -> Any:
    """SearXNG 的數值欄位是 {"val": …, "unit": …}；取 val。"""
    return item.get("val") if isinstance(item, dict) else item


def _render_weather(answer: dict[str, Any]) -> str | None:
    """天氣引擎的答案整理成一行，先列地點、現在和每日摘要，後附當地首日的逐時預報。

    - 地點帶國別：地名查座標只取同名的第一筆（「Zhongshan」可能是廣東中山），模型才看得出查錯地方
    - 逐時預報的時間是 SearXNG 用它容器的時區產生、沒帶時區（compose 設 TZ=Asia/Taipei），換成當地時間再分天，
      國外城市的「某日」才不會混到前後兩天
    - 已經過去的小時引擎不給，所以第一天如果不是從 0 點開始，標「剩下時段」，免得被當成整天的高低溫
    """
    current = answer.get("current") or {}
    forecasts = [f for f in answer.get("forecasts") or [] if isinstance(f, dict)]
    place = current.get("location") or (forecasts[0].get("location") if forecasts else None) or {}
    location = place.get("name")
    if not location or not (current or forecasts):
        return None
    if place.get("country_code"):
        location = f"{location}（{place['country_code']}）"
    try:
        zone = ZoneInfo(place["timezone"]) if place.get("timezone") else APP_TZ
    except Exception:
        zone = APP_TZ
    parts = []
    if current:
        temperature = _value(current.get("temperature"))
        humidity = _value(current.get("humidity"))
        now = f"現在 {temperature}°C、{current.get('condition') or ''}"
        if humidity is not None:
            now += f"、濕度 {humidity}%"
        parts.append(now)
    days: dict[date, list[tuple[datetime, float, str]]] = {}
    for forecast in forecasts:
        temperature = _value(forecast.get("temperature"))
        stamp = forecast.get("datetime")
        if not isinstance(stamp, dict) or type(temperature) not in (int, float) or not math.isfinite(temperature):
            continue
        value = stamp.get("datetime")
        if not isinstance(value, str) or ":" not in value:
            continue  # 只有日期時不能當作午夜的氣溫
        try:
            moment = datetime.fromisoformat(value)
        except ValueError:
            continue
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=APP_TZ)
        local = moment.astimezone(zone)
        condition = forecast.get("condition")
        days.setdefault(local.date(), []).append((local, temperature, condition if isinstance(condition, str) else ""))
    first = min(days, default=None)
    for day in sorted(days)[:_WEATHER_DAYS]:
        samples = days[day]
        samples.sort(key=lambda row: row[0])
        temperatures = [temp for _, temp, _ in samples]
        conditions = dict.fromkeys(condition for _, _, condition in samples if condition)
        label = day.strftime("%m-%d") + ("（剩下時段）" if day == first and samples[0][0].hour > 0 else "")
        parts.append(f"{label}：{min(temperatures):g}～{max(temperatures):g}°C，{'、'.join(conditions)}")
    engine = answer.get("engine") or "天氣引擎"
    line = f"{location} 天氣（{engine} 預報）：" + "；".join(parts)
    if first is not None:
        # 缺的時段不補值。只放得下半筆時連同分隔符略過，免得溫度被截成另一個數字。
        prefix = f"；{first.isoformat()} 當地時間逐時氣溫預報（°C，非實測）："
        for local, temperature, _ in days[first]:
            point = f"{prefix}{local:%H:%M}={temperature:g}"
            if len(line) + len(point) > _MAX_ANSWER_CHARS:
                break
            line += point
            prefix = "、"
    return line


def _render_answers(data: dict[str, Any]) -> list[str]:
    """`answers`（匯率、天氣）→ 一行行文字，給模型當最優先的資料。外掛產生的答案不收（self_info 會回主機 IP）。"""
    lines: list[str] = []
    for answer in data.get("answers") or []:
        if not isinstance(answer, dict) or str(answer.get("engine") or "").startswith("plugin"):
            continue
        if isinstance(answer.get("answer"), str) and answer["answer"].strip():
            text = answer["answer"].strip()
            if answer.get("engine"):
                text += f"（{answer['engine']}）"
        elif answer.get("forecasts") or answer.get("current"):
            text = _render_weather(answer)
        else:
            text = None
        if text:
            lines.append(text[:_MAX_ANSWER_CHARS])
    return lines[:_MAX_ANSWERS]


def image_link(value: Any) -> str:
    """搜尋只傳公開 HTTPS 網址，不接內嵌圖片。實際位址要在下載時再檢查。"""
    if (not isinstance(value, str) or len(value) > 2000 or not value.startswith("https://")
            or re.search(r"[\s<>\\\x00-\x1f\x7f]", value) or not public_url(value)):
        return ""
    try:
        host = (urlsplit(value).hostname or "").rstrip(".")
    except ValueError:
        return ""
    if "." not in host or host.endswith((".local", ".localhost")) or host.rsplit(".", 1)[-1].isdecimal():
        return ""
    return value


def _image_results(items: list[Any]) -> list[WebResult]:
    """暫留一頁候選給 search-mcp 比對標題，避免前幾筆離題就提早放棄。"""
    hits = []
    for item in items:
        if not isinstance(item, dict):
            continue
        source, image = image_link(item.get("url")), image_link(item.get("img_src"))
        title = item.get("title")
        if not source or not image or not isinstance(title, str) or not title.strip():
            continue
        thumb = image_link(item.get("thumbnail_src")) or image_link(item.get("thumbnail"))
        hits.append(WebResult(title=title.strip()[:_TITLE_CHARS], url=source, snippet="", engine=str(item.get("engine") or ""),
                              image_url=image, thumbnail_url=thumb))
        if len(hits) >= MAX_IMAGE_RESULTS * 8:
            break
    return hits


async def fetch_web_results(
    question: str,
    *,
    settings: Any,  # AskAIWebSettings（以 Any 標記避免 circular import）
    engines: str | None = None,
    categories: str | None = None,
    limit: int | None = None,
    time_range: str | None = None,
    language: str | None = None,
    logger_override: logging.Logger | None = None,
) -> WebRetrievalOutcome:
    """打 SearXNG 取回搜尋結果。

    engines / categories / limit / time_range / language 未指定時沿用 settings 預設。
    失敗不 raise：回空 results + meta.error 標記原因。
    """
    log = logger_override or logger
    top_k = limit if limit is not None else settings.top_k
    images = categories == IMAGE_SEARCH
    # 一起指定 engines 和 categories 會取聯集，搜圖不能混入預設的網頁引擎。
    if images:
        effective_engines, skipped_engines = "", []
    else:
        effective_engines, skipped_engines = _usable_engines(engines if engines is not None else settings.default_engines)
    effective_language = language if language is not None else settings.language

    params: dict[str, str] = {
        "q": question,
        "format": "json",
        "language": effective_language,
        "safesearch": "2" if images else str(settings.safesearch),
    }
    if not images:
        params["engines"] = effective_engines
    if categories:
        params["categories"] = categories
    if time_range:
        params["time_range"] = time_range

    meta: dict[str, Any] = {
        "enabled": True,
        "query": question,
        "engines": effective_engines,
        "categories": categories,
        "time_range": time_range,
        "language": effective_language,
        "result_count": 0,
        "elapsed_ms": 0,
        "error": None,
        "skipped_engines": skipped_engines,
        "unresponsive_engines": [],
    }

    timeout = aiohttp.ClientTimeout(total=settings.timeout_seconds)
    started = time.monotonic()

    try:
        # SearxNG botdetection 預期請求帶 X-Forwarded-For / X-Real-IP；
        # 內網直連沒有 proxy，補一個值避免每次呼叫都在 searxng log 跳 warning。
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(
                settings.searxng_url,
                params=params,
                headers={"X-Forwarded-For": "127.0.0.1"},
            ) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    meta["error"] = f"http_{resp.status}"
                    log.warning("SearXNG HTTP %s: %s", resp.status, body[:200])
                    log.debug("SearXNG HTTP %s 的查詢 query=%s", resp.status, question[:80])
                    meta["elapsed_ms"] = int((time.monotonic() - started) * 1000)
                    return WebRetrievalOutcome(results=[], meta=meta)

                data = await resp.json(content_type=None)
    except asyncio.TimeoutError:
        meta["error"] = "timeout"
        meta["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        log.warning("SearXNG timeout after %.1fs", settings.timeout_seconds)
        log.debug("SearXNG timeout 的查詢 query=%s", question[:80])
        return WebRetrievalOutcome(results=[], meta=meta)
    except aiohttp.ClientError as exc:
        meta["error"] = f"client_error:{type(exc).__name__}"
        meta["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        log.warning("SearXNG client error: %s", _error_kind(exc))
        log.debug("SearXNG client error 的查詢 query=%s：%s", question[:80], exc)
        return WebRetrievalOutcome(results=[], meta=meta)
    except Exception as exc:
        meta["error"] = f"unexpected:{type(exc).__name__}"
        meta["elapsed_ms"] = int((time.monotonic() - started) * 1000)
        log.warning("SearXNG unexpected error: %s", _error_kind(exc))
        log.debug("SearXNG unexpected error 的查詢 query=%s：%s", question[:80], exc)
        return WebRetrievalOutcome(results=[], meta=meta)

    meta["elapsed_ms"] = int((time.monotonic() - started) * 1000)
    if isinstance(data, dict):
        meta["unresponsive_engines"] = _note_unresponsive(data.get("unresponsive_engines"), settings, log)

    raw_results = data.get("results", []) if isinstance(data, dict) else []
    if images:
        found = _image_results(raw_results if isinstance(raw_results, list) else [])
        meta.update(result_count=len(found), answer_count=0)
        log.info("SearXNG 圖片搜尋 %d 筆，耗時 %dms", len(found), meta["elapsed_ms"])
        return WebRetrievalOutcome(results=found, meta=meta)

    answers = _render_answers(data) if isinstance(data, dict) else []
    meta["answer_count"] = len(answers)
    # 維基摘要排最前面（理由見模組說明）
    candidates: list[WebResult] = _infobox_results(data) if isinstance(data, dict) else []

    now = _now()
    for item in raw_results:
        if not isinstance(item, dict):
            continue
        url = (item.get("url") or "").strip()
        if not url:
            continue
        title = (item.get("title") or "").strip()
        snippet = (item.get("content") or "").strip()
        engine = (item.get("engine") or "").strip()
        published = item.get("publishedDate") if isinstance(item.get("publishedDate"), str) else None
        if not published and "yahoo" in _engines_of(item):
            published, snippet = snippet_date(snippet, now)
        if not title and not snippet:
            continue
        candidates.append(
            WebResult(
                title=title[:_TITLE_CHARS],
                url=url,
                snippet=snippet[:_SNIPPET_CHARS],
                engine=engine,
                published_date=published,
            )
        )
    # SearXNG 自己只併除了 http／https 以外一模一樣的網址；www.、結尾斜線、錨點、追蹤參數不同的同一頁在這裡併，
    # 不佔 top_k 的名額
    normalized = merge_results(candidates)[:top_k]

    meta["result_count"] = len(normalized)
    log.info(
        "SearXNG ok: %d results、%d answers in %dms (engines=%s 略過=%s 沒回應=%s)",
        len(normalized),
        len(answers),
        meta["elapsed_ms"],
        effective_engines,
        skipped_engines or "-",
        [name for name, _ in meta["unresponsive_engines"]] or "-",
    )
    log.debug("SearXNG ok 的查詢 engines=%s query=%s", effective_engines, question[:80])
    return WebRetrievalOutcome(results=normalized, meta=meta, answers=answers)


def format_web_context_lines(results: list[WebResult], answers: list[str] | None = None) -> list[str]:
    """把 WebResult 列表渲染成 <web_context> 區塊內每行；直接答案（`answers`）排在最前面，標「[答]」。

    格式：`[N] [YYYY-MM-DD] 標題 — snippet <url>`
    URL 以 `<...>` 角括號包覆：這是 Discord 認得的 URL 邊界標記，避免輸出被
    Discord 客戶端誤把右括號 `)` / 句號等吃進 URL。LLM 看到範本就會模仿這個格式。
    日期取自 publishedDate（前 10 碼），無日期時省略該欄；snippet 為空時也省略。
    """
    lines: list[str] = [f"[答] {answer}" for answer in answers or []]
    for idx, result in enumerate(results, start=1):
        parts = [f"[{idx}]"]
        if result.published_date:
            parts.append(f" [{result.published_date[:10]}]")
        parts.append(f" {result.title}")
        if result.snippet:
            parts.append(f" — {result.snippet}")
        parts.append(f" <{result.url}>")
        lines.append("".join(parts))
    return lines
