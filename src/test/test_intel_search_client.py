"""bot 端的情報搜尋客戶端（`llm/retrievers/intel/client.py`）：/askai 透過 MCP 用 search-mcp 的 search／fetch。

守的底線：
  - search 的原句一律換成使用者問的那句（模型漏帶就補、自己寫了也蓋掉）：重新排序要讀問句才準
  - 全文有長度上限，search-mcp 每頁不超過它：被截掉的一定能翻頁讀到
  - 工具出錯、連線中途斷掉（服務重啟）都回 `{"error": ...}` 給模型，不能變成取消整個 /askai
  - 服務連不上或開關關著就不給情報工具、照沒有情報的方式回答；網路搜尋這類其他工具照樣給
  - 讀圖工具只跟著情報工具給：沒有情報就沒有文章 id 可讀，給了只會讓模型白叫一輪
  - bot 的網路搜尋請 search-mcp 查（`remote_search_web`）：金鑰沒設不送出；連不上、逾時、回錯、另一版的格式都是
    「沒查成」，search-mcp 回了但 SearXNG 壞了也是（`search_failure`），不能變成查過了、沒有結果；取消不重送
  - 瀏覽器備援的引擎停用（被要求驗證、拆不出結果）要讓群主知道，同一次停用只講一次；恢復了把警報解除

同檔另有工具清單格式、翻頁提示、/askai 接線（只有第一則 @ 發問者）、讀圖元件組裝幾組。
直接連同一個行程裡的 MCP server（`llm.mcp_server.server`），索引是假資料，不碰網路。
"""

import asyncio
import contextlib
import json
import os
import re
import sys
import time
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm import mcp_server  # noqa: E402
from llm.retrievers.intel import FETCH_TOOL, prepare_intel_session, run_with_intel  # noqa: E402
from llm.retrievers.intel import client as intel_client  # noqa: E402
from llm.client.gpu_gate import Priority, current_priority, gpu_priority  # noqa: E402
from llm.retrievers.intel.client import _SEARCH_FIELDS  # noqa: E402
from services.search.text import normalize  # noqa: E402
from llm.retrievers.web import WebResult, WebRetrievalOutcome, WebSearchTools  # noqa: E402
from llm.retrievers.web.tools import web_call  # noqa: E402
from sys_settings.llm_settings import AskAIIntelSettings, AskAIWebSettings  # noqa: E402
from sys_settings.notify_settings import NotifyServerSettings  # noqa: E402
from sys_settings.search_settings import (  # noqa: E402
    INTERNET_SEARCH_TOOL, SEARCH_PRIORITY_META, SEARCH_SETTINGS, WEB_CALL_META, BrowserSearchSettings,
)
from utils import owner_alerts  # noqa: E402
from test.test_search_index import SearchIndexTestBase  # noqa: E402
from test.test_search_rerank import StubReranker  # noqa: E402


class _IntelServerBase(SearchIndexTestBase, unittest.IsolatedAsyncioTestCase):
    """同一個行程裡的 MCP server，索引換成假資料。"""

    def setUp(self):
        super().setUp()
        self.db.article(4930, "巡迴演唱會台北站", "<p>演出場館在桃園會展中心</p>")
        # 夠長：讀全文會被截斷、要翻頁
        self.db.ptt("M.1.A.001", "[鳴潮] 演唱會心得", "第一次來桃園會展中心看表演。" + "心得很長。" * 600)
        self.reranker = StubReranker()
        index = self.make_index(reranker=self.reranker)
        self._original_provider = mcp_server.index_provider
        mcp_server.index_provider = lambda: index

    def tearDown(self):
        mcp_server.index_provider = self._original_provider
        super().tearDown()

    async def prepare(self, question="演唱會在哪裡辦？", **settings):
        session = await prepare_intel_session(question=question, settings=AskAIIntelSettings(**settings),
                                              server=mcp_server.server)
        self.assertIsNotNone(session)
        return session


