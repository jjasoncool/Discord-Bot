"""SearXNG 用戶端（`llm/retrievers/web/searxng.py` 的 `fetch_web_results`）：用一個假的 SearXNG（本機 aiohttp）測。

守的底線：
  - 每次查詢都帶成人內容過濾（`safesearch`）
  - 回應裡的 `unresponsive_engines` 記進 meta；被擋的（真人驗證、限流、拒絕存取，含 SearXNG 因此暫停的
    「Suspended: CAPTCHA」）記一行 WARNING，接下來一段時間不再問它（10-09 duckduckgo 被真人驗證擋了幾個小時，
    bot 只記「0 results」看不出來）
  - 只是一時沒回應（逾時；SearXNG 因逾時暫停幾秒的「Suspended: timeout」也是）不暫避
  - 全部引擎都在暫避時照原樣問，不會一個都不送
  - 暫避時間過了就恢復
  - 直接答案（匯率、天氣引擎的 `answers`）整理成文字放進 `answers`，不再丟掉；最多 3 則；
    關鍵字模式的 <web_context> 排在最前面標「[答]」；SearXNG 外掛的答案（self_info 會回主機 IP）不收
  - 天氣整理成地點（國別）、現在、往後最多 3 天的高低溫與天氣狀況：日期換成當地時間再分天；
    第一天不是從 0 點開始就標「剩下時段」，免得被當成整天的高低溫
  - Yahoo 的結果（含別的引擎併進來的同一頁）沒有日期時，摘要開頭的「Nov 20, 2026 · 」「5 days ago · 」讀成結果的日期、
    摘要拿掉那一段；相對時間照現在往回算。SearXNG 給了日期、不是 Yahoo 的摘要、讀不懂的開頭都照原樣；
    大到算不出日期的數字（「200000 weeks ago」）也只是那筆照原樣，不丟例外、不影響其他結果
  - 查詢字只記在 DEBUG：查到、HTTP 錯誤、逾時、連不上、回的不是 JSON、轉址繞圈、轉址到壞網址、送請求失敗、其他意外的錯，INFO、
    WARNING 那行都只留結果與原因；出錯時只記例外的種類，例外本身（字串常帶整個網址、含 q=）只進 DEBUG
    （search-mcp 替 Hermes 查的字也從這裡過，乾爹串的內容不進正式的 log）

執行：
    cd src && python -m unittest test.test_web_searxng -v
"""

import asyncio
import logging
import os
import sys
import unittest
from datetime import datetime
from unittest import mock
from urllib.parse import quote

import aiohttp
from aiohttp import web

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from test import assert_only_in_debug, timing_sensitive  # noqa: E402
from llm.retrievers.web import WebResult, fetch_web_results, format_web_context_lines  # noqa: E402
from llm.retrievers.web import searxng  # noqa: E402
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402


class FakeSearxng:
    """記下每次收到的參數；`unresponsive` 是下一次要回報的沒回應引擎。"""

    def __init__(self):
        self.requests = []
        self.unresponsive = []
        self.extra = {}
        #: 回應的樣子：HTTP 狀態、不是 JSON 的內文、回應前先等幾秒、轉址（`redirect_base` 接在自己的網址前面，空的是轉回自己）
        self.status = 200
        self.raw = None
        self.delay = 0
        self.redirect = False
        self.redirect_base = ""

    async def handle(self, request):
        self.requests.append(dict(request.query))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.redirect:
            return web.Response(status=302, headers={"Location": self.redirect_base + str(request.rel_url)})
        if self.status != 200 or self.raw is not None:
            return web.Response(status=self.status, text=self.raw or "error")
        body = {
            "results": [{"url": "https://n.example/1", "title": "標題", "content": "摘要", "engine": "bing"}],
            "unresponsive_engines": self.unresponsive,
            **self.extra,
        }
        self.unresponsive = []
        return web.json_response(body)


def forecast(stamp, temperature, condition):
    return {"location": {"name": "Taipei"}, "temperature": {"val": temperature, "unit": "°C"},
            "condition": condition, "datetime": {"datetime": stamp}}


