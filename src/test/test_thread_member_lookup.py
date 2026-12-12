"""取 thread、取成員、某人看得到哪些頻道、認乾爹（`utils.discord_threads`、`utils.discord_members`）。

守的底線：
  - `fetch_thread(raise_errors=True)` 時 5xx 往外丟：巴哈、社群查詢才不會因 Discord 抖一下就清紀錄重開一串
  - 封存的 thread 也拿得到；`reopen_thread(force=True)` 一律送解封：剛在別處封存回去的，手上那份看不出來
  - resolve_member 快取沒有再問 API；不存在、沒權限、5xx 都回 None，不往外丟
  - 某人看得到的頻道（/askai 搜聊天只搜發問者看得到的）：私人討論串要是開串的人或能管理討論串
  - 認乾爹照加成或 Discord 管理的加成身分組，群主一律算；手動發的同名身分組不算

同檔另有呼叫端核對（只看原始碼字串）一組。Discord 物件都是假的。
"""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import discord  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from utils import discord_members  # noqa: E402
from utils.discord_threads import fetch_thread, reopen_thread  # noqa: E402

SRC = os.path.dirname(HERE)


def _not_found():
    return discord.NotFound(mock.MagicMock(status=404), "unknown")


def _forbidden():
    return discord.Forbidden(mock.MagicMock(status=403), "no access")


def _server_error():
    return discord.HTTPException(mock.MagicMock(status=502), "bad gateway")


def _thread(tid=7):
    return SimpleNamespace(id=tid, archived=True)


def _client(cached=None, fetched=None):
    return SimpleNamespace(
        get_channel=lambda cid: cached,
        fetch_channel=mock.AsyncMock(side_effect=fetched) if isinstance(fetched, BaseException) else mock.AsyncMock(return_value=fetched),
    )


class FetchThreadTests(unittest.TestCase):
    def test_cached_thread_does_not_hit_the_api(self):
        client = _client(cached=_thread())
        self.assertIs(client.get_channel(7), asyncio.run(fetch_thread(client, 7)))
        client.fetch_channel.assert_not_awaited()

    def test_archived_thread_is_fetched(self):
        thread = _thread()
        client = _client(fetched=thread)
        self.assertIs(thread, asyncio.run(fetch_thread(client, 7)))
        client.fetch_channel.assert_awaited_once_with(7)

    def test_missing_thread_is_none_even_when_errors_are_raised(self):
        client = _client(fetched=_not_found())
        self.assertIsNone(asyncio.run(fetch_thread(client, 7, raise_errors=True)))
        self.assertIsNone(asyncio.run(fetch_thread(client, 7)))

    def test_text_channel_is_not_a_thread(self):
        client = _client(cached=SimpleNamespace(id=7, name="general"))
        self.assertIsNone(asyncio.run(fetch_thread(client, 7)))

    def test_server_error_is_swallowed_by_default_but_raised_on_request(self):
        client = _client(fetched=_server_error())
        with self.assertLogs("utils.discord_threads", level="WARNING"):
            self.assertIsNone(asyncio.run(fetch_thread(client, 7)))
        with self.assertRaises(discord.HTTPException):
            asyncio.run(fetch_thread(client, 7, raise_errors=True))
        with self.assertRaises(discord.Forbidden):
            asyncio.run(fetch_thread(_client(fetched=_forbidden()), 7, raise_errors=True))


class ReopenThreadTests(unittest.TestCase):
    def test_force_unarchives_even_when_the_copy_looks_open(self):
        thread = SimpleNamespace(id=1, archived=False, edit=mock.AsyncMock())
        self.assertTrue(asyncio.run(reopen_thread(thread)))
        thread.edit.assert_not_awaited()
        self.assertTrue(asyncio.run(reopen_thread(thread, force=True)))
        thread.edit.assert_awaited_once_with(archived=False)

    def test_unlock_goes_with_the_unarchive(self):
        """封存的 thread 改不了：鎖要跟解封一起送。"""
        thread = SimpleNamespace(id=1, archived=True, edit=mock.AsyncMock())
        self.assertTrue(asyncio.run(reopen_thread(thread, unlock=True)))
        thread.edit.assert_awaited_once_with(archived=False, locked=False)


class ResolveMemberTests(unittest.TestCase):
    def _guild(self, cached=None, fetched=None):
        fetch = mock.AsyncMock(side_effect=fetched) if isinstance(fetched, BaseException) else mock.AsyncMock(return_value=fetched)
        return SimpleNamespace(get_member=lambda uid: cached, fetch_member=fetch)

    def test_cached_member_does_not_hit_the_api(self):
        member = SimpleNamespace(id=5)
        guild = self._guild(cached=member)
        self.assertIs(member, asyncio.run(discord_members.resolve_member(guild, 5)))
        guild.fetch_member.assert_not_awaited()

    def test_cache_miss_asks_the_api(self):
        member = SimpleNamespace(id=5)
        guild = self._guild(fetched=member)
        self.assertIs(member, asyncio.run(discord_members.resolve_member(guild, "5")))
        guild.fetch_member.assert_awaited_once_with(5)

    def test_api_failures_mean_no_member_and_never_raise(self):
        for exc in (_not_found(), _forbidden(), _server_error()):
            with self.subTest(exc=type(exc).__name__):
                self.assertIsNone(asyncio.run(discord_members.resolve_member(self._guild(fetched=exc), 5)))
        self.assertIsNone(asyncio.run(discord_members.resolve_member(None, 5)))

    def test_resolve_user_prefers_the_member_cache(self):
        member = SimpleNamespace(id=5)
        guild = self._guild(cached=member)
        bot = SimpleNamespace(get_user=lambda uid: None, fetch_user=mock.AsyncMock())
        self.assertIs(member, asyncio.run(discord_members.resolve_user(bot, 5, guild=guild)))
        guild.fetch_member.assert_not_awaited()
        bot.fetch_user.assert_not_awaited()