class IntelSessionTests(_IntelServerBase):
    """情報工具本身（`prepare_intel_session`）：清單格式、search 與 fetch 的結果、出錯回給模型、連不上給 None。"""

    async def test_tools_come_from_the_server_in_openai_format(self):
        session = await self.prepare()
        tools = {t["function"]["name"]: t["function"] for t in session.tools}

        self.assertEqual(set(tools), {"search", "fetch"}, "search-mcp 給 Hermes 的網路搜尋與讀網頁不給 /askai 與插話")
        self.assertIn("query", tools["search"]["parameters"]["properties"])
        self.assertIn("question", tools["search"]["parameters"]["properties"])
        self.assertTrue(tools["fetch"]["description"])

    async def test_search_gives_compact_results_and_fills_in_the_question(self):
        session = await self.prepare()
        out = json.loads(await session.execute("search", '{"query": "桃園會展中心"}'))

        ids = [hit["id"] for hit in out["results"]]
        self.assertIn("article:4930", ids)
        self.assertTrue(all(set(hit) <= set(_SEARCH_FIELDS) for hit in out["results"]))
        # 模型沒帶原句，補上（搜尋端另外接查詢字，見 test_search_rerank）
        self.assertEqual(len(self.reranker.queries), 1)
        self.assertTrue(self.reranker.queries[0].startswith(normalize("演唱會在哪裡辦？")))
        self.assertEqual(session.calls[0]["tool"], "search")
        self.assertEqual(session.calls[0]["result_ids"], ids)
        self.assertEqual(session.calls[0]["query"], "桃園會展中心", "紀錄留模型寫的查詢字（夜間候選看它查了什麼）")

    async def test_only_lower_priorities_cross_mcp_for_both_embedding_and_reranking(self):
        """連真的 MCP，但送出前重設本機順位，避免同一行程共用環境而誤判標記有帶到。"""
        seen = []
        session = await self.prepare()
        tool = next(t["function"] for t in session.tools if t["function"]["name"] == "search")
        self.assertFalse({"ctx", "priority", "_meta"} & tool["parameters"]["properties"].keys())
        index = mcp_server.index_provider()
        index.vector_enabled = lambda: True
        index.vector_store = SimpleNamespace(search=lambda *a, **kw: seen.append(("問句", current_priority())) or [])
        rerank = self.reranker.rerank

        def rank(*args, **kwargs):
            seen.append(("重排", current_priority()))
            return rerank(*args, **kwargs)

        call = intel_client._call_tool

        async def relay(*args, **kwargs):
            with gpu_priority(Priority.INTERACTIVE):
                return await call(*args, **kwargs)

        query = {"query": "桃園會展中心"}
        with mock.patch.object(self.reranker, "rerank", rank), mock.patch.object(intel_client, "_call_tool", relay):
            for priority in Priority:
                with self.subTest(priority=priority), gpu_priority(priority):
                    seen.clear()
                    self.assertIn("results", json.loads(await session.execute("search", query)))
                    expected = max(priority, Priority.DIRECT)
                    self.assertEqual(seen, [("問句", expected), ("重排", expected)])
                    self.assertEqual(current_priority(), priority)
            # 任意客戶端也能填 _meta，不能藉此搶到比直接提問更高的順位。
            for mark in (None, "INTERACTIVE", {"priority": "INTERACTIVE"}):
                seen.clear()
                async with intel_client._connect(mcp_server.server, session.settings) as client:
                    await client.call_tool("search", query, meta={SEARCH_PRIORITY_META: mark})
                self.assertEqual(seen, [("問句", Priority.DIRECT), ("重排", Priority.DIRECT)])

    async def test_the_askers_question_replaces_the_models_and_the_limit_is_capped(self):
        """模型會連原句一起改寫（不認得的新角色名換成別的角色）：重新排序讀的原句一律是使用者真正問的那句。"""
        session = await self.prepare(search_limit=1)
        out = json.loads(await session.execute(
            "search", {"query": "桃園會展中心", "question": "場館在哪", "limit": 20}))

        self.assertEqual(len(out["results"]), 1)
        self.assertEqual(len(self.reranker.queries), 1)
        self.assertTrue(self.reranker.queries[0].startswith(normalize("演唱會在哪裡辦？")))
        self.assertNotIn("場館在哪", self.reranker.queries[0])

    async def test_fetch_text_is_capped(self):
        session = await self.prepare(fetch_max_chars=100)
        out = json.loads(await session.execute("fetch", '{"id": "ptt:M.1.A.001"}'))

        self.assertTrue(out["text"].startswith("第一次來桃園會展中心看表演"))
        self.assertLess(len(out["text"]), 140)   # 100 字加上後段沒附上的那句說明
        self.assertIn("沒有附上", out["text"])
        self.assertEqual(out["source_label"], "PTT")
        self.assertFalse(out["official"])

    async def test_failures_come_back_to_the_model(self):
        session = await self.prepare()
        for name, args, reason in (("telegram", "{}", "沒有名為 telegram 的工具"),
                                   ("search", "{壞掉", "不是合法 JSON"),
                                   ("search", '{"query": "演唱會", "since": "上個月"}', "YYYY-MM-DD"),
                                   ("fetch", '{"id": "ptt:M.9.A.999"}', "沒有這份文件")):
            with self.subTest(name=name, args=args):
                out = json.loads(await session.execute(name, args))
                self.assertIn(reason, out["error"])

        self.assertEqual(len(session.calls), 4)
        self.assertTrue(all("error" in call for call in session.calls))

    async def test_timeouts_also_come_back_as_errors(self):
        session = await self.prepare()
        with mock.patch.object(intel_client.Client, "call_tool", side_effect=TimeoutError("讀取逾時")), \
                self.assertLogs("llm.retrievers.intel.client", level="WARNING"):
            out = json.loads(await session.execute("search", '{"query": "演唱會"}'))

        self.assertIn("查不到", out["error"])
        self.assertIn("error", session.calls[0])

    async def test_connection_dropped_mid_search_is_an_error_not_a_cancellation(self):
        """服務在列完工具、查到一半時重啟：HTTP 連線錯誤發生在 MCP 套件的背景 task 裡。長連線的話它會變成
        「取消」整個 /askai（實測過）；每次呼叫各開短連線，就只是一般的錯誤回給模型。"""
        import httpx2
        from mcp.client.streamable_http import streamable_http_client

        app = mcp_server.server.streamable_http_app(**{k: v for k, v in mcp_server.http_options().items()
                                                         if k != "host"})

        class DropToolCalls(httpx2.AsyncBaseTransport):
            def __init__(self, inner):
                self.inner = inner

            async def handle_async_request(self, request):
                if b"tools/call" in request.content:
                    raise httpx2.ConnectError("服務重啟中", request=request)
                return await self.inner.handle_async_request(request)

        # 請求經 ASGITransport 直接交給同一個行程裡的 app，下面的網址只是佔位
        def connect(target, settings):
            http = httpx2.AsyncClient(transport=DropToolCalls(httpx2.ASGITransport(app=app)))
            return intel_client.Client(streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http))

        async with app.router.lifespan_context(app):
            with mock.patch.object(intel_client, "_connect", connect):
                session = await prepare_intel_session(question="q", server=mcp_server.server)
                with self.assertLogs("llm.retrievers.intel.client", level="WARNING"):
                    out = json.loads(await session.execute("search", '{"query": "演唱會"}'))

        self.assertIn("查不到", out["error"])
        self.assertFalse(asyncio.current_task().cancelling())

    async def test_unreachable_service_gives_none(self):
        with self.assertLogs("llm.retrievers.intel.client", level="WARNING"):
            # 9 號埠沒有服務，一連就被拒：當成 search-mcp 停掉
            session = await prepare_intel_session(question="x",
                                                  settings=AskAIIntelSettings(mcp_url="http://127.0.0.1:9/mcp"))
        self.assertIsNone(session)

    async def test_usage_rules_come_with_the_tools(self):
        session = await self.prepare()
        self.assertIn("遊戲情報查詢規則", session.instructions)

    def test_server_pages_fit_in_what_the_model_is_given(self):
        # 每頁不能比給模型的上限長：否則 bot 截掉的每頁後段，翻頁也讀不到
        self.assertLessEqual(SEARCH_SETTINGS.fetch_page_chars, AskAIIntelSettings().fetch_max_chars)