WEATHER = {
    "engine": "openmeteo", "template": "answer/weather.html",
    "current": {"location": {"name": "Taipei"}, "temperature": {"val": 23.2, "unit": "°C"},
                "condition": "partly cloudy", "humidity": {"val": 85}, "datetime": None},
    "forecasts": [forecast("2026-10-10T00:00:00", 23.5, "partly cloudy"),
                  forecast("2026-10-10T06:00:00", 27.8, "light drizzle"),
                  forecast("2026-10-10T09:00:00", 26.0, "partly cloudy"),
                  forecast("2026-10-11T00:00:00", 22.0, "overcast"),
                  forecast("2026-10-12T00:00:00", 21.0, "rain"),
                  forecast("2026-10-13T00:00:00", 20.0, "fog")],
}


class _FakeSearxngTestCase(unittest.IsolatedAsyncioTestCase):
    """每個測試開一個假的 SearXNG；`fetch` 打它一次。"""

    async def asyncSetUp(self):
        searxng._blocked_until.clear()
        self.addCleanup(searxng._blocked_until.clear)
        self.fake = FakeSearxng()
        app = web.Application()
        app.router.add_get("/search", self.fake.handle)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.settings = AskAIWebSettings(searxng_url=f"http://127.0.0.1:{port}/search",
                                         default_engines="bing,duckduckgo", blocked_engine_cooldown_seconds=60,
                                         safesearch=1, timeout_seconds=5)

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def fetch(self, settings=None, **kwargs):
        return await fetch_web_results("台積電 股價", settings=settings or self.settings, **kwargs)



class FetchWebResultsTests(_FakeSearxngTestCase):
    async def test_every_query_asks_for_safe_search(self):
        await self.fetch()
        self.assertEqual(self.fake.requests[0]["safesearch"], "1")
        self.assertEqual(self.fake.requests[0]["engines"], "bing,duckduckgo")

    async def test_a_blocked_engine_is_reported_and_skipped_for_a_while(self):
        self.fake.unresponsive = [["duckduckgo", "CAPTCHA"]]
        with self.assertLogs("llm.retrievers.web.searxng", "WARNING") as logs:
            first = await self.fetch()
        self.assertEqual(first.meta["unresponsive_engines"], [["duckduckgo", "CAPTCHA"]])
        self.assertTrue(any("duckduckgo" in line and "CAPTCHA" in line for line in logs.output))

        second = await self.fetch()

        self.assertEqual(self.fake.requests[1]["engines"], "bing")
        self.assertEqual(second.meta["skipped_engines"], ["duckduckgo"])

    async def test_other_kinds_of_block_count_too(self):
        for reason in ("too many requests", "access denied", "Suspended: CAPTCHA", "Suspended: too many requests"):
            with self.subTest(reason=reason):
                searxng._blocked_until.clear()
                self.fake.unresponsive = [["duckduckgo", reason]]
                with self.assertLogs("llm.retrievers.web.searxng", "WARNING"):
                    await self.fetch()
                await self.fetch()
                self.assertEqual(self.fake.requests[-1]["engines"], "bing")

    async def test_a_timeout_is_not_a_block(self):
        for reason in ("timeout", "Suspended: timeout", "Suspended: HTTP error"):
            with self.subTest(reason=reason):
                searxng._blocked_until.clear()
                self.fake.unresponsive = [["duckduckgo", reason]]
                with self.assertLogs("llm.retrievers.web.searxng", "INFO") as logs:
                    await self.fetch()
                self.assertFalse(any("WARNING" in line for line in logs.output))
                await self.fetch()
                self.assertEqual(self.fake.requests[-1]["engines"], "bing,duckduckgo")

    async def test_when_everything_is_blocked_it_still_asks(self):
        self.fake.unresponsive = [["bing", "CAPTCHA"], ["duckduckgo", "CAPTCHA"]]
        with self.assertLogs("llm.retrievers.web.searxng", "WARNING"):
            await self.fetch()

        result = await self.fetch()

        self.assertEqual(self.fake.requests[1]["engines"], "bing,duckduckgo")
        self.assertEqual(result.meta["skipped_engines"], [])

    @timing_sensitive
    async def test_the_engine_comes_back_after_the_cooldown(self):
        short = AskAIWebSettings(searxng_url=self.settings.searxng_url, default_engines="bing,duckduckgo",
                                 blocked_engine_cooldown_seconds=0.2, timeout_seconds=5)
        self.fake.unresponsive = [["duckduckgo", "CAPTCHA"]]
        with self.assertLogs("llm.retrievers.web.searxng", "WARNING"):
            await self.fetch(short)
        await asyncio.sleep(0.3)

        await self.fetch(short)

        self.assertEqual(self.fake.requests[1]["engines"], "bing,duckduckgo")


