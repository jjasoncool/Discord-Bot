"""MCP server（`llm/mcp_server.py`）：情報搜尋、網路搜尋、讀網頁包給 LLM 客戶端的那一層。

守的底線：
  - 情報只開 `search`、`fetch` 兩個工具：工具少模型才選得準，加來源不加工具
  - 讀網頁只抓公開網路的網址、只走 `safe_fetch`；搜尋的查詢字、讀網頁的網址有群友名字照設定記下或擋
  - 維基、萌娘、Fandom 的條目改讀 API：表明身分的識別字串、回原本的頁面網址、讀不到不退回瀏覽器標頭、每站限同時連線數
  - 付費網搜備援只在 SearXNG 壞了才經 bot 的轉送打，只認 search-mcp 專用的金鑰，來源照回傳的模型判斷
  - bot 自己的網搜（`_meta` 帶標記）要先過金鑰驗證（比的是用共用金鑰算的憑證，金鑰本身不出現在請求與 log）：沒過就
    什麼都不做。過了才照它給的路由查、不再做名字檢查、回完整的結果；有號碼牌才備援、照牌記帳，沒有就不備援
  - 標記沒過驗證、帶的是另一版 bot 的號碼牌欄位，都回錯：不能落到 Hermes 那條照原始參數認工作的記帳
  - 查詢字、原句、網址只記在 DEBUG：乾爹串經 Hermes 查的字也從這裡過，不進正式的 log
  - 常駐模式只接受本機與 docker 服務名稱的 Host（防 DNS rebinding）
  - 瀏覽器備援排在付費網搜前面：SearXNG 查不到或壞了先問它，有結果就不另花錢。bot 的標記說不走就不走
  - 來源是瀏覽器那張網路上的容器的請求一律 403、進不到 MCP：瀏覽器開的網頁叫不動這裡的工具；那張網路的閘道位址
    放行（主機經發佈的 port 連進來時看到的來源），主機不管從哪張網路進來都通

同檔另有參數錯回可讀的原因、讀全文分頁提示、網頁轉文字、API 回應截斷時留下讀到的那段、四種來源的網址讀存的那份、
停機等待幾組。
網路、Claude、瀏覽器備援都是假的，索引建在暫存資料夾。
"""

import asyncio
import contextlib
import json
import logging
import os
import sys
import threading
import time
import unittest
from contextlib import closing
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm import mcp_server  # noqa: E402
from services.search import SOURCES, DocumentNotFound  # noqa: E402
from services.search.text import html_to_text, normalize, page_text  # noqa: E402
from llm.retrievers.web import WebResult, WebRetrievalOutcome, WebSearchTools  # noqa: E402
from llm.retrievers.intel import client as intel_client  # noqa: E402
from llm.retrievers.web import searxng  # noqa: E402
from llm.retrievers.web.tools import web_call  # noqa: E402
from sys_settings.llm_settings import AskAIIntelSettings, AskAIWebSettings  # noqa: E402
from sys_settings import tool_access  # noqa: E402
from sys_settings.notify_settings import NotifyServerSettings  # noqa: E402
from sys_settings.search_settings import (  # noqa: E402
    INTERNET_SEARCH_TOOL, READ_WEBPAGE_TOOL, SEARCH_SETTINGS, WEB_CALL_META, WEB_TICKET_META, SearchSettings,
)
from utils.safe_fetch import Fetched  # noqa: E402
from test import assert_only_in_debug, timing_sensitive  # noqa: E402
from test.test_search_index import SearchIndexTestBase  # noqa: E402
from test.test_search_rerank import StubReranker  # noqa: E402


