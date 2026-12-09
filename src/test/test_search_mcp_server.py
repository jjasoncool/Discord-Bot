"""MCP server（`llm/mcp_server.py`）：情報搜尋包給 LLM 客戶端的那一層。

守的底線：
  - 情報只開兩個工具：`search` 與 `fetch`（工具少，模型才選得準；加來源不加工具）；另有給 Hermes 的網路搜尋
    （`internet_search`）與讀網頁（`read_webpage`），/askai 與插話讀清單時濾掉（工具表上 bot 自己的工具輪沒有同名的）
  - 讀網頁：只收公開網路上的 http、https 網址（不合格的連問都不問），抓取只走 `safe_fetch.fetch`＋`public_only_session`
    （每一跳照預設的 `public_url` 檢查、大小上限、截斷）、帶跟夜間查證網頁佐證同一份的瀏覽器標頭（`browser_headers`）；只讀網頁與純文字；回標題、
    轉址後的網址、內文，截到 `webpage_max_chars` 並標 truncated；抓不到、不是網頁都回可讀的原因；網址裡的群友名字
    照讀網頁自己的 `webpage_name_check` 記下或擋（/askai 的 `name_check` 管不到），文章編號、日期這類長數字不算；
    解析在別的執行緒（大網頁要算一兩秒，不能卡住 search-mcp 的其他查詢）
  - 網頁轉文字：拿掉腳本、表單的按鈕與選項、導覽列、頁首頁尾；包在 <form> 裡的內容照留（ASP.NET 的網頁整頁包在
    裡面）；編碼照 Content-Type 或 meta，截斷時半個字拿掉、不把整頁猜成別的編碼；同一層有上萬個區塊（PTT 熱門文的
    推文）也只花線性的時間（公告轉文字走同一套）
  - 網路搜尋：走 /askai 同一份網搜工具（路由、結果格式一樣）；查詢字有群友名字照 `name_check` 記下或擋，
    bot 還沒匯出名字片段時也當成有問題；說明裡要求 query 只放 2～3 個詞（Hermes 讀不到 /askai 的規則檔）
  - Claude 網搜備援：SearXNG 壞了才經 bot 的網搜轉送打（金鑰是 search-mcp 專用的 `search_relay_key`，只有通知的共用
    密鑰不算；金鑰或網址沒設就不用）；bot 回 402 的那句
    交給模型、其他錯誤照 SearXNG 原本的錯誤；bot 帶號碼牌來（MCP `_meta`）時不查 SearXNG、號碼牌放進轉送的標頭、
    結果原樣交回 bot
  - `sources` 能選的值由來源登記表產生，跟 `services.search.SOURCES` 永遠一致
  - 每筆結果都標明來源、是否官方、連結，模型才能分開講官方與玩家說法並附連結
  - 參數錯（不認得的來源、沒有的 id）要把**可讀的原因**送回模型，讓它改參數重試
  - 讀全文還有下一頁時（`page_note`）講後面還沒讀的是內文（還有幾頁、下一頁的 page）還是只剩推文、留言，排在 text
    前面（客戶端照欄位順序交給模型）；最後一頁、只有一頁的不講
  - 模型給了使用者的原句（`question`），重新排序要讀到原句，不是拆過的關鍵字
  - 搜尋的查詢字與原句、讀網頁的網址只記在 DEBUG，INFO 只留筆數、耗時、原因那行摘要（乾爹串、/askai 高階經 Hermes
    查的字也從這裡過，串的內容不進正式的 log）
  - 常駐模式（`--http`）：聽設定的 port、開背景工作（定期同步、每日維護）；只接受本機與 docker 服務名稱的 Host
    （防 DNS rebinding）；收到停止訊號後還開著的連線最多等 `mcp_shutdown_grace_seconds`（Claude Code 的 MCP 客戶端
    一直連著，沒有上限會等到 Docker 10 秒後 SIGKILL）；stdio 模式不開背景工作

執行：
    cd src && python -m unittest test.test_search_mcp_server -v
"""