class QueryLogTests(_FakeSearxngTestCase):
    """查詢字只記 DEBUG，INFO、WARNING 那行只留結果與原因。"""

    async def logged(self, settings=None):
        with self.assertLogs("llm.retrievers.web.searxng", "DEBUG") as logs:
            await self.fetch(settings)
        return logs.records

    @staticmethod
    def warnings(records):
        return "\n".join(r.getMessage() for r in records if r.levelno >= logging.WARNING)

    async def test_a_good_search(self):
        assert_only_in_debug(self, await self.logged(), ["台積電"], summary="SearXNG ok")

    async def test_an_http_error(self):
        self.fake.status = 500
        assert_only_in_debug(self, await self.logged(), ["台積電"], summary="HTTP 500")

    async def test_a_reply_that_is_not_json(self):
        self.fake.raw = "not json"
        assert_only_in_debug(self, await self.logged(), ["台積電"], summary="unexpected")

    async def test_a_timeout(self):
        self.fake.delay = 0.3
        quick = self.settings.model_copy(update={"timeout_seconds": 0.05})
        assert_only_in_debug(self, await self.logged(quick), ["台積電"], summary="timeout")

    async def test_a_connection_error(self):
        nowhere = self.settings.model_copy(update={"searxng_url": "http://127.0.0.1:1/search"})
        assert_only_in_debug(self, await self.logged(nowhere), ["台積電"], summary="client error")

    async def test_a_redirect_loop(self):
        # 轉址太多次的例外字串帶完整網址，q= 是百分比編碼過的查詢字
        self.fake.redirect = True
        assert_only_in_debug(self, await self.logged(), ["台積電", quote("台積電")], summary="TooManyRedirects")

    async def test_a_redirect_to_a_bad_url(self):
        # 轉址到不是 http 或不合法的網址：這兩種不是回應類的例外，字串一樣帶整個網址、含 q= 查詢字
        self.fake.redirect = True
        for base, kind in (("ftp://elsewhere", "NonHttpUrlRedirectClientError"),
                           ("http://[::1", "InvalidUrlRedirectClientError")):
            with self.subTest(kind=kind):
                self.fake.redirect_base = base
                records = await self.logged()
                assert_only_in_debug(self, records, ["台積電", quote("台積電")], summary="client error")
                self.assertIn(kind, self.warnings(records), "WARNING 記例外的種類")

    async def test_a_send_error_that_carries_the_url(self):
        # aiohttp 送請求失敗時把整個網址寫進系統錯誤的說明；WARNING 只記錯誤代碼
        broken = aiohttp.ClientOSError(32, f"Can not write request body for {self.settings.searxng_url}?q={quote('台積電')}")
        with mock.patch.object(aiohttp.ClientResponse, "json", side_effect=broken):
            records = await self.logged()
        assert_only_in_debug(self, records, ["台積電", quote("台積電")], summary="client error")
        self.assertIn("ClientOSError（EPIPE）", self.warnings(records))

    async def test_an_unexpected_error_that_carries_the_query(self):
        with mock.patch.object(aiohttp.ClientResponse, "json", side_effect=ValueError("台積電 股價 讀不懂")):
            records = await self.logged()
        assert_only_in_debug(self, records, ["台積電", "讀不懂"], summary="unexpected error")
        self.assertIn("ValueError", self.warnings(records), "WARNING 記例外的種類")


