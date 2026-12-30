"""一次網路搜尋（`llm/retrievers/web/search.py` 的 `search_web`）：/askai 的關鍵字模式與工具模式共用。

守的底線：
  - 新聞送 engines、不送 categories：兩個一起送時 SearXNG 取聯集，停用的引擎也會被叫來；哪一路沒設引擎就不查那一路，
    不對空的引擎名單送請求（SearXNG 會改用它預設的整組引擎）
  - 新聞引擎一律不帶時間範圍：它不支援，帶了會整個被跳過；要限時間就抓回來再照日期濾
  - 窄路由（限類別或限時間）結果太少就換通用引擎補查；同一頁換個寫法只留一筆（`url_key`）
  - SearXNG 一時壞掉（逾時、連不上、5xx）同一條路由重查一次；4xx、引擎全被擋、查不到不重查
  - 只認條目名稱的維基不算數：其他引擎全沒回應時只拿到它的一筆也算壞了（重查、Claude 備援才接得上）
  - 補查那一趟自己壞了沒要留在結果裡：主搜的引擎全沒回應、補查正常回 0 筆，重查與備援照舊走，但這次算查過
  - 查詢字只記 DEBUG：Hermes 替乾爹串、/askai 高階查的字也從這裡過，不能進正式 log

同檔另有預設的引擎（一般與新聞都不問 DuckDuckGo 與 bing，新聞只走一般引擎限時間那一路；新聞兩路都空的設定建不起來）、短時間內的快取、SearXNG
算不算壞了（`ServiceBrokenTests`，含全文引擎只剩 Yahoo 時）、擋直接呼叫 `fetch_web_results` 與擋 bot 端在自己行程查
（`search_web`、沒給 `search=` 的 `WebSearchTools`）的兩個守衛。
`fetch_web_results` 是假的，不打 SearXNG。
逐日均溫（`search_daily_temperature`）用假的 CODiS 測站清單和報表，核對查詢範圍、站號與缺值，當日不報整日均溫。

瀏覽器備援（`llm/retrievers/web/browser_search.py`）也在這個檔，守的底線：
  - 結果頁的選擇器對得上實際存下的頁面結構；連結還原成真正的網址，還原不了、不是網頁、指回引擎自己的不收
  - 一般搜尋只開一般的結果頁、新聞只開新聞頁；新聞照日期新到舊、早於指定時間範圍的濾掉
  - 對引擎客氣：同時只開一頁、兩次之間隔開、每天有上限、同一個查詢字不重開
  - 被要求驗證就停用那個引擎、連續拆不出結果當成改版停用；瀏覽器服務連不上不算引擎的事
  - 瀏覽器服務的位址不是 search-mcp 會擋的來源（在被擋的子網裡、又不是放行的閘道位址）就不用它
樣本內嵌在檔裡（`*_PAGE`）；開頁那一步與瀏覽器服務都是假的，不會連出去。
"""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urljoin

import aiohttp
from aiohttp import web
from bs4 import BeautifulSoup

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.retrievers.web import WebResult, WebRetrievalOutcome, search_web  # noqa: E402
from llm.retrievers.web import browser_search  # noqa: E402
from llm.retrievers.web import search as web_search_module  # noqa: E402
from llm.retrievers.web.searxng import service_broken  # noqa: E402
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from sys_settings.search_settings import BrowserSearchSettings, SearchSettings  # noqa: E402
from sys_settings.switches import Switches  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402
from test import assert_only_in_debug  # noqa: E402
from test.fake_clock import FakeClock  # noqa: E402
from test.test_shared_conventions import (  # noqa: E402
    RULES, _find_direct_browser_opens, _find_direct_searxng_queries, _find_local_web_searches,
)

# 容器的通用環境變數（TOP_K）會蓋預設值；重查不等
SETTINGS = AskAIWebSettings(top_k=5, fallback_min_results=3, retry_delay_seconds=0)
# 新聞的幾種設定都明確給引擎，不靠預設值：兩路（新聞引擎＋限時間的一般引擎）、只有一般引擎、只有新聞引擎
TWO_WAY = SETTINGS.model_copy(update={"news_engines": "duckduckgo news", "news_recent_engines": "yahoo"})
ONE_WAY = SETTINGS.model_copy(update={"news_engines": "", "news_recent_engines": "yahoo"})
ONLY_NEWS = SETTINGS.model_copy(update={"news_engines": "duckduckgo news", "news_recent_engines": ""})


def hit(n, prefix="a", date=None):
    return WebResult(title=f"{prefix}{n}", url=f"https://{prefix}.example/{n}", snippet="s", engine="bing",
                     published_date=date)


def outcome(results, error=None, answers=()):
    return WebRetrievalOutcome(results=list(results), meta={"result_count": len(results), "error": error},
                               answers=list(answers))


class DailyTemperatureTests(unittest.IsolatedAsyncioTestCase):
    """同一縣市有多個測站，只有正確那站的完整日平均能進入答案與製檔資料。"""

    def setUp(self):
        clock = self.enterContext(mock.patch.object(web_search_module, "datetime"))
        clock.now.return_value = datetime(2026, 12, 30, 11, tzinfo=APP_TZ)
        self.open = self.enterContext(mock.patch.object(web_search_module, "public_only_session"))
        self.session = mock.MagicMock(spec=aiohttp.ClientSession)
        self.open.return_value.__aenter__.return_value = self.session
        self.station = {"stationName": "臺北", "stationID": "466920", "countryName": "臺北市",
                        "stationStartDate": "1896-01-01", "stationEndDate": ""}
        self.stations = [dict(self.station, stationName="鞍部", stationID="466910"), self.station]
        self.listing = {"code": 200, "data": [{"stationAttribute": "cwb", "item": self.stations}]}
        self.rows = [{"DataDate": f"2026-12-{day}T00:00:00", "AirTemperature": {"Mean": 17.1, "Maximum": 25}}
                     for day in (28, 29, 30)]
        self.report = {"code": 200, "metadata": {"timezone": "+08:00"},
                       "data": [{"StationID": "466920", "dts": self.rows}]}
        self.post = self.session.post.return_value
        self.get = self.session.get.return_value
        self.get.__aenter__.return_value = self.response(self.listing)
        self.post.__aenter__.return_value = self.response(self.report)

    @staticmethod
    def response(payload, status=200):
        async def chunks(size):
            yield payload if isinstance(payload, bytes) else json.dumps(payload).encode()

        return SimpleNamespace(status=status, headers={}, content_type="application/json",
                               content=SimpleNamespace(iter_chunked=chunks))

    async def test_uses_the_unique_named_station_and_only_completed_days(self):
        result = await web_search_module.search_daily_temperature("Taipei 2026-12-29 2026-12-30")
        self.assertEqual(result.meta["daily_temperature"], {
            "place": "臺北市", "station": "臺北", "station_id": "466920", "start": "2026-12-29",
            "end": "2026-12-30", "unit": "°C", "values": {"2026-12-29": 17.1},
        })
        self.assertIn("臺北站（466920）", result.answers[0])
        self.assertIn("2026-12-30 尚未結束", result.answers[0])
        self.assertNotIn("2026-12-28", result.answers[0])
        self.assertEqual(self.session.get.call_args.args, ("https://codis.cwa.gov.tw/api/station_list",))
        self.assertIs(self.session.get.call_args.kwargs["allow_redirects"], False)
        self.session.post.assert_called_once_with("https://codis.cwa.gov.tw/api/station", timeout=mock.ANY,
                                                 allow_redirects=False, data={
                                                     "type": "report_month", "stn_type": "cwb", "stn_ID": "466920",
                                                     "date": "2026-12", "start": "2026-12-29T00:00:00",
                                                     "end": "2026-12-29T00:00:00"})

    async def test_period_requires_one_place_and_up_to_31_calendar_days(self):
        for place in ("台北", "臺北市", "台北市", "TAIPEI"):
            self.assertEqual(web_search_module.daily_period(f"{place} 2026-11-30 2026-12-30"),
                             ("臺北市", date(2026, 11, 30), date(2026, 12, 30)))
        for query in ("2026-12-21 2026-12-30", "臺北 2026-11-29 2026-12-30", "台北 2026-12-28 2026-12-31",
                      "台北 2026-12-29 2026-12-21", "台北 2026-02-29 2026-03-01", "台北 20261221 20261230",
                      "466920 2026-12-21 2026-12-30", "台北 附言 2026-12-21 2026-12-30", "台北 2026-12-30 2026-12-30"):
            self.assertFalse((await web_search_module.search_daily_temperature(query)).answers, query)
        self.open.assert_not_called()

    async def test_city_needs_its_own_station_and_ambiguous_names_are_not_guessed(self):
        for place in ("台北縣", "新北市", "台中市"):
            self.assertFalse((await web_search_module.search_daily_temperature(f"{place} 2026-12-28 2026-12-29")).answers)
        self.stations.append(dict(self.station, stationID="466921"))
        self.assertFalse((await web_search_module.search_daily_temperature("台北 2026-12-28 2026-12-29")).answers)
        self.session.post.assert_not_called()

    async def test_missing_and_flagged_values_stay_missing_and_zero_is_valid(self):
        self.rows.clear()
        for day, mean, flag in ((21, -99.7, 0), (22, 17.3, 1), (23, None, 0), (24, True, 0),
                                (25, 0, 0), (26, -3, None)):
            self.rows.append({"DataDate": f"2026-12-{day}T00:00:00", "AirTemperature": {"Mean": mean, "Meanf": flag}})
        result = await web_search_module.search_daily_temperature("台北 2026-12-21 2026-12-27")
        self.assertEqual(result.meta["daily_temperature"]["values"], {"2026-12-25": 0, "2026-12-26": -3})
        self.assertEqual(result.answers[0].count("缺值"), 5)

    async def test_station_mismatch_wrong_zone_duplicate_rows_and_invalid_responses_fail_closed(self):
        report = self.report["data"][0]
        for payload in (dict(self.report, data=[dict(report, StationID="466910")]),
                        dict(self.report, metadata={"timezone": "+00:00"}),
                        dict(self.report, data=[dict(report, dts=2 * self.rows)]),
                        dict(self.report, data=[]), b"bad", b" " * (512 * 1024) + json.dumps(self.report).encode()):
            self.post.__aenter__.return_value = self.response(payload)
            result = await web_search_module.search_daily_temperature("台北 2026-12-28 2026-12-29")
            self.assertNotIn("daily_temperature", result.meta)
            self.assertFalse(result.answers)
        self.post.__aenter__.return_value = self.response(self.report, status=302)
        self.assertFalse((await web_search_module.search_daily_temperature("台北 2026-12-28 2026-12-29")).answers)

    async def test_timeout_is_empty_but_cancellation_propagates(self):
        self.post.__aenter__.side_effect = TimeoutError
        self.assertFalse((await web_search_module.search_daily_temperature("台北 2026-12-28 2026-12-29")).answers)
        self.post.__aenter__.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await web_search_module.search_daily_temperature("台北 2026-12-28 2026-12-29")


