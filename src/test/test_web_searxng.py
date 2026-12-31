"""SearXNG 用戶端（`llm/retrievers/web/searxng.py` 的 `fetch_web_results`）：用本機的假 SearXNG（aiohttp）測。

守的底線：
  - 每次查詢都帶成人內容過濾（`safesearch`）。搜圖固定嚴格，只查圖片類別
  - 被擋的引擎（真人驗證、限流、拒絕存取）記 WARNING、暫避一陣子，不然 log 只看到 0 筆；逾時不算被擋
  - 查詢字只進 DEBUG，出錯時只記例外種類（例外常帶含 q= 的網址）：乾爹串、/askai 高階查的字不能進正式 log
  - 直接答案不收 SearXNG 外掛產生的：查詢以 ip 開頭時 self_info 會回主機 IP
  - 天氣第一天不是從 0 點開始就標「剩下時段」，免得被當成整天的高低溫
  - 逐時預報只列當地首日有溫度的時點，保留原本的每日摘要，不補缺漏或截斷數字
  - 維基摘要（`infoboxes`）收成第一筆結果；別的引擎回同一頁時留下的是摘要那筆

同檔另有 Yahoo 摘要開頭的日期（`YahooDateTests`）、結果頁上標的時間換成日期（`TextDateTests`：中英文的相對時間，
認不出來的不給日期）、同一頁去重（`DuplicateUrlTests`）、其他直接答案幾組。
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
from llm.retrievers.web import WebResult, fetch_web_results, format_web_context_lines, search_web  # noqa: E402
from llm.retrievers.web import search, searxng  # noqa: E402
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
        site = web.TCPSite(self.runner, "127.0.0.1", 0)      # 埠給 0 讓系統挑空的，下面再讀出實際的埠
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.settings = AskAIWebSettings(searxng_url=f"http://127.0.0.1:{port}/search",
                                         default_engines="bing,duckduckgo", blocked_engine_cooldown_seconds=60,
                                         safesearch=1, timeout_seconds=5)

    async def asyncTearDown(self):
        await self.runner.cleanup()

    async def fetch(self, settings=None, **kwargs):
        return await fetch_web_results("台積電 股價", settings=settings or self.settings, **kwargs)



class ImageSearchTests(_FakeSearxngTestCase):
    """用假的 HTTP 端點觀察搜圖參數與來源，連結果不足時的路由也一起驗。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        search._cache.clear()
        self.addCleanup(search._cache.clear)

    async def test_image_search_never_supplements_with_web_pages(self):
        self.fake.extra = {"answers": [{"answer": "文字"}], "infoboxes": [{"id": "https://article.example/1",
                                                                       "content": "摘要"}]}
        outcome = await search_web("海岸", settings=self.settings, categories="images")
        self.assertEqual(self.fake.requests, [{"q": "海岸", "format": "json", "language": self.settings.language,
                                               "safesearch": "2", "categories": "images"}])
        self.assertEqual((outcome.results, outcome.answers), ([], []))

    async def test_keep_multiple_images_per_page_until_titles_are_checked(self):
        # 在 search-mcp 比對標題前先留一頁，避免前幾筆離題時漏掉後面的圖。
        first = {"url": "https://gallery.example/page", "title": "海岸 風景", "engine": "gallery",
                 "img_src": "https://photo.example/a.jpg", "thumbnail_src": "https://photo.example/s.jpg"}
        self.fake.extra["results"] = [
            dict(first, title="其他", img_src="https://photo.example/b.jpg", thumbnail_src="",
                 thumbnail="https://photo.example/t.jpg"),
            *(dict(first, title="其他", img_src=f"https://photo.example/{i}.jpg") for i in range(20)),
            first,
        ]
        outcome = await search_web("海岸", settings=self.settings, categories="images")
        self.assertEqual(len(outcome.results), 22)
        ends = (outcome.results[0], outcome.results[-1])
        self.assertEqual([(r.title, r.url, r.image_url, r.thumbnail_url) for r in ends], [
            ("其他", first["url"], "https://photo.example/b.jpg", "https://photo.example/t.jpg"),
            ("海岸 風景", first["url"], first["img_src"], first["thumbnail_src"]),
        ])

    async def test_unsafe_links_do_not_reach_the_picker(self):
        good = {"title": "海岸", "url": "https://gallery.example/page", "img_src": "https://photo.example/ok"}
        bad = ["https://127.0.0.1/p", "https://[::1]/a", "https://localhost/p", "https://local.test:8443/p",
               "https://a@b.test/p", "http://plain.example/a", "data:image/png;base64,xxx", "https://site.test/\n1",
               "https://site.test/1 2", "https://site.test/a\\b", "https://site.test/" + "a" * 2000]
        self.fake.extra["results"] = [
            None, {}, "x", dict(good, title=1), dict(good, img_src=1), dict(good, url=None),
            *({**good, key: value, "title": "不收"} for key in ("url", "img_src") for value in bad),
            *(dict(good, img_src=f"https://photo.example/{i}", thumbnail_src=value) for i, value in enumerate(bad)),
            good,
        ]
        hits = (await self.fetch(categories="images")).results
        self.assertEqual([(hit.title, hit.thumbnail_url) for hit in hits], [("海岸", "")] * (len(bad) + 1))
        self.assertEqual(hits[-1].image_url, good["img_src"])


