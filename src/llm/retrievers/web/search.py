"""一次網路搜尋：依路由挑引擎 → 查 SearXNG → 窄路由結果太少就換通用引擎補；這次壞了而且可能是一時的就重查一次。

架構定位：LLM 技術層（`llm/retrievers/web`）。只在 search-mcp 那個行程跑（引擎暫避、快取只有一份）：上層是
`tools.search_with_fallback`（search-mcp 的 `internet_search`：Hermes 的請求經 `WebSearchTools`，bot 自己的網搜照它給的
路由直接叫）與網搜評估。bot 行程裡的呼叫端（/askai 工具模式與關鍵字模式、插話、夜間資料庫、狀態面板重測）不直接叫，
走 `llm.retrievers.intel.client.remote_search_web`（守衛擋）。下層：`searxng.fetch_web_results`（只有這裡叫它）。

介面：
- `await search_web(query, *, settings, categories=, time_range=, language=, engines=, logger_override=)` →
  `WebRetrievalOutcome`：失敗不丟例外，原因在 `meta["error"]`。
- `newest_first(results)`／`within(results, time_range, now)`：新聞怎麼排（有日期的新到舊、沒日期的接在後面）、
  怎麼照時間範圍濾。瀏覽器備援的新聞頁（`browser_search`）也用這一份。
- `search_daily_temperature(query)`：中央氣象署逐日觀測。獨立查同名測站的月報表，缺值保留，不拿預報補。

規則：
- 兩種用法共用「怎麼查、結果太少怎麼補查、重查、快取」這一份；路由各自一張表：關鍵字模式由 `intent.should_search`
  決定要不要查、用 `intent._ROUTE_RULES` 路由，工具模式由模型選題目類型、路由寫在 `tools._KINDS`（關鍵字模式是保留下來
  退回用的舊做法，兩張表刻意分開）。
- 同一個查詢（同字串、同路由）`settings.cache_seconds` 內直接回上次的結果；出錯、0 筆、有引擎沒回應的不記。
- 查詢字只記 DEBUG，INFO 只記原因與筆數（記在哪個 logger 見 `searxng` 的模組說明，怎麼臨時開 DEBUG 見 `llm.mcp_server` 的）。

例外與決策：
- 補查那一趟的結果記在 `meta["fallback"]`（`attempted`、`result_count`、`error`、`broken`：它自己壞了沒，照
  `service_broken` 判）。補查回 0 筆時交回去的其他 meta 是主搜的，`service_broken` 看到的也是主搜的引擎狀態：主搜的
  引擎全沒回應就算壞，重查與 Claude 網搜備援照它走（再試一次、換來源是對的）；「這次算不算查過」是另一個問題，
  由 `llm.retrievers.intel.client.search_failure` 連 `broken` 一起看。
- 新聞（`_search_news`）有兩路，設定裡哪一路的引擎是空的就不查那一路（現在的預設只有一般引擎那一路，理由在
  `AskAIWebSettings.news_engines` 的註解）：
  - 新聞引擎（`news_engines`）有日期、一律不帶時間範圍（它不支援，帶了 SearXNG 直接跳過它、也不算沒回應，最準的新聞
    整個不見）；呼叫端指定了時間範圍時，抓回來再照日期濾掉早於那段時間的（沒日期的留著、排在後面）。
  - 一般引擎（`news_recent_engines`）限最近 `news_recent_time_range`（呼叫端指定了就用它），日期從摘要開頭讀
    （`searxng.snippet_date`）；有新聞引擎時它補新聞引擎漏掉的題目或逾時的那幾次。
  兩路都設就同時送、合起來，同一頁只留一筆；不論幾路，結果都照日期新到舊排、沒日期的接在後面。只有一路時 meta 就是
  那一路的（`engines`、`unresponsive_engines`、`error` 原樣，`service_broken` 照它判），一般引擎那一路另記
  `meta["recent"]`（跟兩路時同一個欄位）。兩個不能都空：`AskAIWebSettings` 建的時候就擋（主搜沒有東西可問的話，
  結果分不出是查過了沒有還是根本沒查）；繞過驗證的設定走到這裡直接丟錯，不把空的引擎名單送出去（SearXNG 會改用它
  預設的整組引擎）。送 engines 不送 categories：同送時 SearXNG 取聯集，會把停用的引擎一起叫來陪跑。
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any, TypeGuard

import aiohttp

from sys_settings.time_settings import APP_TZ
from utils.safe_fetch import fetch, public_only_session, read_capped

from .searxng import IMAGE_SEARCH, WebResult, WebRetrievalOutcome, fetch_web_results, merge_results, service_broken, worth_retry

logger = logging.getLogger(__name__)

#: (查詢, 路由) → (到期時刻, 結果)。同一個查詢短時間內直接用上次的結果：少打引擎、降低被擋的機會
_cache: dict[tuple, tuple[float, WebRetrievalOutcome]] = {}
_CACHE_MAX = 64

DAILY_TEMPERATURE = "daily_temperature"
_CODIS = "https://codis.cwa.gov.tw"
CODIS_URL = _CODIS + "/StationData"


def daily_period(query: str, *, today: date | None = None) -> tuple[str, date, date] | None:
    """表單限定一個地名、起訖日，最多 31 個日曆日。送出時只用官方站號與日期。"""
    parts = query.split() if isinstance(query, str) else []
    if len(parts) != 3:
        return None
    place, first, last = parts
    place = place.replace("台", "臺")
    if place == "臺北" or place.lower() == "taipei":
        place = "臺北市"
    if not 2 <= len(place) <= 10 or not all("一" <= char <= "鿿" for char in place):
        return None
    try:
        start, end = date.fromisoformat(first), date.fromisoformat(last)
    except ValueError:
        return None
    if first != start.isoformat() or last != end.isoformat():
        return None
    if not 0 <= (end - start).days < 31 or end > (today or datetime.now(APP_TZ).date()):
        return None
    return place, start, end


async def _codis_station(session: aiohttp.ClientSession, place: str, start: date) -> tuple[str, str] | None:
    """同一縣市可能有多站，只接受站名相符且涵蓋查詢起日的現役署屬站。"""
    listing = await fetch(session, _CODIS + "/api/station_list", max_redirects=0, max_bytes=1024 * 1024, timeout=4)
    if not listing.data:
        raise ValueError("測站清單讀取失敗")
    payload = json.loads(listing.data)
    if payload["code"] != 200:
        raise ValueError("測站清單回應異常")
    matches = []
    for group in payload["data"]:
        if group["stationAttribute"] != "cwb":
            continue
        for item in group["item"]:
            name = item["stationName"].replace("台", "臺")
            if name != place and not (place in (name + "市", name + "縣") and place == item["countryName"].replace("台", "臺")):
                continue
            station_id = item["stationID"]
            if (not item["stationEndDate"] and date.fromisoformat(item["stationStartDate"]) <= start
                    and len(station_id) == 6 and station_id.isascii() and station_id.isdigit()):
                matches.append((name, station_id))
    return matches[0] if len(matches) == 1 else None


def valid_mean(value: Any) -> TypeGuard[float]:
    """CODiS 的特殊負值與不合理讀數不能參與日均溫統計。"""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and -90 < value < 60


async def _codis_means(session: aiohttp.ClientSession, station_id: str, start: date, end: date) -> dict[str, float]:
    form = {"type": "report_month", "stn_type": "cwb", "stn_ID": station_id, "date": start.isoformat()[:7],
            "start": f"{start}T00:00:00", "end": f"{end}T00:00:00"}
    async with session.post(_CODIS + "/api/station", data=form, timeout=5, allow_redirects=False) as response:
        if response.status != 200 or response.content_type != "application/json":
            raise ValueError("測站報表讀取失敗")
        raw = await read_capped(response, 512 * 1024)
    if not raw:
        raise ValueError("測站報表空白或過大")
    payload = json.loads(raw)
    if payload["code"] != 200 or payload["metadata"]["timezone"] != "+08:00":
        raise ValueError("測站報表回應異常")
    report, = payload["data"]
    if report["StationID"] != station_id:
        raise ValueError("測站不符")
    values: dict[str, float] = {}
    seen = set()
    for row in report["dts"]:
        stamp = row["DataDate"]
        day = date.fromisoformat(stamp[:10])
        if stamp != f"{day}T00:00:00" or not start <= day <= end:
            continue
        if day in seen:
            raise ValueError("報表日期重複")
        seen.add(day)
        # CODiS 月報表 AirTemperature.Mean 單位為攝氏度。旗標星號與特殊負值都不能當完整觀測。
        air = row.get("AirTemperature") or {}
        mean = air.get("Mean")
        if valid_mean(mean) and air.get("Meanf") in (None, 0):
            values[day.isoformat()] = float(mean)
    return values


async def search_daily_temperature(query: str) -> WebRetrievalOutcome:
    """取已結束日的觀測。一般問答可讀 answers，製檔依 meta 的日期與數值逐日核對。"""
    def empty(status: str) -> WebRetrievalOutcome:
        return WebRetrievalOutcome(results=[], meta={"engines": "codis", "result_count": 0, "codis_status": status})

    today = datetime.now(APP_TZ).date()
    period = daily_period(query, today=today)
    if not period:
        return empty("invalid_period")
    place, start, end = period
    if start == today:
        return empty("unfinished")
    try:
        async with public_only_session() as session:
            station = await _codis_station(session, place, start)
            if not station:
                return empty("no_station")
            name, station_id = station
            values = await _codis_means(session, station_id, start, min(end, today - timedelta(days=1)))
    except (aiohttp.ClientError, OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return empty("unavailable")
    if not values:
        return empty("no_data")
    observed = {"place": place, "station": name, "station_id": station_id, "start": str(start), "end": str(end),
                "unit": "°C", "values": values}
    answer = daily_report(name, station_id, values, start, end, today)
    return WebRetrievalOutcome(results=[], answers=[answer], meta={
        "engines": "codis", "result_count": 0, "answer_count": 1, "codis_status": "ok", DAILY_TEMPERATURE: observed,
    })


def daily_report(station: str, station_id: str, values: dict[str, float], start: date, end: date, today: date) -> str:
    """一般搜尋和製檔使用相同的日報。當地日尚未結束，任何數值都不能當成全天均溫。"""
    header = f"中央氣象署 CODiS {station}站（{station_id}）實測日均溫（°C）{CODIS_URL}"
    rows = [header]
    for i in range((end - start).days + 1):
        day = start + timedelta(days=i)
        value = "尚未結束，日均溫待公布" if day >= today else values.get(str(day), "缺值")
        rows.append(f"{day} {value}")
    return "\n".join(rows)


def _cached(key: tuple) -> WebRetrievalOutcome | None:
    now = time.monotonic()
    for stale in [k for k, (expires, _) in _cache.items() if expires <= now]:
        del _cache[stale]
    hit = _cache.get(key)
    if hit is None:
        return None
    outcome = hit[1]
    return WebRetrievalOutcome(results=list(outcome.results), meta={**outcome.meta, "cached": True},
                               answers=list(outcome.answers))


def _remember(key: tuple, outcome: WebRetrievalOutcome, settings: Any) -> None:
    """只記有結果或直接答案的（都沒有下次要重查；出錯時本來就沒有）；有引擎這次沒回應的也不記（結果不完整，
    下次可能就齊了）。超過上限丟最早到期的。`cache_seconds` 設 0 等於關掉：記進去就已經過期，下次讀不到。"""
    if not outcome.results and not outcome.answers:
        return
    if outcome.meta.get("unresponsive_engines") or outcome.meta.get("primary_unresponsive_engines"):
        return
    if len(_cache) >= _CACHE_MAX:
        del _cache[min(_cache, key=lambda k: _cache[k][0])]
    _cache[key] = (time.monotonic() + settings.cache_seconds, outcome)


async def search_web(
    query: str,
    *,
    settings: Any,  # AskAIWebSettings（以 Any 標記避免 circular import）
    categories: str | None = None,
    time_range: str | None = None,
    language: str | None = None,
    engines: str | None = None,
    logger_override: logging.Logger | None = None,
) -> WebRetrievalOutcome:
    """照路由（categories／time_range／language，或明確指定的 engines）查一次；失敗不 raise，原因在 meta.error。

    窄路由（限類別、限時間）結果少於 `settings.fallback_min_results` 時，改用通用引擎、不限類別與時間再查一次，
    合併、同一頁只留一筆（`searxng.merge_results`；窄路由的結果通常比較貼題，排前面）；補查的經過記在 meta.fallback。
    同一個查詢（同字串、同路由）`settings.cache_seconds` 內直接回上次的結果（meta.cached）；出錯或 0 筆不記。
    SearXNG 這次壞了、看起來是一時的（`searxng.worth_retry`）就等 `settings.retry_delay_seconds` 秒重查一次，
    第一次的原因記在 meta.retried_after。
    `engines`：明確指定引擎（天氣、匯率這類專用引擎），不照類別挑。
    """
    log = logger_override or logger
    key = (query, categories, time_range, language, engines)
    hit = _cached(key)
    if hit is not None:
        return hit
    route = dict(categories=categories, time_range=time_range, language=language, engines=engines)
    outcome = await _search(query, settings=settings, log=log, **route)
    if worth_retry(outcome):
        # 單題逾時、引擎一時沒回應多半重查就好，不必動到 Claude 網搜備援
        reason = service_broken(outcome)
        log.info("SearXNG 這次沒查成（%s），%.1f 秒後重查一次", reason, settings.retry_delay_seconds)
        log.debug("SearXNG 要重查的查詢 query=%r", query[:80])
        await asyncio.sleep(settings.retry_delay_seconds)
        outcome = await _search(query, settings=settings, log=log, **route)
        outcome.meta["retried_after"] = reason
    _remember(key, outcome, settings)
    return outcome


def newest_first(results: list[WebResult]) -> list[WebResult]:
    """有日期的照日期新到舊排；沒日期的照原順序接在後面（沒日期的不能當成最新）。"""
    dated = [r for r in results if r.published_date]
    undated = [r for r in results if not r.published_date]
    return sorted(dated, key=lambda r: r.published_date or "", reverse=True) + undated


#: 時間範圍 → 往回幾天（新聞引擎不支援時間範圍，抓回來照這個濾）
_RANGE_DAYS = {"day": 1, "week": 7, "month": 31, "year": 366}


def within(results: list[WebResult], time_range: str | None, now: datetime) -> list[WebResult]:
    """濾掉日期早於這段時間的；沒日期的、不認得的時間範圍照留。"""
    days = _RANGE_DAYS.get(time_range or "")
    if days is None:
        return results
    cutoff = (now - timedelta(days=days)).date().isoformat()
    return [r for r in results if not r.published_date or r.published_date[:10] >= cutoff]


async def _search_news(query: str, *, settings: Any, time_range: str | None, language: str | None,
                       log: logging.Logger) -> WebRetrievalOutcome:
    """新聞：設了新聞引擎就查它、設了限最近一段時間的一般引擎就查它，兩路都設就同時查；結果照日期新到舊排、沒日期的
    接在後面（理由見模組說明）。呼叫端指定了時間範圍時：一般引擎照它查；新聞引擎不帶（它不支援，帶了會被跳過），
    抓回來再濾掉早於那段時間的。至少有一路（設定建的時候驗過）；只有空白的當成沒設。"""
    now = datetime.now(APP_TZ)
    recent_range = time_range or settings.news_recent_time_range
    news_engines, recent_engines = settings.news_engines.strip(), settings.news_recent_engines.strip()
    if not news_engines and not recent_engines:
        # 設定建的時候就擋了；繞過驗證走到這裡不能把空的引擎名單送出去（SearXNG 會改用它預設的整組引擎）
        raise ValueError("新聞沒有設任何引擎（news_engines、news_recent_engines 都是空的）")
    # 每一路都多抓幾倍再排：SearXNG 回的是相關度順序，只抓 top_k 再排，排在後面的新聞永遠進不來
    common = dict(settings=settings, categories=None, limit=settings.top_k * 4, language=language, logger_override=log)
    if not recent_engines:
        dated = await fetch_web_results(query, engines=news_engines, time_range=None, **common)
        return WebRetrievalOutcome(results=newest_first(within(dated.results, time_range, now))[: settings.top_k],
                                   meta=dated.meta, answers=dated.answers)
    if not news_engines:
        recent = await fetch_web_results(query, engines=recent_engines, time_range=recent_range, **common)
        results = newest_first(recent.results)[: settings.top_k]
        return WebRetrievalOutcome(
            results=results, answers=recent.answers,
            meta={**recent.meta, "result_count": len(results),
                  "recent": {"engines": recent.meta.get("engines"), "time_range": recent_range,
                             "result_count": len(recent.results), "error": recent.meta.get("error")}})
    dated, recent = await asyncio.gather(
        fetch_web_results(query, engines=news_engines, time_range=None, **common),
        fetch_web_results(query, engines=recent_engines, time_range=recent_range, **common),
    )
    results = newest_first(merge_results(within(dated.results, time_range, now), recent.results))[: settings.top_k]
    both_failed = bool(dated.meta.get("error") and recent.meta.get("error"))
    meta = {
        **dated.meta,
        "result_count": len(results),
        # 一邊出錯、另一邊有回應就不算整次失敗（補查看 error 決定要不要再查）
        "error": dated.meta.get("error") if both_failed else None,
        # 兩路的引擎都算這次要用的；出錯那一路的引擎當成沒回應（原因是那個錯）：兩路都沒查成時 `service_broken`
        # 才看得出這次壞了，重查與 Claude 備援才會接手
        "engines": ",".join(name for side in (dated, recent) for name in _engine_names(side)),
        "unresponsive_engines": [*_silent_engines(dated), *_silent_engines(recent)],
        "dated": {"engines": dated.meta.get("engines"), "result_count": len(dated.results),
                  "error": dated.meta.get("error")},
        "recent": {"engines": recent.meta.get("engines"), "time_range": recent_range,
                   "result_count": len(recent.results), "error": recent.meta.get("error")},
    }
    return WebRetrievalOutcome(results=results, meta=meta, answers=dated.answers or recent.answers)


def _engine_names(outcome: WebRetrievalOutcome) -> list[str]:
    return [name.strip() for name in str(outcome.meta.get("engines") or "").split(",") if name.strip()]


def _silent_engines(outcome: WebRetrievalOutcome) -> list[list[str]]:
    """這一路沒回應的引擎；整路出錯（逾時、連不上）時它的每個引擎都算，原因是那個錯。"""
    error = outcome.meta.get("error")
    if error:
        return [[name, str(error)] for name in _engine_names(outcome)]
    return [list(item) for item in outcome.meta.get("unresponsive_engines") or []]


async def _search(query: str, *, settings: Any, categories: str | None, time_range: str | None,
                  language: str | None, engines: str | None, log: logging.Logger) -> WebRetrievalOutcome:
    if engines is None and categories == "news":
        outcome = await _search_news(query, settings=settings, time_range=time_range, language=language, log=log)
    else:
        outcome = await fetch_web_results(
            query,
            settings=settings,
            engines=engines,
            categories=categories,
            time_range=time_range,
            language=language,
            logger_override=log,
        )

    # 門檻不是 0：news engines 常「只吐 1 筆」，那種半死不活的結果會擋掉補查 → 安靜降級。
    # 只在「沒出錯」時補查：出錯是 SearXNG 本身的問題，馬上換引擎補查也一樣（要不要過幾秒重查由 search_web 照
    # worth_retry 決定）；本來就是通用、不限時的也不補查。
    # 搜圖就算只有一張也不換通用引擎補，網頁摘要不能當成參考圖。
    narrow = categories is not None or time_range is not None
    if (not narrow or categories == IMAGE_SEARCH or outcome.meta.get("error") is not None
            or len(outcome.results) >= settings.fallback_min_results):
        return outcome

    log.info(
        "網路搜尋結果太少：主搜只有 %d 筆（< %d），改用通用引擎補查",
        len(outcome.results),
        settings.fallback_min_results,
    )
    log.debug("網路搜尋要補查的查詢 query=%s", query[:80])
    fallback = await fetch_web_results(
        query,
        settings=settings,
        engines=None,      # → default_engines（通用，覆蓋廣）
        categories=None,
        time_range=None,
        language=language,
        logger_override=log,
    )
    fallback_meta = {
        "attempted": True,
        "result_count": len(fallback.results),
        "error": fallback.meta.get("error"),
        # 補查這一趟自己壞了沒（原因，沒壞是 None）。補查回 0 筆時，下面交回去的引擎狀態是主搜的：主搜的引擎全沒回應、
        # 補查正常查完的那種，光看主搜的狀態分不出這次到底查過沒有
        "broken": service_broken(fallback),
    }
    if not fallback.results:
        return WebRetrievalOutcome(results=outcome.results, meta={**outcome.meta, "fallback": fallback_meta},
                                   answers=outcome.answers)
    merged = merge_results(outcome.results, fallback.results)[: settings.top_k]
    return WebRetrievalOutcome(
        results=merged,
        meta={
            **fallback.meta,
            "result_count": len(merged),
            "merged_from_primary": len(outcome.results),
            "fallback": fallback_meta,
            # meta 其他欄位是補查那次的；主搜的引擎狀況另外留著，答案數照實際合併後的算
            "primary_unresponsive_engines": outcome.meta.get("unresponsive_engines") or [],
            "answer_count": len(outcome.answers or fallback.answers),
        },
        answers=outcome.answers or fallback.answers,
    )