import contextlib
import json
import os
import sys
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm import mcp_server  # noqa: E402
from services.search import SOURCES  # noqa: E402
from services.search.text import html_to_text, normalize, page_text  # noqa: E402
from llm.retrievers.web import WebResult, WebRetrievalOutcome  # noqa: E402
from sys_settings.llm_settings import AskAIWebSettings  # noqa: E402
from sys_settings import tool_access  # noqa: E402
from sys_settings.search_settings import (  # noqa: E402
    INTERNET_SEARCH_TOOL, READ_WEBPAGE_TOOL, SEARCH_SETTINGS, SearchSettings,
)
from utils.safe_fetch import Fetched  # noqa: E402
from test import assert_only_in_debug, timing_sensitive  # noqa: E402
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

    async def test_exposes_search_fetch_and_the_hermes_tools(self):
        tools = await mcp_server.server.list_tools()
        self.assertEqual({t.name for t in tools}, {"search", "fetch", INTERNET_SEARCH_TOOL, READ_WEBPAGE_TOOL})
        hermes_only = {t.name for t in tools if t.name not in tool_access.local_names([t.name])}
        self.assertEqual(hermes_only, {INTERNET_SEARCH_TOOL, READ_WEBPAGE_TOOL}, "bot 自己的工具輪沒有同名的，只給 Hermes")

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

    async def test_internet_search_asks_for_two_or_three_keywords(self):
        # Hermes 讀不到 /askai 的網路搜尋規則，寫查詢字的規則只能放在工具說明裡
        tools = {t.name: t for t in await mcp_server.server.list_tools()}
        self.assertIn("2～3 個詞", tools[INTERNET_SEARCH_TOOL].description)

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

        def fallback_for_hermes(settings, ticket="", search_args=None):
            seen["ticket"], seen["search_args"] = ticket, search_args
            return fallback_for(settings)

        with mock.patch("llm.retrievers.web.tools.search_web", side_effect=broken), \
                mock.patch.object(mcp_server, "exported_name_parts", lambda: ["小乙"]), \
                mock.patch.object(mcp_server, "relay_web_fallback", fallback_for_hermes):
            result = await mcp_server.server.call_tool(INTERNET_SEARCH_TOOL, {"query": "輝達 財報", "kind": "news"})
        self.assertEqual(("輝達 財報", "news"), seen["asked"])
        self.assertEqual("", seen["ticket"], "Hermes 叫的沒有號碼牌：算誰的由 bot 決定")
        self.assertEqual({"query": "輝達 財報", "kind": "news"}, seen["search_args"], "帶原始參數，bot 照它認是哪件工作")
        self.assertEqual("https://claude.example/1", result.structured_content["results"][0]["url"])

    async def test_the_bots_ticket_goes_straight_to_claude_and_back(self):
        """bot 自己的網搜壞了才帶號碼牌來：不再查 SearXNG，號碼牌交給轉送，結果原樣交回 bot。"""
        from llm.retrievers.intel.client import ask_web_fallback

        seen = []

        def fallback_for(settings, ticket=""):
            async def fallback(query, kind):
                seen.append((query, kind, ticket))
                return WebRetrievalOutcome(results=[WebResult(title="c", url="https://claude.example/1", snippet="",
                                                              engine="claude", published_date="2026-11-26")],
                                           answers=["重點"], meta={"source": "claude", "error": None})
            return fallback

        searxng = mock.AsyncMock()
        with mock.patch("llm.retrievers.web.tools.search_web", searxng), \
                mock.patch.object(mcp_server, "relay_web_fallback", fallback_for):
            outcome = await ask_web_fallback("輝達 財報", "news", "t-123", server=mcp_server.server)
        searxng.assert_not_called()
        self.assertEqual([("輝達 財報", "news", "t-123")], seen)
        self.assertEqual((["https://claude.example/1"], ["重點"], "claude"),
                         ([hit.url for hit in outcome.results], outcome.answers, outcome.meta["source"]))
        with mock.patch.object(mcp_server, "relay_web_fallback", lambda settings, ticket="": None):
            self.assertIsNone(await ask_web_fallback("q", "general", "t-1", server=mcp_server.server), "沒設網址或密鑰")
        with self.assertLogs("llm.retrievers.intel.client", "WARNING"):
            self.assertIsNone(await ask_web_fallback("q", "general", "t-1", server="http://127.0.0.1:9/mcp"),
                              "search-mcp 連不上：照 SearXNG 原本的錯誤，不讓插話或 /askai 出錯")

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

    async def test_fetch_says_whether_the_body_or_only_the_pushes_are_left(self):
        # 只給頁數時模型讀完第 1 頁就停；PTT 的分頁又多半是推文撐出來的，要分得出還沒讀完的是哪一種
        pushes = [{"tag": "推", "user": "bob", "content": "好" * 40, "time": "10/08"} for _ in range(6)]
        self.db.ptt("M.1.A.201", "[鳴潮] 長心得", "心" * 250, comments=pushes)
        self.db.article(4931, "長公告", "<p>" + "公" * 250 + "</p>")
        index = self.make_index(fetch_page_chars=100)
        mcp_server.index_provider = lambda: index

        async def fetch(doc_id, page=1):
            result = await mcp_server.server.call_tool("fetch", {"id": doc_id, "page": page})
            sent = json.loads(result.content[0].text)
            self.assertEqual(list(sent), list(result.structured_content), "文字與結構化兩份的欄位順序一樣")
            return sent

        first = await fetch("ptt:M.1.A.201")
        keys = list(first)
        self.assertLess(keys.index("page_note"), keys.index("text"), "模型先看到後面還有")
        self.assertEqual(first["total_pages"], 6)
        self.assertIn("內文還沒讀完", first["page_note"])
        self.assertIn("後面還有 2 頁內文", first["page_note"])
        self.assertIn("再後面 3 頁是推文", first["page_note"])
        self.assertIn("page=2", first["page_note"])

        last_body = (await fetch("ptt:M.1.A.201", 2))["page_note"]
        self.assertIn("內文還沒讀完", last_body, "只剩一頁內文也還沒讀完")
        self.assertIn("後面還有 1 頁內文", last_body)
        self.assertIn("再後面 3 頁是推文", last_body)
        self.assertIn("page=3", last_body)

        body_end = await fetch("ptt:M.1.A.201", 3)
        self.assertNotIn("內文還沒讀完", body_end["page_note"])
        self.assertIn("後面 3 頁是推文", body_end["page_note"])
        self.assertIn("page=4", body_end["page_note"])
        self.assertIn("後面 2 頁是推文", (await fetch("ptt:M.1.A.201", 4))["page_note"])

        self.assertNotIn("page_note", await fetch("ptt:M.1.A.201", 6), "最後一頁不講")
        self.assertNotIn("page_note", await fetch("ptt:M.1.A.001"), "只有一頁不講")

        notice = (await fetch("article:4931"))["page_note"]
        self.assertIn("後面還有 2 頁內文", notice)
        self.assertNotIn("推文", notice, "公告沒有推文就不提")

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

    async def test_the_query_and_question_are_only_in_the_debug_line(self):
        with self.assertLogs(mcp_server.logger, "DEBUG") as logs:
            await mcp_server.server.call_tool("search", {"query": "桃園會展中心", "question": "演唱會在哪裡辦？"})
        assert_only_in_debug(self, logs.records, ["桃園會展中心", "演唱會在哪裡辦？"], summary="筆")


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