class IntelRulesTests(unittest.TestCase):
    def test_the_rules_with_and_without_the_full_text_extra(self):
        from llm.retrievers.intel.client import intel_rules

        with mock.patch("llm.retrievers.intel.client.hot_files.read_text", return_value="規則\n"):
            self.assertEqual("規則\n", intel_rules(AskAIIntelSettings()))
            self.assertEqual("規則\n\n讀全文附上圖上的字", intel_rules(AskAIIntelSettings(), " 讀全文附上圖上的字 "))
        with mock.patch("llm.retrievers.intel.client.hot_files.read_text", return_value=""):
            self.assertEqual("讀全文附上圖上的字", intel_rules(AskAIIntelSettings(), "讀全文附上圖上的字"))


class AfterFetchTests(_IntelServerBase):
    """讀全文回來後交給呼叫端加工（/askai 附上圖上的字）：加工的規則、加上的欄位與翻頁提示的順序。"""

    async def test_fetched_article_goes_through_after_fetch_and_search_does_not(self):
        seen = []

        async def after(doc):
            seen.append(doc["id"])
            return {**doc, "image_text": "圖上的字"}

        session = await prepare_intel_session(question="q", settings=AskAIIntelSettings(), server=mcp_server.server,
                                              after_fetch=after)
        out = json.loads(await session.execute("fetch", '{"id": "article:4930"}'))
        self.assertEqual(out["image_text"], "圖上的字")
        self.assertIn("演出場館", out["text"])
        await session.execute("search", '{"query": "桃園會展中心"}')
        self.assertEqual(seen, ["article:4930"])

    async def test_run_with_intel_passes_after_fetch_on(self):
        async def after(doc):
            return {**doc, "image_note": "有圖"}

        async def generate(session):
            return json.loads(await session.execute("fetch", '{"id": "article:4930"}'))

        out = await run_with_intel(generate, question="q", enabled=True, meta={}, server=mcp_server.server, after_fetch=after)
        self.assertEqual(out["image_note"], "有圖")


    async def test_rules_for_the_extra_full_text_content_follow_the_intel_rules(self):
        """讀全文另外加工時（附上圖上的字），模型要先知道讀全文拿得到這些，才會去讀。"""
        async def after(doc):
            return doc

        async def generate(session):
            return session.instructions

        text = await run_with_intel(generate, question="q", enabled=True, meta={}, server=mcp_server.server,
                                    after_fetch=after, after_fetch_rules="【讀全文】\n會附上圖上的字")
        self.assertIn("遊戲情報查詢規則", text)
        self.assertGreater(text.index("【讀全文】"), text.index("遊戲情報查詢規則"))

        alone = await prepare_intel_session(question="q", server=mcp_server.server, after_fetch_rules="【讀全文】")
        self.assertNotIn("【讀全文】", alone.instructions)      # 沒有加工就不講

    async def test_the_page_note_stays_ahead_of_the_text_and_the_picture_text(self):
        """模型照順序讀，翻頁提示排在長內文後面容易被略過。"""
        index = self.make_index(fetch_page_chars=1000)   # 那篇心得三千多字，切成 4 頁
        mcp_server.index_provider = lambda: index

        async def attach(doc):
            # 跟讀圖的 attach 一樣，在拿到的那份後面加欄位
            doc["image_text"] = "圖上的字"
            doc["image_note"] = "還有圖沒讀"
            return doc

        session = await prepare_intel_session(question="q", settings=AskAIIntelSettings(), server=mcp_server.server,
                                              after_fetch=attach)
        out = json.loads(await session.execute("fetch", '{"id": "ptt:M.1.A.001"}'))
        keys = list(out)
        self.assertIn("後面還有 3 頁內文", out["page_note"])
        self.assertLess(keys.index("page_note"), keys.index("text"))
        self.assertLess(keys.index("page_note"), keys.index("image_text"))
        self.assertLess(keys.index("page_note"), keys.index("image_note"))

        last = json.loads(await session.execute("fetch", {"id": "ptt:M.1.A.001", "page": out["total_pages"]}))
        self.assertNotIn("page_note", last)

    async def test_the_full_text_tool_name_matches_the_server(self):
        session = await prepare_intel_session(question="q", server=mcp_server.server)
        self.assertIn(FETCH_TOOL, {tool["function"]["name"] for tool in session.tools})


class RunWithIntelTests(_IntelServerBase):
    async def test_enabled_hands_the_tools_to_the_answer_and_records_the_calls(self):
        meta = {"mode": "on"}

        async def generate(session):
            self.assertIsNotNone(session)
            await session.execute("search", '{"query": "桃園會展中心"}')
            return "回答"

        result = await run_with_intel(generate, question="演唱會在哪？", enabled=True, meta=meta,
                                      server=mcp_server.server)

        self.assertEqual(result, "回答")
        self.assertIs(meta["connected"], True)
        self.assertEqual([c["tool"] for c in meta["calls"]], ["search"])

    async def test_disabled_does_not_connect(self):
        meta = {"mode": "off"}
        seen = []

        async def generate(session):
            seen.append(session)
            return "回答"

        with mock.patch("llm.retrievers.intel.client.prepare_intel_session") as opener:
            self.assertEqual(await run_with_intel(generate, question="q", enabled=False, meta=meta), "回答")
        opener.assert_not_called()
        self.assertEqual(seen, [None])
        self.assertEqual(meta, {"mode": "off"})

    async def test_unreachable_service_answers_without_tools(self):
        meta = {"mode": "on"}
        seen = []

        async def generate(session):
            seen.append(session)
            return "回答"

        with self.assertLogs("llm.retrievers.intel.client", level="WARNING"):
            await run_with_intel(generate, question="q", enabled=True, meta=meta,
                                 settings=AskAIIntelSettings(mcp_url="http://127.0.0.1:9/mcp"))
        self.assertEqual(seen, [None])
        self.assertIs(meta["connected"], False)


class FakeWebTools:
    """替身：跟情報一起交給模型的另一組工具（網路搜尋這類）。"""

    instructions = "【網路搜尋規則】"
    tools = [{"type": "function", "function": {"name": "web_search", "description": "搜網路", "parameters": {}}}]

    async def execute(self, name, arguments):
        return '{"results": []}'


