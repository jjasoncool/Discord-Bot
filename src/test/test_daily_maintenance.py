"""每日 04:00 維護的編排（`llm/persona/daily_maintenance.py`）。

守的底線：
  - 六步照順序跑（表情字典、梗衰減、persona agent、發布精簡版、流行語、夜間資料庫補寫），一步失敗不拖累後面
  - 同一時間只跑一輪：已經在跑時再叫不重跑
  - 重啟後補跑：上一個該跑的 04:00 之後沒跑過（沒有紀錄或紀錄更早）才補

同檔另有 agent 關掉、04:00 跨日計算、每天到點只跑一次幾組。各步驟都是假的。
"""

import asyncio
import contextlib
import os
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
import llm.persona.agent.batch as agent_batch  # noqa: E402
import llm.persona.agent.publish as agent_publish  # noqa: E402
import llm.persona.member_names as member_names  # noqa: E402
import llm.persona.personality_extractor as extractor  # noqa: E402
import llm.persona.signature_tag_extractor as signature  # noqa: E402
import sys_settings.llm_settings as llm_settings  # noqa: E402
from llm.persona import daily_maintenance as dm  # noqa: E402
from llm.client.gpu_gate import Priority, current_priority, gpu_priority  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402

LOGGER = "llm.persona.daily_maintenance"
GUILD = SimpleNamespace(id=9, emojis=[])


class _Steps:
    """把六個步驟換成假函式，記下呼叫順序與參數；`fail` 指定哪幾步要炸；`gate` 讓 ③ 卡住等放行。"""

    def __init__(self):
        self.calls: list[tuple[str, dict]] = []
        self.fail: set[str] = set()
        self.agent_enabled = True
        self.evidence = {"484": {"1": ["11"], "2": ["22"]}}
        self.gate: asyncio.Event | None = None

    def _record(self, name, kwargs):
        self.calls.append((name, kwargs))
        if name in self.fail:
            raise RuntimeError(f"{name} 壞了")

    def patches(self):
        steps = self

        def emoji(guild):
            steps._record("①", {"guild": guild})

        async def sweep(guild):
            steps._record("②", {"guild": guild})

        async def batch(**kwargs):
            steps._record("③", kwargs)
            if steps.gate is not None:
                await steps.gate.wait()

        async def publish(**kwargs):
            steps._record("④", kwargs)
            if kwargs["mode"] != "off":
                kwargs["slang_result"].evidence = steps.evidence

        def slang(guild, names, evidence):
            steps._record("⑤", {"guild": guild, "member_names": names, "evidence": evidence})
            return 0

        async def drafts(guild, **kwargs):
            steps._record("⑥", {"guild": guild, **kwargs})
            return 0

        return [
            mock.patch.object(extractor, "refresh_emoji_dictionary", emoji),
            mock.patch.object(signature, "run_signature_tag_sweep", sweep),
            mock.patch.object(agent_batch, "run_batch", batch),
            mock.patch.object(agent_publish, "run_publish", publish),
            mock.patch("llm.ambient.ambient_knowledge.collect_slang", slang),
            mock.patch("llm.ambient.ambient_knowledge.local_drafts", drafts),
            mock.patch.object(agent_publish, "effective_publish_mode", lambda: "on"),
            mock.patch.object(member_names, "member_names_from_guild", lambda guild: {"1": ["甲"]}),
            mock.patch.object(llm_settings, "PersonaAgentSettings", lambda: SimpleNamespace(enabled=steps.agent_enabled)),
            # 沒設人格萃取專用的模型：③ 與 ⑥ 照主模型
            mock.patch.object(dm, "load_llm_runtime_config", lambda path: SimpleNamespace(personality_model=None, model="主模型")),
        ]

    def names(self):
        return [name for name, _ in self.calls]

    def kwargs_of(self, name):
        return next(kwargs for n, kwargs in self.calls if n == name)


