"""GPU 閘門（`llm.client.gpu_gate`）與拿著閘門動模型的 `LLMService`（換入模型、`held_backend`）。

守的底線：
  - 長工作（產圖）不續租就取消持有者、放閘門：產圖卡住時閘門不放，/askai、插話、日記會全部停住
  - 不打斷持有者，前景優先，同一行程同級先到先用。逾時丟 GpuBusy，不能略過跨行程鎖
  - 換入模型全程拿著閘門；換不進來請求不送、主模型照樣載回，暫停一段時間不再換
  - 一般請求的確認載入也在閘門裡：在閘門外推載入，換模型時會把主模型載回來擠格子
  - `held_backend` 被取消時等管理 API 與寫設定檔做完才放閘門；整段拿著閘門不超過總時限

同檔另有短工作互斥、半夜批次讓路、`release_model`、換入設定檢查幾組。後端是假的，跨行程另開子行程拿鎖。
"""

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client import gpu_gate as gate  # noqa: E402
from test import timing_sensitive  # noqa: E402
from test.fake_clock import FakeClock  # noqa: E402
from llm.client.http_client import LlmAPIError  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from services import llm_service  # noqa: E402
from services.llm_service import LLMService, ModelSwapError  # noqa: E402
from llm.client.lemonade_admin import LemonadeAdmin  # noqa: E402
from llm.client.http_client import LlmTimeoutError  # noqa: E402
from sys_settings.llm_settings import BackendProfile, LLMRuntimeConfig, ModelSwapSettings  # noqa: E402


class _GateTestCase(unittest.IsolatedAsyncioTestCase):
    """每個測試用獨立鎖檔，清理時核對沒有殘留的持有者或等待者。"""

    def setUp(self) -> None:
        self.enterContext(mock.patch.object(gate, "_last_release", None))
        self.addCleanup(lambda: self.assertFalse(gate.stream_busy()))
        # 每個測試用自己的鎖檔：不跟同一個容器裡執行中的 bot 搶，也不互相影響
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        patcher = mock.patch.object(gate, "CROSS_PROCESS_LOCK_PATH", os.path.join(tmp, "gpu.lock"))
        patcher.start()
        self.addCleanup(patcher.stop)


class CrossProcessQueueTests(_GateTestCase):
    """同一個容器裡另開的行程（手動抽查腳本、MCP server）也要跟 bot 一起排隊，不能直接搶模型。"""

    def hold_in_other_process(self) -> subprocess.Popen:
        proc = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl, sys, time\n"
             f"f = open({gate.CROSS_PROCESS_LOCK_PATH!r}, 'a')\n"
             # 最多等 5 秒：鎖沒被放掉時讓測試直接失敗，不要卡住整個測試
             "deadline = time.monotonic() + 5\n"
             "while True:\n"
             "    try:\n"
             "        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); break\n"
             "    except BlockingIOError:\n"
             "        if time.monotonic() > deadline: print('busy', flush=True); sys.exit(1)\n"
             "        time.sleep(0.05)\n"
             "print('locked', flush=True)\n"
             "sys.stdin.readline()\n"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        if proc.stdout.readline().strip() != "locked":
            proc.kill()
            self.fail("鎖一直沒被放掉，別的行程拿不到")
        return proc

    async def test_waits_while_another_process_holds_the_gpu(self):
        other = self.hold_in_other_process()
        entered = asyncio.Event()

        async def job():
            async with gate.stream_exclusive():
                entered.set()

        task = asyncio.create_task(job())
        await asyncio.sleep(0.3)
        self.assertFalse(entered.is_set(), "別的行程在用，要排隊")
        other.communicate("\n")          # 對方用完
        await asyncio.wait_for(task, 2)
        self.assertTrue(entered.is_set())

    @timing_sensitive
    async def test_lock_is_released_after_use_and_after_cancel(self):
        async with gate.stream_exclusive():
            pass
        other = self.hold_in_other_process()   # 用完有放，別的行程拿得到
        waiting = asyncio.create_task(gate.stream_exclusive().__aenter__())
        await asyncio.sleep(0.15)
        waiting.cancel()                        # 等的途中被取消（例如逾時放行）
        await asyncio.gather(waiting, return_exceptions=True)
        other.communicate("\n")
        self.hold_in_other_process().communicate("\n")   # 取消的不會留著鎖

    @timing_sensitive
    async def test_takes_turns_with_another_process(self):
        """本行程有一串工作時，別的行程也要插得進來（輪流用，不是等整串做完）。"""
        # 放鎖後的讓位窗口拉長：外部行程每 0.02 秒輪詢一次，機器忙時它可能好幾百毫秒排不到 CPU，
        # 0.2 秒的窗口會剛好錯過、被本行程的下一件搶回去（手動／CI 同時跑別的東西時出現過一次）
        self.enterContext(mock.patch.object(gate, "_CROSS_PROCESS_YIELD_S", 1.0))
        order = []
        poller = subprocess.Popen(
            [sys.executable, "-c",
             "import fcntl, sys, time\n"
             f"f = open({gate.CROSS_PROCESS_LOCK_PATH!r}, 'a')\n"
             "deadline = time.monotonic() + 5\n"
             "print('polling', flush=True)\n"
             "while time.monotonic() < deadline:\n"
             "    try:\n"
             "        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB); print('got', flush=True); sys.exit(0)\n"
             "    except BlockingIOError:\n"
             # 輪詢間隔要遠小於放鎖後讓位的時間，機器忙時才不會剛好錯過
             "        time.sleep(0.02)\n"
             "print('never', flush=True)\n"],
            stdout=subprocess.PIPE, text=True,
        )

        async def job(tag, hold):
            async with gate.stream_exclusive():
                order.append(tag)
                await asyncio.sleep(hold)

        async with gate.stream_exclusive():
            # 本行程先佔著，等外部行程真的開始輪詢才放（機器忙時另開行程要好一陣子才跑起來）
            self.assertEqual((await asyncio.to_thread(poller.stdout.readline)).strip(), "polling")
            await asyncio.sleep(0.1)
            follow = asyncio.create_task(job("b", 0.3))   # 緊接著還有下一件
        line = await asyncio.to_thread(poller.stdout.readline)
        order.append(line.strip())
        await follow
        poller.communicate()
        self.assertEqual(order[0], "got", f"外部行程要在下一件之前插進來：{order}")

    async def test_long_wait_is_logged_and_capped(self):
        other = self.hold_in_other_process()
        clock = FakeClock()
        try:
            with mock.patch.object(gate, "_clock", clock.now), mock.patch.object(gate, "_async_sleep", clock.sleep), \
                 mock.patch.object(gate, "_CROSS_PROCESS_WARN_S", 0.2), \
                 mock.patch.object(gate, "_CROSS_PROCESS_MAX_WAIT_S", 0.5):
                with self.assertLogs("llm.client.gpu_gate", "WARNING") as logs:
                    for level in (gate.Priority.BACKGROUND, gate.Priority.INTERACTIVE):
                        with gate.gpu_priority(level), self.assertRaises(gate.GpuBusy):
                            async with gate.stream_exclusive():
                                self.fail("超過上限或改成前景工作都不得和其他行程同時使用")
                self.assertTrue(any("已等" in line for line in logs.output), logs.output)
                self.assertEqual(clock.now(), 1.0)
                self.assertTrue(gate.cross_process_status()["other_process"])
        finally:
            other.communicate("\n")

    async def test_unopenable_lock_never_allows_uncoordinated_access(self):
        with mock.patch.object(gate, "CROSS_PROCESS_LOCK_PATH", "/proc/nope/gpu.lock"):
            with self.assertLogs("llm.client.gpu_gate", "ERROR"):
                self.assertIsNone(gate.cross_process_status()["other_process"])
                with gate.gpu_priority(gate.Priority.INTERACTIVE), self.assertRaisesRegex(gate.GpuBusy, "鎖檔"):
                    async with gate.wait_at_most(gate.stream_exclusive(), 1):
                        self.fail("主鎖檔無法使用")
                with self.assertRaises(gate.GpuBusy), gate.gpu_exclusive_sync():
                    self.fail("同步工作也必須拿到主鎖")

    async def test_invalid_marker_does_not_affect_the_holder(self):
        os.mkdir(gate._marker_path(gate.Priority.INTERACTIVE))
        with self.assertLogs("llm.client.gpu_gate", "ERROR"):
            self.assertIsNone(gate.cross_process_status()["other_process"])
            with self.assertRaises(gate.GpuBusy), gate.gpu_exclusive_sync():
                self.fail("批次不能在優先標記損壞時進入")
            other = self.hold_in_other_process()
            try:
                with gate.gpu_priority(gate.Priority.INTERACTIVE), self.assertRaises(gate.GpuBusy):
                    async with gate.stream_exclusive():
                        self.fail("前景不能忽略壞掉的等候標記")
                self.assertTrue(gate.cross_process_status()["other_process"])
            finally:
                other.communicate("\n")

    async def test_only_new_files_get_shared_permissions_and_user_io_errors_propagate(self):
        marker = gate._marker_path(gate.Priority.DIRECT)
        with gate.gpu_priority(gate.Priority.DIRECT), mock.patch.object(gate.os, "fchmod", wraps=os.fchmod) as chmod:
            with self.assertRaisesRegex(OSError, "使用者程式出錯"):
                async with gate.stream_exclusive():
                    raise OSError("使用者程式出錯")
            for path in (gate.CROSS_PROCESS_LOCK_PATH, marker):
                self.assertEqual(os.stat(path).st_mode & 0o777, 0o644)
            self.assertEqual(chmod.call_count, 2)
            chmod.reset_mock()
            with gate.gpu_exclusive_sync():
                chmod.assert_not_called()


