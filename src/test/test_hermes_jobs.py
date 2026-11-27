"""交給 Hermes 的長工作（`services/hermes_jobs.py`），對著本機一個假的 Hermes API server。

守的底線：
  - 工作編號就是 Hermes 的 session id：只收英數小寫與連字號；轉送標頭可能帶的兩種值（子代理的 session id、主回合的
    `gwk_` 雜湊，照 Hermes 0.23.4 的算法，釘一組已知的值）都登記成同一件工作，結束後全部取消登記
  - 開 run：帶 Bearer 金鑰、session_id、model、照工作區的 provider、input、instructions，不帶 `Idempotency-Key`（帶了
    Hermes 會把報告留 24 小時）；429／503 照 Retry-After 再試，送出後斷線不重送，`admission_queued` 與其他錯誤＝沒開成；沒設金鑰不開、不登記；開成時叫 on_started(run id)；
    同一個工作編號還在跑就不開
  - 等結束：輪詢到 completed／failed／cancelled；時間或花費到八成先 steer 一次請它收尾（running 才送）；超過時間叫停、
    等它停下回 timeout（被叫停的 run 沒有報告）；問不到狀態太多次回 lost 並叫停；Hermes 重開後回 unknown 就送
    resolve-unknown、回 lost、不叫停
  - 收尾：等轉送都送完、結算寫完才讀花費與門檻（等不到標成花費可能少算）；讀完報告才刪 session（還有回合在跑就等一下
    再刪）；來源、門檻、花費交回；被取消時盡力叫停、刪 session、取消登記再往外丟；cleanup 叫停加刪 session
  - steer／stop 只對進行中的工作送，Hermes 拒絕回 False
  - 轉送端點的工作表：別名認得到同一件；`only()` 照工作算（不照別名算）；結束的工作一小時內認得是「剛結束」
"""
import asyncio
import os
import sys
import unittest

from aiohttp import web
from aiohttp.test_utils import TestServer

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from services import hermes_jobs as hj  # noqa: E402
from services.claude_usage import SPONSOR, Charge, Notice  # noqa: E402
from services.llm_proxy import RelayJob, RelayJobs  # noqa: E402
from sys_settings.hermes_settings import HermesSettings  # noqa: E402

JOB = "research-test-1"
#: 照 Hermes 0.23.4 的算法算好的值（agent/prompt_cache_scope.py：sha256("api_server|<route>|<generation>")）
JOB_GWK = "gwk_8c0bfd381d9db31672faf59c"


class FakeHermes:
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

    def app(self):
        app = web.Application()
        app.router.add_post("/v1/runs", self.post_run)
        app.router.add_get("/v1/runs/{run_id}", self.get_run)
        app.router.add_post("/v1/runs/{run_id}/{action}", self.control)
        app.router.add_delete("/api/sessions/{sid}", self.delete)
        return app

    async def post_run(self, request):
        self.runs_posted.append((dict(request.headers), await request.json()))
        if self.start_replies:
            status, body, headers = self.start_replies.pop(0)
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


class HermesJobsTests(unittest.IsolatedAsyncioTestCase):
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
                                  job_stop_grace_seconds=30, job_settle_wait_seconds=2, job_max_poll_errors=3)
        self.runner = hj.HermesJobs(settings, jobs=self.jobs, sleep=sleep, clock=lambda: self.now[0])

    def spec(self, **kw):
        base = dict(job_id=JOB, charge=Charge(SPONSOR, "research", user_id="7", ref=JOB), model="claude-sonnet-5-5",
                    budget_usd=2.0, max_seconds=900, input="查一下這個", instructions="用繁體中文寫報告")
        base.update(kw)
        return hj.JobSpec(**base)

    def test_job_ids_and_the_keys_hermes_sends(self):
        self.assertEqual((JOB, JOB_GWK), hj.affinity_keys(JOB))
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
        self.assertEqual([JOB], self.hermes.deleted, "讀完報告才刪 session")
        self.assertIsNone(self.jobs.get(JOB))
        self.assertIsNone(self.jobs.get(JOB_GWK), "結束後別名也取消登記")
        self.assertTrue(result.cost_complete)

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
        self.runner._runs[JOB] = "run_abc"
        with self.assertLogs(hj.logger, "WARNING"):
            self.assertFalse(await self.runner.stop(JOB))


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


if __name__ == "__main__":
    unittest.main()
