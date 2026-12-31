"""交給 Hermes 的長工作（`services/hermes_jobs.py`），對著本機一個假的 Hermes API server。

守的底線：
  - 轉送標頭可能帶的兩種值都登記成同一件工作、結束後全部取消登記：轉送端點靠這個認工作、記帳
  - 開 run 不帶 `Idempotency-Key`（帶了報告會留在 Hermes 24 小時）；送出後斷線不重送：重送可能開出第二件
  - 時間或花費到八成先請它收尾，超過時間叫停；等轉送與結算寫完才讀花費，等不到標成可能少算
  - 被取消、出錯也叫停、刪 session、取消登記；對話工作收完才放位子
  - 題目裡會被當成引用的 `@`（`@file:` 這類）補空白、圖片只收 `data:` 網址：不然群友一句話就讓 Hermes 讀檔

同檔另有對話 profile 與排隊、題目指紋、單件收尾（`run_recorded`）、工作表、身分檔幾組。
"""
import asyncio
import copy
import dataclasses
import itertools
import os
import re
import sys
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aiohttp import web
from aiohttp.test_utils import TestServer

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from pydantic import ValidationError  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.prompt import prompt_builder  # noqa: E402
from services import hermes_jobs as hj  # noqa: E402
from services.claude_usage import SPONSOR, Charge, Notice  # noqa: E402
from services.llm_proxy import RelayJob, RelayJobs, input_mark  # noqa: E402
from sys_settings.hermes_settings import HermesSettings  # noqa: E402
from utils import hot_files  # noqa: E402

@contextmanager
def _context(value):
    yield value


JOB = "research-test-1"
#: 照 Hermes 0.22.5 的算法算好的值（agent/prompt_cache_scope.py：sha256("api_server|<route>|<generation>")）
JOB_GWK = "gwk_8c0bfd381d9db31672faf59c"
CHAT_KEY = "c" * 20
_CLEANUP_STEP = hj._CLEANUP_POLL_SECONDS
#: 巢狀深到解 JSON 時會丟 RecursionError 的本文
DEEP = "[" * 200_000 + "]" * 200_000


class FakeHermes:
    """本機的假 Hermes API：記下收到的請求；回什麼照測試填的欄位與佇列（statuses、start_replies、delete_replies…）。"""

    def __init__(self):
        self.runs_posted = []
        self.statuses = []          # 每次 GET 依序回的 status；用完停在最後一個
        self.start_replies = []     # 每次 POST /v1/runs 依序回的 (狀態碼, body, headers)
        self.deleted = []
        self.delete_replies = []
        self.controls = []
        self.control_status = 200
        self.output = "研究報告"
        self.on_poll = None
        self.get_fail = 0
        self.sessions = []          # GET /api/sessions 列的 id（照 limit／offset 分頁）
        self.list_status = 200

    def app(self):
        """預設那份的路徑，加上 `/p/chat` 底下一模一樣的一份（照 Hermes：具名 profile 各用自己的金鑰，不認得的 404）。"""
        self.seen = []        # （profile, 方法, 路徑）
        app = web.Application(middlewares=[self.profile_gate])
        for prefix in ("", "/p/{profile}"):
            app.router.add_post(prefix + "/v1/runs", self.post_run)
            app.router.add_get(prefix + "/v1/runs/{run_id}", self.get_run)
            app.router.add_post(prefix + "/v1/runs/{run_id}/{action}", self.control)
            app.router.add_delete(prefix + "/api/sessions/{sid}", self.delete)
            app.router.add_get(prefix + "/api/sessions", self.list_sessions)
            app.router.add_get(prefix + "/v1/models", self.models)
        return app

    async def models(self, request):
        return web.json_response({"object": "list", "data": [{"id": "hermes-agent", "object": "model"}]})

    async def list_sessions(self, request):
        if self.list_status != 200:
            return web.json_response({"error": {"code": "session_db_unavailable"}}, status=self.list_status)
        limit, offset = int(request.query["limit"]), int(request.query["offset"])
        page = self.sessions[offset:offset + limit]
        return web.json_response({"object": "list", "data": [{"id": sid, "title": None} for sid in page],
                                  "has_more": offset + limit < len(self.sessions)})

    @web.middleware
    async def profile_gate(self, request, handler):
        profile = request.match_info.get("profile")
        keys = {None: "k" * 20, "chat": CHAT_KEY}
        if profile not in keys:
            return web.json_response({"error": {"code": "profile_not_found"}}, status=404)
        if request.headers.get("Authorization") != f"Bearer {keys[profile]}":
            return web.json_response({"error": {"code": "invalid_api_key"}}, status=401)
        self.seen.append((profile, request.method, request.path))
        return await handler(request)

    async def post_run(self, request):
        self.runs_posted.append((dict(request.headers), await request.json()))
        if self.start_replies:
            status, body, headers = self.start_replies.pop(0)
            if isinstance(body, str):
                # 字串原樣當本文（解不開的 JSON 用）
                return web.Response(text=body, status=status, headers=headers, content_type="application/json")
            return web.json_response(body, status=status, headers=headers)
        return web.json_response({"run_id": "run_abc", "status": "started", "replayed": False}, status=202)

    async def get_run(self, request):
        if self.get_fail:
            self.get_fail -= 1
            return web.json_response({"error": {"code": "boom"}}, status=500)
        if self.on_poll:
            self.on_poll()
        status = self.statuses.pop(0) if len(self.statuses) > 1 else (self.statuses[0] if self.statuses else "running")
        # 被叫停的 run 沒有報告（Hermes 的 cancelled 不帶 final_response 的報告）
        return web.json_response({"run_id": request.match_info["run_id"], "status": status, "admission_id": "adm_1",
                                  "execution_generation": 3, "output": self.output if status == "completed" else ""})

    async def control(self, request):
        body = await request.json() if request.can_read_body else None
        self.controls.append((request.match_info["action"], body))
        return web.json_response({"accepted": True}, status=self.control_status)

    async def delete(self, request):
        self.deleted.append(request.match_info["sid"])
        if self.delete_replies:
            status, body = self.delete_replies.pop(0)
            return web.json_response(body, status=status)
        return web.json_response({"deleted": True})


class HermesTestBase(unittest.IsolatedAsyncioTestCase):
    """sleep 不真的睡：只把 `self.now` 往前推、記進 `self.slept`，時間上限與輪詢都照這個鐘算。"""

    async def asyncSetUp(self):
        self.hermes = FakeHermes()
        self.server = TestServer(self.hermes.app())
        await self.server.start_server()
        self.addAsyncCleanup(self.server.close)
        self.jobs = RelayJobs()
        self.now = [0.0]
        self.slept = []

        async def sleep(seconds):
            self.slept.append(seconds)
            self.now[0] += seconds
            await asyncio.sleep(0)

        settings = HermesSettings(api_key="k" * 20, api_url=str(self.server.make_url("/")), job_poll_seconds=5,
                                  job_stop_grace_seconds=30, job_settle_wait_seconds=2, job_max_poll_errors=3,
                                  soul_path="")
        self.runner = hj.HermesJobs(settings, jobs=self.jobs, sleep=sleep, clock=lambda: self.now[0])

    def spec(self, **kw):
        base = dict(job_id=JOB, charge=Charge(SPONSOR, "research", user_id="7", ref=JOB), model="claude-sonnet-5-5",
                    budget_usd=2.0, max_seconds=900, input="查一下這個", instructions="用繁體中文寫報告")
        base.update(kw)
        return hj.JobSpec(**base)


