"""點名服務（`services.community.rollcall_service`）與指令層（`commands.rollcall_commands`）的分工。

守的底線：
  - 點名訊息 @ 被點名的人、附「我是活人」按鈕（Cog 漏交按鈕類別就沒有）；本人按才解除，別人按只收到提示
  - 服務層不 import 指令層，函式內的延遲 import 也擋：互相 import 一移到檔案頂端就起不來
  - 一次只跑一場抽選：排程與手動撞在一起時第二場略過，不會把兩倍的人叫起來
  - 排程迴圈被取消時以「被取消」結束：吞掉的話每次停機都記一筆 WARNING

同檔另有每天 14:00 自動抽選的判斷一組。執行期狀態檔（rollcall.json）換成假物件，不讀不寫。
"""

import ast
import asyncio
import os
import sys
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from services.community import rollcall_service  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402


def _make_service(view_factory):
    with mock.patch.object(rollcall_service, "RollCallRuntime"):
        return rollcall_service.RollCallService(mock.MagicMock(), response_view_factory=view_factory)


class RollCallMessageTests(unittest.TestCase):
    """點名訊息的按鈕由指令層交進來的函式產生，帶入服務與被點名者 id：按下後才對得回同一個服務、同一個人。"""

    def test_message_mentions_member_and_attaches_button_from_factory(self):
        view_factory = mock.MagicMock(name="view_factory")
        service = _make_service(view_factory)
        channel = SimpleNamespace(send=mock.AsyncMock(return_value="sent-message"))
        member = SimpleNamespace(id=123, mention="<@123>")
        deadline = datetime(2026, 10, 6, 12, 0, tzinfo=APP_TZ)

        result = asyncio.run(service._send_rollcall_message(channel, member, deadline))

        self.assertEqual(result, "sent-message")
        view_factory.assert_called_once_with(service, 123)
        channel.send.assert_awaited_once()
        kwargs = channel.send.await_args.kwargs
        self.assertEqual(kwargs["content"], "<@123>")
        self.assertIs(kwargs["view"], view_factory.return_value)
        self.assertIn("2026-10-06 12:00", kwargs["embed"].description)


class LayeringTests(unittest.TestCase):
    """按鈕屬於介面層：服務層不 import 指令層，按鈕類別由 Cog 交進服務。"""

    def test_service_does_not_import_command_layer(self):
        source = Path(rollcall_service.__file__).read_text(encoding="utf-8")
        imported = []
        for node in ast.walk(ast.parse(source)):   # 走遍整棵樹：函式裡的延遲 import 也算
            if isinstance(node, ast.Import):
                imported += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertEqual([m for m in imported if m.split(".")[0] == "commands"], [])

    def test_cog_hands_the_button_class_to_the_service(self):
        from commands import rollcall_commands
        bot = mock.MagicMock()
        with mock.patch.object(rollcall_commands, "RollCallService") as service_cls:
            rollcall_commands.RollCallCommands(bot)
        service_cls.assert_called_once_with(
            bot, response_view_factory=rollcall_commands.RollCallResponseView
        )


class CogAndServiceTogetherTests(unittest.TestCase):
    """真的 Cog、真的按鈕，只把執行期狀態換成假物件：兩層之間的接縫不能只靠各自的單元測試。"""

    def test_button_on_rollcall_message_reaches_the_service_only_for_the_member(self):
        from commands import rollcall_commands

        async def scenario():
            with mock.patch.object(rollcall_service, "RollCallRuntime"):
                cog = rollcall_commands.RollCallCommands(mock.MagicMock())
            service = cog.service
            channel = SimpleNamespace(send=mock.AsyncMock(return_value=SimpleNamespace(id=999)))
            member = SimpleNamespace(id=123, mention="<@123>")
            await service._send_rollcall_message(channel, member, datetime(2026, 10, 6, 12, 0, tzinfo=APP_TZ))

            view = channel.send.await_args.kwargs["view"]
            buttons = [c for c in view.children if getattr(c, "custom_id", None) == "rollcall_response"]
            self.assertEqual(len(buttons), 1, "點名訊息上要有「我是活人」按鈕")
            button = buttons[0]

            service.runtime.pending = {"123": {"message_id": 999}}
            service.runtime.is_pending.return_value = True
            service.handle_response = mock.AsyncMock()

            def interaction_from(user_id):
                return SimpleNamespace(
                    user=SimpleNamespace(id=user_id),
                    message=SimpleNamespace(id=999),
                    response=SimpleNamespace(send_message=mock.AsyncMock()),
                    client=mock.MagicMock(),
                )

            stranger = interaction_from(456)
            await button.callback(stranger)
            service.handle_response.assert_not_awaited()
            stranger.response.send_message.assert_awaited_once()
            self.assertTrue(stranger.response.send_message.await_args.kwargs.get("ephemeral"))

            owner = interaction_from(123)
            await button.callback(owner)
            service.handle_response.assert_awaited_once_with(123, owner)

        asyncio.run(scenario())