#: bot 與 search-mcp 之間的金鑰（假的；正式的那把測試隔離已經從環境變數拿掉）
KEY = "fake-relay-key-7f3a9c"
#: 瀏覽器那張網路：擋這段子網裡的來源，閘道位址除外（跟預設值、docker-compose 的 browser-net 一樣）
NET = SimpleNamespace(mcp_blocked_subnets=("172.20.0.0/16",), mcp_allowed_gateways=("172.20.0.1",))
#: 真的瀏覽器備援入口（`McpServerTests` 的 setUp 會把它換成替身；要測開關關著時整條路的那一則再換回來）
REAL_BROWSER_SEARCH = mcp_server.browser_search.search
#: 兩邊的時鐘（假的，unix 秒）
NOW = 1797000000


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
    """經 MCP 叫各個工具：工具清單、情報搜尋與讀全文、網路搜尋與它的 Claude 備援。"""

    def setUp(self):
        super().setUp()
        self.db.article(4930, "巡迴演唱會台北站", "<p>演出場館在桃園會展中心</p>")
        self.db.ptt("M.1.A.001", "[鳴潮] 演唱會心得", "第一次來桃園會展中心看表演",
                    comments=[{"tag": "推", "user": "alice", "content": "好看", "time": "09/06"}])
        index = self.make_index()
        self._original_provider = mcp_server.index_provider
        mcp_server.index_provider = lambda: index
        # 瀏覽器備援是替身，這個檔不開任何頁面：`self.browser_found` 是它回的結果（None＝這一層沒有），
        # `self.browser_layer` 是它回報的現況
        self.browsed = []
        self.browser_found = None
        self.browser_layer = {"mode": "on", "used": 0, "limit": 60, "problem": "", "engines": {}}

        async def browser(query, route, **_kwargs):
            self.browsed.append((query, dict(route)))
            return self.browser_found

        for name, value in (("search", browser), ("status", lambda: dict(self.browser_layer))):
            patcher = mock.patch.object(mcp_server.browser_search, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(intel_client._browser_seen.clear)
        self.addCleanup(intel_client._browser_told.clear)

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

    @contextlib.contextmanager
    def _bot_side(self, *, broken=False, empty=False, claude=None, bot_key=KEY, mcp_key=KEY, bot_now=NOW, mcp_now=NOW):
        """bot 與 search-mcp 兩邊各拿一把（假的）金鑰、各看一個（假的）時鐘；SearXNG、Claude 轉送、群友名單都是替身。
        交出（SearXNG 收到的查詢與路由, 轉送被要了幾次、各帶什麼）。金鑰給空字串＝那一邊沒設。`broken`：SearXNG 逾時；
        `empty`：它正常回 0 筆。"""
        searched, relays = [], []

        async def search(q, **kw):
            searched.append((q, {key: kw.get(key) for key in ("categories", "time_range", "language", "engines")}))
            if broken:
                return WebRetrievalOutcome(results=[], meta={"error": "timeout"})
            if empty:
                return WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo"})
            return WebRetrievalOutcome(results=[WebResult(title="t", url="https://n.example/1", snippet="摘要",
                                                          engine="yahoo", published_date="2026-12-01")],
                                       meta={"error": None})

        def relay_for(settings, ticket="", search_args=None):
            relays.append({"ticket": ticket, "search_args": search_args})
            return claude

        def settings_with(key):
            return lambda: NotifyServerSettings(search_relay_key=key, bot_url="http://bot:5000")

        self.addCleanup(intel_client._blocked_seen.clear)
        with mock.patch("llm.retrievers.web.tools.search_web", side_effect=search), \
                mock.patch.object(mcp_server, "relay_web_fallback", relay_for), \
                mock.patch.object(mcp_server, "exported_name_parts", lambda: None), \
                mock.patch.object(intel_client, "NotifyServerSettings", settings_with(bot_key)), \
                mock.patch.object(mcp_server, "NotifyServerSettings", settings_with(mcp_key)), \
                mock.patch.object(intel_client, "_clock", lambda: bot_now), \
                mock.patch.object(mcp_server, "_clock", lambda: mcp_now):
            yield searched, relays

    async def test_only_the_bot_can_request_images_and_never_authorizes_a_fallback(self):
        reply, queries = await self._internet("海岸", parts=[], kind="images")
        self.assertIn("error", reply)
        self.assertFalse(queries)
        with mock.patch.object(mcp_server, "_bot_search", wraps=mcp_server._bot_search) as receive:
            outcome, searched, relays = await self._bot_search("海岸", kind="images", ticket="unused", broken=True,
                                                               engines="yahoo", categories="news")
        call = receive.await_args.args[2]
        self.assertEqual((call["browser"], call["ticket"], call["fallback"]), (False, "", False))
        self.assertEqual(searched, [("海岸", {"categories": "images", "time_range": None, "language": None, "engines": None})])
        self.assertEqual((relays, self.browsed), ([], []))
        self.assertEqual(outcome.meta["error"], "timeout")

    async def test_image_links_round_trip_with_a_mark_that_older_servers_reject(self):
        async def search(query, kind, route, record):
            return await intel_client.remote_search_web(query, kind=kind, server=mcp_server.server, record=record, **route)

        hit = dict(title="海岸", url="https://page.example/a", image_url="https://photo.example/1.jpg",
                   thumbnail_url="https://photo.example/s.jpg")
        result = WebRetrievalOutcome([WebResult(**hit, engine="photos", snippet="")], {})
        tools = WebSearchTools(settings=AskAIWebSettings(), screen=mock.AsyncMock(return_value=None), search=search)
        with self._bot_side(), mock.patch("llm.retrievers.web.tools.search_web", return_value=result), \
                mock.patch.object(mcp_server, "_bot_call", wraps=mcp_server._bot_call) as verify:
            self.assertEqual(await tools.search_images("海岸"), [hit])
            raw = verify.call_args.args[0][WEB_CALL_META]
            # 舊版直接驗外層標記，不能把搜圖的關鍵字當一般搜尋送出去。
            self.assertTrue(mcp_server._mark_problem(raw, "海岸", "images"))
            self.assertIsNone(mcp_server._mark_problem(raw["images"], "海岸", "images"))

    async def test_image_titles_are_screened_before_ranking_and_limiting_the_reply(self):
        # 引擎對不存在的主題仍可回滿一頁。先排除離題的，再讓同一張的不同連結只佔一格。
        def hit(title, name, site="gallery"):
            return WebResult(title, f"https://{site}.example/page", "", "photos",
                             image_url=f"https://images.example/{name}")

        query = "ＡＩ 海邊燈塔"
        unrelated = [hit("海邊", f"other{i}") for i in range(20)]
        self.assertEqual(mcp_server._matching_images(query, unrelated), [])
        self.assertEqual(mcp_server._matching_images("！", unrelated), [])
        album = [hit("AI 海邊燈塔", str(i)) for i in range(20)]
        cover = hit("海邊燈塔", "cover", "archive")
        ranked = mcp_server._matching_images(query, [
            *unrelated, hit("海邊燈塔", "0?utm_source=copy", "repost"), *album, cover,
        ])
        self.assertEqual(ranked, [album[0], cover, *album[1:11]])
        # 一字角色名會和後面的字切成一組，標題確實含完整名字時仍可選。
        single = hit("椿立繪", "single")
        self.assertEqual(mcp_server._matching_images("椿", [single]), [single])

    async def test_daily_observations_cross_mcp_without_a_browser_or_paid_ticket(self):
        query = "臺北市 2020-01-01 2020-01-02"
        data = {"station_id": "466920", "values": {"2020-01-01": 13.1}}
        sample = WebRetrievalOutcome([], {"daily_temperature": data}, ["臺北站"])
        with mock.patch("llm.retrievers.web.tools.search_daily_temperature", return_value=sample) as daily, \
                mock.patch.object(mcp_server, "_bot_search", wraps=mcp_server._bot_search) as receive:
            outcome, searches, relays = await self._bot_search(query, kind="daily_temperature", ticket="unused")
        self.assertFalse(receive.await_args.args[2]["browser"])
        self.assertEqual(([], []), (searches, relays))
        self.assertEqual(outcome.meta["daily_temperature"], data)
        self.assertEqual(outcome.answers, ["臺北站"])
        daily.assert_awaited_once_with(query)

    async def _bot_search(self, query="輝達 財報", *, broken=False, empty=False, claude=None, bot_key=KEY, mcp_key=KEY,
                          bot_now=NOW, mcp_now=NOW, **kwargs):
        """bot 那一頭（`remote_search_web`）連這個行程裡的 server。回（結果, SearXNG 收到的, 轉送收到的）。"""
        with self._bot_side(broken=broken, empty=empty, claude=claude, bot_key=bot_key, mcp_key=mcp_key, bot_now=bot_now,
                            mcp_now=mcp_now) as (searched, relays):
            outcome = await intel_client.remote_search_web(query, server=mcp_server.server, **kwargs)
        return outcome, searched, relays

    async def _call_with(self, meta, query="輝達 財報", kind="general"):
        """直接帶這份 `_meta` 叫 `internet_search`（要先進 `_bot_side`）；回 MCP 的結果。"""
        async with intel_client._connect(mcp_server.server, AskAIIntelSettings()) as client:
            return await client.call_tool(INTERNET_SEARCH_TOOL, {"query": query, "kind": kind}, meta=meta)

    async def test_the_bots_search_follows_its_route_and_is_not_screened_again(self):
        blocking = AskAIWebSettings().model_copy(update={"name_check": "block"})
        with mock.patch.object(mcp_server, "AskAIWebSettings", lambda: blocking):
            outcome, searched, relays = await self._bot_search("小乙 生日", categories="news", time_range="day",
                                                               language="zh-TW")
        self.assertEqual(searched, [("小乙 生日", {"categories": "news", "time_range": "day", "language": "zh-TW",
                                                 "engines": None})], "名字片段沒匯出、設定是擋，Hermes 的請求會被擋；bot 的照查")
        self.assertEqual([(hit.url, hit.snippet, hit.published_date) for hit in outcome.results],
                         [("https://n.example/1", "摘要", "2026-12-01")], "回完整的結果")
        self.assertTrue(intel_client.searched(outcome))
        self.assertEqual(relays, [], "沒有號碼牌：不備援")

    async def test_the_bots_search_without_a_ticket_never_falls_back(self):
        outcome, searched, relays = await self._bot_search(broken=True)
        self.assertEqual(len(searched), 1)
        self.assertEqual(relays, [], "沒帶號碼牌的（夜間重搜、狀態面板、備援關著）不照 Hermes 的方式記帳")
        self.assertEqual(outcome.meta["error"], "timeout")
        self.assertNotIn(intel_client.NOT_SEARCHED, outcome.meta, "search-mcp 本身有回")
        self.assertEqual(intel_client.search_failure(outcome), "timeout", "但 SearXNG 壞了，一樣算沒查成")

    async def test_the_bots_ticket_bills_the_claude_fallback_only_when_searxng_is_broken(self):
        asked = []

        async def claude(query, kind):
            asked.append((query, kind))
            return WebRetrievalOutcome(results=[WebResult(title="c", url="https://claude.example/1", snippet="",
                                                          engine="claude", published_date="2026-11-26")],
                                       answers=["重點"], meta={"source": "claude", "error": None})

        record = {}
        outcome, searched, relays = await self._bot_search(broken=True, claude=claude, kind="news", ticket="t-123",
                                                           record=record)
        self.assertEqual(len(searched), 1, "先查 SearXNG，壞了才備援")
        self.assertEqual(relays, [{"ticket": "t-123", "search_args": None}], "照號碼牌記帳，不帶 Hermes 認工作用的原始參數")
        self.assertEqual(asked, [("輝達 財報", "news")])
        self.assertEqual((["https://claude.example/1"], ["重點"], "claude"),
                         ([hit.url for hit in outcome.results], outcome.answers, outcome.meta["source"]))
        self.assertEqual(record, {"fallback_reason": "timeout", "fallback_used": True, "fallback_source": "claude",
                                  "fallback_urls": ["https://claude.example/1"]}, "備援的經過交回 bot 的呼叫紀錄")
        asked.clear()
        outcome, _searched, _relays = await self._bot_search(claude=claude, ticket="t-123")
        self.assertEqual((asked, outcome.results[0].url), ([], "https://n.example/1"), "SearXNG 查得到就不用備援")
        no_fallback = web_call("輝達 財報", "general", {}, key=KEY, at=NOW, ticket="t-123", fallback=False)
        with self._bot_side(broken=True, claude=claude) as (_searched, relays):
            reply = (await self._call_with({WEB_CALL_META: no_fallback})).structured_content
        self.assertEqual((asked, relays, reply["meta"]["error"]), ([], [], "timeout"), "標記說不要備援：有號碼牌也不接")

    @staticmethod
    def _from_the_browser():
        return WebRetrievalOutcome(results=[WebResult(title="b", url="https://b.example/1", snippet="瀏覽器取到的",
                                                      engine="duckduckgo", published_date=None)],
                                   meta={"error": None, "source": "browser", "engine": "duckduckgo"})

    async def test_the_bots_search_tries_the_browser_before_claude_and_brings_its_state_back(self):
        asked = []

        async def claude(query, kind):
            asked.append((query, kind))
            return WebRetrievalOutcome(results=[], answers=["重點"], meta={"source": "claude", "error": None})

        self.browser_found = self._from_the_browser()
        self.browser_layer = {"mode": "on", "used": 4, "limit": 60, "problem": "",
                              "engines": {"bing": {"label": "Bing", "used": 1, "limit": 25, "disabled_for": 0,
                                                   "reason": "", "since": 0}}}
        record = {}
        outcome, searched, _relays = await self._bot_search(broken=True, claude=claude, ticket="t-1", record=record)

        route = {"categories": None, "time_range": None, "language": None, "engines": None}
        self.assertEqual((len(searched), self.browsed), (1, [("輝達 財報", route)]), "先查 SearXNG，壞了問瀏覽器備援")
        self.assertEqual(([hit.url for hit in outcome.results], asked), (["https://b.example/1"], []),
                         "瀏覽器有結果就不叫 Claude 網搜（有號碼牌也一樣）")
        self.assertEqual(record, {"fallback_reason": "timeout", "fallback_used": True, "fallback_source": "browser"},
                         "呼叫紀錄標出是瀏覽器；沒有 Claude 的來源網址")
        self.assertTrue(intel_client.searched(outcome), "查過了、有結果")
        seen = intel_client.last_browser_status()
        self.assertEqual((seen["mode"], seen["used"], seen["limit"], seen["engines"]["bing"]["label"]),
                         ("on", 4, 60, "Bing"), "那一層的現況跟著回來，狀態面板讀它")

        self.browsed.clear()
        outcome, _searched, _relays = await self._bot_search(empty=True, categories="news", time_range="day")
        self.assertEqual(self.browsed, [("輝達 財報", {**route, "categories": "news", "time_range": "day"})],
                         "SearXNG 正常回 0 筆也問；不用號碼牌；路由原樣交過去")
        self.assertEqual(outcome.results[0].url, "https://b.example/1")

        self.browsed.clear()
        outcome, _searched, _relays = await self._bot_search()
        self.assertEqual((self.browsed, outcome.results[0].url), ([], "https://n.example/1"), "SearXNG 查得到就不問")

        self.browser_found = None
        outcome, _searched, _relays = await self._bot_search(broken=True, claude=claude, ticket="t-1")
        self.assertEqual((asked, outcome.answers), ([("輝達 財報", "general")], ["重點"]), "瀏覽器沒有：照舊輪到 Claude 網搜")

    async def test_a_search_counts_as_done_once_the_browser_found_something_and_not_before(self):
        """不帶號碼牌的呼叫（夜間重搜、早上新聞）：SearXNG 沒查到就由瀏覽器接手，它有結果就是查過了；它也沒有時，
        SearXNG 壞了的那次才算沒查成，SearXNG 正常回 0 筆的是查過了、沒有。"""
        self.browser_found = self._from_the_browser()
        for label, how in (("SearXNG 壞了", dict(broken=True)), ("SearXNG 回 0 筆", dict(empty=True)),
                           ("早上的新聞、SearXNG 壞了", dict(broken=True, categories="news", time_range="day"))):
            with self.subTest(label):
                self.browsed.clear()
                outcome, _searched, relays = await self._bot_search(**how)
                self.assertEqual((len(self.browsed), relays), (1, []), "沒有號碼牌也走瀏覽器；不接 Claude 網搜")
                self.assertIsNone(intel_client.search_failure(outcome), "瀏覽器有結果：查過了")
                self.assertEqual(outcome.results[0].url, "https://b.example/1")

        self.browser_found = None
        self.browsed.clear()
        outcome, _searched, _relays = await self._bot_search(broken=True)
        self.assertEqual((len(self.browsed), intel_client.search_failure(outcome)), (1, "timeout"),
                         "SearXNG 壞了、瀏覽器也沒有：才算沒查成")
        outcome, _searched, _relays = await self._bot_search(empty=True)
        self.assertEqual((len(self.browsed), intel_client.searched(outcome), outcome.results), (2, True, []),
                         "SearXNG 正常回 0 筆、瀏覽器也沒有：查過了、沒有")

    async def test_with_the_switch_off_a_search_goes_exactly_as_it_did_without_the_browser_layer(self):
        """開關關著：search-mcp 交進去的是真的 `browser_search.search`，它不開任何頁面、回沒有；SearXNG 壞了還是沒查成、
        回 0 筆還是查過了沒有、有號碼牌還是接 Claude 網搜。"""
        opened, asked = [], []

        async def open_page(url, script, settings):
            opened.append(url)
            return mcp_server.browser_search.OpenedPage(200, {"rows": [], "nothing": True})

        async def resolve(host):        # 瀏覽器服務的位址在被擋的子網裡：開關要是沒擋住，就會走到開頁那一步
            return ["172.20.0.5"]

        async def claude(query, kind):
            asked.append((query, kind))
            return WebRetrievalOutcome(results=[], answers=["重點"], meta={"source": "claude", "error": None})

        off = SimpleNamespace(web_browser_fallback_mode="off")
        record = {}
        mcp_server.browser_search.reset()
        self.addCleanup(mcp_server.browser_search.reset)
        with mock.patch.object(mcp_server.browser_search, "search", REAL_BROWSER_SEARCH), \
                mock.patch.object(mcp_server.browser_search, "_open_page", open_page), \
                mock.patch.object(mcp_server.browser_search, "_resolve", resolve), \
                mock.patch.object(mcp_server.browser_search, "SEARCH_SETTINGS", NET), \
                mock.patch.object(mcp_server.browser_search.switches, "current", lambda: off):
            broken, _searched, _relays = await self._bot_search(broken=True)
            empty, _searched, _relays = await self._bot_search(empty=True, categories="news", time_range="day")
            paid, _searched, _relays = await self._bot_search(broken=True, claude=claude, ticket="t-1", record=record)

        self.assertEqual(opened, [], "沒有請瀏覽器開任何頁面")
        self.assertEqual(intel_client.search_failure(broken), "timeout", "SearXNG 壞了：沒查成")
        self.assertEqual((intel_client.searched(empty), empty.results), (True, []), "正常回 0 筆：查過了、沒有")
        self.assertEqual((asked, paid.answers), ([("輝達 財報", "general")], ["重點"]), "有號碼牌：照舊接 Claude 網搜")
        self.assertEqual(record, {"fallback_reason": "timeout", "fallback_used": True, "fallback_source": "claude",
                                  "fallback_urls": []}, "呼叫紀錄也跟沒有這一層時一樣")

    async def test_a_bot_search_marked_no_browser_never_asks_it(self):
        self.browser_found = self._from_the_browser()
        outcome, _searched, _relays = await self._bot_search(broken=True, browser=False)
        self.assertEqual(self.browsed, [], "狀態面板的重測：要看的是 SearXNG 本身")
        self.assertEqual(intel_client.search_failure(outcome), "timeout")
        self.assertIsNotNone(intel_client.last_browser_status(), "那一層的現況照樣帶回來")

    async def test_hermes_searches_go_through_the_browser_too(self):
        self.browser_found = self._from_the_browser()

        async def nothing(q, **kwargs):
            return WebRetrievalOutcome(results=[], meta={"error": None, "engines": "yahoo"})

        with mock.patch("llm.retrievers.web.tools.search_web", side_effect=nothing), \
                mock.patch.object(mcp_server, "exported_name_parts", lambda: []):
            result = await mcp_server.server.call_tool(INTERNET_SEARCH_TOOL, {"query": "輪椅角 意思"})
        self.assertEqual(self.browsed, [("輪椅角 意思", {"categories": None, "time_range": None, "language": None,
                                                    "engines": None})])
        self.assertEqual(result.structured_content["results"][0]["url"], "https://b.example/1")
        self.assertNotIn("browser", result.structured_content, "給模型的那份不帶那一層的現況")

    async def test_a_mark_that_fails_the_key_check_does_nothing_at_all(self):
        """標記沒過驗證：不查、不清暫避表、不落到 Hermes 那條；bot 那一頭看到的是沒查成。"""
        route = {"categories": "news", "time_range": None, "language": None, "engines": None}
        good = web_call("輝達 財報", "general", route, key=KEY, at=NOW, reset_blocked=True)
        cases = {
            "search-mcp 這邊沒設金鑰": (dict(mcp_key=""), good),
            "兩邊都沒設金鑰（憑證是拿空的金鑰算的）": (dict(mcp_key=""), web_call("輝達 財報", "general", route, key="", at=NOW,
                                                                    reset_blocked=True)),
            "沒帶送出的時刻": ({}, {name: value for name, value in good.items() if name != "at"}),
            "送出的時刻被改掉（憑證是原本那個時刻的）": ({}, dict(good, at=NOW + 30)),
            "送出的時刻太舊（憑證是對的）": (dict(mcp_now=NOW + 61), good),
            "兩邊的金鑰不一樣": (dict(mcp_key="另一把假的金鑰"), good),
            "沒帶憑證": ({}, {name: value for name, value in good.items() if name != "proof"}),
            "憑證不是字串": ({}, dict(good, proof=123)),
            "憑證是別的內容的（改了路由）": ({}, dict(good, route=dict(route, engines="yahoo"))),
            "憑證是別的內容的（加了號碼牌）": ({}, dict(good, ticket="t-9", fallback=True)),
            "憑證是別的內容的（改成不走瀏覽器備援）": ({}, dict(good, browser=False)),
            "憑證是別的內容的（原本不走、改成要走）": ({}, dict(web_call("輝達 財報", "general", route, key=KEY, at=NOW,
                                                               browser=False), browser=True)),
            "整個標記不是字典": ({}, "t-123"),
            "內容讀不懂（號碼牌不是字串）": ({}, dict(good, ticket=5)),
        }
        self.addCleanup(searxng._blocked_until.clear)
        for label, (keys, mark) in cases.items():
            searxng._blocked_until["duckduckgo"] = time.monotonic() + 600
            with self.subTest(label), self._bot_side(**keys) as (searched, relays), \
                    self.assertLogs(mcp_server.logger, "WARNING") as logs:
                result = await self._call_with({WEB_CALL_META: mark})
                self.assertTrue(result.is_error)
                self.assertEqual((searched, relays), ([], []), "沒查，也沒落到 Hermes 那條（它會照原始參數準備備援）")
                self.assertEqual(self.browsed, [], "也不問瀏覽器備援")
                self.assertIn("duckduckgo", searxng.blocked_engines(), "要求清暫避表也不照做")
                said = "".join(logs.output) + "".join(getattr(part, "text", "") for part in result.content or [])
                self.assertNotIn(KEY, said)
                self.assertNotIn(good["proof"], said, "金鑰與憑證都不進 log 與回給對方的錯誤")
        with self.assertLogs("llm.retrievers.intel.client", "WARNING"), self.assertLogs(mcp_server.logger, "WARNING"):
            outcome, searched, _relays = await self._bot_search(mcp_key="另一把假的金鑰")
        self.assertEqual(searched, [])
        self.assertIn(intel_client.NOT_SEARCHED, outcome.meta, "bot 那一頭看到的是沒查成")

    async def test_a_mark_is_only_good_around_the_moment_it_was_sent(self):
        """憑證對了還要看送出的時刻：跟 search-mcp 的時鐘差太多就不收，被看到的請求隔一陣子重送不了。"""
        from sys_settings.search_settings import WEB_CALL_MAX_AGE_SECONDS as limit

        refused = {"過期（送出後才到）": dict(mcp_now=NOW + limit + 1), "來自太遠的未來": dict(mcp_now=NOW - limit - 1)}
        for label, clocks in refused.items():
            with self.subTest(label), self.assertLogs("llm.retrievers.intel.client", "WARNING"), \
                    self.assertLogs(mcp_server.logger, "WARNING") as logs:
                outcome, searched, _relays = await self._bot_search(**clocks)
                self.assertEqual(searched, [])
                self.assertIn(intel_client.NOT_SEARCHED, outcome.meta)
                self.assertIn(f"差 {limit + 1} 秒", "".join(logs.output), "原因另列一種，看得出是時刻、不是金鑰")
        accepted = {"剛好在容許值（晚到）": dict(mcp_now=NOW + limit), "剛好在容許值（bot 的鐘快一點）": dict(mcp_now=NOW - limit),
                    "bot 的鐘帶小數": dict(bot_now=NOW + 0.9, mcp_now=NOW + 0.2)}
        for label, clocks in accepted.items():
            with self.subTest(label):
                outcome, searched, _relays = await self._bot_search(**clocks)
                self.assertEqual(len(searched), 1)
                self.assertTrue(intel_client.searched(outcome))

    async def test_the_shared_key_itself_never_leaves_the_bot_or_reaches_any_log(self):
        """送出去的是用金鑰算的憑證。MCP 套件在 DEBUG 會把整個請求寫進 log，所以把每個 logger 開到 DEBUG 看。"""
        import httpx2
        from mcp.client.streamable_http import streamable_http_client

        seen: list[str] = []

        class Keep(logging.Handler):
            def emit(self, record):
                seen.append(record.getMessage())

        keep = Keep(level=logging.DEBUG)
        names = [name for name in logging.root.manager.loggerDict if name.split(".")[0] in ("mcp", "httpx2", "llm")]
        for name in ("", *names):
            target = logging.getLogger(name)
            self.addCleanup(target.setLevel, target.level)
            self.addCleanup(target.removeHandler, keep)
            target.setLevel(logging.DEBUG)
            target.addHandler(keep)

        app = mcp_server.server.streamable_http_app(**{k: v for k, v in mcp_server.http_options().items()
                                                         if k != "host"})

        def connect(target, settings, *, timeout=None):
            http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))
            return intel_client.Client(streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http))

        record = {}
        async with app.router.lifespan_context(app):
            with mock.patch.object(intel_client, "_connect", connect):
                outcome, searched, _relays = await self._bot_search("颱風", categories="news", ticket="t-1", record=record)
        self.assertEqual(len(searched), 1, "經串流 HTTP 的傳輸也驗得過")
        self.assertTrue(any("tools/call" in line for line in seen), "真的記到了請求的內容，這個檢查才有意義")
        self.assertNotIn(KEY, "".join(seen))
        self.assertNotIn(KEY, repr((outcome, record)), "也不在回傳與呼叫紀錄裡")

    async def test_a_ticket_in_the_other_bot_versions_field_is_refused(self):
        """兩邊的程式版本不一樣（bot 還帶著另一種號碼牌欄位）：回錯、請重啟 bot，不當成 Hermes 的請求重查與記帳。"""
        with self._bot_side(broken=True) as (searched, relays), self.assertLogs(mcp_server.logger, "WARNING"):
            result = await self._call_with({WEB_TICKET_META: "t-123"})
        self.assertTrue(result.is_error)
        self.assertIn("重啟 discord-bot", "".join(getattr(part, "text", "") for part in result.content or []))
        self.assertEqual((searched, relays), ([], []), "不查 SearXNG，也不照 Hermes 的方式準備備援")

    async def test_the_bots_mark_survives_the_http_transport(self):
        # 其他幾則直接連同一個行程裡的 server；這一則經串流 HTTP 的傳輸（標記是 `_meta` 裡的一個字典，要序列化得過去）
        import httpx2
        from mcp.client.streamable_http import streamable_http_client

        app = mcp_server.server.streamable_http_app(**{k: v for k, v in mcp_server.http_options().items()
                                                         if k != "host"})

        def connect(target, settings, *, timeout=None):
            http = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app))
            return intel_client.Client(streamable_http_client("http://127.0.0.1:8765/mcp", http_client=http))

        async with app.router.lifespan_context(app):
            with mock.patch.object(intel_client, "_connect", connect):
                outcome, searched, relays = await self._bot_search("颱風", categories="news", time_range="day")
        self.assertEqual(searched, [("颱風", {"categories": "news", "time_range": "day", "language": None,
                                             "engines": None})])
        self.assertEqual((outcome.results[0].url, relays), ("https://n.example/1", []))

    async def test_the_bot_sees_and_clears_the_blocked_engines_of_this_process(self):
        self.addCleanup(searxng._blocked_until.clear)
        searxng._blocked_until["duckduckgo"] = time.monotonic() + 600
        started = time.time()
        outcome, _searched, _relays = await self._bot_search()
        seen_at, until = intel_client.last_blocked_engines()
        self.assertNotIn("cleared_engines", outcome.meta)
        self.assertGreaterEqual(seen_at, started)
        self.assertAlmostEqual(until["duckduckgo"], started + 600, delta=30)
        outcome, _searched, _relays = await self._bot_search(reset_blocked=True)
        self.assertEqual(outcome.meta["cleared_engines"], ["duckduckgo"])
        self.assertEqual(searxng.blocked_engines(), {}, "清的是 search-mcp 這個行程的那份")
        self.assertEqual(intel_client.last_blocked_engines()[1], {})

    async def test_source_choices_come_from_the_registry(self):
        tools = {t.name: t for t in await mcp_server.server.list_tools()}
        schema = tools["search"].input_schema
        self.assertIn(list(SOURCES), _find_enums(schema["properties"]["sources"]))

    async def test_search_results_are_labeled_with_source_and_link(self):
        """每筆標來源、是否官方、連結：模型才分得開官方與玩家的說法，也附得出連結。"""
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
        """原因要送回模型：看得懂哪裡錯，它才會改參數重試。"""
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

        # 搜尋端另外接查詢字，見 test_search_rerank
        self.assertEqual(len(stub.queries), 2)
        self.assertTrue(stub.queries[0].startswith(normalize("演唱會在哪裡辦？")))
        self.assertEqual(stub.queries[1], normalize("桃園會展中心"))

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
        # 最後一個開頭像本機位址、其實是外面的網域：不能只比前綴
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
        # 停機時還開著的連線最多等這麼久：MCP 客戶端一直連著，沒上限會等到 Docker 10 秒後強制砍掉
        self.assertEqual(config.timeout_graceful_shutdown, SEARCH_SETTINGS.mcp_shutdown_grace_seconds)
        self.assertGreater(SEARCH_SETTINGS.mcp_shutdown_grace_seconds, 0)
        self.assertFalse(config.proxy_headers, "來源位址看連線的對方，不讀對方自己寫的轉送標頭")
        self.addCleanup(mcp_server._blocked_logged.clear)
        with self.assertLogs(mcp_server.logger, "WARNING"):
            sent = self._through(config.app, {"type": "http", "client": ("172.20.0.7", 40000), "headers": []})
        self.assertEqual(sent[0]["status"], 403, "交給 uvicorn 的是包過擋板的應用")

    @staticmethod
    def _through(app, scope):
        """把一個請求交給 ASGI 應用，回它送出的訊息。"""
        sent = []

        async def send(message):
            sent.append(message)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        asyncio.run(app(scope, receive, send))
        return sent

    def test_which_sources_are_refused(self):
        with mock.patch.object(mcp_server.browser_search, "SEARCH_SETTINGS", NET):
            for client in (("172.20.0.2", 51234), ("172.20.0.7", 51234), ["172.20.255.1", 1], ("::ffff:172.20.0.7", 1)):
                self.assertEqual(mcp_server.blocked_source(client), "來源是瀏覽器那張網路上的容器", client)
            for client in (None, (), ("", 1), ("camofox", 1), "172.18.0.4"):
                self.assertEqual(mcp_server.blocked_source(client), "認不出來源位址", client)
            for client in (("172.20.0.1", 40000), ("::ffff:172.20.0.1", 40000)):
                self.assertIsNone(mcp_server.blocked_source(client),
                                  f"{client}：那張網路的閘道位址，主機的流量從那一側進來時就是它，放行")
            for client in (("172.18.0.4", 40000), ("172.18.0.1", 1), ("172.19.0.1", 1), ("127.0.0.1", 1), ("172.21.0.2", 1)):
                self.assertIsNone(mcp_server.blocked_source(client), client)
        defaults = SearchSettings()
        self.assertEqual((defaults.mcp_blocked_subnets, defaults.mcp_allowed_gateways), (("172.20.0.0/16",), ("172.20.0.1",)),
                         "跟 docker-compose 的 browser-net 是同一段子網、同一個閘道（改的時候兩邊一起改）")

    def test_the_guard_on_settings_that_cannot_be_read_or_do_not_fit(self):
        reached = []

        async def app(scope, receive, send):
            reached.append(scope["client"][0])

        for label, settings in {
                "子網讀不懂": SimpleNamespace(mcp_blocked_subnets=("不是子網",), mcp_allowed_gateways=("172.20.0.1",)),
                "閘道讀不懂": SimpleNamespace(mcp_blocked_subnets=("172.20.0.0/16",), mcp_allowed_gateways=("閘道",)),
                "子網讀不懂、沒放行任何位址": SimpleNamespace(mcp_blocked_subnets=("不是子網",), mcp_allowed_gateways=())}.items():
            with self.subTest(label), mock.patch.object(mcp_server.browser_search, "SEARCH_SETTINGS", settings), \
                    self.assertRaises(ValueError):
                mcp_server.source_guard(app)        # 每個來源都判不了、會全部被擋：一開始就起不來

        # 讀得懂但對不上（子網改了、放行的閘道沒跟著改）：照常啟動、講一聲，那段子網照擋，放行的位址沒作用
        moved = SimpleNamespace(mcp_blocked_subnets=("172.22.0.0/16",), mcp_allowed_gateways=("172.20.0.1",))
        self.addCleanup(mcp_server._blocked_logged.clear)
        with mock.patch.object(mcp_server.browser_search, "SEARCH_SETTINGS", moved):
            with self.assertLogs(mcp_server.logger, "ERROR") as logs:
                guarded = mcp_server.source_guard(app)
            self.assertIn("對不上", "".join(logs.output))
            with self.assertLogs(mcp_server.logger, "WARNING"):
                for source in ("172.22.0.2", "172.22.0.1"):
                    self.assertEqual(self._through(guarded, {"type": "http", "client": (source, 1)})[0]["status"], 403)
            self._through(guarded, {"type": "http", "client": ("172.18.0.4", 1)})
        self.assertEqual(reached, ["172.18.0.4"])
        with mock.patch.object(mcp_server.browser_search, "SEARCH_SETTINGS", NET), \
                self.assertNoLogs(mcp_server.logger, "ERROR"):
            mcp_server.source_guard(app)

    def test_the_guard_answers_403_before_the_app_sees_the_request(self):
        reached = []

        async def app(scope, receive, send):
            reached.append(scope["type"])

        guarded = mcp_server.source_guard(app)
        self.addCleanup(mcp_server._blocked_logged.clear)
        mcp_server._blocked_logged.clear()
        browser_page = {"type": "http", "client": ("172.20.0.7", 40000),
                        "headers": [(b"x-forwarded-for", b"172.18.0.4"), (b"host", b"search-mcp:8765")]}
        with self.assertLogs(mcp_server.logger, "WARNING") as logs:
            sent = self._through(guarded, browser_page)
        self.assertEqual(reached, [], "裡面的應用（MCP）沒看到這個請求")
        self.assertEqual([(m["type"], m.get("status")) for m in sent],
                         [("http.response.start", 403), ("http.response.body", None)])
        self.assertIn("172.20.0.7", "".join(logs.output))
        with self.assertNoLogs(mcp_server.logger, "WARNING"):
            self._through(guarded, browser_page)
        self.assertEqual(reached, [], "同一個來源一直打：照擋，log 不跟著洗")
        self.assertEqual(self._through(guarded, {"type": "websocket", "client": ("172.20.0.7", 40001)}),
                         [{"type": "websocket.close", "code": 1008}])
        with self.assertLogs(mcp_server.logger, "WARNING"):
            self._through(guarded, {"type": "http", "client": None})
        self.assertEqual(reached, [], "認不出來源的也不收")

        self._through(guarded, {"type": "http", "client": ("172.18.0.4", 40000)})
        self._through(guarded, {"type": "http", "client": ("172.18.0.1", 40000)})
        self._through(guarded, {"type": "http", "client": ("172.20.0.1", 40000)})
        self._through(guarded, {"type": "lifespan"})
        self.assertEqual(reached, ["http", "http", "http", "lifespan"],
                         "bot、主機（不管從 discord-net 還是瀏覽器那張網路的閘道進來）照常；啟動與停止的事件原樣交進去")

    def test_a_browser_page_cannot_reach_the_tools_over_http(self):
        from starlette.testclient import TestClient

        options = mcp_server.http_options()
        options.pop("host")
        headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
        port = SEARCH_SETTINGS.mcp_port
        self.addCleanup(mcp_server._blocked_logged.clear)
        # bot、主機走 discord-net 的閘道、主機走瀏覽器那張網路的閘道、瀏覽器容器
        for source, ok in (("172.18.0.4", True), ("172.18.0.1", True), ("172.20.0.1", True), ("172.20.0.2", False)):
            with self.subTest(source=source):
                app = mcp_server.source_guard(mcp_server.server.streamable_http_app(**options))
                with TestClient(app, base_url=f"http://search-mcp:{port}", client=(source, 50000)) as client:
                    response = client.post("/mcp", json=_INITIALIZE, headers=headers)
                self.assertEqual(response.status_code, 200 if ok else 403, response.text[:200])

    def test_stdio_mode_does_not_start_background_work(self):
        with mock.patch("utils.logger_config.configure_logging"), \
                mock.patch.object(mcp_server.server, "run") as run, \
                mock.patch("services.search.background.start_in_background") as background:
            mcp_server.main([])

        run.assert_called_once_with("stdio")
        background.assert_not_called()



