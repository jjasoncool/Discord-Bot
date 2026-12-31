"""bot 給 Hermes 叫的工具端點（`services/hermes_tools.py`）：聊天搜尋、讀圖、做檔經 MCP 交給 Hermes 的對話工作。

守的底線：
  - 啟動中也驗金鑰與 Host，讓 Hermes 先取得工具清單；bot 就緒才領號碼牌，停機後不再領
  - 照號碼牌認是哪件工作、只跑那件自己的工具；認不到回一句、通知群主；兩件送一樣的呼叫請它換寫法、都不跑
  - 每次都在 Hermes 那邊逾時之前回去，也不跑過那件工作被叫停的時刻
  - 回給 Hermes 的一律是一般文字、不標錯誤：標成錯誤 Hermes 連幾次就停用整個條目
  - 乾爹串的查詢字、做檔的內容不進 log

同檔另有做檔、啟停幾組。
"""
import asyncio
import json
import logging
import os
import signal
import socket
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import httpx2  # noqa: E402
from mcp.client.client import Client  # noqa: E402
from mcp.client.streamable_http import streamable_http_client  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.retrievers.chat_search import CHAT_SEARCH_TOOL  # noqa: E402
from llm.retrievers.images.tools import HERMES_READ_TOOL  # noqa: E402
from services import hermes_tools as ht  # noqa: E402
from services.claude_documents import DOCUMENT_TOOL  # noqa: E402
from services.claude_usage import SPONSOR, Charge  # noqa: E402
from services.llm_proxy import RelayJob, RelayJobs, string_params, tool_args_key  # noqa: E402
from sys_settings.hermes_settings import HermesSettings  # noqa: E402

KEY = "t" * 32
MODEL = "claude-opus-5-5"


class _Runner:
    """一件工作自己的那組工具（聊天搜尋、讀圖）的替身。"""

    def __init__(self, reply="查到了", *, delay=0.0, error=None):
        self.reply, self.delay, self.error = reply, delay, error
        self.ran = []
        self.tools = [CHAT_SEARCH_TOOL, HERMES_READ_TOOL]
        self.instructions = ""

    async def execute(self, name, arguments):
        self.ran.append((name, arguments))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return self.reply


class HermesToolsBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = [1000.0]
        self.jobs = RelayJobs(clock=lambda: self.now[0])
        declarations = [CHAT_SEARCH_TOOL, HERMES_READ_TOOL, DOCUMENT_TOOL]
        names = [tool["function"]["name"] for tool in declarations]
        self.settings = HermesSettings(tools_key=KEY, tools_call_caps=dict.fromkeys(names, 1.0),
                                       tools_hermes_timeouts=dict.fromkeys(names, 30.0),
                                       tools_reply_margin_seconds=2.0)
        self.tools = ht.HermesTools(declarations, settings=self.settings, jobs=self.jobs)
        self.alerts = []
        patcher = mock.patch.object(ht.owner_alerts, "emit", lambda *a, **k: self.alerts.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def job(self, job_id="chat-a", *, runner=None, names=("chat_search", "read_images"), log_queries=True):
        job = RelayJob(Charge(SPONSOR, "sponsor_chat", user_id="7", ref="1"), MODEL, 1.0, 16000,
                       tools=runner if runner is not None else _Runner(), tool_names=frozenset(names),
                       log_queries=log_queries)
        self.jobs.register(job_id, job)
        return job

    def ticket(self, job, tool="chat_search", args=None, *, age=0.0):
        job.tickets.append((tool, tool_args_key(args if args is not None else {"query": "卡池"}), self.now[0] - age, "toolu_1"))


class CallTests(HermesToolsBase):
    """一次工具呼叫：照號碼牌認是哪件工作、只跑那件自己的工具；認不到、分不出、沒開、沒時間、出錯都回一句一般文字。"""

    def setUp(self):
        super().setUp()
        self.tools.enable_calls()

    async def test_a_ticketed_call_runs_only_that_jobs_tools(self):
        mine, other = _Runner("甲的結果"), _Runner("乙的結果")
        a, b = self.job("chat-a", runner=mine), self.job("chat-b", runner=other)
        self.ticket(a, args={"query": "卡池", "mode": "topic"})
        text = await self.tools.call("chat_search", {"mode": "topic", "query": "卡池"})
        self.assertEqual("甲的結果", text)
        self.assertEqual([("chat_search", {"mode": "topic", "query": "卡池"})], mine.ran)
        self.assertEqual([], other.ran)
        self.assertEqual(["ok"], [c["outcome"] for c in a.tool_calls])
        self.assertEqual([], b.tool_calls)
        self.assertEqual([], a.tickets, "用掉那筆")

    async def test_an_unmatched_call_is_refused_softly_and_the_owner_is_told(self):
        self.job()
        with self.assertLogs(ht.logger, "WARNING") as logs:
            text = await self.tools.call("chat_search", {"query": "某個群友的祕密"})
        self.assertEqual(ht.UNMATCHED, text)
        self.assertEqual([("hermes_tools", "unmatched")], [a[:2] for a in self.alerts])
        self.assertNotIn("祕密", "\n".join(logs.output), "對不上時只記參數的鍵")
        self.assertIn("query", "\n".join(logs.output))

    async def test_two_jobs_with_the_same_call_get_asked_to_reword_and_nothing_is_used(self):
        a, b = self.job("chat-a"), self.job("chat-b")
        self.ticket(a)
        self.ticket(b)
        with self.assertLogs(ht.logger, "WARNING"):
            text = await self.tools.call("chat_search", {"query": "卡池"})
        self.assertEqual(ht.AMBIGUOUS, text)
        self.assertEqual((1, 1), (len(a.tickets), len(b.tickets)))
        self.assertEqual((["ambiguous"], ["ambiguous"]), ([c["outcome"] for c in a.tool_calls],
                                                          [c["outcome"] for c in b.tool_calls]))
        self.assertEqual([], a.tools.ran + b.tools.ran)

    async def test_two_jobs_reading_the_same_post_are_asked_to_call_again_not_to_reword(self):
        """讀圖只有文章 id 一個參數，換不了寫法：請它再叫一次同一篇（對方那件帶回結果後，它的那筆就丟掉了）。"""
        a, b = self.job("chat-a"), self.job("chat-b")
        self.ticket(a, "read_images", {"id": "ptt:1"})
        self.ticket(b, "read_images", {"id": "ptt:1"})
        with self.assertLogs(ht.logger, "WARNING"):
            text = await self.tools.call("read_images", {"id": "ptt:1"})
        self.assertEqual(ht.AMBIGUOUS_SAME_DOC, text)
        self.assertNotIn("換個寫法", text)
        self.assertEqual([], a.tools.ran + b.tools.ran)
        b.tickets.clear()                         # 乙那件帶回結果：轉送端點丟掉它的那筆
        self.assertEqual("查到了", await self.tools.call("read_images", {"id": "ptt:1"}), "再叫一次同一篇就認得出來")
        self.assertEqual([("read_images", {"id": "ptt:1"})], a.tools.ran)

    async def test_a_tool_this_job_did_not_turn_on_is_not_run(self):
        job = self.job(names=("chat_search",))
        self.ticket(job, "read_images", {"id": "ptt:1"})
        # 轉送端點只記這件有開的工具；這裡直接放一筆，看端點自己也擋
        self.assertEqual(ht.NOT_ENABLED, await self.tools.call("read_images", {"id": "ptt:1"}))
        self.assertEqual([], job.tools.ran)

    async def test_the_time_left_shrinks_with_how_long_the_call_waited(self):
        """Hermes 從轉送端點記下那筆就開始計時：這邊要扣掉已經等的，再留回程，趕在它逾時前回去。"""
        job = self.job()
        self.assertEqual(1.0, self.tools._deadline("chat_search", 0.0), "沒等多久：照 bot 的上限")
        self.tools.settings = HermesSettings(tools_key=KEY, tools_call_caps={"chat_search": 60.0},
                                             tools_hermes_timeouts={"chat_search": 30.0}, tools_reply_margin_seconds=2.0)
        self.assertAlmostEqual(3.0, self.tools._deadline("chat_search", 25.0), msg="Hermes 的逾時扣掉等的、再扣回程")
        self.ticket(job, age=29.0)
        self.assertEqual(ht.NO_TIME, await self.tools.call("chat_search", {"query": "卡池"}), "沒時間就不跑")
        self.assertEqual([], job.tools.ran)
        self.assertEqual(["no_time"], [c["outcome"] for c in job.tool_calls])

    async def test_a_tool_never_runs_past_the_time_its_job_is_stopped(self):
        """那件工作被叫停之後結果沒人收（讀圖還佔著顯示卡）：跑的時間不超過那件還剩的。"""
        self.assertAlmostEqual(0.3, self.tools._deadline("read_images", 0.0, 0.3))
        ended = self.job("chat-a")
        ended.ends_at = self.now[0]
        self.ticket(ended, "read_images", {"id": "ptt:1"})
        self.assertEqual(ht.NO_TIME, await self.tools.call("read_images", {"id": "ptt:1"}))
        self.assertEqual([], ended.tools.ran)
        slow = self.job("chat-b", runner=_Runner(delay=5.0))
        slow.ends_at = self.now[0] + 0.2
        self.ticket(slow, "read_images", {"id": "ptt:2"})
        loop = asyncio.get_running_loop()
        began = loop.time()
        self.assertEqual(ht.TIMED_OUT, await self.tools.call("read_images", {"id": "ptt:2"}))
        self.assertLess(loop.time() - began, 0.8, "照那件還剩的 0.2 秒停，不等 bot 的上限 1 秒")

    async def test_slow_and_failing_tools_answer_softly(self):
        slow = self.job("chat-a", runner=_Runner(delay=5.0))
        self.ticket(slow)
        self.assertEqual(ht.TIMED_OUT, await self.tools.call("chat_search", {"query": "卡池"}))
        broken = self.job("chat-b", runner=_Runner(error=RuntimeError("資料庫斷了")))
        self.ticket(broken, args={"query": "抽卡"})
        with self.assertLogs(ht.logger, "WARNING"):
            self.assertEqual(ht.FAILED, await self.tools.call("chat_search", {"query": "抽卡"}))
        self.assertEqual((["timeout"], ["error"]), ([c["outcome"] for c in slow.tool_calls],
                                                    [c["outcome"] for c in broken.tool_calls]))

    async def test_sponsor_jobs_never_log_the_query(self):
        """乾爹串的工作（log_queries=False）查詢字不進 log：那是乾爹私下問的。"""
        for log_queries, shown in ((True, True), (False, False)):
            with self.subTest(log_queries=log_queries):
                job = self.job(f"chat-{int(log_queries)}", log_queries=log_queries)
                self.ticket(job, args={"query": "祕密的查詢字"})
                with self.assertLogs(ht.logger, "INFO") as logs:
                    await self.tools.call("chat_search", {"query": "祕密的查詢字"})
                self.assertEqual(shown, "祕密的查詢字" in "\n".join(logs.output))


class _DocRunner(_Runner):
    """一件乾爹串工作的做檔工具的替身（開單就回）。"""

    def __init__(self, reply="已開始做（Word）。", **kwargs):
        super().__init__(reply, **kwargs)
        self.tools = [DOCUMENT_TOOL]


class DocumentToolTests(HermesToolsBase):
    """做檔經同一個工具端點：參數是整份內容，formats 是陣列（Hermes 會照 schema 改型別）。"""

    MARKDOWN = "# 這期配隊\n\n| 角色 | 定位 |\n|---|---|\n| 今汐 | 主C |\n"

    def setUp(self):
        super().setUp()
        self.tools.enable_calls()

    def doc_job(self, job_id="chat-a", runner=None):
        return self.job(job_id, runner=runner or _DocRunner(), names=("make_document",), log_queries=False)

    def claude_ticket(self, job, claude_args):
        """轉送端點從 Claude 回應記的那筆：照這件工具組的宣告只拿字串參數（`_ticket_recorder` 的寫法）。"""
        keys = string_params(job.tools.tools).get("make_document")
        job.tickets.append(("make_document", tool_args_key(claude_args, keys), self.now[0], "toolu_d"))

    async def test_a_document_call_is_claimed_however_hermes_retypes_the_formats(self):
        for label, claude_formats, hermes_formats in (("Hermes 把一個字串包成陣列", "docx", ["docx"]),
                                                       ("Hermes 沒改", "docx", "docx"),
                                                       ("兩邊都是陣列", ["docx", "pdf"], ["docx", "pdf"])):
            with self.subTest(label):
                runner = _DocRunner()
                job = self.doc_job(f"chat-{label}", runner)
                self.claude_ticket(job, {"content_markdown": self.MARKDOWN, "title": "配隊", "formats": claude_formats})
                hermes_args = {"content_markdown": self.MARKDOWN, "title": "配隊", "formats": hermes_formats}
                self.assertEqual("已開始做（Word）。", await self.tools.call("make_document", hermes_args))
                self.assertEqual([("make_document", hermes_args)], runner.ran, "參數照 Hermes 給的交給做檔工具")
                self.assertEqual([], job.tickets)
                self.jobs.unregister(f"chat-{label}")
        self.assertEqual([], self.alerts)

    async def test_the_content_never_reaches_the_log(self):
        """做檔的參數是整份內容：那件記不記查詢字都一樣，只記參數的鍵。"""
        job = self.job("chat-a", runner=_DocRunner(), names=("make_document",), log_queries=True)
        args = {"content_markdown": "# 群友的祕密企劃", "title": "祕密"}
        self.claude_ticket(job, args)
        with self.assertLogs(ht.logger, "INFO") as logs:
            await self.tools.call("make_document", args)
        self.assertNotIn("祕密", "\n".join(logs.output))
        self.assertIn("content_markdown", "\n".join(logs.output))

    async def test_two_jobs_with_the_same_content_are_asked_to_change_the_title(self):
        a, b = self.doc_job("chat-a"), self.doc_job("chat-b")
        args = {"content_markdown": self.MARKDOWN, "title": "配隊", "formats": ["docx"]}
        self.claude_ticket(a, args)
        self.claude_ticket(b, args)
        with self.assertLogs(ht.logger, "WARNING"):
            text = await self.tools.call("make_document", args)
        self.assertEqual(ht.AMBIGUOUS_DOCUMENT, text)
        self.assertIn("標題換一下", text)
        self.assertEqual([], a.tools.ran + b.tools.ran)

    async def test_a_slow_or_unmatched_order_says_try_later_not_answer_with_what_you_have(self):
        job = self.doc_job(runner=_DocRunner(delay=5.0))
        args = {"content_markdown": self.MARKDOWN, "title": "配隊"}
        self.claude_ticket(job, args)
        text = await self.tools.call("make_document", args)
        self.assertEqual(ht.NOT_DONE_DOCUMENT, text)
        self.assertNotIn("手上的資料", text, "叫它就手上的資料回答，它會把整份內容貼進回答")
        self.assertEqual(["timeout"], [c["outcome"] for c in job.tool_calls])
        with self.assertLogs(ht.logger, "WARNING"):
            self.assertEqual(ht.NOT_DONE_DOCUMENT, await self.tools.call("make_document", {"content_markdown": "別的"}))
        self.assertEqual([("hermes_tools", "unmatched")], [a[:2] for a in self.alerts], "對不上照樣通知群主")

    async def test_sixty_thousand_chinese_characters_fit_through_mcp(self):
        """整份內容在 MCP 請求本文裡：內容上限 6 萬字，客戶端把中文轉義成 \\uXXXX 時每字 6 bytes，約 360 KB。"""
        markdown = "# 長文\n" + "琇紫的攻略整理" * (60000 // 7)
        job = self.doc_job()
        args = {"content_markdown": markdown, "title": "長文", "formats": ["docx"]}
        self.claude_ticket(job, args)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "make_document", "arguments": args}}).encode()   # 預設把中文轉義
        self.assertGreater(len(body), 256 * 1024)
        gate = self.tools.app()
        async with gate.app.router.lifespan_context(gate.app), \
                httpx2.AsyncClient(transport=httpx2.ASGITransport(app=gate), base_url="http://discord-bot:5100",
                                   headers={"Authorization": f"Bearer {KEY}"}) as http:
            with self.assertLogs(ht.logger, "INFO"):
                response = await http.post("/mcp", content=body, headers={
                    "Accept": "application/json, text/event-stream", "Content-Type": "application/json",
                    "MCP-Protocol-Version": "2025-06-18"})
        self.assertEqual(200, response.status_code)
        result = response.json()["result"]
        self.assertFalse(result["isError"])
        self.assertEqual("已開始做（Word）。", result["content"][0]["text"])
        self.assertEqual(markdown, job.tools.ran[0][1]["content_markdown"])