class LoopCancelTests(unittest.IsolatedAsyncioTestCase):
    """兩個排程迴圈被取消（停機、cog 卸載）要以「被取消」結束：吞掉的話 supervise 當成迴圈自己結束、記 WARNING。"""

    async def test_both_loops_end_as_cancelled(self):
        service = _make_service(mock.MagicMock())
        service.bot.wait_until_ready = mock.AsyncMock()
        service.runtime.enabled = False
        for loop in (service._weekly_pick_loop, service._expire_check_loop):
            with self.subTest(loop=loop.__name__):
                loop_task = asyncio.create_task(loop())
                for _ in range(3):
                    await asyncio.sleep(0)   # 讓它跑到等下一次的 sleep

                loop_task.cancel()

                with self.assertRaises(asyncio.CancelledError):
                    await loop_task

    async def test_expire_loop_cancelled_during_the_startup_scan_ends_as_cancelled(self):
        service = _make_service(mock.MagicMock())
        service.runtime.enabled = True
        scanning = asyncio.Event()

        async def check_expired():
            scanning.set()
            await asyncio.sleep(3600)

        service.bot.wait_until_ready = mock.AsyncMock()
        service.check_expired = check_expired
        loop_task = asyncio.create_task(service._expire_check_loop())
        await scanning.wait()

        loop_task.cancel()

        with self.assertRaises(asyncio.CancelledError):
            await loop_task



class PickLockTests(unittest.IsolatedAsyncioTestCase):
    async def test_overlapping_picks_run_only_one_batch(self):
        """第一場還在跑時再叫一次：第二場回空並記一行，等第一場做完 picking 才解除。"""
        service = _make_service(mock.MagicMock())
        started, release = asyncio.Event(), asyncio.Event()

        async def slow_roll_call(count, *, manual):
            started.set()
            await release.wait()
            return ["picked"]
        service._roll_call = slow_roll_call
        first = asyncio.create_task(service.do_roll_call(manual=False))
        await started.wait()
        self.assertTrue(service.picking)
        with self.assertLogs("services.community.rollcall_service", "INFO") as logs:
            self.assertEqual(await service.do_roll_call(manual=True), [])
        self.assertIn("略過這次手動點名", logs.output[0])
        release.set()
        self.assertEqual(await first, ["picked"])
        self.assertFalse(service.picking)


class PickTickTests(unittest.IsolatedAsyncioTestCase):
    """每日 14:00 的自動抽選判斷（_pick_tick）：時刻沒到不動、到了才看間隔與手動點名、錯過時段等明天。"""

    def setUp(self):
        self.service = _make_service(mock.MagicMock())
        self.service.do_roll_call = mock.AsyncMock()
        runtime = self.service.runtime
        runtime.enabled = True
        runtime.last_manual_rollcall_date = None
        runtime.last_rollcall_date = None
        runtime.save = mock.MagicMock()

    @staticmethod
    def at(hour, minute=0, second=0, day=14):
        return datetime(2026, 10, day, hour, minute, second, tzinfo=APP_TZ)

    async def test_before_two_pm_only_schedules_today(self):
        self.assertEqual(self.at(14), await self.service._pick_tick(self.at(13)))
        self.service.do_roll_call.assert_not_awaited()

    async def test_at_two_pm_picks_once_and_schedules_tomorrow(self):
        self.assertEqual(self.at(14, day=15), await self.service._pick_tick(self.at(14, 0, 1)))
        self.service.do_roll_call.assert_awaited_once()
        self.assertEqual("2026-10-14", self.service.runtime.last_rollcall_date)
        self.service.runtime.save.assert_called_once()

    async def test_missed_window_waits_for_tomorrow(self):
        self.assertEqual(self.at(14, day=15), await self.service._pick_tick(self.at(15, 30)))
        self.service.do_roll_call.assert_not_awaited()

    async def test_manual_today_or_recent_auto_skips(self):
        self.service.runtime.last_manual_rollcall_date = "2026-10-14"
        await self.service._pick_tick(self.at(14, 0, 1))
        self.service.runtime.last_manual_rollcall_date = None
        self.service.runtime.last_rollcall_date = "2026-10-10"   # 4 天前，還不到間隔天數
        await self.service._pick_tick(self.at(14, 0, 1))
        self.service.do_roll_call.assert_not_awaited()

    async def test_disabled_never_picks(self):
        self.service.runtime.enabled = False
        await self.service._pick_tick(self.at(14, 0, 1))
        self.service.do_roll_call.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