# 一般網頁的樣子：內文在 <main> 裡，外面有選單、導覽、廣告、頁尾，裡面夾著表單按鈕與側欄
PAGE = """<html><head><meta charset="utf-8"><title>鳴潮 3.8 版本  前瞻</title><style>.a{color:red}</style>
<script>alert("x")</script></head><body>
<header>網站選單 首頁 論壇</header><nav>導覽 上一頁</nav><div class="ad">熱門推薦 廣告</div>
<main><article><header><h1>3.8 版本前瞻</h1><p>2026-11-20</p></header>
<p>新角色　莉莉   登場</p><table><tr><td>卡池</td><td>11/20</td></tr></table>
<form><button>按讚</button></form><aside>相關文章</aside></article></main>
<footer>版權所有</footer></body></html>"""


class FakeSession:
    """代替 public_only_session 開的連線：只要能 async with，抓取由假的 fetch 接手。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class ReadWebpageTests(unittest.IsolatedAsyncioTestCase):
    """讀網頁（`read_webpage`）：只走 safe_fetch 與 public_only_session。表格按列保留，不用截斷的數字當佐證。"""

    def setUp(self):
        self.fetched = []
        self.reply = Fetched(PAGE.encode("utf-8"), status=200, content_type="text/html; charset=utf-8",
                             final_url="https://forum.gamer.com.tw/C.php?bsn=74934&snA=1")
        self.session = FakeSession()

        async def fake_fetch(session, url, **kwargs):
            self.fetched.append((session, url, kwargs))
            return self.reply

        from services.search import sources as sources_module
        from services.search import text as text_module
        # 巴哈的網址會先讀 scraper 資料庫存的那份（另一組測）：這組測上網讀，不碰正式的資料庫
        for patcher in (mock.patch.object(text_module, "fetch", side_effect=fake_fetch),
                        mock.patch.object(sources_module, "stored_page", return_value=None),
                        mock.patch.object(mcp_server, "public_only_session", lambda: self.session),
                        mock.patch.object(mcp_server, "exported_name_parts", lambda: ["小乙"])):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def read(self, url="https://forum.gamer.com.tw/C.php?bsn=74934&snA=1"):
        return (await mcp_server.server.call_tool(READ_WEBPAGE_TOOL, {"url": url})).structured_content

    async def test_reads_the_main_text_through_the_safe_fetch(self):
        with self.assertLogs(mcp_server.logger, "INFO"):
            page = await self.read("https://gamer.com.tw/r")   # 會轉址：回的網址要是 setUp 裡的 final_url
        self.assertEqual((page["url"], page["title"], page["truncated"]),
                         ("https://forum.gamer.com.tw/C.php?bsn=74934&snA=1", "鳴潮 3.8 版本 前瞻", False))
        self.assertEqual(page["text"], "3.8 版本前瞻\n2026-11-20\n新角色 莉莉 登場\n|卡池|11/20|")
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
            # 抓不到的（沒有 data）才記一行 INFO；拿到了卻不是網頁的不記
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

    async def test_html_table_preserves_columns_and_omits_hidden_controls(self):
        html = ("<main>逐日觀測<table><tr><th>日期</th><th>均溫<br>°C</th><th>說明</th></tr>"
                "<tr><td>12/21</td><td>1<b>8</b>.5<script>假資料</script></td><td></td></tr>"
                "<tr><td>12/22</td><td><button>9</button></td><td>缺值|待補</td></tr></table></main>")
        self.reply = Fetched(html.encode(), content_type="text/html")
        with self.assertLogs(mcp_server.logger, "INFO"):
            page = await self.read()
        self.assertEqual(page["text"], "逐日觀測\n|日期|均溫 °C|說明|\n|12/21|18.5||\n|12/22||缺值｜待補|")

    async def test_csv_uses_the_same_rows_for_quoted_cells_and_local_encodings(self):
        data = '日期,均溫,說明\r\n12/21,18.5,"早,晚\r\n有雨"\r\n12/22,,無\r\n'
        for media, charset in (("text/csv", "utf-8-sig"), ("text/csv", "utf-16"),
                               ("application/csv; charset=Big5", "big5")):
            self.reply = Fetched(data.encode(charset), content_type=media)
            with self.subTest(media=media), self.assertLogs(mcp_server.logger, "INFO"):
                page = await self.read()
                self.assertEqual(page["text"], "|日期|均溫|說明|\n|12/21|18.5|早,晚 有雨|\n|12/22||無|")
                self.assertFalse(page["truncated"])

    async def test_csv_does_not_follow_links_or_guess_bad_records(self):
        self.reply = Fetched(b'1,"=HYPERLINK(""https://example.org"")"', content_type="text/csv")
        with self.assertLogs(mcp_server.logger, "INFO"):
            page = await self.read("https://example.com/test.csv")
        self.assertEqual(page["text"], '|1|=HYPERLINK("https://example.org")|')
        self.assertEqual(len(self.fetched), 1, "儲存格的公式只保留文字，不另開網址")
        for data in (b'1,2\n3,"4', b"1,2\x00,3", b"x" * 200_000):
            with self.subTest(size=len(data)):
                self.assertEqual(page_text(data, "text/csv"), ("", ""))
        self.reply = Fetched(b"1,2", content_type="application/octet-stream")
        with self.assertRaises(ToolError):
            await self.read("https://example.com/test.csv")

    def test_html_spans_do_not_duplicate_values_or_alter_article_indexing(self):
        html = '<table><tr><td colspan="999999999">說明</td><td>12</td></tr></table>'
        self.assertEqual(page_text(html.encode())[1], "|說明（合併格）|12|")
        self.assertEqual(html_to_text(html), "說明12")

    async def test_character_limit_never_shortens_a_number_in_the_last_row(self):
        self.reply = Fetched(b"x,t\n1,10\n2,19.5", content_type="text/csv")
        complete = "|x|t|\n|1|10|"
        for limit in (len(complete), len(complete) + 6):
            with self.subTest(limit=limit), mock.patch.object(mcp_server, "SEARCH_SETTINGS",
                    SearchSettings(webpage_max_chars=limit)), self.assertLogs(mcp_server.logger, "INFO"):
                page = await self.read()
                self.assertEqual((page["text"], page["truncated"]), (complete, True))

    async def test_byte_limit_rejects_partial_rows_even_when_text_is_short(self):
        # 網頁解析器會自動補齊缺的結尾。CSV 引號內也可以換行，不能只憑換行認定已讀完整列。
        for media, data in (("text/html", b"<table><tr><td>x</td><td>t</td></tr><tr><td>1</td><td>19."),
                            ("text/csv", b"x,t\n1,19."), ("text/csv", b'x,t\n1,"19\n.')):
            self.reply = Fetched(data, content_type=media)
            with self.subTest(data=data), mock.patch.object(mcp_server, "SEARCH_SETTINGS",
                    SearchSettings(webpage_max_bytes=len(data))), self.assertLogs(mcp_server.logger, "INFO"):
                page = await self.read()
                self.assertEqual((page["text"], page["truncated"]), ("|x|t|", True))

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


#: 維基的 `action=parse` 回的條目 HTML：樣式要拿掉、資訊框保留欄位對應
ARTICLE = ('<div class="mw-content-ltr mw-parser-output" lang="zh-Hant-TW"><style>.infobox{color:red}</style>'
           '<table class="infobox"><tr><th>開發商</th><td>庫洛遊戲</td></tr></table>\n'
           '<p><b>鳴潮</b>是一款開放世界動作遊戲。</p>\n<h2>角色</h2><p>漂泊者是主角。</p></div>')
ARTICLE_TEXT = "|開發商|庫洛遊戲|\n鳴潮是一款開放世界動作遊戲。\n角色\n漂泊者是主角。"
CONTACT = "https://github.com/jjasoncool/"


def parse_reply(html=ARTICLE, title="鸣潮", displaytitle='<span class="mw-page-title-main">鳴潮</span>') -> bytes:
    """照真的回應的欄位順序（title、pageid、redirects、text、displaytitle）與緊湊寫法組一份 `action=parse` 的回應。"""
    return json.dumps({"parse": {"title": title, "pageid": 8310627, "redirects": [], "text": html,
                                 "displaytitle": displaytitle}}, ensure_ascii=False, separators=(",", ":")).encode()


def api_reply(body) -> Fetched:
    data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode()
    return Fetched(data, status=200, content_type="application/json; charset=utf-8",
                   final_url="https://zh.wikipedia.org/w/api.php?action=parse")


def api_query(url: str) -> tuple[str, dict]:
    """api.php 的網址 →（主機與路徑, 參數）。"""
    parts = urlsplit(url)
    return parts.netloc + parts.path, {k: v[-1] for k, v in parse_qs(parts.query).items()}


class WikiApiTests(unittest.IsolatedAsyncioTestCase):
    """維基百科、萌娘百科、Fandom 的條目改讀 MediaWiki API（`services.search.text.wiki_api`／`read_page`）。"""

    def setUp(self):
        from services.search import text as text_module

        self.text = text_module
        self.fetched = []
        self.reply = api_reply(parse_reply())

        async def fake_fetch(session, url, **kwargs):
            self.fetched.append((url, kwargs))
            return self.reply

        for patcher in (mock.patch.object(text_module, "fetch", side_effect=fake_fetch),
                        mock.patch.object(mcp_server, "public_only_session", FakeSession),
                        mock.patch.object(mcp_server, "exported_name_parts", lambda: [])):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def read(self, url, settings=None):
        return await self.text.read_page(object(), url, settings=settings)

    def test_article_urls_map_to_their_sites_api(self):
        wiki = "zh.wikipedia.org/w/api.php"
        cases = {
            # 百分比編碼解開、# 後面不看；沒指定變體讀台灣正體
            "https://zh.wikipedia.org/wiki/%E9%B3%B4%E6%BD%AE#角色": (wiki, {"page": "鳴潮", "variant": "zh-tw"}),
            # 手機版改打一般版的 API；變體照網址；_ 當空白
            "https://zh.m.wikipedia.org/zh-hant/鳴潮_(遊戲)": (wiki, {"page": "鳴潮 (遊戲)", "variant": "zh-hant"}),
            "https://zh.wikipedia.org/w/index.php?title=鳴潮&variant=zh-hk": (wiki, {"page": "鳴潮", "variant": "zh-hk"}),
            "https://zh.wikipedia.org/w/index.php?curid=8310627": (wiki, {"pageid": "8310627"}),
            "https://zh.wikipedia.org/w/index.php?title=鳴潮&oldid=55": (wiki, {"oldid": "55"}),
            # 路徑裡的 + 是字（查詢字串裡的才是空白）；英文版不帶變體
            "https://en.wikipedia.org/wiki/C%2B%2B": ("en.wikipedia.org/w/api.php", {"page": "C++", "variant": None}),
            "https://wutheringwaves.fandom.com/wiki/Rover": ("wutheringwaves.fandom.com/api.php",
                                                             {"page": "Rover", "variant": None}),
            "https://wutheringwaves.fandom.com/zh/wiki/漂泊者": ("wutheringwaves.fandom.com/zh/api.php",
                                                             {"page": "漂泊者", "variant": "zh-tw"}),
            "https://genshin.fandom.com/pt-br/index.php?title=Paimon": ("genshin.fandom.com/pt-br/api.php",
                                                                        {"page": "Paimon"}),
        }
        for url, (endpoint, expected) in cases.items():
            with self.subTest(url=url):
                api = self.text.wiki_api(url)
                self.assertIsNotNone(api)
                where, params = api_query(api.url)
                self.assertEqual(where, endpoint)
                self.assertEqual((params["action"], params["format"], params["formatversion"]), ("parse", "json", "2"))
                self.assertEqual({k: params.get(k) for k in expected}, expected)
                self.assertEqual(api.field, "text")

    def test_a_title_that_cannot_be_encoded_is_not_an_article_instead_of_raising(self):
        """模型交的 JSON 裡沒配對的代理字元會變成編不出來的標題：算認不出是哪個條目（照一般網頁讀），不往外丟例外。"""
        self.assertIsNone(self.text.wiki_api("https://zh.wikipedia.org/wiki/\ud83d"))
        self.assertIsNone(self.text.wiki_api("https://wutheringwaves.fandom.com/wiki/Rover\udc00"))

    def test_moegirl_reads_text_extracts_with_title_conversion(self):
        # 萌娘不給未登入的程式用 action=parse；繁體寫的標題要找得到簡體存的條目
        moe = "zh.moegirl.org.cn/api.php"
        cases = {"https://zh.moegirl.org.cn/鸣潮": {"titles": "鸣潮", "variant": "zh-tw"},
                 "https://mzh.moegirl.org.cn/zh-tw/鳴潮": {"titles": "鳴潮", "variant": "zh-tw"},
                 "https://zh.moegirl.org.cn/index.php?title=初音未来&variant=zh-hk": {"titles": "初音未来", "variant": "zh-hk"},
                 "https://zh.moegirl.org.cn/index.php?curid=42": {"pageids": "42"}}
        for url, expected in cases.items():
            with self.subTest(url=url):
                api = self.text.wiki_api(url)
                where, params = api_query(api.url)
                self.assertEqual((where, api.site, api.field), (moe, "moegirl", "extract"))
                self.assertEqual((params["action"], params["prop"], params["converttitles"]), ("query", "extracts", "1"))
                self.assertEqual({k: params.get(k) for k in expected}, expected)

    async def test_urls_that_are_not_articles_are_read_as_ordinary_pages(self):
        others = ("https://zh.wikipedia.org/wiki/Special:Search?search=x", "https://zh.wikipedia.org/wiki/特殊:最近更改",
                  "https://zh.wikipedia.org/w/index.php?title=X&action=edit",
                  "https://zh.wikipedia.org/w/index.php?title=X&action=history",
                  "https://zh.wikipedia.org/w/index.php?title=X&diff=1&oldid=2", "https://www.wikipedia.org/",
                  "https://zh.wikipedia.org/", "https://zh.moegirl.org.cn/", "https://zh.moegirl.org.cn/api.php",
                  "https://www.fandom.com/wiki/X", "https://wutheringwaves.fandom.com/f/p/123",
                  "https://example.com/wiki/X", "https://zh.wikipedia.org.example.com/wiki/X")
        for url in others:
            with self.subTest(url=url):
                self.assertIsNone(self.text.wiki_api(url))
        self.reply = Fetched(PAGE.encode("utf-8"), status=200, content_type="text/html; charset=utf-8",
                             final_url="https://zh.wikipedia.org/wiki/Special:Search?search=x")
        await self.read(others[0])
        ((url, kwargs),) = self.fetched
        self.assertEqual(url, others[0])
        self.assertIn("Mozilla/5.0", kwargs["headers"]["User-Agent"], "照一般網頁讀（瀏覽器標頭）")

    async def test_the_api_is_read_with_an_honest_agent_and_the_page_url_is_kept(self):
        url = "https://zh.m.wikipedia.org/wiki/%E9%B3%B4%E6%BD%AE#角色"
        with self.assertLogs(mcp_server.logger, "INFO"):
            page = (await mcp_server.server.call_tool(READ_WEBPAGE_TOOL, {"url": url})).structured_content
        # 夜間核對照這個網址數幾個網站、搜尋摘要的備援照它對網址：不能是 api.php
        self.assertEqual((page["url"], page["title"], page["text"]), (url, "鳴潮", ARTICLE_TEXT))
        ((api, kwargs),) = self.fetched
        self.assertEqual(api_query(api)[0], "zh.wikipedia.org/w/api.php")
        agent = kwargs["headers"]["User-Agent"]
        self.assertNotIn("Mozilla", agent, "假裝瀏覽器的識別字串會被維基擋")
        self.assertIn(CONTACT, agent)
        self.assertIn("bot", agent.lower())
        self.assertEqual(kwargs["headers"]["Accept"], "application/json")
        self.assertEqual(SEARCH_SETTINGS.webpage_contact_url, CONTACT)
        self.assertEqual((kwargs["max_bytes"], kwargs["timeout"], kwargs["read_timeout"], kwargs["truncate"]),
                         (SEARCH_SETTINGS.webpage_max_bytes, SEARCH_SETTINGS.webpage_timeout_seconds,
                          SEARCH_SETTINGS.webpage_read_timeout_seconds, True), "上限與時限跟一般網頁同一份")
        self.assertNotIn("allowed", kwargs, "每一跳照預設的 public_url 檢查")

    async def test_the_article_goes_through_page_text_off_the_event_loop(self):
        # 夜間核對與讀網頁工具都經 read_page，抽內文要跟一般網頁同一套
        calls, real = [], self.text.page_text

        def record(data, *args, **kwargs):
            calls.append((data, threading.get_ident()))
            return real(data, *args, **kwargs)

        with mock.patch.object(self.text, "page_text", record):
            page = await self.read("https://zh.wikipedia.org/wiki/鳴潮")
        self.assertEqual(page.text, ARTICLE_TEXT)
        ((data, thread),) = calls
        self.assertIn(ARTICLE.encode("utf-8"), data)
        self.assertNotEqual(thread, threading.get_ident())

    async def test_moegirl_extracts_are_read_and_missing_pages_are_gone(self):
        extract = "<p>《鳴潮》是由庫洛遊戲開發的一款開放世界動作遊戲。</p>\n<h2>角色</h2><p>漂泊者</p>"
        self.reply = api_reply({"batchcomplete": True, "query": {
            "pages": [{"pageid": 1, "ns": 0, "title": "鸣潮", "extract": extract}]}})
        page = await self.read("https://zh.moegirl.org.cn/zh-tw/鳴潮")
        self.assertEqual((page.url, page.kind, page.title, page.text, page.stored),
                         ("https://zh.moegirl.org.cn/zh-tw/鳴潮", "", "鸣潮",
                          "《鳴潮》是由庫洛遊戲開發的一款開放世界動作遊戲。\n角色\n漂泊者", False))
        self.reply = api_reply({"batchcomplete": True, "query": {"pages": [{"ns": 0, "title": "X", "missing": True}]}})
        self.assertEqual((await self.read("https://zh.moegirl.org.cn/X")).kind, "gone")

    async def test_failures_map_to_kinds_without_falling_back_to_browser_headers(self):
        def error(code):
            return api_reply({"error": {"code": code, "info": "…"}, "servedby": "mw1"})

        cases = (
            (error("missingtitle"), "gone"), (error("nosuchpageid"), "gone"), (error("invalidtitle"), "gone"),
            (error("ratelimited"), "retry"), (error("maxlag"), "retry"),
            (error("internal_api_error_DBQueryError"), "retry"),
            (Fetched(None, "HTTP 429", "retry", 429), "retry"), (Fetched(None, "HTTP 503", "retry", 503), "retry"),
            (Fetched(None, "TimeoutError", "retry"), "retry"),
            # 不給未登入的程式用、回驗證頁：再試也一樣
            (error("action-notallowed"), "refused"),
            (Fetched(b"<html>Just a moment...</html>", status=200, content_type="text/html"), "refused"),
            (api_reply({"batchcomplete": True}), "refused"),
        )
        url = "https://zh.wikipedia.org/wiki/鳴潮"
        for reply, kind in cases:
            self.reply, self.fetched[:] = reply, []
            with self.subTest(reason=reply.reason or reply.data[:40]):
                page = await self.read(url)
                self.assertEqual((page.url, page.kind, page.text), (url, kind, ""))
                self.assertTrue(page.reason.startswith("API "), page.reason)
                # 瀏覽器標頭那條一定被擋，多打一次只更像惡意程式
                ((api, kwargs),) = self.fetched
                self.assertIn("api.php", api)
                self.assertNotIn("Mozilla", kwargs["headers"]["User-Agent"])

    async def test_a_reply_cut_at_the_size_limit_keeps_what_was_read(self):
        # 截在跳脫字元（\"、\\、\n）中間、中文字的半個位元組裡都要解得出前面那段
        html = "\n".join(f'<p>第{i}段 "引號" 與 \\ 反斜線</p>' for i in range(200))
        data = parse_reply(html)
        start = data.index(b'"text":"') + len(b'"text":"')
        url = "https://zh.wikipedia.org/wiki/鳴潮"
        for cut in range(start + 200, start + 260):
            self.reply = api_reply(data[:cut])
            with self.subTest(cut=cut):
                page = await self.read(url, SearchSettings(webpage_max_bytes=cut))
                self.assertEqual((page.url, page.kind, page.title), (url, "", "鸣潮"), page.reason)
                self.assertTrue(page.text.startswith('第0段 "引號" 與 \\ 反斜線\n第1段'), page.text[:40])
                self.assertNotIn("第199段", page.text)
        cut = data.index(b'"displaytitle"') + 5                 # 條目 HTML 已經讀完
        self.reply = api_reply(data[:cut])
        page = await self.read(url, SearchSettings(webpage_max_bytes=cut))
        self.assertIn('第199段 "引號" 與 \\ 反斜線', page.text)
        self.reply = api_reply(data[:start - 3])               # 連條目 HTML 都沒讀到
        page = await self.read(url, SearchSettings(webpage_max_bytes=start - 3))
        self.assertEqual(page.kind, "too_big")

    async def test_each_site_gets_at_most_the_set_number_of_connections(self):
        settings = SearchSettings(wiki_max_connections=2)
        release = asyncio.Event()
        active = {"wikipedia": 0, "fandom": 0}
        peak = dict(active)

        async def slow_fetch(session, url, **kwargs):
            site = "fandom" if "fandom.com" in url else "wikipedia"
            active[site] += 1
            peak[site] = max(peak[site], active[site])
            await release.wait()
            active[site] -= 1
            return api_reply(parse_reply())

        with mock.patch.object(self.text, "fetch", slow_fetch):
            # 不同語言的維基算同一個站
            urls = [f"https://{lang}.wikipedia.org/wiki/A{i}" for i, lang in enumerate(("zh", "en", "zh", "ja"))]
            reading = asyncio.gather(*(self.read(url, settings) for url in urls + ["https://x.fandom.com/wiki/A"]))
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertEqual(active, {"wikipedia": 2, "fandom": 1}, "滿了的站要等；別的站不受影響")
            release.set()
            pages = await reading
        self.assertEqual(peak, {"wikipedia": 2, "fandom": 1})
        self.assertEqual([p.kind for p in pages], [""] * 5)


class StoredPageTests(SearchIndexTestBase, unittest.IsolatedAsyncioTestCase):
    """官網公告、官方 FB、PTT、巴哈的網址先讀 scraper 資料庫存的那份（`read_page` → `sources.stored_page`）：跟情報搜尋的
    讀全文一字不差、回原本的網址、標成存的那份；別的語言版、別的看板、沒存的、資料庫讀不到的才上網。
    網址是外人寫的：數字寫得怪的不丟例外、safe_fetch 不收的不讀存的、巴哈整串只有第 1 頁讀存的；別種網址不丟執行緒。
    官方 FB 同一篇存了幾列時，照哪一種網址讀都只讀最後更新的那一列。"""

    def setUp(self):
        super().setUp()
        from services.search import text as text_module

        self.text = text_module
        self.fetched = []

        async def fake_fetch(session, url, **kwargs):
            self.fetched.append(url)
            return Fetched(PAGE.encode("utf-8"), status=200, content_type="text/html; charset=utf-8", final_url=url)

        patcher = mock.patch.object(text_module, "fetch", side_effect=fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.settings = SearchSettings(articles_db_path=self.db.path)

    async def read(self, url, settings=None):
        return await self.text.read_page(object(), url, settings=settings or self.settings)

    def stock(self):
        """四種來源各一篇（巴哈那樓有留言、PTT 有推文），回 FB 那篇的編號。"""
        self.db.article(4930, "角色活動喚取", "<p>活動期間</p><p>5星角色「某角色」機率提升</p>")
        fb_id = self.db.fb("某活動\n戰鬥活動開啟，參與即可獲得獎勵", pfbid_url="https://www.facebook.com/Page.ZH/posts/pfbid0abc",
                           url="https://www.facebook.com/Page.ZH/posts/%E6%A8%99%E9%A1%8C-20/1088029867592019")
        self.db.ptt("M.1.A.AAA", "[鳴潮] 某活動是何意味", "這個活動到底要幹嘛",
                    comments=[{"tag": "推", "user": "u1", "content": "打就對了", "time": "12/01 10:00"}])
        row = self.db.floor("8166", 1, "136900", "兌換碼分享串的主文", title="【情報】兌換碼分享串")
        self.db.comment(row, "136900", "路人", "感謝分享")
        return fb_id

    async def test_each_source_reads_the_stored_copy_word_for_word(self):
        from services.source_urls import official_article_url

        fb_id = self.stock()
        index = self.make_index(fetch_page_chars=100_000)
        cases = {official_article_url(4930): "article:4930",
                 "https://www.facebook.com/Page.ZH/posts/pfbid0abc": f"fb:{fb_id}",
                 "https://www.ptt.cc/bbs/C_Chat/M.1.A.AAA.html": "ptt:M.1.A.AAA",
                 "https://forum.gamer.com.tw/Co.php?bsn=74934&sn=136900": "bahamut:136900"}
        for url, doc_id in cases.items():
            with self.subTest(url=url):
                page = await self.read(url)
                doc = index.fetch(doc_id)
                # 引文照情報搜尋讀到的抄，核對時讀到的要是同一份字
                self.assertEqual((page.url, page.kind, page.title, page.text), (url, "", doc.title, doc.text))
                # 存的那份再短也是完整的：呼叫端靠這個標記不把它當成要跑程式才看得到的空殼
                self.assertTrue(page.stored)
        self.assertIn("5星角色「某角色」機率提升", (await self.read(official_article_url(4930))).text)
        self.assertIn("打就對了", (await self.read("https://www.ptt.cc/bbs/C_Chat/M.1.A.AAA.html")).text, "附推文")
        self.assertEqual([], self.fetched, "存了的不上網")

    async def test_other_forms_of_a_stored_page_and_pages_that_go_to_the_web(self):
        from services.source_urls import official_article_url

        self.stock()
        stored = [official_article_url(4930) + "/?utm_source=x#top",
                  official_article_url(4930).replace("/zh-tw/", "/m/zh-tw/"),          # 官網手機版，編號同一個
                  "https://m.facebook.com/Page.ZH/posts/pfbid0abc/?mibextid=1",
                  "https://www.facebook.com/Page.ZH/posts/1088029867592019",            # 數字的寫法，存的是另一種
                  "https://www.facebook.com/permalink.php?story_fbid=pfbid0abc&id=1",
                  "https://ptt.cc/bbs/C_Chat/M.1.A.AAA.html",
                  "https://m.gamer.com.tw/forum/Co.php?bsn=74934&sn=136900",
                  "https://m.gamer.com.tw/forum/Co.php?bsn=74934&snB=136900"]            # 巴哈手機版的單樓實際用 snB
        web = [official_article_url(4930).replace("/zh-tw/", "/en/"),                 # 別的語言版是別種語言寫的
               official_article_url(4931),                                             # 沒存
               "https://www.facebook.com/Page.ZH/posts/pfbid0zzz",
               "https://www.ptt.cc/bbs/Gossiping/M.1.A.AAA.html",                      # 別的看板
               "https://forum.gamer.com.tw/Co.php?bsn=99999&sn=136900",
               "https://forum.gamer.com.tw/B.php?bsn=74934",
               "https://example.com/bbs/C_Chat/M.1.A.AAA.html"]
        for url in stored:
            with self.subTest(url=url):
                page = await self.read(url)
                self.assertEqual((page.url, page.kind), (url, ""))
                self.assertNotIn("新角色 莉莉", page.text, "不是網頁上那份")
        self.assertEqual([], self.fetched)
        for url in web:
            with self.subTest(url=url):
                page = await self.read(url)
                self.assertIn("新角色 莉莉", page.text)
                self.assertFalse(page.stored)
        self.assertEqual(web, self.fetched)

    async def test_an_edited_fb_post_reads_only_the_row_updated_last(self):
        # 貼文改過之後爬蟲另存一列（同一個網址）：幾版接在一起會把改掉的字也當成現在的內容
        url = "https://www.facebook.com/Page.ZH/posts/pfbid0abc"
        other = "https://www.facebook.com/Page.ZH/posts/pfbid0xyz"
        first = self.db.fb("活動公告\n活動到一月五日為止", pfbid_url=url)
        second = self.db.fb("活動公告更正\n活動延長到一月十二日", pfbid_url=url)
        self.db.fb("另一篇\n只存了一列的貼文", pfbid_url=other)          # 全表最後更新的是別篇：只在同一篇的幾列裡挑
        stored = {first: ("活動公告", "活動公告\n活動到一月五日為止"),
                  second: ("活動公告更正", "活動公告更正\n活動延長到一月十二日")}

        def set_updated(row_id, updated_at):
            self.db.update("UPDATE fb_posts SET updated_at = ? WHERE id = ?", updated_at, row_id)

        async def assert_reads(row_id, why):
            page = await self.read(url)
            self.assertEqual((True, *stored[row_id]), (page.stored, page.title, page.text), why)

        await assert_reads(second, "只有最後更新那一列的字，另一列的不接在後面")
        set_updated(first, self.db.tick())
        await assert_reads(first, "照更新時間挑、不照 id：先存的那列後來才更新")
        same = self.db.tick()
        set_updated(first, same)
        set_updated(second, same)
        await assert_reads(second, "更新時間一樣時挑 id 大的")
        set_updated(second, None)
        await assert_reads(first, "更新時間是空的當成最舊")
        self.assertEqual("另一篇\n只存了一列的貼文", (await self.read(other)).text, "只有一列的照舊讀得到")
        self.assertEqual([], self.fetched)

    async def test_an_edited_fb_post_is_found_through_either_kind_of_url(self):
        # 另存的那一列可能只留一種網址：照只有舊列才有的那種網址讀，也要順著舊列找到它
        numeric = "https://www.facebook.com/Page.ZH/posts/%E6%A8%99%E9%A1%8C-20/1088029867592019"
        pfbid = "https://www.facebook.com/Page.ZH/posts/pfbid0abc"
        later_pfbid = "https://www.facebook.com/Page.ZH/posts/pfbid0def"

        async def assert_all_read(text, urls, why):
            for url in urls:
                with self.subTest(why=why, url=url):
                    page = await self.read(url)
                    self.assertEqual((True, text), (page.stored, page.text), why)

        old = self.db.fb("活動公告\n活動到一月五日為止", url=numeric, pfbid_url=pfbid)
        self.db.fb("活動公告更正\n活動延長到一月十二日", pfbid_url=pfbid)
        self.db.fb("另一篇\n只存了一列的貼文", pfbid_url="https://www.facebook.com/Page.ZH/posts/pfbid0xyz")    # 別篇不算進來
        await assert_all_read("活動公告更正\n活動延長到一月十二日", (numeric, pfbid), "新的那列只有 pfbid 網址")

        self.db.fb("活動公告再更正\n活動延長到一月十九日", url=numeric, pfbid_url=None)
        await assert_all_read("活動公告再更正\n活動延長到一月十九日", (numeric, pfbid), "最新的那列只有數字網址")

        # 識別碼一個接一個串起來：最新的那列只帶第三個識別碼，照最早的 pfbid 網址要順著兩列才找得到
        self.db.fb("活動公告三版\n活動延長到一月二十六日", url=numeric, pfbid_url=later_pfbid)
        final = self.db.fb("活動公告定稿\n活動延長到二月二日", pfbid_url=later_pfbid)
        await assert_all_read("活動公告定稿\n活動延長到二月二日", (numeric, pfbid, later_pfbid), "隔了兩列才連得上")
        # 連不連得上跟各列更新的先後無關：舊列後來又被更新（比中間那幾列晚），定稿那列還是最後更新的
        for row_id in (old, final):
            self.db.update("UPDATE fb_posts SET updated_at = ? WHERE id = ?", self.db.tick(), row_id)
        await assert_all_read("活動公告定稿\n活動延長到二月二日", (numeric, pfbid, later_pfbid), "舊列比中間那幾列晚更新也一樣")
        self.assertEqual([], self.fetched)

    async def test_a_thread_url_reads_only_the_first_page_from_the_store(self):
        from services.search.sources import BAHAMUT_FLOORS_PER_PAGE as per_page

        for position in range(1, per_page + 3):
            self.db.floor("8166", position, str(136900 + position), f"第{position}樓的內容",
                          title="【情報】兌換碼分享串" if position == 1 else "")
        self.db.update("UPDATE bahamut_posts SET is_deleted = 1 WHERE sn = ?", str(136900 + 3))
        thread = "https://forum.gamer.com.tw/C.php?bsn=74934&snA=8166"
        floors = [f"第{p}樓的內容" for p in range(1, per_page + 1) if p != 3]
        # page 缺、空、1 都是第 1 頁；手機版的網址範本帶空的 page 與 last
        for url in (f"{thread}&tnum=22", f"{thread}&page=1", f"{thread}&page=",
                    "https://m.gamer.com.tw/forum/C.php?bsn=74934&page=&snA=8166&last="):
            with self.subTest(url=url):
                first = await self.read(url)
                self.assertEqual("【情報】兌換碼分享串", first.title)
                self.assertEqual("\n\n".join(floors), first.text, "第 1 頁的樓照順序接起來，刪掉的不算")
        self.assertEqual([], self.fetched)
        # 存的樓層順序跟網頁的頁次越後面差越多；跳到最後一頁、跳到某一樓、只看某人的網址顯示的也不是從頭數的那一頁
        elsewhere = [f"{thread}&page=2", f"{thread}&page=1&page=2", f"{thread}&tnum=22&last=1#down", f"{thread}&to=15",
                     f"{thread}&page=1&s_author=someone"]
        for url in elsewhere:
            with self.subTest(url=url):
                page = await self.read(url)
                self.assertIn("新角色 莉莉", page.text, "存的那份對不上這個網址顯示的樓：上網讀")
        self.assertEqual(elsewhere, self.fetched)

    async def test_odd_numbers_in_a_url_go_to_the_web_instead_of_raising(self):
        # 夜間核對一次讀一批網址：一個丟例外，整批已經花錢查完的結果都拿不到
        from services import source_urls
        from services.search.sources import open_scraper_db

        self.stock()
        thread = "https://forum.gamer.com.tw/C.php?bsn=74934&snA=8166"
        floor = "https://forum.gamer.com.tw/Co.php?bsn=74934"
        official = source_urls.OFFICIAL_ARTICLE_URL.format(article_id="")
        huge = "9" * 5000                                                       # 超過 int() 收的位數
        cases = [(source_urls.bahamut_page, f"{thread}&page=%C2%B2"),            # 上標 ²：isdigit() 收、int() 不收
                 (source_urls.bahamut_page, f"{thread}&page=①"),
                 (source_urls.bahamut_page, f"{thread}&page={huge}"),
                 (source_urls.bahamut_page, f"{thread}&page=99999999999999999999"),
                 (source_urls.bahamut_page, f"{floor}&sn=１３６９００"),             # 全形
                 (source_urls.bahamut_page, f"{floor}&sn={huge}"),
                 (source_urls.bahamut_page, f"{floor}&sn=136900".replace("74934", "７４９３４")),
                 (source_urls.official_article_id, official + "9223372036854775808"),     # 比資料庫的整數欄位大 1
                 (source_urls.official_article_id, official + huge),
                 (source_urls.official_article_id, official + "４９３０"),            # int() 會把全形轉成存著的那篇
                 (source_urls.ptt_article, "https://www.ptt.cc/bbs/C_Chat/M.١.A.AAA.html"),    # 阿拉伯文數字
                 (source_urls.facebook_post_id, "https://www.facebook.com/Page.ZH/posts/pfbid0abc" + "a" * 300)]
        for recognise, url in cases:
            with self.subTest(url=url[:90]):
                self.assertIsNone(recognise(url))
                page = await self.read(url)
                self.assertEqual((page.stored, page.kind), (False, ""))
        self.assertEqual([url for _, url in cases], self.fetched)
        # 情報搜尋的讀全文、讀圖用的文件編號走同一個轉整數：也只是沒有這份文件
        index = self.make_index()
        for doc_id in ("article:9223372036854775808", "fb:9223372036854775808", "article:²", "fb:①",
                       "article:４９３０", f"article:{huge}"):
            with self.subTest(doc_id=doc_id[:40]), self.assertRaises(DocumentNotFound):
                index.fetch(doc_id)
        with closing(open_scraper_db(self.db.path)) as con:
            for key in ("9223372036854775808", "²", huge):
                self.assertEqual(([], {}), tuple(SOURCES["article"].image_urls(con, key)))

    async def test_a_lookup_that_raises_falls_back_to_the_web(self):
        # 第二層：認網址那一層漏掉的數字讓查詢丟例外時，只是這一頁改上網讀；例外的字可能帶網址的一段，不進 log
        from services.search import sources as sources_module
        from services.source_urls import official_article_url

        self.stock()
        url = official_article_url(4930)
        for error in (ValueError("invalid literal for int() with base 10: 'secret-part'"),
                      OverflowError("Python int too large to convert to SQLite INTEGER")):
            self.fetched.clear()
            with self.subTest(error=type(error).__name__), \
                    mock.patch.object(sources_module, "stored_page", side_effect=error):
                with self.assertLogs(self.text.logger, "WARNING") as logs:
                    page = await self.read(url)
                self.assertIn("新角色 莉莉", page.text)
                self.assertEqual(([url], False), (self.fetched, page.stored))
                self.assertNotIn("secret-part", "".join(logs.output))

    async def test_urls_the_safe_fetch_refuses_read_neither_the_store_nor_the_api(self):
        # 帶帳密、非預設埠、主機前有反斜線：照主機名稱認得出是官方來源，瀏覽器開的卻可能是別的網站
        from services.source_urls import official_article_id, official_article_url

        self.stock()
        official = official_article_url(4930)
        refused = [official.replace("https://", "https://evil.example\\@"),
                   official.replace("https://", "https://user:pw@"),
                   official.replace(".com/", ".com:8443/"),
                   "https://evil.example\\@www.ptt.cc/bbs/C_Chat/M.1.A.AAA.html",
                   "https://user:pw@www.facebook.com/Page.ZH/posts/pfbid0abc",
                   "https://forum.gamer.com.tw:8443/Co.php?bsn=74934&sn=136900",
                   "https://evil.example\\@zh.wikipedia.org/wiki/A", "https://zh.wikipedia.org:8443/wiki/A"]
        self.assertEqual("4930", official_article_id(refused[0]), "認網址只看主機與路徑：擋在讀之前")
        for url in refused:
            with self.subTest(url=url):
                self.assertFalse((await self.read(url)).stored)
        # 原樣交給 safe_fetch（它每一跳都檢查，會回 refused）：不是存的那份，也不是替它打 api.php
        self.assertEqual(refused, self.fetched)

    async def test_other_urls_reach_the_connection_without_waiting_for_a_thread(self):
        # 每個網址都先等一趟執行緒的話，同時讀好幾頁時誰先走到連線要看執行緒回來的先後
        from services.search import sources as sources_module

        async def waiting_fetch(session, url, **kwargs):
            self.fetched.append(url)
            await asyncio.Event().wait()

        with mock.patch.object(self.text, "fetch", waiting_fetch), \
                mock.patch.object(sources_module, "stored_page") as stored_page:
            for url in ("https://zh.wikipedia.org/wiki/鳴潮", "https://example.com/a",
                        "https://forum.gamer.com.tw/B.php?bsn=74934", "https://forum.gamer.com.tw/C.php?bsn=74934&snA=1&page=2"):
                self.fetched.clear()
                reading = self.read(url)
                try:
                    reading.send(None)                  # 跑到第一個要等的地方就停
                    with self.subTest(url=url):
                        self.assertEqual(1, len(self.fetched), "第一個等的就是連線，前面沒有等執行緒")
                finally:
                    reading.close()
        stored_page.assert_not_called()

    async def test_an_unreadable_store_falls_back_to_the_web(self):
        from services.source_urls import official_article_url

        missing = SearchSettings(articles_db_path=self.db.path.with_name("nowhere.db"))
        with self.assertLogs(self.text.logger, "WARNING"):
            page = await self.read(official_article_url(4930), missing)
        self.assertIn("新角色 莉莉", page.text)
        self.assertEqual([official_article_url(4930)], self.fetched)

    async def test_the_store_is_read_off_the_event_loop(self):
        from services.search import sources as sources_module
        from services.source_urls import official_article_url

        self.stock()
        threads = []
        real = sources_module.stored_page

        def stored_page(*args):
            threads.append(threading.get_ident())
            return real(*args)

        with mock.patch.object(sources_module, "stored_page", stored_page):
            await self.read(official_article_url(4930))
        self.assertEqual(1, len(threads))
        self.assertNotEqual(threading.get_ident(), threads[0], "同步的 sqlite 讀取不在 event loop 上做")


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
    """search-mcp 經 bot 的網搜轉送做付費搜尋（`mcp_server.relay_web_fallback`）。"""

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
        self.assertEqual((["- 重點"], "claude", "claude"), (outcome.answers, outcome.meta["source"], outcome.results[0].engine))
        with self.assertLogs(mcp_server.logger, "INFO"):
            await mcp_server.relay_web_fallback(self.settings, search_args={"query": "台北", "kind": "weather"},
                                                client=self.claude)("Taipei", "weather")
        self.assertEqual({"X-Web-Search-Args": '{"query": "\\u53f0\\u5317", "kind": "weather"}'},
                         self.claude.calls[-1]["extra_headers"], "Hermes 叫的不帶號碼牌、帶原始參數（標頭只放 ASCII）")
        self.assertEqual("Taipei 天氣預報", self.claude.calls[-1]["messages"][0]["content"][0]["text"],
                         "送 SearXNG 時只剩英文地名，備援時要說是查天氣")

    async def test_relay_model_selects_the_engine_without_changing_the_internal_request(self):
        from llm.client.anthropic_client import from_claude_message
        from llm.retrievers.web.tools import CLAUDE_WEB_MODEL, fallback_sources, openai_web_blocks, with_fallback

        fallback = mcp_server.relay_web_fallback(self.settings, ticket="t-1", client=self.claude)
        blocks = openai_web_blocks({"output": [
            {"type": "web_search_call", "status": "completed", "id": "ws_1"},
            {"type": "message", "content": [{"type": "output_text", "text": "搜尋重點", "annotations": [
                {"type": "url_citation", "url": "https://a.example", "title": "來源"}]}]}]})
        for model in ("gpt-6.2-sol", "gpt-future"):
            with self.subTest(model=model):
                self.claude.reply = from_claude_message({"model": model, "content": blocks})
                record = {}
                failed = WebRetrievalOutcome(results=[], meta={"error": "timeout"})
                outcome = await with_fallback(failed, "台北", "general", fallback, record)
                self.assertEqual(CLAUDE_WEB_MODEL, self.claude.calls[-1]["model"])
                self.assertEqual({"X-Web-Ticket": "t-1"}, self.claude.calls[-1]["extra_headers"])
                self.assertEqual(("openai", "openai", "openai"),
                                 (outcome.meta["source"], outcome.results[0].engine, record["fallback_source"]))
                self.assertEqual(["搜尋重點"], outcome.answers)
                self.assertEqual(["https://a.example"], fallback_sources([record]))

    async def test_a_402_is_told_to_the_model_and_other_errors_fall_back_to_the_original_error(self):
        from llm.client.anthropic_client import ClaudeCallError
        from llm.retrievers.web.tools import WEB_FALLBACK_EXHAUSTED

        fallback = mcp_server.relay_web_fallback(self.settings, client=self.claude)
        self.claude.error = ClaudeCallError("billing", WEB_FALLBACK_EXHAUSTED, status=402)
        with self.assertLogs(mcp_server.logger, "INFO"):
            exhausted = await fallback("q", "general")
        self.assertEqual(([], WEB_FALLBACK_EXHAUSTED), (exhausted.results, exhausted.meta["error"]))
        self.assertNotRegex(exhausted.meta["error"], "Claude|OpenAI")
        self.assertEqual("web_exhausted", exhausted.meta["source"], "沒搜就沒有來源要附")
        for error in (ClaudeCallError("auth", "Claude 網搜備援沒開", status=403), ClaudeCallError("connection", "refused"),
                      ClaudeCallError("no_sdk", "這個映像沒有 anthropic 套件")):
            self.claude.error = error
            with self.subTest(error=str(error)), self.assertLogs(mcp_server.logger, "WARNING"):
                self.assertIsNone(await fallback("q", "general"))


if __name__ == "__main__":
    unittest.main()