class HttpTests(HermesToolsBase):
    """經 HTTP 的 MCP：金鑰、Host、工具清單；所有結果都不標錯誤（Hermes 會記成那個條目的錯）。"""

    def setUp(self):
        super().setUp()
        self.gate = self.tools.app()

    def serving(self):
        """MCP 的 session 管理器要跑著（uvicorn 的 lifespan 會開）；進出要在同一個 task 裡。"""
        return self.gate.app.router.lifespan_context(self.gate.app)

    def http(self, *, key=KEY, host="discord-bot:5100"):
        headers = {"Authorization": f"Bearer {key}"} if key is not None else {}
        return httpx2.AsyncClient(transport=httpx2.ASGITransport(app=self.gate), base_url=f"http://{host}",
                                  headers=headers)

    def client(self, *, host="discord-bot:5100", **kwargs):
        return Client(streamable_http_client(f"http://{host}/mcp", http_client=self.http(host=host, **kwargs)))

    async def post_initialize(self, **kwargs):
        body = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
        async with self.http(**kwargs) as http:
            return await http.post("/mcp", json=body,
                                   headers={"Accept": "application/json, text/event-stream", "Content-Type": "application/json"})

    async def test_the_key_and_the_host_are_checked(self):
        async with self.serving():
            for ready in (False, True):
                with self.subTest(ready=ready):
                    if ready:
                        self.tools.enable_calls()
                    self.assertEqual(200, (await self.post_initialize()).status_code)
                    self.assertEqual(401, (await self.post_initialize(key=None)).status_code)
                    self.assertEqual(401, (await self.post_initialize(key="x" * 32)).status_code)
                    self.assertNotEqual(200, (await self.post_initialize(host="evil.example:5100")).status_code)

    async def test_all_tools_are_visible_before_the_bot_is_ready(self):
        async with self.serving(), self.client() as client:
            listed = await client.list_tools()
        self.assertEqual(["chat_search", "read_images", "make_document"], [tool.name for tool in listed.tools])
        self.assertEqual(CHAT_SEARCH_TOOL["function"]["parameters"], listed.tools[0].input_schema)

    async def test_same_client_can_claim_a_document_only_once_after_startup(self):
        """啟動時連到的 Hermes 會沿用這個用戶端，不能讓探測期間的呼叫搶走製檔單。"""
        doc = self.job(runner=_DocRunner(), names=("make_document",), log_queries=False)
        args = {"content_markdown": "# 表格", "title": "報表", "formats": ["docx"]}
        self.ticket(doc, "make_document", args)
        async with self.serving(), self.client() as client:
            for name, params in (("chat_search", {"query": "活動"}), ("read_images", {"id": "ptt:1"}),
                                 ("make_document", args)):
                result = await client.call_tool(name, params)
                self.assertFalse(result.is_error, name)
                self.assertEqual(ht.STARTING, result.content[0].text, name)
            self.assertEqual([], self.alerts)
            self.assertEqual([], doc.tools.ran)
            self.tools.enable_calls()
            hit = await client.call_tool("make_document", args)
            self.assertEqual(doc.tools.reply, hit.content[0].text)
            with self.assertLogs(ht.logger, "WARNING"):
                replay = await client.call_tool("make_document", args)
            self.assertEqual(ht.NOT_DONE_DOCUMENT, replay.content[0].text)
            self.assertEqual([("make_document", args)], doc.tools.ran)

    async def test_stopping_disables_calls_even_with_a_valid_ticket(self):
        job = self.job()
        self.ticket(job)
        self.tools.enable_calls()
        await self.tools.stop()
        self.tools.enable_calls()  # 停機時還在執行的 on_ready 可能晚一步才回來。
        self.assertEqual(ht.STARTING, await self.tools.call("chat_search", {"query": "卡池"}))
        self.assertEqual(1, len(job.tickets))
        self.assertEqual([], job.tools.ran)

    async def test_every_result_is_plain_text(self):
        self.tools.enable_calls()
        job = self.job(runner=_Runner('{"error": "工具自己回的錯"}'))
        self.ticket(job)
        async with self.serving(), self.client() as client:
            with self.assertLogs(ht.logger, "INFO"):
                hit = await client.call_tool("chat_search", {"query": "卡池"})
                missed = await client.call_tool("chat_search", {"query": "對不上的"})
        for result, text in ((hit, '{"error": "工具自己回的錯"}'), (missed, ht.UNMATCHED)):
            self.assertFalse(result.is_error)
            self.assertIsNone(result.structured_content)
            self.assertEqual(text, result.content[0].text)