class YahooDateTests(_FakeSearxngTestCase):
    """Yahoo 不給日期欄、日期寫在摘要開頭：讀出來當結果的日期，摘要拿掉那一段。"""

    NOW = datetime(2026, 11, 28, 22, 30, tzinfo=APP_TZ)

    def result(self, content, *, engines=("yahoo",), published=None):
        item = {"url": f"https://y.example/{abs(hash(content))}", "title": "t", "content": content,
                "engine": engines[0], "engines": list(engines)}
        if len(engines) == 1:
            item.pop("engines")             # 只有一個引擎時只看 engine 也要認得
        if published:
            item["publishedDate"] = published
        return item

    async def fetch_results(self, *items):
        self.fake.extra = {"results": list(items)}
        with mock.patch.object(searxng, "_now", lambda: self.NOW):
            return (await self.fetch()).results

    async def test_absolute_and_relative_dates_at_the_start_of_the_snippet(self):
        results = await self.fetch_results(
            self.result("Nov 20, 2026 · Version 3.8 of Wuthering Waves"),
            self.result("5 days ago · See the list of all banners"),
            self.result("1 day ago · 台積電月營收"),
            self.result("14 hours ago · 黃仁勳回任"),
            self.result("Sept 3, 2026 · 舊文"))
        self.assertEqual([(r.published_date, r.snippet) for r in results], [
            ("2026-11-20", "Version 3.8 of Wuthering Waves"),
            ("2026-11-23T22:30:00+08:00", "See the list of all banners"),
            ("2026-11-27T22:30:00+08:00", "台積電月營收"),
            ("2026-11-28T08:30:00+08:00", "黃仁勳回任"),
            ("2026-09-03", "舊文")])

    async def test_a_date_merged_from_another_engine_still_counts(self):
        (merged,) = await self.fetch_results(self.result("Oct 3, 2026 · 內文", engines=("duckduckgo", "yahoo")))
        self.assertEqual((merged.published_date, merged.snippet), ("2026-10-03", "內文"))

    async def test_left_alone_when_it_is_not_a_yahoo_date(self):
        results = await self.fetch_results(
            self.result("Nov 20, 2026 · 別的引擎", engines=("duckduckgo",)),              # 不是 Yahoo 的摘要
            self.result("Nov 20, 2026 · 已有日期", published="2026-11-21T08:00:00"),     # SearXNG 給了就用它的
            self.result("Version 3, 2026 · 不是月份"),
            self.result("Feb 30, 2026 · 沒有這天"),
            self.result("沒有日期的摘要 · 中間有點"))
        self.assertEqual([(r.published_date, r.snippet) for r in results], [
            (None, "Nov 20, 2026 · 別的引擎"),
            ("2026-11-21T08:00:00", "Nov 20, 2026 · 已有日期"),
            (None, "Version 3, 2026 · 不是月份"),
            (None, "Feb 30, 2026 · 沒有這天"),
            (None, "沒有日期的摘要 · 中間有點")])

    async def test_a_count_too_large_for_a_date_leaves_that_snippet_alone(self):
        # 摘要是網頁寫的：照算會早於西元 1 年或超過時間長度的上限，丟出例外會讓整次搜尋的結果都沒了
        results = await self.fetch_results(
            self.result("200000 weeks ago · 早於西元 1 年"),
            self.result("1000000000 days ago · 超過時間長度的上限"),
            self.result("3 days ago · 正常的那筆"))
        self.assertEqual([(r.published_date, r.snippet) for r in results], [
            (None, "200000 weeks ago · 早於西元 1 年"),
            (None, "1000000000 days ago · 超過時間長度的上限"),
            ("2026-11-25T22:30:00+08:00", "正常的那筆")])


class DuplicateUrlTests(_FakeSearxngTestCase):
    """同一頁換個寫法（http／https、www.、結尾斜線、追蹤參數）只留第一筆、不佔名額；缺的日期與摘要從後來那筆補。"""

    async def test_the_same_page_written_twice_takes_one_place(self):
        self.fake.extra = {"results": [
            {"url": "https://n.example/1", "title": "A", "content": "", "engine": "duckduckgo"},
            {"url": "http://www.n.example/1/?utm_source=x", "title": "A2", "content": "摘要", "engine": "duckduckgo",
             "publishedDate": "2026-11-20T00:00:00"},
            {"url": "https://n.example/2", "title": "B", "content": "b", "engine": "duckduckgo"}]}

        result = await self.fetch(limit=2)

        self.assertEqual([(r.title, r.url, r.snippet, r.published_date) for r in result.results],
                         [("A", "https://n.example/1", "摘要", "2026-11-20T00:00:00"), ("B", "https://n.example/2", "b", None)])

    def test_merge_keeps_the_first_in_place_and_fills_only_what_it_lacked(self):
        first = WebResult(title="a", url="https://a.example/x", snippet="", engine="yahoo")
        other = WebResult(title="o", url="https://o.example/", snippet="o", engine="yahoo")
        dup = WebResult(title="b", url="http://www.a.example/x/#top", snippet="s", engine="duckduckgo news",
                        published_date="2026-11-01")
        merged = searxng.merge_results([first, other], [dup])
        self.assertEqual([(r.title, r.snippet, r.published_date) for r in merged], [("a", "s", "2026-11-01"), ("o", "o", None)])
        full = WebResult(title="f", url="https://a.example/x", snippet="f", engine="yahoo", published_date="2026-10-01")
        self.assertEqual(searxng.merge_results([full], [dup]), [full], "先到的都有就不動")