class SearchWebTests(unittest.IsolatedAsyncioTestCase):
    """`search_web` 的新聞（兩路、只有一路、都沒設）、補查、重查與快取。假的 `fetch_web_results` 照呼叫順序回
    `self.replies`：兩路的新聞先是新聞引擎（有日期的）那路、再來一般引擎那路，之後才是補查。"""

    def setUp(self):
        self.calls = []
        self.replies = []
        web_search_module._cache.clear()
        self.addCleanup(web_search_module._cache.clear)

        async def fake_fetch(query, **kwargs):
            self.calls.append({"query": query, **kwargs})
            return self.replies.pop(0)

        patcher = mock.patch("llm.retrievers.web.search.fetch_web_results", side_effect=fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_news_goes_to_the_news_engines_without_categories(self):
        self.replies = [outcome([hit(i) for i in range(5)]), outcome([])]

        await search_web("台股 收盤", settings=TWO_WAY, categories="news")

        news, recent = self.calls
        self.assertEqual((news["engines"], news["categories"], news["time_range"]),
                         ("duckduckgo news", None, None))                               # 新聞引擎不限時間
        self.assertEqual((recent["engines"], recent["categories"], recent["time_range"]),
                         ("yahoo", None, TWO_WAY.news_recent_time_range))               # 一般引擎限最近一段

    async def test_the_defaults_ask_neither_duckduckgo_nor_bing(self):
        settings = AskAIWebSettings()
        self.assertEqual(settings.default_engines.split(","), ["yahoo", "wikipedia"], "全文引擎只有 yahoo")
        self.assertEqual((settings.news_engines, settings.news_recent_engines, settings.news_recent_time_range),
                         ("", "yahoo", "month"), "新聞不問新聞引擎，只走一般引擎限最近一個月那一路")
        for name in ("default_engines", "news_engines", "news_recent_engines"):
            for engine in ("duckduckgo", "bing"):
                self.assertNotIn(engine, getattr(settings, name), f"{name}: {engine}")
        self.assertEqual((ONE_WAY.news_engines, ONE_WAY.news_recent_engines),
                         (settings.news_engines, settings.news_recent_engines), "下面「只有一路」測的就是預設的樣子")

    async def test_news_with_only_the_general_engine_sends_one_request(self):
        import gc
        import warnings

        self.replies = [outcome([hit(i, "y") for i in range(5)])]
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            result = await search_web("台股 收盤", settings=ONE_WAY, categories="news")
            gc.collect()

        (only,) = self.calls
        self.assertEqual((only["engines"], only["categories"], only["time_range"], only["limit"]),
                         ("yahoo", None, ONE_WAY.news_recent_time_range, ONE_WAY.top_k * 4),
                         "只問一般引擎、限最近一段時間、多抓幾倍再排；沒有對空的新聞引擎送請求")
        self.assertEqual(len(result.results), 5)
        self.assertNotIn("fallback", result.meta, "夠多就不補查")
        self.assertEqual(result.meta["recent"], {"engines": None, "time_range": "month", "result_count": 5, "error": None})
        self.assertNotIn("dated", result.meta)
        self.assertFalse([w for w in caught if "never awaited" in str(w.message)], "沒有建了卻沒等的請求")

        self.calls.clear()
        self.replies = [outcome([hit(i, "y") for i in range(5)])]
        await search_web("台股 開盤", settings=ONE_WAY, categories="news", time_range="day")
        self.assertEqual(self.calls[0]["time_range"], "day", "呼叫端指定了時間範圍就照它查")

    async def test_one_way_news_is_newest_first_and_cut_after_sorting(self):
        # 相關度排第 8 的最新那則要排第一：先多抓、排好再取前幾筆
        dated = [hit(i, "y", date=f"2026-09-{10 + i:02d}") for i in range(1, 8)] + [hit(8, "y", date="2026-10-16"), hit(9, "y")]
        self.replies = [outcome(dated)]

        result = await search_web("鳴潮 改版", settings=ONE_WAY, categories="news")

        self.assertEqual([r.title for r in result.results], ["y8", "y7", "y6", "y5", "y4"])
        self.assertEqual(result.meta["result_count"], ONE_WAY.top_k)

        self.calls.clear()
        self.replies = [outcome([hit(1, "y", date="2026-10-10"), hit(2, "y"), hit(3, "y", date="2026-10-16")])]
        result = await search_web("颱風", settings=ONE_WAY, categories="news")
        self.assertEqual([r.title for r in result.results], ["y3", "y1", "y2"], "沒日期的接在後面")

    async def test_one_way_news_that_is_thin_is_topped_up_from_general_engines(self):
        self.replies = [outcome([hit(1, "y", date="2026-11-02")]), outcome([hit(1, "y"), hit(2, "b"), hit(3, "b")])]

        result = await search_web("NBA 戰績", settings=ONE_WAY, categories="news", time_range="week")

        primary, top_up = self.calls
        self.assertEqual((primary["engines"], primary["time_range"]), ("yahoo", "week"))
        self.assertEqual((top_up["engines"], top_up["categories"], top_up["time_range"]), (None, None, None),
                         "結果太少：換通用引擎、不限時間補查")
        self.assertEqual([r.title for r in result.results], ["y1", "b2", "b3"], "新聞那一路的在前、同一頁只留一筆")
        self.assertTrue(result.meta["fallback"]["attempted"])

    async def test_one_way_news_that_did_not_answer_counts_as_broken(self):
        """只有一路時，那一路出錯或它的引擎沒回應就是這次壞了：重查一次，不拿通用引擎補查蓋過去。"""
        from llm.retrievers.web.searxng import service_broken

        def side(error=None, silent=()):
            return WebRetrievalOutcome(results=[], meta={"error": error, "engines": "yahoo",
                                                         "unresponsive_engines": [list(item) for item in silent]})

        silent = side(silent=[("yahoo", "Suspended: timeout")])
        cases = {  # 出錯不補查：兩次都是新聞那一趟；引擎沒回應（沒出錯、0 筆）會補查：新聞、補查、重查的新聞、補查
            "逾時": ([side(error="timeout")] * 2, "timeout"),
            "Yahoo 這次沒回應": ([silent, outcome([]), silent, outcome([])], "引擎全沒回應"),
        }
        for label, (replies, reason) in cases.items():
            with self.subTest(label):
                self.calls.clear()
                web_search_module._cache.clear()
                self.replies = list(replies)
                with mock.patch("llm.retrievers.web.search.asyncio.sleep", new=mock.AsyncMock()):
                    result = await search_web(f"颱風 {label}", settings=ONE_WAY, categories="news")
                self.assertEqual(result.meta["retried_after"], reason, "壞了：同一條路由重查一次")
                self.assertEqual(service_broken(result), reason, "重查還是一樣就是沒查成")
                self.assertEqual([call["engines"] for call in self.calls if call["engines"]], ["yahoo", "yahoo"])

        self.calls.clear()
        self.replies = [side(), outcome([])]
        result = await search_web("颱風 查不到", settings=ONE_WAY, categories="news")
        self.assertIsNone(service_broken(result), "Yahoo 有回、只是查不到：不算壞")
        self.assertNotIn("retried_after", result.meta)

    async def test_news_with_only_the_news_engine_filters_by_date_itself(self):
        from datetime import datetime, timedelta
        from sys_settings.time_settings import APP_TZ
        today = datetime.now(APP_TZ).date()
        fresh, old = today.isoformat(), (today - timedelta(days=3)).isoformat()
        self.replies = [outcome([hit(1, date=old), hit(2, date=fresh), hit(3), hit(4, date=fresh)])]

        result = await search_web("新顯卡", settings=ONLY_NEWS, categories="news", time_range="day")

        (only,) = self.calls
        self.assertEqual((only["engines"], only["time_range"]), ("duckduckgo news", None), "新聞引擎不帶時間範圍")
        self.assertEqual([r.title for r in result.results], ["a2", "a4", "a3"], "三天前的抓回來再濾掉")

    async def test_news_needs_at_least_one_engine(self):
        """新聞兩路的引擎都空的設定建不起來：主搜沒有東西可問的話，結果分不出是查過了沒有還是根本沒查。只設其中
        一路各自建得起來。繞過驗證的設定走到查新聞那一步直接丟錯，不送請求。"""
        from pydantic import ValidationError

        for news, recent in (("", ""), ("  ", ""), ("", " \t"), ("  ", "  ")):
            with self.assertRaises(ValidationError, msg=repr((news, recent))) as caught:
                AskAIWebSettings(news_engines=news, news_recent_engines=recent)
            self.assertIn("news_recent_engines", str(caught.exception), "訊息講得出要設哪一個")
        self.assertEqual(AskAIWebSettings(news_engines="", news_recent_engines="yahoo").news_recent_engines, "yahoo")
        self.assertEqual(AskAIWebSettings(news_engines="duckduckgo news", news_recent_engines="").news_engines,
                         "duckduckgo news")
        self.assertEqual(AskAIWebSettings().news_recent_engines, "yahoo", "預設值自己過得了")

        bypassed = SETTINGS.model_copy(update={"news_engines": "", "news_recent_engines": " "})      # model_copy 不跑驗證
        with self.assertRaises(ValueError):
            await search_web("颱風", settings=bypassed, categories="news")
        self.assertEqual(self.calls, [], "沒有對空的引擎名單送請求，也沒有拿通用引擎補查頂替")

    async def test_a_blank_engine_list_counts_as_not_set(self):
        blank_news = AskAIWebSettings(top_k=5, fallback_min_results=3, retry_delay_seconds=0, news_engines="  ",
                                      news_recent_engines=" yahoo ")
        self.replies = [outcome([hit(i, "y") for i in range(5)])]

        await search_web("台股 收盤", settings=blank_news, categories="news")

        self.assertEqual([call["engines"] for call in self.calls], ["yahoo"],
                         "只有空白的那一路當成沒設、不送；名稱前後的空白也不送出去")

    async def test_a_time_range_never_reaches_the_news_engine_but_still_filters_its_results(self):
        from datetime import datetime, timedelta
        from sys_settings.time_settings import APP_TZ
        today = datetime.now(APP_TZ).date()
        fresh, old = today.isoformat(), (today - timedelta(days=3)).isoformat()
        self.replies = [outcome([hit(1, date=fresh), hit(2, date=old), hit(3)]), outcome([hit(4, "y")]), outcome([])]

        result = await search_web("新顯卡", settings=TWO_WAY, categories="news", time_range="day")

        news, recent = self.calls[:2]
        self.assertIsNone(news["time_range"], "新聞引擎不支援時間範圍：帶了 SearXNG 會整個跳過它")
        self.assertEqual("day", recent["time_range"], "一般引擎照指定的查")
        self.assertEqual(["a1", "a3", "y4"], [r.title for r in result.results], "三天前的濾掉，沒日期的留著排後面")

    async def test_news_asks_both_sides_at_once(self):
        started = []
        both = asyncio.Event()

        async def slow_fetch(query, **kwargs):
            started.append(kwargs["engines"])
            if len(started) == 2:
                both.set()
            await asyncio.wait_for(both.wait(), 1)       # 一路查完才送另一路的話，這裡等不到
            return outcome([hit(len(started), kwargs["engines"][0]), hit(9, kwargs["engines"][0])])

        with mock.patch("llm.retrievers.web.search.fetch_web_results", side_effect=slow_fetch):
            result = await search_web("颱風", settings=TWO_WAY, categories="news")
        self.assertEqual(started, ["duckduckgo news", "yahoo"])
        self.assertEqual(len(result.results), 4)

    async def test_news_is_newest_first_with_undated_results_last(self):
        self.replies = [outcome([hit(1, date="2026-10-10"), hit(2, date="2026-10-16"), hit(3), hit(4, date="2026-10-14")]),
                        outcome([hit(9, "b"), hit(2, date="2026-10-16")])]           # 同一個網址兩邊都有：只留一份

        result = await search_web("颱風", settings=TWO_WAY, categories="news")

        self.assertEqual([r.title for r in result.results], ["a2", "a4", "a1", "a3", "b9"])
        self.assertNotIn("fallback", result.meta, "合起來夠多就不補查")

    async def test_the_same_page_written_differently_is_kept_once(self):
        # 和 hit() 同一頁，只差 http、www.、結尾斜線與追蹤參數
        def written_differently(n, prefix="a", **kwargs):
            return WebResult(title=f"dup{n}", url=f"http://www.{prefix}.example/{n}/?utm_source=x", snippet="s",
                             engine="yahoo", **kwargs)

        self.replies = [outcome([hit(1, date="2026-11-01"), hit(2, date="2026-11-02")]),
                        outcome([written_differently(1), hit(3, "y", date="2026-11-03")])]
        news = await search_web("颱風", settings=TWO_WAY, categories="news")
        self.assertEqual([r.title for r in news.results], ["y3", "a2", "a1"], "新聞兩路的同一頁只留一筆")

        self.calls.clear()
        self.replies = [outcome([hit(1), hit(2)]), outcome([written_differently(2), hit(3, "b"), hit(4, "b")])]
        topped_up = await search_web("颱風 動態", settings=SETTINGS, time_range="day")
        self.assertEqual([r.title for r in topped_up.results], ["a1", "a2", "b3", "b4"], "補查的同一頁只留一筆")

    async def test_dated_results_from_the_general_engine_are_sorted_with_the_news(self):
        self.replies = [outcome([hit(1, date="2026-11-01"), hit(2, date="2026-11-20")]),
                        outcome([hit(7, "y"), hit(8, "y", date="2026-11-25T08:00:00+08:00"), hit(9, "y", date="2026-11-10")])]

        result = await search_web("台積電 營收", settings=TWO_WAY, categories="news")

        self.assertEqual([r.title for r in result.results], ["y8", "a2", "y9", "a1", "y7"])

    async def test_news_is_sorted_over_more_than_the_top_k_before_cutting(self):
        # SearXNG 回的是相關度順序；只抓前 5 筆再排，相關度第 6 名以後的新聞永遠進不來
        dated = [hit(i, date=f"2026-09-{10 + i:02d}") for i in range(1, 8)] + [hit(8, date="2026-10-16")]
        self.replies = [outcome(dated), outcome([])]

        result = await search_web("鳴潮 改版", settings=TWO_WAY, categories="news")

        self.assertEqual(SETTINGS.top_k * 4, self.calls[0]["limit"], "有日期的那次多抓幾倍")
        self.assertEqual("a8", result.results[0].title, "最新的排第一，就算相關度排在第 8")
        self.assertEqual(SETTINGS.top_k, len(result.results))

    async def test_default_engines_leave_bing_out(self):
        # 24 小時穩定度測試：bing 對題只七成、常回 0 筆，回垃圾時 SearXNG 不算錯誤、會直接混進結果（出過成人內容）
        engines = AskAIWebSettings().default_engines.split(",")
        self.assertNotIn("bing", engines)
        self.assertNotIn("duckduckgo", engines, "三成的查詢沒回應、常被要求驗證：留著只是多等")
        self.assertIn("yahoo", engines)

    async def test_only_the_general_engines_ask_wikipedia(self):
        settings = AskAIWebSettings()
        self.assertIn("wikipedia", settings.default_engines.split(","))
        for name in ("news_engines", "news_recent_engines", "weather_engines", "currency_engines"):
            self.assertNotIn("wikipedia", getattr(settings, name), name)

    async def test_news_where_neither_side_answered_counts_as_broken(self):
        """有日期那一路逾時、沒日期那一路的引擎沒回應：兩路都沒查成，要看得出壞了（重查、Claude 備援才會接手）；
        只有一路沒查成、另一路的引擎有回應（只是查不到）不算壞。"""
        from llm.retrievers.web.searxng import service_broken

        def side(engines, error=None, silent=()):
            return WebRetrievalOutcome(results=[], meta={"error": error, "engines": engines,
                                                         "unresponsive_engines": [list(item) for item in silent]})

        dated_timeout = side("duckduckgo news", error="timeout")
        recent_silent = side("yahoo", silent=[("yahoo", "Suspended: timeout")])
        self.replies = [dated_timeout, recent_silent, outcome([], error="timeout"),     # 第一次：兩路都沒查成，補查也逾時
                        side("duckduckgo news"), outcome([hit(1, "b")]), outcome([])]   # 重查：結果少，照樣補查
        with mock.patch("llm.retrievers.web.search.asyncio.sleep", new=mock.AsyncMock()):
            result = await search_web("颱風", settings=TWO_WAY, categories="news")
        self.assertEqual(result.meta["retried_after"], "引擎全沒回應", "兩路都沒查成：重查一次")
        self.assertEqual([r.title for r in result.results], ["b1"])

        self.calls.clear()
        web_search_module._cache.clear()
        self.replies = [dated_timeout, side("yahoo"), outcome([], error="timeout")]
        result = await search_web("颱風 2", settings=TWO_WAY, categories="news")
        self.assertIsNone(service_broken(result), "一般引擎那一路有回應、只是查不到：不算壞")
        self.assertNotIn("retried_after", result.meta)

    async def test_news_with_one_side_failing_is_not_a_failed_search(self):
        self.replies = [outcome([], error="timeout"), outcome([hit(i, "b") for i in range(3)])]

        result = await search_web("颱風", settings=TWO_WAY, categories="news")

        self.assertIsNone(result.meta["error"])
        self.assertEqual(len(result.results), 3)
        self.assertEqual(result.meta["recent"]["result_count"], 3)

    async def test_too_few_narrow_results_are_topped_up_from_general_engines(self):
        self.replies = [outcome([hit(1), hit(2)]),
                        outcome([hit(2), hit(3, "b"), hit(4, "b"), hit(5, "b"), hit(6, "b")])]

        result = await search_web("颱風 動態", settings=SETTINGS, time_range="day", language="zh-TW")

        primary, fallback = self.calls
        self.assertEqual(primary["time_range"], "day")
        self.assertEqual((fallback["engines"], fallback["categories"], fallback["time_range"], fallback["language"]),
                         (None, None, None, "zh-TW"))
        self.assertEqual([r.title for r in result.results], ["a1", "a2", "b3", "b4", "b5"])   # 主搜在前、去重、top_k
        self.assertEqual(result.meta["fallback"]["result_count"], 5)
        self.assertEqual(result.meta["result_count"], 5)

    async def test_a_category_alone_is_narrow_too(self):
        self.replies = [outcome([hit(1)]), outcome([hit(2, "b"), hit(3, "b")])]

        result = await search_web("鳴潮 鄉民", settings=SETTINGS, categories="social media")

        primary, fallback = self.calls
        self.assertEqual((primary["categories"], primary["time_range"]), ("social media", None))
        self.assertEqual((fallback["categories"], fallback["time_range"]), (None, None))
        self.assertEqual([r.title for r in result.results], ["a1", "b2", "b3"])

    async def test_empty_fallback_keeps_the_primary_results(self):
        self.replies = [outcome([hit(1)]), outcome([]), outcome([])]      # 有日期的、沒日期的、補查

        result = await search_web("NBA 戰績", settings=TWO_WAY, categories="news", time_range="week")

        self.assertEqual([r.title for r in result.results], ["a1"])
        self.assertTrue(result.meta["fallback"]["attempted"])

    async def test_the_top_up_says_whether_it_broke_so_a_clean_one_counts_as_searched(self):
        # 走真的 `_search`，只換 `fetch_web_results`：主搜要用的引擎全沒回應（沒出錯、0 筆）才會補查
        from llm.retrievers.intel.client import search_failure
        from llm.retrievers.web.searxng import service_broken, worth_retry
        from llm.retrievers.web.tools import outcome_from_payload, outcome_payload

        def reply(*, engines, error=None, silent=()):
            return WebRetrievalOutcome(results=[], meta={"result_count": 0, "error": error, "engines": engines,
                                                         "unresponsive_engines": [list(item) for item in silent]})

        primary = reply(engines="yahoo", silent=[("yahoo", "timeout")])
        cases = {
            "補查正常回 0 筆": (reply(engines="duckduckgo"), None, None),
            "補查逾時": (reply(engines="duckduckgo", error="timeout"), "timeout", "引擎全沒回應"),
            "補查出錯（5xx）": (reply(engines="duckduckgo", error="http_502"), "http_502", "引擎全沒回應"),
            "補查的引擎也全沒回應": (reply(engines="duckduckgo", silent=[("duckduckgo", "CAPTCHA")]),
                             "引擎全沒回應", "引擎全沒回應"),
        }
        for label, (top_up, broken, failure) in cases.items():
            with self.subTest(label):
                self.calls.clear()
                self.replies = [primary, top_up]
                result = await web_search_module._search("颱風 動態", settings=SETTINGS, categories=None, time_range="day",
                                                         language=None, engines=None, log=web_search_module.logger)
                self.assertEqual(len(self.calls), 2, "主搜沒出錯、結果太少：有補查")
                self.assertEqual(result.meta["fallback"]["broken"], broken)
                self.assertEqual((service_broken(result), worth_retry(result)), ("引擎全沒回應", True),
                                 "要不要重查、要不要接備援照舊看主搜：語意不變")
                back = outcome_from_payload(json.loads(json.dumps(outcome_payload(result), ensure_ascii=False)))
                self.assertEqual(back.meta["fallback"], result.meta["fallback"], "經 search-mcp 回給 bot 之後還在")
                self.assertEqual(search_failure(back), failure, "補查正常做完就是查過了；補查也壞了才算沒查成")

    async def test_no_fallback_when_it_would_not_help(self):
        cases = {
            # SearXNG 本身壞了：換引擎補查也一樣
            "主搜出錯（重查一次也出錯）": ([outcome([], error="timeout")] * 2, {"time_range": "day"}),
            "結果夠多": ([outcome([hit(i) for i in range(3)])], {"time_range": "day"}),
            "本來就是通用不限時": ([outcome([hit(1)])], {}),
        }
        for label, (replies, route) in cases.items():
            with self.subTest(label):
                self.calls.clear()
                self.replies = list(replies)
                result = await search_web("q", settings=SETTINGS, **route)
                self.assertEqual(len(self.calls), len(replies))
                self.assertNotIn("fallback", result.meta)

    async def test_a_passing_failure_is_retried_once(self):
        self.replies = [outcome([], error="timeout"), outcome([hit(1)])]
        with mock.patch("llm.retrievers.web.search.asyncio.sleep", new=mock.AsyncMock()) as sleep:
            result = await search_web("颱風", settings=AskAIWebSettings(top_k=5, retry_delay_seconds=1.5))
        sleep.assert_awaited_once_with(1.5)
        self.assertEqual([r.title for r in result.results], ["a1"])
        self.assertEqual(result.meta["retried_after"], "timeout")
        self.assertEqual([c["query"] for c in self.calls], ["颱風", "颱風"], "同一個查詢、同一條路由")

    async def test_the_retry_and_top_up_lines_keep_the_query_in_debug(self):
        self.replies = [outcome([], error="timeout"), outcome([hit(1)])]
        with self.assertLogs("llm.retrievers.web.search", "DEBUG") as logs:
            await search_web("颱風 動態", settings=SETTINGS)
        assert_only_in_debug(self, logs.records, ["颱風"], summary="重查")

        self.replies = [outcome([hit(1)]), outcome([hit(2, "b")])]
        with self.assertLogs("llm.retrievers.web.search", "DEBUG") as logs:
            await search_web("地震 速報", settings=SETTINGS, time_range="day")
        assert_only_in_debug(self, logs.records, ["地震"], summary="補查")

    async def test_no_retry_when_asking_again_would_not_help(self):
        blocked = WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo,duckduckgo", "unresponsive_engines": [
            ["yahoo", "Suspended: access denied"], ["duckduckgo", "CAPTCHA"]]})
        for label, first in (("SearXNG 回 4xx", outcome([], error="http_403")), ("引擎全被擋", blocked),
                             ("查不到", outcome([])), ("有結果", outcome([hit(1)], error="timeout"))):
            with self.subTest(label):
                self.calls.clear()
                web_search_module._cache.clear()
                self.replies = [first]
                await search_web("q", settings=SETTINGS)
                self.assertEqual(len(self.calls), 1)

    async def test_the_same_query_soon_after_reuses_the_last_answer(self):
        self.replies = [outcome([hit(i) for i in range(5)])]

        first = await search_web("颱風 動態", settings=SETTINGS)
        again = await search_web("颱風 動態", settings=SETTINGS)

        self.assertEqual(len(self.calls), 1)
        self.assertEqual([r.title for r in again.results], [r.title for r in first.results])
        self.assertTrue(again.meta["cached"])
        self.replies = [outcome([hit(i, "b") for i in range(5)])]
        await search_web("颱風 動態", settings=SETTINGS, time_range="day")    # 路由不同就重查
        self.assertEqual(len(self.calls), 2)

    async def test_errors_and_empty_answers_are_not_remembered(self):
        for label, first in (("出錯", [outcome([], error="timeout")] * 2), ("0 筆", [outcome([])])):
            with self.subTest(label):
                self.calls.clear()
                self.replies = [*first, outcome([hit(1)])]
                await search_web(f"颱風 {label}", settings=SETTINGS)
                await search_web(f"颱風 {label}", settings=SETTINGS)
                self.assertEqual(len(self.calls), len(first) + 1)

    async def test_direct_answers_survive_the_cache_and_the_top_up(self):
        # 只有直接答案、沒有網頁也算有結果，照樣記進快取（網頁和答案都沒有才不記）
        self.replies = [outcome([], answers=["1.0 USD = 31.96 TWD"])]
        await search_web("1 USD to TWD", settings=SETTINGS)
        again = await search_web("1 USD to TWD", settings=SETTINGS)
        self.assertEqual((len(self.calls), again.answers), (1, ["1.0 USD = 31.96 TWD"]))

        self.replies = [outcome([hit(1)], answers=["颱風警報"]), outcome([hit(2, "b")])]
        topped_up = await search_web("颱風", settings=SETTINGS, time_range="day")
        self.assertEqual(topped_up.answers, ["颱風警報"])
        self.replies = [outcome([hit(1)], answers=["颱風警報"]), outcome([])]
        not_found = await search_web("颱風 2", settings=SETTINGS, time_range="day")
        self.assertEqual(not_found.answers, ["颱風警報"])

    async def test_named_engines_skip_the_category_choice(self):
        self.replies = [outcome([], answers=["Taipei 天氣"]), outcome([], answers=["1 USD = 31.96 TWD"])]

        await search_web("Taipei", settings=SETTINGS, engines="openmeteo", language="en")
        await search_web("Taipei", settings=SETTINGS, engines="currency", language="en")    # 引擎不同就不共用快取

        weather, currency = self.calls
        self.assertEqual((weather["engines"], weather["categories"], weather["language"]), ("openmeteo", None, "en"))
        self.assertEqual(currency["engines"], "currency")

    async def test_incomplete_results_are_not_remembered(self):
        partial = WebRetrievalOutcome(results=[hit(i) for i in range(5)],
                                      meta={"error": None, "unresponsive_engines": [["duckduckgo", "timeout"]]})
        self.replies = [partial, outcome([hit(i) for i in range(5)])]
        await search_web("颱風", settings=SETTINGS)
        await search_web("颱風", settings=SETTINGS)
        self.assertEqual(len(self.calls), 2)

    async def test_the_top_up_keeps_what_the_first_search_saw(self):
        """補查合併後 meta 的其他欄位是補查那次的：主搜的沒回應引擎要另外留，答案數照合併後的答案重算。"""
        primary = WebRetrievalOutcome(results=[hit(1)], answers=["颱風警報"],
                                      meta={"error": None, "unresponsive_engines": [["duckduckgo", "CAPTCHA"]]})
        self.replies = [primary, outcome([hit(2, "b"), hit(3, "b")])]

        merged = await search_web("颱風", settings=SETTINGS, time_range="day")

        self.assertEqual(merged.meta["primary_unresponsive_engines"], [["duckduckgo", "CAPTCHA"]])
        self.assertEqual(merged.meta["answer_count"], 1)

    async def test_cache_can_be_turned_off(self):
        no_cache = AskAIWebSettings(top_k=5, fallback_min_results=3, cache_seconds=0)
        self.replies = [outcome([hit(i) for i in range(5)]), outcome([hit(i) for i in range(5)])]
        await search_web("颱風", settings=no_cache)
        await search_web("颱風", settings=no_cache)
        self.assertEqual(len(self.calls), 2)


