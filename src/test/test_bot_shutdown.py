"""啟動與停機收尾（discord_bot._run_bot、MyBot.close）。

守的底線：
  1. 順序：先把 raw 備份寫進資料庫 → 停掉爬蟲通知、Hermes 的工具端點、Telegram 轉發 → discord.py 的關閉（卸載 cog、斷語音、關 Discord 連線）
     → 停掉還在跑的工作 → 同時關共用的 StateDB 與市集資料庫（要在用它們的工作都停了之後；不關的話行程退不出去）
     → 再補寫一次 raw。
  2. Docker 只給 10 秒：每一步（包括 discord.py 的關閉）卡住、失敗都不擋後面，兩個資料庫一定會關；
     各步的時限加起來還留得下 asyncio.run 收尾的時間。第一次寫 raw 就逾時的話不再寫第二次（那批還在執行緒裡寫）。
  3. 只收尾一次：discord.py 之後再呼叫 close 時直接交給它，不重做一遍。
  4. 啟動檢查期間只准探測，失敗或中斷不能登入 Discord，已開的工具端點也要收掉。

不連 Discord：discord.py 的關閉與各個停止函式都換成假的，記錄被呼叫的順序；時限調成幾十毫秒。
"""
import asyncio
import contextlib
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from discord.ext import commands  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
import discord_bot  # noqa: E402
from music import player as music_player  # noqa: E402
from utils.media_probe import ToolResult  # noqa: E402

FULL_ORDER = ["raw", "notify", "hermes_tools", "relay", "discord", "tasks", "statedb", "marketdb", "raw"]


async def hang():
    await asyncio.Event().wait()


class BudgetTests(unittest.TestCase):
    def test_real_time_limits_leave_room_inside_dockers_ten_seconds(self):
        self.assertLessEqual(discord_bot._SHUTDOWN_BUDGET + discord_bot._SHUTDOWN_TIMEOUTS["statedb"], 9,
                             "至少留 1 秒給 asyncio.run 收尾（等執行緒、關 event loop）")
        self.assertLess(music_player.CLOSE_LOOP_TIMEOUT + music_player.CLOSE_DISCONNECT_TIMEOUT,
                        discord_bot._SHUTDOWN_TIMEOUTS["discord"],
                        "音樂收尾在 discord.py 的關閉裡面，要放得進那一步的時限")


class BotCloseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.order: list[str] = []
        patchers = [
            mock.patch.dict(discord_bot._SHUTDOWN_TIMEOUTS,
                            {"raw": 0.05, "intake": 0.05, "discord": 0.05, "tasks": 0.05, "statedb": 0.05}),
            mock.patch.object(discord_bot, "_SHUTDOWN_BUDGET", 0.5),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _stopper(self, name, *, hang_forever=False, fail=False):
        async def stop():
            self.order.append(name)
            if hang_forever:
                await hang()
            if fail:
                raise RuntimeError("連不上")
        return SimpleNamespace(stop=stop)

    @contextlib.contextmanager
    def _patched(self, flush, *, discord_close=None):
        async def default_discord_close(_bot):
            self.order.append("discord")

        async def cancel_other_tasks(timeout):
            self.order.append("tasks")
            return 3

        async def close_shared_state_db():
            self.order.append("statedb")

        async def close_shared_market_db():
            self.order.append("marketdb")

        with mock.patch.object(commands.Bot, "close", new=discord_close or default_discord_close), \
             mock.patch.object(discord_bot, "cancel_other_tasks", new=cancel_other_tasks), \
             mock.patch("llm.storage.raw_message_store.flush_raw_buffer", new=flush), \
             mock.patch("services.state_db.close_shared_state_db", new=close_shared_state_db), \
             mock.patch("services.market_db.close_shared_market_db", new=close_shared_market_db):
            yield

    async def _flush(self):
        self.order.append("raw")

    async def test_steps_run_in_order(self):
        bot = discord_bot.MyBot()
        bot._notify_server = self._stopper("notify")
        bot._hermes_tools = self._stopper("hermes_tools")
        bot.telegram_relay_worker = self._stopper("relay")

        with self._patched(self._flush):
            await asyncio.wait_for(bot.close(), timeout=5)

        self.assertEqual(self.order, FULL_ORDER, "Hermes 的工具端點在 discord.py 關之前停")

    async def test_stuck_or_failing_steps_do_not_block_closing_the_state_db(self):
        async def flush_stuck():
            self.order.append("raw")
            await hang()

        async def discord_close_stuck(_bot):
            self.order.append("discord")
            await hang()

        bot = discord_bot.MyBot()
        bot._notify_server = self._stopper("notify", hang_forever=True)
        bot.telegram_relay_worker = self._stopper("relay", fail=True)

        with self._patched(flush_stuck, discord_close=discord_close_stuck), \
                self.assertLogs("discord_bot", level="WARNING") as logs:
            await asyncio.wait_for(bot.close(), timeout=5)

        self.assertEqual(self.order, ["raw", "notify", "relay", "discord", "tasks", "statedb", "marketdb"],
                         "第一次寫 raw 就逾時：那批還在執行緒裡寫，不再排第二次")
        warnings = "\n".join(logs.output)
        for step in ("raw 訊息備份寫入", "停止 Notify Server", "連不上", "discord.py 的關閉"):
            self.assertIn(step, warnings)

    async def test_discord_close_raising_still_closes_the_state_db(self):
        async def discord_close_raises(_bot):
            self.order.append("discord")
            raise RuntimeError("關 Discord 連線失敗")

        bot = discord_bot.MyBot()

        with self._patched(self._flush, discord_close=discord_close_raises), \
                self.assertLogs("discord_bot", level="WARNING"):
            await asyncio.wait_for(bot.close(), timeout=5)

        self.assertEqual(self.order, ["raw", "discord", "tasks", "statedb", "marketdb", "raw"])

    async def test_without_notify_server_or_relay_the_rest_still_runs(self):
        bot = discord_bot.MyBot()   # 還沒連上 Discord 就停機：on_ready 沒跑，兩個入口都沒開

        with self._patched(self._flush):
            await asyncio.wait_for(bot.close(), timeout=5)

        self.assertEqual(self.order, ["raw", "discord", "tasks", "statedb", "marketdb", "raw"])

    async def test_second_close_goes_straight_to_discord(self):
        bot = discord_bot.MyBot()

        with self._patched(self._flush):
            await bot.close()
            self.order.clear()
            await bot.close()

        self.assertEqual(self.order, ["discord"])


class LateStartTests(unittest.IsolatedAsyncioTestCase):
    async def test_entry_points_are_not_started_once_shutdown_began(self):
        """啟動沒幾秒就停機：on_ready 還在跑，收尾已經跳過停 notify server 與轉發那一步，這時才開就沒人停。"""
        bot = discord_bot.MyBot()
        bot._shutdown_started = True

        with mock.patch("services.notify_server.NotifyServer") as notify_server, \
             mock.patch("services.hermes_tools.HermesTools") as hermes_tools, \
             mock.patch.object(discord_bot, "TelegramMessageRepository") as repository, \
             mock.patch.object(discord_bot, "MessageRelayWorker") as relay_worker:
            await discord_bot.auto_start_notify_server(bot)
            await discord_bot.auto_start_hermes_tools(bot)
            await discord_bot.auto_start_telegram_relay(bot)

        notify_server.assert_not_called()
        hermes_tools.assert_not_called()
        repository.assert_not_called()
        relay_worker.assert_not_called()
        self.assertIsNone(getattr(bot, "_notify_server", None))
        self.assertIsNone(getattr(bot, "_hermes_tools", None))
        self.assertIsNone(bot.telegram_relay_worker)


class HermesToolsStartTests(unittest.IsolatedAsyncioTestCase):
    """Hermes 的 bot 工具端點：給聊天搜尋、讀圖與做檔的宣告；沒設金鑰不開、不記在 bot 上；重新連線不再開一份。"""

    async def test_started_with_the_bot_tools_and_skipped_without_a_key(self):
        from llm.retrievers.chat_search import CHAT_SEARCH_TOOL
        from llm.retrievers.images.tools import HERMES_READ_TOOL
        from services.claude_documents import DOCUMENT_TOOL

        for has_key in (True, False):
            with self.subTest(has_key=has_key):
                bot = discord_bot.MyBot()
                endpoint = mock.Mock()
                endpoint.start = mock.AsyncMock(return_value=has_key)
                endpoint.settings.tools_port = 5100
                with mock.patch("services.hermes_tools.HermesTools", return_value=endpoint) as made:
                    await discord_bot.auto_start_hermes_tools(bot)
                    await discord_bot.auto_start_hermes_tools(bot)
                self.assertEqual([CHAT_SEARCH_TOOL, HERMES_READ_TOOL, DOCUMENT_TOOL], made.call_args.args[0])
                self.assertEqual(has_key, getattr(bot, "_hermes_tools", None) is endpoint)
                self.assertEqual(1 if has_key else 2, made.call_count, "開了就不再開第二份")


class StartupGateTests(unittest.IsolatedAsyncioTestCase):
    """用假的子行程與 Discord 登入，核對探測、檢查及開放工作的先後。"""

    def setUp(self):
        self.client = mock.MagicMock(_shutdown_started=False, _hermes_tools=None, start=mock.AsyncMock())
        self.tools = mock.Mock(start=mock.AsyncMock(return_value=True), stop=mock.AsyncMock())
        self.tools.settings.tools_port = 5100
        self.factory = self.enterContext(mock.patch("services.hermes_tools.HermesTools", return_value=self.tools))
        self.gate = self.enterContext(mock.patch.object(discord_bot, "run_process"))

    async def test_probe_before_gate_and_no_work_until_ready(self):
        async def check(cmd, *, timeout, env, capture_output):
            self.assertFalse(capture_output, "啟動檢查的結果要直接留在容器輸出")
            self.tools.start.assert_awaited_once()
            self.tools.enable_calls.assert_not_called()
            self.client.start.assert_not_awaited()
            self.assertEqual(cmd, [sys.executable, "-m", "test.gate"])
            self.assertGreater(timeout, 0)
            self.assertEqual(env["APP_STARTUP_GATE"], "1")
            self.assertNotIn("APP_STARTUP_GATE", os.environ)
            return ToolResult(0, b"", b"")

        async def login(token):
            self.gate.assert_awaited_once()
            self.tools.enable_calls.assert_not_called()
            await discord_bot.auto_start_hermes_tools(self.client)

        self.gate.side_effect = check
        self.client.start.side_effect = login
        with mock.patch.dict(os.environ):
            os.environ.pop("APP_STARTUP_GATE", None)
            await discord_bot._run_bot(self.client, "test", startup_gate=True)
        self.factory.assert_called_once()
        self.tools.enable_calls.assert_called_once()
        self.client.start.assert_awaited_once_with("test")

    async def test_gate_failure_or_cancellation_releases_the_listener_without_login(self):
        for outcome in (ToolResult(1, b"", b""), ToolResult(None, b"", b"", timed_out=True),
                        OSError("無法執行檢查"), asyncio.CancelledError()):
            with self.subTest(outcome=outcome):
                self.client._hermes_tools = None
                self.tools.reset_mock()
                self.gate.side_effect = [outcome]
                if isinstance(outcome, asyncio.CancelledError):
                    with self.assertRaises(asyncio.CancelledError):
                        await discord_bot._run_bot(self.client, "test", startup_gate=True)
                else:
                    with self.assertRaises(SystemExit) as failed:
                        await discord_bot._run_bot(self.client, "test", startup_gate=True)
                    self.assertEqual(failed.exception.code, 1)
                self.client.start.assert_not_awaited()
                self.tools.enable_calls.assert_not_called()
                self.tools.stop.assert_awaited_once()

    async def test_without_tools_key_the_gate_still_runs(self):
        self.tools.start.return_value = False
        self.gate.return_value = ToolResult(0, b"", b"")
        await discord_bot._run_bot(self.client, "test", startup_gate=True)
        self.gate.assert_awaited_once()
        self.client.start.assert_awaited_once_with("test")
        self.tools.enable_calls.assert_not_called()
        self.assertIsNone(self.client._hermes_tools)


if __name__ == "__main__":
    unittest.main()