class RunOnceTests(unittest.IsolatedAsyncioTestCase):
    """一輪維護：六步的順序與拿到的參數、一步失敗不拖累後面、不跟還在跑的那輪重疊。"""

    def setUp(self):
        self.steps = _Steps()
        stack = contextlib.ExitStack()
        for patch in self.steps.patches():
            stack.enter_context(patch)
        self.addCleanup(stack.close)

    async def test_manual_maintenance_stays_in_the_background(self):
        with gpu_priority(Priority.INTERACTIVE), mock.patch.object(dm, "_run_steps") as steps:
            steps.side_effect = lambda guild: self.assertEqual(current_priority(), Priority.BACKGROUND)
            self.assertTrue(await dm.run_once(GUILD))
            steps.assert_awaited_once()
            self.assertEqual(current_priority(), Priority.INTERACTIVE)

    async def test_runs_six_steps_in_order(self):
        await dm.run_once(GUILD)
        drafts = self.steps.kwargs_of("⑥")
        self.assertEqual((GUILD, "主模型"), (drafts["guild"], drafts["model"]))
        self.assertEqual((7, 20), (drafts["deadline"].hour, drafts["deadline"].minute))   # 要在 07:30 維護時段結束前收掉
        self.assertEqual(APP_TZ, drafts["deadline"].tzinfo)
        self.assertEqual(self.steps.names(), ["①", "②", "③", "④", "⑤", "⑥"])
        self.assertEqual(self.steps.kwargs_of("⑤"), {"guild": GUILD, "member_names": {"1": ["甲"]},
                                                     "evidence": self.steps.evidence})
        batch = self.steps.kwargs_of("③")
        self.assertEqual((batch["guild_id"], batch["model"], batch["member_names"]), (9, "主模型", {"1": ["甲"]}))
        publish = self.steps.kwargs_of("④")
        self.assertEqual((publish["guild_id"], publish["mode"], publish["member_names"]), (9, "on", {"1": ["甲"]}))

    async def test_slang_shares_names_and_evidence_for_one_round_only(self):
        """空結果也要沿用，下一輪改名與新的佐證才重新讀。"""
        with mock.patch.object(member_names, "member_names_from_guild", side_effect=[{"1": ["甲"]}, {"1": ["乙"]}]) as names:
            for label, evidence in (("甲", self.steps.evidence), ("乙", {})):
                self.steps.calls.clear()
                self.steps.evidence = evidence
                await dm.run_once(GUILD)
                collected = self.steps.kwargs_of("⑤")
                self.assertEqual(collected["member_names"], {"1": [label]})
                self.assertIs(collected["member_names"], self.steps.kwargs_of("④")["member_names"])
                self.assertIs(collected["evidence"], evidence)
        self.assertEqual(names.call_count, 2)

    async def test_publish_off_still_collects_and_drafts(self):
        with mock.patch.object(agent_publish, "effective_publish_mode", return_value="off"):
            await dm.run_once(GUILD)
        self.assertIsNone(self.steps.kwargs_of("⑤")["evidence"], "沒算過才讓收詞自己補算")
        self.assertEqual(self.steps.names()[-2:], ["⑤", "⑥"])

    async def test_each_failure_is_logged_and_the_rest_still_runs(self):
        self.steps.fail = {"①", "②", "③", "④", "⑤"}
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            await dm.run_once(GUILD)
        self.assertEqual(self.steps.names(), ["①", "②", "③", "④", "⑤", "⑥"], "④ 發布失敗，候選照樣收")
        self.assertIsNone(self.steps.kwargs_of("⑤")["evidence"])
        self.assertEqual(len([line for line in logs.output if "失敗" in line]), 5, "⑤ 失敗也不影響 ⑥")

    async def test_agent_disabled_skips_the_batch_only(self):
        self.steps.agent_enabled = False
        await dm.run_once(GUILD)
        self.assertEqual(self.steps.names(), ["①", "②", "④", "⑤", "⑥"])

    async def test_last_step_failure_is_logged_not_raised(self):
        self.steps.fail = {"⑤", "⑥"}
        with self.assertLogs(LOGGER, level="ERROR"):
            await dm.run_once(GUILD)                  # 最後一步失敗也不能往外丟：排程那層會當成整輪失敗
        self.assertEqual(self.steps.names(), ["①", "②", "③", "④", "⑤", "⑥"])

    async def test_a_second_round_does_not_overlap_a_running_one(self):
        self.steps.gate = asyncio.Event()
        first = asyncio.ensure_future(dm.run_once(GUILD))
        for _ in range(3):
            await asyncio.sleep(0)                    # 第一輪跑到 ③、卡在 gate
        second = None
        try:
            with self.assertLogs(LOGGER, level="INFO") as logs:
                second = asyncio.ensure_future(dm.run_once(GUILD))
                for _ in range(5):
                    await asyncio.sleep(0)
                self.assertTrue(second.done(), "第二輪要直接退出，不能跟著跑、也不能等第一輪")
            self.assertTrue(any("略過" in line for line in logs.output))
            self.assertEqual(self.steps.names(), ["①", "②", "③"], "第二輪沒有多跑任何一步")
        finally:
            self.steps.gate.set()
            if second is not None and not second.done():
                second.cancel()
        await first
        self.assertEqual(self.steps.names(), ["①", "②", "③", "④", "⑤", "⑥"])
        await dm.run_once(GUILD)                      # 跑完之後要能再跑
        self.assertEqual(self.steps.names()[-6:], ["①", "②", "③", "④", "⑤", "⑥"])

    async def test_no_guild_does_nothing(self):
        with self.assertLogs(LOGGER, level="WARNING"):
            await dm.run_once(None)
        self.assertEqual(self.steps.calls, [])