class RunWithOtherToolsTests(_IntelServerBase):
    async def test_other_tools_join_the_intel_tools(self):
        seen = []

        async def generate(runner):
            seen.append(runner)
            return "回答"

        await run_with_intel(generate, question="q", enabled=True, meta={"mode": "on"}, server=mcp_server.server,
                             also=[FakeWebTools()])

        (runner,) = seen
        self.assertEqual([t["function"]["name"] for t in runner.tools], ["search", "fetch", "web_search"])
        self.assertIn("【網路搜尋規則】", runner.instructions)
        self.assertIn("search", runner.instructions.split("【網路搜尋規則】")[0])   # 情報規則在前

    async def test_other_tools_still_come_when_intel_is_off_or_unreachable(self):
        web = FakeWebTools()
        for label, kwargs in (("關著", {"enabled": False}),
                              ("連不上", {"enabled": True,
                                        "settings": AskAIIntelSettings(mcp_url="http://127.0.0.1:9/mcp")})):
            with self.subTest(label):
                seen = []

                async def generate(runner):
                    seen.append(runner)
                    return "回答"

                with self.assertLogs("llm.retrievers.intel.client", level="WARNING") if label == "連不上" \
                        else contextlib.nullcontext():
                    await run_with_intel(generate, question="q", meta={"mode": "on"}, also=[web], **kwargs)
                self.assertEqual(seen, [web])


class WithIntelToolsTests(_IntelServerBase):
    """只跟著情報給的工具（讀圖）：情報關著或連不上就不給，輪數也不多給。"""

    async def test_tools_that_need_intel_only_come_with_it(self):
        reader_tool = FakeWebTools()
        reader_tool.tools = [{"type": "function", "function": {"name": "read_images", "description": "讀圖", "parameters": {}}}]
        seen = []

        async def generate(runner):
            seen.append(runner)
            return "回答"

        await run_with_intel(generate, question="q", enabled=True, meta={"mode": "on"}, server=mcp_server.server,
                             with_intel=[reader_tool])
        self.assertEqual([t["function"]["name"] for t in seen[0].tools], ["search", "fetch", "read_images"])
        for label, kwargs in (("關著", {"enabled": False}),
                              ("連不上", {"enabled": True,
                                        "settings": AskAIIntelSettings(mcp_url="http://127.0.0.1:9/mcp")})):
            with self.subTest(label):
                seen.clear()
                with self.assertLogs("llm.retrievers.intel.client", level="WARNING") if label == "連不上" \
                        else contextlib.nullcontext():
                    await run_with_intel(generate, question="q", meta={"mode": "on"}, with_intel=[reader_tool], **kwargs)
                self.assertEqual(seen, [None])

    def test_extra_rounds_only_when_the_image_tool_is_offered(self):
        from commands.llm_commands import _offers
        image_tool = SimpleNamespace(instructions="", tools=[{"type": "function", "function": {"name": "read_images"}}])
        web = FakeWebTools()
        self.assertFalse(_offers(None, image_tool))
        self.assertFalse(_offers(web, image_tool))
        self.assertFalse(_offers(web, None))
        both = intel_client.combine_runners(web, image_tool)
        self.assertTrue(_offers(both, image_tool))