class HermesJobsTests(HermesTestBase):
    """一件工作從開 run 到收尾：開不開得成、請它收尾、叫停、讀花費、刪 session、取消登記。"""

    def test_job_ids_and_the_keys_hermes_sends(self):
        self.assertEqual((JOB, JOB_GWK), hj.affinity_keys(JOB))
        # 工作編號直接當 Hermes 的 session id：只收英數小寫與連字號
        for bad in ("", "Research-1", "a/b", "a..b", "cron_20261126_010101", "x" * 65, "a:b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                hj.check_job_id(bad)

    async def test_a_job_runs_to_completion_and_is_cleaned_up(self):
        self.hermes.statuses = ["queued", "running", "completed"]
        seen = {}

        def during():
            job = self.jobs.get(JOB)
            seen["both"] = job is not None and self.jobs.get(JOB_GWK) is job
            if job is not None and "spent" not in seen:
                job.spent_usd += 0.42
                job.notices.append(Notice("user:7", 0.8, 8.0, 10.0))
                job.sources.append("https://a.example")
                job.lookups.append({"tool": "search", "query": "何意味"})
                seen["spent"] = True

        self.hermes.on_poll = during
        result = await self.runner.run(self.spec())
        headers, body = self.hermes.runs_posted[0]
        self.assertEqual(f"Bearer {'k' * 20}", headers["Authorization"])
        self.assertNotIn("Idempotency-Key", headers, "帶了 Hermes 會把報告全文留 24 小時")
        self.assertEqual({"input": "查一下這個", "session_id": JOB, "model": "claude-sonnet-5-5", "provider": "claude-sponsor",
                          "instructions": "用繁體中文寫報告"}, body)
        self.assertTrue(seen["both"], "子代理與主回合帶的值都認得到這件工作")
        self.assertEqual(("completed", "研究報告", "run_abc"), (result.status, result.output, result.run_id))
        self.assertAlmostEqual(0.42, result.spent_usd)
        self.assertEqual(["user:7"], [n.scope for n in result.notices])
        self.assertEqual(["https://a.example"], result.sources)
        self.assertEqual([{"tool": "search", "query": "何意味"}], result.lookups, "在 search-mcp 查了什麼也帶回來")
        self.assertEqual([JOB], self.hermes.deleted, "讀完報告才刪 session")
        self.assertIsNone(self.jobs.get(JOB))
        self.assertIsNone(self.jobs.get(JOB_GWK), "結束後別名也取消登記")
        self.assertTrue(result.cost_complete)

    async def test_a_single_request_returns_the_reservation_estimate_separately(self):
        """代判的第二輪要從預扣估計扣出餘額。假轉送端分別記下預扣與實付，兩者都要傳回。"""
        self.hermes.statuses = ["completed"]

        def during():
            job = self.jobs.get(JOB)
            self.assertTrue(job.single_request)
            job.last_estimate_usd = 0.045
            job.spent_usd = 0.007

        self.hermes.on_poll = during
        result = await self.runner.run(self.spec(single_request=True, allowed_tools=frozenset()))
        self.assertEqual((result.estimate_usd, result.spent_usd), (0.045, 0.007))

    async def test_the_provider_follows_the_workspace(self):
        self.hermes.statuses = ["completed"]
        await self.runner.run(self.spec(job_id="nightly-1", charge=Charge("nightly", "nightly", ref="nightly-1")))
        self.assertEqual("claude-nightly", self.hermes.runs_posted[0][1]["provider"], "兩個工作區的轉送網址不同")

    async def test_the_caller_learns_the_run_id_and_a_running_job_id_is_refused(self):
        self.hermes.statuses = ["running", "completed"]
        started = []

        async def on_started(run_id):
            started.append(run_id)
            with self.assertRaises(ValueError):
                await self.runner.run(self.spec())

        await self.runner.run(self.spec(), on_started=on_started)
        self.assertEqual(["run_abc"], started)
        self.assertEqual(1, len(self.hermes.runs_posted), "同一個工作編號在跑時不再開一件")
        await self.runner.run(self.spec(), on_started=started.append)
        self.assertEqual(["run_abc", "run_abc"], started, "一般函式也行")

    async def test_busy_or_draining_is_retried_and_other_refusals_mean_not_started(self):
        self.hermes.start_replies = [(429, {"error": {"code": "rate_limit_exceeded"}}, {"Retry-After": "3"}),
                                     (503, {"error": {"code": "gateway_draining"}}, {"Retry-After": "1"})]
        self.hermes.statuses = ["completed"]
        result = await self.runner.run(self.spec())
        self.assertEqual("completed", result.status)
        self.assertEqual(3, len(self.hermes.runs_posted))
        self.assertEqual([3.0, 1.0], self.slept[:2], "照 Retry-After 等")
        for status, code in ((409, "permission_denied"), (503, "admission_queued"), (400, "invalid_params")):
            with self.subTest(code=code):
                self.hermes.start_replies = [(status, {"error": {"code": code}}, {})]
                with self.assertLogs(hj.logger, "WARNING"):
                    result = await self.runner.run(self.spec())
                self.assertEqual("start_failed", result.status)
                self.assertIn(code, result.error)
                self.assertIsNone(self.jobs.get(JOB), "沒開成也取消登記")
        self.assertEqual([JOB], self.hermes.deleted, "沒開成就不刪 session")

    async def test_a_reply_that_cannot_be_parsed_is_handled_by_its_status_alone(self):
        for label, body in (("不是 JSON", "<html>壞了</html>"), ("巢狀太深", DEEP)):
            with self.subTest(label):
                self.hermes.start_replies = [(400, body, {})]
                with self.assertLogs(hj.logger, "WARNING"):
                    result = await self.runner.run(self.spec())
                self.assertEqual("start_failed", result.status, "讀不懂的本文當成空的、照狀態碼處理，不往外丟")
                self.assertIsNone(self.jobs.get(JOB), "沒開成也取消登記")

    async def test_a_dropped_connection_is_not_resent_and_the_session_is_cleaned(self):
        """送出後斷線分不出 Hermes 收下了沒：重送可能開出第二件，所以只送一次、算沒開成，並盡力刪掉那個 session。"""
        import aiohttp

        calls = []

        async def broken(method, path, **kwargs):
            calls.append((method, path))
            if method == "POST":
                raise aiohttp.ServerDisconnectedError("斷了")
            return 200, {}, {}

        self.runner._request = broken
        with self.assertLogs(hj.logger, "WARNING"):
            result = await self.runner.run(self.spec())
        self.assertEqual("start_failed", result.status)
        self.assertEqual([("POST", "/v1/runs"), ("DELETE", f"/api/sessions/{JOB}")], calls, "題目不留在 Hermes")
        self.assertIsNone(self.jobs.get(JOB), "沒開成也取消登記：Hermes 那邊就算開起來了，打轉送也會被拒")

    async def test_a_refused_connection_is_retried(self):
        """連都沒連上（Hermes 正在重啟）：請求沒送出去，重送不會開出第二件。"""
        import aiohttp
        from unittest import mock as umock

        attempts = []
        real = self.runner._request

        async def flaky(method, path, **kwargs):
            if method == "POST" and not attempts:
                attempts.append(1)
                raise aiohttp.ClientConnectorError(umock.Mock(host="hermes", port=8642, ssl=None),
                                                   OSError(111, "Connection refused"))
            return await real(method, path, **kwargs)

        self.runner._request = flaky
        self.hermes.statuses = ["completed"]
        result = await self.runner.run(self.spec())
        self.assertEqual("completed", result.status)
        self.assertEqual(1, len(self.hermes.runs_posted), "第二次才真的送到")

    async def test_without_the_api_key_nothing_is_started_or_registered(self):
        self.runner.settings = HermesSettings(api_key="", api_url="http://x")
        result = await self.runner.run(self.spec())
        self.assertEqual("start_failed", result.status)
        self.assertIn("HERMES_API_KEY", result.error)
        self.assertEqual([], self.hermes.runs_posted)

    async def test_a_job_near_its_limit_is_asked_to_wrap_up_then_stopped(self):
        self.hermes.statuses = ["running"]

        def after_stop():
            if any(action == "stop" for action, _ in self.hermes.controls):
                self.hermes.statuses = ["cancelled"]

        self.hermes.on_poll = after_stop
        with self.assertLogs(hj.logger, "WARNING"):
            result = await self.runner.run(self.spec(max_seconds=30))
        self.assertEqual("timeout", result.status)
        self.assertEqual("", result.output, "被叫停的 run 沒有報告")
        self.assertEqual([("steer", {"input": hj.WRAP_UP_TEXT}), ("stop", None)], self.hermes.controls,
                         "八成時先請它收尾一次，到頂才叫停")

    async def test_spending_near_the_budget_also_asks_for_a_wrap_up(self):
        self.hermes.statuses = ["running", "running", "completed"]

        def spend():
            job = self.jobs.get(JOB)
            if job is not None:
                job.spent_usd = 1.7      # 預算 2 的八成以上

        self.hermes.on_poll = spend
        result = await self.runner.run(self.spec())
        self.assertEqual("completed", result.status)
        self.assertEqual([("steer", {"input": hj.WRAP_UP_TEXT})], self.hermes.controls)

    async def test_the_next_requests_estimate_counts_toward_the_wrap_up(self):
        self.hermes.statuses = ["running", "running", "completed"]

        def spend():
            job = self.jobs.get(JOB)
            if job is not None:
                job.spent_usd, job.last_estimate_usd = 1.2, 0.5     # 1.2 還不到八成，加上下一次就到了

        self.hermes.on_poll = spend
        await self.runner.run(self.spec())
        self.assertEqual([("steer", {"input": hj.WRAP_UP_TEXT})], self.hermes.controls)

    async def test_a_restarted_hermes_reports_unknown_and_the_job_is_given_up(self):
        self.hermes.statuses = ["unknown"]
        with self.assertLogs(hj.logger, "WARNING"):
            result = await self.runner.run(self.spec())
        self.assertEqual("lost", result.status)
        self.assertEqual([("resolve-unknown", {"admission_id": "adm_1", "execution_generation": 3})], self.hermes.controls,
                         "照它要的兩個欄位回一次；不叫停（叫停會被拒）")
        self.assertLess(self.now[0], 60, "不等到時間上限")

    async def test_a_cancelled_run_cleans_up_hermes(self):
        self.hermes.statuses = ["running"]
        task = asyncio.get_running_loop().create_task(self.runner.run(self.spec()))
        for _ in range(200):
            await asyncio.sleep(0)
            if self.slept:
                break
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual([("stop", None)], self.hermes.controls)
        self.assertEqual([JOB], self.hermes.deleted)
        self.assertIsNone(self.jobs.get(JOB))

    async def test_cleanup_stops_and_deletes(self):
        await self.runner.cleanup(JOB, run_id="run_old")
        self.assertEqual([("stop", None)], self.hermes.controls)
        self.assertEqual([JOB], self.hermes.deleted)

    async def test_a_job_that_never_stops_is_given_up_after_the_grace(self):
        self.hermes.statuses = ["running"]
        with self.assertLogs(hj.logger, "WARNING"):
            result = await self.runner.run(self.spec(max_seconds=10))
        self.assertEqual("timeout", result.status)
        # 上限 10 秒＋叫停後的寬限 30 秒（asyncSetUp 設的），最後 10 秒是輪詢間隔的餘裕
        self.assertLessEqual(self.now[0], 10 + 30 + 10, "叫停後最多再等 grace")

    async def test_losing_hermes_gives_up_and_stops(self):
        self.hermes.statuses = ["running"]
        self.hermes.get_fail = 99
        with self.assertLogs(hj.logger, "WARNING"):
            result = await self.runner.run(self.spec())
        self.assertEqual("lost", result.status)
        self.assertEqual(["stop"], [action for action, _ in self.hermes.controls])

    async def test_cost_is_read_after_the_last_settlement_lands(self):
        self.hermes.statuses = ["completed"]
        waited = asyncio.Event()
        real_sleep = self.runner._sleep

        async def sleep(seconds):
            if seconds == 0.2:      # 等結算的那個迴圈
                waited.set()
            await real_sleep(seconds)

        self.runner._sleep = sleep

        def during():
            job = self.jobs.get(JOB)
            if job is not None and job.settling == 0 and job.spent_usd == 0:
                job.settling = 1

                async def land():
                    await waited.wait()     # 只有 run 真的在等結算時才寫完
                    job.spent_usd += 0.3
                    job.settling -= 1
                asyncio.get_running_loop().create_task(land())

        self.hermes.on_poll = during
        result = await self.runner.run(self.spec())
        self.assertAlmostEqual(0.3, result.spent_usd)
        self.assertTrue(result.cost_complete)

    async def test_a_settlement_that_never_lands_is_flagged(self):
        self.hermes.statuses = ["completed"]

        def stuck():
            job = self.jobs.get(JOB)
            if job is not None:
                job.settling = 1

        self.hermes.on_poll = stuck
        with self.assertLogs(hj.logger, "WARNING"):
            result = await self.runner.run(self.spec())
        self.assertFalse(result.cost_complete, "花費可能少算，以用量帳為準")

    async def test_the_session_is_deleted_once_its_turn_is_done(self):
        self.hermes.statuses = ["completed"]
        self.hermes.delete_replies = [(409, {"error": {"code": "session_active_turn"}})]
        await self.runner.run(self.spec())
        self.assertEqual([JOB, JOB], self.hermes.deleted)
        self.hermes.delete_replies = [(500, {"error": {"code": "session_db_unavailable"}})]
        self.hermes.deleted.clear()
        await self.runner.run(self.spec())
        self.assertEqual([JOB, JOB], self.hermes.deleted, "5xx 也等一下再刪（回合還沒停下時刪會回錯）")
        self.hermes.delete_replies = [(500, {"error": {"code": "session_db_unavailable"}})] * hj._DELETE_ATTEMPTS
        with self.assertLogs(hj.logger, "WARNING"):
            await self.runner.run(self.spec())

    async def test_steer_and_stop_only_reach_a_running_job(self):
        self.assertFalse(await self.runner.steer(JOB, "多查一點"), "沒在跑")
        self.hermes.statuses = ["running", "running", "completed"]
        results = {}

        def during():
            if "steer" not in results:
                results["steer"] = asyncio.get_running_loop().create_task(self.runner.steer(JOB, "多查一點"))

        self.hermes.on_poll = during
        await self.runner.run(self.spec())
        self.assertTrue(await results["steer"])
        self.assertIn(("steer", {"input": "多查一點"}), self.hermes.controls)
        self.hermes.control_status = 409
        self.runner._runs[JOB] = ("run_abc", None)   # 給一個 run id，stop 才送得出去（這次 Hermes 回 409）
        with self.assertLogs(hj.logger, "WARNING"):
            self.assertFalse(await self.runner.stop(JOB))


class HermesProfileTests(HermesTestBase):
    """具名的 profile（對話用）：每個請求都走 `/p/chat`、用它自己的金鑰；沒設金鑰就不開；轉送認得它的標頭值。"""

    def chat_runner(self, chat_key=CHAT_KEY):
        settings = self.runner.settings.model_copy(update={"chat_api_key": chat_key})
        return hj.HermesJobs(settings, jobs=self.jobs, sleep=self.runner._sleep, clock=self.runner._clock)

    async def test_the_probe_lists_the_chat_profiles_models_with_its_key(self):
        self.assertEqual((True, "通"), await self.chat_runner().probe_chat())
        self.assertEqual([("chat", "GET", "/p/chat/v1/models")], self.hermes.seen)
        self.assertEqual((False, "回 HTTP 401"), await self.chat_runner("x" * 20).probe_chat())
        self.assertEqual((True, "沒設 HERMES_CHAT_API_KEY"), await self.chat_runner("").probe_chat())
        self.assertEqual((False, "沒設 HERMES_CHAT_API_KEY"), await self.chat_runner("").probe_chat(required=True),
                         "呼叫端說一定要有（有 Claude 金鑰）時，沒設就是不通")
        self.assertEqual(1, len(self.hermes.seen), "沒設金鑰就不連")
        settings = self.runner.settings.model_copy(update={"chat_api_key": CHAT_KEY, "api_url": "http://127.0.0.1:9/"})
        ok, text = await hj.HermesJobs(settings, jobs=self.jobs).probe_chat()
        self.assertFalse(ok)
        self.assertTrue(text.startswith("連不上"), text)

    async def test_every_request_of_a_chat_job_goes_to_the_chat_profile(self):
        runner = self.chat_runner()
        self.hermes.statuses = ["running", "completed"]
        steered = {}

        def during():
            if "task" not in steered:
                steered["task"] = asyncio.get_running_loop().create_task(runner.steer("chat-1", "補一句"))

        self.hermes.on_poll = during
        result = await runner.run(self.spec(job_id="chat-1", profile="chat"))
        self.assertEqual("completed", result.status)
        self.assertTrue(await steered["task"])
        self.assertEqual({"chat"}, {profile for profile, _m, _p in self.hermes.seen})
        self.assertEqual({("POST", "/p/chat/v1/runs"), ("GET", "/p/chat/v1/runs/run_abc"),
                          ("POST", "/p/chat/v1/runs/run_abc/steer"), ("DELETE", "/p/chat/api/sessions/chat-1")},
                         {(m, p) for _profile, m, p in self.hermes.seen})

    async def test_a_chat_job_without_its_key_does_not_start(self):
        result = await self.chat_runner("").run(self.spec(job_id="chat-1", profile="chat"))
        self.assertEqual("start_failed", result.status)
        self.assertIn("HERMES_CHAT_API_KEY", result.error)
        self.assertEqual(([], None), (self.hermes.seen, self.jobs.get("chat-1")), "沒送出、沒登記")
        with self.assertRaises(ValueError):
            await self.runner.run(self.spec(job_id="other-1", profile="other"))

    async def test_a_chat_job_sends_its_options_and_list_input_and_is_not_asked_to_wrap_up(self):
        runner = self.chat_runner()
        self.hermes.statuses = ["running"] * 3 + ["completed"]
        message = [{"role": "user", "content": [{"type": "text", "text": "看這張圖"},
                                                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
        spec = self.spec(job_id="chat-1", profile="chat", input=message, instructions="人設", wrap_up_at=None,
                         model_options={"reasoning_effort": "low"}, poll_seconds=1, max_seconds=2)
        result = await runner.run(spec)
        self.assertEqual("timeout", result.status, "到頂照樣叫停")
        _headers, body = self.hermes.runs_posted[0]
        self.assertEqual({"input": message, "session_id": "chat-1", "model": "claude-sonnet-5-5",
                          "provider": "claude-sponsor", "instructions": "人設",
                          "model_options": {"reasoning_effort": "low"}}, body)
        self.assertNotIn("steer", [action for action, _ in self.hermes.controls], "對話不請它收尾")
        self.assertEqual(1, self.slept[0], "照這件的間隔問狀態")

    async def test_a_list_input_must_end_with_the_user(self):
        for bad in ([], [{"role": "assistant", "content": "x"}], [{"role": "user", "content": "x"}, "y"], 3):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                await self.runner.run(self.spec(input=bad))
        self.assertEqual([], self.hermes.runs_posted, "不先送出去")

    async def test_the_chat_tools_are_registered_on_the_relay_job(self):
        runner = self.chat_runner()
        tools = object()
        authorize = mock.AsyncMock(return_value=True)
        seen = {}

        def during():
            job = self.jobs.get("chat-1")
            if job is not None and not seen:
                self.assertIs(job.authorize, authorize)
                seen.update(tools=job.tools, names=job.tool_names, allowed=job.allowed_tools, log=job.log_queries,
                            check=job.tool_check)
                job.tool_calls.append({"tool": "chat_search"})

        self.hermes.statuses = ["running", "completed"]
        self.hermes.on_poll = during
        result = await runner.run(self.spec(
            job_id="chat-1", profile="chat", tools=tools, authorize=authorize, tool_names={"chat_search"},
            allowed_tools=frozenset({"mcp__bot_chat__chat_search"}), log_queries=False))
        self.assertEqual(dict(tools=tools, names=frozenset({"chat_search"}),
                              allowed=frozenset({"mcp__bot_chat__chat_search"}), log=False, check="enforce"), seen,
                         "對話 profile 的照授權表擋")
        self.assertEqual([{"tool": "chat_search"}], result.tool_calls)

    async def test_document_preflight_registers_no_tool_grant(self):
        """查證前要確認製檔工具在線，但這次模型不能藉此開單。"""
        seen = []

        def during():
            job = self.jobs.get("chat-1")
            if job is not None:
                seen.append((job.requires_document_tool, job.allowed_tools))

        self.hermes.statuses = ["running", "completed"]
        self.hermes.on_poll = during
        await self.chat_runner().run(self.spec(job_id="chat-1", profile="chat", requires_document_tool=True,
                                              allowed_tools=frozenset()))
        self.assertTrue(seen)
        self.assertEqual({(True, frozenset())}, set(seen))

    async def test_default_profile_jobs_register_their_tools_to_be_enforced(self):
        """交辦研究、夜間走預設 profile：放行名單照樣登記，轉送端點照預設 profile 的規則擋（MCP 工具照授權表拿掉、
        內建工具只放行技能與待辦）。"""
        seen = {}

        def during():
            job = self.jobs.get(JOB)
            if job is not None and not seen:
                seen.update(allowed=job.allowed_tools, check=job.tool_check)

        self.hermes.statuses = ["running", "completed"]
        self.hermes.on_poll = during
        await self.runner.run(self.spec(allowed_tools=frozenset({"mcp__intel__search"})))
        self.assertEqual(dict(allowed=frozenset({"mcp__intel__search"}), check="enforce_default"), seen)

    async def test_the_relay_job_knows_when_the_job_will_be_stopped(self):
        """工具端點不跑過叫停的時刻：開 run 後在轉送端點的那件記下（照轉送端點的鐘）。"""
        relay_now = [500.0]
        self.jobs = RelayJobs(clock=lambda: relay_now[0])
        runner = hj.HermesJobs(self.runner.settings.model_copy(update={"chat_api_key": CHAT_KEY}), jobs=self.jobs,
                               sleep=self.runner._sleep, clock=self.runner._clock)
        seen = {}

        def during():
            job = self.jobs.get("chat-1")
            if job is not None and not seen:
                seen["ends_at"] = job.ends_at

        self.hermes.statuses = ["running", "completed"]
        self.hermes.on_poll = during
        await runner.run(self.spec(job_id="chat-1", profile="chat", max_seconds=180))
        self.assertEqual({"ends_at": 680.0}, seen)

    async def test_the_relay_failure_and_refusal_reach_the_result(self):
        def during():
            job = self.jobs.get(JOB)
            if job is not None:
                job.failure, job.refusal = ("claude_quota", "user"), "cyber"

        self.hermes.statuses = ["running", "completed"]
        self.hermes.on_poll = during
        result = await self.runner.run(self.spec())
        self.assertEqual((("claude_quota", "user"), "cyber"), (result.failure, result.refusal))
        result = await self.chat_runner("").run(self.spec(job_id="chat-1", profile="chat"))
        self.assertEqual(("start_failed", None, None), (result.status, result.failure, result.refusal))

    async def test_chat_slots_queue_the_rest_and_free_on_any_ending(self):
        runner = hj.HermesJobs(self.runner.settings, jobs=self.jobs, slots=2)
        gate, running, queued = asyncio.Event(), [], []

        async def fake_run(spec, on_started):
            running.append(spec.job_id)
            try:
                if spec.job_id == "chat-boom":
                    raise RuntimeError("boom")
                await gate.wait()
                return hj.JobResult(spec.job_id, "completed")
            finally:
                running.remove(spec.job_id)

        runner._run = fake_run

        def start(job_id):
            return asyncio.get_running_loop().create_task(
                runner.run(self.spec(job_id=job_id), on_queued=lambda: queued.append(job_id)))

        first, second, third = start("chat-1"), start("chat-2"), start("chat-3")
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual((["chat-1", "chat-2"], ["chat-3"]), (running, queued), "第三件排隊，只通知它一次")
        first.cancel()
        for _ in range(5):
            await asyncio.sleep(0)
        self.assertEqual(["chat-2", "chat-3"], running, "被取消的放出位子")
        boom = start("chat-boom")
        gate.set()
        self.assertEqual(["completed", "completed"], [r.status for r in await asyncio.gather(second, third)])
        with self.assertRaises(RuntimeError):
            await boom
        self.assertEqual(2, runner._slots._value, "出錯的也放出位子")
        self.assertEqual(["chat-3", "chat-boom"], queued)

    async def test_a_slow_queued_notice_does_not_let_later_jobs_jump_the_queue(self):
        runner = hj.HermesJobs(self.runner.settings, jobs=self.jobs, slots=1)
        gate, order = asyncio.Event(), []

        async def fake_run(spec, on_started):
            order.append(spec.job_id)
            await gate.wait()
            return hj.JobResult(spec.job_id, "completed")

        runner._run = fake_run

        async def slow_notice():
            await asyncio.sleep(0.05)

        def boom():
            raise RuntimeError("沒權限發訊息")

        loop = asyncio.get_running_loop()
        with self.assertLogs(hj.logger, "WARNING"):
            first = loop.create_task(runner.run(self.spec(job_id="chat-1")))
            await asyncio.sleep(0)
            early = loop.create_task(runner.run(self.spec(job_id="chat-2"), on_queued=slow_notice))
            await asyncio.sleep(0.01)
            late = loop.create_task(runner.run(self.spec(job_id="chat-3")))
            broken = loop.create_task(runner.run(self.spec(job_id="chat-4"), on_queued=boom))
            await asyncio.sleep(0.1)
            gate.set()
            results = await asyncio.gather(first, early, late, broken)
        self.assertEqual(["chat-1", "chat-2", "chat-3", "chat-4"], order, "先排的先跑；通知送得慢不會被插隊")
        self.assertEqual(["completed"] * 4, [r.status for r in results], "通知沒送成照樣跑")

    async def test_a_slow_notice_does_not_keep_a_free_slot_idle(self):
        runner = hj.HermesJobs(self.runner.settings, jobs=self.jobs, slots=1)
        gate, started = asyncio.Event(), []

        async def fake_run(spec, on_started):
            started.append(spec.job_id)
            await gate.wait()
            return hj.JobResult(spec.job_id, "completed")

        runner._run = fake_run
        notice_gate = asyncio.Event()

        async def stuck_notice():
            await notice_gate.wait()

        loop = asyncio.get_running_loop()
        first = loop.create_task(runner.run(self.spec(job_id="chat-1")))
        await asyncio.sleep(0)
        second = loop.create_task(runner.run(self.spec(job_id="chat-2"), on_queued=stuck_notice))
        await asyncio.sleep(0.01)
        gate.set()
        await first
        await asyncio.sleep(0.01)
        self.assertEqual(["chat-1", "chat-2"], started, "位子空出來就開跑，不等通知送完")
        notice_gate.set()
        await second

    async def test_the_start_notice_comes_after_a_slow_queued_notice(self):
        """排隊中的提示送得慢、位子先空出來：開始的通知等它送完才叫，呼叫端收回提示時才收得到；一直送不完也不一直等。"""
        runner = hj.HermesJobs(self.runner.settings, jobs=self.jobs, slots=1)
        gate, events = asyncio.Event(), []

        async def fake_run(spec, on_started):
            if on_started is not None:
                await on_started("run_1")
            await gate.wait()
            return hj.JobResult(spec.job_id, "completed")

        runner._run = fake_run
        notice_gate = asyncio.Event()

        async def slow_notice():
            await notice_gate.wait()
            events.append("queued")

        async def started(run_id):
            events.append("started")

        loop = asyncio.get_running_loop()
        first = loop.create_task(runner.run(self.spec(job_id="chat-1")))
        await asyncio.sleep(0)
        second = loop.create_task(runner.run(self.spec(job_id="chat-2"), on_started=started, on_queued=slow_notice))
        await asyncio.sleep(0.01)
        gate.set()
        await first
        await asyncio.sleep(0.01)
        self.assertEqual([], events, "位子空了，開始的通知等排隊中的送完")
        notice_gate.set()
        await second
        self.assertEqual(["queued", "started"], events)

        events.clear()
        gate.clear()
        stuck = asyncio.Event()
        third = loop.create_task(runner.run(self.spec(job_id="chat-3")))
        await asyncio.sleep(0)
        with mock.patch.object(hj, "_NOTICE_WAIT_SECONDS", 0.02):
            fourth = loop.create_task(runner.run(self.spec(job_id="chat-4"), on_started=started,
                                                 on_queued=stuck.wait))
            await asyncio.sleep(0.01)
            gate.set()
            await asyncio.gather(third, fourth)
        self.assertEqual(["started"], events, "排隊中的一直送不完：等一下就照樣通知開始")
        stuck.set()

    async def test_an_error_after_the_start_still_stops_and_deletes_before_freeing_the_slot(self):
        runner = hj.HermesJobs(self.chat_runner().settings, jobs=self.jobs, sleep=self.runner._sleep,
                               clock=self.runner._clock, slots=1)
        self.hermes.statuses = ["cancelled"]

        def broken_callback(run_id):
            raise RuntimeError("發不出開始的訊息")

        with self.assertRaises(RuntimeError):
            await runner.run(self.spec(job_id="chat-1", profile="chat"), on_started=broken_callback)
        calls = [(m, p) for _pr, m, p in self.hermes.seen]
        self.assertIn(("POST", "/p/chat/v1/runs/run_abc/stop"), calls)
        self.assertEqual(("DELETE", "/p/chat/api/sessions/chat-1"), calls[-1], "叫停、刪掉 session 才放位子")
        self.assertEqual(1, runner._slots._value)
        self.assertIsNone(self.jobs.get("chat-1"))

    async def test_the_cleanup_wait_is_bounded_by_the_clock(self):
        self.hermes.statuses = ["running"]
        await self.runner.cleanup(JOB, run_id="run_abc")
        self.assertGreaterEqual(self.now[0], self.runner.settings.job_stop_grace_seconds)
        self.assertLess(self.now[0], self.runner.settings.job_stop_grace_seconds + 1)
        self.assertEqual(JOB, self.hermes.deleted[-1], "停不下來也照樣試刪")

    async def test_a_second_cancel_still_waits_for_the_cleanup(self):
        runner = hj.HermesJobs(self.chat_runner().settings, jobs=self.jobs, sleep=self.runner._sleep,
                               clock=self.runner._clock, slots=1)
        self.hermes.statuses = ["running"]
        first = asyncio.get_running_loop().create_task(runner.run(self.spec(job_id="chat-1", profile="chat")))
        while not any(m == "GET" for _p, m, _path in self.hermes.seen):
            await asyncio.sleep(0.01)
        second = asyncio.get_running_loop().create_task(runner.run(self.spec(job_id="chat-2", profile="chat")))
        first.cancel()
        await asyncio.sleep(0.02)
        first.cancel()                       # 呼叫端放棄後又關機這類：再取消一次
        await asyncio.sleep(0.05)
        self.assertNotIn(("POST", "/p/chat/v1/runs"), [(m, p) for _pr, m, p in self.hermes.seen][1:],
                         "前一件還在收尾：下一件還沒開")
        self.hermes.statuses = ["cancelled", "completed"]
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.hermes.statuses = ["completed"]
        self.assertEqual("completed", (await second).status)
        self.assertIn(_CLEANUP_STEP, self.slept, "收尾時問停了沒問得勤一點")

    async def test_a_cancelled_chat_job_frees_its_slot_only_after_the_cleanup(self):
        runner = hj.HermesJobs(self.chat_runner().settings, jobs=self.jobs, sleep=self.runner._sleep,
                               clock=self.runner._clock, slots=1)
        self.hermes.statuses = ["running"]
        first = asyncio.get_running_loop().create_task(runner.run(self.spec(job_id="chat-1", profile="chat")))
        while not any(m == "GET" for _p, m, _path in self.hermes.seen):
            await asyncio.sleep(0.01)
        second = asyncio.get_running_loop().create_task(runner.run(self.spec(job_id="chat-2", profile="chat")))
        await asyncio.sleep(0.05)
        self.hermes.statuses = ["cancelled", "completed"]
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        self.hermes.statuses = ["completed"]
        self.assertEqual("completed", (await second).status)
        calls = [(m, path) for _p, m, path in self.hermes.seen]
        self.assertLess(calls.index(("DELETE", "/p/chat/api/sessions/chat-1")),
                        [i for i, c in enumerate(calls) if c == ("POST", "/p/chat/v1/runs")][1],
                        "前一件收乾淨（刪掉 session）才開下一件：Hermes 要等 run 真的結束才空出位子")

    async def test_leftover_chat_sessions_are_cleared_after_a_restart(self):
        """重啟後清對話 profile：只刪對話工作開的 chat-<uuid>（這個行程正在跑的不動），還在跑的（409）等一下再刪一次，
        每個請求都走 /p/chat、用對話的金鑰。"""
        leftover = ["chat-0b6f1c9e-8a51-4c7e-9f0e-2d1c3b4a5e6f", "chat-11111111-2222-4333-8444-555555555555"]
        running = "chat-99999999-8888-4777-8666-555555555555"
        self.hermes.sessions = [*leftover, running, "api_1764000000_abcd1234", "chat-not-a-uuid", "research-1"]
        self.jobs.register(running, RelayJob(Charge(SPONSOR, "sponsor_chat", user_id="7", ref="1"), "m", 1.0, 16000))
        self.hermes.delete_replies = [(409, {"error": {"code": "session_active_turn"}})]
        runner = self.chat_runner()
        with self.assertLogs(hj.logger, "INFO") as logs:
            removed = await runner.purge_chat_sessions()
        self.assertEqual(2, removed)
        self.assertEqual([leftover[0], leftover[1], leftover[0]], self.hermes.deleted, "409 的那個等一下再刪一次")
        self.assertIn(self.runner.settings.job_stop_grace_seconds, self.slept)
        self.assertTrue(all(profile == "chat" for profile, _m, _p in self.hermes.seen), "每個請求都走對話的 profile")
        self.assertNotIn(leftover[0], "\n".join(logs.output), "log 只記數量")

    async def test_clearing_leftovers_pages_through_the_list_and_never_raises(self):
        uuids = [f"chat-00000000-0000-4000-8000-{n:012d}" for n in range(250)]
        self.hermes.sessions = uuids
        self.assertEqual(250, await self.chat_runner().purge_chat_sessions(), "超過一頁也翻得到")
        self.hermes.deleted.clear()
        self.hermes.list_status = 503
        with self.assertLogs(hj.logger, "WARNING"):
            self.assertEqual(0, await self.chat_runner().purge_chat_sessions())
        self.hermes.list_status = 200
        self.hermes.sessions = uuids[:1]
        self.hermes.delete_replies = [(500, {"error": {"code": "boom"}}), (500, {"error": {"code": "boom"}})]
        self.assertEqual(0, await self.chat_runner().purge_chat_sessions(), "刪不掉只記一行，不往外丟")
        self.assertEqual(uuids[:1] * 2, self.hermes.deleted, "5xx 也只再試一次")
        self.hermes.deleted.clear()
        self.hermes.seen.clear()
        self.assertEqual(0, await self.chat_runner("").purge_chat_sessions(), "沒設對話的金鑰不做")
        self.assertEqual([], self.hermes.seen)

    def test_the_relay_key_of_a_chat_job(self):
        import hashlib
        route = "agent:chat:api_server:dm:chat-1"
        expected = "gwk_" + hashlib.sha256(f"api_server|{route}|".encode()).hexdigest()[:24]
        self.assertEqual(("chat-1", expected), hj.affinity_keys("chat-1", "chat"))
        self.assertEqual((JOB, JOB_GWK), hj.affinity_keys(JOB), "預設那份照舊")

    async def test_cleanup_stops_waits_for_the_end_then_deletes(self):
        runner = self.chat_runner()
        self.hermes.statuses = ["running", "running", "cancelled"]
        await runner.cleanup("chat-1", run_id="run_abc", profile="chat")
        calls = [(m, p) for _profile, m, p in self.hermes.seen]
        self.assertEqual(("POST", "/p/chat/v1/runs/run_abc/stop"), calls[0])
        self.assertEqual(("DELETE", "/p/chat/api/sessions/chat-1"), calls[-1])
        self.assertEqual(3, calls.count(("GET", "/p/chat/v1/runs/run_abc")), "停下（終止狀態）之後才刪")


class InputMarkTests(HermesTestBase):
    """每件工作登記時帶題目的指紋：標頭的值轉送端點不認得時，照 Hermes 實際送出的第一則訊息找得到這件。"""

    async def run_and_look(self, spec, sent, has_image=False):
        """跑一件；回（結果, 跑的時候登記的那件, 那時照 Hermes 送出的文字找到的工作編號）。"""
        seen = {}

        def during():
            if not seen:
                seen["job"] = self.jobs.get(spec.job_id)
                seen["found"] = [name for name, _job in self.jobs.by_input(sent, has_image, SPONSOR)]

        self.hermes.statuses = ["running", "completed"]
        self.hermes.on_poll = during
        result = await self.runner.run(spec)
        return result, seen["job"], seen["found"]

    async def test_a_text_job_is_registered_with_the_mark_of_its_text(self):
        _result, job, found = await self.run_and_look(self.spec(), "查一下這個")
        self.assertIsNotNone(job.input_mark)
        self.assertEqual((input_mark("查一下這個"), [JOB]), (job.input_mark, found))

    async def test_a_list_input_is_marked_by_its_text_part_and_as_having_images(self):
        message = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}},
                                                {"type": "text", "text": "看這張圖"}]}]
        sent = "看這張圖\n\n[Image attached at: /x/a.png]"       # Hermes 把圖片的提示行接在文字後面
        _result, job, found = await self.run_and_look(self.spec(input=message), sent, True)
        self.assertEqual(dataclasses.replace(input_mark("看這張圖"), images=True), job.input_mark)
        self.assertEqual([JOB], found)

    async def test_the_running_job_is_found_by_the_text_as_hermes_sends_it(self):
        _result, _job, found = await self.run_and_look(self.spec(input="  查一下這個\n\n"), "查一下這個")
        self.assertEqual([JOB], found, "Hermes 送出前去掉頭尾空白，登記的指紋也要照去掉後的算")

    async def test_an_input_the_mark_cannot_read_does_not_stop_the_job(self):
        lone = "查一下\ud83d這個"           # 落單的代理字元（Discord 訊息裡切壞的表情）
        result, _job, found = await self.run_and_look(self.spec(input=lone), lone)
        self.assertEqual(("completed", [JOB]), (result.status, found), "照樣跑完，同一段文字也還認得到")
        no_text = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}]
        result, job, found = await self.run_and_look(self.spec(input=no_text), "What do you see in this image?", True)
        self.assertEqual(("completed", None, []), (result.status, job.input_mark, found), "沒有文字：不靠內容認，工作照跑")
        for odd in (None, {}, {"role": "user"}, [], [1, "x"], [{"role": "user"}], [{"role": "user", "content": 3}], 7, " \n"):
            with self.subTest(odd=odd):
                self.assertIsNone(input_mark(odd))


