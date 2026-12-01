"""面板置底共用元件（utils/panel_bump.py）與它刪舊訊息用的 `utils.discord_content` 機制（`delete_message`、
`sweep_bot_messages`、`Swept`／`merge_swept`）。

守的底線：
- 有紀錄：只刪紀錄那一則（一次 API），發新面板後把頻道＋訊息 id 寫回 runtime 檔
- 寫 runtime 檔時不動檔案裡的其他欄位（週期提醒的 role_id 跟面板位置放同一個檔）
- 沒有完整紀錄：翻最近訊息，只刪「bot 自己發、custom_id 精確屬於這個面板」的殘留面板；
  沒有成員快取（只走 HTTP 的一次性腳本）時不清、照樣發，殘留算沒辦法確認（不能當成本來就不在，也不算刪不掉）；
  殘留面板刪不掉要講出來（`old_left`、`remove` 的 `left`），翻到之後、刪之前已經被刪掉的（找不到）不算刪不掉
- 連發合併：一口氣來很多次置底請求，最多只會一次在跑、一次排隊
- 拿掉面板（解除綁定）：有紀錄刪紀錄那一則（紀錄的頻道可以跟傳進來的不同）、清掉紀錄、其他欄位不動；不論有沒有紀錄，
  傳進來的每個頻道都再翻一次清殘留（舊程式可能漏刪），紀錄那一則照 id 刪不掉時翻殘留不再刪一次；回刪掉幾則、刪不掉、
  沒辦法確認（全否＝本來就不在）；紀錄那一則刪不掉時紀錄留著（下次置底再刪），只有殘留刪不掉或讀不到時紀錄清掉；
  頻道都已經不在只清紀錄、回頻道不在；紀錄的頻道 `recorded_channel_id` 讀得到
- 另外翻一個頻道清殘留（`sweep`，綁定時用）：現在的面板（紀錄那一則）不動、紀錄不動
- 翻殘留時頻道回找不到：算頻道已經不在、沒有殘留；其他讀不到的錯誤（缺權限、Discord 回錯、連線斷）：回在 `unread`
  （缺權限分得出來），不算刪不掉，不往外丟，置底照樣發新的；幾次合起來時缺權限優先、其次讀不到、最後認不出
- 幾次清理合起來（`merge_swept`）：刪掉的加總、有一次刪不掉就算刪不掉、每次都是頻道不在才算頻道不在
- 置底時舊面板刪不掉：`bump_report` 講出來（`old_left`），`bump` 的回傳照舊是 (新面板, 有沒有刪到舊的)
- 照 id 刪一則（`delete_message`）：刪掉了、本來就不在（找不到、頻道或 id 沒有）、刪不掉（Discord 回錯、連線斷、逾時；
  記警告在呼叫端給的 logger）三種分得出來，都不往外丟

執行：
    cd src && python -m unittest test.test_panel_bump -v
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import unittest
from unittest.mock import DEFAULT, AsyncMock, MagicMock

import aiohttp

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import discord

from utils.discord_content import (READ_FAILED, READ_FORBIDDEN, UNRECOGNIZED, Swept, delete_message, merge_read_failures,
                                   merge_swept, read_failure)
from utils.panel_bump import PanelBumper, load_runtime, update_runtime

BOT_ID = 1
PANEL_IDS = ("panel:a", "panel:b")


def _history_message(message_id, *, author_id=BOT_ID, custom_ids=()):
    message = MagicMock()
    message.id = message_id
    message.author.id = author_id
    row = MagicMock()
    row.children = [MagicMock(custom_id=cid) for cid in custom_ids]
    message.components = [row] if custom_ids else []
    message.delete = AsyncMock()
    return message


def _channel(channel_id=500, history=()):
    channel = MagicMock(spec=discord.TextChannel)
    channel.id = channel_id
    channel.guild.me.id = BOT_ID
    channel.send = AsyncMock(side_effect=lambda **_: MagicMock(id=900 + channel.send.await_count))
    old_message = MagicMock()
    old_message.delete = AsyncMock()
    channel.get_partial_message.return_value = old_message
    # 照 id 刪的是翻到的那一則：id 對得上翻到的訊息就回它（刪的結果看它的 delete），其他回 old_message
    by_id = {message.id: message for message in history}
    channel.get_partial_message.side_effect = lambda mid: by_id.get(mid, DEFAULT)

    async def _history(limit):
        for message in list(history)[:limit]:
            yield message
    channel.history = MagicMock(side_effect=_history)
    return channel


def _unreadable(channel, error):
    """讓 `channel` 翻最近的訊息時丟 `error`（照 Discord 的樣子：開始翻才送請求、才出錯）。"""
    async def _history(limit):
        raise error
        yield  # noqa: 讓它是 async generator
    channel.history = MagicMock(side_effect=_history)
    return channel


class BumperTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "runtime.json")

    def tearDown(self):
        self.tmp.cleanup()

    def bumper(self, **kwargs):
        async def send(channel):
            return await channel.send(content="panel")
        return PanelBumper(self.path, send, custom_ids=PANEL_IDS, **kwargs)


class BumpWithRecordTests(BumperTestBase):
    async def test_deletes_recorded_panel_and_saves_new_location(self):
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        channel = _channel()

        message, deleted_old = await self.bumper().bump(channel)

        self.assertTrue(deleted_old)
        channel.get_partial_message.assert_called_once_with(111)
        channel.history.assert_not_called()  # 有紀錄就不翻訊息
        self.assertEqual(load_runtime(self.path), {"panel_channel_id": 500, "panel_message_id": message.id})

    async def test_old_panel_in_another_channel(self):
        update_runtime(self.path, panel_channel_id=400, panel_message_id=111)
        old_channel = _channel(400)
        channel = _channel(500)
        channel.guild.get_channel.return_value = old_channel

        _, deleted_old = await self.bumper().bump(channel)

        self.assertTrue(deleted_old)
        channel.guild.get_channel.assert_called_once_with(400)
        old_channel.get_partial_message.assert_called_once_with(111)

    async def test_already_deleted_panel_is_fine(self):
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        channel = _channel()
        channel.get_partial_message.return_value.delete.side_effect = discord.NotFound(MagicMock(status=404), "gone")

        message, deleted_old = await self.bumper().bump(channel)

        self.assertFalse(deleted_old)
        self.assertEqual(load_runtime(self.path)["panel_message_id"], message.id)

    async def test_keeps_other_fields_and_key_prefix(self):
        update_runtime(self.path, role_id=42, intro_panel_channel_id=500, intro_panel_message_id=111)
        await self.bumper(key_prefix="intro_panel_").bump(_channel())
        data = load_runtime(self.path)
        self.assertEqual(data["role_id"], 42)
        self.assertNotIn("panel_message_id", data)
        self.assertNotEqual(data["intro_panel_message_id"], 111)


class BumpWithoutRecordTests(BumperTestBase):
    async def test_scans_and_deletes_only_this_panel(self):
        stray = _history_message(10, custom_ids=("panel:a",))
        other_button = _history_message(11, custom_ids=("panel:control",))  # 同功能的其他按鈕
        human = _history_message(12, author_id=99, custom_ids=("panel:a",))  # 不是 bot 發的
        plain = _history_message(13)
        channel = _channel(history=[stray, other_button, human, plain])

        _, deleted_old = await self.bumper().bump(channel)

        self.assertTrue(deleted_old)
        stray.delete.assert_awaited_once()
        other_button.delete.assert_not_awaited()
        human.delete.assert_not_awaited()
        plain.delete.assert_not_awaited()
        channel.history.assert_called_once_with(limit=50)

    async def test_message_id_only_record_scans(self):
        # 舊版自介只記了訊息 id、沒記頻道 id：當成沒有完整紀錄
        update_runtime(self.path, intro_panel_message_id=111)
        stray = _history_message(111, custom_ids=("panel:b",))
        channel = _channel(history=[stray])

        await self.bumper(key_prefix="intro_panel_").bump(channel)

        stray.delete.assert_awaited_once()
        self.assertEqual(load_runtime(self.path)["intro_panel_channel_id"], 500)

    async def test_a_stray_that_cannot_be_deleted_is_reported(self):
        stuck = _history_message(10, custom_ids=("panel:a",))
        stuck.delete.side_effect = discord.Forbidden(MagicMock(status=403), "no")
        cleared = _history_message(11, custom_ids=("panel:b",))

        with self.assertLogs("utils.panel_bump", "WARNING"):
            bumped = await self.bumper().bump_report(_channel(history=[stuck, cleared]))
        self.assertEqual((True, True), (bumped.deleted_old, bumped.old_left), "刪到一則、另一則還在要人去刪")
        cleared.delete.assert_awaited_once()

        update_runtime(self.path, panel_channel_id=None, panel_message_id=None)   # 又回到沒有紀錄
        with self.assertLogs("utils.panel_bump", "WARNING"):
            self.assertEqual(Swept(0, True), await self.bumper().remove(_channel(history=[stuck])), "解除綁定時也要講")

    async def test_a_stray_deleted_by_someone_else_meanwhile_is_not_stuck(self):
        gone = _history_message(10, custom_ids=("panel:a",))
        gone.delete.side_effect = discord.NotFound(MagicMock(status=404), "gone")

        bumped = await self.bumper().bump_report(_channel(history=[gone]))
        self.assertEqual((False, False), (bumped.deleted_old, bumped.old_left), "翻到後才被刪掉：不在了就好")
        update_runtime(self.path, panel_channel_id=None, panel_message_id=None)
        self.assertEqual(Swept(), await self.bumper().remove(_channel(history=[gone])), "本來就不在")

    async def test_a_channel_gone_while_scanning_has_no_strays(self):
        channel = _unreadable(_channel(), discord.NotFound(MagicMock(status=404), "unknown channel"))
        bumped = await self.bumper().bump_report(channel)
        self.assertEqual((False, False), (bumped.deleted_old, bumped.old_left), "頻道不在：殘留跟著不見，不用人去刪")

        update_runtime(self.path, panel_channel_id=None, panel_message_id=None)
        self.assertEqual(Swept(), await self.bumper().remove(channel))
        self.assertEqual({"panel_channel_id": None, "panel_message_id": None}, load_runtime(self.path))

    async def test_unreadable_recent_messages_are_unread_not_left_without_raising(self):
        for error, kind in ((discord.Forbidden(MagicMock(status=403), "no"), READ_FORBIDDEN),
                            (discord.HTTPException(MagicMock(status=500), "boom"), READ_FAILED),
                            (aiohttp.ClientConnectionError("reset"), READ_FAILED)):
            channel = _unreadable(_channel(), error)
            with self.assertLogs("utils.panel_bump", "WARNING"):
                bumped = await self.bumper().bump_report(channel)
            self.assertEqual((False, False, kind), (bumped.deleted_old, bumped.old_left, bumped.unread),
                             f"讀不到不是刪不掉：講不知道有沒有、缺權限分得出來 {error!r}")
            channel.send.assert_awaited_once()   # 讀不到舊的不擋發新的

            update_runtime(self.path, panel_channel_id=None, panel_message_id=None)
            with self.assertLogs("utils.panel_bump", "WARNING"):
                self.assertEqual(Swept(0, False, kind), await self.bumper().remove(channel), repr(error))

    async def test_without_member_cache_still_posts(self):
        # 一次性腳本只走 HTTP、沒有成員快取（guild.me 是 None）：不清殘留，但面板照發、位置照記
        channel = _channel(history=[_history_message(10, custom_ids=("panel:a",))])
        channel.guild.me = None

        with self.assertLogs("utils.panel_bump", "WARNING"):
            bumped = await self.bumper().bump_report(channel)

        self.assertEqual((False, False, UNRECOGNIZED), (bumped.deleted_old, bumped.old_left, bumped.unread),
                         "認不出自己發的：殘留可能還在，不能當成本來就不在，也不知道有沒有（不算刪不掉）")
        channel.history.assert_not_called()
        self.assertEqual(load_runtime(self.path)["panel_message_id"], bumped.message.id)

        update_runtime(self.path, panel_channel_id=None, panel_message_id=None)
        with self.assertLogs("utils.panel_bump", "WARNING"):
            self.assertEqual(Swept(unread=UNRECOGNIZED), await self.bumper().remove(channel), "解除時也是沒辦法確認")


class RemoveTests(BumperTestBase):
    async def test_deletes_the_recorded_panel_and_clears_the_record(self):
        update_runtime(self.path, role_id=42, panel_channel_id=400, panel_message_id=111)
        old_channel = _channel(400)
        channel = _channel(500)
        channel.guild.get_channel.return_value = old_channel
        bumper = self.bumper()
        self.assertEqual(400, bumper.recorded_channel_id())

        self.assertEqual(Swept(1), await bumper.remove(channel))

        old_channel.get_partial_message.assert_called_once_with(111)
        old_channel.get_partial_message.return_value.delete.assert_awaited_once()
        channel.history.assert_called_once()  # 照紀錄刪完還是翻一次給的頻道清殘留
        channel.send.assert_not_awaited()
        self.assertEqual({"role_id": 42, "panel_channel_id": None, "panel_message_id": None}, load_runtime(self.path))
        self.assertIsNone(bumper.recorded_channel_id())

    async def test_without_record_clears_strays_in_that_channel(self):
        stray = _history_message(10, custom_ids=("panel:a",))
        other_button = _history_message(11, custom_ids=("panel:control",))
        channel = _channel(history=[stray, other_button])

        self.assertEqual(Swept(1), await self.bumper().remove(channel))

        stray.delete.assert_awaited_once()
        other_button.delete.assert_not_awaited()
        channel.send.assert_not_awaited()

    async def test_without_record_every_given_channel_is_scanned(self):
        in_b = _history_message(20, custom_ids=("panel:a",))
        a, b = _channel(500), _channel(600, history=[in_b])

        self.assertEqual(Swept(1), await self.bumper().remove(a, None, b, a))

        in_b.delete.assert_awaited_once()
        a.history.assert_called_once()   # 同一個頻道給兩次只翻一次
        self.assertEqual(Swept(), await self.bumper().remove(_channel(500), _channel(600)),
                         "都翻過、沒有殘留：本來就不在")

    async def test_with_a_record_the_given_channels_are_still_swept(self):
        """舊程式可能漏刪：照紀錄刪完，給的頻道每個都再翻一次清殘留。"""
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        stray = _history_message(20, custom_ids=("panel:a",))
        a, b = _channel(500), _channel(600, history=[stray])

        self.assertEqual(Swept(2), await self.bumper().remove(a, b), "紀錄那一則與殘留各一則")

        a.get_partial_message.assert_called_once_with(111)
        stray.delete.assert_awaited_once()
        self.assertEqual({"panel_channel_id": None, "panel_message_id": None}, load_runtime(self.path))

    async def test_a_stray_left_after_the_recorded_one_is_deleted_clears_the_record(self):
        """紀錄那一則刪掉了、殘留刪不掉或讀不到：講出來，但紀錄清掉（沒有紀錄時下次置底會再翻）。"""
        stuck = _history_message(20, custom_ids=("panel:a",))
        stuck.delete.side_effect = discord.HTTPException(MagicMock(status=500), "boom")
        for channel, expected in ((_channel(500, history=[stuck]), Swept(1, True)),
                                  (_unreadable(_channel(500), discord.Forbidden(MagicMock(status=403), "no")),
                                   Swept(1, False, READ_FORBIDDEN))):
            update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
            with self.assertLogs("utils.panel_bump", "WARNING"):
                self.assertEqual(expected, await self.bumper().remove(channel))
            self.assertEqual({"panel_channel_id": None, "panel_message_id": None}, load_runtime(self.path))

    async def test_a_panel_that_cannot_be_deleted_keeps_the_record(self):
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        channel = _channel()
        channel.get_partial_message.return_value.delete.side_effect = discord.HTTPException(MagicMock(status=500), "boom")

        with self.assertLogs("utils.panel_bump", "WARNING"):
            self.assertEqual(Swept(0, True), await self.bumper().remove(channel))

        self.assertEqual({"panel_channel_id": 500, "panel_message_id": 111}, load_runtime(self.path), "下次置底再刪一次")

    async def test_a_gone_channel_only_clears_the_record(self):
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)

        self.assertEqual(Swept(no_channel=True), await self.bumper().remove(None), "頻道都不在：面板跟著不見")

        self.assertEqual({"panel_channel_id": None, "panel_message_id": None}, load_runtime(self.path))

    async def test_the_recorded_panel_is_not_swept_again(self):
        """紀錄那一則照 id 刪不掉（Discord 一時出錯）、翻殘留時又翻到它：不再刪一次，不會先說沒刪掉又刪掉；紀錄留著。"""
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        recorded = _history_message(111, custom_ids=("panel:a",))
        recorded.delete.side_effect = [discord.HTTPException(MagicMock(status=500), "boom"), None]
        stray = _history_message(20, custom_ids=("panel:b",))
        channel = _channel(history=[recorded, stray])

        with self.assertLogs("utils.panel_bump", "WARNING"):
            self.assertEqual(Swept(1, True), await self.bumper().remove(channel), "殘留刪掉了、紀錄那則沒刪掉")
        self.assertEqual(1, recorded.delete.await_count)
        stray.delete.assert_awaited_once()
        self.assertEqual({"panel_channel_id": 500, "panel_message_id": 111}, load_runtime(self.path))

    async def test_sweep_leaves_the_current_panel(self):
        """綁定時另外翻一個頻道清殘留：現在的面板（紀錄那一則）不動，其他同款的刪掉。"""
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        current = _history_message(111, custom_ids=("panel:a",))
        stray = _history_message(20, custom_ids=("panel:a",))
        channel = _channel(history=[current, stray])

        self.assertEqual(Swept(1), await self.bumper().sweep(channel))
        current.delete.assert_not_awaited()
        stray.delete.assert_awaited_once()
        self.assertEqual({"panel_channel_id": 500, "panel_message_id": 111}, load_runtime(self.path), "紀錄不動")


class OldPanelLeftTests(BumperTestBase):
    async def test_bump_report_says_the_old_panel_is_still_there(self):
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        channel = _channel()
        channel.get_partial_message.return_value.delete.side_effect = discord.Forbidden(MagicMock(status=403), "no")

        with self.assertLogs("utils.panel_bump", "WARNING"):
            bumped = await self.bumper().bump_report(channel)

        self.assertEqual((False, True), (bumped.deleted_old, bumped.old_left), "舊的還在，要講給群主")
        self.assertEqual(load_runtime(self.path)["panel_message_id"], bumped.message.id, "新面板照發、照記")

    async def test_bump_keeps_its_two_values(self):
        update_runtime(self.path, panel_channel_id=500, panel_message_id=111)
        result = await self.bumper().bump(_channel())
        self.assertEqual(2, len(result), "其他呼叫端拆成 (新面板, 有沒有刪到舊的)")
        self.assertTrue(result[1])


class DeleteMessageTests(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_gone_and_stuck_are_told_apart(self):
        channel = _channel()
        delete = channel.get_partial_message.return_value.delete
        log = logging.getLogger("呼叫端")

        self.assertEqual((True, False), await delete_message(channel, "111", what="說明", log=log))
        channel.get_partial_message.assert_called_once_with(111)

        delete.side_effect = discord.NotFound(MagicMock(status=404), "gone")
        self.assertEqual((False, False), await delete_message(channel, 111, what="說明", log=log), "找不到算已經刪了")

        delete.side_effect = discord.HTTPException(MagicMock(status=500), "boom")
        with self.assertLogs(log, "WARNING") as logs:
            self.assertEqual((False, True), await delete_message(channel, 111, what="說明", log=log))
        self.assertIn("說明", logs.output[0])

        self.assertEqual((False, False), await delete_message(None, 111, what="說明"), "頻道不在算本來就不在")
        self.assertEqual((False, False), await delete_message(channel, None, what="說明"), "沒有 id 不送")
        self.assertEqual(3, delete.await_count)

    async def test_a_broken_connection_or_timeout_is_stuck_not_raised(self):
        channel = _channel()
        log = logging.getLogger("呼叫端")
        for error in (aiohttp.ClientConnectionError("reset"), asyncio.TimeoutError()):
            channel.get_partial_message.return_value.delete.side_effect = error
            with self.assertLogs(log, "WARNING") as logs:
                self.assertEqual((False, True), await delete_message(channel, 111, what="說明", log=log), repr(error))
            self.assertIn("刪不掉", logs.output[0])


class ReadFailureTests(unittest.TestCase):
    def test_only_forbidden_asks_for_the_permission_and_wins_when_merged(self):
        self.assertEqual(READ_FORBIDDEN, read_failure(discord.Forbidden(MagicMock(status=403), "no")))
        for error in (discord.HTTPException(MagicMock(status=500), "boom"), aiohttp.ClientConnectionError("reset"),
                      asyncio.TimeoutError()):
            self.assertEqual(READ_FAILED, read_failure(error), repr(error))
        self.assertEqual("", merge_read_failures("", ""), "都讀得到")
        self.assertEqual(READ_FAILED, merge_read_failures("", READ_FAILED))
        self.assertEqual(READ_FORBIDDEN, merge_read_failures(READ_FAILED, READ_FORBIDDEN, ""), "缺權限優先：補了才讀得到")
        self.assertEqual(READ_FAILED, merge_read_failures(UNRECOGNIZED, READ_FAILED), "讀不到的優先：晚點再試就讀得到")
        self.assertEqual(UNRECOGNIZED, merge_read_failures("", UNRECOGNIZED))


class MergeSweptTests(unittest.TestCase):
    def test_counts_add_up_and_the_channel_is_gone_only_if_every_time_says_so(self):
        merged = merge_swept(Swept(1), Swept(2, True), Swept(0, False, READ_FORBIDDEN, True))
        self.assertEqual(Swept(3, True, READ_FORBIDDEN, False), merged, "有一次讀得到就不能說頻道不在")
        self.assertEqual(Swept(no_channel=True), merge_swept(Swept(no_channel=True), Swept(no_channel=True)))
        self.assertEqual(Swept(), merge_swept(), "沒有結果：全否")


class RequestBumpTests(BumperTestBase):
    async def test_burst_is_merged(self):
        bumper = self.bumper()
        gate = asyncio.Event()
        calls = []
        running = {"now": 0, "max": 0}

        async def slow_bump(channel):
            calls.append(channel)
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
            await gate.wait()
            running["now"] -= 1
        bumper.bump_safe = slow_bump
        channel = _channel()

        for _ in range(10):
            bumper.request_bump(channel)
        await asyncio.sleep(0)  # 第一次開始跑
        for _ in range(10):
            bumper.request_bump(channel)  # 跑的期間又來 10 次
        gate.set()
        await bumper._drain_task

        self.assertEqual(len(calls), 2)  # 一次在跑、一次排隊
        self.assertEqual(running["max"], 1)  # 同一時間只跑一次


class RuntimeFileTests(unittest.TestCase):
    def test_missing_or_broken_file_reads_empty(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "x.json")
            self.assertEqual(load_runtime(path), {})
            with open(path, "w", encoding="utf-8") as f:
                f.write("{broken")
            self.assertEqual(load_runtime(path), {})
            update_runtime(path, a=1)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f), {"a": 1})


if __name__ == "__main__":
    unittest.main()