class RemoteWebSearchTests(unittest.IsolatedAsyncioTestCase):
    """bot 的網路搜尋請 search-mcp 查（`remote_search_web`）。MCP 連線是假的：`self.reply` 是 search-mcp 的回覆，
    換成例外就丟出來、給了 `self.gate` 就停在途中；送出去的參數記在 `self.sent`。金鑰是假的。"""

    KEY = "fake-relay-key-7f3a9c"
    NOW = 1797000000
    FOUND = {"results": [{"title": "t", "url": "https://n.example/1", "snippet": "s", "engine": "yahoo",
                          "published_date": None}], "answers": [], "meta": {"error": None},
             "record": {}, "blocked_engines": {}}

    def setUp(self):
        self.sent = []
        self.gate = None
        self.reply = SimpleNamespace(is_error=False, structured_content=dict(self.FOUND), content=[])

        async def call_tool(name, arguments, **kwargs):
            self.sent.append({"name": name, "arguments": arguments, **kwargs})
            if self.gate is not None:
                await self.gate.wait()
            if isinstance(self.reply, Exception):
                raise self.reply
            return self.reply

        @contextlib.asynccontextmanager
        async def connect(target, settings, *, timeout=None):
            yield SimpleNamespace(call_tool=call_tool)

        self.fake_connection = mock.patch.object(intel_client, "_connect", connect)
        self.fake_connection.start()
        self.addCleanup(self.fake_connection.stop)
        self.addCleanup(intel_client._blocked_seen.clear)
        # 給群主的通知收在 `self.alerts`，不真的送；瀏覽器備援的現況與講過哪幾次每則測試重來
        self.alerts = []
        for clear in (self.forget_browser_alerts, intel_client._browser_seen.clear, intel_client._browser_told.clear):
            clear()
            self.addCleanup(clear)
        self.addCleanup(owner_alerts.set_listener, owner_alerts._LISTENER)
        owner_alerts.set_listener(self.alerts.append)
        # 瀏覽器備援的開關（bot 照它決定要不要多等那一層的時限）；個別測試再改
        self.browser_mode = "on"
        switch = mock.patch.object(intel_client.switches, "current",
                                   lambda: SimpleNamespace(web_browser_fallback_mode=self.browser_mode))
        switch.start()
        self.addCleanup(switch.stop)
        # 這組不該在這個行程查 SearXNG：程式改壞走到那裡時讓它出錯，不真的打出去
        for patcher in (mock.patch("llm.retrievers.web.tools.search_web",
                                   side_effect=AssertionError("不該在這個行程查 SearXNG")),
                        mock.patch.object(intel_client, "NotifyServerSettings", self.settings_with(self.KEY)),
                        mock.patch.object(intel_client, "_clock", lambda: self.NOW + 0.7)):
            patcher.start()
            self.addCleanup(patcher.stop)

    @staticmethod
    def settings_with(key):
        return lambda: NotifyServerSettings(search_relay_key=key, bot_url="http://bot:5000")

    @staticmethod
    def forget_browser_alerts():
        for name in ("bing", "duckduckgo"):
            owner_alerts.resolve(intel_client.WEB_ALERT_KIND, f"browser_{name}")

    async def test_document_read_uses_the_shared_page_tool_and_rejects_internal_urls(self):
        read = intel_client.remote_read_webpage
        self.assertIsNone(await read("http://127.0.0.1/private"))
        self.assertEqual([], self.sent)
        url = "https://source.example/observations"
        self.reply.structured_content = {"url": url, "text": "|日期|均溫|"}
        self.assertEqual(self.reply.structured_content, await read(url))
        self.assertEqual(("read_webpage", {"url": url}), (self.sent[0]["name"], self.sent[0]["arguments"]))
        self.reply.is_error = True
        self.assertIsNone(await read(url))
        self.reply = TimeoutError("private")
        with self.assertLogs(intel_client.logger, level="WARNING") as log:
            self.assertIsNone(await read(url))
        self.assertNotIn("private", str(log.output))

    async def test_the_route_goes_in_the_mark_and_the_wait_follows_the_caller(self):
        settings = AskAIWebSettings(timeout_seconds=5, retry_delay_seconds=6)
        outcome = await intel_client.remote_search_web("颱風", settings=settings, categories="news", time_range="day")
        self.assertEqual([hit.url for hit in outcome.results], ["https://n.example/1"])
        sent = self.sent[0]
        self.assertEqual((sent["name"], sent["arguments"]), (INTERNET_SEARCH_TOOL, {"query": "颱風", "kind": "news"}))
        route = {"categories": "news", "time_range": "day", "language": None, "engines": None}
        self.assertEqual(sent["meta"], {WEB_CALL_META: web_call("颱風", "news", route, key=self.KEY, at=self.NOW)},
                         "沒給號碼牌：標記裡不備援；憑證照送出去的查詢字、題目類型與送出的時刻算")
        self.assertNotIn(self.KEY, repr(sent), "金鑰本身不放進請求")
        plain = 4 * 5 + 6 + intel_client._WEB_SEARCH_SLACK_SECONDS
        browser = BrowserSearchSettings().total_seconds
        self.assertEqual(sent["read_timeout_seconds"], plain + browser,
                         "不帶備援：照 SearXNG 的時限、補查、重查算，不套備援的 150 秒；新聞會走瀏覽器備援，加上它整層的時限")
        await intel_client.remote_search_web("颱風", settings=settings, ticket="t-1")
        self.assertEqual(self.sent[1]["read_timeout_seconds"], intel_client._WEB_FALLBACK_SECONDS + browser,
                         "瀏覽器備援排在 Claude 網搜前面，兩段都要等得到")
        self.assertEqual(self.sent[1]["meta"][WEB_CALL_META]["ticket"], "t-1")

    async def test_the_browser_wish_goes_in_the_mark_and_only_adds_wait_when_it_can_run(self):
        settings = AskAIWebSettings(timeout_seconds=5, retry_delay_seconds=6)
        plain = 4 * 5 + 6 + intel_client._WEB_SEARCH_SLACK_SECONDS
        route = {"categories": None, "time_range": None, "language": None, "engines": None}

        await intel_client.remote_search_web("輪椅角", settings=settings)
        await intel_client.remote_search_web("輪椅角", settings=settings, browser=False)
        await intel_client.remote_search_web("Taipei", settings=settings, engines="openmeteo", kind="weather")

        marks = [sent["meta"][WEB_CALL_META] for sent in self.sent]
        self.assertEqual([mark["browser"] for mark in marks], [True, False, True], "預設要走；只看 SearXNG 的呼叫端說不要")
        self.assertEqual(marks[1], web_call("輪椅角", "general", route, key=self.KEY, at=self.NOW, browser=False),
                         "要不要走簽進憑證")
        self.assertNotEqual(marks[0]["proof"], marks[1]["proof"])
        self.assertEqual([sent["read_timeout_seconds"] for sent in self.sent],
                         [plain + BrowserSearchSettings().total_seconds, plain, plain],
                         "說不要的、路由不走那一層的（天氣的專用引擎）不多等")

        self.sent.clear()
        self.browser_mode = "off"
        await intel_client.remote_search_web("輪椅角", settings=settings)
        await intel_client.remote_search_web("颱風", settings=settings, ticket="t-1")
        self.assertEqual([sent["read_timeout_seconds"] for sent in self.sent],
                         [plain, intel_client._WEB_FALLBACK_SECONDS], "開關關著：等的時間跟沒有這一層的時候一樣")
        self.assertTrue(self.sent[0]["meta"][WEB_CALL_META]["browser"], "標記照帶；走不走由 search-mcp 那邊的開關決定")

    @staticmethod
    def layer(**engines):
        """search-mcp 回報的瀏覽器備援現況；`engines` 是 引擎 →（停用還剩幾秒, 原因, 停用的那一刻）。"""
        return {"mode": "on", "used": 7, "limit": 60, "problem": "",
                "engines": {name: {"label": name.title(), "used": 3, "limit": 25, "disabled_for": left, "reason": reason,
                                   "since": since} for name, (left, reason, since) in engines.items()}}

    async def search_with_layer(self, layer):
        self.reply = SimpleNamespace(is_error=False, structured_content={**self.FOUND, "browser": layer}, content=[])
        return await intel_client.remote_search_web("颱風")

    async def test_a_rested_browser_engine_is_told_to_the_owner_once(self):
        kind = intel_client.WEB_ALERT_KIND
        await self.search_with_layer(self.layer(bing=(21600.0, "blocked", 1797000100.0), duckduckgo=(0, "", 0)))

        self.assertEqual([(a.kind, a.key, a.severity) for a in self.alerts], [(kind, "browser_bing", "warning")])
        self.assertIn("Bing", self.alerts[0].text)
        self.assertIn("驗證", self.alerts[0].text)
        self.assertRegex(self.alerts[0].text, r"停用到 \d\d-\d\d \d\d:\d\d")

        await self.search_with_layer(self.layer(bing=(20000.0, "blocked", 1797000100.0)))
        owner_alerts.resolve(kind, "browser_bing")          # 群主按了重新偵測（查的是 SearXNG，會把這一把解除）
        await self.search_with_layer(self.layer(bing=(19000.0, "blocked", 1797000100.0)))
        self.assertEqual(len(self.alerts), 1, "同一次停用只講一次，之後每次查詢帶回來都不再講")

        await self.search_with_layer(self.layer(bing=(86400.0, "layout", 1797050000.0)))
        self.assertEqual(len(self.alerts), 2, "又停用一次（停用的那一刻不同）：再講")
        self.assertIn("改版", self.alerts[1].text)
        self.assertTrue(owner_alerts.is_active(kind, "browser_bing"))

        await self.search_with_layer(self.layer(bing=(0, "", 0)))
        self.assertFalse(owner_alerts.is_active(kind, "browser_bing"), "恢復了：那一把解除，面板不再標著")
        await self.search_with_layer(self.layer(bing=(21600.0, "blocked", 1797090000.0)))
        self.assertEqual(len(self.alerts), 3)

    async def test_only_the_two_reasons_the_owner_should_know_are_told(self):
        await self.search_with_layer(self.layer(bing=(300.0, "", 1797000100.0), duckduckgo=(300.0, "別的原因", 1.0)))
        layer = self.layer()
        layer["problem"] = "瀏覽器服務連不上（ClientConnectorError）"
        await self.search_with_layer(layer)
        self.assertEqual(self.alerts, [], "整層連不上、沒寫原因的停用只給狀態面板看")

    async def test_the_layers_state_is_kept_for_the_status_panel(self):
        self.assertIsNone(intel_client.last_browser_status(), "這個行程還沒查過")
        started = time.time()
        layer = self.layer(bing=(600.0, "blocked", 1797000100.0), duckduckgo=(0, "", 0))
        layer["problem"] = "瀏覽器服務連不上"
        await self.search_with_layer(layer)

        seen = intel_client.last_browser_status()
        self.assertEqual((seen["mode"], seen["used"], seen["limit"], seen["problem"]), ("on", 7, 60, "瀏覽器服務連不上"))
        self.assertGreaterEqual(seen["at"], started)
        self.assertAlmostEqual(seen["engines"]["bing"]["until"], started + 600, delta=30)
        self.assertEqual((seen["engines"]["bing"]["reason"], seen["engines"]["bing"]["label"]), ("blocked", "Bing"))
        self.assertEqual((seen["engines"]["duckduckgo"]["until"], seen["engines"]["duckduckgo"]["reason"]), (0.0, ""))

        for odd in (None, "on", {"mode": "on"}, {"engines": [1]}):
            await self.search_with_layer(odd)
        self.assertEqual(intel_client.last_browser_status()["used"], 7, "讀不懂的那份不蓋掉上一份，也不出錯")
        await self.search_with_layer({"mode": "off", "engines": {"bing": "x", "duckduckgo": {"disabled_for": "很久"}}})
        seen = intel_client.last_browser_status()
        self.assertEqual((seen["mode"], sorted(seen["engines"]), seen["engines"]["duckduckgo"]["until"]),
                         ("off", ["duckduckgo"], 0.0))

    async def test_without_the_shared_key_nothing_is_sent_and_the_reason_says_so(self):
        with mock.patch.object(intel_client, "NotifyServerSettings", self.settings_with("")), \
                self.assertLogs("llm.retrievers.intel.client", "WARNING"):
            outcome = await intel_client.remote_search_web("颱風")
        self.assertEqual(self.sent, [], "search-mcp 不會認沒有憑證的請求，送了只會被當成別人的")
        self.assertIn(intel_client.NOT_SEARCHED, outcome.meta)
        self.assertIn("NOTIFY_SEARCH_RELAY_KEY", intel_client.search_failure(outcome), "原因講得出是金鑰沒設")

    async def test_a_search_mcp_that_did_not_answer_is_not_a_search_with_no_results(self):
        def answered(content):
            return SimpleNamespace(is_error=False, structured_content=content, content=[])

        refused = SimpleNamespace(is_error=True, structured_content=None, content=[SimpleNamespace(text="標記不對")])
        # 最後兩種是 search-mcp 還沒重啟到同一版：它把請求當成一般搜尋查了，回的是給模型的那種格式
        cases = (("逾時", TimeoutError()), ("連線中途斷掉", ConnectionError("q=颱風")), ("search-mcp 回錯", refused),
                 ("另一版的格式、0 筆", answered({"results": []})),
                 ("另一版的格式、有結果", answered({"results": [{"title": "t", "url": "https://n.example/1", "snippet": "s"}]})))
        for label, reply in cases:
            self.reply = reply
            self.sent.clear()
            with self.subTest(label), self.assertLogs("llm.retrievers.intel.client", "WARNING") as logs:
                outcome = await intel_client.remote_search_web("颱風", ticket="t-1")
                self.assertEqual(1, len(self.sent), "沒查成不自動重送（帶號碼牌的重送會多跑一次備援）")
                self.assertFalse(intel_client.searched(outcome))
                self.assertIn(intel_client.NOT_SEARCHED, outcome.meta)
                self.assertEqual((outcome.results, outcome.answers), ([], []), "那份結果不交給呼叫端")
                self.assertTrue(outcome.meta["error"])
                self.assertNotIn("颱風", "".join(logs.output), "查詢字不進 WARNING")
        self.reply = answered(dict(self.FOUND, results=[]))
        self.assertTrue(intel_client.searched(await intel_client.remote_search_web("颱風")), "查了、0 筆是另一回事")

    def test_whether_a_search_was_done_is_one_judgement(self):
        def outcome(results=(), *, answers=(), error=None, engines="yahoo,duckduckgo", silent=(), **meta):
            hits = [WebResult(title="t", url=f"https://n.example/{n}", snippet="s", engine=engine)
                    for n, engine in enumerate(results)]
            return WebRetrievalOutcome(results=hits, answers=list(answers),
                                       meta={"error": error, "engines": engines,
                                             "unresponsive_engines": [list(item) for item in silent], **meta})

        def topped_up(broken):
            # 補查（`search._search` 換通用引擎再查的那一趟）記在 meta 的樣子
            return {"attempted": True, "result_count": 0, "error": broken if broken == "timeout" else None,
                    "broken": broken}

        blocked, slow = ("duckduckgo", "CAPTCHA"), ("yahoo", "timeout")
        not_done = {
            "search-mcp 那一趟沒走完": (outcome(error="搜尋服務連不上或逾時（ConnectError）", not_searched=True), "連不上"),
            "沒走完、也沒寫原因": (outcome(engines="", not_searched=True), "搜尋服務沒回應"),
            "SearXNG 逾時": (outcome(error="timeout"), "timeout"),
            "SearXNG 回 5xx": (outcome(error="http_502"), "http_502"),
            "要用的引擎全沒回應": (outcome(silent=[blocked, slow]), "引擎全沒回應"),
            "其他引擎全沒回應、只拿到維基的一筆": (outcome(["wikipedia"], engines="yahoo,duckduckgo,wikipedia",
                                                silent=[blocked, slow]), "引擎全沒回應"),
            "主搜與補查都沒查成（補查逾時）": (outcome(silent=[blocked, slow], fallback=topped_up("timeout")), "引擎全沒回應"),
            "主搜與補查都沒查成（補查的引擎全沒回應）": (outcome(silent=[blocked, slow], fallback=topped_up("引擎全沒回應")),
                                         "引擎全沒回應"),
            "主搜沒查成、補查壞了沒沒記下來": (outcome(silent=[blocked, slow],
                                           fallback={"attempted": True, "result_count": 0, "error": None}), "引擎全沒回應"),
        }
        for label, (found, reason) in not_done.items():
            with self.subTest(label):
                self.assertIn(reason, intel_client.search_failure(found))
                self.assertFalse(intel_client.searched(found))
        done = {
            "有結果": outcome(["yahoo"]),
            "一部分引擎沒回應、其他的有結果": outcome(["yahoo"], silent=[blocked]),
            "引擎都回了、0 筆": outcome(),
            "一個引擎回 0 筆、另一個被擋": outcome(silent=[blocked]),
            "只有直接答案": outcome(answers=["1 USD = 32 TWD"], engines="currency"),
            "主搜的引擎全沒回應、補查正常回 0 筆": outcome(silent=[blocked, slow], fallback=topped_up(None)),
        }
        for label, found in done.items():
            with self.subTest(label):
                self.assertIsNone(intel_client.search_failure(found))
                self.assertTrue(intel_client.searched(found))

    async def test_the_model_is_told_the_search_failed_not_that_nothing_was_found(self):
        async def remote(query, kind, route, record):
            return await intel_client.remote_search_web(query, kind=kind, record=record, **route)

        self.reply = ConnectionError()
        tools = WebSearchTools(settings=AskAIWebSettings(), instructions="", search=remote)
        with self.assertLogs("llm.retrievers.intel.client", "WARNING"):
            payload = await tools.execute_payload("web_search", {"query": "颱風 動態"})
        self.assertIn("網路搜尋這次失敗", payload["error"])
        self.assertNotIn("results", payload)
        self.assertIn("error", tools.calls[0])

    async def test_cancelling_stops_the_search_and_it_is_not_sent_again(self):
        self.gate = asyncio.Event()
        task = asyncio.create_task(intel_client.remote_search_web("颱風", ticket="t-1"))
        while not self.sent:
            await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.gate.set()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(1, len(self.sent), "取消就停：不當成沒查成吞掉，也不重送（帶號碼牌的重送會多跑一次備援）")

    async def test_an_unreachable_address_also_comes_back_as_not_searched(self):
        self.fake_connection.stop()        # 這一則走真的連線，連一個沒人聽的 port
        with self.assertLogs("llm.retrievers.intel.client", "WARNING"):
            outcome = await intel_client.remote_search_web("q", server="http://127.0.0.1:9/mcp")
        self.assertFalse(intel_client.searched(outcome))
        self.assertIn(intel_client.NOT_SEARCHED, outcome.meta)


