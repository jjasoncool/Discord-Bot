"""通知伺服器的共用密鑰（services/notify_server：NOTIFY_SHARED_SECRET、header X-Notify-Secret）。

守的底線：
  - 有設密鑰：沒帶或帶錯的通知回 401、不會排進處理；帶對的照常受理
  - 沒設密鑰：照常受理（升級順序不受限），但啟動時警告一次
  - 健康檢查不需要密鑰
  - Claude 網搜代查（search-mcp 在 SearXNG 壞掉時打）：沒設密鑰就不掛；密鑰不符 401、沒有查詢字 400；正好一件
    Hermes 工作在跑就記在那件工作的帳上（預算用完不查；花費、門檻、來源都算進那件），分不出來就記夜間；沒查成回 {"outcome": null}

不開 port：直接呼叫處理函式，請求是假物件；背景處理用假的 spawn 接住。
"""
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from services import notify_server  # noqa: E402
from sys_settings.notify_settings import NotifyServerSettings  # noqa: E402


def request(source="fb", headers=None):
    async def body():
        return {}
    return SimpleNamespace(match_info={"source": source}, headers=headers or {}, remote="172.18.0.3", json=body)


class NotifySecretTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.spawned = []

        def fake_spawn(coro, name=None):
            coro.close()
            self.spawned.append(name)

        self.enterContext(mock.patch.object(notify_server, "spawn", fake_spawn))

    def server(self, secret):
        return notify_server.NotifyServer(SimpleNamespace(), settings=NotifyServerSettings(shared_secret=secret))

    async def test_missing_or_wrong_secret_is_rejected(self):
        server = self.server("s3cret")
        for headers in ({}, {notify_server.SECRET_HEADER: "wrong"}):
            with self.subTest(headers=headers), self.assertLogs(notify_server.logger, "WARNING"):
                response = await server._handle_notify(request(headers=headers))
                self.assertEqual(401, response.status)
        self.assertEqual([], self.spawned, "沒通過驗證的通知不能排進處理")

    async def test_matching_secret_is_accepted(self):
        server = self.server("s3cret")
        response = await server._handle_notify(request(headers={notify_server.SECRET_HEADER: "s3cret"}))
        self.assertEqual(200, response.status)
        self.assertEqual(1, len(self.spawned))

    async def test_without_secret_everything_is_accepted_but_startup_warns(self):
        server = self.server("")
        response = await server._handle_notify(request())
        self.assertEqual(200, response.status)
        self.assertEqual(1, len(self.spawned))
        with self.assertLogs(notify_server.logger, "WARNING"):
            server._warn_if_unprotected()

    async def test_accepted_pushes_are_timestamped_and_rejections_counted(self):
        """機器人狀態面板看「爬蟲多久沒推送」靠這兩個數字：受理的記時刻，密鑰不符的計次。"""
        with mock.patch.dict(notify_server._last_notify_at, {}, clear=True), \
                mock.patch.object(notify_server, "_rejected_count", [0]), \
                mock.patch.object(notify_server, "_last_rejected_at", [0.0]):
            server = self.server("s3cret")
            before = notify_server.last_notify_at()
            self.assertNotIn("fb", before)
            await server._handle_notify(request(headers={notify_server.SECRET_HEADER: "s3cret"}))
            self.assertIn("fb", notify_server.last_notify_at(), "受理的推送要記下時刻")
            self.assertEqual(0, notify_server.rejected_count())
            with self.assertLogs(notify_server.logger, "WARNING"):
                await server._handle_notify(request(source="article", headers={}))
            self.assertEqual(1, notify_server.rejected_count())
            self.assertGreater(notify_server.last_rejected_at(), 0, "記下最後一次被拒的時刻，修好之後面板才會轉綠")
            self.assertNotIn("article", notify_server.last_notify_at(), "被拒的不算推送")

    async def test_health_check_needs_no_secret(self):
        response = await self.server("s3cret")._handle_health(request())
        self.assertEqual(200, response.status)


class EverySenderCarriesTheSecretTests(unittest.TestCase):
    """爬蟲程式裡每一個打 bot /notify 的 POST 都要帶 notify_headers()：密鑰只做一半（有的呼叫帶、有的沒帶）等於沒做。"""

    def test_every_notify_post_in_the_scraper_sends_the_header(self):
        import ast
        from pathlib import Path

        scraper_dir = Path(SRC_DIR) / "scraper"
        notify_posts, missing = [], []
        for path in scraper_dir.rglob("*.py"):
            rel = path.relative_to(scraper_dir).as_posix()
            if rel.startswith("tests/") or "__pycache__" in rel:
                continue
            source = path.read_text(encoding="utf-8")
            # 以「函式」為單位看：網址常先放進變數再 post，所以只看 post 那一行會漏掉
            for func in ast.walk(ast.parse(source)):
                if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                body = ast.get_source_segment(source, func) or ""
                if "/notify" not in body and "NOTIFY_URL" not in body:
                    continue
                for node in ast.walk(func):
                    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "post"):
                        continue
                    notify_posts.append(f"{rel}:{node.lineno}")
                    headers = [kw.value for kw in node.keywords if kw.arg == "headers"]
                    carries = any(isinstance(v, ast.Call) and getattr(v.func, "id", getattr(v.func, "attr", "")) == "notify_headers"
                                  for v in headers)
                    if not carries:
                        missing.append(f"{rel}:{node.lineno}")
        self.assertGreaterEqual(len(notify_posts), 2, f"打 /notify 的地方應該不只這些：{notify_posts}（守衛掃錯位置了）")
        self.assertEqual([], missing, "這些 POST 沒帶 headers=notify_headers()，密鑰會做一半")



class ClaudeWebSearchEndpointTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from services import llm_proxy
        from services.claude_usage import Charge, Notice

        self.llm_proxy, self.Charge, self.Notice = llm_proxy, Charge, Notice
        self.enterContext(mock.patch.object(notify_server, "RELAY_JOBS", llm_proxy.RelayJobs()))
        self.calls = []
        self.outcome = None

        self.cost = 0.0
        self.notices = []

        async def fake_search(query, *, charge=None, call=None, kind="general", daily_limit=10):
            self.calls.append((query, kind, call.charge))
            call.spent_usd += self.cost
            call.notices.extend(self.notices)
            return self.outcome

        self.enterContext(mock.patch("services.llm_service.claude_web_search", fake_search))

    def server(self, secret="s3cret"):
        return notify_server.NotifyServer(SimpleNamespace(), settings=NotifyServerSettings(shared_secret=secret))

    def post(self, body, secret="s3cret"):
        async def read():
            return body
        return SimpleNamespace(headers={notify_server.SECRET_HEADER: secret}, remote="172.18.0.9", json=read)

    async def test_the_paid_endpoint_needs_a_secret(self):
        def mounted(server):
            return any(getattr(r.resource, "canonical", "") == "/claude/web_search" for r in server._app.router.routes())

        self.assertFalse(mounted(self.server("")), "沒設密鑰就不開（會花錢）")
        self.assertTrue(mounted(self.server()))
        with self.assertLogs(notify_server.logger, "WARNING"):
            self.assertEqual(401, (await self.server()._handle_claude_web_search(self.post({"query": "q"}, secret="x"))).status)
        self.assertEqual(400, (await self.server()._handle_claude_web_search(self.post({"query": " "}))).status)
        self.assertEqual([], self.calls)

    async def test_the_cost_goes_to_the_one_running_job_or_to_nightly(self):
        from llm.retrievers.web import WebResult, WebRetrievalOutcome

        self.outcome = WebRetrievalOutcome(results=[WebResult(title="t", url="https://a.example", snippet="", engine="claude")],
                                           answers=["重點"], meta={"source": "claude"})
        server = self.server()
        response = await server._handle_claude_web_search(self.post({"query": "輝達", "kind": "news"}))
        body = __import__("json").loads(response.body)
        self.assertEqual(["https://a.example"], [hit["url"] for hit in body["results"]])
        self.assertEqual(("nightly", "web_fallback", None, "hermes"),
                         (self.calls[-1][2].workspace, self.calls[-1][2].feature, self.calls[-1][2].user_id, self.calls[-1][2].ref))
        job = self.llm_proxy.RelayJob(charge=self.Charge("sponsor", "research", user_id="7", ref="r1"), model="m", budget_usd=2, max_output_tokens=16000)
        notify_server.RELAY_JOBS.register("job-1", job)
        self.cost, self.notices = 0.05, [self.Notice("user:7", 0.8, 8.0, 10.0)]
        await server._handle_claude_web_search(self.post({"query": "輝達"}))
        charge = self.calls[-1][2]
        self.assertEqual(("sponsor", "web_fallback", "7", "job-1"), (charge.workspace, charge.feature, charge.user_id, charge.ref))
        self.assertEqual(["https://a.example"], job.sources, "交報告時要附上")
        self.assertAlmostEqual(0.05, job.spent_usd, msg="花費算進那件工作（預算、報告）")
        self.assertEqual(["user:7"], [n.scope for n in job.notices], "新跨過的門檻交給那件工作轉告")
        self.cost, self.notices = 0.0, []
        await server._handle_claude_web_search(self.post({"query": "輝達"}))
        self.assertEqual(["https://a.example"], job.sources, "同一個來源不重複記")
        notify_server.RELAY_JOBS.register("job-2", job)
        await server._handle_claude_web_search(self.post({"query": "輝達"}))
        self.assertEqual("nightly", self.calls[-1][2].workspace, "分不出是哪件就記夜間")
        self.outcome = None
        response = await server._handle_claude_web_search(self.post({"query": "輝達"}))
        self.assertEqual({"outcome": None}, __import__("json").loads(response.body))

    async def test_a_job_out_of_budget_gets_no_search(self):
        job = self.llm_proxy.RelayJob(charge=self.Charge("sponsor", "research", user_id="7", ref="r1"), model="m",
                                      budget_usd=2, max_output_tokens=16000, spent_usd=2.0)
        notify_server.RELAY_JOBS.register("job-1", job)
        with self.assertLogs(notify_server.logger, "INFO"):
            response = await self.server()._handle_claude_web_search(self.post({"query": "輝達"}))
        self.assertEqual({"outcome": None}, __import__("json").loads(response.body))
        self.assertEqual([], self.calls)


if __name__ == "__main__":
    unittest.main()