PAGE = """<html><head><meta charset="utf-8"><title>鳴潮 3.8 版本  前瞻</title><style>.a{color:red}</style>
<script>alert("x")</script></head><body>
<header>網站選單 首頁 論壇</header><nav>導覽 上一頁</nav><div class="ad">熱門推薦 廣告</div>
<main><article><header><h1>3.8 版本前瞻</h1><p>2026-11-20</p></header>
<p>新角色　莉莉   登場</p><table><tr><td>卡池</td><td>11/20</td></tr></table>
<form><button>按讚</button></form><aside>相關文章</aside></article></main>
<footer>版權所有</footer></body></html>"""


class FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class ReadWebpageTests(unittest.IsolatedAsyncioTestCase):
    """讀網頁（`read_webpage`）：只走 safe_fetch 與 public_only_session、只讀網頁與純文字、內文截到設定的上限。"""

    def setUp(self):
        self.fetched = []
        self.reply = Fetched(PAGE.encode("utf-8"), status=200, content_type="text/html; charset=utf-8",
                             final_url="https://forum.gamer.com.tw/C.php?bsn=74934&snA=1")
        self.session = FakeSession()

        async def fake_fetch(session, url, **kwargs):
            self.fetched.append((session, url, kwargs))
            return self.reply

        from services.search import text as text_module
        for patcher in (mock.patch.object(text_module, "fetch", side_effect=fake_fetch),
                        mock.patch.object(mcp_server, "public_only_session", lambda: self.session),
                        mock.patch.object(mcp_server, "exported_name_parts", lambda: ["小乙"])):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def read(self, url="https://forum.gamer.com.tw/C.php?bsn=74934&snA=1"):
        return (await mcp_server.server.call_tool(READ_WEBPAGE_TOOL, {"url": url})).structured_content

    async def test_reads_the_main_text_through_the_safe_fetch(self):
        with self.assertLogs(mcp_server.logger, "INFO"):
            page = await self.read("https://gamer.com.tw/r")
        self.assertEqual((page["url"], page["title"], page["truncated"]),
                         ("https://forum.gamer.com.tw/C.php?bsn=74934&snA=1", "鳴潮 3.8 版本 前瞻", False))
        self.assertEqual(page["text"], "3.8 版本前瞻\n2026-11-20\n新角色 莉莉 登場\n卡池\n11/20")
        ((session, url, kwargs),) = self.fetched
        self.assertIs(session, self.session, "連線用 public_only_session 開的")
        self.assertEqual(url, "https://gamer.com.tw/r")
        self.assertNotIn("allowed", kwargs, "每一跳照預設的 public_url 檢查")
        self.assertEqual((kwargs["max_bytes"], kwargs["truncate"]), (SEARCH_SETTINGS.webpage_max_bytes, True))
        from utils.safe_fetch import PAGE_ACCEPT
        self.assertEqual(kwargs["headers"]["Accept"], PAGE_ACCEPT, "跟夜間查證網頁佐證同一份瀏覽器標頭")
        self.assertIn("Mozilla/5.0", kwargs["headers"]["User-Agent"])

    async def test_the_page_is_parsed_off_the_event_loop(self):
        # 大網頁要算一兩秒；在 event loop 上算，search-mcp 同時進來的查詢（bot 的 /askai、其他工作）都得等
        threads = []

        def parse(*args, **kwargs):
            threads.append(threading.get_ident())
            return page_text(*args, **kwargs)

        from services.search import text as text_module
        with mock.patch.object(text_module, "page_text", parse), self.assertLogs(mcp_server.logger, "INFO"):
            await self.read()
        self.assertEqual(len(threads), 1)
        self.assertNotEqual(threads[0], threading.get_ident())

    async def test_only_public_http_urls_are_fetched(self):
        for url in ("http://127.0.0.1/admin", "http://[::1]/", "http://10.0.0.5/", "file:///etc/passwd",
                    "ftp://example.com/x", "https://user:pw@example.com/", "http://example.com:8080/", "", "example.com"):
            with self.subTest(url=url), self.assertRaises(ToolError) as ctx:
                await self.read(url)
            self.assertIn("http、https", str(ctx.exception))
        self.assertEqual(self.fetched, [], "不合格的網址連問都不問")

    async def test_failures_and_other_kinds_of_content_come_back_as_reasons(self):
        cases = ((Fetched(None, "主機解析到內部網路位址", "refused"), "不讀"),
                 (Fetched(None, "HTTP 404", "gone", 404), "沒有這一頁"),
                 (Fetched(None, "TimeoutError", "retry"), "晚點再試"),
                 (Fetched(b"%PDF-1.7", status=200, content_type="application/pdf"), "不是網頁（application/pdf）"),
                 (Fetched(b"\x89PNG", status=200, content_type="image/png"), "不是網頁"))
        for reply, reason in cases:
            self.reply = reply
            with self.subTest(reason=reason), self.assertRaises(ToolError) as ctx, \
                    self.assertLogs(mcp_server.logger, "INFO") if reply.data is None else contextlib.nullcontext():
                await self.read()
            self.assertIn(reason, str(ctx.exception))

    async def test_plain_text_and_unlabelled_pages_are_read(self):
        self.reply = Fetched("第一行\n\n第二行  結尾".encode("big5"), status=200, content_type="text/plain; charset=big5")
        with self.assertLogs(mcp_server.logger, "INFO"):
            page = await self.read()
        self.assertEqual((page["title"], page["text"]), ("", "第一行\n第二行 結尾"))
        self.reply = Fetched(b"<p>no type</p>", status=200, content_type="")
        with self.assertLogs(mcp_server.logger, "INFO"):
            self.assertEqual((await self.read())["text"], "no type")

    async def test_long_text_is_cut_at_the_setting_and_marked(self):
        self.reply = Fetched(("<p>" + "字" * 50 + "</p>").encode("utf-8"), status=200, content_type="text/html")
        with mock.patch.object(mcp_server, "SEARCH_SETTINGS", SearchSettings(webpage_max_chars=10)), \
                self.assertLogs(mcp_server.logger, "INFO"):
            page = await self.read()
        self.assertEqual((page["text"], page["truncated"]), ("字" * 10, True))

    async def test_member_names_in_the_url_are_recorded_or_blocked(self):
        with self.assertLogs(mcp_server.logger, "INFO") as logs:
            await self.read("https://example.com/search?q=%E5%B0%8F%E4%B9%99")     # 小乙，百分比編碼
        self.assertEqual(len(self.fetched), 1, "預設只記下、照讀")
        self.assertIn("群友名字", logs.output[0])
        block = SearchSettings(webpage_name_check="block")
        askai_block = AskAIWebSettings().model_copy(update={"name_check": "block"})
        with mock.patch.object(mcp_server, "SEARCH_SETTINGS", block), self.assertLogs(mcp_server.logger, "INFO"), \
                self.assertRaises(ToolError) as ctx:
            await self.read("https://example.com/小乙")
        self.assertIn("群友的名字", str(ctx.exception))
        self.assertEqual(len(self.fetched), 1)
        # 文章編號、日期這類長數字不是識別碼：擋的模式下照樣讀；/askai 的設定也管不到讀網頁
        with mock.patch.object(mcp_server, "SEARCH_SETTINGS", block), \
                mock.patch.object(mcp_server, "AskAIWebSettings", lambda: askai_block), \
                self.assertLogs(mcp_server.logger, "INFO") as logs:
            await self.read("https://www.ptt.cc/bbs/C_Chat/M.1732000000.A.1F2.html")
            await self.read("https://www.ettoday.net/news/20261128/3279896.htm")
        self.assertEqual(len(self.fetched), 3)
        self.assertFalse([line for line in logs.output if "的網址有" in line], logs.output)

    async def test_the_url_is_only_in_the_debug_lines(self):
        # 讀到、名字檢查、讀不到各跑一次，每次只有那一行 DEBUG 帶網址
        with self.assertLogs(mcp_server.logger, "DEBUG") as logs:
            await self.read("https://secret.example/ok")
        assert_only_in_debug(self, logs.records, ["secret.example"], summary="秒")
        block = SearchSettings(webpage_name_check="block")
        with mock.patch.object(mcp_server, "SEARCH_SETTINGS", block), \
                self.assertLogs(mcp_server.logger, "DEBUG") as logs, self.assertRaises(ToolError):
            await self.read("https://secret.example/%E5%B0%8F%E4%B9%99")     # 小乙
        assert_only_in_debug(self, logs.records, ["secret.example"], summary="群友名字")
        self.reply = Fetched(None, "HTTP 404", "gone", 404)
        with self.assertLogs(mcp_server.logger, "DEBUG") as logs, self.assertRaises(ToolError):
            await self.read("https://secret.example/gone")
        assert_only_in_debug(self, logs.records, ["secret.example"], summary="讀不到")