#: Hermes 0.22.5 認引用的兩條規則（`agent/context_references.py`），照抄來對照：內建的種類、外掛的 `@字:值`。
#: 只證明這一版擋得住，Hermes 改了規則這裡不會跟著變
_QUOTED_VALUE = r'(?:`[^`\n]+`|"[^"\n]+"|\'[^\'\n]+\')'
HERMES_REFERENCE = re.compile(
    rf"(?<![\w/])@(?:(?P<simple>diff|staged)\b|(?P<kind>file|folder|git|url):(?P<value>{_QUOTED_VALUE}(?::\d+(?:-\d+)?)?|\S+))")
HERMES_PLUGIN_REFERENCE = re.compile(
    rf"(?<![\w/])@(?P<kind>[a-zA-Z][a-zA-Z0-9_-]*):(?P<value>{_QUOTED_VALUE}(?::\d+(?:-\d+)?)?|\S+)")
#: 題目裡會被當成引用的寫法 → Hermes 該收到的字
REFERENCE_LIKE = {
    "看一下 @diff 好嗎": "看一下 @ diff 好嗎",
    "他說 @staged#1a2b 壞了": "他說 @ staged#1a2b 壞了",
    "讀 @file:x": "讀 @ file:x",
    "列 @folder:x": "列 @ folder:x",
    "最近 @git:3": "最近 @ git:3",
    "抓 @url:http://a": "抓 @ url:http://a",
    "別的種類 @abc:def": "別的種類 @ abc:def",
    "大寫開頭 @Abc:def": "大寫開頭 @ Abc:def",
    "@diff 在最前面": "@ diff 在最前面",
    "第一行\n@file:x": "第一行\n@ file:x",
    "接在中文後面你@file:x": "接在中文後面你@ file:x",
    "(@url:http://a)": "(@ url:http://a)",
    "（@diff#12）": "（@ diff#12）",
}
#: 不是引用的 `@`：原樣送到
PLAIN_AT = ("問 @小明#1234 吃什麼", "寄到 someone@example.com", "看 https://youtube.com/@name 的影片", "x@diff",
            "@", "中間有一個 @ 符號", "結尾是 @")