class VisibleChannelIdsTests(unittest.TestCase):
    def _channel(self, cid, *, view=True, manage_threads=False, category=False):
        spec = discord.CategoryChannel if category else discord.TextChannel
        channel = mock.Mock(spec=spec)
        channel.id = cid
        channel.permissions_for.return_value = SimpleNamespace(view_channel=view, manage_threads=manage_threads)
        return channel

    def _thread(self, tid, parent, *, private=False, owner_id=0):
        kind = discord.ChannelType.private_thread if private else discord.ChannelType.public_thread
        return SimpleNamespace(id=tid, parent=parent, type=kind, owner_id=owner_id)

    def _member(self, uid=5):
        member = mock.Mock(spec=discord.Member)
        member.id = uid
        return member

    def test_channels_follow_view_permission_and_categories_are_skipped(self):
        guild = SimpleNamespace(channels=[self._channel(1), self._channel(2, view=False), self._channel(3, category=True)],
                                threads=[])
        self.assertEqual(discord_members.visible_channel_ids(guild, self._member()), {"1"})

    def test_threads_need_a_visible_parent_and_private_ones_need_owner_or_manage(self):
        open_parent = self._channel(1)
        hidden_parent = self._channel(2, view=False)
        manager_parent = self._channel(3, manage_threads=True)
        guild = SimpleNamespace(
            channels=[open_parent, hidden_parent, manager_parent],
            threads=[self._thread(11, open_parent), self._thread(12, hidden_parent),
                     self._thread(13, open_parent, private=True, owner_id=99),
                     self._thread(14, open_parent, private=True, owner_id=5),
                     self._thread(15, manager_parent, private=True, owner_id=99),
                     self._thread(16, None)])
        # 12 上層看不到、13 是別人開的私人串、16 沒有上層：都不算
        self.assertEqual(discord_members.visible_channel_ids(guild, self._member(5)), {"1", "3", "11", "14", "15"})

    def test_no_member_object_sees_nothing(self):
        guild = SimpleNamespace(channels=[self._channel(1)], threads=[])
        self.assertEqual(discord_members.visible_channel_ids(guild, SimpleNamespace(id=5)), set())
        self.assertEqual(discord_members.visible_channel_ids(None, self._member()), set())


class IsSponsorTests(unittest.IsolatedAsyncioTestCase):
    def _member(self, uid=5, *, premium_since=None, roles=(), booster_role=None):
        member = mock.Mock(spec=discord.Member)
        member.id = uid
        member.premium_since = premium_since
        member.roles = list(roles)
        member.guild = SimpleNamespace(premium_subscriber_role=booster_role)
        return member

    def test_boosting_or_the_managed_booster_role_or_the_owner(self):
        booster = SimpleNamespace(id=1, name="惠澤四方")
        lookalike = SimpleNamespace(id=2, name="惠澤四方")    # 手動發的同名身分組（Discord 的身分組照 id 比）
        with mock.patch.dict(os.environ, {"OWNER_ID": "9"}):
            self.assertTrue(discord_members.is_sponsor(self._member(premium_since=object())))
            self.assertTrue(discord_members.is_sponsor(self._member(roles=[booster], booster_role=booster)))
            self.assertTrue(discord_members.is_sponsor(self._member(9)), "群主也算")
            self.assertFalse(discord_members.is_sponsor(self._member(roles=[lookalike], booster_role=booster)))
            self.assertFalse(discord_members.is_sponsor(self._member()))
            self.assertFalse(discord_members.is_sponsor(SimpleNamespace(id=5, premium_since=object())), "不是成員物件")
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
            self.assertFalse(discord_members.is_sponsor(self._member(0)), "沒設群主時 id 0 不算")

    async def test_require_access_turns_away_non_sponsors_with_the_fixed_line(self):
        sent = []

        async def fake_send(interaction, text, **kwargs):
            sent.append(text)

        interaction = SimpleNamespace(guild=object(), user=self._member())
        with mock.patch.object(discord_members, "safe_send_interaction_message", fake_send), \
                mock.patch.dict(os.environ, {"OWNER_ID": "9"}):
            self.assertFalse(await discord_members.require_access(interaction, sponsor_only=True))
            self.assertEqual(sent, [discord_members.NOT_SPONSOR])
            interaction.user = self._member(premium_since=object())
            self.assertTrue(await discord_members.require_access(interaction, sponsor_only=True))
            self.assertTrue(await discord_members.require_access(SimpleNamespace(guild=object(), user=self._member())),
                            "沒要求就不擋")


class CallersTests(unittest.TestCase):
    """「找不到就重建」的兩處一定要 raise_errors=True；PTT 要走 fetch_thread。"""

    def _read(self, rel):
        with open(os.path.join(SRC, rel), encoding="utf-8") as fh:
            return fh.read()

    def test_rebuilders_raise_on_server_errors(self):
        for rel in ("services/relay/bahamut_monitor.py", "commands/community_lookup_commands.py"):
            self.assertIn("raise_errors=True", self._read(rel), rel)

    def test_ptt_fetches_archived_threads(self):
        # 封存的串不在快取，只看快取的話封存串的新推文送不出去
        self.assertIn("await fetch_thread(self.bot, thread_id)", self._read("services/relay/ptt_monitor.py"))


if __name__ == "__main__":
    unittest.main()