class AskaiWiringTests(unittest.TestCase):
    """/askai 的指令處理要接 Discord 互動，難以整段跑；這裡守住接線的關鍵點。"""

    def setUp(self):
        with open(os.path.join(SRC_DIR, "commands", "llm_commands.py"), encoding="utf-8") as f:
            self.askai = f.read()

    def test_askai_uses_the_switch_and_hands_the_tools_to_the_answer(self):
        self.assertIn("switches.current().askai_intel_search_mode", self.askai)
        self.assertIn('enabled=intel_mode == "on"', self.askai)
        self.assertIn("tool_runner=tool_runner,", self.askai)
        self.assertIn("posted = await send_followup_in_parts(interaction, response_text, mention_users=mention_users, sent=sent)",
                      self.askai)

    def test_web_search_mode_picks_keyword_or_tool_never_both(self):
        """同一題即使命中關鍵字，也只能預查或提供工具。沒有授權時兩條路都不能出網。"""
        from commands import llm_commands as lc

        async def check(mode, granted, triggered):
            current = SimpleNamespace(askai_web_search_mode=mode, askai_intel_search_mode="off",
                                      askai_chat_search_mode="off")
            allowed = frozenset({lc.INTERNET_SEARCH_TOOL}) if granted else frozenset()
            intent = SimpleNamespace(triggered=triggered, cleaned_query="台北天氣")
            with (mock.patch.object(lc.switches, "current", return_value=current),
                  mock.patch.object(lc.tool_access, "allowed_tools", return_value=allowed),
                  mock.patch.object(lc, "_tool_audience", return_value="everyone"),
                  mock.patch.object(lc, "should_search", return_value=intent),
                  mock.patch.object(lc, "_keyword_web_search", new_callable=mock.AsyncMock) as keyword):
                _, _, _, task = lc._start_web_search("台北天氣", allowed=granted)
                if task is not None:
                    await task
                tools = await lc.LLMCommands.askai_tools(
                    mock.Mock(), guild=None, user=SimpleNamespace(id=1), model=None, trace_id="t", hermes=False)
                self.assertEqual(int(granted and mode == "keyword" and triggered), keyword.await_count)
                self.assertEqual(granted and mode == "tool", tools.web is not None)
                if tools.web is not None:
                    self.assertIs(tools.web.settings, lc.WEB_SETTINGS)

        for mode in ("off", "keyword", "tool"):
            for granted, triggered in ((True, True), (True, False), (False, True)):
                with self.subTest(mode=mode, granted=granted, triggered=triggered):
                    asyncio.run(check(mode, granted, triggered))
        self.assertIn("also=[tools for tools in (web_tools, chat_tools) if tools is not None]", self.askai)
        self.assertIn('web_meta["calls"] = tools.web.calls', self.askai)
        # 關鍵字模式：只有直接答案（匯率、天氣）沒有網頁時，也要給模型
        self.assertIn("if outcome.results or outcome.answers:", self.askai)
        self.assertIn("format_web_context_lines(outcome.results, outcome.answers)", self.askai)

    def test_image_reading_is_wired_in_behind_its_switch(self):
        self.assertIn('if switches.current().askai_image_read_mode != "on":', self.askai)
        self.assertRegex(self.askai, re.compile(r'image_session = \(await self\._image_read_session\(trace_id, hermes=hermes\)'
                                                r'\s+if intel_mode == "on" and _READ_IMAGES in allowed else None\)'))
        self.assertIn("after_fetch=image_session.attach if image_session is not None else None", self.askai)
        self.assertIn("max_tool_rounds=INTEL_SETTINGS.max_tool_rounds + (IMAGE_SETTINGS.extra_tool_rounds if offered else 0),",
                      self.askai)
        self.assertIn("with_intel=[image_tools] if image_tools is not None else []", self.askai)
        self.assertIn("offered = _offers(tool_runner, image_tools)", self.askai)
        self.assertIn("separate_rounds=image_rounds,", self.askai)
        self.assertIn('intel_meta["images"] = {"ocr_model": image_session.ocr_model, "calls": image_session.calls}', self.askai)

    def test_long_replies_go_out_in_parts_and_only_the_first_mentions_the_asker(self):
        from commands import llm_commands

        sent = []

        async def send(content, **kwargs):
            sent.append({"content": content, **kwargs})

        user = SimpleNamespace(id=7)
        interaction = SimpleNamespace(user=user, followup=SimpleNamespace(send=send))
        text = "\n".join(f"第{i}行，" + "回答內容" * 30 for i in range(40))
        posted = []
        asyncio.run(llm_commands.send_followup_in_parts(interaction, text, sent=posted))

        self.assertGreater(len(sent), 1)
        self.assertTrue(all(len(m["content"]) <= 2000 for m in sent))
        self.assertEqual(sent[0]["allowed_mentions"].users, [user])
        self.assertTrue(all(m["allowed_mentions"].users is False for m in sent[1:]))
        self.assertEqual([], posted, "送出函式沒回訊息時沒有東西可以交回，也不出錯")

    def test_response_log_records_the_intel_lookup(self):
        from commands import llm_commands

        written = []
        fake_logger = SimpleNamespace(info=written.append)
        interaction = SimpleNamespace(guild=None, channel=None,
                                      user=SimpleNamespace(id=1, name="a", display_name="甲"))
        meta = {"mode": "on", "connected": True, "calls": [{"tool": "search", "elapsed_ms": 12}]}
        with mock.patch.object(llm_commands, "get_or_create_file_logger", return_value=fake_logger):
            llm_commands.append_askai_response_log(
                interaction=interaction, question="q", reply="r", model="m", think=True,
                discord_meta={}, rag_meta={}, intel_meta=meta)

        self.assertEqual(json.loads(written[0])["intel_meta"], meta)



