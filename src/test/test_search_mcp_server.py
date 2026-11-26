"""MCP server（`llm/mcp_server.py`）：情報搜尋包給 LLM 客戶端的那一層。

守的底線：
  - 情報只開兩個工具：`search` 與 `fetch`（工具少，模型才選得準；加來源不加工具）；另有一個給 Hermes 的網路搜尋
    （`internet_search`，/askai 讀清單時濾掉）
  - 網路搜尋：走 /askai 同一份網搜工具（路由、結果格式一樣）；查詢字有群友名字照 `name_check` 記下或擋，
    bot 還沒匯出名字片段時也當成有問題
  - `sources` 能選的值由來源登記表產生，跟 `services.search.SOURCES` 永遠一致
  - 每筆結果都標明來源、是否官方、連結，模型才能分開講官方與玩家說法並附連結
  - 參數錯（不認得的來源、沒有的 id）要把**可讀的原因**送回模型，讓它改參數重試
  - 模型給了使用者的原句（`question`），重新排序要讀到原句，不是拆過的關鍵字
  - 常駐模式（`--http`）：聽設定的 port、開背景工作（定期同步、每日維護）；只接受本機與 docker 服務名稱的 Host
    （防 DNS rebinding）；收到停止訊號後還開著的連線最多等 `mcp_shutdown_grace_seconds`（Claude Code 的 MCP 客戶端
    一直連著，沒有上限會等到 Docker 10 秒後 SIGKILL）；stdio 模式不開背景工作

執行：
    cd src && python -m unittest test.test_search_mcp_server -v
"""

import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

from llm import mcp_server  # noqa: E402
from services.search import SOURCES  # noqa: E402
from services.search.text import normalize  # noqa: E402
from llm.retrievers.web import WebResult, WebRetrievalOutcome  # noqa: E402
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from sys_settings.search_settings import INTERNET_SEARCH_TOOL, SEARCH_SETTINGS  # noqa: E402
from test.test_search_index import SearchIndexTestBase  # noqa: E402
from test.test_search_rerank import StubReranker  # noqa: E402


def _find_enums(schema) -> list[list]:
    """在 JSON schema 裡找出所有 enum（Optional[list[Literal]] 會包好幾層 anyOf／items）。"""
    found = []
    if isinstance(schema, dict):
        if "enum" in schema:
            found.append(schema["enum"])
        for value in schema.values():
            found += _find_enums(value)
    elif isinstance(schema, list):
        for value in schema:
            found += _find_enums(value)
    return found