class DirectAnswerTests(_FakeSearxngTestCase):

    async def test_currency_answer_is_kept(self):
        self.fake.extra = {"answers": [{"engine": "currency", "url": "https://duckduckgo.com/?q=USD+to+TWD",
                                        "answer": "1.0 USD = 31.96 TWD"}]}
        result = await self.fetch(engines="currency")
        self.assertEqual(result.answers, ["1.0 USD = 31.96 TWD（currency）"])
        self.assertEqual(result.meta["answer_count"], 1)

    async def test_weather_names_the_country_and_marks_a_partial_today(self):
        weather = {**WEATHER, "current": {**WEATHER["current"],
                                          "location": {"name": "Zhongshan", "country_code": "CN"}},
                   "forecasts": [forecast("2026-10-09T15:00:00", 27.0, "clear sky"),
                                 forecast("2026-10-09T21:00:00", 24.0, "clear sky"),
                                 forecast("2026-10-10T00:00:00", 23.0, "rain")]}
        self.fake.extra = {"answers": [weather]}

        (line,) = (await self.fetch(engines="openmeteo")).answers

        self.assertTrue(line.startswith("Zhongshan（CN） 天氣"))
        self.assertIn("10-09（剩下時段）：24～27°C", line)
        self.assertIn("10-10：23～23°C，rain", line)

    async def test_weather_days_follow_the_local_clock(self):
        # SearXNG 給的是台灣時間；倫敦（夏令 UTC+1）的 10-10 是台灣 10-10 07:00 到 10-11 06:59
        london = {"name": "London", "country_code": "GB", "timezone": "Europe/London"}
        weather = {"engine": "openmeteo", "current": {"location": london, "temperature": {"val": 12}},
                   "forecasts": [{**forecast("2026-10-10T06:00:00", 9.0, "fog"), "location": london},
                                 {**forecast("2026-10-10T07:00:00", 10.0, "clear sky"), "location": london},
                                 {**forecast("2026-10-11T06:00:00", 15.0, "clear sky"), "location": london}]}
        self.fake.extra = {"answers": [weather]}

        (line,) = (await self.fetch(engines="openmeteo")).answers

        self.assertIn("10-09（剩下時段）：9～9°C，fog", line)
        self.assertIn("10-10：10～15°C，clear sky", line)

    async def test_weather_answer_becomes_a_short_forecast(self):
        self.fake.extra = {"answers": [WEATHER]}

        (line,) = (await self.fetch(engines="openmeteo")).answers

        self.assertTrue(line.startswith("Taipei 天氣（openmeteo 預報）：現在 23.2°C、partly cloudy、濕度 85%"))
        self.assertIn("10-10：23.5～27.8°C，partly cloudy、light drizzle", line)
        self.assertIn("10-11：22～22°C，overcast", line)
        self.assertIn("10-12", line)
        self.assertNotIn("10-13", line)                       # 最多 3 天

    async def test_plugin_answers_and_infoboxes_are_left_out(self):
        self.fake.extra = {"answers": [{"engine": "plugin: self_info", "answer": "Your IP is: 1.2.3.4"}],
                           "infoboxes": [{"infobox": "台積電", "content": "晶圓代工公司"}]}
        result = await self.fetch()
        self.assertEqual(result.answers, [])

    async def test_odd_answers_are_ignored_and_the_count_is_capped(self):
        self.fake.extra = {"answers": ["純文字", {"engine": "x"}, {"answer": "  "}] +
                                      [{"answer": f"答案{i}"} for i in range(5)]}
        result = await self.fetch()
        self.assertEqual(result.answers, ["答案0", "答案1", "答案2"])

    def test_keyword_mode_puts_answers_first(self):
        hit = WebResult(title="標題", url="https://n.example/1", snippet="摘要", engine="bing")
        self.assertEqual(format_web_context_lines([hit], ["1.0 USD = 31.96 TWD"]),
                         ["[答] 1.0 USD = 31.96 TWD", "[1] 標題 — 摘要 <https://n.example/1>"])
        self.assertEqual(format_web_context_lines([hit]), ["[1] 標題 — 摘要 <https://n.example/1>"])


if __name__ == "__main__":
    unittest.main()
