"""網路搜尋給模型用的工具（`llm/retrievers/web/tools.py` 的 `WebSearchTools`）：/askai 網路搜尋的工具模式。

守的底線：
  - SearXNG 壞了（查不到不算）才改用付費網搜。兩家來源照同一份規則去重，OpenAI 要有完成搜尋及合法來源
  - 給了名字檢查時，查詢字像在指群友：block 不送出去、record 照送但記下；log 只留原因，查詢字只進 DEBUG
  - 題目類型由模型選，不用關鍵字分類（分不準）；查詢字只去掉「幫我查」，新聞剝字會切壞專有名詞
  - 說明與規則不把《鳴潮》排除：情報工具不在時只剩這個工具，遊戲問題也要查得到
  - 任何失敗都回 `{"error": ...}` 給模型、不往外丟；備援次數用完這類原因照實交給模型
  - 給了 `search`（bot：請 search-mcp 查）就不在這個行程查。搜圖只收 bot 送的關鍵字，遇到群友名字就停
  - 給了瀏覽器備援：SearXNG 查不到（0 筆）或壞了先問它，它有結果就不叫付費網搜，來源分開記

同檔另有兩家網搜的回應換成搜尋結果、bot 與 search-mcp 之間的標記與回覆格式。
`search_web` 與備援都是假的。
"""

import asyncio
import json
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.retrievers.web import (  # noqa: E402
    WebResult, WebRetrievalOutcome, WebSearchTools, fallback_sources, screen_query, source_note,
)
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from test import assert_only_in_debug  # noqa: E402

SETTINGS = AskAIWebSettings()
RULES_FILE = os.path.join(SRC_DIR, "settings", "prompts", "askai_web_rules.txt")


def hits(*dates):
    return [WebResult(title=f"t{i}", url=f"https://n.example/{i}", snippet=f"s{i}", engine="bing", published_date=d)
            for i, d in enumerate(dates)]