class ServiceBrokenTests(unittest.TestCase):
    """SearXNG 這次是不是壞了：連不上、回錯、要用的引擎全沒回應才算；查不到、有結果或直接答案都不算。"""

    def outcome(self, results=(), answers=(), **meta):
        return WebRetrievalOutcome(results=list(results), meta=meta, answers=list(answers))

    def test_kinds(self):
        from llm.retrievers.web.searxng import service_broken
        hit = WebResult(title="t", url="https://a.example", snippet="s", engine="yahoo", published_date=None)
        self.assertEqual(service_broken(self.outcome(error="timeout")), "timeout")
        self.assertEqual(service_broken(self.outcome(error=None, engines="yahoo,duckduckgo",
                                                     unresponsive_engines=[["yahoo", "CAPTCHA"], ["duckduckgo", "timeout"]])),
                         "引擎全沒回應")
        self.assertIsNone(service_broken(self.outcome(error=None, engines="yahoo,duckduckgo",
                                                      unresponsive_engines=[["yahoo", "CAPTCHA"]])), "還有引擎回了：只是查不到")
        self.assertIsNone(service_broken(self.outcome(error=None, engines="yahoo")), "查不到不算壞")
        self.assertIsNone(service_broken(self.outcome([hit], error="http_500")), "有結果就不算壞")
        self.assertIsNone(service_broken(self.outcome(answers=["1 USD = 32 TWD"], error="timeout")))

    def test_a_wiki_card_alone_does_not_make_the_search_work(self):
        from llm.retrievers.web.searxng import service_broken, worth_retry
        card = WebResult(title="鳴潮", url="https://zh.wikipedia.org/wiki/x", snippet="s", engine="wikipedia")
        engines = "yahoo,duckduckgo,wikipedia"
        silent = self.outcome([card], engines=engines, unresponsive_engines=[["yahoo", "timeout"], ["duckduckgo", "CAPTCHA"]])
        self.assertEqual(service_broken(silent), "引擎全沒回應", "其他引擎全沒回應：只有維基那筆也算壞")
        self.assertTrue(worth_retry(silent))
        self.assertIsNone(service_broken(self.outcome([card], engines=engines)), "其他引擎有回、只是查不到")
        blocked = self.outcome(engines=engines, unresponsive_engines=[
            ["yahoo", "CAPTCHA"], ["duckduckgo", "CAPTCHA"], ["wikipedia", "timeout"]])
        self.assertEqual(service_broken(blocked), "引擎全沒回應")
        self.assertFalse(worth_retry(blocked), "其他引擎全被擋：維基只是慢也不值得重查")
        self.assertIsNone(service_broken(self.outcome([card], engines="wikipedia")), "只指定維基時看它自己")

    def test_with_yahoo_as_the_only_full_text_engine(self):
        """預設的一般搜尋只剩 Yahoo 一個全文引擎（維基只認條目名稱、不算數）：它沒回應就是壞了。"""
        from llm.retrievers.web import searxng
        from llm.retrievers.web.searxng import service_broken, worth_retry
        engines = AskAIWebSettings().default_engines
        self.assertEqual(engines, "yahoo,wikipedia")
        card = WebResult(title="鳴潮", url="https://zh.wikipedia.org/wiki/x", snippet="s", engine="wikipedia")
        slow = self.outcome([card], engines=engines, unresponsive_engines=[["yahoo", "timeout"]])
        self.assertEqual(service_broken(slow), "引擎全沒回應", "Yahoo 沒回應：就算拿到維基那一筆也算壞")
        self.assertTrue(worth_retry(slow), "只是慢：值得重查")
        blocked = self.outcome(engines=engines, unresponsive_engines=[["yahoo", "CAPTCHA"]])
        self.assertEqual(service_broken(blocked), "引擎全沒回應")
        self.assertFalse(worth_retry(blocked), "被擋：再問一次也一樣，交給備援")
        self.assertIsNone(service_broken(self.outcome(engines=engines)), "Yahoo 回了、查不到：不算壞")
        self.assertIsNone(service_broken(self.outcome(engines=engines, unresponsive_engines=[["wikipedia", "timeout"]])),
                          "維基沒回應不算數")
        self.assertIsNone(service_broken(self.outcome([card], engines=engines)), "Yahoo 回 0 筆、維基有條目：查過了")

        self.addCleanup(searxng._blocked_until.clear)
        searxng._blocked_until["yahoo"] = time.monotonic() + 600
        self.assertEqual(searxng._usable_engines(engines), (engines, []),
                         "暫避中也照樣送：略過它就只剩維基，等於沒查")

    def test_worth_retry_only_when_it_may_pass(self):
        from llm.retrievers.web.searxng import worth_retry
        both = "yahoo,duckduckgo"
        self.assertTrue(worth_retry(self.outcome(error="timeout")))
        self.assertTrue(worth_retry(self.outcome(error="http_502")))
        self.assertTrue(worth_retry(self.outcome(error="client_error:ClientConnectorError")))
        self.assertTrue(worth_retry(self.outcome(engines=both, unresponsive_engines=[["yahoo", "CAPTCHA"], ["duckduckgo", "timeout"]])),
                        "有一個只是慢")
        self.assertFalse(worth_retry(self.outcome(error="http_400")))
        self.assertFalse(worth_retry(self.outcome(engines=both, unresponsive_engines=[
            ["yahoo", "too many requests"], ["duckduckgo", "Suspended: access denied"]])), "全被擋：再問一次也一樣")
        self.assertFalse(worth_retry(self.outcome(engines="yahoo")), "查不到不算壞")