def _reads_as_reference(text):
    return bool(HERMES_REFERENCE.search(text) or HERMES_PLUGIN_REFERENCE.search(text))


class ReferenceAtTests(HermesTestBase):
    """題目裡會被 Hermes 當成引用展開的 `@`：送到 Hermes 時後面多一個空白；其他的 `@`、呼叫端手上那份都不動。"""

    async def posted(self, spec):
        """跑一件，回 Hermes 收到的開 run 本文。"""
        self.hermes.statuses = ["completed"]
        before = len(self.hermes.runs_posted)
        result = await self.runner.run(spec)
        self.assertEqual(("completed", before + 1), (result.status, len(self.hermes.runs_posted)))
        return self.hermes.runs_posted[-1][1]

    async def test_a_reference_like_at_reaches_hermes_with_a_space_after_it(self):
        for sent, expected in REFERENCE_LIKE.items():
            with self.subTest(sent=sent):
                # 接在中文後面的那個 Hermes 現在不認，照樣補：規則不跟著 Hermes 的寫法走
                self.assertTrue(_reads_as_reference(sent) or "你@" in sent, "其他每一個 Hermes 現在都會當成引用")
                self.assertEqual(expected, (await self.posted(self.spec(input=sent)))["input"])

    async def test_any_other_at_reaches_hermes_as_written(self):
        for sent in PLAIN_AT:
            with self.subTest(sent=sent):
                self.assertEqual(sent, (await self.posted(self.spec(input=sent)))["input"])

    async def test_text_that_already_has_the_space_is_sent_as_it_is(self):
        for once in REFERENCE_LIKE.values():
            with self.subTest(once=once):
                self.assertEqual(once, hj.defuse_references(once))
        once = "讀 @ file:x\n（@ diff#12）"
        self.assertEqual(once, (await self.posted(self.spec(input=once)))["input"], "補過的再送一次不會多一個空白")

    async def test_a_list_input_changes_only_its_text_and_the_callers_list_is_left_alone(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        other = {"type": "note", "text": "不是文字段 @diff"}
        odd = {"type": "text", "text": None}
        message = [{"role": "user", "content": "前一則 @diff"},
                   {"role": "user", "content": [image, {"type": "text", "text": "看這張 @file:x"}, other, odd,
                                                {"type": "text", "text": "第二段 @diff"}]}]
        before = copy.deepcopy(message)
        spec = self.spec(input=message)
        body = await self.posted(spec)
        self.assertEqual([{"role": "user", "content": "前一則 @ diff"},
                          {"role": "user", "content": [image, {"type": "text", "text": "看這張 @ file:x"}, other, odd,
                                                       {"type": "text", "text": "第二段 @ diff"}]}],
                         body["input"], "每則的文字內容與每個文字段補空白；圖片、其他的段、文字不是字串的段原樣")
        self.assertIs(message, spec.input)
        self.assertEqual(before, message, "呼叫端手上那份沒被改")
        text_spec = self.spec(input="讀 @file:x")
        await self.posted(text_spec)
        self.assertEqual("讀 @file:x", text_spec.input)

    async def test_an_image_that_is_not_a_plain_data_url_is_refused_before_anything_is_sent(self):
        # Hermes 存不下來的圖片網址會被它寫成一行提示接在文字後面、一起拿去展開；圖片段補不了空白
        bad = {"遠端網址": "https://img.example/a.png", "遠端網址帶引用": "https://img.example/a.png?from=@file:x",
               "data 網址帶引用": "data:text/plain,@file:x", "不是字串": None}
        for name, url in bad.items():
            for earlier in (False, True):
                with self.subTest(name, earlier=earlier):
                    image = [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": url}},
                                                          {"type": "text", "text": "看這張"}]}]
                    message = image + [{"role": "user", "content": "接著問"}] if earlier else image
                    with self.assertRaises(ValueError):
                        await self.runner.run(self.spec(input=message))
        with self.assertRaises(ValueError):
            await self.runner.run(self.spec(input=[{"role": "user", "content": [{"type": "image_url", "image_url": "x"}]}]))
        self.assertEqual(([], None), (self.hermes.runs_posted, self.jobs.get(JOB)), "什麼都沒送、沒登記")

    async def test_a_runner_with_slots_sends_and_registers_the_same_defused_text(self):
        # 對話工作都走有限件數的那條路
        runner = hj.HermesJobs(self.runner.settings, jobs=self.jobs, sleep=self.runner._sleep, clock=self.runner._clock,
                               slots=1)
        seen = {}

        def during():
            seen.setdefault("mark", self.jobs.get(JOB).input_mark)
        self.hermes.statuses, self.hermes.on_poll = ["running", "completed"], during
        spec = self.spec(input="讀 @file:x")
        result = await runner.run(spec)
        self.assertEqual("completed", result.status)
        self.assertEqual("讀 @ file:x", self.hermes.runs_posted[-1][1]["input"])
        self.assertEqual(input_mark("讀 @ file:x"), seen["mark"], "登記的指紋跟送出的是同一段字")
        self.assertEqual("讀 @file:x", spec.input)

    async def test_the_instructions_and_the_wrap_up_text_are_sent_as_written(self):
        self.hermes.statuses = ["running", "running", "completed"]

        def spend():
            job = self.jobs.get(JOB)
            if job is not None:
                job.spent_usd = 1.7      # 預算 2 的八成以上：請它收尾
        self.hermes.on_poll = spend
        await self.runner.run(self.spec(input="讀 @file:x", instructions="規則裡的 @diff", wrap_up_text="收尾 @staged"))
        body = self.hermes.runs_posted[0][1]
        self.assertEqual(("讀 @ file:x", "規則裡的 @diff"), (body["input"], body["instructions"]))
        self.assertEqual([("steer", {"input": "收尾 @staged"})], self.hermes.controls, "這兩段 Hermes 不展開，不必改")

    async def test_the_registered_mark_is_the_mark_of_what_hermes_received(self):
        image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}
        cases = {"文字": ("幫我看 @file:x", False, ""),
                 "帶圖": ([{"role": "user", "content": [image, {"type": "text", "text": "幫我看 @file:x"}]}], True,
                        "\n\n[Image attached at: /x/a.png]")}       # Hermes 把圖片的提示行接在文字後面
        for name, (value, has_image, hint) in cases.items():
            with self.subTest(name):
                seen = {}

                def during(seen=seen, has_image=has_image, hint=hint):
                    if not seen:
                        seen["mark"] = self.jobs.get(JOB).input_mark
                        seen["found"] = [[job_id for job_id, _job in self.jobs.by_input(text + hint, has_image, SPONSOR)]
                                         for text in ("幫我看 @ file:x", "幫我看 @file:x")]
                self.hermes.statuses = ["running", "completed"]
                self.hermes.on_poll = during
                await self.runner.run(self.spec(input=value))
                self.assertEqual(dataclasses.replace(input_mark("幫我看 @ file:x"), images=has_image), seen["mark"])
                self.assertEqual([[JOB], []], seen["found"],
                                 "照 Hermes 收到的字找得到這件；照補空白之前的字找不到（Hermes 不會送那段字）")

    def test_nothing_hermes_reads_as_a_reference_is_left_in_generated_texts(self):
        # `@` 前面的字：每一個 ASCII 字元，加上幾個不是 ASCII 的（中文、全形標點、不換行空白、零寬空白、帶重音的字母）
        before_at = ("", *map(chr, range(128)), "你", "（", "，", "\u00a0", "\u200b", "é", "＠")
        kinds = ("diff", "staged", "file:", "folder:", "git:", "url:", "abc:", "Abc:", "a-b_c:", "different")
        after_kind = ("", "x", "#1a2b", "3", "\"a b\"", "`p`:3-4", "'q'", "http://a", " x", "你", "-x", "：x", ")", "@diff")
        single = [lead + "@" + kind + tail for lead, kind, tail in itertools.product(before_at, kinds, after_kind)]
        # 兩個寫法接在一起：每一個配固定間隔外的另一個，分隔照順序輪
        joined = [first + ("", " ", "\n", "x")[index % 4] + single[(index * 7 + 3) % len(single)]
                  for index, first in enumerate(single)]
        loose = ["".join(combo) for size in (1, 2, 3) for combo in itertools.product(("@", "d", "diff", "file:x", " ", "/", "你", ":"),
                                                                                    repeat=size)]
        texts = single + joined + loose
        matched_before = sum(1 for text in texts if _reads_as_reference(text))
        self.assertGreater(len(texts), 30000)
        self.assertGreater(matched_before, 10000, "產生的寫法裡要有夠多 Hermes 會當成引用的，這個測試才有東西可擋")
        left = [text for text in texts if _reads_as_reference(hj.defuse_references(text))]
        self.assertEqual([], left[:5], "補過之後 Hermes 的兩條規則一個都對不上")
        unstable = [text for text in texts if hj.defuse_references(hj.defuse_references(text)) != hj.defuse_references(text)]
        self.assertEqual([], unstable[:5], "補過的再補一次不變")
        grown = [text for text in texts if hj.defuse_references(text).replace(" ", "") != text.replace(" ", "")]
        self.assertEqual([], grown[:5], "只多空白，別的字不動")


