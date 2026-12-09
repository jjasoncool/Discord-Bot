"""網路搜尋做成給模型的工具（`llm/retrievers/web/tools.py` 的 `WebSearchTools`）：/askai 的 `askai_web_search_mode=tool`。

守的底線：
  - 宣告一個 web_search 工具，query 必填、kind（題目類型）選填；使用規則讀 `askai_web_rules.txt`（正式環境的預設路徑讀得到，
    只在有這個工具時才給模型）
  - 說明與規則不把《鳴潮》寫死排除：情報工具不在時（開關關著、search-mcp 連不上）只剩這個工具，遊戲問題也要能查
  - 規則要模型的 query 只放最關鍵的 2～3 個詞、不寫整句（詞越多引擎越常查不到）
  - 題目類型由模型選，不用關鍵字分類（關鍵字過濾分不準）：一般搜尋不限時間；新聞也不限時間（結果照日期新到舊排，排法在 search）；
    天氣、匯率指定專用引擎（天氣用英文語系）；查詢字沒有中文時用英文語系；沒給 kind 就是一般；不認得的 kind 回錯誤
  - 天氣、匯率的查詢字先整理成引擎認得的樣子（天氣只留英文地名、匯率整理成「1000 USD to TWD」）
  - 天氣、匯率的引擎有跑卻沒答案時回寫法提示（note）；引擎這次沒回應時照實回錯誤，不叫模型改寫
  - 查詢字只去掉「幫我查」這類贅字，不套用關鍵字模式的新聞剝字（會切壞專有名詞、把中文查詢誤判成英文）
  - 結果只給回答用得到的欄位（標題、網址、摘要、日期取到日）；經過記在 `calls`（查了什麼、走哪條路由、幾筆、補查）
  - 直接答案（匯率、天氣、維基摘要）排在網頁結果前面；只有直接答案時就算 SearXNG 回報錯誤也照給
  - 任何失敗（參數錯、空查詢、不認得的工具、SearXNG 出錯、意外例外）都回 `{"error": ...}`，不往外丟；意外例外的
    WARNING 只記種類，例外本身（可能帶查詢字或網址）只記在 DEBUG
  - 給了備援（Claude 網搜）：SearXNG 壞了（查不到不算）才改用備援、用同一個查詢字，結果照網搜的格式給；備援回 None
    照原本的錯誤；備援回錯誤（今天的次數用完）把那句交給模型；經過記在 calls。Claude 給的網頁與回答附的來源
    同一頁只留一筆（換個寫法的網址也算，和 SearXNG 那路一樣用 `url_key`）
  - 給了查詢字檢查（/askai 的 screen）：送出去的查詢字（整理過的那個）檢查出原因時記進 calls 的 name_check；
    設定 record 照查，block 回錯誤、不查；沒給檢查（插話自己在外層檢查）就不檢查；記下的那行 log 只有原因，
    查詢字只記在 DEBUG（search-mcp 替 Hermes 查的字也從這裡過）

執行：
    cd src && python -m unittest test.test_web_tools -v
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

    def test_sources_come_only_from_searches_the_claude_fallback_served(self):
        records = [{"fallback_source": "claude", "fallback_urls": ["u1", "u2"]},
                   {"fallback_used": False, "result_urls": ["searxng"]},
                   {"fallback_source": "other", "fallback_urls": ["別家的來源"]},
                   {"fallback_source": "claude", "fallback_urls": ["u2", "u3", "u4", "u5", "u6"]},
                   "不是紀錄"]
        self.assertEqual(["u1", "u2", "u3", "u4", "u5"], fallback_sources(records), "照順序去重、最多 5 個")
        spelled = [{"fallback_source": "claude", "fallback_urls": ["https://www.a.example/x/", "https://b.example/y"]},
                   {"fallback_source": "claude", "fallback_urls": ["https://a.example/x?utm_source=z"]}]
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

    def test_only_a_search_claude_served_is_recorded_as_needing_sources(self):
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
        self.assertEqual(params["properties"]["kind"]["enum"], ["general", "news", "weather", "currency"])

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
        runner = self.tools()

        self.run_tool(runner, '{"query": "nasdaq tech stocks", "kind": "news"}')
        self.run_tool(runner, '{"query": "iPhone 17 新聞", "kind": "news"}')

        english, chinese = self.searches
        self.assertEqual(self.route(english), ("news", None, "en", None))          # 沒有中文：英文語系；不限時間
        self.assertEqual(chinese["query"], "iPhone 17 新聞")                       # 不剝字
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
                                               "published_date": "2026-10-09"})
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


class ClaudeWebOutcomeTests(unittest.TestCase):
    """Claude 網搜的回應換成搜尋結果、在 search-mcp 與 bot 之間來回傳。"""

    def test_results_come_from_the_search_result_blocks(self):
        from llm.retrievers.web.tools import claude_web_outcome

        blocks = [
            {"type": "server_tool_use", "id": "s1", "name": "web_search", "input": {"query": "q"}},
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


if __name__ == "__main__":
    unittest.main()