class PageTextTests(unittest.TestCase):
    """網頁轉文字（`services.search.text.page_text`）：編碼、拿掉不是內文的部分、截斷時的半個字。"""

    def test_the_declared_or_meta_charset_is_used(self):
        big5 = "<html><head><title>巴哈姆特</title></head><body><p>鳴潮 攻略</p></body></html>".encode("big5")
        self.assertEqual(page_text(big5, "text/html; charset=big5"), ("巴哈姆特", "鳴潮 攻略"))
        meta = ('<html><head><meta charset="big5"><title>標題</title></head><body><p>內文</p></body></html>').encode("big5")
        self.assertEqual(page_text(meta, "text/html"), ("標題", "內文"))

    def test_og_title_when_there_is_no_title_and_body_without_main(self):
        html = ('<html><head><meta property="og:title" content="OG 標題"></head><body><header>站名</header>'
                '<div>內文一</div><div>內文二</div><footer>頁尾</footer></body></html>').encode("utf-8")
        self.assertEqual(page_text(html, "text/html"), ("OG 標題", "內文一\n內文二"))

    def test_a_page_wrapped_in_a_form_keeps_its_content(self):
        # ASP.NET 的網頁整頁包在一個 <form> 裡：拿掉 <form> 就什麼都不剩，只拿掉表單的按鈕與選項
        html = ('<html><head><title>中央社新聞</title></head><body><form method="post" action="./a.aspx" id="form1">'
                '<input type="hidden" name="__VIEWSTATE" value="abc"><main><article><h1>標題</h1><p>新聞內文第一段</p>'
                '<select><option>台北</option></select><textarea>留言</textarea><button>送出</button></article></main>'
                '</form></body></html>').encode("utf-8")
        self.assertEqual(page_text(html, "text/html; charset=utf-8"), ("中央社新聞", "標題\n新聞內文第一段"))

    def test_a_character_cut_in_half_is_dropped_instead_of_garbling_the_page(self):
        html = ("<html><body><p>" + "鳴潮" * 200).encode("utf-8")
        cut = html[:-1]                                             # 最後一個字只剩兩個位元組
        title, text = page_text(cut, "text/html", cut=True)
        self.assertTrue(text.startswith("鳴潮鳴潮"), text[:20])
        self.assertTrue(text.endswith("鳴"))
        self.assertEqual(page_text(html, "text/html", cut=True)[1], "鳴潮" * 200, "完整的結尾不動")

    @timing_sensitive
    def test_many_blocks_side_by_side_take_linear_time(self):
        # PTT 熱門文的推文是同一層的上萬個區塊；逐個在上層找自己的位置（加換行、拿掉標籤）要算十幾秒，期間 search-mcp
        # 的其他查詢都在等
        count = 20_000
        html = ("<html><body><div>" + "<p>推</p><button>讚</button>" * count + "</div></body></html>").encode("utf-8")
        started = time.monotonic()
        _, text = page_text(html, "text/html")
        elapsed = time.monotonic() - started
        self.assertEqual(text, "\n".join(["推"] * count))
        self.assertLess(elapsed, 5.0)
        started = time.monotonic()
        self.assertEqual(html_to_text(html.decode("utf-8")).count("推"), count)
        self.assertLess(time.monotonic() - started, 5.0, "公告轉文字走同一套")