class HermesJobStoreTests(unittest.TestCase):
    """工作表在分區 cloud_llm；乾爹的 Discord id 存整數、讀回來照舊是字串（Charge.user_id 是字串）。"""

    def test_the_table_lives_in_cloud_llm_and_ids_cross_the_boundary_as_integers(self):
        self.assertEqual(hj._TABLE, "cloud_llm.hermes_jobs")
        self.assertEqual(hj.HermesJobStore.SCHEMA, "cloud_llm")
        job = hj.HermesJob(job_id="job-1", kind="research", workspace="sponsor", user_id="222", thread_id=9, model="m",
                           status="quoted", topic="t", budget_usd=2.0, max_seconds=900)
        params = dict(zip(hj._COLUMNS, hj.HermesJobStore._params(job)))
        self.assertEqual(params["user_id"], 222)
        nightly = hj.HermesJobStore._params(hj.HermesJob(job_id="job-2", kind="nightly", workspace="nightly", user_id=None,
                                                         thread_id=None, model="m", status="queued", topic=None,
                                                         budget_usd=1.0, max_seconds=900))
        self.assertIsNone(dict(zip(hj._COLUMNS, nightly))["user_id"])
        row = hj.HermesJobStore._row(tuple(params[column] for column in hj._COLUMNS))
        self.assertEqual((row.user_id, row.thread_id), ("222", 9))


    def test_ids_since_reads_one_kind_from_a_time(self):
        class Cursor:
            def __init__(self):
                self.calls = []

            def execute(self, sql, params=()):
                self.calls.append((sql, params))

            def fetchall(self):
                return [("nightly-r1-b1",), ("nightly-r1-b2",)]

        cursor = Cursor()
        store = hj.HermesJobStore(db=SimpleNamespace())
        store._ensure_tables = lambda: None
        store._cursor = lambda **kw: _context(cursor)
        since = datetime(2026, 11, 27, tzinfo=timezone.utc)
        self.assertEqual(["nightly-r1-b1", "nightly-r1-b2"], store.ids_since("nightly", since))
        self.assertEqual([(hj._SQL_IDS_SINCE, ("nightly", since))], cursor.calls)
        self.assertIn("kind = %s AND created_at >= %s", hj._SQL_IDS_SINCE)