class StartStopTests(unittest.IsolatedAsyncioTestCase):
    """端點的開與關：內嵌在 bot 行程裡，不能搶 bot 的停止訊號、不能改 log 設定。"""

    def free_port(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            return sock.getsockname()[1]

    async def test_no_key_means_no_endpoint(self):
        tools = ht.HermesTools([CHAT_SEARCH_TOOL], settings=HermesSettings(tools_key=""))
        self.assertFalse(await tools.start())
        await tools.stop()

    async def test_it_listens_and_lets_go_of_the_port_without_touching_signals_or_logging(self):
        port = self.free_port()
        tools = ht.HermesTools([CHAT_SEARCH_TOOL], settings=HermesSettings(tools_key=KEY, tools_host="127.0.0.1",
                                                                            tools_port=port))
        sigint = signal.getsignal(signal.SIGINT)
        root = list(logging.getLogger().handlers)
        self.assertTrue(await tools.start())
        try:
            # 端點跟測試在同一個 event loop 上起來：負載高時第一次連線可能逾時，跟連不上一樣再試，連線等久一點
            for _ in range(100):
                try:
                    async with httpx2.AsyncClient(timeout=httpx2.Timeout(5.0, connect=15.0)) as http:
                        response = await http.post(f"http://127.0.0.1:{port}/mcp", json={})
                    break
                except (httpx2.ConnectError, httpx2.ConnectTimeout):
                    await asyncio.sleep(0.05)
            self.assertEqual(401, response.status_code, "沒帶金鑰")
            self.assertIs(sigint, signal.getsignal(signal.SIGINT), "SIGINT 留給 bot 的收尾")
            self.assertEqual(root, logging.getLogger().handlers)
        finally:
            await tools.stop()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", port))      # port 放出來了


if __name__ == "__main__":
    unittest.main()