class FetchWebResultsTests(_FakeSearxngTestCase):
    """查詢帶的參數，與被擋的引擎先不問、暫避時間過了再問。"""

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
        """SearXNG 遇到逾時、HTTP 錯誤也會自己暫停引擎幾秒、寫成「Suspended: …」：
        要看原因本身，不能看到 Suspended 就算被擋。"""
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

    async def test_the_wiki_engine_alone_does_not_count_as_something_left_to_ask(self):
        # 只送維基的話它一回應就算查得成，SearXNG 壞了也輪不到備援
        wiki = AskAIWebSettings(searxng_url=self.settings.searxng_url, default_engines="bing,duckduckgo,wikipedia",
                                blocked_engine_cooldown_seconds=60, timeout_seconds=5)
        self.fake.unresponsive = [["bing", "CAPTCHA"], ["duckduckgo", "CAPTCHA"]]
        with self.assertLogs("llm.retrievers.web.searxng", "WARNING"):
            await self.fetch(wiki)

        result = await self.fetch(wiki)

        self.assertEqual(self.fake.requests[1]["engines"], "bing,duckduckgo,wikipedia")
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
        # 每筆給不同的網址：網址一樣會被當成同一頁併掉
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


class TextDateTests(unittest.TestCase):
    """結果頁上標的一小段時間 → 日期（`text_date`；瀏覽器備援讀新聞的時間用）：整段是日期或相對時間才認，不猜。"""

    NOW = datetime(2026, 12, 18, 16, 0, tzinfo=APP_TZ)

    def date(self, text):
        return searxng.text_date(text, self.NOW)

    def test_relative_times_in_chinese_and_english_count_back_from_now(self):
        for text, expected in (
                ("44 分鐘前", "2026-12-18T15:16:00+08:00"), ("8 小時前", "2026-12-18T08:00:00+08:00"),
                ("3 天前", "2026-12-15T16:00:00+08:00"), ("1 週前", "2026-12-11T16:00:00+08:00"),
                ("2小时前", "2026-12-18T14:00:00+08:00"), ("30 minutes ago", "2026-12-18T15:30:00+08:00"),
                ("1 hour ago", "2026-12-18T15:00:00+08:00"), ("5 hours ago", "2026-12-18T11:00:00+08:00"),
                ("2 days ago", "2026-12-16T16:00:00+08:00"), ("2 Weeks Ago", "2026-12-04T16:00:00+08:00"),
                (" 5 mins ago ", "2026-12-18T15:55:00+08:00")):
            self.assertEqual(self.date(text), expected, text)

    def test_whole_dates_are_read_as_dates(self):
        for text, expected in (("2024年9月12日", "2024-09-12"), ("2026/12/1", "2026-12-01"), ("2026-11-20", "2026-11-20"),
                               ("Nov 20, 2026", "2026-11-20"), ("September 3, 2026", "2026-09-03")):
            self.assertEqual(self.date(text), expected, text)

    def test_anything_else_gets_no_date(self):
        for text in ("", "上個月", "昨天", "3 個月前", "2 年前", "8 小時", "hours ago", "about 5 hours ago", "5 hours ago · 內文",
                     "8 小時前更新", "last week", "2 months ago", "2026年13月40日", "Foo 3, 2026", "20000 天前",
                     "200000 weeks ago"):
            self.assertIsNone(self.date(text), text)

    def test_it_counts_the_same_way_as_the_date_at_the_start_of_a_snippet(self):
        for text in ("5 days ago", "14 hours ago", "Nov 20, 2026"):
            self.assertEqual(self.date(text), searxng.snippet_date(f"{text} · 內文", self.NOW)[0], text)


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
    """匯率、天氣引擎的答案在回應的 `answers`、不在 `results`：整理成一行行文字。"""

    async def test_currency_answer_is_kept(self):
        self.fake.extra = {"answers": [{"engine": "currency", "url": "https://duckduckgo.com/?q=USD+to+TWD",
                                        "answer": "1.0 USD = 31.96 TWD"}]}
        result = await self.fetch(engines="currency")
        self.assertEqual(result.answers, ["1.0 USD = 31.96 TWD（currency）"])
        self.assertEqual(result.meta["answer_count"], 1)

    async def test_weather_names_the_country_and_marks_a_partial_today(self):
        # 地名查座標只取同名的第一筆：「Zhongshan」可能是廣東中山，帶國別模型才看得出查錯地方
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
        self.assertTrue(line.endswith("；2026-10-09 當地時間逐時氣溫預報（°C，非實測）：23:00=9"))

    async def test_weather_answer_becomes_a_short_forecast(self):
        self.fake.extra = {"answers": [WEATHER]}

        (line,) = (await self.fetch(engines="openmeteo")).answers

        self.assertTrue(line.startswith("Taipei 天氣（openmeteo 預報）：現在 23.2°C、partly cloudy、濕度 85%"))
        self.assertIn("10-10：23.5～27.8°C，partly cloudy、light drizzle", line)
        self.assertIn("10-11：22～22°C，overcast", line)
        self.assertIn("10-12", line)
        self.assertNotIn("10-13", line)                       # 最多 3 天
        self.assertTrue(line.endswith("；2026-10-10 當地時間逐時氣溫預報（°C，非實測）：00:00=23.5、06:00=27.8、09:00=26"))

    async def test_first_local_day_uses_ordered_forecasts_and_keeps_zero(self):
        self.fake.extra = {"answers": [{**WEATHER, "forecasts": [
            forecast("2026-10-11T00:00:00", 8, "clear sky"),
            forecast("2026-10-10T22:00:00", 0, "cloudy"),
            forecast("2026-10-10T13:00:00+00:00", -1.5, "fog"),
        ]}]}
        (line,) = (await self.fetch(engines="openmeteo")).answers

        self.assertIn("10-10（剩下時段）：-1.5～0°C，fog、cloudy", line)
        self.assertTrue(line.endswith("；2026-10-10 當地時間逐時氣溫預報（°C，非實測）：21:00=-1.5、22:00=0"))

    async def test_weather_without_timed_temperatures_keeps_only_the_current_reading(self):
        self.fake.extra = {"answers": [{**WEATHER, "forecasts": [
            forecast("2026-10-10", 8, "clear sky"), forecast("bad", 4, "fog"),
            forecast("2026-10-10T01:00:00", None, "cloudy"), forecast("2026-10-10T02:00:00", False, "rain"),
        ]}]}
        (line,) = (await self.fetch(engines="openmeteo")).answers
        self.assertEqual("Taipei 天氣（openmeteo 預報）：現在 23.2°C、partly cloudy、濕度 85%", line)

    async def test_forecast_stops_at_a_complete_temperature_when_space_runs_out(self):
        self.fake.extra = {"answers": [{**WEATHER, "forecasts": [
            forecast(f"2026-10-10T{hour:02}:00:00", hour + 0.5, "cloudy") for hour in range(24)
        ]}]}
        (whole,) = (await self.fetch(engines="openmeteo")).answers
        self.assertTrue(whole.endswith("22:00=22.5、23:00=23.5"))
        self.assertLessEqual(len(whole), searxng._MAX_ANSWER_CHARS)

        # 字數只能放到第二筆的小數點，整筆略過，免得截成另一個溫度。
        first, _, _ = whole.partition("、01:00=1.5")
        with mock.patch.object(searxng, "_MAX_ANSWER_CHARS", len(first) + len("、01:00=1.")):
            (short,) = (await self.fetch(engines="openmeteo")).answers
        self.assertEqual(first, short)
        with mock.patch.object(searxng, "_MAX_ANSWER_CHARS", len(first) - 1):
            (daily,) = (await self.fetch(engines="openmeteo")).answers
        self.assertTrue(daily.endswith("10-10：0.5～23.5°C，cloudy"))

    async def test_plugin_answers_are_left_out(self):
        self.fake.extra = {"answers": [{"engine": "plugin: self_info", "answer": "Your IP is: 1.2.3.4"}]}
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