class SyncGateTests(_GateTestCase):
    """同步版閘門（情報搜尋的批次算向量、MCP 算問句向量）：和 bot 的 stream_exclusive 排同一個隊。"""

    hold_in_other_process = CrossProcessQueueTests.hold_in_other_process

    async def test_sync_gate_waits_for_another_process_and_releases(self):
        other = self.hold_in_other_process()
        entered = []

        def job():
            with gate.gpu_exclusive_sync():
                entered.append(True)

        task = asyncio.get_running_loop().run_in_executor(None, job)
        await asyncio.sleep(0.3)
        self.assertEqual(entered, [], "別的行程在用，要排隊")
        other.communicate("\n")
        await asyncio.wait_for(task, 2)
        self.assertEqual(entered, [True])
        self.hold_in_other_process().communicate("\n")   # 用完有放

    def test_explicit_wait_replaces_the_default_limit(self):
        """批次給的上限比預設長，應等到自己的上限才丟 GpuBusy。"""
        now = [1000.0]

        def advance(delay):
            now[0] += delay

        with mock.patch.object(gate, "_clock", lambda: now[0]), \
             mock.patch.object(gate, "_CROSS_PROCESS_MAX_WAIT_S", 1.0), \
             mock.patch.object(gate, "time", mock.Mock(sleep=advance)), \
             mock.patch.object(gate.fcntl, "flock", mock.Mock(side_effect=BlockingIOError)):
            with self.assertRaises(gate.GpuBusy), gate.gpu_exclusive_sync(max_wait_seconds=5.0):
                self.fail("沒有拿到鎖")
            self.assertEqual(now[0], 1005.0)

    @timing_sensitive
    async def test_sync_gate_gives_up_after_max_wait(self):
        """互動式查詢等不起：別的行程佔著超過上限就丟 GpuBusy，而且不會留著鎖。"""
        # 縮短預設上限，呼叫端指定的上限失效時也不會卡住。
        patcher = mock.patch.object(gate, "_CROSS_PROCESS_MAX_WAIT_S", 2.0)
        patcher.start()
        self.addCleanup(patcher.stop)
        other = self.hold_in_other_process()

        def job():
            with gate.gpu_exclusive_sync(max_wait_seconds=0.3):
                pass

        loop = asyncio.get_running_loop()
        with self.assertRaises(gate.GpuBusy):
            await asyncio.wait_for(loop.run_in_executor(None, job), 3)
        other.communicate("\n")
        self.hold_in_other_process().communicate("\n")   # 放棄等待的那次沒拿到鎖，也沒留下鎖

    @timing_sensitive
    async def test_sync_gate_blocks_the_bot_while_held(self):
        held, release = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def job():
            with gate.gpu_exclusive_sync():
                loop.call_soon_threadsafe(held.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(5)

        async def use_stream():
            async with gate.stream_exclusive():
                self.assertEqual(gate.current_owner(), "llm")

        worker = loop.run_in_executor(None, job)
        await asyncio.wait_for(held.wait(), 2)
        bot = asyncio.create_task(use_stream())
        await asyncio.sleep(0.3)
        self.assertFalse(bot.done(), "同步版拿著鎖時，bot 的串流要等")
        release.set()
        await asyncio.wait_for(worker, 2)
        await asyncio.wait_for(bot, 2)


class PriorityQueueTests(_GateTestCase):
    """用真實暫存鎖檔排隊，讓同步與非同步工作都遇到正在執行的持有者。"""

    def setUp(self):
        super().setUp()
        self.enterContext(mock.patch.object(gate, "_CROSS_PROCESS_POLL_S", 0.005))
        self.enterContext(mock.patch.object(gate, "_CROSS_PROCESS_YIELD_S", 0.0))
        self.order = []

    async def queue(self, name, level):
        async def use():
            async with gate.gpu_exclusive(name):
                self.order.append((name, gate.current_priority()))

        with gate.gpu_priority(level):
            task = asyncio.create_task(use())
        await asyncio.sleep(0)  # 先登記，才能控制下一件到達的順序。
        return task

    async def test_priority_is_scoped_including_threads_and_exceptions(self):
        self.assertIs(gate.current_priority(), gate.Priority.BACKGROUND)
        before = gate._LAST_FOREGROUND_ACTIVITY_MONO
        with gate.gpu_priority(gate.Priority.DIRECT):
            with self.assertRaises(ValueError), gate.gpu_priority(gate.Priority.INTERACTIVE):
                self.assertIs(await asyncio.to_thread(gate.current_priority), gate.Priority.INTERACTIVE)
                raise ValueError
            self.assertIs(gate.current_priority(), gate.Priority.DIRECT)
        self.assertIs(gate.current_priority(), gate.Priority.BACKGROUND)
        self.assertEqual(gate._LAST_FOREGROUND_ACTIVITY_MONO, before)

    async def test_priority_then_fifo_without_interrupting_the_holder(self):
        p = gate.Priority
        entries = [("a", p.BACKGROUND), ("b", p.AMBIENT), ("c", p.DIRECT), ("d", p.INTERACTIVE),
                   ("e", p.DIRECT), ("f", p.INTERACTIVE), ("g", p.BACKGROUND)]
        async with gate.gpu_exclusive("imagegen"):
            tasks = [await self.queue(name, level) for name, level in entries]
            self.assertEqual(gate.current_owner(), "imagegen")
            self.assertEqual([], self.order)
        await asyncio.wait_for(asyncio.gather(*tasks), 3)
        self.assertEqual([name for name, _ in self.order], ["d", "f", "c", "e", "b", "a", "g"])
        self.assertEqual(dict(self.order), dict(entries))

    async def test_sync_and_async_share_one_fifo_per_priority(self):
        """把同步工作排在同級的兩個非同步工作中間。另一個等級的前景仍應先進。"""
        loop = asyncio.get_running_loop()
        sleeping = asyncio.Event()

        def poll(delay):
            loop.call_soon_threadsafe(sleeping.set)
            time.sleep(delay)

        def sync():
            with gate.gpu_exclusive_sync(max_wait_seconds=3):
                self.order.append(("sync", gate.current_priority()))

        self.enterContext(mock.patch.object(gate, "time", mock.Mock(sleep=poll)))
        async with gate.stream_exclusive():
            first = await self.queue("a", gate.Priority.DIRECT)
            with gate.gpu_priority(gate.Priority.DIRECT):
                middle = asyncio.create_task(asyncio.to_thread(sync))
            await asyncio.wait_for(sleeping.wait(), 2)
            last = await self.queue("b", gate.Priority.DIRECT)
            user = await self.queue("user", gate.Priority.INTERACTIVE)
        await asyncio.wait_for(asyncio.gather(first, middle, last, user), 4)
        self.assertEqual([name for name, _ in self.order], ["user", "a", "sync", "b"])

    async def test_cancel_and_timeout_remove_the_priority_marker(self):
        """放棄排隊的互動不能擋住後面較低優先的工作。"""
        async with gate.stream_exclusive():
            cancelled = await self.queue("cancelled", gate.Priority.INTERACTIVE)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            with gate.gpu_priority(gate.Priority.DIRECT), self.assertRaises(gate.GpuBusy):
                async with gate.wait_at_most(gate.gpu_exclusive("limited"), 0):
                    self.fail("不能打斷持有者")
            self.assertEqual(gate.current_owner(), "llm")
        self.assertFalse(gate.stream_busy())
        with gate.gpu_exclusive_sync(max_wait_seconds=0):
            self.assertEqual(gate.current_owner(), "sync")
        self.assertEqual(self.order, [])

    async def test_a_process_waiting_on_the_main_lock_can_still_yield(self):
        other = CrossProcessQueueTests.hold_in_other_process(self)
        try:
            first = await self.queue("batch", gate.Priority.BACKGROUND)
            second = await self.queue("user", gate.Priority.INTERACTIVE)
            self.assertTrue(gate.cross_process_status()["other_process"])
            self.assertIsNone(gate.current_owner())
        finally:
            other.communicate("\n")
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        self.assertEqual([name for name, _ in self.order], ["user", "batch"])

    async def test_cross_process_waiters_have_priority_until_exit(self):
        """子行程排到主鎖前先停在輪詢。前景退出後，留下的空檔案不能讓同步批次一直等。"""
        script = """
import os, sys, unittest, test
assert test._TEST_RUN
from llm.client import gpu_gate as gate
gate.CROSS_PROCESS_LOCK_PATH = sys.argv[1]
def pause(delay):
    print("waiting", flush=True)
    sys.stdin.readline()
    os._exit(0)
gate.time.sleep = pause
with gate.gpu_priority(gate.Priority.DIRECT), gate.gpu_exclusive_sync():
    raise AssertionError("另一行程持有鎖")
"""
        async with gate.stream_exclusive():
            # 子行程模擬突然中止，讓它的暫存目錄由這個測試一起清理。
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-B", "-c", script, gate.CROSS_PROCESS_LOCK_PATH, cwd=SRC_DIR,
                env={**os.environ, "TMPDIR": os.path.dirname(gate.CROSS_PROCESS_LOCK_PATH)},
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
            try:
                self.assertEqual(await asyncio.wait_for(proc.stdout.readline(), 10), b"waiting\n")
            except BaseException:
                if proc.returncode is None:
                    proc.kill()
                await proc.wait()
                raise
        try:
            with self.assertRaises(gate.GpuBusy), gate.gpu_exclusive_sync(max_wait_seconds=0):
                self.fail("別的行程已排了更優先的工作")
            with gate.gpu_priority(gate.Priority.INTERACTIVE):
                async with gate.wait_at_most(gate.stream_exclusive(), 2):
                    self.assertEqual(gate.current_owner(), "llm")
        except gate.GpuBusy:
            self.fail("跨行程排隊中的一般工作不能擋住更優先的互動")
        finally:
            await proc.communicate(b"\n")
        self.assertEqual(proc.returncode, 0)
        with gate.gpu_exclusive_sync(max_wait_seconds=0):
            self.assertEqual(gate.current_owner(), "sync")


class UnittestLockPathTests(unittest.TestCase):
    """在容器裡跑單元測試不能用正式鎖檔：容器的環境變數指向和 search-mcp 共用的那一個，
    測試去搶它就會跟執行中的 bot、search-mcp 互相等。"""

    def test_unittest_replaces_the_lock_path_from_the_container_env(self):
        shared = "/nonexistent/shared/lemonade_gpu.lock"
        result = subprocess.run(
            [sys.executable, "-c",
             "import unittest, test\n"
             "from llm.client import gpu_gate\n"
             "print(gpu_gate.CROSS_PROCESS_LOCK_PATH)\n"],
            cwd=SRC_DIR, env={**os.environ, "LEMONADE_GPU_LOCK_PATH": shared},
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotEqual(result.stdout.strip(), shared)


class StreamExclusiveRegressionTests(_GateTestCase):
    """短工作（對話、批次 embedding）：一次只進一個、持有者是 llm，不開 watchdog。"""

    async def test_is_mutually_exclusive(self):
        order = []

        async def worker(tag: str, hold: float):
            async with gate.stream_exclusive():
                order.append(f"{tag}-in")
                await asyncio.sleep(hold)
                order.append(f"{tag}-out")

        first = asyncio.create_task(worker("a", 0.1))
        await asyncio.sleep(0.01)          # 確保 a 先進去
        second = asyncio.create_task(worker("b", 0.0))
        await asyncio.gather(first, second)

        # b 必須整段等在門外，不可以插進 a 的區段中間
        self.assertEqual(order, ["a-in", "a-out", "b-in", "b-out"])

    async def test_busy_flag_and_owner(self):
        self.assertFalse(gate.stream_busy())
        self.assertIsNone(gate.current_owner())

        async with gate.stream_exclusive():
            self.assertTrue(gate.stream_busy())
            self.assertEqual(gate.current_owner(), "llm")
            # 短工作不是產圖：/askai 不該因此被告知「正在產圖」
            self.assertFalse(gate.imagegen_busy())

        self.assertFalse(gate.stream_busy())
        self.assertIsNone(gate.current_owner())

    @timing_sensitive
    async def test_no_lease_never_expires(self):
        """`lease_seconds=None` ＝ 不開 watchdog，持有多久都不會被取消。"""
        async with gate.gpu_exclusive("llm") as lease:
            self.assertIsNone(lease.lease_seconds)
            self.assertFalse(lease.expired)
            await asyncio.sleep(0.3)
            self.assertTrue(gate.stream_busy())
        self.assertFalse(gate.stream_busy())


class LeaseTests(_GateTestCase):
    """長工作路徑（產圖）：心跳續租、卡死自我了斷。"""

    async def test_imagegen_owner_is_distinguishable(self):
        async with gate.gpu_exclusive("imagegen", lease_seconds=5):
            self.assertTrue(gate.stream_busy())
            self.assertTrue(gate.imagegen_busy())
            self.assertEqual(gate.current_owner(), "imagegen")
        self.assertFalse(gate.imagegen_busy())

    async def test_expiry_cancels_holder_and_releases_gate(self):
        """不續租 → watchdog 取消持有者 → finally 把閘門放掉。

        這一條是整個租約設計的存在理由；拿掉它，ComfyUI 卡死時 bot 會靜默全死。
        """
        entered = asyncio.Event()

        async def stuck_holder():
            async with gate.gpu_exclusive("imagegen", lease_seconds=0.3):
                entered.set()
                await asyncio.sleep(30)     # 假裝 ComfyUI 卡死，永遠不 renew

        task = asyncio.create_task(stuck_holder())
        await entered.wait()
        self.assertTrue(gate.imagegen_busy())

        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertFalse(gate.stream_busy(), "租約到期後閘門必須放掉")
        self.assertIsNone(gate.current_owner())

    async def test_renew_keeps_long_job_alive(self):
        """持續心跳的長工作不可以被誤殺——租約長度與工作總長解耦。"""
        finished = False
        clock = FakeClock()

        async def polling_holder():
            nonlocal finished
            # 租約 1 秒、每 0.4 秒續一次、共 2 秒：總長超過單次租約，續租有效才跑得完（虛擬時間，瞬間跑完）
            async with gate.gpu_exclusive("imagegen", lease_seconds=1.0) as lease:
                for _ in range(5):
                    await clock.sleep(0.4)
                    lease.renew()           # 模擬 ComfyUI 輪詢成功
                finished = True

        with mock.patch.object(gate, "_clock", clock.now), mock.patch.object(gate, "_async_sleep", clock.sleep):
            await asyncio.wait_for(asyncio.create_task(polling_holder()), timeout=5)
        self.assertTrue(finished)
        self.assertFalse(gate.stream_busy())

    async def test_gate_is_reusable_after_expiry(self):
        """被 watchdog 收掉之後，下一個工作要能正常進場（不留殘留狀態）。"""
        clock = FakeClock()

        async def stuck_holder():
            async with gate.gpu_exclusive("imagegen", lease_seconds=0.2):
                await clock.sleep(30)

        with mock.patch.object(gate, "_clock", clock.now), mock.patch.object(gate, "_async_sleep", clock.sleep):
            task = asyncio.create_task(stuck_holder())
            await clock.sleep(0.05)
            with self.assertRaises(asyncio.CancelledError):
                await task

        async with gate.stream_exclusive():
            self.assertEqual(gate.current_owner(), "llm")


class YieldToForegroundTest(unittest.IsolatedAsyncioTestCase):
    """半夜的批次（人格 agent、夜間資料庫的本地補寫）每一步開始前讓路給前景。"""

    async def test_waits_while_the_gate_or_foreground_is_busy_and_gives_up_at_the_limit(self):
        clock = FakeClock(start=1000.0)
        with mock.patch.object(gate, "_clock", clock.now), mock.patch.object(gate, "_async_sleep", clock.sleep), \
                mock.patch.object(gate, "_LAST_FOREGROUND_ACTIVITY_MONO", 0.0):
            self.assertEqual(await gate.yield_to_foreground("t", grace_seconds=30), 0.0, "沒人在用就不等")

            with mock.patch.object(gate, "stream_busy", lambda: clock.now() < 1009.0):   # 有人拿著閘門到 1009
                waited = await gate.yield_to_foreground("t", grace_seconds=30, poll=2.0)
            self.assertGreaterEqual(waited, 9.0, "閘門被拿著：等到放掉")
            self.assertLess(waited, 12.0)

            gate.note_foreground_activity()
            waited = await gate.yield_to_foreground("t", grace_seconds=30, poll=2.0)
            self.assertGreaterEqual(waited, 30.0, "前景剛用過：等到寬限期過")
            before = gate._LAST_FOREGROUND_ACTIVITY_MONO
            gate.note_foreground_activity()
            self.assertEqual(await gate.yield_to_foreground("t", grace_seconds=999, max_wait=10, poll=2.0), 10.0,
                             "等到上限就照常進行")
            self.assertGreater(gate._LAST_FOREGROUND_ACTIVITY_MONO, before)
            stamp = gate._LAST_FOREGROUND_ACTIVITY_MONO
            await gate.yield_to_foreground("t", grace_seconds=999, max_wait=4, poll=2.0)
            self.assertEqual(gate._LAST_FOREGROUND_ACTIVITY_MONO, stamp, "讓路本身不算前景活動")

    async def test_the_persona_agent_uses_the_shared_yield(self):
        from llm.persona.agent import agent

        shared = mock.AsyncMock(return_value=0.0)
        with mock.patch.object(agent, "yield_to_foreground", shared):
            await agent._yield_to_foreground("abc")
        self.assertIn("abc", shared.await_args.args[0])
        self.assertEqual(shared.await_args.kwargs["max_wait"], agent.YIELD_MAX_WAIT_SECONDS)


class _FakeClient:
    """只記錄呼叫，不打網路。"""

    def __init__(self, admin: bool = False) -> None:
        self.unloaded: list[str] = []
        self.chats: list[tuple[str, dict | None]] = []
        self.admin = self if admin else None   # 有管理 API 的後端才有 admin

    def unload(self, *, model: str, **_kw) -> None:
        self.unloaded.append(model)

    async def chat_completion(self, *, model: str, messages, extra_body=None, **_kw):
        self.chats.append((model, extra_body))
        return {"choices": [{"message": {"content": ""}}]}


def _service(backend: str) -> tuple[LLMService, _FakeClient]:
    """繞過 __init__（會讀 prompt 檔），只裝上 release_model 需要的狀態。"""
    svc = LLMService.__new__(LLMService)
    config = LLMRuntimeConfig(
        backend=backend,
        model="Qwen3.8-27B-GGUF-UD-Q4_K_XL",
        embed_model="Qwen3-Embedding-0.6B-GGUF",
    )
    svc._load_runtime_config_cached = lambda: config  # type: ignore[method-assign]
    client = _FakeClient(admin=backend in ("lemonade", "ollama"))   # vLLM 沒有 admin
    svc._client = client
    return svc, client


class ReleaseModelTests(_GateTestCase):
    """「讓出 VRAM」這個意圖在各後端的實作分派。"""

    async def test_lemonade_calls_unload(self):
        svc, client = _service("lemonade")
        self.assertTrue(await svc.release_model("m1"))
        self.assertEqual(client.unloaded, ["m1"])
        self.assertEqual(client.chats, [], "Lemonade 不該走 chat 路徑")

    async def test_ollama_unloads_through_its_admin_not_the_chat_path(self):
        svc, client = _service("ollama")
        self.assertTrue(await svc.release_model("m1"))
        self.assertEqual(client.unloaded, ["m1"])
        self.assertEqual(client.chats, [], "拿著閘門時不能走會回頭要閘門的對話路徑")

    async def test_backend_without_admin_cannot_release(self):
        svc, client = _service("vllm")
        self.assertFalse(await svc.release_model("m1"))
        self.assertEqual((client.unloaded, client.chats), ([], []))

    async def test_vllm_is_a_noop(self):
        """一 process 一 model、沒有 swap 概念——做不到就誠實回 False，不要假裝。"""
        svc, client = _service("vllm")
        self.assertFalse(await svc.release_model("m1"))
        self.assertEqual(client.unloaded, [])
        self.assertEqual(client.chats, [])

    async def test_does_not_reacquire_the_gate(self):
        """呼叫端已持有閘門時 `release_model()` 必須能跑完。

        它若走 `chat_raw`（會再 acquire 一次 `stream_exclusive()`）就會死鎖，
        而死鎖的症狀是「bot 靜默不動」，非常難查——所以直接用測試釘住。
        """
        svc, client = _service("ollama")
        async with gate.gpu_exclusive("imagegen", lease_seconds=5):
            await asyncio.wait_for(svc.release_model("m1"), timeout=2)
        self.assertEqual(client.unloaded, ["m1"])
        self.assertEqual(client.chats, [], "卸載走管理端點，不走會回頭要閘門的對話路徑")


class _SwapBackend:
    """假的 Lemonade：記錄管理動作與請求的先後、當下閘門由誰拿著；`loaded` 是後端現在載著的模型。"""

    alert_kind = "lemonade-test"

    def __init__(self, loaded=("main", "ocr"), *, can_load: bool = True) -> None:
        self.loaded = set(loaded)
        self.events: list[tuple] = []
        self.fail_load: set[str] = set()
        #: 這幾顆的載入在後端其實成功了，只是用戶端等不到回應（逾時）
        self.load_then_timeout: set[str] = set()
        #: 給了就讓確認載入卡在執行緒裡，等它被 set 才做完
        self.ensure_gate = None
        #: 給了就讓 `load_gate_model` 的載入卡在執行緒裡，等它被 set 才做完
        self.load_gate = None
        self.load_gate_model = ""
        self.hold: asyncio.Event | None = None
        self.chat_started = asyncio.Event()
        self.admin = self
        if not can_load:   # 只有卸載的後端（像 Ollama）：沒有 load
            self.load = None

    def is_loaded(self, model: str) -> bool:
        return model in self.loaded

    def load(self, *, model_name: str, recipe_options: dict, timeout: float, save_options: bool = True) -> None:
        self.events.append(("load", model_name, dict(recipe_options), save_options, gate.current_owner()))
        if self.load_gate is not None and model_name == self.load_gate_model:
            self.load_gate.wait(5)
        if model_name in self.fail_load:
            raise LlmAPIError("HTTP 500", status=500, detail='{"error": {"message": "llama-server failed to start"}}')
        self.loaded.add(model_name)
        if model_name in self.load_then_timeout:
            raise LlmTimeoutError("load timed out")

    def unload(self, *, model: str, timeout: float = 60.0) -> None:
        self.events.append(("unload", model, gate.current_owner()))
        if model not in self.loaded:
            raise LlmAPIError("HTTP 404", status=404)
        self.loaded.discard(model)

    def ensure_loaded(self, *, model: str, options, load_timeout: float = 180.0) -> None:
        self.events.append(("ensure", model, gate.current_owner()))
        if self.ensure_gate is not None:
            self.ensure_gate.wait(5)
        self.events.append(("ensured", model))

    async def chat_completion(self, *, model: str, messages, extra_body=None, self_heal: bool = True, **_kw):
        self.events.append(("chat", model, gate.current_owner(), self_heal, model in self.loaded))
        self.chat_started.set()
        if self.hold is not None:
            await self.hold.wait()
        return {"choices": [{"message": {"content": f"answer from {model}"}, "finish_reason": "stop"}]}

    def of(self, kind: str) -> list[tuple]:
        return [e for e in self.events if e[0] == kind]


def _swap_config(swap=("small",)) -> LLMRuntimeConfig:
    return LLMRuntimeConfig(
        backend="lemonade", model="main", embed_model="emb", moderation_model="small", ocr_model="ocr",
        backends={"lemonade": BackendProfile(
            model_load_options={"main": {"ctx_size": 65536}, "small": {"ctx_size": 4096}},
            swap_in_models=list(swap))},
    )


def _swap_service(backend: _SwapBackend, config: LLMRuntimeConfig | None = None) -> LLMService:
    svc = LLMService.__new__(LLMService)
    config = config or _swap_config()
    svc._load_runtime_config_cached = lambda: config  # type: ignore[method-assign]
    svc._client = backend
    svc.settings = llm_service.LLM_SERVICE_SETTINGS
    svc.timeout = 30
    svc.model_default = "main"
    return svc


async def _ask(svc: LLMService, model: str) -> str:
    return await svc.chat_raw(model=model, messages=[{"role": "user", "content": "審核這段"}])


async def _settled() -> None:
    """等換入那一輪收尾：呼叫端拿到結果就先返回（不必等主模型載回），卸掉、載回在背景做完。"""
    for task in list(llm_service._SWAP_ROUNDS.values()):
        await task


class ModelSwapTests(_GateTestCase):
    """設定檔 `swap_in_models` 的模型：拿著閘門換掉主模型、送完換回來。"""

    def setUp(self) -> None:
        super().setUp()
        llm_service._SWAP_JOBS.clear()
        llm_service._SWAP_ROUNDS.clear()
        llm_service._SWAP_FAILED_AT.clear()
        mock.patch.object(llm_service, "_SWAP_LEFTOVERS_CHECKED", False).start()
        mock.patch.object(llm_service, "_swap_sleep", lambda _s: asyncio.sleep(0)).start()
        self.addCleanup(llm_service._SWAP_JOBS.clear)
        self.addCleanup(llm_service._SWAP_ROUNDS.clear)
        self.addCleanup(llm_service._SWAP_FAILED_AT.clear)
        self.inform = mock.patch.object(llm_service.owner_alerts, "inform").start()
        self.emit = mock.patch.object(llm_service.owner_alerts, "emit").start()
        self.addCleanup(mock.patch.stopall)

    async def asyncTearDown(self):
        # 回覆先送到，背景換回主模型後才會放掉閘門。
        tasks = tuple(llm_service._SWAP_ROUNDS.values())
        if tasks:
            _, pending = await asyncio.wait(tasks, timeout=5)
            self.assertFalse(pending)

    async def test_loading_happens_inside_the_gate(self):
        """一般請求的確認載入在閘門裡做：閘門外推載入會在別人換模型時把主模型載回來、擠掉格子。"""
        backend = _SwapBackend()
        self.assertEqual(await _ask(_swap_service(backend), "main"), "answer from main")
        self.assertEqual([e[:3] for e in backend.events if e[0] != "ensured"],
                         [("ensure", "main", "llm"), ("chat", "main", "llm")])

    async def test_swap_runs_the_whole_sequence_under_the_gate(self):
        backend = _SwapBackend()
        self.assertEqual(await _ask(_swap_service(backend), "small"), "answer from small")
        await _settled()
        owner = llm_service.SWAP_OWNER_PREFIX + "small"
        # load 的 False＝不存進後端；chat 的 False＝不自癒：換進來的壞了不在這輪重開，交給呼叫端改用主模型
        self.assertEqual(backend.events, [
            ("unload", "main", owner),
            ("load", "small", {"ctx_size": 4096}, False, owner),
            ("chat", "small", owner, False, True),
            ("unload", "small", owner),
            ("load", "main", {"ctx_size": 65536}, False, owner),
        ])
        self.assertEqual(backend.loaded, {"main", "ocr"}, "讀字模型不動、主模型載回來")
        self.assertIsNone(gate.current_owner())

    async def test_requests_arriving_together_share_one_swap(self):
        backend = _SwapBackend()
        backend.hold = asyncio.Event()
        svc = _swap_service(backend)
        first = asyncio.create_task(_ask(svc, "small"))
        await backend.chat_started.wait()
        self.assertTrue(llm_service.model_swap_in_progress())
        second = asyncio.create_task(_ask(_swap_service(backend), "small"))   # 另一份表單、另一個 LLMService
        await asyncio.sleep(0)
        backend.hold.set()
        self.assertEqual(await asyncio.gather(first, second), ["answer from small"] * 2)
        await _settled()
        self.assertEqual(len([e for e in backend.of("load") if e[1] == "small"]), 1)
        self.assertEqual(len([e for e in backend.of("load") if e[1] == "main"]), 1)
        self.assertFalse(llm_service.model_swap_in_progress())

    async def test_batch_limit_hands_the_gate_back_between_rounds(self):
        """一輪送滿上限就先換回主模型、放閘門：排在後面的主模型請求先做，剩下的下一輪再換。"""
        backend = _SwapBackend()
        backend.hold = asyncio.Event()
        svc = _swap_service(backend)
        with mock.patch.object(llm_service, "_SWAP", ModelSwapSettings(batch_limit=1)):
            first = asyncio.create_task(_ask(svc, "small"))
            await backend.chat_started.wait()
            second = asyncio.create_task(_ask(svc, "small"))
            main = asyncio.create_task(_ask(svc, "main"))
            await asyncio.sleep(0.05)
            backend.hold.set()
            results = await asyncio.gather(first, second, main)
        self.assertEqual(results, ["answer from small", "answer from small", "answer from main"])
        chats = [e[1] for e in backend.of("chat")]
        self.assertEqual(chats, ["small", "main", "small"], "主模型請求排在兩輪之間")
        self.assertEqual(len([e for e in backend.of("load") if e[1] == "small"]), 2)

    async def test_main_requests_wait_until_main_is_back(self):
        backend = _SwapBackend()
        backend.hold = asyncio.Event()
        svc = _swap_service(backend)
        swapped = asyncio.create_task(_ask(svc, "small"))
        await backend.chat_started.wait()
        main = asyncio.create_task(_ask(svc, "main"))
        await asyncio.sleep(0.05)
        self.assertEqual(backend.of("ensure"), [], "主模型請求還在排閘門，不能先去推載入")
        backend.hold.set()
        await asyncio.gather(swapped, main)
        await _settled()
        names = [(e[0], e[1]) for e in backend.events]
        self.assertLess(names.index(("load", "main")), names.index(("ensure", "main")))
        self.assertEqual(backend.of("chat")[-1], ("chat", "main", "llm", True, True), "主模型載回之後才送、照常自癒")

    async def test_swap_failure_fails_the_requests_restores_main_and_pauses(self):
        backend = _SwapBackend()
        backend.fail_load = {"small"}
        svc = _swap_service(backend)
        with self.assertRaises(ModelSwapError):
            # 有上限：換不進來卻沒把錯交給呼叫端時，隊伍會一直重換，測試要紅、不能卡住
            await asyncio.wait_for(_ask(svc, "small"), timeout=5)
        await asyncio.wait_for(_settled(), timeout=5)
        self.assertEqual(backend.of("chat"), [], "換不進來就不送")
        self.assertIn("main", backend.loaded)
        self.assertEqual(backend.of("load")[-1][1], "main")
        self.inform.assert_called_once()
        self.assertEqual(self.inform.call_args.args[:2], ("lemonade-test", "swap:small"))

        before = len(backend.events)
        with self.assertRaises(ModelSwapError):
            await _ask(svc, "small")
        self.assertEqual(len(backend.events), before, "暫停期內不卸不載（每次載入都可能清空全部模型）")

        backend.fail_load = set()
        now = llm_service._swap_clock() + llm_service._SWAP.pause_seconds + 1
        with mock.patch.object(llm_service, "_swap_clock", lambda: now):
            self.assertEqual(await _ask(svc, "small"), "answer from small", "暫停期過了再換")

    async def test_main_not_coming_back_alerts_the_owner(self):
        backend = _SwapBackend()
        backend.fail_load = {"main"}
        self.assertEqual(await _ask(_swap_service(backend), "small"), "answer from small")
        await _settled()
        self.emit.assert_called_once()
        self.assertEqual(self.emit.call_args.args[:2], ("lemonade-test", "main"))

    async def test_cancelled_caller_is_not_sent_and_main_still_comes_back(self):
        backend = _SwapBackend()
        backend.hold = asyncio.Event()
        svc = _swap_service(backend)
        first = asyncio.create_task(_ask(svc, "small"))
        await backend.chat_started.wait()
        second = asyncio.create_task(_ask(svc, "small"))
        await asyncio.sleep(0)
        second.cancel()
        backend.hold.set()
        self.assertEqual(await first, "answer from small")
        with self.assertRaises(asyncio.CancelledError):
            await second
        await _settled()
        self.assertEqual(len(backend.of("chat")), 1)
        self.assertIn("main", backend.loaded)

    async def test_round_crash_does_not_leave_callers_waiting(self):
        backend = _SwapBackend()
        svc = _swap_service(backend)
        with mock.patch.object(LLMService, "_swap_round", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(ModelSwapError):
                await asyncio.wait_for(_ask(svc, "small"), timeout=2)

    async def test_main_not_loaded_is_left_alone(self):
        backend = _SwapBackend(loaded=("ocr",))
        self.assertEqual(await _ask(_swap_service(backend), "small"), "answer from small")
        await _settled()
        self.assertEqual([(e[0], e[1]) for e in backend.events if e[0] != "chat"],
                         [("load", "small"), ("unload", "small")])

    async def test_backend_that_cannot_load_sends_normally(self):
        backend = _SwapBackend(can_load=False)
        self.assertEqual(await _ask(_swap_service(backend), "small"), "answer from small")
        self.assertEqual(backend.of("unload"), [])
        self.assertEqual(backend.of("chat")[0][2], "llm")

    async def test_generate_reply_reports_model_swap(self):
        backend = _SwapBackend()
        backend.fail_load = {"small"}
        svc = LLMService()
        config = _swap_config()
        svc._load_runtime_config_cached = lambda: config  # type: ignore[method-assign]
        svc._client = backend
        result = await asyncio.wait_for(
            svc.generate_reply(prompt="審核這段", system="你是審核員", model="small", think=False), timeout=5)
        self.assertEqual(result.error_kind, "model_swap")
        self.assertEqual(backend.of("chat"), [])

    async def test_leftover_swap_model_is_cleared_before_main_is_loaded(self):
        """上一個行程換到一半被重啟、換入的模型還佔著一格：這個行程第一次送對話請求時（拿著閘門）先卸掉它。"""
        backend = _SwapBackend(loaded=("ocr", "small"))
        self.assertEqual(await _ask(_swap_service(backend), "main"), "answer from main")
        names = [(e[0], e[1]) for e in backend.events]
        self.assertEqual(names[0], ("unload", "small"))
        self.assertLess(names.index(("unload", "small")), names.index(("ensure", "main")))
        self.assertEqual(backend.of("unload")[0][2], "llm", "清殘留也要拿著閘門")
        before = len(backend.events)
        await _ask(_swap_service(backend), "main")
        self.assertEqual([e for e in backend.events[before:] if e[0] == "unload"], [], "一個行程只清一次")

    async def test_round_start_clears_leftovers_first(self):
        backend = _SwapBackend(loaded=("main", "small"))
        self.assertEqual(await _ask(_swap_service(backend), "small"), "answer from small")
        await _settled()
        self.assertEqual([(e[0], e[1]) for e in backend.events][:2], [("unload", "small"), ("unload", "main")])
        self.assertEqual(backend.loaded, {"main"})

    async def test_round_waits_while_the_backend_is_loading_something_else(self):
        """這個行程還在載入或重開模型（被取消的呼叫端、自癒）：等它做完才動格子。"""
        backend = _SwapBackend()
        answers = iter([True, True, False])
        backend.busy = lambda: next(answers, False)
        self.assertEqual(await _ask(_swap_service(backend), "small"), "answer from small")
        await _settled()
        self.assertEqual(next(answers, "done"), "done", "busy 被問到變 False 為止")

    async def test_round_gives_up_when_the_backend_stays_busy(self):
        backend = _SwapBackend()
        backend.busy = lambda: True
        clock = iter(range(0, 100000, 100))   # 每問一次時間就過 100 秒，很快等到上限
        with mock.patch.object(llm_service, "_swap_clock", lambda: next(clock)):
            with self.assertRaises(ModelSwapError):
                await asyncio.wait_for(_ask(_swap_service(backend), "small"), timeout=5)
            await asyncio.wait_for(_settled(), timeout=5)
        self.assertEqual(backend.events, [], "一直忙就不動任何一顆")
        self.assertNotIn("small", llm_service._SWAP_FAILED_AT, "忙不是換入出事，不暫停")

    async def test_load_that_times_out_is_still_unloaded_before_main_comes_back(self):
        """用戶端等不到載入的回應，後端其實載好了：收尾照樣卸掉它，不然載回主模型時就是三顆、擠掉讀字模型。"""
        backend = _SwapBackend()
        backend.load_then_timeout = {"small"}
        with self.assertRaises(ModelSwapError):
            await asyncio.wait_for(_ask(_swap_service(backend), "small"), timeout=5)
        await asyncio.wait_for(_settled(), timeout=5)
        self.assertEqual(backend.loaded, {"main", "ocr"})
        names = [(e[0], e[1]) for e in backend.events]
        self.assertLess(names.index(("unload", "small")), names.index(("load", "main")))

    async def test_owner_is_told_when_the_backend_wiped_the_ocr_model(self):
        backend = _SwapBackend()
        backend.fail_load = {"small"}
        original_load = backend.load

        def wipe_then_fail(**kw):
            if kw["model_name"] == "small":
                backend.loaded.clear()   # 啟動失敗時後端清空全部模型
            return original_load(**kw)

        backend.load = wipe_then_fail
        with self.assertRaises(ModelSwapError):
            await asyncio.wait_for(_ask(_swap_service(backend), "small"), timeout=5)
        await asyncio.wait_for(_settled(), timeout=5)
        self.assertIn("讀字模型 ocr 也不在了", self.inform.call_args.args[2])

    async def test_cancelled_caller_keeps_the_gate_until_loading_finishes(self):
        """確認載入做到一半呼叫端被取消：等載入做完才放閘門，不然換模型會在模型載到一半時動模型。"""
        import threading
        backend = _SwapBackend()
        backend.ensure_gate = threading.Event()
        task = asyncio.create_task(_ask(_swap_service(backend), "main"))
        for _ in range(100):
            if backend.of("ensure"):
                break
            await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.sleep(0.05)
        self.assertTrue(gate.stream_busy(), "載入還在跑，閘門不能先放")
        backend.ensure_gate.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        self.assertFalse(gate.stream_busy())
        self.assertIn(("ensured", "main"), backend.events)

    async def test_a_cancelled_swap_round_keeps_the_gate_until_the_load_finishes(self):
        """換入那一輪被取消（bot 停機）時載入還在執行緒裡：等它做完才放閘門，不然下一個拿閘門的會在模型載到一半時動模型。"""
        import threading
        backend = _SwapBackend()
        backend.load_gate, backend.load_gate_model = threading.Event(), "small"
        caller = asyncio.create_task(_ask(_swap_service(backend), "small"))
        for _ in range(200):
            if [e for e in backend.of("load") if e[1] == "small"]:
                break
            await asyncio.sleep(0.01)
        llm_service._SWAP_ROUNDS["small"].cancel()
        await asyncio.sleep(0.05)
        self.assertEqual(gate.current_owner(), "swap:small", "載入還在跑，閘門不能先放")
        backend.load_gate.set()
        with self.assertRaises((asyncio.CancelledError, llm_service.ModelSwapError)):
            await asyncio.wait_for(caller, timeout=5)
        for _ in range(100):
            if gate.current_owner() is None:
                break
            await asyncio.sleep(0.01)
        self.assertIsNone(gate.current_owner())

    async def test_a_replaced_swap_in_model_round_sends_back_without_swapping(self):
        """排進舊審核模型換入隊伍的請求：那顆在拿到閘門前被設定檔換掉了，這一輪不換、全部丟 ModelRetired（呼叫端改用主模型）。"""
        from sys_settings.llm_settings import Replaced
        backend = _SwapBackend()
        retired = Replaced("small", None, ("moderation_model",), 0.0)
        with mock.patch.object(llm_service, "replaced_model", lambda name, path=None: retired if name == "small" else None):
            with self.assertRaises(llm_service.ModelRetired) as caught:
                await asyncio.wait_for(_ask(_swap_service(backend), "small"), timeout=5)
        self.assertEqual("model_swap", caught.exception.kind)
        self.assertEqual([], backend.of("load"), "沒換：主模型沒卸、舊的沒載")
        self.assertEqual([], backend.of("unload"))
        self.assertEqual([], backend.of("chat"))

    async def test_tool_round_does_not_resend_after_a_swap_failure(self):
        backend = _SwapBackend()
        backend.fail_load = {"small"}
        svc = LLMService()
        config = _swap_config()
        svc._load_runtime_config_cached = lambda: config  # type: ignore[method-assign]
        svc._client = backend
        runner = mock.MagicMock()
        runner.tools = [{"type": "function", "function": {"name": "look", "parameters": {"type": "object"}}}]
        runner.instructions = ""
        result = await asyncio.wait_for(svc.generate_reply(prompt="審核", system="你是審核員", model="small",
                                                           think=False, tool_runner=runner), timeout=5)
        self.assertEqual(result.error_kind, "model_swap")
        self.assertEqual(len([e for e in backend.of("load") if e[1] == "small"]), 1, "換不進來就不再對同一顆送一次")


class SwapCapabilityContractTests(unittest.TestCase):
    """換模型照能力找 admin 的方法（`load`、`unload`、`is_loaded`、`alert_kind`）：真的 LemonadeAdmin 要有這幾個，
    假後端測得再多，名字對不上時線上就靜悄悄地不換。"""

    def test_lemonade_admin_offers_what_the_swap_looks_for(self):
        for name in ("load", "unload", "is_loaded", "busy"):
            self.assertTrue(callable(getattr(LemonadeAdmin, name, None)), name)
        self.assertTrue(LemonadeAdmin.alert_kind)

    def test_is_loaded_matches_names_with_or_without_the_user_prefix(self):
        admin = LemonadeAdmin("http://lemonade.test")
        self.addCleanup(admin.close)
        health = {"Qwen2.5-7B": {"backend_alive": True}, "dead": {"backend_alive": False}}
        with mock.patch.object(admin, "_loaded_backends", return_value=health):
            self.assertTrue(admin.is_loaded("user.Qwen2.5-7B"))
            self.assertTrue(admin.is_loaded("Qwen2.5-7B"))
            self.assertFalse(admin.is_loaded("dead"), "行程死了不算載著")
            self.assertFalse(admin.is_loaded("other"))
        with mock.patch.object(admin, "_loaded_backends", return_value=None):
            self.assertIsNone(admin.is_loaded("Qwen2.5-7B"), "health 查不到時說不知道")

    def test_busy_sees_loads_and_heals_on_this_host_only(self):
        import threading
        from llm.client import lemonade_admin as la
        admin = LemonadeAdmin("http://lemonade.test")
        self.addCleanup(admin.close)
        self.assertFalse(admin.busy())
        lock = threading.Lock()
        with mock.patch.dict(la._LOAD_LOCKS, {("http://lemonade.test", "m", "{}"): lock}):
            with lock:
                self.assertTrue(admin.busy())
            self.assertFalse(admin.busy())
        with mock.patch.object(la, "_HEALING", {("http://other.test", "m")}):
            self.assertFalse(admin.busy(), "別台後端在重開不算")
        with mock.patch.object(la, "_HEALING", {("http://lemonade.test", "m")}):
            self.assertTrue(admin.busy())


class _HeldBackend(_SwapBackend):
    """`_SwapBackend` 加上會話要的 inventory、pin、verify、busy；`load_seconds` 給了就讓載入在假時鐘上花那麼久再逾時。"""

    def __init__(self, loaded=("main", "ocr"), **kwargs):
        super().__init__(loaded, **kwargs)
        self.clock = None
        self.load_seconds = None
        self.busy_until = 0.0
        self.appear_after = None   # 載入逾時後，假時鐘到了這個時刻才在 health 出現

    def inventory(self, *, available=False):
        from llm.client.http_client import BackendInventory, LoadedModel
        self.events.append(("inventory", gate.current_owner()))
        now = self.clock.now() if self.clock else 0.0
        names = set(self.loaded)
        if self.appear_after is not None and now >= self.appear_after:
            names.add(self.late)
        return BackendInventory(loaded={n: LoadedModel(n, "llm", 1, False, True, True, {}, {"model_name": n}) for n in names})

    def load(self, *, model_name, recipe_options, timeout, save_options=True):
        self.events.append(("load", model_name, dict(recipe_options), save_options, gate.current_owner()))
        if self.load_seconds is not None:
            self.clock._now += min(timeout, self.load_seconds)
            self.late = model_name
            raise LlmTimeoutError("load timed out")
        if model_name in self.fail_load:
            raise LlmAPIError("HTTP 500", status=500)
        self.loaded.add(model_name)

    def pin(self, *, model, pinned=True, timeout=30.0):
        self.events.append(("pin", model, pinned, gate.current_owner()))

    def verify(self, *, model, kind):
        self.events.append(("verify", model, kind))

    def busy(self):
        return self.clock is not None and self.clock.now() < self.busy_until


def _held_config(**extra) -> LLMRuntimeConfig:
    return LLMRuntimeConfig(
        backend="lemonade", model="main", embed_model="emb", ocr_model="ocr", moderation_model="small",
        reasoning_effort="xhigh", reasoning_efforts={"main": ["medium"]},
        backends={"lemonade": BackendProfile(
            model_load_options={"main": {"ctx_size": 65536}, "small": {"ctx_size": 4096}},
            swap_in_models=["small"],
            ocr_load_options={"ocr": {"ctx_size": 8192, "llamacpp_device": "vulkan1", "merge_args": False}})},
        **extra)


class HeldBackendTests(_GateTestCase):
    """拿著閘門動後端的會話（`held_backend`，模型常駐與主控台換模型用）。"""

    def setUp(self) -> None:
        super().setUp()
        self.clock = FakeClock(1000.0)
        for name, value in (("_swap_clock", self.clock.now), ("_swap_sleep", self.clock.sleep)):
            patcher = mock.patch.object(llm_service, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.backend = _HeldBackend()
        self.backend.clock = self.clock
        self.svc = _swap_service(self.backend, _held_config())

    async def test_enters_with_the_gate_waits_for_loading_and_clears_swap_leftovers_first(self):
        self.backend.loaded.add("small")
        self.backend.busy_until = 1010.0
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            self.assertEqual("models:test", gate.current_owner())
            self.assertTrue(llm_service.model_swap_in_progress(), "排隊提示認得 models: 開頭")
            self.assertGreaterEqual(self.clock.now(), 1010.0, "等這個行程的載入做完才動")
            self.assertEqual([("unload", "small", "models:test")], self.backend.of("unload"), "先清換入殘留")
            self.assertEqual(session.deadline - session.forward_deadline, llm_service._RESIDENCY.restore_reserve_seconds)
        self.assertIsNone(gate.current_owner())
        with self.assertRaises(RuntimeError):
            await session.unload("main")

    async def test_a_backend_busy_until_the_deadline_is_gpu_busy(self):
        self.backend.busy_until = 10 ** 9
        with self.assertRaises(gate.GpuBusy):
            async with self.svc.held_backend("models:test", gate_seconds=5):
                self.fail("不該進來")

    async def test_a_backend_that_cannot_pin_is_unsupported(self):
        self.backend.pin = None
        with self.assertRaises(LlmAPIError) as caught:
            async with self.svc.held_backend("models:test", gate_seconds=5):
                pass
        self.assertEqual("unsupported", caught.exception.kind)

    async def test_load_does_not_save_or_pin_and_unload_404_is_fine(self):
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            sent = await session.load("gemma", options={"ctx_size": 1}, until=session.forward_deadline)
            self.assertEqual("loaded", sent.outcome)
            self.assertFalse(await session.unload("not-there"))
        load = [e for e in self.backend.of("load") if e[1] == "gemma"][0]
        self.assertEqual((load[2], load[3]), ({"ctx_size": 1}, False), "不存進後端、不帶釘選")

    async def test_a_load_that_times_out_waits_for_it_to_appear_until_the_deadline(self):
        self.backend.load_seconds = 180
        self.backend.appear_after = 1000 + 180 + 30
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            sent = await session.load("gemma", options=None, until=session.forward_deadline)
        self.assertEqual("appeared_late", sent.outcome)
        self.backend.appear_after = None
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            sent = await session.load("gemma", options=None, until=session.forward_deadline)
            self.assertEqual("timeout", sent.outcome)
            self.assertLessEqual(self.clock.now(), session.forward_deadline + 0.001)

    async def test_worst_case_holds_the_gate_no_longer_than_the_total_limit(self):
        """載入逾時、等到前進的期限、收拾的載入也逾時等到最後：拿著閘門不超過總時限。"""
        self.backend.load_seconds = 10 ** 6
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            started = session.started
            await session.load("new", options=None, until=session.forward_deadline)
            await session.load("old", options=None, until=session.deadline)
            await session.load("other", options=None, until=session.deadline)
            await session.unload("new")
        self.assertLessEqual(self.clock.now() - started, llm_service._RESIDENCY.gate_hold_max_seconds + 0.001)

    async def test_reply_is_not_sent_to_a_model_that_is_not_loaded(self):
        sent = []

        async def probe_chat(target, **kwargs):
            sent.append((target, kwargs))
            return {"choices": [{"message": {"content": "ok"}}]}
        self.svc._probe_chat = probe_chat
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            with self.assertRaises(LlmAPIError) as caught:
                await session.reply("gone", messages=[{"role": "user", "content": "x"}], think=None,
                                    reasoning_effort=None, max_tokens=8, timeout=30)
            self.assertEqual("not_loaded", caught.exception.kind)
            tools = [{"type": "function", "function": {"name": "weather"}}]
            await session.reply("main", messages=[{"role": "user", "content": "x"}], think=None, reasoning_effort="low",
                                max_tokens=8, timeout=30, tools=tools)
        self.assertEqual(["main"], [target for target, _ in sent])
        self.assertEqual(tools, sent[0][1]["tools"])
        self.assertFalse(sent[0][1]["self_heal"], "不自癒")

    async def test_load_options_prefer_the_ocr_ones_then_the_normal_ones(self):
        async with self.svc.held_backend("models:test", gate_seconds=5) as session:
            self.assertEqual("vulkan1", session.options_for("ocr")["llamacpp_device"])
            self.assertEqual({"ctx_size": 65536}, session.options_for("main"))
            self.assertEqual({"ctx_size": 4096}, session.options_for("user.small"))
            self.assertIsNone(session.options_for("gemma"), "都沒有：照後端存著的")

    def test_options_match_like_the_backend(self):
        # 後端存的那份多了它自己加的旗標：要的每一對旗標都在就算一樣，裝置名不分大小寫
        loaded = {"ctx_size": 65536, "llamacpp_args": "--n-cpu-moe 6 -ts 55,45 --spec-type draft-mtp --parallel 1",
                  "llamacpp_device": "Vulkan0,Vulkan1"}
        self.assertTrue(llm_service.options_match(loaded, {"ctx_size": 65536, "llamacpp_args": "--n-cpu-moe 6 -ts 55,45"}))
        self.assertFalse(llm_service.options_match(loaded, {"ctx_size": 65536, "llamacpp_args": "--n-cpu-moe 3"}))
        self.assertFalse(llm_service.options_match(loaded, {"ctx_size": 4096}))
        self.assertTrue(llm_service.options_match(loaded, {"llamacpp_device": "vulkan0,vulkan1"}))
        self.assertTrue(llm_service.options_match(loaded, None), "不帶參數＝照後端存著的")
        self.assertNotEqual(llm_service.options_fingerprint({"ctx_size": 1}), llm_service.options_fingerprint({"ctx_size": 2}))
        self.assertEqual(llm_service.options_fingerprint(None, {"ctx_size": 3}), llm_service.options_fingerprint({"ctx_size": 3}))

    async def test_a_cancelled_config_write_finishes_before_the_gate_is_released(self):
        import threading
        started, release = threading.Event(), threading.Event()

        def slow_write(**kwargs):
            started.set()
            release.wait(5)
            return "written"

        async def hold():
            async with self.svc.held_backend("models:test", gate_seconds=5) as session:
                with mock.patch.object(llm_service, "update_llm_runtime_config", slow_write):
                    await session.write_config([], expect=None)

        task = asyncio.create_task(hold())
        await asyncio.wait_for(asyncio.to_thread(started.wait, 5), timeout=10)
        self.assertTrue(started.is_set(), "寫入的執行緒沒有開始")
        task.cancel()
        await asyncio.sleep(0.05)
        self.assertEqual("models:test", gate.current_owner(), "寫到一半不放閘門")
        release.set()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
        self.assertIsNone(gate.current_owner())


class SwapConfigTests(unittest.TestCase):
    def test_main_and_ocr_models_cannot_be_swapped_in(self):
        for name in ("main", "ocr"):
            with self.subTest(name=name), self.assertRaises(ValidationError):
                _swap_config(swap=(name,))
        self.assertEqual(_swap_config().backends["lemonade"].swap_in_models, ["small"])


if __name__ == "__main__":
    unittest.main()