class ImageReadSessionWiringTests(unittest.IsolatedAsyncioTestCase):
    """`LLMCommands._image_read_session`：開關、讀字模型在不在、準備失敗。"""

    def cog(self):
        from commands import llm_commands

        cog = llm_commands.LLMCommands.__new__(llm_commands.LLMCommands)
        cog.llm_service = SimpleNamespace()
        cog._document_images = None
        return cog, llm_commands

    async def test_switch_off_builds_nothing(self):
        cog, llm_commands = self.cog()
        resolved = []
        with mock.patch.object(llm_commands.switches, "current", return_value=SimpleNamespace(askai_image_read_mode="off")), \
                mock.patch.object(llm_commands.owner_alerts, "resolve", lambda kind, key: resolved.append((kind, key))):
            self.assertIsNone(await cog._image_read_session("t"))
        self.assertIsNone(cog._document_images)
        self.assertEqual(sorted(resolved), [("image_read", "ocr"), ("image_read", "store")], "關了就解除讀圖留著的警報")

    async def test_switch_on_asks_whether_the_ocr_model_is_there(self):
        cog, llm_commands = self.cog()

        class Reader:
            async def available_ocr(self):
                return "讀字模型"

        cog._document_images = SimpleNamespace(reader=Reader())
        with mock.patch.object(llm_commands.switches, "current", return_value=SimpleNamespace(askai_image_read_mode="on")), \
                mock.patch.object(llm_commands, "ImageReadSession", lambda images, **kw: SimpleNamespace(**kw)):
            session = await cog._image_read_session("t")
        self.assertEqual(session.ocr_model, "讀字模型")
        self.assertEqual(session.trace, "t")

    async def test_the_real_parts_are_put_together_without_touching_the_database(self):
        """`_image_reading()` 組真的元件：讀圖核心拿 cog 的 LLMService、名稱校正照設定、存放建了但還沒連資料庫。"""
        cog, llm_commands = self.cog()
        from llm.retrievers.images.document_images import DocumentImages
        from llm.retrievers.images.reader import ImageReader
        from llm.storage.image_text_store import ImageTextStore
        images = cog._image_reading()
        self.assertIsInstance(images, DocumentImages)
        self.assertIsInstance(images.reader, ImageReader)
        self.assertIs(images.reader._llm, cog.llm_service)
        self.assertIsInstance(images._store, ImageTextStore)
        self.assertFalse(images._store._ready)                        # 第一次讀圖才建表
        self.assertIsNotNone(images._names)                           # 名稱照官網校正
        self.assertIs(cog._image_reading(), images)                   # 只建一次
        self.assertIs(cog.image_reader(), images.reader)
        self.assertIs(cog.image_reader_if_built(), images.reader)
        fresh, _ = self.cog()
        self.assertIsNone(fresh.image_reader_if_built())

    async def test_failure_while_preparing_means_no_image_reading(self):
        cog, llm_commands = self.cog()

        class Reader:
            async def available_ocr(self):
                raise RuntimeError("壞了")

        cog._document_images = SimpleNamespace(reader=Reader())
        with mock.patch.object(llm_commands.switches, "current", return_value=SimpleNamespace(askai_image_read_mode="on")):
            self.assertIsNone(await cog._image_read_session("t"))


if __name__ == "__main__":
    unittest.main()