class WebSearchToolsTests(unittest.TestCase):
    """從模型給的參數到回給模型的 JSON。假的 `search_web` 回 `self.outcome`，換成例外就丟出來。"""

    def setUp(self):
        self.searches = []
        self.outcome = WebRetrievalOutcome(results=hits("2026-10-09T08:00:00", None), meta={"error": None})

        async def fake_search(query, **kwargs):
            self.searches.append({"query": query, **kwargs})
            if isinstance(self.outcome, Exception):
                raise self.outcome
            return self.outcome

        patcher = mock.patch("llm.retrievers.web.tools.search_web", side_effect=fake_search)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tools(self):
        return WebSearchTools(settings=SETTINGS, instructions="【網路搜尋規則】")

    def run_tool(self, runner, arguments, name="web_search"):
        return json.loads(asyncio.run(runner.execute(name, arguments)))

    def fallback_tools(self, replacement):
        used = []

        async def fallback(query, kind):
            used.append((query, kind))
            return replacement

        return WebSearchTools(settings=SETTINGS, instructions="", fallback=fallback), used

    def browser_tools(self, found, claude=None):
        """有瀏覽器備援的工具：`found` 是它回的結果（None＝這層沒有）；另回它與 Claude 備援各被問了什麼。"""
        asked, used = [], []

        async def browser(query, route):
            asked.append((query, route))
            return found

        async def fallback(query, kind):
            used.append((query, kind))
            return claude

        return WebSearchTools(settings=SETTINGS, instructions="", fallback=fallback, browser=browser), asked, used

    def test_the_browser_is_asked_when_searxng_found_nothing_and_its_results_are_used(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo"})
        found = WebRetrievalOutcome(results=hits(None, None), meta={"error": None, "source": "browser"})
        runner, asked, used = self.browser_tools(found)

        payload = self.run_tool(runner, {"query": "幫我查 輪椅角 意思"})

        route = {"categories": None, "time_range": None, "language": None, "engines": None}
        self.assertEqual(asked, [("輪椅角 意思", route)], "同一個整理過的查詢字與路由")
        self.assertEqual([hit["url"] for hit in payload["results"]], ["https://n.example/0", "https://n.example/1"])
        self.assertEqual(used, [], "瀏覽器有結果就不叫 Claude 網搜")
        call = runner.calls[0]
        self.assertEqual((call["fallback_reason"], call["fallback_used"], call["fallback_source"]),
                         ("no_results", True, "browser"))
        self.assertNotIn("fallback_urls", call)
        self.assertEqual(fallback_sources(runner.calls), [], "回答附的來源只認付費網搜的")

    def test_the_browser_comes_before_claude_when_searxng_broke(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
        found = WebRetrievalOutcome(results=hits(None), meta={"error": None, "source": "browser"})
        runner, asked, used = self.browser_tools(found, claude=WebRetrievalOutcome(results=[], meta={"source": "claude"}))

        payload = self.run_tool(runner, {"query": "輝達 財報", "kind": "news"})

        self.assertEqual([route["categories"] for _query, route in asked], ["news"], "路由照題目類型，走不走由那一層決定")
        self.assertEqual(used, [])
        self.assertEqual(len(payload["results"]), 1)
        self.assertEqual((runner.calls[0]["fallback_reason"], runner.calls[0]["fallback_source"]), ("timeout", "browser"))

    def test_claude_is_asked_as_before_when_the_browser_has_nothing(self):
        claude = WebRetrievalOutcome(results=hits("2026-11-01"), answers=["重點"], meta={"error": None, "source": "claude"})
        runner, asked, used = self.browser_tools(None, claude=claude)
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo"})
        self.run_tool(runner, {"query": "冷門的東西"})
        self.assertEqual((len(asked), used), (1, []), "SearXNG 只是查不到：瀏覽器沒有也不叫 Claude（條件沒變）")
        self.assertNotIn("fallback_reason", runner.calls[0])

        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
        payload = self.run_tool(runner, {"query": "冷門的東西"})
        self.assertEqual((len(asked), used), (2, [("冷門的東西", "general")]), "SearXNG 壞了、瀏覽器沒有：才輪到 Claude")
        self.assertEqual(payload["answers"], ["重點"])
        self.assertEqual((runner.calls[1]["fallback_reason"], runner.calls[1]["fallback_source"]), ("timeout", "claude"))

    def test_the_browser_is_left_alone_when_searxng_answered_or_none_was_given(self):
        runner, asked, _used = self.browser_tools(WebRetrievalOutcome(results=hits(None), meta={"source": "browser"}))
        self.run_tool(runner, {"query": "鳴潮"})
        self.outcome = WebRetrievalOutcome(results=[], answers=["1 USD = 32 TWD"], meta={"error": None})
        self.run_tool(runner, {"query": "1 USD to TWD", "kind": "currency"})
        self.assertEqual(asked, [], "有結果、有直接答案都不問")
        self.assertNotIn("fallback_reason", runner.calls[0])

        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo"})
        payload = self.run_tool(self.tools(), {"query": "冷門的東西"})
        self.assertEqual(payload, {"results": []}, "沒給瀏覽器備援（網搜評估）照原本的")

    def test_a_broken_searxng_falls_back_with_the_same_query(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
        claude = WebRetrievalOutcome(results=hits("2026-11-01", None), answers=["Claude 整理的重點"],
                                     meta={"error": None, "source": "claude"})
        runner, used = self.fallback_tools(claude)
        payload = self.run_tool(runner, {"query": "幫我查 輝達 財報", "kind": "news"})
        self.assertEqual(used, [("輝達 財報", "news")])
        self.assertEqual(payload["answers"], ["Claude 整理的重點"])
        self.assertEqual(runner.calls[0]["fallback_reason"], "timeout")
        self.assertTrue(runner.calls[0]["fallback_used"])
        self.assertEqual(("claude", ["https://n.example/0", "https://n.example/1"]),
                         (runner.calls[0]["fallback_source"], runner.calls[0]["fallback_urls"]),
                         "Claude 給的來源記進呼叫紀錄（回答要附）")

    def test_paid_search_sources_share_one_deduplication_and_display_limit(self):
        records = [{"fallback_source": "claude", "fallback_urls": ["u1", "u2"]},
                   {"fallback_used": False, "result_urls": ["searxng"]},
                   {"fallback_source": "other", "fallback_urls": ["別家的來源"]},
                   {"fallback_source": "openai", "fallback_urls": ["u2", "u3", "u4", "u5", "u6"]},
                   "不是紀錄"]
        self.assertEqual(["u1", "u2", "u3", "u4", "u5"], fallback_sources(records), "照順序去重、最多 5 個")
        spelled = [{"fallback_source": "claude", "fallback_urls": ["https://www.a.example/x/", "https://b.example/y"]},
                   {"fallback_source": "openai", "fallback_urls": ["https://a.example/x?utm_source=z"]}]
        self.assertEqual(["https://www.a.example/x/", "https://b.example/y"], fallback_sources(spelled),
                         "同一頁換個寫法也算重複，留第一次的寫法")
        self.assertEqual([], fallback_sources(None))
        self.assertEqual(["u1", "u2", "h1"], fallback_sources(records[:2], also=["u2", "h1", "h1", ""]),
                         "交給 Hermes 時轉送端點記的來源一起算：去重、照順序接在後面")
        self.assertEqual(["u1", "u2", "u3", "u4", "u5"], fallback_sources(records, also=["h1"]), "一起算上限")
        self.assertEqual("來源：<https://a.example> <https://b.example>",
                         source_note(["https://a.example", "https://b.example"]), "角括號讓 Discord 不展開預覽")

    def test_no_fallback_when_searxng_just_found_nothing_or_the_fallback_declines(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo"})
        runner, used = self.fallback_tools(None)
        self.run_tool(runner, {"query": "冷門的東西"})
        self.assertEqual(used, [], "查不到不算壞")
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "http_502"})
        payload = self.run_tool(runner, {"query": "冷門的東西"})
        self.assertIn("http_502", payload["error"], "備援回 None 就照原本的錯誤")
        self.assertFalse(runner.calls[1]["fallback_used"])

    def test_unrelated_search_results_do_not_count_as_paid_search_sources(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
        runner, _ = self.fallback_tools(WebRetrievalOutcome(results=hits("2026-11-01"), meta={"error": None, "source": "other"}))
        self.run_tool(runner, {"query": "新聞"})
        self.assertEqual("other", runner.calls[0]["fallback_source"])
        self.assertEqual([], fallback_sources(runner.calls))

    def test_an_exhausted_fallback_is_passed_on_to_the_model(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
        runner, _ = self.fallback_tools(WebRetrievalOutcome(results=[], meta={"error": "今天的次數用完了，已通知管理員"}))
        payload = self.run_tool(runner, {"query": "新聞"})
        self.assertIn("已通知管理員", payload["error"])

    def test_an_injected_search_does_the_looking_up_and_the_rest_stays_the_same(self):
        asked = []

        async def remote(query, kind, route, record):
            asked.append((query, kind, route))
            record.update(fallback_reason="timeout", fallback_used=True, fallback_source="claude",
                          fallback_urls=["https://n.example/0"])
            return self.outcome

        async def screen(query):
            return "群友名字" if "小乙" in query else None

        runner = WebSearchTools(settings=SETTINGS, instructions="", screen=screen, search=remote)
        payload = self.run_tool(runner, {"query": "幫我查 輝達 財報", "kind": "news"})
        self.assertEqual(self.searches, [], "不在這個行程查 SearXNG")
        self.assertEqual(asked, [("輝達 財報", "news", {"categories": "news", "time_range": None, "language": None,
                                                   "engines": None})], "整理過的查詢字與照題目類型換好的路由")
        self.assertEqual([hit["url"] for hit in payload["results"]], ["https://n.example/0", "https://n.example/1"])
        call = runner.calls[0]
        self.assertEqual((call["query"], call["kind"], call["result_count"]), ("輝達 財報", "news", 2))
        self.assertEqual(fallback_sources(runner.calls), ["https://n.example/0"], "備援的經過照舊在呼叫紀錄裡")
        blocking = WebSearchTools(settings=SETTINGS.model_copy(update={"name_check": "block"}), instructions="",
                                  screen=screen, search=remote)
        self.assertIn("群友的名字", self.run_tool(blocking, {"query": "小乙 生日"})["error"])
        self.assertEqual(len(asked), 1, "名字檢查擋下的不送去查")

    def screened_tools(self, settings=SETTINGS):
        seen = []

        async def screen(query):
            seen.append(query)
            return "群友名字" if "小乙" in query else "識別碼" if "123456789" in query else None

        return WebSearchTools(settings=settings, instructions="", screen=screen), seen

    def test_a_query_with_a_member_name_is_recorded_and_still_sent_by_default(self):
        runner, seen = self.screened_tools()
        payload = self.run_tool(runner, {"query": "幫我查 小乙生日"})
        self.assertIn("results", payload)
        self.assertEqual(seen, ["小乙生日"], "檢查的是真的要送出去的查詢字")
        self.assertEqual([s["query"] for s in self.searches], ["小乙生日"])
        self.assertEqual(runner.calls[0]["name_check"], "群友名字")
        self.run_tool(runner, {"query": "鳴潮 2.8 版本"})
        self.assertNotIn("name_check", runner.calls[1])

    def test_a_query_with_a_member_name_or_an_id_is_not_sent_when_set_to_block(self):
        runner, _ = self.screened_tools(SETTINGS.model_copy(update={"name_check": "block"}))
        payload = self.run_tool(runner, {"query": "小乙 生日"})
        self.assertIn("群友的名字", payload["error"])
        payload = self.run_tool(runner, {"query": "UID 123456789 是誰"})
        self.assertIn("識別碼", payload["error"])
        self.assertEqual(self.searches, [])
        self.assertEqual(runner.calls[1]["name_check"], "識別碼")

    def test_without_a_screen_nothing_is_checked(self):
        """沒給檢查就算設定是 block 也不檢查：插話在外層自己檢查，不給 screen。"""
        runner = WebSearchTools(settings=SETTINGS.model_copy(update={"name_check": "block"}), instructions="")
        self.run_tool(runner, {"query": "小乙 生日"})
        self.assertEqual(len(self.searches), 1)
        self.assertNotIn("name_check", runner.calls[0])

    def test_screen_query_returns_the_reason_and_whether_to_block(self):
        async def screen(query):
            return "群友名字" if "小乙" in query else None

        self.assertEqual(asyncio.run(screen_query("今天天氣", screen, SETTINGS)), (None, False))
        self.assertEqual(asyncio.run(screen_query("小乙 生日", None, SETTINGS)), (None, False))
        with self.assertLogs("llm.retrievers.web.tools", "INFO"):
            self.assertEqual(asyncio.run(screen_query("小乙 生日", screen, SETTINGS)), ("群友名字", False))
        block = SETTINGS.model_copy(update={"name_check": "block"})
        with self.assertLogs("llm.retrievers.web.tools", "INFO"):
            self.assertEqual(asyncio.run(screen_query("小乙 生日", screen, block)), ("群友名字", True))

    def test_the_screened_query_is_only_in_the_debug_line(self):
        async def screen(query):
            return "群友名字"

        with self.assertLogs("llm.retrievers.web.tools", "DEBUG") as logs:
            asyncio.run(screen_query("小乙 生日", screen, SETTINGS))
        assert_only_in_debug(self, logs.records, ["小乙"], summary="群友名字")

    def test_declares_one_tool_with_a_required_query_and_a_kind(self):
        (tool,) = self.tools().tools
        params = tool["function"]["parameters"]
        self.assertEqual(tool["function"]["name"], "web_search")
        self.assertEqual(params["required"], ["query"])
        self.assertCountEqual(params["properties"]["kind"]["enum"],
                              ["general", "news", "weather", "currency", "daily_temperature"])

    def test_images_are_private_to_the_bot_and_require_screened_keywords(self):
        screen = mock.AsyncMock(return_value="名字")
        remote = mock.AsyncMock(return_value=self.outcome)
        runner = WebSearchTools(settings=SETTINGS, screen=screen, search=remote)
        self.assertIn("error", self.run_tool(runner, {"kind": "images", "query": "海岸"}))
        screen.assert_not_awaited()
        self.assertEqual(asyncio.run(runner.search_images("請幫我查   海岸")), [])
        screen.assert_awaited_once_with("海岸")
        screen.return_value = None
        for query in (" ", "!general 海岸", "海岸 ?news"):
            self.assertEqual(asyncio.run(runner.search_images(query)), [])
        for partial in (WebSearchTools(settings=SETTINGS, search=remote), WebSearchTools(settings=SETTINGS, screen=screen)):
            self.assertEqual(asyncio.run(partial.search_images("海岸")), [])
        remote.assert_not_awaited()
        self.assertEqual(self.searches, [])

    def test_image_search_ignores_legacy_results_and_checks_returned_urls(self):
        remote = mock.AsyncMock(return_value=self.outcome)
        runner = WebSearchTools(settings=SETTINGS, screen=mock.AsyncMock(return_value=None), search=remote)
        self.assertEqual(asyncio.run(runner.search_images("舊版")), [])
        self.assertEqual(remote.await_args.args[:3], ("舊版", "images", {"categories": "images"}))
        good = dict(title="雲", url="https://page.example/1", image_url="https://img.example/1.jpg", thumbnail_url="")
        self.outcome.results[:] = [
            WebResult(**{**good, key: "https://127.0.0.1/no"}, engine="", snippet="")
            for key in ("url", "image_url", "thumbnail_url")
        ]
        self.assertEqual(asyncio.run(runner.search_images("雲")), [good])
        remote.side_effect = ConnectionError("不應進入警告的查詢字")
        with self.assertLogs("llm.retrievers.web.tools", "WARNING") as logs:
            self.assertEqual(asyncio.run(runner.search_images("雲")), [])
        self.assertNotIn("不應進入警告的查詢字", str(logs.output))

    def test_daily_observations_skip_forecast_browser_and_paid_fallbacks(self):
        query = "臺北市 2020-01-01 2020-01-02"
        fallback = mock.AsyncMock()
        browser = mock.AsyncMock()
        runner = WebSearchTools(settings=SETTINGS, instructions="", fallback=fallback, browser=browser)
        measurements = {"station_id": "466920"}
        results = [WebRetrievalOutcome([], {"daily_temperature": measurements}, ["臺北站"]),
                   WebRetrievalOutcome([], {"error": "unavailable"})]
        with mock.patch("llm.retrievers.web.tools.search_daily_temperature", side_effect=results) as daily:
            args = {"query": query, "kind": "daily_temperature"}
            self.assertEqual(self.run_tool(runner, args).get("daily_temperature"), measurements)
            self.assertIn("error", self.run_tool(runner, args))
            self.assertIn("error", self.run_tool(runner, dict(args, query="Taipei")))
            self.assertEqual(daily.await_args_list, [mock.call(query)] * 2)
        self.assertFalse(self.searches)
        browser.assert_not_awaited()
        fallback.assert_not_awaited()

    def test_rules_come_from_the_default_rules_file(self):
        with open(RULES_FILE, encoding="utf-8") as f:
            expected = f.read().strip()
        runner = WebSearchTools(settings=AskAIWebSettings())                   # 正式環境的預設路徑
        self.assertEqual(runner.instructions.strip(), expected)
        self.assertIn("【網路搜尋規則】", runner.instructions)

    def test_game_questions_can_use_it_when_there_is_no_intel_tool(self):
        (tool,) = self.tools().tools
        description = tool["function"]["description"]
        self.assertNotIn("《鳴潮》以外", description)
        self.assertIn("沒有時也用這個查", description)
        with open(RULES_FILE, encoding="utf-8") as f:
            rules = f.read()
        self.assertNotIn("《鳴潮》以外", rules)
        self.assertIn("沒有 search 可以用時", rules)

    def test_rules_ask_for_two_or_three_keywords(self):
        # 模型常把整句問句或「最新 介紹」這類字塞進 query，引擎只對到一部分、或整個查不到
        with open(RULES_FILE, encoding="utf-8") as f:
            rules = f.read()
        self.assertIn("2～3 個詞", rules)
        self.assertIn("不寫整句問句", rules)

    def route(self, search):
        return tuple(search[key] for key in ("categories", "time_range", "language", "engines"))

    def test_general_has_no_time_range_and_no_keyword_routing(self):
        runner = self.tools()

        self.run_tool(runner, '{"query": "幫我查 台北 天氣 明天"}')                    # 沒給 kind：一般搜尋
        self.run_tool(runner, '{"query": "台積電 股價 今天", "kind": "general"}')

        weather_words, stock = self.searches
        self.assertEqual(weather_words["query"], "台北 天氣 明天")                   # 去掉「幫我查」
        self.assertEqual(self.route(weather_words), (None, None, None, None))      # 不因「天氣」「今天」被分去別類
        self.assertEqual(self.route(stock), (None, None, None, None))
        self.assertEqual(runner.calls[0]["kind"], "general")

    def test_news_is_not_limited_in_time_and_keeps_the_model_keywords(self):
        """新聞不限時間：新的排前面由 `search_web` 照日期排。"""
        runner = self.tools()

        self.run_tool(runner, '{"query": "nasdaq tech stocks", "kind": "news"}')
        self.run_tool(runner, '{"query": "iPhone 17 新聞", "kind": "news"}')

        english, chinese = self.searches
        self.assertEqual(self.route(english), ("news", None, "en", None))          # 沒有中文：英文語系；不限時間
        self.assertEqual(chinese["query"], "iPhone 17 新聞")                       # 不剝字：剝掉「新聞」只剩英文，會被當成英文查詢
        self.assertEqual(self.route(chinese), ("news", None, None, None))          # 有中文就用中文語系

    def test_weather_and_currency_use_their_own_engines(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None}, answers=["答案"])
        runner = self.tools()

        self.run_tool(runner, '{"query": "Taipei", "kind": "weather"}')
        self.run_tool(runner, '{"query": "1 USD to TWD", "kind": "currency"}')

        weather, currency = self.searches
        self.assertEqual(self.route(weather), (None, None, "en", SETTINGS.weather_engines))
        self.assertEqual(self.route(currency), (None, None, "en", SETTINGS.currency_engines))
        self.assertEqual(runner.calls[0]["route"]["engines"], SETTINGS.weather_engines)

    def test_weather_and_currency_queries_are_tidied_for_their_engines(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None}, answers=["答案"])
        runner = self.tools()

        self.run_tool(runner, '{"query": "Taipei tomorrow weather", "kind": "weather"}')
        self.run_tool(runner, '{"query": "New Taipei", "kind": "weather"}')
        self.run_tool(runner, '{"query": "台北", "kind": "weather"}')
        self.run_tool(runner, '{"query": "換 1,000 usd to twd", "kind": "currency"}')

        self.assertEqual([s["query"] for s in self.searches],
                         ["Taipei", "New Taipei", "台北", "1000 USD to TWD"])

    def test_a_silent_engine_is_not_reported_as_a_wrong_query(self):
        self.outcome = WebRetrievalOutcome(results=[], answers=[],
                                           meta={"error": None, "unresponsive_engines": [["openmeteo", "timeout"]]})
        reply = self.run_tool(self.tools(), '{"query": "Taipei", "kind": "weather"}')
        self.assertIn("天氣服務這次沒回應", reply["error"])
        self.assertNotIn("note", reply)

    def test_no_direct_answer_tells_the_model_how_to_ask(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": None})
        for kind, words in (("weather", "英文地名"), ("currency", "1 USD to TWD")):
            with self.subTest(kind=kind):
                reply = self.run_tool(self.tools(), json.dumps({"query": "台北", "kind": kind}))
                self.assertIn(words, reply["note"])
                self.assertEqual(reply["answers"], [])
        reply = self.run_tool(self.tools(), '{"query": "台北", "kind": "general"}')
        self.assertNotIn("note", reply)
        self.assertEqual(self.searches[0]["language"], "en")          # 天氣就算給了中文地名也用英文語系

    def test_unknown_kind_is_an_error_for_the_model(self):
        reply = self.run_tool(self.tools(), '{"query": "台北", "kind": "stocks"}')
        self.assertIn("general", reply["error"])
        self.assertEqual(self.searches, [])

    def test_results_are_compact_and_the_call_is_recorded(self):
        fallback = {"attempted": True, "result_count": 2, "error": None}
        self.outcome = WebRetrievalOutcome(results=self.outcome.results, meta={"error": None, "fallback": fallback})
        runner = self.tools()

        reply = self.run_tool(runner, '{"query": "颱風 動態"}')

        self.assertEqual(reply["results"][0], {"title": "t0", "url": "https://n.example/0", "snippet": "s0",
                                               "published_date": "2026-10-09"})     # setUp 給的時刻只取到日
        self.assertNotIn("published_date", reply["results"][1])
        (call,) = runner.calls
        self.assertEqual((call["tool"], call["query"], call["result_count"]), ("web_search", "颱風 動態", 2))
        self.assertEqual(call["result_urls"], ["https://n.example/0", "https://n.example/1"])
        self.assertEqual(call["fallback"], fallback)
        self.assertNotIn("error", call)

    def test_direct_answers_come_first(self):
        self.outcome = WebRetrievalOutcome(results=hits(None), meta={"error": None}, answers=["1.0 USD = 31.96 TWD"])
        runner = self.tools()

        reply = self.run_tool(runner, '{"query": "1 USD to TWD"}')

        self.assertEqual(list(reply), ["answers", "results"])
        self.assertEqual(reply["answers"], ["1.0 USD = 31.96 TWD"])
        self.assertEqual(runner.calls[0]["answer_count"], 1)

    def test_an_answer_is_enough_even_when_searxng_reports_an_error(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"}, answers=["Taipei 天氣"])
        self.assertEqual(self.run_tool(self.tools(), '{"query": "Taipei"}'), {"answers": ["Taipei 天氣"], "results": []})

    def test_failures_come_back_to_the_model(self):
        cases = {
            "參數不是 JSON": ("web_search", "{壞掉"),
            "空的查詢": ("web_search", '{"query": "  "}'),
            "不認得的工具": ("weather", '{"query": "台北"}'),
        }
        for label, (name, arguments) in cases.items():
            with self.subTest(label):
                runner = self.tools()
                reply = self.run_tool(runner, arguments, name=name)
                self.assertIn("error", reply)
                self.assertIn("error", runner.calls[0])
        self.assertEqual(self.searches, [])

    def test_searxng_errors_and_surprises_do_not_escape(self):
        self.outcome = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
        self.assertIn("timeout", self.run_tool(self.tools(), '{"query": "颱風"}')["error"])

        self.outcome = RuntimeError("boom")
        with self.assertLogs("llm.retrievers.web.tools", level="WARNING"):
            self.assertIn("RuntimeError", self.run_tool(self.tools(), '{"query": "颱風"}')["error"])

    def test_a_surprise_that_carries_the_query_is_only_in_the_debug_line(self):
        self.outcome = RuntimeError("颱風 查到一半壞了 https://n.example/q?q=颱風")
        with self.assertLogs("llm.retrievers.web.tools", "DEBUG") as logs:
            self.run_tool(self.tools(), '{"query": "颱風"}')
        assert_only_in_debug(self, logs.records, ["颱風", "n.example"], summary="網路搜尋工具失敗")


class OpenAIWebBlocksTests(unittest.TestCase):
    """轉送前只取實際搜尋過的結果。內文與引註最優先，工具另外讀過的網址補在後面。"""

    def test_citations_come_first_and_inline_links_survive_the_messages_conversion(self):
        from llm.client.anthropic_client import from_claude_message
        from llm.retrievers.web.tools import openai_web_blocks

        text = "重點 [來源](https://a.example/x)"
        blocks = openai_web_blocks({"output": [
            {"type": "web_search_call", "id": "s", "status": "completed", "action": {"type": "search", "sources": [
                {"type": "url", "url": "http://b.example"}, {"type": "url", "url": "https://www.a.example/x/?utm_medium=1"},
                {"type": "oai-weather", "url": "https://other.example"}]}},
            {"type": "message", "content": [{"type": "output_text", "text": text, "annotations": [
                {"type": "url_citation", "title": "官方說明", "url": "https://a.example/x"},
                {"type": "file_citation", "url": "https://file.example"}]}]},
            {"type": "message", "content": [{"type": "output_text", "text": "第二點"}]},
            {"type": "web_search_call", "id": "ignored", "status": "failed",
             "action": {"sources": [{"type": "url", "url": "https://failed.example"}]}}]})
        self.assertEqual(["web_search_tool_result", "text"], [b["type"] for b in blocks])
        self.assertEqual("s", blocks[0]["tool_use_id"])
        self.assertEqual([("官方說明", "https://a.example/x"), ("", "http://b.example")],
                         [(hit["title"], hit["url"]) for hit in blocks[0]["content"]])
        self.assertEqual(text + "\n第二點", from_claude_message({"content": blocks}).text)

    def test_message_text_and_annotations_alone_are_not_proof_of_a_search(self):
        from llm.retrievers.web.tools import openai_web_blocks

        message = {"type": "message", "content": [{"type": "output_text", "text": "沒查過的答案", "annotations": [
            {"type": "url_citation", "url": "https://a.example"}]}]}
        for call in ({}, {"type": "web_search_call", "status": "in_progress"},
                     {"type": "function_call", "status": "completed"}):
            with self.subTest(call=call):
                self.assertEqual([], openai_web_blocks({"output": [call, message]}))

    def test_bad_shapes_and_invalid_links_cannot_supply_sources(self):
        from llm.retrievers.web.tools import openai_web_blocks

        for malformed in (None, "output", {"output": "text"}, {"output": [None, 1]}, {"output": {"type": "message"}}):
            self.assertEqual([], openai_web_blocks(malformed))
        bad_links = ["javascript:alert(1)", "ftp://a.example", "https://", "http://127.0.0.1/", "https://a.example/>",
                     "https://a.example/\n@someone", "https://user:pass@a.example", 2, {"url": "https://a.example"}]
        output = [{"type": "web_search_call", "status": "completed", "action": {"sources": "https://a.example"}},
                  {"type": "web_search_call", "status": "completed", "action": []},
                  {"type": "message", "content": ["answer", None, {"type": "output_text", "text": 42, "annotations": [
                      {"type": "url_citation", "url": u} for u in bad_links]}]}]
        self.assertEqual([], openai_web_blocks({"output": output}))
        output.append({"type": "web_search_call", "status": "completed", "action": {
            "sources": [None, {"type": "url", "url": "https://ok.example"}]}})
        result, text = openai_web_blocks({"output": output})
        self.assertEqual(["https://ok.example"], [hit["url"] for hit in result["content"]])
        self.assertEqual("", text["text"])


class ClaudeWebOutcomeTests(unittest.TestCase):
    """Claude 網搜的回應換成搜尋結果、在 search-mcp 與 bot 之間來回傳。"""

    def test_results_come_from_the_search_result_blocks(self):
        from llm.retrievers.web.tools import claude_web_outcome

        blocks = [
            {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}},
            # 先寫程式篩過結果的那版網搜：區塊帶 caller，網頁照樣是搜尋結果區塊
            {"type": "web_search_tool_result", "tool_use_id": "s1", "caller": {"type": "code_execution_20260120"},
             "content": [{"type": "web_search_result", "title": "標題", "url": "https://n.example/1", "page_age": "2026-11-25",
                          "encrypted_content": "x"},
                         {"type": "web_search_result", "title": "重複", "url": "https://n.example/1"},
                         {"type": "web_search_result", "title": "換個寫法", "url": "https://www.n.example/1/?utm_source=x"},
                         {"type": "something_new", "url": "https://not.example"}]},
            {"type": "web_search_tool_result", "tool_use_id": "s2",
             "content": {"type": "web_search_tool_result_error", "error_code": "max_uses_exceeded"}},
            {"type": "text", "text": "- 重點一"},
        ]
        outcome = claude_web_outcome(blocks, " - 重點一 ")
        self.assertEqual([(r.title, r.url, r.published_date, r.engine) for r in outcome.results],
                         [("標題", "https://n.example/1", "2026-11-25", "claude")])
        self.assertEqual(outcome.answers, ["- 重點一"])
        self.assertEqual(outcome.meta["source"], "claude", "回答要附來源：with_fallback 照這個記")
        self.assertEqual(claude_web_outcome(None, "").answers, [])

    def test_the_payload_round_trip(self):
        from llm.retrievers.web.tools import outcome_from_payload, outcome_payload

        original = WebRetrievalOutcome(results=hits("2026-11-01"), answers=["答"], meta={"source": "claude", "error": None})
        back = outcome_from_payload(json.loads(json.dumps(outcome_payload(original), ensure_ascii=False)))
        self.assertEqual((back.results, back.answers, back.meta), (original.results, original.answers, original.meta))
        self.assertEqual({"outcome": None}, outcome_payload(None))
        for broken in (None, {"outcome": None}, {"results": []}, "x", {"meta": "x"}):
            self.assertIsNone(outcome_from_payload(broken))

    def test_the_bots_mark_round_trip_and_what_is_refused(self):
        from llm.retrievers.web.tools import read_web_call, web_call

        route = {"categories": "news", "time_range": "day", "language": None, "engines": None}
        sent = json.loads(json.dumps(web_call("颱風", "news", route, key="k", at=1797000000, ticket="t-1",
                                              reset_blocked=True)))
        self.assertEqual(read_web_call(sent), {"route": route, "ticket": "t-1", "fallback": True, "reset_blocked": True,
                                               "browser": True, "at": 1797000000}, "讀出來的不含憑證")
        self.assertFalse(read_web_call(web_call("q", "general", route, key="k", at=1, browser=False))["browser"])
        self.assertFalse(read_web_call({"route": route, "at": 1})["browser"], "沒寫要走瀏覽器備援就是不走")
        self.assertFalse(read_web_call(web_call("q", "general", route, key="k", at=1))["fallback"], "沒有號碼牌就不備援")
        self.assertFalse(read_web_call(web_call("q", "general", route, key="k", at=1, ticket="t-1",
                                                fallback=False))["fallback"])
        for broken in ("t-1", None, {}, {"route": "news", "at": 1}, {"route": {"categories": 1}, "at": 1},
                       {"route": route, "ticket": 5, "at": 1},
                       {"route": route}, {"route": route, "at": "1797000000"}, {"route": route, "at": 1.5},
                       {"route": route, "at": True}):
            self.assertIsNone(read_web_call(broken), broken)       # 後四個：沒帶送出的時刻、時刻不是整數

    def test_the_proof_on_the_mark_is_tied_to_the_key_and_to_the_request(self):
        from llm.retrievers.web.tools import call_proof, read_web_call, web_call

        route = {"categories": "news", "time_range": "day", "language": None, "engines": None}
        key = "fake-relay-key"
        mark = web_call("颱風", "news", route, key=key, at=1797000000, ticket="t-1")
        self.assertNotIn(key, json.dumps(mark), "送出去的是憑證，金鑰本身不在標記裡")
        received = json.loads(json.dumps(mark, ensure_ascii=False))       # 經過一趟 JSON，search-mcp 那邊照樣算得出來
        self.assertEqual(mark["proof"], call_proof(key, "颱風", "news", read_web_call(received)))
        same = read_web_call(mark)
        others = {
            "金鑰不同": call_proof("another-key", "颱風", "news", same),
            "查詢字不同": call_proof(key, "地震", "news", same),
            "題目類型不同": call_proof(key, "颱風", "general", same),
            "路由不同": call_proof(key, "颱風", "news", dict(same, route=dict(route, engines="yahoo"))),
            "號碼牌不同": call_proof(key, "颱風", "news", dict(same, ticket="t-2")),
            "要不要備援不同": call_proof(key, "颱風", "news", dict(same, fallback=False)),
            "多了清暫避表": call_proof(key, "颱風", "news", dict(same, reset_blocked=True)),
            "不走瀏覽器備援": call_proof(key, "颱風", "news", dict(same, browser=False)),
            "送出的時刻不同": call_proof(key, "颱風", "news", dict(same, at=1797000001)),
        }
        for label, other in others.items():
            self.assertNotEqual(mark["proof"], other, label)

    def test_the_reply_to_the_bot_carries_the_whole_outcome_the_record_and_the_blocked_engines(self):
        from llm.retrievers.web.tools import outcome_from_payload, search_reply

        original = WebRetrievalOutcome(results=hits("2026-11-01"), answers=[], meta={"error": None})
        reply = json.loads(json.dumps(search_reply(original, record={"fallback_used": False},
                                                   blocked={"duckduckgo": 600.0}, cleared=["yahoo"])))
        self.assertEqual(outcome_from_payload(reply).results, original.results, "摘要與日期都在，不是給模型的那份")
        self.assertEqual((reply["record"], reply["blocked_engines"], reply["cleared_engines"]),
                         ({"fallback_used": False}, {"duckduckgo": 600.0}, ["yahoo"]))
        self.assertNotIn("cleared_engines", search_reply(original, record={}, blocked={}), "沒清暫避表就不帶")
        layer = {"mode": "on", "used": 3, "limit": 60, "problem": "", "engines": {"bing": {"disabled_for": 120.0}}}
        self.assertEqual(json.loads(json.dumps(search_reply(original, record={}, blocked={}, browser=layer)))["browser"],
                         layer, "瀏覽器備援那一層的現況跟著每次查詢回去")
        self.assertNotIn("browser", search_reply(original, record={}, blocked={}))


if __name__ == "__main__":
    unittest.main()