class ScheduleMathTests(unittest.TestCase):
    def test_last_and_next_run_across_the_day_boundary(self):
        before = datetime(2026, 10, 13, 3, 59, tzinfo=APP_TZ)
        at = datetime(2026, 10, 13, 4, 0, tzinfo=APP_TZ)
        after = datetime(2026, 10, 13, 4, 1, tzinfo=APP_TZ)
        self.assertEqual(dm.last_scheduled_run(before), datetime(2026, 10, 12, 4, 0, tzinfo=APP_TZ))
        self.assertEqual(dm.last_scheduled_run(at), datetime(2026, 10, 13, 4, 0, tzinfo=APP_TZ))
        self.assertEqual(dm.last_scheduled_run(after), datetime(2026, 10, 13, 4, 0, tzinfo=APP_TZ))
        self.assertEqual(dm.next_run(before), datetime(2026, 10, 13, 4, 0, tzinfo=APP_TZ))
        self.assertEqual(dm.next_run(at), datetime(2026, 10, 14, 4, 0, tzinfo=APP_TZ))
        self.assertEqual(dm.next_run(after), datetime(2026, 10, 14, 4, 0, tzinfo=APP_TZ))


class CatchUpTests(unittest.IsolatedAsyncioTestCase):
    NOW = datetime(2026, 10, 13, 11, 20, tzinfo=APP_TZ)   # 上一個該跑的是 10-13 04:00

    def setUp(self):
        self.ran = []

        async def fake_run_once(guild):
            self.ran.append(guild)

        patcher = mock.patch.object(dm, "run_once", fake_run_once)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.bot = SimpleNamespace(guilds=[GUILD])

    async def _catch_up(self, last_utc):
        with mock.patch.object(extractor, "get_last_extraction_time", lambda guild_id: last_utc):
            return await dm.catch_up_if_missed(self.bot, now=self.NOW)

    async def test_no_record_catches_up(self):
        self.assertTrue(await self._catch_up(None))
        self.assertEqual(self.ran, [GUILD])

    async def test_older_than_last_scheduled_run_catches_up(self):
        yesterday_0545_utc = datetime(2026, 10, 11, 21, 45, tzinfo=timezone.utc)   # 本機時間 10-12 05:45 < 10-13 04:00
        self.assertTrue(await self._catch_up(yesterday_0545_utc))
        self.assertEqual(self.ran, [GUILD])

    async def test_already_ran_after_last_scheduled_run_skips(self):
        today_0545_utc = datetime(2026, 10, 12, 21, 45, tzinfo=timezone.utc)   # 本機時間 10-13 05:45 ≥ 10-13 04:00
        self.assertFalse(await self._catch_up(today_0545_utc))
        self.assertEqual(self.ran, [])

    async def test_without_guild_nothing_runs(self):
        self.bot.guilds = []
        self.assertFalse(await dm.catch_up_if_missed(self.bot, now=self.NOW))
        self.assertEqual(self.ran, [])



class TickTests(unittest.IsolatedAsyncioTestCase):
    """每天 04:00 的那一輪（_tick）：時刻沒到不跑、到了跑一次、同一天再醒來不重跑、回傳下一個 04:00。"""

    def setUp(self):
        self.ran = []

        async def fake_run_once(guild):
            self.ran.append(guild)

        patcher = mock.patch.object(dm, "run_once", fake_run_once)
        patcher.start()
        self.addCleanup(patcher.stop)
        dm._ran_on = None
        self.addCleanup(setattr, dm, "_ran_on", None)
        self.guild = SimpleNamespace(id=1)
        self.bot = SimpleNamespace(guilds=[self.guild])

    async def test_runs_once_per_day_when_the_hour_arrives(self):
        self.assertEqual(datetime(2026, 10, 14, 4, 0, tzinfo=APP_TZ),
                         await dm._tick(self.bot, datetime(2026, 10, 14, 3, 59, tzinfo=APP_TZ)))
        self.assertEqual([], self.ran)
        self.assertEqual(datetime(2026, 10, 15, 4, 0, tzinfo=APP_TZ),
                         await dm._tick(self.bot, datetime(2026, 10, 14, 4, 0, 1, tzinfo=APP_TZ)))
        self.assertEqual([self.guild], self.ran)
        await dm._tick(self.bot, datetime(2026, 10, 14, 9, 0, tzinfo=APP_TZ))
        self.assertEqual([self.guild], self.ran, "同一天再醒來不重跑")
        await dm._tick(self.bot, datetime(2026, 10, 15, 4, 0, 1, tzinfo=APP_TZ))
        self.assertEqual([self.guild, self.guild], self.ran)


if __name__ == "__main__":
    unittest.main()