class _RecordedJobs:
    """記憶體裡的工作表：只有 `update(expect=)` 的比對語意（只在狀態是其中之一時才改）。"""

    def __init__(self, status="running"):
        self.row = {"status": status}
        self.fail = False

    def update(self, job_id, expect=None, **fields):
        if self.fail:
            raise hj.HermesStoreError("down")
        if expect is not None and self.row["status"] not in ((expect,) if isinstance(expect, str) else expect):
            return False
        self.row.update(fields)
        return True


class _RecordedRunner:
    """假的 HermesJobs：開成時叫 on_started("run-7")，再交回結果或丟例外；cleanup 記下收掉哪件。"""

    def __init__(self, result=None, error=None):
        self.result, self.error, self.cleaned = result, error, []

    async def run(self, spec, on_started=None):
        await on_started("run-7")
        if self.error is not None:
            raise self.error
        return self.result

    async def cleanup(self, job_id, run_id=None):
        self.cleaned.append((job_id, run_id))


class RunRecordedTests(unittest.IsolatedAsyncioTestCase):
    """交辦研究與夜間共用的單件收尾：開成時記 run id；跑完照 Hermes 那件記的花費、結算沒寫完時以用量帳為準；比對還是跑中
    才改成做完或失敗、清題目；Hermes 那一步出錯時收掉 Hermes 那邊、照用量帳記花費、標失敗，照參數往外丟或記一筆 ERROR。"""

    NOW = datetime(2026, 11, 27, 1, 30, tzinfo=timezone.utc)

    def setUp(self):
        self.jobs = _RecordedJobs()
        self.read = []
        self.ledger = SimpleNamespace(usd=0.9, input_tokens=1200, output_tokens=300)
        self.spec = hj.JobSpec(job_id="job-rec-1", charge=Charge(SPONSOR, "research", user_id="7", ref="job-rec-1"),
                               model="m", budget_usd=2.0, max_seconds=900, input="題目")

    async def usage(self, job_id):
        self.read.append(job_id)
        return self.ledger

    async def record(self, runner, *, reraise=False):
        return await hj.run_recorded(self.jobs, runner, self.spec, usage=self.usage, now=lambda: self.NOW,
                                     reraise=reraise, label="測試", log=hj.logger)

    def result(self, **fields):
        return hj.JobResult(**{"job_id": "job-rec-1", "status": "completed", "output": "報告", "spent_usd": 0.4, **fields})

    async def test_a_finished_job_records_the_run_id_and_its_cost(self):
        run = await self.record(_RecordedRunner(self.result()))
        self.assertEqual({"status": "done", "run_id": "run-7", "topic": None, "spent_usd": 0.4, "result": "completed",
                          "finished_at": self.NOW}, self.jobs.row, "結算寫完：花費照 Hermes 那件記的")
        self.assertEqual(["job-rec-1"], self.read, "照工作編號讀用量帳")
        self.assertEqual((0.4, "completed"), (run.spent_usd, run.outcome))
        self.assertIs(self.ledger, run.usage, "用量帳那筆交回呼叫端（夜間要 token）")

    async def test_an_unsettled_cost_is_read_from_the_ledger(self):
        run = await self.record(_RecordedRunner(self.result(status="timeout", output="半句", cost_complete=False)))
        self.assertEqual(("failed", 0.9, "timeout"), (self.jobs.row["status"], self.jobs.row["spent_usd"],
                                                      self.jobs.row["result"]), "結算沒寫完：以用量帳為準")
        self.assertEqual(0.9, run.spent_usd)
        self.ledger = None
        run = await self.record(_RecordedRunner(self.result(cost_complete=False)))
        self.assertEqual(0.4, run.spent_usd, "用量帳讀不到：照 Hermes 那件記的")

    async def test_a_runner_error_cleans_up_marks_failed_and_raises_when_asked(self):
        runner = _RecordedRunner(error=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            await self.record(runner, reraise=True)
        self.assertEqual([("job-rec-1", "run-7")], runner.cleaned, "收掉 Hermes 那邊")
        self.assertEqual({"status": "failed", "run_id": "run-7", "topic": None, "spent_usd": 0.9, "result": "error",
                          "finished_at": self.NOW}, self.jobs.row, "花費照用量帳")

    async def test_a_runner_error_is_logged_and_returned_when_not_raised(self):
        self.ledger = None
        runner = _RecordedRunner(error=RuntimeError("boom"))
        with self.assertLogs(hj.logger, "ERROR"):
            run = await self.record(runner)
        self.assertEqual((None, 0.0, "error"), (run.result, run.spent_usd, run.outcome))
        self.assertEqual(("failed", "error", 0.0), (self.jobs.row["status"], self.jobs.row["result"],
                                                    self.jobs.row["spent_usd"]))
        self.assertEqual([("job-rec-1", "run-7")], runner.cleaned)

    async def test_only_a_running_row_is_finished_and_store_errors_do_not_stop_it(self):
        self.jobs.row["status"] = "interrupted"
        await self.record(_RecordedRunner(self.result()))
        self.assertEqual("interrupted", self.jobs.row["status"], "狀態只往前：不是跑中的不改")
        self.jobs = _RecordedJobs()
        self.jobs.fail = True
        with self.assertLogs(hj.logger, "WARNING"):
            run = await self.record(_RecordedRunner(self.result()))
        self.assertEqual("completed", run.outcome, "工作表寫不進去只記警告，結果照樣交回")


class AnsweredTests(unittest.TestCase):
    """能不能當回答：Hermes 出錯也會自己收尾成一般的回答，只看狀態與有沒有字會把錯誤說明當成回答。"""

    def test_only_a_clean_finished_output_counts(self):
        cases = {
            ("completed", "報告", None, None): True,
            ("completed", "  ", None, None): False,
            ("completed", "Hermes 收尾的錯誤說明", ("claude_quota", "user"), None): False,
            ("completed", "我不能回答", None, "cyber"): False,
            ("timeout", "半句", None, None): False,
            ("failed", "", None, None): False,
        }
        for (status, output, failure, refusal), expected in cases.items():
            with self.subTest(status=status, output=output):
                self.assertEqual(expected, hj.answered(status, output, failure, refusal))
                result = hj.JobResult(job_id="j", status=status, output=output, failure=failure, refusal=refusal)
                self.assertEqual(expected, result.answered)


class RelayJobsTests(unittest.TestCase):
    def test_aliases_point_to_the_job_and_only_counts_jobs(self):
        jobs = RelayJobs()
        job = RelayJob(charge=Charge(SPONSOR, "research", ref="j1"), model="m", budget_usd=1, max_output_tokens=16000)
        jobs.register("j1", job, aliases=("j1", "gwk_x"))
        self.assertIs(job, jobs.get("gwk_x"))
        self.assertEqual(("j1", job), jobs.only(), "一件工作兩個別名還是一件")
        other = RelayJob(charge=Charge(SPONSOR, "research", ref="j2"), model="m", budget_usd=1, max_output_tokens=16000)
        jobs.register("j2", other)
        self.assertIsNone(jobs.only())
        self.assertFalse(jobs.recently_finished("j1"))
        jobs.unregister("j1")
        self.assertIsNone(jobs.get("gwk_x"))
        self.assertEqual({}, jobs._aliases, "別名跟著清掉（不然每件工作留一筆）")
        self.assertTrue(jobs.recently_finished("j1") and jobs.recently_finished("gwk_x"), "剛結束的工作認得出來")
        self.assertEqual(("j2", other), jobs.only())

    def test_finished_jobs_are_forgotten_after_an_hour(self):
        now = [0.0]
        jobs = RelayJobs(clock=lambda: now[0])
        jobs.register("j1", RelayJob(charge=Charge(SPONSOR, "research", ref="j1"), model="m", budget_usd=1, max_output_tokens=16000))
        jobs.unregister("j1")
        now[0] = 3599
        self.assertTrue(jobs.recently_finished("j1"))
        now[0] = 3601
        self.assertFalse(jobs.recently_finished("j1"))
        jobs.unregister("j2")
        self.assertEqual({}, jobs._recent, "舊的順手清掉")


class SoulTests(HermesTestBase):
    """Hermes 預設 profile 的身分檔：開預設 profile 的工作前對齊人設，內容有變才寫，寫不成工作照開。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.dir / "hermes").mkdir()
        self.soul = self.dir / "hermes" / "SOUL.md"
        self.backup = self.dir / "backup"
        self.enterContext(mock.patch.dict(os.environ, {"RUNTIME_BACKUP_DIR": str(self.backup)}))
        self.text = "【身分】\n\n【守則】"
        self.enterContext(mock.patch.object(hj, "soul_text", lambda: self.text))
        self.runner.settings = self.runner.settings.model_copy(update={"soul_path": str(self.soul)})
        self.hermes.statuses = ["completed"]

    async def test_a_default_profile_job_writes_the_soul_before_it_starts(self):
        def during():
            self.assertEqual(self.text, self.soul.read_text(encoding="utf-8"), "Hermes 開 session 時才讀，要在開 run 前寫好")

        self.hermes.on_poll = during
        result = await self.runner.run(self.spec())
        self.assertEqual("completed", result.status)
        self.assertEqual(self.text, self.soul.read_text(encoding="utf-8"))
        self.assertFalse(hj.write_soul(str(self.soul)), "內容沒變不再寫")

    async def test_the_old_soul_is_backed_up_before_it_is_replaced(self):
        self.soul.write_text("圖書館員", encoding="utf-8")
        self.assertTrue(hj.write_soul(str(self.soul)))
        backups = list(self.backup.glob("SOUL_*.md"))
        self.assertEqual(1, len(backups))
        self.assertEqual("圖書館員", backups[0].read_text(encoding="utf-8"))
        self.assertEqual(self.text, self.soul.read_text(encoding="utf-8"))

    async def test_a_chat_job_leaves_the_soul_alone(self):
        runner = hj.HermesJobs(self.runner.settings.model_copy(update={"chat_api_key": CHAT_KEY}), jobs=self.jobs,
                               sleep=self.runner._sleep, clock=self.runner._clock)
        result = await runner.run(self.spec(job_id="chat-1", profile="chat"))
        self.assertEqual("completed", result.status)
        self.assertFalse(self.soul.exists(), "對話的 profile 有自己的身分")

    async def test_unreadable_persona_keeps_the_old_soul(self):
        self.soul.write_text("圖書館員", encoding="utf-8")
        self.text = ""
        with self.assertLogs("services.hermes_jobs", "WARNING"):
            self.assertFalse(hj.write_soul(str(self.soul)))
        self.assertEqual("圖書館員", self.soul.read_text(encoding="utf-8"))

    async def test_a_job_still_runs_when_the_soul_cannot_be_written(self):
        self.runner.settings = self.runner.settings.model_copy(update={"soul_path": str(self.dir / "沒掛" / "SOUL.md")})
        with self.assertLogs("services.hermes_jobs", "WARNING") as logs:
            result = await self.runner.run(self.spec())
        self.assertEqual("completed", result.status)
        self.assertTrue(any("身分檔沒寫成" in line for line in logs.output), logs.output)

    async def test_the_same_job_id_still_cannot_run_twice(self):
        # 寫身分檔會讓出執行權：要寫在「查有沒有在跑」之前，第二件才擋得住
        self.hermes.statuses = ["running", "completed"]
        results = await asyncio.gather(self.runner.run(self.spec()), self.runner.run(self.spec()), return_exceptions=True)
        self.assertEqual(1, sum(isinstance(r, ValueError) for r in results), results)
        self.assertEqual(1, len(self.hermes.runs_posted))

    async def test_no_path_means_no_write(self):
        self.runner.settings = self.runner.settings.model_copy(update={"soul_path": ""})
        with mock.patch.object(hj, "write_soul") as write:
            await self.runner.run(self.spec())
        write.assert_not_called()


class SoulTextTests(unittest.TestCase):
    """身分檔的內容：乾爹串同一份身分與守則、不帶只給本地的守則、只接每顆 Claude 都接得上的補丁。"""

    def setUp(self):
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.addCleanup(hot_files._cache.clear)

    def _file(self, name, text):
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_the_soul_is_the_sponsor_persona_without_local_guardrails_and_with_shared_notes(self):
        askai = SimpleNamespace(identity_file_path=self._file("identity.txt", "【身分】"),
                                guardrails_file_path=self._file("guardrails.txt", "【守則】"))
        self._file("local.txt", "【只給本地的尺度】")
        self._file("models/claude.txt", "【Claude 的差異】")
        self._file("models/claude-opus.txt", "【只有 Opus】")
        config = SimpleNamespace(claude=SimpleNamespace(models={"claude-sonnet-5-5": None, "claude-opus-5-5": None}))
        claude = {"claude-sonnet-5-5", "claude-opus-5-5"}
        with mock.patch.object(hj, "AskAICommandSettings", lambda: askai), \
                mock.patch.object(hj, "load_llm_runtime_config", lambda path: config), \
                mock.patch.object(prompt_builder, "LOCAL_GUARDRAILS_PATH", self.dir / "local.txt"), \
                mock.patch.object(prompt_builder, "MODEL_NOTES_DIR", self.dir / "models"), \
                mock.patch.object(prompt_builder, "is_claude_model", lambda model: model in claude):
            self.assertEqual("【身分】\n\n【守則】\n\n【Claude 的差異】", hj.soul_text())

    def test_the_real_persona_fits_in_what_hermes_reads(self):
        # 超過 Hermes 會把中間砍掉（守則多半在中間）；人設長到這裡要先刪減或另議
        text = hj.soul_text()
        self.assertTrue(text, "讀得到正式的人設檔")
        self.assertLessEqual(len(text), hj.SOUL_MAX_CHARS)

    def test_the_path_can_only_point_at_soul_md(self):
        # Hermes 的設定目錄整個掛進 bot：寫錯檔會蓋掉它的設定與金鑰
        for wrong in ("/hermes/config.yaml", "SOUL.md", "../SOUL.md"):
            with self.subTest(wrong), self.assertRaises(ValidationError):
                HermesSettings(soul_path=wrong)
        self.assertEqual("", HermesSettings(soul_path="").soul_path)
        self.assertTrue(HermesSettings.model_fields["soul_path"].default.endswith("/SOUL.md"))


if __name__ == "__main__":
    unittest.main()