def wiki_card(title, path, content, **extra):
    """SearXNG 回的維基摘要，欄位照實測的樣子（`url` 是空的，網址在 `id` 與 `urls`）。"""
    url = f"https://zh.wikipedia.org/wiki/{quote(path)}"
    return {"infobox": title, "id": url, "content": content, "urls": [{"title": "Wikipedia", "url": url}],
            "engine": "wikipedia", "engines": ["wikipedia"], "url": None, "publishedDate": None, **extra}


class InfoboxTests(_FakeSearxngTestCase):
    """維基摘要在回應的 `infoboxes`：每張收成一筆結果、排在最前面；別的引擎回的同一頁併進它。"""

    async def test_a_wiki_card_becomes_the_first_result(self):
        self.fake.extra = {"infoboxes": [wiki_card("鳴潮", "鳴潮", "《鳴潮》是開放世界動作遊戲。")]}

        result = await self.fetch()

        self.assertEqual([(r.title, r.url, r.snippet, r.engine) for r in result.results], [
            ("鳴潮", "https://zh.wikipedia.org/wiki/%E9%B3%B4%E6%BD%AE", "《鳴潮》是開放世界動作遊戲。", "wikipedia"),
            ("標題", "https://n.example/1", "摘要", "bing")])
        self.assertEqual(result.answers, [], "是一筆結果，不是直接答案")

    async def test_the_same_page_from_another_engine_keeps_the_card(self):
        card = wiki_card("白銀之城", "白銀之城", "《白銀之城》是偵探開放世界動作遊戲。" * 40)
        same_page = {"url": "http://zh.wikipedia.org/wiki/白銀之城/", "title": "白銀之城 - 维基百科", "content": "截短的摘要",
                     "engine": "yahoo", "publishedDate": "2026-12-16T08:00:00"}
        other = {"url": "https://forum.example/b", "title": "討論板", "content": "b", "engine": "yahoo"}
        self.fake.extra = {"results": [same_page, other], "infoboxes": [card]}

        result = await self.fetch()

        self.assertEqual([r.url for r in result.results],
                         ["https://zh.wikipedia.org/wiki/%E7%99%BD%E9%8A%80%E4%B9%8B%E5%9F%8E", "https://forum.example/b"])
        first = result.results[0]
        self.assertEqual((first.title, first.engine), ("白銀之城", "wikipedia"))
        self.assertTrue(first.snippet.startswith("《白銀之城》"), "留摘要的開頭一段，不換成那個引擎截短的")
        self.assertEqual(len(first.snippet), 400, "跟其他結果截一樣長")
        self.assertEqual(first.published_date, "2026-12-16T08:00:00", "缺的日期照樣從同一頁補")

    async def test_the_card_takes_a_place_in_the_top_k(self):
        self.fake.extra = {"infoboxes": [wiki_card("台積電", "台積電", "晶圓代工公司")]}

        result = await self.fetch(limit=1)

        self.assertEqual([r.engine for r in result.results], ["wikipedia"])

    async def test_cards_without_a_page_are_skipped(self):
        no_id = {**wiki_card("水星", "水星", "太陽系的行星"), "id": None}
        self.fake.extra = {"infoboxes": [
            {**wiki_card("無網址", "x", "內容"), "id": "無網址", "urls": []},
            {**wiki_card("", "空的", ""), "infobox": "", "content": ""},
            no_id,
            "不是物件",
        ]}

        result = await self.fetch()

        self.assertEqual([r.url for r in result.results],
                         ["https://zh.wikipedia.org/wiki/%E6%B0%B4%E6%98%9F", "https://n.example/1"],
                         "沒有 id 時拿 urls 的網址；沒網址的、沒名稱也沒內容的不收")


if __name__ == "__main__":
    unittest.main()
