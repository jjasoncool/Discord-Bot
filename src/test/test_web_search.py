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
"""

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.retrievers.web import WebResult, WebRetrievalOutcome, search_web  # noqa: E402
from llm.retrievers.web import search as web_search_module  # noqa: E402
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from test import assert_only_in_debug  # noqa: E402
from test.test_shared_conventions import RULES, _find_direct_searxng_queries, _find_local_web_searches  # noqa: E402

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

    def test_only_search_mcp_and_the_web_package_may_search_here(self):
        (rule,) = [rule for rule in RULES if rule.finder is _find_local_web_searches]
        self.assertTrue(rule.allows("llm/mcp_server.py") and rule.allows("llm/retrievers/web/eval/evaluate.py"))
        for bot_side in ("commands/llm_commands.py", "llm/ambient/ambient_search.py", "llm/ambient/ambient_knowledge.py",
                         "commands/admin_status.py", "scripts/askai_eval/harness.py"):
            self.assertFalse(rule.allows(bot_side), bot_side)


if __name__ == "__main__":
    unittest.main()