class FakeClaude:
    """假的 Claude 客戶端：記下收到的參數，回一個網搜的回應或丟錯。"""

    def __init__(self):
        from llm.client.anthropic_client import ClaudeReply

        self.calls = []
        self.error = None
        self.reply = ClaudeReply(
            text="- 重點", tool_calls=[], stop_reason="end_turn", model="m", usage={},
            blocks=[{"type": "web_search_tool_result", "tool_use_id": "s1",
                     "content": [{"type": "web_search_result", "title": "t", "url": "https://a.example", "page_age": "2026-11-26"}]},
                    {"type": "text", "text": "- 重點"}])

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.reply


class RelayWebFallbackTests(unittest.IsolatedAsyncioTestCase):
    """search-mcp 經 bot 的網搜轉送打 Claude（`mcp_server.relay_web_fallback`）。"""

    def setUp(self):
        from sys_settings.notify_settings import NotifyServerSettings

        self.settings = NotifyServerSettings(shared_secret="n0tify", search_relay_key="s3cret", bot_url="http://bot:5000/")
        self.claude = FakeClaude()

    async def test_without_the_bot_url_or_key_there_is_no_fallback(self):
        from sys_settings.notify_settings import NotifyServerSettings
        self.assertIsNone(mcp_server.relay_web_fallback(NotifyServerSettings(search_relay_key="s3cret", bot_url="")))
        self.assertIsNone(mcp_server.relay_web_fallback(NotifyServerSettings(search_relay_key="", bot_url="http://bot:5000")))

    async def test_the_notify_secret_alone_is_not_the_relay_key(self):
        from sys_settings.notify_settings import NotifyServerSettings
        only_notify = NotifyServerSettings(shared_secret="n0tify", search_relay_key="", bot_url="http://bot:5000")
        self.assertIsNone(mcp_server.relay_web_fallback(only_notify), "只有 scraper 那把時不用備援")

    async def test_the_client_points_at_the_bot_relay_with_the_relay_key(self):
        mcp_server._relay_client.cache_clear()
        self.addCleanup(mcp_server._relay_client.cache_clear)
        with mock.patch.object(mcp_server, "_relay_client", wraps=mcp_server._relay_client) as made:
            mcp_server.relay_web_fallback(self.settings)
            mcp_server.relay_web_fallback(self.settings)
        self.assertEqual([mock.call("http://bot:5000/websearch", "s3cret")] * 2, made.call_args_list)
        self.assertEqual(1, mcp_server._relay_client.cache_info().currsize, "連線池重用，不每次新開")
        client = mcp_server._relay_client("http://bot:5000/websearch", "s3cret")
        self.assertEqual((client._base_url, client._keys), ("http://bot:5000/websearch", {"websearch": "s3cret"}))

    async def test_the_request_and_the_outcome(self):
        from llm.retrievers.web.tools import CLAUDE_WEB_MAX_TOKENS, CLAUDE_WEB_MODEL, CLAUDE_WEB_TOOL
        from sys_settings.notify_settings import WEB_TICKET_HEADER

        with self.assertLogs(mcp_server.logger, "INFO"):
            outcome = await mcp_server.relay_web_fallback(self.settings, ticket="t-1", client=self.claude)("輝達 財報", "news")
        sent = self.claude.calls[0]
        self.assertEqual((sent["model"], sent["tools"], sent["max_tokens"], sent["fallbacks"], sent["extra_headers"]),
                         (CLAUDE_WEB_MODEL, [CLAUDE_WEB_TOOL], CLAUDE_WEB_MAX_TOKENS, False, {WEB_TICKET_HEADER: "t-1"}))
        self.assertEqual(sent["messages"], [{"role": "user", "content": [{"type": "text", "text": "輝達 財報 最新新聞"}]}],
                         "照題目類型補上要查什麼")
        self.assertEqual([("https://a.example", "2026-11-26")], [(h.url, h.published_date) for h in outcome.results])
        self.assertEqual((["- 重點"], "claude"), (outcome.answers, outcome.meta["source"]))
        with self.assertLogs(mcp_server.logger, "INFO"):
            await mcp_server.relay_web_fallback(self.settings, search_args={"query": "台北", "kind": "weather"},
                                                client=self.claude)("Taipei", "weather")
        self.assertEqual({"X-Web-Search-Args": '{"query": "\\u53f0\\u5317", "kind": "weather"}'},
                         self.claude.calls[-1]["extra_headers"], "Hermes 叫的不帶號碼牌、帶原始參數（標頭只放 ASCII）")
        self.assertEqual("Taipei 天氣預報", self.claude.calls[-1]["messages"][0]["content"][0]["text"],
                         "送 SearXNG 時只剩英文地名，交給 Claude 要說是查天氣")

    async def test_a_402_is_told_to_the_model_and_other_errors_fall_back_to_the_original_error(self):
        from llm.client.anthropic_client import ClaudeCallError

        fallback = mcp_server.relay_web_fallback(self.settings, client=self.claude)
        self.claude.error = ClaudeCallError("bad_request", "今天的 Claude 網搜備援次數用完了", status=402)
        with self.assertLogs(mcp_server.logger, "INFO"):
            exhausted = await fallback("q", "general")
        self.assertEqual(([], "今天的 Claude 網搜備援次數用完了"), (exhausted.results, exhausted.meta["error"]))
        self.assertNotEqual("claude", exhausted.meta["source"], "沒搜就沒有來源要附")
        for error in (ClaudeCallError("auth", "Claude 網搜備援沒開", status=403), ClaudeCallError("connection", "refused"),
                      ClaudeCallError("no_sdk", "這個映像沒有 anthropic 套件")):
            self.claude.error = error
            with self.subTest(error=str(error)), self.assertLogs(mcp_server.logger, "WARNING"):
                self.assertIsNone(await fallback("q", "general"))


if __name__ == "__main__":
    unittest.main()