class McpServerTests(SearchIndexTestBase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.db.article(4930, "巡迴演唱會台北站", "<p>演出場館在桃園會展中心</p>")
        self.db.ptt("M.1.A.001", "[鳴潮] 演唱會心得", "第一次來桃園會展中心看表演",
                    comments=[{"tag": "推", "user": "alice", "content": "好看", "time": "09/06"}])
        index = self.make_index()
        self._original_provider = mcp_server.index_provider
        mcp_server.index_provider = lambda: index

    def tearDown(self):
        mcp_server.index_provider = self._original_provider
        super().tearDown()

    async def test_exposes_search_fetch_and_the_internet_search(self):
        tools = await mcp_server.server.list_tools()
        self.assertEqual({t.name for t in tools}, {"search", "fetch", INTERNET_SEARCH_TOOL})

    async def _internet(self, query, *, parts, name_check="record", kind="general"):
        searched = []

        async def fake_search(q, **kwargs):
            searched.append(q)
            return WebRetrievalOutcome(results=[WebResult(title="t", url="https://n.example/1", snippet="s",
                                                          engine="yahoo", published_date=None)], meta={})

        settings = AskAIWebSettings().model_copy(update={"name_check": name_check})
        with mock.patch("llm.retrievers.web.tools.search_web", side_effect=fake_search), \
                mock.patch.object(mcp_server, "exported_name_parts", lambda: parts), \
                mock.patch.object(mcp_server, "AskAIWebSettings", lambda: settings):
            result = await mcp_server.server.call_tool(INTERNET_SEARCH_TOOL, {"query": query, "kind": kind})
        return result.structured_content, searched

    async def test_internet_search_goes_through_the_shared_web_tool(self):
        payload, searched = await self._internet("鳴潮 演唱會 新聞", parts=["小乙"], kind="news")
        self.assertEqual(searched, ["鳴潮 演唱會 新聞"])
        self.assertEqual(payload["results"][0]["url"], "https://n.example/1")

    async def test_internet_search_records_or_blocks_member_names(self):
        with self.assertLogs("llm.retrievers.web.tools", "INFO"):
            payload, searched = await self._internet("小乙 生日", parts=["小乙"])
        self.assertEqual(searched, ["小乙 生日"], "先只記錄：照查")
        with self.assertLogs("llm.retrievers.web.tools", "INFO"):
            payload, searched = await self._internet("小乙 生日", parts=["小乙"], name_check="block")
        self.assertEqual(searched, [])
        self.assertIn("群友的名字", payload["error"])
        with self.assertLogs("llm.retrievers.web.tools", "INFO"):
            payload, searched = await self._internet("今天新聞", parts=None, name_check="block")
        self.assertEqual(searched, [], "名字片段還沒匯出：當成有問題")
        self.assertIn("群友名單還沒準備好", payload["error"])

    async def test_a_broken_searxng_asks_the_bot_to_search_with_claude(self):
        seen = {}

        def fallback_for(settings):
            seen["settings"] = settings

            async def fallback(query, kind):
                seen["asked"] = (query, kind)
                return WebRetrievalOutcome(results=[WebResult(title="c", url="https://claude.example/1", snippet="",
                                                              engine="claude")], meta={"source": "claude"})
            return fallback

        async def broken(q, **kwargs):
            return WebRetrievalOutcome(results=[], meta={"error": "timeout"})

        with mock.patch("llm.retrievers.web.tools.search_web", side_effect=broken), \
                mock.patch.object(mcp_server, "exported_name_parts", lambda: ["小乙"]), \
                mock.patch.object(mcp_server, "bot_web_fallback", fallback_for):
            result = await mcp_server.server.call_tool(INTERNET_SEARCH_TOOL, {"query": "輝達 財報", "kind": "news"})
        self.assertEqual(("輝達 財報", "news"), seen["asked"])
        self.assertEqual("https://claude.example/1", result.structured_content["results"][0]["url"])

    async def test_source_choices_come_from_the_registry(self):
        tools = {t.name: t for t in await mcp_server.server.list_tools()}
        schema = tools["search"].input_schema
        self.assertIn(list(SOURCES), _find_enums(schema["properties"]["sources"]))

    async def test_search_results_are_labeled_with_source_and_link(self):
        result = await mcp_server.server.call_tool("search", {"query": "桃園會展中心"})

        results = {r["id"]: r for r in result.structured_content["results"]}
        self.assertEqual(set(results), {"article:4930", "ptt:M.1.A.001"})
        self.assertTrue(results["article:4930"]["official"])
        self.assertEqual(results["article:4930"]["source_label"], "官網公告")
        self.assertFalse(results["ptt:M.1.A.001"]["official"])
        self.assertTrue(results["ptt:M.1.A.001"]["url"].startswith("https://www.ptt.cc/"))

    async def test_fetch_returns_full_text_with_pushes(self):
        result = await mcp_server.server.call_tool("fetch", {"id": "ptt:M.1.A.001"})

        doc = result.structured_content
        self.assertIn("第一次來桃園會展中心", doc["text"])
        self.assertIn("alice", doc["text"])
        self.assertEqual((doc["page"], doc["total_pages"]), (1, 1))
        self.assertEqual(doc["metadata"]["source_label"], "PTT")

    async def test_bad_arguments_come_back_as_readable_reasons(self):
        for name, args, reason in (
            ("fetch", {"id": "telegram:1"}, "沒有這份文件"),
            ("fetch", {"id": "ptt:M.1.A.001", "page": 9}, "頁數超出範圍"),
            ("search", {"query": "演唱會", "since": "上個月"}, "YYYY-MM-DD"),
        ):
            with self.subTest(name=name, args=args):
                with self.assertRaises(ToolError) as ctx:
                    await mcp_server.server.call_tool(name, args)
                self.assertNotIsInstance(ctx.exception, UnexpectedToolError)  # 不是只剩「Error executing tool」
                self.assertIn(reason, str(ctx.exception))

    async def test_unknown_source_is_rejected_before_searching(self):
        with self.assertRaises(ToolError):
            await mcp_server.server.call_tool("search", {"query": "演唱會", "sources": ["telegram"]})

    async def test_question_reaches_the_reranker(self):
        stub = StubReranker()
        index = self.make_index(reranker=stub)
        mcp_server.index_provider = lambda: index

        await mcp_server.server.call_tool("search", {"query": "桃園會展中心", "question": "演唱會在哪裡辦？"})
        await mcp_server.server.call_tool("search", {"query": "桃園會展中心"})

        self.assertEqual(stub.queries, [normalize("演唱會在哪裡辦？"), normalize("桃園會展中心")])


_INITIALIZE = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
               "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                          "clientInfo": {"name": "test", "version": "1"}}}


class HttpModeTests(unittest.TestCase):
    def test_only_local_and_service_name_hosts_are_accepted(self):
        from starlette.testclient import TestClient

        options = mcp_server.http_options()
        options.pop("host")
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        port = SEARCH_SETTINGS.mcp_port
        for host, ok in ((f"127.0.0.1:{port}", True), (f"localhost:{port}", True), (f"search-mcp:{port}", True),
                         (f"evil.example:{port}", False), (f"127.0.0.1.evil.example:{port}", False)):
            with self.subTest(host=host):
                with TestClient(mcp_server.server.streamable_http_app(**options), base_url=f"http://{host}") as client:
                    response = client.post("/mcp", json=_INITIALIZE, headers=headers)
                self.assertEqual(response.status_code == 200, ok, response.text[:200])

    def test_http_mode_serves_on_the_configured_port_and_starts_background_work(self):
        with mock.patch("utils.logger_config.configure_logging"), \
                mock.patch("uvicorn.Server") as Server, \
                mock.patch("services.search.background.start_in_background") as background:
            mcp_server.main(["--http"])

        background.assert_called_once()
        Server.return_value.run.assert_called_once()
        config = Server.call_args.args[0]
        self.assertEqual(config.port, SEARCH_SETTINGS.mcp_port)
        self.assertEqual(config.host, "0.0.0.0")   # 容器裡要聽所有介面，compose 才轉得進來
        self.assertEqual(config.timeout_graceful_shutdown, SEARCH_SETTINGS.mcp_shutdown_grace_seconds)
        self.assertGreater(SEARCH_SETTINGS.mcp_shutdown_grace_seconds, 0)

    def test_stdio_mode_does_not_start_background_work(self):
        with mock.patch("utils.logger_config.configure_logging"), \
                mock.patch.object(mcp_server.server, "run") as run, \
                mock.patch("services.search.background.start_in_background") as background:
            mcp_server.main([])

        run.assert_called_once_with("stdio")
        background.assert_not_called()



class BotWebFallbackTests(unittest.IsolatedAsyncioTestCase):
    """search-mcp 請 bot 代查 Claude 網搜（`mcp_server.bot_web_fallback`），對著一個本機的假 bot。"""

    async def asyncSetUp(self):
        from aiohttp import web
        from aiohttp.test_utils import TestServer

        self.replies = []
        self.requests = []

        async def handle(request):
            self.requests.append((request.headers.get("X-Notify-Secret"), await request.json()))
            status, body = self.replies.pop(0)
            return web.json_response(body, status=status)

        app = web.Application()
        app.router.add_post("/claude/web_search", handle)
        self.server = TestServer(app)
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        from sys_settings.notify_settings import NotifyServerSettings
        self.settings = NotifyServerSettings(shared_secret="s3cret", bot_url=str(self.server.make_url("/")))

    async def test_without_the_bot_url_or_secret_there_is_no_fallback(self):
        from sys_settings.notify_settings import NotifyServerSettings
        self.assertIsNone(mcp_server.bot_web_fallback(NotifyServerSettings(shared_secret="s3cret", bot_url="")))
        self.assertIsNone(mcp_server.bot_web_fallback(NotifyServerSettings(shared_secret="", bot_url="http://bot:5000")))

    async def test_the_bot_answer_becomes_a_search_outcome(self):
        self.replies.append((200, {"results": [{"title": "t", "url": "https://a.example", "snippet": "",
                                                "engine": "claude", "published_date": "2026-11-26"}],
                                   "answers": ["Claude 整理的重點"], "meta": {"source": "claude"}}))
        outcome = await mcp_server.bot_web_fallback(self.settings)("輝達 財報", "news")
        self.assertEqual([("s3cret", {"query": "輝達 財報", "kind": "news"})], self.requests)
        self.assertEqual(["https://a.example"], [hit.url for hit in outcome.results])
        self.assertEqual(["Claude 整理的重點"], outcome.answers)
        self.assertEqual("claude", outcome.meta["source"])

    async def test_no_outcome_or_an_error_falls_back_to_the_original_error(self):
        fallback = mcp_server.bot_web_fallback(self.settings)
        self.replies.append((200, {"outcome": None}))
        self.assertIsNone(await fallback("q", "general"))
        self.replies.append((401, {"error": "密鑰不符"}))
        with self.assertLogs(mcp_server.logger, "WARNING"):
            self.assertIsNone(await fallback("q", "general"))


if __name__ == "__main__":
    unittest.main()