class DirectSearxngGuardTests(unittest.TestCase):
    def test_guard_flags_direct_calls(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.py"
            path.write_text(
                "from llm.retrievers import web\n"
                "async def f(q, s):\n"
                "    a = await web.fetch_web_results(q, settings=s)\n"
                "    b = await web.search_web(q, settings=s)\n",
                encoding="utf-8",
            )
            self.assertEqual(_find_direct_searxng_queries(path), [3])     # 第 3 行直接叫；第 4 行經 search_web，不算

    def test_guard_flags_searching_in_the_bots_own_process(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.py"
            path.write_text(
                "from llm.retrievers.web import search_web as search\n"
                "from llm.retrievers import web\n"
                "async def f(q, s, remote, extra):\n"
                "    a = await web.search_web(q, settings=s)\n"
                "    b = web.WebSearchTools(settings=s, instructions='')\n"
                "    c = web.WebSearchTools(settings=s, search=remote)\n"
                "    d = web.WebSearchTools(**extra)\n"
                "    return await remote(q)\n",
                encoding="utf-8",
            )
            self.assertEqual(_find_local_web_searches(path), [1, 4, 5], "import、直接叫、沒給 search= 的工具；給了的不算")

    def test_guard_flags_driving_the_browser_directly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.py"
            path.write_text(
                "from llm.retrievers.web import browser_search\n"
                "async def f(q, route, settings):\n"
                "    a = await browser_search.camofox_open('https://example.com', 's', settings)\n"
                "    b = await browser_search._open_page('https://example.com', 's', settings)\n"
                "    c = settings.camofox_url + '/tabs'\n"
                "    return await browser_search.search(q, route)\n",
                encoding="utf-8",
            )
            self.assertEqual(_find_direct_browser_opens(path), [3, 4, 5], "經 search 的不算")
        (rule,) = [rule for rule in RULES if rule.finder is _find_direct_browser_opens]
        self.assertTrue(rule.allows("llm/retrievers/web/browser_search.py"))
        for elsewhere in ("llm/mcp_server.py", "llm/retrievers/web/tools.py", "commands/llm_commands.py"):
            self.assertFalse(rule.allows(elsewhere), elsewhere)

    def test_only_search_mcp_and_the_web_package_may_search_here(self):
        (rule,) = [rule for rule in RULES if rule.finder is _find_local_web_searches]
        self.assertTrue(rule.allows("llm/mcp_server.py") and rule.allows("llm/retrievers/web/eval/evaluate.py"))
        for bot_side in ("commands/llm_commands.py", "llm/ambient/ambient_search.py", "llm/ambient/ambient_knowledge.py",
                         "commands/admin_status.py", "scripts/askai_eval/harness.py"):
            self.assertFalse(rule.allows(bot_side), bot_side)


# ── 瀏覽器備援（`llm/retrievers/web/browser_search.py`）──

BROWSER = BrowserSearchSettings(
    camofox_url="http://camofox.test:9377", camofox_user="t", ddg_region="tw-tzh", total_seconds=45, open_timeout_seconds=20,
    settle_seconds=4, poll_seconds=1, min_gap_seconds=5, engine_gap_seconds=12, daily_limit=60, engine_daily_limit=25,
    news_engine_daily_limit=10, blocked_cooldown_seconds=21600, unparsed_limit=3, layout_cooldown_seconds=86400,
    opener_retry_seconds=300, cache_seconds=600, max_results=10)
BROWSER_NOW = datetime(2026, 12, 18, 16, 0, tzinfo=APP_TZ)
#: 瀏覽器那張網路：search-mcp 擋這段子網裡的來源，閘道位址除外
NET = SimpleNamespace(mcp_blocked_subnets=("172.20.0.0/16",), mcp_allowed_gateways=("172.20.0.1",))
GENERAL = {"categories": None, "time_range": None, "language": None, "engines": None}
NEWS = {"categories": "news", "time_range": None, "language": None, "engines": None}

# 各引擎結果頁的樣本：照實際存下的頁面裁到只剩幾個結果區塊。標籤、class、連結的寫法照原樣，文字與網址換成中性的。
# DuckDuckGo 簡易頁面：連結包在 /l/?uddg= 裡。第三筆是第一筆同一頁的另一種寫法、第四筆是廣告、第五筆不是網頁
DDG_PAGE = """<html><head><title>鳴潮 官方公告 at DuckDuckGo</title></head><body><div id="links" class="results">
<div class="result results_links results_links_deep web-result "><div class="links_main links_deep result__body">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwutheringwaves.kurogames.com%2Fzh%2Dtw%2Fmain%2F&amp;rut=351f4dae">鳴潮官方網站- Wuthering Waves</a></h2>
  <div class="result__extras"><div class="result__extras__url">
    <span class="result__icon"><a rel="nofollow" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwutheringwaves.kurogames.com%2Fzh%2Dtw%2Fmain%2F&amp;rut=351f4dae"><img class="result__icon__img" width="16" height="16" alt="" src="//external-content.duckduckgo.com/ip3/wutheringwaves.kurogames.com.ico" name="i15"></a></span>
    <a class="result__url" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwutheringwaves.kurogames.com%2Fzh%2Dtw%2Fmain%2F&amp;rut=351f4dae">wutheringwaves.kurogames.com/zh-tw/main/</a></div></div>
  <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fwutheringwaves.kurogames.com%2Fzh%2Dtw%2Fmain%2F&amp;rut=351f4dae">《鳴潮》是一款開放世界動作遊戲，主打高自由度的動作戰鬥玩法與豐富多樣的開放世界探索。</a>
  <div class="clear"></div></div></div>
<div class="result results_links results_links_deep web-result "><div class="links_main links_deep result__body">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fzh.wikipedia.org%2Fzh%2Dtw%2F%25E9%25B3%25B4%25E6%25BD%25AE&amp;rut=2fcedbd5">鳴潮 - 維基百科，自由的百科全書</a></h2>
  <a class="result__snippet" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fzh.wikipedia.org%2Fzh%2Dtw%2F%25E9%25B3%25B4%25E6%25BD%25AE&amp;rut=2fcedbd5">《鳴潮》是庫洛遊戲開發的開放世界動作角色扮演遊戲。</a>
  <div class="clear"></div></div></div>
<div class="result results_links results_links_deep web-result "><div class="links_main links_deep result__body">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=http%3A%2F%2Fwww.wutheringwaves.kurogames.com%2Fzh%2Dtw%2Fmain%3Futm_source%3Dx&amp;rut=7e014260">鳴潮官方網站</a></h2>
  <a class="result__snippet" href="//duckduckgo.com/l/?uddg=http%3A%2F%2Fwww.wutheringwaves.kurogames.com%2Fzh%2Dtw%2Fmain%3Futm_source%3Dx&amp;rut=7e014260">同一頁的另一種寫法。</a>
  <div class="clear"></div></div></div>
<div class="result results_links results_links_deep result--ad "><div class="links_main links_deep result__body">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="https://duckduckgo.com/y.js?ad_domain=shop.example&amp;ad_provider=bingv7aa">廣告</a></h2>
  <a class="result__snippet" href="https://duckduckgo.com/y.js?ad_domain=shop.example&amp;ad_provider=bingv7aa">贊助內容。</a></div></div>
<div class="result results_links results_links_deep web-result "><div class="links_main links_deep result__body">
  <h2 class="result__title"><a rel="nofollow" class="result__a" href="//duckduckgo.com/l/?uddg=javascript%3Aalert%281%29&amp;rut=0000">不是網頁的連結</a></h2>
  <a class="result__snippet" href="//duckduckgo.com/l/?uddg=javascript%3Aalert%281%29&amp;rut=0000">不該收。</a></div></div>
</div></body></html>"""

# Bing：連結是 /ck/a?…&u=a1<base64url>。第三筆的 u 解不出來、第四筆沒有 a1 開頭
BING_PAGE = """<html><head><title>鳴潮 - 搜尋</title></head><body><ol id="b_results">
<li class="b_algo" data-id="" iid="SERP.5316" data-bm="6"><div class="b_tpcn"><a class="tilk" aria-label="kurogames.com" redirecturl="" tabindex="-1" target="_blank" href="https://www.bing.com/ck/a?!&amp;&amp;p=1e78011e&amp;ptn=3&amp;ver=2&amp;hsh=4&amp;fclid=01296ed4&amp;u=a1aHR0cHM6Ly93dXRoZXJpbmd3YXZlcy5rdXJvZ2FtZXMuY29tL3poLXR3L21haW4v&amp;ntb=1" h="ID=SERP,5113.1"><div class="tptxt"><div class="tptt">kurogames.com</div><div class="tpmeta"><div class="b_attribution" tabindex="-1"><cite>https://wutheringwaves.kurogames.com › zh-tw</cite></div></div></div></a></div><h2><a target="_blank" href="https://www.bing.com/ck/a?!&amp;&amp;p=1e78011e&amp;ptn=3&amp;ver=2&amp;hsh=4&amp;fclid=01296ed4&amp;u=a1aHR0cHM6Ly93dXRoZXJpbmd3YXZlcy5rdXJvZ2FtZXMuY29tL3poLXR3L21haW4v&amp;ntb=1" h="ID=SERP,5113.2">鳴潮官方網站 - Wuthering Waves</a></h2><div class="b_caption"><p class="b_lineclamp2" data-rslinkclamp-iid=""><span class="news_dt">2026年11月20日</span>&nbsp;· 《鳴潮》是一款開放世界動作遊戲，主打高自由度的動作戰鬥玩法 …</p></div></li>
<li class="b_algo" data-id="" iid="SERP.5330" data-bm="7"><h2><a target="_blank" href="https://www.bing.com/ck/a?!&amp;&amp;p=3012c501&amp;ptn=3&amp;ver=2&amp;hsh=4&amp;fclid=01296ed4&amp;u=a1aHR0cHM6Ly96aC53aWtpcGVkaWEub3JnL3poLXR3LyVFOSVCMyVCNCVFNiVCRCVBRQ&amp;ntb=1" h="ID=SERP,5127.2">鳴潮 - 維基百科，自由的百科全書</a></h2><div class="b_caption"><p class="b_lineclamp2" data-rslinkclamp-iid="">《鳴潮》是庫洛遊戲開發的開放世界動作角色扮演遊戲。</p></div></li>
<li class="b_algo" data-id="" iid="SERP.5344" data-bm="8"><h2><a target="_blank" href="https://www.bing.com/ck/a?!&amp;&amp;p=b22884ea&amp;ptn=3&amp;u=a1%%%&amp;ntb=1" h="ID=SERP,5141.2">連結解不出來的那筆</a></h2><div class="b_caption"><p class="b_lineclamp2">不該收。</p></div></li>
<li class="b_algo" data-id="" iid="SERP.5358" data-bm="9"><h2><a target="_blank" href="https://www.bing.com/ck/a?!&amp;&amp;p=c33995fb&amp;ptn=3&amp;u=aHR0cHM6Ly9mb3J1bS5nYW1lci5jb20udHcvQS5waHA_YnNuPTc0OTM0&amp;ntb=1" h="ID=SERP,5155.2">連結不是這種寫法的那筆</a></h2><div class="b_caption"><p class="b_lineclamp2">不該收。</p></div></li>
<li class="b_pag"><nav role="navigation" aria-label="更多結果"></nav></li>
</ol></body></html>"""

# Bing 新聞：連結直接是新聞網站的網址，時間在來源那一行的 aria-label。第四則的時間不是認得的寫法
BING_NEWS_PAGE = """<html><head><title>天氣 - 搜尋 News</title></head><body><div class="news_core"><div class="newscontainer">
<div class="news-card newsitem cardcommon" url="https://news.example.com/weather/1" data-url="https://news.example.com/weather/1" data-author="範例日報" title="週末北部降溫 低溫下探十二度"><div class="news-card-body card-with-cluster"><div class="image right"><a tabindex="-1" aria-hidden="true" target="_blank" class="imagelink" data-artpy="0" href="https://news.example.com/weather/1" h="ID=news,5080.1"><img tabindex="-1" width="234" height="132" class="rms_img" src="//th.bing.com/th?id=ONUT.x&amp;pid=News" loading="lazy"></a></div><div class="caption"><div class="t_s"><div class="t_t"><div class="source set_top"><a aria-label="搜尋來自 範例日報 的新聞" href="/news/search?q=site%3anews.example.com&amp;FORM=NWBCLM" h="ID=news,5083.1"><div class="publogo" data-priority="2" aria-hidden="true"></div>範例日報</a><span><span class="news-separator"></span></span><span tabindex="0" aria-label="8 小時前"><div class="ns_sc_tm" aria-hidden="true">8 小時</div></span></div><a target="_blank" class="title" data-artpy="0" data-author="範例日報" href="https://news.example.com/weather/1" h="ID=news,5080.2"><h2 class=" ns_hd_h2">週末北部降溫 低溫下探十二度</h2></a></div><div class="snippet" title="氣象單位表示，週末受東北季風影響，北部明顯降溫 ...">氣象單位表示，週末受東北季風影響，北部明顯降溫 ...</div></div></div></div>
<div class="news-card newsitem cardcommon" url="https://media.example.org/a/2" data-url="https://media.example.org/a/2" data-author="範例新聞網" title="東北季風增強 迎風面有雨"><div class="news-card-body card-with-cluster"><div class="caption"><div class="t_s"><div class="t_t"><div class="source set_top"><a aria-label="搜尋來自 範例新聞網 的新聞" href="/news/search?q=site%3amedia.example.org&amp;FORM=NWBCLM" h="ID=news,5091.1">範例新聞網</a><span><span class="news-separator"></span></span><span tabindex="0" aria-label="44 分鐘前"><div class="ns_sc_tm" aria-hidden="true">44 分鐘</div></span></div><a target="_blank" class="title" data-artpy="0" data-author="範例新聞網" href="https://media.example.org/a/2" h="ID=news,5088.2"><h2 class=" ns_hd_h2">東北季風增強 迎風面有雨</h2></a></div><div class="snippet" title="迎風面的北部、東半部有局部短暫雨 ...">迎風面的北部、東半部有局部短暫雨 ...</div></div></div></div>
<div class="news-card newsitem cardcommon" url="https://news.example.com/weather/3" data-url="https://news.example.com/weather/3" data-author="範例日報" title="上週寒流回顧"><div class="news-card-body card-with-cluster"><div class="caption"><div class="t_s"><div class="t_t"><div class="source set_top"><a aria-label="搜尋來自 範例日報 的新聞" href="/news/search?q=site%3anews.example.com&amp;FORM=NWBCLM" h="ID=news,5099.1">範例日報</a><span><span class="news-separator"></span></span><span tabindex="0" aria-label="3 天前"><div class="ns_sc_tm" aria-hidden="true">3 天</div></span></div><a target="_blank" class="title" data-artpy="0" data-author="範例日報" href="https://news.example.com/weather/3" h="ID=news,5096.2"><h2 class=" ns_hd_h2">上週寒流回顧</h2></a></div><div class="snippet" title="回顧上週的低溫紀錄 ...">回顧上週的低溫紀錄 ...</div></div></div></div>
<div class="news-card newsitem cardcommon" url="https://media.example.org/a/4" data-url="https://media.example.org/a/4" data-author="範例新聞網" title="冬季天氣展望"><div class="news-card-body card-with-cluster"><div class="caption"><div class="t_s"><div class="t_t"><div class="source set_top"><a aria-label="搜尋來自 範例新聞網 的新聞" href="/news/search?q=site%3amedia.example.org&amp;FORM=NWBCLM" h="ID=news,5107.1">範例新聞網</a><span><span class="news-separator"></span></span><span tabindex="0" aria-label="上個月"><div class="ns_sc_tm" aria-hidden="true">上個月</div></span></div><a target="_blank" class="title" data-artpy="0" data-author="範例新聞網" href="https://media.example.org/a/4" h="ID=news,5104.2"><h2 class=" ns_hd_h2">冬季天氣展望</h2></a></div><div class="snippet" title="今年冬季的氣溫展望 ...">今年冬季的氣溫展望 ...</div></div></div></div>
</div></div></body></html>"""

# Brave 新聞：連結包著來源、時間與標題。class 後面那串 svelte-… 每次改版都會換。第二則的時間只寫在摘要下面，
# 第三則的連結是站內的代碼（沒有真正的網址）
BRAVE_NEWS_PAGE = """<html><head><title>天氣 - Brave Search</title></head><body><div id="results">
<div class="snippet svelte-jmfu5f" data-pos="0" data-type="news" data-keynav="true"><div class="result-wrapper svelte-md19lk"><div class="result-content svelte-md19lk"><a href="https://news.example.com/weather/1" target="_self" class="l1 svelte-md19lk" rel="noopener"><div class="site-name-wrapper svelte-md19lk"><div class="favicon-wrapper svelte-md19lk"><img src="https://imgs.search.brave.com/x/rs:fit:32:32:1:0/g:ce/a" alt="" class="favicon news size-xs svelte-w2a9kc" loading="lazy"></div> <div class="site-name-content text-ellipsis svelte-md19lk"><span class="desktop-small-semibold t-secondary svelte-md19lk">Example Daily</span> <span class="age-header svelte-md19lk"><span class="age-separator desktop-small-regular svelte-md19lk">•</span> <span class="desktop-small-regular t-tertiary">5 hours ago</span></span></div></div> <div class="title line-clamp-2 svelte-md19lk" title="週末北部降溫 低溫下探十二度">週末北部降溫 低溫下探十二度</div></a> <div class="generic-snippet svelte-md19lk"><div class="content svelte-md19lk"><div class="description desktop-default-regular t-primary svelte-md19lk">氣象單位表示，週末受東北季風影響，北部明顯降溫。</div> <div class="age-snippet desktop-small-regular t-tertiary svelte-md19lk">5 hours ago</div></div> <div class="snippet-thumbnail-wrapper svelte-md19lk"><a href="https://news.example.com/weather/1" class="thumbnail svelte-1yrspal general" target="_self" rel="noopener" tabindex="-1"><img src="https://imgs.search.brave.com/y" alt="" width="112" height="112" loading="lazy" class="svelte-1yrspal"></a></div></div></div></div></div>
<div class="snippet svelte-jmfu5f" data-pos="1" data-type="news" data-keynav="true"><div class="result-wrapper svelte-md19lk"><div class="result-content svelte-md19lk"><a href="https://media.example.org/a/2" target="_self" class="l1 svelte-md19lk" rel="noopener"><div class="site-name-wrapper svelte-md19lk"><div class="site-name-content text-ellipsis svelte-md19lk"><span class="desktop-small-semibold t-secondary svelte-md19lk">Example News</span></div></div> <div class="title line-clamp-2 svelte-md19lk" title="東北季風增強 迎風面有雨">東北季風增強 迎風面有雨</div></a> <div class="generic-snippet svelte-md19lk"><div class="content svelte-md19lk"><div class="description desktop-default-regular t-primary svelte-md19lk">迎風面的北部、東半部有局部短暫雨。</div> <div class="age-snippet desktop-small-regular t-tertiary svelte-md19lk">2 days ago</div></div></div></div></div></div>
<div class="snippet svelte-jmfu5f" data-pos="2" data-type="news" data-keynav="true"><div class="result-wrapper svelte-md19lk"><div class="result-content svelte-md19lk"><a href="/go/v1#AUEChAeDEeWZayToeAEt4Za19bPnVloSK1NY9JTP" target="_self" class="l1 svelte-md19lk" rel="noopener"><div class="title line-clamp-2 svelte-md19lk" title="連結是站內代碼的那則">連結是站內代碼的那則</div></a> <div class="generic-snippet svelte-md19lk"><div class="content svelte-md19lk"><div class="description desktop-default-regular t-primary svelte-md19lk">不該收。</div> <div class="age-snippet desktop-small-regular t-tertiary svelte-md19lk">1 hour ago</div></div></div></div></div></div>
</div></body></html>"""

EMPTY_PAGE = "<html><head><title>q</title></head><body><div id='links'></div></body></html>"


def extract(name, html):
    """照引擎表的選擇器（`Engine.select`）從樣本取出每個結果區塊，做的事跟頁面裡跑的取出腳本一樣：每個區塊取連結的
    網址（照頁面網址補成完整的）、標題、摘要、時間，加上頁面標題、開頭的字、有沒有「查不到」的區塊。"""
    engine = browser_search.ENGINES[name]
    select, page_url = engine.select, engine.page_url("q", BROWSER)
    soup = BeautifulSoup(html, "html.parser")

    def pick(row, selector):
        css, _, attribute = selector.partition("@")
        node = row.select_one(css) if css else None
        if node is None:
            return ""
        return (node.get(attribute) or "").strip() if attribute else node.get_text(" ", strip=True)

    rows = []
    for row in soup.select(select.rows):
        link = row.select_one(select.link)
        rows.append({"title": pick(row, select.title) if select.title else (link.get_text(" ", strip=True) if link else ""),
                     "href": urljoin(page_url, link["href"]) if link is not None and link.get("href") else "",
                     "snippet": pick(row, select.snippet), "date": pick(row, select.date)})
    return {"url": page_url, "title": soup.title.get_text() if soup.title else "",
            "text": soup.get_text(" ", strip=True)[:600], "rows": rows,
            "nothing": bool(select.nothing and soup.select_one(select.nothing))}


def opened(name, html, status=200, navigated=True):
    return browser_search.OpenedPage(status, extract(name, html), navigated)


def read(name, html, **page):
    return browser_search.read_page(browser_search.ENGINES[name], opened(name, html, **page), now=BROWSER_NOW)


class BrowserPageTests(unittest.TestCase):
    """結果頁 → 結果（`read_page`）：選擇器對不對得上樣本的結構、連結怎麼還原、哪些不收、空頁怎麼判。"""

    def test_duckduckgo_links_are_unwrapped_and_only_web_pages_are_kept(self):
        page = read("duckduckgo", DDG_PAGE)
        self.assertEqual(page.verdict, browser_search.FOUND)
        self.assertEqual([(r.title, r.url, r.engine) for r in page.results], [
            ("鳴潮官方網站- Wuthering Waves", "https://wutheringwaves.kurogames.com/zh-tw/main/", "duckduckgo"),
            ("鳴潮 - 維基百科，自由的百科全書", "https://zh.wikipedia.org/zh-tw/%E9%B3%B4%E6%BD%AE", "duckduckgo"),
        ], "uddg 解出真正的網址；同一頁的另一種寫法、廣告、不是 http(s) 的都不收")
        self.assertIn("開放世界動作遊戲", page.results[0].snippet)
        self.assertIsNone(page.results[0].published_date)

    def test_bing_links_are_decoded_and_the_date_moves_out_of_the_snippet(self):
        page = read("bing", BING_PAGE)
        self.assertEqual([(r.title, r.url, r.published_date) for r in page.results], [
            ("鳴潮官方網站 - Wuthering Waves", "https://wutheringwaves.kurogames.com/zh-tw/main/", "2026-11-20"),
            ("鳴潮 - 維基百科，自由的百科全書", "https://zh.wikipedia.org/zh-tw/%E9%B3%B4%E6%BD%AE", None),
        ], "u 參數去掉 a1 再解 base64url；解不出來的、不是這種寫法的丟掉")
        self.assertTrue(page.results[0].snippet.startswith("《鳴潮》是一款"), page.results[0].snippet)

    def test_bing_news_reads_the_time_beside_the_source(self):
        page = read("bing_news", BING_NEWS_PAGE)
        self.assertEqual([(r.title, r.url, r.published_date) for r in page.results], [
            ("週末北部降溫 低溫下探十二度", "https://news.example.com/weather/1", "2026-12-18T08:00:00+08:00"),
            ("東北季風增強 迎風面有雨", "https://media.example.org/a/2", "2026-12-18T15:16:00+08:00"),
            ("上週寒流回顧", "https://news.example.com/weather/3", "2026-12-15T16:00:00+08:00"),
            ("冬季天氣展望", "https://media.example.org/a/4", None),
        ], "連結直接是新聞網站的；時間照現在往回算，認不得的寫法不給日期")
        self.assertIn("東北季風", page.results[0].snippet)

    def test_brave_news_takes_the_title_apart_from_the_source_line(self):
        page = read("brave_news", BRAVE_NEWS_PAGE)
        self.assertEqual([(r.title, r.url, r.published_date, r.snippet) for r in page.results], [
            ("週末北部降溫 低溫下探十二度", "https://news.example.com/weather/1", "2026-12-18T11:00:00+08:00",
             "氣象單位表示，週末受東北季風影響，北部明顯降溫。"),
            ("東北季風增強 迎風面有雨", "https://media.example.org/a/2", "2026-12-16T16:00:00+08:00",
             "迎風面的北部、東半部有局部短暫雨。"),
        ], "標題不含來源與時間；連結是站內代碼的那則沒有真正的網址，不收")

    def test_a_page_with_nothing_to_take(self):
        engine = browser_search.ENGINES["duckduckgo"]

        def verdict(data, status=200, navigated=True):
            return browser_search.read_page(engine, browser_search.OpenedPage(status, data, navigated),
                                            now=BROWSER_NOW).verdict

        empty = extract("duckduckgo", EMPTY_PAGE)
        self.assertEqual(verdict(empty), browser_search.UNPARSED, "開得了卻一筆都沒有")
        self.assertEqual(verdict({**empty, "nothing": True}), browser_search.NOTHING, "頁面自己說查不到")
        self.assertEqual(read("duckduckgo", "<html><body><div class='no-results'>No results.</div></body></html>").verdict,
                         browser_search.NOTHING)
        for text in ("Unfortunately, bots use DuckDuckGo too.", "請完成真人驗證", "Our systems have detected unusual traffic"):
            self.assertEqual(verdict({**empty, "text": text}), browser_search.BLOCKED, text)
        self.assertEqual(browser_search.read_page(
            browser_search.ENGINES["bing"],
            browser_search.OpenedPage(200, {**empty, "url": "https://www.bing.com/turing/captcha/challenge"}),
            now=BROWSER_NOW).verdict, browser_search.BLOCKED, "轉到驗證的網址也算")
        self.assertEqual((verdict(empty, status=403), verdict(empty, status=429)),
                         (browser_search.BLOCKED, browser_search.BLOCKED))
        self.assertEqual((verdict(empty, navigated=False), verdict(empty, status=503)),
                         (browser_search.FAILED, browser_search.FAILED), "沒載入成功是一時的，不算改版")
        unusable = {**empty, "text": "captcha", "rows": [{"title": "t", "href": "https://duckduckgo.com/y.js?x=1"}]}
        self.assertEqual(verdict(unusable), browser_search.UNPARSED, "有結果區塊卻沒有一筆能用：是拆不出來，不是被擋")
        self.assertEqual(verdict("不是物件"), browser_search.UNPARSED)

    def test_the_script_run_in_the_page_uses_the_same_selectors(self):
        for name, engine in browser_search.ENGINES.items():
            select = engine.select
            for selector in (select.rows, select.link, select.snippet, select.title, select.date, select.nothing):
                css = selector.partition("@")[0]
                if css:
                    self.assertIn(json.dumps(css), engine.script, f"{name}: {selector}")
        news = browser_search.ENGINES["bing_news"].script
        self.assertIn('attr(row.querySelector(".source span[aria-label]"), "aria-label")', news, "取屬性、不取畫面上的字")
        self.assertIn('title: text(row.querySelector(".title"))', browser_search.ENGINES["brave_news"].script)
        self.assertIn("title: text(a)", browser_search.ENGINES["bing"].script, "沒另外給標題的選擇器就用連結的字")
        self.assertNotIn("svelte", json.dumps([e.script for e in browser_search.ENGINES.values()]), "不寫會變的 class")

    def test_the_page_address_is_built_from_the_query_alone(self):
        query = "a b&kl=x#y/../鳴潮"
        escaped = "a%20b%26kl%3Dx%23y%2F..%2F%E9%B3%B4%E6%BD%AE"
        urls = {name: engine.page_url(query, BROWSER) for name, engine in browser_search.ENGINES.items()}
        self.assertEqual(urls, {
            "duckduckgo": f"https://html.duckduckgo.com/html/?q={escaped}&kl=tw-tzh",
            "bing": f"https://www.bing.com/search?q={escaped}&setlang=zh-Hant&cc=TW&mkt=zh-TW",
            "bing_news": f"https://www.bing.com/news/search?q={escaped}&setlang=zh-Hant&cc=TW&mkt=zh-TW",
            "brave_news": f"https://search.brave.com/news?q={escaped}",
        }, "查詢字整段跳脫：改不了主機、路徑與其他參數")

    def test_which_routes_go_to_which_engines(self):
        kind = browser_search.kind_of
        self.assertEqual(kind(GENERAL), "general")
        self.assertEqual(kind({**GENERAL, "language": "en"}), "general")
        self.assertEqual((kind(NEWS), kind({**NEWS, "time_range": "day"})), ("news", "news"))
        for route in ({**GENERAL, "engines": "openmeteo"}, {**NEWS, "engines": "duckduckgo news"},
                      {**GENERAL, "categories": "it"}, {**GENERAL, "time_range": "week"}):
            self.assertIsNone(kind(route), route)
        self.assertEqual(browser_search.KIND_ENGINES, {"general": ("duckduckgo", "bing"),
                                                       "news": ("bing_news", "brave_news")})
        self.assertEqual({name for names in browser_search.KIND_ENGINES.values() for name in names},
                         set(browser_search.ENGINES), "表上每一筆都排進某一類，沒有用不到的")
        self.assertEqual({name for name, engine in browser_search.ENGINES.items() if engine.news},
                         set(browser_search.KIND_ENGINES["news"]))

    def test_a_container_on_the_browsers_network_is_told_from_its_gateway(self):
        with mock.patch.object(browser_search, "SEARCH_SETTINGS", NET):
            for container in ("172.20.0.2", "172.20.0.5", "172.20.255.254", "::ffff:172.20.3.9"):
                self.assertTrue(browser_search.from_browser_net(container), container)
            for gateway in ("172.20.0.1", "::ffff:172.20.0.1", "::ffff:ac14:1"):
                self.assertFalse(browser_search.from_browser_net(gateway),
                                 f"{gateway}：閘道位址是主機經發佈的 port 連進來時看到的來源，放行")
            for other in ("172.18.0.4", "172.18.0.1", "172.19.0.1", "127.0.0.1", "172.21.0.1", "::1"):
                self.assertFalse(browser_search.from_browser_net(other), other)
            with self.assertRaises(ValueError):
                browser_search.from_browser_net("camofox")
            self.assertIsNone(browser_search.net_problem())

    def test_settings_that_do_not_fit_each_other_are_a_problem(self):
        def problem(subnets, gateways):
            with mock.patch.object(browser_search, "SEARCH_SETTINGS",
                                   SimpleNamespace(mcp_blocked_subnets=subnets, mcp_allowed_gateways=gateways)):
                return browser_search.net_problem()

        self.assertIsNone(problem(("172.20.0.0/16",), ("172.20.0.1",)))
        self.assertIsNone(problem(("172.20.0.0/16",), ()), "不放行任何位址：只是主機從那張網路進來會被擋，設定本身沒壞")
        self.assertIn("172.20.0.1", problem(("172.22.0.0/16",), ("172.20.0.1",)), "子網改了、放行的閘道沒跟著改")
        self.assertIn("172.18.0.1", problem(("172.20.0.0/16",), ("172.20.0.1", "172.18.0.1")), "有一個對不上就算")
        for subnets, gateways in ((("不是子網",), ("172.20.0.1",)), (("172.20.0.0/16",), ("閘道",)), (("不是子網",), ())):
            with self.assertRaises(ValueError, msg="讀不懂是另一回事：每個來源都判不了"):
                problem(subnets, gateways)
        defaults = SearchSettings()
        self.assertIsNone(problem(defaults.mcp_blocked_subnets, defaults.mcp_allowed_gateways), "預設值自己對得上")


def engine_of(url):
    """開的是哪個引擎的頁面（照網址認）。"""
    for name, engine in browser_search.ENGINES.items():
        if url.startswith(engine.page_url("", BROWSER).split("?")[0] + "?"):
            return name
    raise AssertionError(f"不是引擎表上的網址：{url}")


class BrowserSearchFlowTests(unittest.IsolatedAsyncioTestCase):
    """`browser_search.search` 的流程：開哪幾頁、什麼順序、隔多久、什麼時候不開。開頁那一步是假的（`self.pages`：引擎 →
    那一頁的結果、例外或函式），時間是假時鐘，瀏覽器服務的位址固定在被擋的子網裡。"""

    def setUp(self):
        browser_search.reset()
        self.addCleanup(browser_search.reset)
        self.clock = FakeClock()
        self.today = BROWSER_NOW
        self.mode = "on"
        self.addresses = ["172.20.0.5"]
        self.opened = []                       # （引擎, 開的那一刻）
        found = {name: opened(name, html) for name, html in (
            ("duckduckgo", DDG_PAGE), ("bing", BING_PAGE), ("bing_news", BING_NEWS_PAGE), ("brave_news", BRAVE_NEWS_PAGE))}
        self.pages = dict(found)
        self.nothing = {name: browser_search.OpenedPage(200, {**extract(name, EMPTY_PAGE), "nothing": True})
                        for name in found}
        self.unparsed = {name: opened(name, EMPTY_PAGE) for name in found}

        async def open_page(url, script, settings):
            name = engine_of(url)
            self.assertEqual(script, browser_search.ENGINES[name].script)
            self.opened.append((name, self.clock.now()))
            page = self.pages[name]
            if callable(page):
                page = await page()
            if isinstance(page, Exception):
                raise page
            return page

        async def resolve(host):
            if isinstance(self.addresses, Exception):
                raise self.addresses
            return list(self.addresses)

        for name, value in (("_open_page", open_page), ("_resolve", resolve), ("_clock", self.clock.now),
                            ("_sleep", self.clock.sleep), ("_now", lambda: self.today),
                            ("_wall", lambda: 1_797_000_000.0 + self.clock.now())):
            patcher = mock.patch.object(browser_search, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for target, value in (
                ("llm.retrievers.web.browser_search.switches.current",
                 lambda: SimpleNamespace(web_browser_fallback_mode=self.mode)),
                ("llm.retrievers.web.browser_search.SEARCH_SETTINGS", NET)):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def search(self, query="輪椅角 意思", route=GENERAL, settings=BROWSER):
        return await browser_search.search(query, route, settings=settings)

    def engines(self):
        return [name for name, _at in self.opened]

    async def test_off_means_the_browser_is_never_asked(self):
        self.mode = "off"
        self.assertIsNone(await self.search())
        self.assertEqual(self.opened, [])
        self.assertEqual(browser_search.status(BROWSER)["mode"], "off")
        self.assertEqual(Switches().web_browser_fallback_mode, "off", "沒寫這個開關就是關著")

    async def test_the_first_engine_with_results_ends_the_search(self):
        outcome = await self.search()

        self.assertEqual(self.engines(), ["duckduckgo"], "第一個有結果就停，不開下一個")
        self.assertEqual([r.url for r in outcome.results], ["https://wutheringwaves.kurogames.com/zh-tw/main/",
                                                           "https://zh.wikipedia.org/zh-tw/%E9%B3%B4%E6%BD%AE"])
        self.assertEqual((outcome.meta["source"], outcome.meta["engine"], outcome.meta["error"]),
                         ("browser", "duckduckgo", None))
        self.assertIsNone(service_broken(outcome), "有結果：看起來就是查過了、查到了")

    async def test_the_next_engine_waits_its_turn_when_the_first_has_nothing(self):
        self.pages["duckduckgo"] = self.nothing["duckduckgo"]

        outcome = await self.search()

        self.assertEqual(self.opened, [("duckduckgo", 0.0), ("bing", 5.0)], "兩個引擎之間隔 min_gap_seconds，不連著打")
        self.assertEqual((outcome.meta["engine"], len(outcome.results)), ("bing", 2))

    async def test_the_same_engine_is_not_opened_again_too_soon(self):
        await self.search("第一個詞")
        await self.search("第二個詞")
        self.assertEqual(self.opened, [("duckduckgo", 0.0), ("duckduckgo", 12.0)], "同一個引擎隔 engine_gap_seconds")

    async def test_news_opens_only_the_news_pages_and_a_general_search_only_the_web_pages(self):
        for name in self.pages:
            self.pages[name] = self.nothing[name]

        self.assertIsNone(await self.search("颱風", NEWS))
        self.assertEqual(self.engines(), ["bing_news", "brave_news"])
        self.opened.clear()
        self.assertIsNone(await self.search("輪椅角"))
        self.assertEqual(self.engines(), ["duckduckgo", "bing"])
        self.opened.clear()
        for route in ({**GENERAL, "engines": "openmeteo"}, {**GENERAL, "categories": "it"},
                      {**GENERAL, "time_range": "week"}):
            self.assertIsNone(await self.search("Taipei", route))
        self.assertEqual(self.opened, [], "天氣、匯率的專用引擎與其他路由不走這一層")

    async def test_news_comes_newest_first_and_older_than_the_range_is_left_out(self):
        whole = await self.search("天氣", NEWS)
        self.assertEqual([r.title for r in whole.results],
                         ["東北季風增強 迎風面有雨", "週末北部降溫 低溫下探十二度", "上週寒流回顧", "冬季天氣展望"],
                         "照日期新到舊，沒日期的接在後面")
        day = await self.search("天氣", {**NEWS, "time_range": "day"})
        self.assertEqual([r.title for r in day.results],
                         ["東北季風增強 迎風面有雨", "週末北部降溫 低溫下探十二度", "冬季天氣展望"], "三天前的那則濾掉")
        self.assertEqual(self.engines(), ["bing_news", "bing_news"], "時間範圍不同是另一次查詢")
        few = await self.search("天氣 預報", NEWS, settings=BROWSER.model_copy(update={"max_results": 2}))
        self.assertEqual([r.title for r in few.results], ["東北季風增強 迎風面有雨", "週末北部降溫 低溫下探十二度"],
                         "先排再取前幾筆：留下的是最新的")
        self.assertEqual(few.meta["result_count"], 2)

    async def test_a_news_page_with_nothing_in_the_range_passes_to_the_next_engine(self):
        old = extract("bing_news", BING_NEWS_PAGE)
        old["rows"] = [row for row in old["rows"] if row["date"] == "3 天前"]
        self.pages["bing_news"] = browser_search.OpenedPage(200, old)

        outcome = await self.search("天氣", {**NEWS, "time_range": "day"})

        self.assertEqual(self.engines(), ["bing_news", "brave_news"])
        self.assertEqual([r.title for r in outcome.results], ["週末北部降溫 低溫下探十二度"], "兩天前的那則也濾掉")
        self.assertEqual(browser_search.status(BROWSER)["engines"]["bing_news"]["disabled_for"], 0,
                         "有新聞、只是都太舊：不是拆不出結果")

    async def test_a_challenge_page_rests_that_engine_and_the_others_go_on(self):
        self.pages["duckduckgo"] = browser_search.OpenedPage(
            200, {**extract("duckduckgo", EMPTY_PAGE), "text": "Unfortunately, bots use DuckDuckGo too."})

        with self.assertLogs("llm.retrievers.web.browser_search", "WARNING") as logs:
            first = await self.search("第一個詞")
        self.assertEqual((self.engines(), first.meta["engine"]), (["duckduckgo", "bing"], "bing"))
        self.assertTrue([line for line in logs.output if "DuckDuckGo" in line and "停用" in line], logs.output)
        layer = browser_search.status(BROWSER)["engines"]
        self.assertEqual((layer["duckduckgo"]["reason"], layer["duckduckgo"]["disabled_for"], layer["duckduckgo"]["since"]),
                         ("blocked", 21600 - 5.0, 1_797_000_000.0), "停用到什麼時候、為什麼、哪一刻開始")
        self.assertEqual((layer["bing"]["reason"], layer["bing"]["disabled_for"]), ("", 0))

        self.opened.clear()
        await self.search("第二個詞")
        self.assertEqual(self.engines(), ["bing"], "停用期間不開它的頁面")

        await self.clock.sleep(21600)
        self.opened.clear()
        self.pages["duckduckgo"] = opened("duckduckgo", DDG_PAGE)
        await self.search("第三個詞")
        self.assertEqual(self.engines(), ["duckduckgo"], "到點自己恢復")
        self.assertEqual(browser_search.status(BROWSER)["engines"]["duckduckgo"]["reason"], "")

    async def test_three_unreadable_pages_in_a_row_rest_the_engine_as_a_layout_change(self):
        self.pages["bing"] = self.nothing["bing"]

        async def unreadable(times, start):
            self.pages["duckduckgo"] = self.unparsed["duckduckgo"]
            for n in range(times):
                await self.search(f"詞 {start + n}")

        await unreadable(2, 0)
        self.pages["duckduckgo"] = opened("duckduckgo", DDG_PAGE)
        await self.search("查得到的詞")
        await unreadable(2, 10)
        self.assertEqual(browser_search.status(BROWSER)["engines"]["duckduckgo"]["disabled_for"], 0,
                         "中間查到過一次就重新數：要連續三次")
        with self.assertLogs("llm.retrievers.web.browser_search", "WARNING") as logs:
            await unreadable(1, 20)
        layer = browser_search.status(BROWSER)["engines"]["duckduckgo"]
        self.assertEqual((layer["reason"], layer["disabled_for"]), ("layout", 86400 - 5.0))
        self.assertTrue([line for line in logs.output if "可能改版" in line], logs.output)

        self.pages["duckduckgo"] = self.nothing["duckduckgo"]
        browser_search.reset()
        for n in range(4):
            await self.search(f"真的查不到的詞 {n}")
        self.assertEqual(browser_search.status(BROWSER)["engines"]["duckduckgo"]["disabled_for"], 0,
                         "頁面自己說查不到不算拆不出結果")

    async def test_the_layer_and_each_engine_have_a_daily_limit(self):
        for name in self.pages:
            self.pages[name] = self.nothing[name]
        tight = BROWSER.model_copy(update={"daily_limit": 3, "engine_daily_limit": 2, "news_engine_daily_limit": 1})

        await self.search("詞 1", settings=tight)
        await self.search("詞 2", settings=tight)
        await self.search("詞 3", settings=tight)
        self.assertEqual(self.engines(), ["duckduckgo", "bing", "duckduckgo"], "整層今天 3 頁用完，之後不開")
        layer = browser_search.status(tight)
        self.assertEqual((layer["used"], layer["limit"], layer["engines"]["duckduckgo"]["used"],
                          layer["engines"]["duckduckgo"]["limit"]), (3, 3, 2, 2))

        self.today = BROWSER_NOW + timedelta(days=1)
        self.opened.clear()
        each = BROWSER.model_copy(update={"daily_limit": 10, "engine_daily_limit": 1})
        await self.search("詞 4", settings=each)
        await self.search("詞 5", settings=each)
        self.assertEqual(self.engines(), ["duckduckgo", "bing"], "換日歸零；每個引擎今天 1 頁，用完就不開它")

    async def test_the_news_engines_have_their_own_smaller_limit(self):
        for name in self.pages:
            self.pages[name] = self.nothing[name]
        tight = BROWSER.model_copy(update={"news_engine_daily_limit": 1})

        await self.search("颱風", NEWS, settings=tight)
        await self.search("地震", NEWS, settings=tight)
        self.assertEqual(self.engines(), ["bing_news", "brave_news"], "新聞的每個引擎今天各 1 頁")
        self.assertEqual(browser_search.status(tight)["engines"]["bing_news"]["limit"], 1)
        await self.search("輪椅角", settings=tight)
        self.assertEqual(self.engines()[2:], ["duckduckgo", "bing"], "新聞用完不佔一般搜尋的引擎")
        defaults = BrowserSearchSettings()
        self.assertLessEqual(2 * defaults.news_engine_daily_limit + defaults.engine_daily_limit, defaults.daily_limit,
                             "早上的新聞查詢把新聞引擎用到頂，整層還留得下一個一般引擎一天的量")

    async def test_one_page_at_a_time(self):
        running = []
        most = []

        async def slow():
            running.append(1)
            most.append(len(running))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            running.pop()
            return opened("duckduckgo", DDG_PAGE)

        self.pages["duckduckgo"] = slow

        results = await asyncio.gather(self.search("詞甲"), self.search("詞乙"), self.search("詞丙"))

        self.assertEqual((len(self.opened), max(most)), (3, 1), "三個查詢排隊，同時只開一頁")
        self.assertTrue(all(result is not None for result in results))

    async def test_a_page_that_hangs_is_given_up(self):
        async def hang():
            await asyncio.Event().wait()

        self.pages["duckduckgo"] = hang

        outcome = await self.search(settings=BROWSER.model_copy(update={"open_timeout_seconds": 0.01}))

        self.assertEqual(self.engines(), ["duckduckgo", "bing"], "開一頁有時限，逾時換下一個")
        self.assertEqual(outcome.meta["engine"], "bing")
        self.assertEqual(browser_search.status(BROWSER)["engines"]["duckduckgo"]["disabled_for"], 0, "逾時不算被擋或改版")

    async def test_the_whole_layer_has_a_time_limit(self):
        self.pages["duckduckgo"] = self.nothing["duckduckgo"]

        outcome = await self.search(settings=BROWSER.model_copy(update={"total_seconds": 4}))

        self.assertIsNone(outcome)
        self.assertEqual(self.opened, [("duckduckgo", 0.0)], "等間隔會等過整層的時限：不等、不開")
        self.assertEqual(self.clock.now(), 0.0)

    async def test_an_unreachable_browser_rests_the_whole_layer_not_the_engines(self):
        self.pages["duckduckgo"] = browser_search.OpenerDown("ClientConnectorError")

        with self.assertLogs("llm.retrievers.web.browser_search", "WARNING"):
            self.assertIsNone(await self.search("詞 1"))
        self.assertEqual(self.engines(), ["duckduckgo"], "瀏覽器服務連不上：不再試別的引擎")
        self.assertIsNone(await self.search("詞 2"))
        self.assertEqual(len(self.opened), 1, "這段時間內不再去敲")
        layer = browser_search.status(BROWSER)
        self.assertIn("連不上", layer["problem"])
        self.assertEqual([info["disabled_for"] for info in layer["engines"].values()], [0, 0, 0, 0], "不是引擎的事")

        await self.clock.sleep(300)
        self.pages["duckduckgo"] = opened("duckduckgo", DDG_PAGE)
        self.assertIsNotNone(await self.search("詞 3"))
        self.assertEqual(browser_search.status(BROWSER)["problem"], "")

    async def test_the_browser_is_used_only_from_the_subnet_search_mcp_refuses(self):
        self.addresses = ["172.18.0.9"]
        with self.assertLogs("llm.retrievers.web.browser_search", "WARNING") as logs:
            self.assertIsNone(await self.search())
        self.assertEqual(self.opened, [], "瀏覽器連得回 search-mcp 的話不用它")
        self.assertIn("172.18.0.9", browser_search.status(BROWSER)["problem"])
        self.assertTrue([line for line in logs.output if "mcp_blocked_subnets" in line], logs.output)

        browser_search.reset()
        self.addresses = ["172.20.0.5", "172.18.0.9"]
        self.assertIsNone(await self.search())
        self.assertEqual(self.opened, [], "有一個位址在外面就不算")

        browser_search.reset()
        self.addresses = ["172.20.0.1"]
        with self.assertLogs("llm.retrievers.web.browser_search", "WARNING"):
            self.assertIsNone(await self.search())
        self.assertEqual(self.opened, [], "瀏覽器的位址是被放行的閘道位址：擋不到它，不用")
        self.assertIn("mcp_allowed_gateways", browser_search.status(BROWSER)["problem"])

        browser_search.reset()
        self.addresses = ["172.20.0.5"]
        mismatched = SimpleNamespace(mcp_blocked_subnets=("172.22.0.0/16",), mcp_allowed_gateways=("172.20.0.1",))
        with mock.patch.object(browser_search, "SEARCH_SETTINGS", mismatched), \
                self.assertLogs("llm.retrievers.web.browser_search", "WARNING"):
            self.assertIsNone(await self.search())
            self.assertIn("對不上", browser_search.status(BROWSER)["problem"], "子網與閘道的設定對不上：原因給狀態面板看")
        self.assertEqual(self.opened, [])

        browser_search.reset()
        unreadable = SimpleNamespace(mcp_blocked_subnets=("不是子網",), mcp_allowed_gateways=("172.20.0.1",))
        with mock.patch.object(browser_search, "SEARCH_SETTINGS", unreadable), \
                self.assertLogs("llm.retrievers.web.browser_search", "WARNING"):
            self.assertIsNone(await self.search())
            self.assertIn("讀不懂", browser_search.status(BROWSER)["problem"])
        self.assertEqual(self.opened, [])

        browser_search.reset()
        self.addresses = OSError("name resolution failed")
        with self.assertLogs("llm.retrievers.web.browser_search", "WARNING"):
            self.assertIsNone(await self.search())
        self.assertEqual(self.opened, [])
        self.assertIn("連不上", browser_search.status(BROWSER)["problem"])

    async def test_the_same_query_soon_after_is_not_opened_again(self):
        first = await self.search("輪椅角  意思")
        again = await self.search("輪椅角 意思")
        self.assertEqual(len(self.opened), 1, "同一個查詢字不重開頁面")
        self.assertEqual(again.results, first.results)
        self.assertTrue(again.meta["cached"])

        for name in self.pages:
            self.pages[name] = self.nothing[name]
        self.assertIsNone(await self.search("查不到的詞"))
        opened_so_far = len(self.opened)
        self.assertIsNone(await self.search("查不到的詞"))
        self.assertEqual(len(self.opened), opened_so_far, "「沒有結果」也記著")

        await self.clock.sleep(600)
        await self.search("查不到的詞")
        self.assertGreater(len(self.opened), opened_so_far, "過了那段時間再查就重開")

    async def test_the_query_stays_out_of_the_info_log(self):
        with self.assertLogs("llm.retrievers.web.browser_search", "DEBUG") as logs:
            await self.search("輪椅角 意思")
        assert_only_in_debug(self, logs.records, ["輪椅角"], "瀏覽器備援 engine=duckduckgo")


class CamofoxOpenTests(unittest.IsolatedAsyncioTestCase):
    """`camofox_open`：開分頁、等結果出現、跑取出腳本、關分頁。打瀏覽器服務的那一步（`_camofox_call`）是假的。"""

    def setUp(self):
        self.clock = FakeClock()
        self.calls = []                 # （方法, 路徑, 內容）
        self.tab = {"tabId": "tab 1", "httpStatus": 200, "navigationOk": True, "url": "https://html.duckduckgo.com/html/"}
        self.evaluations = []           # 取出腳本每次的回應；用完之後一直回最後一個

        async def call(session, method, url, body, *, timeout):
            self.calls.append((method, url.removeprefix("http://camofox.test:9377"), body))
            if method == "POST" and url.endswith("/tabs"):
                return self.tab
            if method == "POST":
                reply = self.evaluations.pop(0) if len(self.evaluations) > 1 else self.evaluations[0]
                if isinstance(reply, Exception):
                    raise reply
                return reply
            return {"ok": True}

        for name, value in (("_camofox_call", call), ("_clock", self.clock.now), ("_sleep", self.clock.sleep)):
            patcher = mock.patch.object(browser_search, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def evaluated(rows, **more):
        return {"ok": True, "result": json.dumps({"url": "u", "title": "t", "text": "", "rows": rows, "nothing": False,
                                                  **more})}

    async def open(self):
        return await browser_search.camofox_open("https://html.duckduckgo.com/html/?q=x", "SCRIPT", BROWSER)

    async def test_it_opens_a_tab_waits_for_results_and_closes_the_tab(self):
        self.evaluations = [self.evaluated([]), self.evaluated([]), self.evaluated([{"title": "t", "href": "h"}])]

        page = await self.open()

        self.assertEqual((page.status, page.navigated, page.data["rows"]), (200, True, [{"title": "t", "href": "h"}]))
        self.assertEqual(self.calls[0], ("POST", "/tabs", {"userId": "t", "sessionKey": "search",
                                                           "url": "https://html.duckduckgo.com/html/?q=x"}))
        self.assertEqual(self.calls[1:4], [("POST", "/tabs/tab%201/evaluate", {"userId": "t", "expression": "SCRIPT"})] * 3,
                         "結果還沒出現就隔一下再取")
        self.assertEqual(self.calls[4:], [("DELETE", "/tabs/tab%201", {"userId": "t"})], "做完關掉分頁")
        self.assertEqual(self.clock.now(), 2.0, "每 poll_seconds 取一次，有結果就不等了")

    async def test_it_stops_waiting_after_the_settle_time_or_when_the_page_says_nothing_was_found(self):
        self.evaluations = [self.evaluated([])]
        page = await self.open()
        self.assertEqual((page.data["rows"], self.clock.now()), ([], 4.0), "最多等 settle_seconds")
        self.assertEqual(len([call for call in self.calls if call[1].endswith("/evaluate")]), 5)

        self.calls.clear()
        self.evaluations = [self.evaluated([], nothing=True)]
        await self.open()
        self.assertEqual(len([call for call in self.calls if call[1].endswith("/evaluate")]), 1, "頁面說查不到：不用再等")

    async def test_the_tab_is_closed_when_the_script_fails(self):
        # 第二個：腳本說失敗了（就算附了讀得懂的內容也不收）
        for broken in (browser_search.PageFailed("http_500"), {"ok": False, "result": "{}"}, {"ok": True, "result": "不是 JSON"},
                       {"ok": True, "result": "[1]"}, {"ok": True}):
            self.calls.clear()
            self.evaluations = [broken]
            with self.assertRaises(browser_search.PageFailed):
                await self.open()
            self.assertEqual(self.calls[-1], ("DELETE", "/tabs/tab%201", {"userId": "t"}), broken)

    async def test_a_reply_without_a_tab_fails_the_page_and_the_page_status_is_passed_on(self):
        self.tab = {"error": "busy"}
        with self.assertRaises(browser_search.PageFailed):
            await self.open()
        self.assertEqual(len(self.calls), 1, "沒有分頁可關")

        self.tab = {"tabId": "t2", "httpStatus": 403, "navigationOk": False}
        self.evaluations = [self.evaluated([{"title": "t", "href": "h"}])]
        page = await self.open()
        self.assertEqual((page.status, page.navigated), (403, False))


class CamofoxCallTests(unittest.IsolatedAsyncioTestCase):
    """`_camofox_call`：對本機的假瀏覽器服務（aiohttp）打一次。連不上與其他失敗要分得出來。"""

    async def asyncSetUp(self):
        self.reply = lambda: web.json_response({"ok": True, "result": "{}"})
        self.seen = []

        async def handle(request):
            self.seen.append((request.method, request.path, await request.json()))
            return self.reply()

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.base = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def call(self, url=None, method="POST"):
        async with aiohttp.ClientSession() as session:
            return await browser_search._camofox_call(session, method, url or f"{self.base}/tabs", {"userId": "t"}, timeout=5)

    async def test_a_json_object_comes_back_and_the_body_is_sent_as_json(self):
        self.assertEqual(await self.call(), {"ok": True, "result": "{}"})
        self.assertEqual(self.seen, [("POST", "/tabs", {"userId": "t"})])
        await self.call(f"{self.base}/tabs/t1", "DELETE")
        self.assertEqual(self.seen[-1], ("DELETE", "/tabs/t1", {"userId": "t"}))

    async def test_what_counts_as_a_failed_page(self):
        replies = {
            "回錯": lambda: web.json_response({"error": "x"}, status=500),
            "不是 JSON": lambda: web.Response(text="not json"),
            "不是物件": lambda: web.json_response([1, 2]),
            "太大（內容本身讀得懂）": lambda: web.json_response({"result": "x" * (browser_search._MAX_REPLY_BYTES + 1)}),
            "轉址（不跟）": lambda: web.Response(status=302, headers={"Location": "http://127.0.0.1:9/elsewhere"}),
        }
        for label, reply in replies.items():
            self.reply = reply
            with self.assertRaises(browser_search.PageFailed, msg=label):
                await self.call()
        self.assertEqual(len(self.seen), len(replies), "轉址沒有跟過去再打一次")

    async def test_a_service_that_cannot_be_reached_is_told_apart(self):
        with self.assertRaises(browser_search.OpenerDown):
            await self.call("http://127.0.0.1:9/tabs")


if __name__ == "__main__":
    unittest.main()
