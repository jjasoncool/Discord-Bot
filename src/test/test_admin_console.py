"""管理主控台（`commands/admin_console.py`）、各 cog 畫在主控台上的畫面、共用的畫面工具。

守的底線：
  - 只有群主能用：選單、每顆按鈕、每個表單都擋；私訊裡只認 bot 唯一的伺服器，不只一個就請到伺服器裡操作
  - 每個操作都改主控台這一則、不另發訊息；做壞了換回主選單並標錯誤，不會停在按鈕全灰的「處理中」
  - 按鈕的 custom_id 重啟後解析得回；同一則的 custom_id 不重複（重複的話 Discord 整則退件）
  - 私訊裡只留最新一則主控台：只刪 bot 自己的主控台，點名面板、警報私訊、別人的訊息不動
  - 別人的伺服器：處置跟私訊上的按鈕寫同一份紀錄；群主自己的伺服器按退出也不退

同檔另有伺服器資訊、文章轉發、AI、線上模型用量與更新、模型、角色管理各畫面，幽靈點名的私訊面板，
共用工具（`paginate`、`edit_screen`、`guarded_screen`）幾組。Discord 物件、config.json、資料庫都是假的。
"""
import asyncio
import logging
import os
import re
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import aiohttp
import discord

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import admin_console, channel_panel, management_commands
from sys_settings.llm_settings import ClaudeBudget
from utils import discord_content, discord_members
from utils.discord_content import layout_text
from utils.utils import paginate

OWNER = 42
TEXT = discord.ChannelType.text


def member(uid, display_name, name=None, global_name=None):
    return SimpleNamespace(id=uid, display_name=display_name, name=name or display_name, global_name=global_name)


def role(rid, name, position, default=False):
    return SimpleNamespace(id=rid, name=name, position=position, managed=False, is_default=lambda: default)


def ids_of(view):
    return [getattr(getattr(c, "item", c), "custom_id", None) for c in view.walk_children()]


def assert_unique_ids(testcase, view):
    """同一則訊息的 custom_id 不能重複（Discord 會整則退件、錯誤看不出是哪兩顆撞）。"""
    ids = [i for i in ids_of(view) if i]
    testcase.assertEqual(len(ids), len(set(ids)), f"custom_id 重複：{sorted(i for i in set(ids) if ids.count(i) > 1)}")


def buttons_of(view):
    return {getattr(c, "item", c).custom_id: getattr(c, "item", c) for c in view.walk_children()
            if isinstance(getattr(c, "item", c), discord.ui.Button)}


def select_of(view):
    """畫面上的選單本體（DynamicItem 包著的取 `.item`）。"""
    return next(c.item for c in view.walk_children() if isinstance(getattr(c, "item", None), discord.ui.Select))


def dynamic_select_of(view):
    """畫面上包著選單的 DynamicItem（要按它的 callback 用）。"""
    return next(c for c in view.walk_children() if isinstance(getattr(c, "item", None), discord.ui.Select))


def guild_channel(kind, cid, name, position=0, category=None):
    channel = mock.Mock(spec=kind, position=position, category=category)
    channel.name, channel.id = name, cid
    return channel


class FakeConfig:
    """config.json 的替身：同一份 dict 給讀與寫。"""

    def __init__(self, data):
        self.data = data
        self.writes = 0

    def load_config(self, *args, **kwargs):
        import copy
        return copy.deepcopy(self.data)

    async def update_config(self, apply, *args, **kwargs):
        apply(self.data)
        self.writes += 1
        import copy
        return copy.deepcopy(self.data)


class ConsoleTestBase(unittest.IsolatedAsyncioTestCase):
    """共用的假伺服器、群主私訊與互動；兩個成員都叫「米拉」，給撞名的案例用。"""

    def setUp(self):
        self.members = [member(1, "阿狗", "dog"), member(2, "米拉"), member(3, "米拉", "mira2")]
        category = guild_channel(discord.CategoryChannel, 100, "公告區")
        self.channels = [category, guild_channel(discord.TextChannel, 77, "幽靈點名", 0, category),
                         guild_channel(discord.VoiceChannel, 78, "點歌台", 1, category)]
        self.roles = [role(1, "@everyone", 0, default=True), role(5, "觀星者", 2), role(6, "旅人", 1)]
        self.guild = SimpleNamespace(
            id=1, name="觀星台", members=self.members, channels=self.channels, roles=self.roles,
            get_channel=lambda cid: next((c for c in self.channels if c.id == cid), None),
            get_member=lambda uid: next((m for m in self.members if m.id == uid), None),
            get_role=lambda rid: next((r for r in self.roles if r.id == rid), None))
        self.cogs = {}
        self.me = SimpleNamespace(id=999)
        self.history = []

        async def history(limit=None):
            for message in list(self.history):
                yield message
        # 照 id 刪的是翻到的那一則（刪的結果看它的 delete）
        self.dm = SimpleNamespace(id=555, history=history,
                                  get_partial_message=lambda mid: next(m for m in self.history if m.id == mid))
        self.bot = SimpleNamespace(guilds=[self.guild], get_cog=lambda name: self.cogs.get(name), user=self.me,
                                   add_view=mock.Mock(), add_dynamic_items=mock.Mock())
        patcher = mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})
        patcher.start()
        self.addCleanup(patcher.stop)

    def interaction(self, *, user_id=OWNER, dm=True):
        state = {"done": False}

        async def mark_done(*args, **kwargs):
            state["done"] = True
        # 回應過（defer、send_message、edit_message、send_modal）之後 is_done 變 True，後面的換畫面才會像真的一樣改原訊息
        return SimpleNamespace(
            guild=None if dm else self.guild, client=self.bot, data={}, channel=self.dm if dm else SimpleNamespace(id=5),
            user=SimpleNamespace(id=user_id, display_name="群主"),
            message=SimpleNamespace(id=4242, content="", flags=SimpleNamespace(ephemeral=not dm), edit=mock.AsyncMock()),
            response=SimpleNamespace(edit_message=mock.AsyncMock(side_effect=mark_done), send_message=mock.AsyncMock(side_effect=mark_done),
                                     defer=mock.AsyncMock(side_effect=mark_done), send_modal=mock.AsyncMock(side_effect=mark_done),
                                     is_done=lambda: state["done"]),
            followup=SimpleNamespace(send=mock.AsyncMock()),
            edit_original_response=mock.AsyncMock(),
            original_response=mock.AsyncMock(return_value=SimpleNamespace(id=4243)),
        )

    @staticmethod
    def shown(interaction):
        """最後一次換畫面的 kwargs：改原訊息（處理中之後）優先，否則就是用回應改的那次。"""
        call = interaction.edit_original_response.await_args or interaction.response.edit_message.await_args
        return call.kwargs

    def view(self, interaction):
        kwargs = self.shown(interaction)
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertIsNone(kwargs["content"])
        self.assertIsNone(kwargs["embed"])
        assert_unique_ids(self, kwargs["view"])
        return kwargs["view"]

    async def press(self, custom_id, interaction=None):
        """照 custom_id 做出那顆按鈕（和重啟後從 custom_id 還原一樣）按下去。"""
        m = re.fullmatch(admin_console.CONSOLE_TEMPLATE, custom_id)
        self.assertIsNotNone(m, custom_id)
        interaction = interaction or self.interaction()
        await admin_console.ConsoleButton(m["screen"], m["action"], m["page"], label="x").callback(interaction)
        return interaction

    def assertNoNewMessages(self, interaction):
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

    def assertBusy(self, interaction, hint):
        """第一次改畫面是「處理中」：有那行字、按鈕全灰。"""
        busy = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIn(hint, layout_text(busy))
        self.assertTrue(all(b.disabled for b in buttons_of(busy).values()), "處理中按鈕全灰")


class MenuTests(ConsoleTestBase):
    """主選單與入口：每組一顆按鈕、custom_id 重啟後還原得回、只有群主開得了、私訊裡只留最新一則主控台。"""

    def test_menu_lists_every_group_with_a_button(self):
        view = admin_console.render_console()
        self.assertIsInstance(view, discord.ui.LayoutView)
        self.assertTrue(view.is_persistent())
        text = layout_text(view)
        for _, title, _, _ in admin_console.ACTIONS:
            self.assertIn(f"**{title}**", text)
        self.assertEqual([i for i in ids_of(view) if i], [f"console:{screen}" for screen, *_ in admin_console.ACTIONS])
        # Discord 一則訊息最多 40 個元件
        self.assertLessEqual(view._total_children, 40)
        assert_unique_ids(self, view)
        self.assertNotIn("⏳", text)
        busy = admin_console.render_console(notice="⏳ 正在把點名管理面板私訊給你…", busy=True)
        self.assertIn("⏳ 正在把點名管理面板私訊給你…", layout_text(busy).split("\n")[2], "結果寫在標題下那一行")
        self.assertTrue(all(b.disabled for b in buttons_of(busy).values()))

    def test_custom_ids_round_trip(self):
        for custom_id, expected in (("console:rollcall", ("rollcall", None, None)),
                                    ("console:info:channels:3", ("info", "channels", "3")),
                                    ("console:ai:diary", ("ai", "diary", None)),
                                    ("console:articles:test_fb", ("articles", "test_fb", None)),
                                    ("console:articles:status", ("articles", "status", None))):
            m = admin_console.ConsoleButton.__discord_ui_compiled_template__.fullmatch(custom_id)
            self.assertEqual((m["screen"], m["action"], m["page"]), expected, custom_id)
        self.assertEqual(admin_console.ConsoleButton("info", "channels", 3, label="x").item.custom_id, "console:info:channels:3")
        self.assertEqual(admin_console.back_button().item.custom_id, "console:home")
        for action in ("role_manager", "set_channel", "bot_status", "list_channels", "list_roles",
                       "set_role_permissions", "list_role_permissions", "remove_role_permissions"):
            self.assertIsNotNone(admin_console.LegacyMenuButton.__discord_ui_compiled_template__.fullmatch(action), action)
        self.assertEqual(admin_console.DYNAMIC_ITEMS, (admin_console.ConsoleButton, admin_console.LegacyMenuButton,
                                                       admin_console.ResidencySelect, admin_console.ModelRoleSelect,
                                                       admin_console.ModelOpButton))

    async def test_send_console_is_owner_only_and_ephemeral_in_guild(self):
        dm = self.interaction()
        await admin_console.send_console(dm)
        kwargs = dm.response.send_message.await_args.kwargs
        self.assertFalse(kwargs["ephemeral"])
        self.assertIn("伺服器管理", layout_text(kwargs["view"]))
        in_guild = self.interaction(dm=False)
        await admin_console.send_console(in_guild)
        self.assertTrue(in_guild.response.send_message.await_args.kwargs["ephemeral"])
        in_guild.original_response.assert_not_awaited()
        stranger = self.interaction(user_id=7)
        await admin_console.send_console(stranger)
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        info = self.interaction()
        await admin_console.send_console(info, screen="info")
        self.assertIn("伺服器資訊", layout_text(info.response.send_message.await_args.kwargs["view"]))

    async def test_dm_keeps_only_the_newest_console(self):
        """私訊裡再打 /server_manager：上一則主控台（不管停在哪個畫面）與舊版選單刪掉；別人的、bot 的其他訊息、剛發的這則不動。"""
        def message(mid, author, *custom_ids, nested=True):
            if nested:
                components = [SimpleNamespace(children=[SimpleNamespace(children=[], accessory=SimpleNamespace(custom_id=cid))
                                                        for cid in custom_ids])]
            else:
                components = [SimpleNamespace(children=[SimpleNamespace(custom_id=cid) for cid in custom_ids])]
            return SimpleNamespace(id=mid, author=SimpleNamespace(id=author), components=components, delete=mock.AsyncMock())
        self.history = [
            message(1, 999, "console:status", "console:channels"),
            message(2, 999, "owner:status:refresh", "console:home", nested=False),
            message(3, 999, "role_manager", "set_channel", nested=False),
            message(4, 999, "rollcall:btn:home", nested=False),
            message(5, 7, "console:status"),
            message(6, 999, "roles:sel:trader:add:0", "roles:home", nested=False),
            message(7, 999, "chpanel:chansel:0:交易頻道:0", "chpanel:refresh:0", nested=False),
            message(8, 999, "owner:status:details1:2", nested=False),
            message(9, 999, "owner:retest:lemonade:emb", nested=False),
            message(4243, 999, "console:status"),
        ]
        interaction = self.interaction()
        await admin_console.send_console(interaction)
        deleted = [m.id for m in self.history if m.delete.await_count]
        self.assertEqual(deleted, [1, 2, 3, 6, 7, 8],
                         "舊主控台、停在狀態／角色勾選／選頻道／看詳細畫面的主控台、舊版選單都刪；點名面板、別人的、警報私訊、剛發的不動")

    async def test_dm_cleanup_failure_is_logged_not_raised(self):
        bad = SimpleNamespace(id=1, author=SimpleNamespace(id=999), delete=mock.AsyncMock(
            side_effect=discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"message": "nope"})),
            components=[SimpleNamespace(children=[SimpleNamespace(custom_id="console:status")])])
        self.history = [bad]
        interaction = self.interaction()
        with self.assertLogs("commands.admin_console", "WARNING"):
            await admin_console.send_console(interaction)
        interaction.response.send_message.assert_awaited_once()


class ScreenTests(ConsoleTestBase):
    """主選單點進去的各畫面與畫面叫的 cog 方法：畫面一律改主控台這一則、不另發訊息，做壞了換回主選單。"""

    async def test_status_and_channels_are_drawn_on_the_console_message(self):
        status_view = discord.ui.LayoutView(timeout=None)
        status_view.add_item(discord.ui.TextDisplay("## 機器人狀態"))
        with mock.patch("commands.admin_status.render_status", mock.AsyncMock(return_value=status_view)) as render:
            interaction = await self.press("console:status")
        render.assert_awaited_once_with()
        self.assertIs(self.view(interaction), status_view)
        self.assertNoNewMessages(interaction)
        panel = discord.ui.LayoutView(timeout=None)
        panel.add_item(discord.ui.TextDisplay("## 頻道綁定"))
        with mock.patch("commands.channel_panel.render", mock.AsyncMock(return_value=(panel, 0))) as render:
            interaction = await self.press("console:channels")
        render.assert_awaited_once_with(self.guild, 0)
        self.assertIs(self.view(interaction), panel)

    async def test_roles_go_to_the_management_cog(self):
        management = SimpleNamespace(open_roles=mock.AsyncMock())
        self.cogs["ManagementCommands"] = management
        interaction = await self.press("console:roles")
        management.open_roles.assert_awaited_once_with(interaction, self.guild)

    async def test_missing_cog_and_unknown_screen_are_explained_on_the_console(self):
        interaction = await self.press("console:roles")
        self.assertIn("沒有載入", layout_text(self.view(interaction)))
        self.assertNoNewMessages(interaction)
        interaction = self.interaction()
        await admin_console.ConsoleButton("nothing", label="x").callback(interaction)
        self.assertIn("沒有「nothing」這個功能", layout_text(self.view(interaction)))

    async def test_strangers_and_multi_guild_dms_are_refused(self):
        stranger = await self.press("console:status", self.interaction(user_id=7))
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        stranger.response.edit_message.assert_not_awaited()
        self.bot.guilds.append(SimpleNamespace(id=2))
        interaction = await self.press("console:status")
        self.assertIn("伺服器", interaction.response.send_message.await_args.kwargs["content"])
        interaction.response.edit_message.assert_not_awaited()

    async def test_home_button_and_legacy_buttons_turn_the_message_into_the_console(self):
        interaction = await self.press("console:home")
        self.assertIn("伺服器管理", layout_text(self.view(interaction)))
        for action in ("role_manager", "list_channels", "remove_role_permissions"):
            interaction = self.interaction()
            await admin_console.LegacyMenuButton(action).callback(interaction)
            self.assertIn("伺服器管理", layout_text(self.view(interaction)))
            self.assertNoNewMessages(interaction)

    async def test_a_failing_action_restores_the_console(self):
        self.cogs["ArticleCommands"] = SimpleNamespace(monitor_status_text=lambda: "📊", api_test_report=mock.AsyncMock(side_effect=RuntimeError("boom")))
        with self.assertLogs("commands.admin_console", "ERROR"):
            interaction = await self.press("console:articles:test_all")
        self.assertBusy(interaction, "正在測試")
        view = self.view(interaction)
        self.assertIn("操作失敗（RuntimeError）", layout_text(view))
        self.assertIn("console:status", ids_of(view), "換回主選單")
        self.assertNoNewMessages(interaction)

    # ── 伺服器資訊 ──

    async def test_info_lists_channels_and_roles_in_pages(self):
        interaction = await self.press("console:info")
        view = self.view(interaction)
        self.assertIn("頻道 3 個 · 身份組 2 個", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["console:info:channels:0", "console:info:roles:0", "console:home"])

        interaction = await self.press("console:info:channels:0")
        text = layout_text(self.view(interaction))
        self.assertIn("**📁 類別（1）**\n公告區（ID: 100）", text)
        self.assertIn("**📝 文字頻道（1）**\n幽靈點名（ID: 77）", text)
        self.assertIn("**🔊 語音頻道（1）**\n點歌台（ID: 78）", text)
        self.assertIn("第 1／1 頁", text)
        self.assertEqual([i for i in ids_of(self.view(interaction)) if i], ["console:info"], "一頁放得下只有回上一層")
        self.assertNoNewMessages(interaction)

        interaction = await self.press("console:info:roles:0")
        text = layout_text(self.view(interaction))
        self.assertIn("**🎭 身份組（2）**\n觀星者（ID: 5）\n旅人（ID: 6）", text, "由高到低、@everyone 不列")

    async def test_long_channel_list_pages_without_losing_anything(self):
        """1 個類別加 120 個文字頻道、每頁 40 行＝4 頁：每頁都放得下、一個不漏不重、分組標題跟著頁走；第一頁沒有上一頁、
        最後一頁沒有下一頁、頁碼超過夾回。"""
        category = self.channels[0]
        self.channels[1:] = [guild_channel(discord.TextChannel, 2000 + n, f"觀星台-{n:03d}-公告轉發", n, category) for n in range(120)]
        with mock.patch.object(admin_console, "ADMIN_CONSOLE_SETTINGS", SimpleNamespace(list_page_size=40)):
            pages = [admin_console.render_info_list(self.guild, "channels", p) for p in range(4)]
            clamped = admin_console.render_info_list(self.guild, "channels", 99)
            interaction = await self.press("console:info:channels:1")
        texts = [layout_text(v) for v in pages]
        self.assertIn("第 1／4 頁", texts[0])
        self.assertIn("第 4／4 頁", texts[3])
        self.assertEqual(texts[3], layout_text(clamped), "超過的頁碼夾回最後一頁")
        for view in pages:
            # 新版版面一則訊息的文字合計最多 4000 字
            self.assertLessEqual(view.content_length(), 4000)
        joined = "\n".join(texts)
        self.assertIn("**📁 類別（1）**\n公告區（ID: 100）", texts[0])
        self.assertIn("**📝 文字頻道（120）**\n觀星台-000", texts[0])
        self.assertIn("**📝 文字頻道（120）**（續）\n觀星台-039", texts[1], "從上一頁接著的組別標「續」")
        self.assertIn("**📝 文字頻道（120）**（續）\n觀星台-119", texts[3])
        for n in range(120):
            self.assertEqual(joined.count(f"觀星台-{n:03d}-公告轉發（ID: {2000 + n}）"), 1)
        first, last = buttons_of(pages[0]), buttons_of(pages[3])
        self.assertTrue(first["console:info:channels:0"].disabled, "第一頁沒有上一頁")
        self.assertFalse(first["console:info:channels:1"].disabled)
        self.assertTrue(last["console:info:channels:3"].disabled, "最後一頁沒有下一頁")
        self.assertFalse(last["console:info:channels:2"].disabled)
        self.assertEqual(first["console:info"].label, "↩️ 回上一層")
        self.assertIn("第 2／4 頁", layout_text(self.view(interaction)))
        self.assertNoNewMessages(interaction)

    # ── 文章轉發 ──

    def article_cog(self):
        cog = SimpleNamespace(
            monitor_status_text=lambda: "📊 官方文章更新：✅ 更新中\n更新頻道：<#77>",
            api_test_report=mock.AsyncMock(return_value=SimpleNamespace(text=lambda: "✅ 全部通過（4/4）\n✅ **健康檢查**：status=ok")),
            resend_result=mock.AsyncMock(return_value="✅ 已成功將 FB 貼文 `123` 重新發送到 1 個頻道"),
            baha_sync_result=mock.AsyncMock(return_value="⏳ 開始背景同步 3 個巴哈討論串，完成後會在論壇頻道看到結果。"),
        )
        self.cogs["ArticleCommands"] = cog
        return cog

    async def test_article_screen_shows_the_status_and_runs_tools_in_place(self):
        cog = self.article_cog()
        interaction = await self.press("console:articles")
        view = self.view(interaction)
        self.assertIn("更新頻道：<#77>", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["console:articles", "console:articles:test", "console:articles:resend",
                                                           "console:articles:baha", "console:home"])
        legacy = await self.press("console:articles:status")
        self.assertIn("更新頻道：<#77>", layout_text(self.view(legacy)), "舊子選單的「監控狀態」接回同一個畫面")

        interaction = await self.press("console:articles:test")
        view = self.view(interaction)
        self.assertEqual([i for i in ids_of(view) if i], ["console:articles:test_article", "console:articles:test_fb",
                                                           "console:articles:test_ptt", "console:articles:test_all", "console:articles"])
        interaction = await self.press("console:articles:test_fb")
        cog.api_test_report.assert_awaited_once_with("fb")
        self.assertBusy(interaction, "正在測試")
        view = self.view(interaction)
        self.assertIn("✅ 全部通過（4/4）", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["console:articles:test", "console:articles"], "再測、回上一層")
        self.assertNoNewMessages(interaction)

        interaction = await self.press("console:articles:baha")
        cog.baha_sync_result.assert_awaited_once_with()
        self.assertBusy(interaction, "正在抓最近 3 天")
        self.assertIn("開始背景同步 3 個", layout_text(self.view(interaction)))
        self.assertNoNewMessages(interaction)

    async def test_resend_uses_a_form_and_writes_the_result_back(self):
        cog = self.article_cog()
        interaction = await self.press("console:articles:resend")
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, admin_console.ResendModal)
        # 模擬群主在表單裡選、填的值（discord.py 把輸入放在這兩個欄位）
        modal.kind._values = ["fb"]
        modal.ident._value = " 123 "
        submit = self.interaction()
        await modal.on_submit(submit)
        cog.resend_result.assert_awaited_once_with("123", "fb")
        self.assertBusy(submit, "正在重送 fb 123")
        self.assertIn("✅ 已成功將 FB 貼文 `123`", layout_text(self.view(submit)))
        self.assertNoNewMessages(submit)
        stranger = self.interaction(user_id=7)
        await modal.on_submit(stranger)
        self.assertEqual(cog.resend_result.await_count, 1)
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])

    # ── AI ──

    async def test_ai_screen_runs_the_diary_in_the_background_and_starts_the_persona_test(self):
        """寫日記要等模型、可能超過互動 token 的 15 分鐘：背景跑、畫面立刻講「開始寫了」、結果私訊一行；畫面不留在「處理中」。"""
        import asyncio
        llm = SimpleNamespace(write_diary_now=mock.AsyncMock(return_value="🖊️ 今天的日記寫好、發到日記頻道了。"),
                              start_persona_test=mock.AsyncMock(return_value="🔬 persona agent 開始跑 **阿狗**"))
        self.cogs[admin_console.AI_COG] = llm
        interaction = await self.press("console:ai")
        self.assertEqual([i for i in ids_of(self.view(interaction)) if i],
                         ["console:ai:diary", "console:ai:persona", "console:ai:knowledge", "console:ai:evening",
                          "console:ai:compare", "console:home"])

        informed = []
        started = asyncio.Event()

        async def slow_diary():
            await started.wait()
            return "🖊️ 今天的日記寫好、發到日記頻道了。"
        llm.write_diary_now = mock.AsyncMock(side_effect=slow_diary)
        spawned = []
        with mock.patch.object(admin_console, "spawn", lambda coro, name: spawned.append(asyncio.ensure_future(coro))), \
                mock.patch.object(admin_console.owner_alerts, "inform", lambda *a: informed.append(a)):
            # 日記還在寫就要回來：原地等的話這裡會等到逾時（不能讓測試掛住）
            interaction = await asyncio.wait_for(self.press("console:ai:diary"), timeout=2)
            view = self.view(interaction)
            self.assertIn("開始寫今天的日記", layout_text(view), "日記還沒寫完畫面就先回來")
            self.assertFalse(buttons_of(view)["console:ai:diary"].disabled, "不留在「處理中」")
            self.assertEqual(informed, [])
            started.set()
            await asyncio.gather(*spawned)
        llm.write_diary_now.assert_awaited_once_with()
        self.assertEqual(informed, [("ai_diary", "manual", "🖊️ 今天的日記寫好、發到日記頻道了。")], "結果私訊一行")
        self.assertNoNewMessages(interaction)

        interaction = await self.press("console:ai:persona")
        modal = interaction.response.send_modal.await_args.args[0]
        modal.target._value = "阿狗"
        modal.model._value = ""
        modal.save._values = ["yes"]
        submit = self.interaction()
        await modal.on_submit(submit)
        llm.start_persona_test.assert_awaited_once_with(submit, self.members[0], None, True)
        self.assertIn("persona agent 開始跑", layout_text(self.view(submit)))
        self.assertNoNewMessages(submit)
        modal.target._value = "米拉"
        submit = self.interaction()
        await modal.on_submit(submit)
        self.assertIn("好幾個人叫這個名字", layout_text(self.view(submit)))
        self.assertEqual(llm.start_persona_test.await_count, 1)

    async def test_ai_screen_starts_the_evening_round_and_shows_the_cog_reply(self):
        """「立即查證新詞」：叫 cog 開跑（背景跑、結果私訊由 cog 做），cog 回的那句（開始了或為什麼不跑）寫在標題下，
        畫面留在 AI、按鈕照樣能按。"""
        llm = SimpleNamespace(start_knowledge_evening=mock.AsyncMock(return_value="🔎 新詞查證開始了，做完會私訊你一行。"))
        self.cogs[admin_console.AI_COG] = llm
        self.assertEqual(buttons_of(self.view(await self.press("console:ai")))["console:ai:evening"].label,
                         "🔎 立即查證新詞")
        interaction = await self.press("console:ai:evening")
        llm.start_knowledge_evening.assert_awaited_once_with()
        view = self.view(interaction)
        text = layout_text(view)
        self.assertIn("## AI", text)
        self.assertIn("🔎 新詞查證開始了", text.split("\n")[2], "結果寫在標題下那一行")
        self.assertFalse(buttons_of(view)["console:ai:evening"].disabled, "不留在「處理中」")
        self.assertNoNewMessages(interaction)
        self.assertTrue(all(b.disabled for b in buttons_of(admin_console.render_ai(busy=True)).values()), "處理中全灰")

    async def test_the_console_in_dms_while_the_server_is_still_loading_asks_to_wait(self):
        # 剛連上、伺服器資料還沒到：私訊裡找不到服務的伺服器，不是「bot 不只在一個伺服器」
        self.bot.guilds = [SimpleNamespace(id=1, owner_id=None, unavailable=True)]
        interaction = self.interaction()
        await admin_console.send_console(interaction)
        self.assertEqual(discord_members.GUILD_LOADING, interaction.response.send_message.await_args.kwargs["content"])
        self.bot.guilds = [SimpleNamespace(id=1, owner_id=OWNER), SimpleNamespace(id=2, owner_id=OWNER)]
        again = self.interaction()
        await admin_console.send_console(again)
        self.assertEqual(discord_members.NO_HOME_GUILD, again.response.send_message.await_args.kwargs["content"])

    def test_the_claude_lines_mark_a_relaxed_cap_from_the_ledger(self):
        # 放寬與否照用量帳算好的 today.relaxed（跟擋下時講「今天的」同一個判斷），主控台不自己比上限
        def lines(person, relaxed):
            summary = admin_console.claude_usage.Summary(
                period_start=datetime(2026, 11, 1, tzinfo=admin_console.APP_TZ),
                period_end=datetime(2026, 12, 1, tzinfo=admin_console.APP_TZ), workspace_usd={}, by_feature=[],
                top_users=[], web_searches_today=admin_console.claude_usage.WebSearches(day=0, night=0),
                budget=admin_console.claude_usage.BudgetToday(
                    total_usd=200, spent_usd=0, days_left=3, sponsor_reserve_usd=0, nightly_usd=0, person_usd=person,
                    web_day_limit=10, web_night_limit=40, relaxed=relaxed))
            return admin_console.claude_usage_lines(summary, ClaudeBudget(person_usd=10))
        self.assertIn("每人上限 $48.50（這期最後幾天，放寬了）", lines(48.5, True))
        self.assertNotIn("放寬了", lines(12.0, False), "比設定的高、但用量帳沒算成放寬：不標")

    async def test_claude_screen_shows_the_ledger_and_sets_the_billing_day(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.object(admin_console.claude_usage, "BILLING_PATH", os.path.join(tmp, "billing.json")))
        summary = admin_console.claude_usage.Summary(
            period_start=datetime(2026, 11, 15, tzinfo=admin_console.APP_TZ),
            period_end=datetime(2026, 12, 15, tzinfo=admin_console.APP_TZ),
            workspace_usd={"sponsor": 3.5, "nightly": 1.25},
            by_feature=[("sponsor", "sponsor_chat", 2.0), ("sponsor", "askai_premium", 1.5), ("nightly", "nightly", 1.25),
                        ("sponsor", "claude_document", 0.3), ("sponsor", "model_trial", 0.000789)],
            top_users=[("111", 2.5)], web_searches_today=admin_console.claude_usage.WebSearches(day=3, night=1),
            budget=admin_console.claude_usage.BudgetToday(
                total_usd=200, spent_usd=4.75, days_left=13, sponsor_reserve_usd=20, nightly_usd=13.4, person_usd=10,
                web_day_limit=30, web_night_limit=120))
        ledger = SimpleNamespace(asummary=mock.AsyncMock(return_value=summary), budget_config=lambda **kw: ClaudeBudget())
        self.enterContext(mock.patch.object(admin_console.claude_usage, "get_ledger", lambda: ledger))
        interaction = await self.press("console:claude")
        view = self.view(interaction)
        text = layout_text(view)
        for expected in ("這期：11/15～12/14", "還能用 13 天", "總額度：已用 $4.75／$200（乾爹 $3.50、夜間 $1.25）",
                         "起點：乾爹 $150、夜間 $50（不是上限", "每人上限 $10.00；替乾爹留著 $20.00",
                         "夜間工作今天還能花 $13.40", "剩餘 $195.25",
                         "乾爹串 $2.00；/askai 高階 $1.50；夜間工作 $1.25；Claude 做檔 $0.30", "新版試答 $0.000789", "<@111> $2.50",
                         "今天 Claude 網搜：白天 3／30 次、夜間工作 1／120 次（基本 10、40 次"):
            self.assertIn(expected, text)
        self.assertNotIn("放寬了", text, "還沒到最後幾天，每人上限沒放寬")
        self.assertEqual([i for i in ids_of(view) if i],
                         ["console:updates", "console:claude:billing", "console:claude:panel", "console:claude", "console:home"])
        self.assertNoNewMessages(interaction)

        interaction = await self.press("console:claude:billing")
        modal = interaction.response.send_modal.await_args.args[0]
        self.assertIsInstance(modal, admin_console.BillingDayModal)
        modal.day._value = "15"
        submit = self.interaction()
        await modal.on_submit(submit)
        self.assertEqual(admin_console.claude_usage.billing_day(), 15)
        self.assertIn("結算日改成每月 15 號", layout_text(self.view(submit)))
        modal.day._value = "40"
        submit = self.interaction()
        await modal.on_submit(submit)
        self.assertEqual(admin_console.claude_usage.billing_day(), 15, "不對就不改")
        self.assertIn("不是 1 到 31", layout_text(self.view(submit)))

    async def test_paid_web_provider_and_unset_openai_period_are_visible_without_claude(self):
        usage = admin_console.claude_usage
        today = usage.BudgetToday(total_usd=200, spent_usd=1.5, days_left=0, sponsor_reserve_usd=198.5,
                                  nightly_usd=0, person_usd=10, web_day_limit=10, web_night_limit=0)
        summary = usage.Summary(*usage._UNSET_PERIOD, {"sponsor": 1.5}, [("sponsor", "web_fallback", 1.5)], [],
                                usage.WebSearches(day=3), today)
        ledger = SimpleNamespace(asummary=mock.AsyncMock(side_effect=[usage.LedgerError("offline"), summary]),
                                 budget_config=lambda **kw: ClaudeBudget())
        self.enterContext(mock.patch.object(usage, "get_ledger", lambda: ledger))
        sw = admin_console.switches.Switches(claude_mode="off", openai_mode="on", claude_web_fallback_mode="on")
        self.enterContext(mock.patch.object(admin_console.switches, "current", return_value=sw))
        with self.assertLogs(admin_console.logger, "WARNING"):
            text = layout_text(self.view(await self.press("console:claude")))
        for line in ("備援目前為 **OpenAI**", "Claude 用量帳讀不到", "尚未設定結算日，跨月不重置",
                     "付費網搜備援 $1.50", "今天 OpenAI 網搜：白天 3／10 次、夜間工作 0／0 次"):
            self.assertIn(line, text)
        self.assertEqual([mock.call(provider="claude"), mock.call(provider="openai")], ledger.asummary.await_args_list)

    async def test_reposting_the_sponsor_panel(self):
        ledger = SimpleNamespace(asummary=mock.AsyncMock(side_effect=admin_console.claude_usage.LedgerError("x")), settings=None)
        self.enterContext(mock.patch.object(admin_console.claude_usage, "get_ledger", lambda: ledger))
        config = {}
        self.enterContext(mock.patch.object(admin_console.ChannelConfig, "load_config", lambda *a, **k: dict(config)))
        with self.assertLogs(admin_console.logger, "WARNING"):
            interaction = await self.press("console:claude:panel")
        self.assertIn("乾爹功能模組沒有載入", layout_text(self.view(interaction)))
        posted = []

        async def post_panel(channel):
            posted.append(channel.id)
            return "已發面板與置頂的說明。"

        self.cogs["SponsorCommands"] = SimpleNamespace(post_panel=post_panel)
        with self.assertLogs(admin_console.logger, "WARNING"):
            interaction = await self.press("console:claude:panel")
        self.assertIn("還沒綁乾爹頻道", layout_text(self.view(interaction)))
        config["sponsor_channel_id"] = self.channels[0].id
        with self.assertLogs(admin_console.logger, "WARNING"):
            interaction = await self.press("console:claude:panel")
        self.assertIn("📌 已發面板與置頂的說明。", layout_text(self.view(interaction)))
        self.assertEqual([self.channels[0].id], posted)

        # 連線斷、逾時照實講在畫面上，不變成整個畫面的「操作失敗」；403 缺權限才講權限
        for error, expected in ((aiohttp.ClientConnectionError("reset"), "⚠️ 面板發送失敗，晚點再重發一次"),
                                (asyncio.TimeoutError(), "⚠️ 面板發送失敗，晚點再重發一次"),
                                (discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no"), "「發送訊息」的權限")):
            self.cogs["SponsorCommands"] = SimpleNamespace(post_panel=mock.AsyncMock(side_effect=error))
            with self.assertLogs(admin_console.logger, "WARNING"):
                interaction = await self.press("console:claude:panel")
            text = layout_text(self.view(interaction))
            self.assertIn(expected, text, repr(error))
            self.assertNotIn("操作失敗", text, repr(error))

    async def test_claude_screen_still_opens_when_the_ledger_cannot_be_read(self):
        def broken(**kwargs):
            raise admin_console.claude_usage.LedgerError("OperationalError: could not connect")

        ledger = SimpleNamespace(asummary=mock.AsyncMock(side_effect=broken), settings=None)
        self.enterContext(mock.patch.object(admin_console.claude_usage, "get_ledger", lambda: ledger))
        with self.assertLogs(admin_console.logger, "WARNING"):
            interaction = await self.press("console:claude")
        self.assertIn("用量帳讀不到：OperationalError", layout_text(self.view(interaction)))

    async def test_knowledge_comparisons_show_the_same_terms_and_why_they_differ(self):
        """先看決策不同的詞。用假紀錄按主控台翻頁，核對兩邊的解釋和原因，沒有退回鈕或另發訊息。"""
        from commands import personality_commands as pc
        from sys_settings.llm_settings import KnowledgeJobSettings

        cog = pc.PersonalityCommands(bot=None)
        self.cogs[admin_console.AI_COG] = cog
        online = dict(decision="write", model="線上甲", meaning="線上解釋", usage="群內用法", promote=True)
        local = dict(online=online, elapsed_seconds=13.7, decision="write", promote=True,
                     meaning="本地解釋", web=[dict(site="example.org", ok=True)])
        pairs = [dict(local, term="舊詞", decision="skip", promote=False, meaning="", skip_reason="同名的東西"),
                 dict(local, term="查不到", promote=False, reasons=["缺少佐證"]),
                 dict(local, term="其他", online=dict(online, decision="skip", promote=False, skip_reason="一般詞")),
                 dict(local, term="兩邊都過")]
        self.enterContext(mock.patch.object(pc.ambient_knowledge, "switched_off", return_value=False))
        records = mock.Mock(return_value=[dict(model="本地乙", detail=dict(items=pairs))])
        cog.knowledge_store = SimpleNamespace(comparison_runs=records)
        interaction = await self.press("console:ai:compare")
        self.assertNoNewMessages(interaction)
        view = self.view(interaction)
        records.assert_called_once_with()
        text = layout_text(view)
        for part in (f"4/{KnowledgeJobSettings().local_compare_target}", "決策不同 3", "僅本地通過 1", "僅線上通過 2",
                     "本地乙", "線上甲", "線上解釋", "群內用法", "本地解釋", "13.7 秒", "缺少佐證", "一般詞", "example.org"):
            self.assertIn(part, text)
        self.assertNotIn("兩邊都過", text)
        self.assertEqual([i for i in ids_of(view) if i],
                         ["console:ai:compare:0", "console:ai:compare:1", "console:ai", "console:home"])
        next_page = layout_text(self.view(await self.press("console:ai:compare:1")))
        self.assertIn("兩邊都過", next_page)
        self.assertIn("同名的東西", next_page)
        with mock.patch.object(admin_console, "KnowledgeJobSettings", return_value=SimpleNamespace(local_compare_target=4)):
            self.assertIn("已達試跑上限", layout_text(self.view(await self.press("console:ai:compare"))))

    async def test_knowledge_comparisons_handle_off_empty_error_and_long_results(self):
        """沒有紀錄與讀不到要能分辨，過長的模型回答也要留位置給另一邊。"""
        from commands import personality_commands as pc

        cog = pc.PersonalityCommands(bot=None)
        self.cogs[admin_console.AI_COG] = cog
        records = mock.Mock(return_value=[])
        cog.knowledge_store = SimpleNamespace(comparison_runs=records)
        with mock.patch.object(pc.ambient_knowledge, "switched_off", return_value=True):
            self.assertIn("關著", layout_text(self.view(await self.press("console:ai:compare"))))
        records.assert_not_called()
        self.enterContext(mock.patch.object(pc.ambient_knowledge, "switched_off", return_value=False))
        with mock.patch.object(pc.switches, "current", return_value=SimpleNamespace(knowledge_local_compare_mode="on")):
            view = self.view(await self.press("console:ai:compare"))
        self.assertIn("還沒有完成比對", layout_text(view))
        self.assertIn("0/", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["console:ai", "console:home"])
        answer = dict(decision="write", promote=False, meaning="**" * 1000, reasons=["@everyone " * 500])
        items = [dict(answer, term=term, online=answer) for term in ("甲詞", "乙詞")]
        records.return_value = [dict(model="本地", detail=dict(items=items))]
        text = layout_text(self.view(await self.press("console:ai:compare")))
        self.assertLessEqual(len(text), 4000)
        self.assertNotIn("@everyone", text)
        self.assertEqual(text.count("未通過核對"), 4)
        records.side_effect = pc.KnowledgeStoreError("讀取失敗")
        self.assertIn("讀不到", layout_text(self.view(await self.press("console:ai:compare"))))

    async def test_knowledge_screen_lists_this_weeks_promotions_and_reverts_one(self):
        """本週新升的：一條一顆退回（custom_id 帶詞義 id）、超過一頁才翻頁；退回後重列、回第一頁、結果寫在標題下。"""
        entries = [(100 + n, f"詞{n}", f"詞{n}（梗，11/2{n % 10} 23:10 升）：說明{n}") for n in range(1, 13)]
        llm = SimpleNamespace(knowledge_promoted=mock.AsyncMock(return_value=entries),
                              revert_knowledge=mock.AsyncMock(return_value="↩️ 退回了，下一則訊息起不會再帶這條解釋。"))
        self.cogs[admin_console.AI_COG] = llm
        interaction = await self.press("console:ai:knowledge")
        view = self.view(interaction)
        self.assertEqual([i for i in ids_of(view) if i],
                         [f"console:ai:revert:{100 + n}" for n in range(1, 11)]
                         + ["console:ai:knowledge:0", "console:ai:knowledge:1", "console:ai", "console:home"])
        self.assertIn("1. 詞1（梗，11/21 23:10 升）：說明1", layout_text(view))
        self.assertEqual(buttons_of(view)["console:ai:revert:101"].label, "退回 1. 詞1")
        self.assertTrue(buttons_of(view)["console:ai:knowledge:0"].disabled, "第一頁不能再往前")

        interaction = await self.press("console:ai:knowledge:1")
        view = self.view(interaction)
        self.assertIn("11. 詞11", layout_text(view))
        self.assertNotIn("1. 詞1（", layout_text(view))
        self.assertEqual(buttons_of(view)["console:ai:revert:112"].label, "退回 12. 詞12")

        interaction = await self.press("console:ai:revert:105")
        llm.revert_knowledge.assert_awaited_once_with(105)
        view = self.view(interaction)
        self.assertIn("↩️ 退回了", layout_text(view))
        self.assertIn("console:ai:revert:101", ids_of(view), "退回後回第一頁")
        self.assertNoNewMessages(interaction)

        llm.knowledge_promoted.return_value = entries[:3]
        view = self.view(await self.press("console:ai:knowledge"))
        self.assertNotIn("console:ai:knowledge:0", ids_of(view), "只有一頁不放翻頁")
        llm.knowledge_promoted.return_value = []
        self.assertIn("這週沒有新升的", layout_text(self.view(await self.press("console:ai:knowledge"))))
        llm.knowledge_promoted.return_value = "⚠️ 夜間資料庫讀不到（看 log）。"
        view = self.view(await self.press("console:ai:knowledge"))
        self.assertIn("夜間資料庫讀不到", layout_text(view), "cog 回的一句原樣顯示")
        self.assertEqual([i for i in ids_of(view) if i], ["console:ai", "console:home"])

    async def test_the_ai_cog_lists_and_reverts_through_the_store(self):
        """主控台叫的兩個方法：照近 7 天撈、整理成一行（跟白天帶進對話的同一個順序：解釋在前、群裡的用法在後）；
        退回只改狀態（群主手動）、改到才叫白天比對重讀。"""
        from datetime import datetime, timedelta, timezone
        from commands import personality_commands
        from llm.storage.knowledge_store import KnowledgeStoreError
        from sys_settings.time_settings import APP_TZ

        now = datetime(2026, 11, 26, 9, 0, tzinfo=APP_TZ)
        seen = {}

        def promoted_since(since):
            seen["since"] = since
            return [dict(sense_id=7, term="何意味", meaning="原意", group_usage="群裡拿來" + "很" * 300, category="meme",
                         author="claude", promoted_at=datetime(2026, 11, 25, 7, 10, tzinfo=timezone.utc)),
                    dict(sense_id=8, term="某角色", meaning="解" * 120, group_usage="用" * 120, category="name",
                         author="claude", promoted_at=datetime(2026, 11, 25, 7, 5, tzinfo=timezone.utc))]

        reverts = []
        store = SimpleNamespace(promoted_since=promoted_since,
                                set_sense_status=lambda sid, status, *, actor: reverts.append((sid, status, actor)) or True)
        cog = personality_commands.PersonalityCommands(bot=None)
        cog.knowledge_store = store
        self.enterContext(mock.patch.object(personality_commands.ambient_knowledge, "switched_off", return_value=False))
        entries = await cog.knowledge_promoted(now=now)
        self.assertEqual(seen["since"], now - timedelta(days=7))
        self.assertEqual([(e.sense_id, e.term) for e in entries], [(7, "何意味"), (8, "某角色")])
        head = "何意味（梗，11/25 15:10 升）："
        self.assertTrue(entries[0].line.startswith(head + "原意。群裡的用法：群裡拿來很"),
                        "資料庫回的時刻換成台灣時間；白天排最前面的解釋在前、用法接在後")
        whole = "原意。群裡的用法：群裡拿來" + "很" * 300
        self.assertEqual(whole[:personality_commands.KNOWLEDGE_LINE_CHARS] + "…", entries[0].line[len(head):], "長的截掉")
        self.assertTrue(entries[1].line.endswith("解" * 120 + "。群裡的用法：" + "用" * 120),
                        "解釋與用法都寫到各自的上限也看得完")

        with mock.patch.object(personality_commands.ambient_knowledge, "invalidate") as invalidate:
            self.assertIn("退回了", await cog.revert_knowledge(7))
            self.assertEqual(reverts, [(7, "reverted", "manual")])
            invalidate.assert_called_once_with([7])
            store.set_sense_status = lambda *a, **k: False
            self.assertIn("找不到", await cog.revert_knowledge(8))
            self.assertEqual(invalidate.call_count, 1, "沒改到不用重讀")

        def broken(*a, **k):
            raise KnowledgeStoreError("連不上")

        store.promoted_since = broken
        store.set_sense_status = broken
        with self.assertLogs(personality_commands.logger, "WARNING"):
            self.assertEqual("⚠️ 夜間資料庫讀不到（看 log）。", await cog.knowledge_promoted(now=now))
            self.assertIn("退回失敗", await cog.revert_knowledge(7))

    async def test_a_full_page_of_the_longest_entries_fits_one_message(self):
        """一頁十條、每條都長到被截、詞也很長：整則還在新版版面 4000 字以內，清單沒有被主控台再截一次。"""
        from datetime import datetime, timezone
        from commands import personality_commands
        from commands.admin_console import KNOWLEDGE_PAGE_SIZE, render_knowledge
        from sys_settings.time_settings import APP_TZ

        rows = [dict(sense_id=n, term=f"{n:02d}" + "詞" * 28, meaning="解" * 600, group_usage="用" * 600, category="name",
                     author="claude", promoted_at=datetime(2026, 11, 25, 7, 10, tzinfo=timezone.utc))
                for n in range(1, KNOWLEDGE_PAGE_SIZE + 3)]
        cog = personality_commands.PersonalityCommands(bot=None)
        cog.knowledge_store = SimpleNamespace(promoted_since=lambda since: rows)
        self.enterContext(mock.patch.object(personality_commands.ambient_knowledge, "switched_off", return_value=False))
        entries = await cog.knowledge_promoted(now=datetime(2026, 11, 26, 9, 0, tzinfo=APP_TZ))
        self.assertTrue(all(e.line.endswith("解…") for e in entries), "每條都截在上限")
        text = layout_text(render_knowledge(entries, notice="↩️ 退回了，下一則訊息起不會再帶這條解釋。"))
        self.assertNotIn("太長", text)
        self.assertIn(f"{KNOWLEDGE_PAGE_SIZE}. {KNOWLEDGE_PAGE_SIZE:02d}詞", text, "這一頁的十條都在")
        self.assertLessEqual(len(text), 4000)

    async def test_dry_run_lists_what_would_be_promoted_without_revert_buttons(self):
        from datetime import datetime, timedelta
        from commands import personality_commands
        from sys_settings.time_settings import APP_TZ

        now = datetime(2026, 11, 26, 9, 0, tzinfo=APP_TZ)
        items = [{"term": "何意味", "category": "meme", "meaning": "原意", "usage": "", "promote": True},
                 {"term": "沒過的", "category": "meme", "meaning": "x", "usage": "", "promote": False},
                 {"term": "有用法的", "category": "meme", "meaning": "原意", "usage": "群裡拿來自嘲", "promote": True}]
        runs = [{"mode": "dry_run", "started_at": now - timedelta(days=1), "detail": {"items": items}},
                {"mode": "on", "started_at": now, "detail": {"items": [dict(items[0], term="寫入模式的")]}}]
        store = SimpleNamespace(runs_since=lambda since, **kw: runs,
                                promoted_since=mock.Mock(side_effect=AssertionError("照跑不寫沒有新升的")))
        cog = personality_commands.PersonalityCommands(bot=None)
        cog.knowledge_store = store
        self.enterContext(mock.patch.object(personality_commands.ambient_knowledge, "switched_off", return_value=False))
        self.enterContext(mock.patch.object(personality_commands.switches, "current",
                                            return_value=SimpleNamespace(knowledge_mode="dry_run")))
        text = await cog.knowledge_promoted(now=now)
        self.assertIsInstance(text, str)
        self.assertIn("1. 何意味（梗，11/25 照跑不寫）：原意\n", text)
        self.assertIn("2. 有用法的（梗，11/25 照跑不寫）：原意。群裡的用法：群裡拿來自嘲", text, "解釋在前、用法在後")
        self.assertNotIn("沒過的", text)
        self.assertNotIn("寫入模式的", text)
        from commands.admin_console import render_knowledge
        view = render_knowledge(text, dry_run=True)
        self.assertIn("照跑不寫中", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["console:ai", "console:home"], "沒有退回鈕")

    async def test_switch_on_but_still_guarded_shows_the_dry_run_results(self):
        """開關是 on、開寫入的守門還在照跑不寫（照跑不寫的晚數還不夠）：這週沒有新升的，改列最近照跑不寫記下會升的，
        畫面說明也是照跑不寫。最近一輪已經寫入了，就照資料庫列（這週沒升就說沒有）。"""
        from datetime import datetime, timedelta
        from commands import personality_commands
        from sys_settings.time_settings import APP_TZ

        now = datetime(2026, 11, 26, 9, 0, tzinfo=APP_TZ)
        item = {"term": "何意味", "category": "meme", "meaning": "原意", "usage": "", "promote": True}
        runs = [{"mode": "dry_run", "started_at": now - timedelta(days=1), "detail": {"items": [item]}}]
        store = SimpleNamespace(runs_since=lambda since, **kw: runs, promoted_since=lambda since: [])
        cog = personality_commands.PersonalityCommands(bot=None)
        cog.knowledge_store = store
        self.enterContext(mock.patch.object(personality_commands.ambient_knowledge, "switched_off", return_value=False))
        self.enterContext(mock.patch.object(personality_commands.switches, "current",
                                            return_value=SimpleNamespace(knowledge_mode="on")))
        text = await cog.knowledge_promoted(now=now)
        self.assertIn("1. 何意味（梗，11/25 照跑不寫）：原意", text)
        self.assertTrue(getattr(text, "dry_run", False))
        runs.append({"mode": "on", "started_at": now, "detail": {"items": []}})
        self.assertEqual([], await cog.knowledge_promoted(now=now), "最近一輪寫入了：照資料庫列")

        self.cogs[admin_console.AI_COG] = SimpleNamespace(knowledge_promoted=mock.AsyncMock(
            return_value=personality_commands.WouldPromote("照跑不寫的結果（還沒寫進資料庫，所以沒有退回鈕）：\n1. 何意味")))
        view = self.view(await self.press("console:ai:knowledge"))
        self.assertIn("照跑不寫中", layout_text(view), "說明照清單本身換，不看開關")
        self.assertEqual([i for i in ids_of(view) if i], ["console:ai", "console:home"])

    async def test_the_ai_cog_does_not_touch_the_tables_while_switched_off(self):
        """開關都關著：清單與退回都不碰資料庫（碰了就會在正式庫建表），回一句說明。"""
        from commands import personality_commands
        cog = personality_commands.PersonalityCommands(bot=None)
        cog.knowledge_store = SimpleNamespace(promoted_since=mock.Mock(side_effect=AssertionError("不該讀")),
                                              set_sense_status=mock.Mock(side_effect=AssertionError("不該寫")))
        with mock.patch.object(personality_commands.ambient_knowledge, "switched_off", return_value=True):
            self.assertEqual(personality_commands.KNOWLEDGE_OFF, await cog.knowledge_promoted())
            self.assertEqual(personality_commands.KNOWLEDGE_OFF, await cog.revert_knowledge(7))

    def test_ai_cog_name_matches_the_real_cog(self):
        """日記與人格測試在 `commands.personality_commands`：主控台查的名字要對得上真的類別，方法也要在那上面；
        定義它的模組要登記在 `COMMAND_MODULES`，不然主控台只會回「模組沒有載入」（gate 只查清單上的字串找得到，
        不查該登記的有沒有登記）。清單用 AST 讀：import discord_bot 會設 log、讀環境變數。"""
        import ast
        from commands import llm_commands, personality_commands
        cog = personality_commands.PersonalityCommands
        self.assertEqual(admin_console.AI_COG, cog.__cog_name__)
        for name in ("write_diary_now", "start_persona_test", "run_diary", "run_persona_test", "knowledge_promoted",
                     "knowledge_comparisons", "revert_knowledge", "start_knowledge_evening"):
            self.assertTrue(hasattr(cog, name), name)
        self.assertFalse(hasattr(llm_commands.LLMCommands, "write_diary_now"))

        with open(os.path.join(SRC_DIR, "discord_bot.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        modules = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                       and any(isinstance(t, ast.Name) and t.id == "COMMAND_MODULES" for t in node.targets))
        self.assertIn(cog.__module__, modules, "主控台照名字找的 cog 要跟著 bot 載入")

    def test_cog_methods_the_console_calls_exist(self):
        """主控台用名字叫各 cog 的方法：改名就會變成按了沒反應，這裡釘住。"""
        from commands import article_commands, rollcall_commands
        for name in ("monitor_status_text", "api_test_report", "resend_result", "baha_sync_result"):
            self.assertTrue(hasattr(article_commands.ArticleCommands, name), name)
        self.assertTrue(hasattr(rollcall_commands.RollCallCommands, "deliver_admin_panel"))
        self.assertTrue(hasattr(management_commands.ManagementCommands, "open_roles"))
        self.assertTrue(hasattr(article_commands.ApiTestReport, "text"))
        import inspect
        from commands import personality_commands
        self.assertEqual(inspect.signature(personality_commands.PersonalityCommands.write_diary_now).return_annotation, str,
                         "主控台把回傳當結果一句私訊出去")

    # ── 幽靈點名 ──

    async def test_rollcall_delivers_the_dm_panel_and_reports_on_the_console(self):
        rollcall = SimpleNamespace(deliver_admin_panel=mock.AsyncMock(return_value="✅ 點名管理面板已私訊給你：https://x/9001"))
        self.cogs["RollCallCommands"] = rollcall
        interaction = await self.press("console:rollcall")
        rollcall.deliver_admin_panel.assert_awaited_once_with(interaction.user, self.guild)
        self.assertBusy(interaction, "正在把點名管理面板私訊給你")
        view = self.view(interaction)
        self.assertIn("https://x/9001", layout_text(view))
        self.assertFalse(buttons_of(view)["console:rollcall"].disabled, "做完按鈕要回來")
        self.assertNoNewMessages(interaction)

    # ── 交易看板 ──

    async def test_market_dashboard_and_one_supplier(self):
        shop = SimpleNamespace(dashboard=mock.AsyncMock(side_effect=[
            ("還沒結束 3 筆", [(21, "供應者甲"), (22, "供應者乙")]), ("📋 我的交易：2 筆還沒結束", [])]))
        self.cogs["ShopCommands"] = shop
        interaction = await self.press("console:market")
        self.assertBusy(interaction, "整理中")
        view = self.view(interaction)
        self.assertIn("還沒結束 3 筆", layout_text(view))
        self.assertIn("console:market:seller:21", buttons_of(view))
        self.assertIn("console:home", buttons_of(view))
        self.assertNoNewMessages(interaction)

        interaction = await self.press("console:market:seller:21")
        shop.dashboard.assert_awaited_with(21)
        view = self.view(interaction)
        self.assertIn("2 筆還沒結束", layout_text(view))
        self.assertIn("console:market", buttons_of(view))   # 回交易看板

    async def test_find_member_by_id_mention_or_name(self):
        with mock.patch.object(admin_console, "resolve_member", mock.AsyncMock(side_effect=lambda g, uid: g.get_member(uid))):
            self.assertIs(await admin_console.find_member(self.guild, "2"), self.members[1])
            self.assertIs(await admin_console.find_member(self.guild, "<@!1>"), self.members[0])
        self.assertIs(await admin_console.find_member(self.guild, "DOG"), self.members[0], "帳號名稱不分大小寫")
        self.assertIsNone(await admin_console.find_member(self.guild, "米拉"), "撞名回 None")
        self.assertIsNone(await admin_console.find_member(self.guild, ""))


class ModelUpdatesTests(ConsoleTestBase):
    """用假的版本清單和執行端，從群主看到的按鈕驗證送出的供應商、版本與已確認的價格快照。"""

    def setUp(self):
        super().setUp()
        from services import model_updates as updates

        self.rows = (
            updates.Row("a-2", "a-3", previous="a-1", sponsor=True, nightly=True, price="輸入 +5%", ready=True),
            updates.Row("b-2", "b-3", sponsor=True, nightly=True, price="持平", ready=True, automatic=True),
        )
        self.pages = {
            "claude": updates.Overview("claude", "smart", "a" * 16, self.rows),
            "openai": updates.Overview("openai", "manual", "b" * 16, (
                updates.Row("c-1", "c-2", sponsor=True, result="等待夜間金鑰", deferred=True),
            )),
        }
        self.snapshot = self.enterContext(mock.patch.object(updates, "snapshot", side_effect=self.pages.__getitem__))
        self.execute = self.enterContext(mock.patch.object(updates, "execute", new_callable=mock.AsyncMock, return_value="已處理"))
        self.enterContext(mock.patch.object(updates, "TRIAL_MAX_USD", 0.12))

    def button(self, view, label, n=0):
        return [cid for cid, btn in buttons_of(view).items() if btn.label == label and not btn.disabled][n]

    async def test_paid_actions_show_exact_prices_and_limit_before_confirming(self):
        view = self.view(await self.press("console:updates"))
        text = layout_text(view)
        for hint in ("Claude", "智慧更新", "乾爹 ✅", "夜間 ✅", "重新檢查免費", "US$0.12", "排程會自動試答"):
            self.assertIn(hint, text)
        for cid in buttons_of(view):
            self.assertLessEqual(len(cid), 100)
            self.assertRegex(cid, f"^{admin_console.CONSOLE_TEMPLATE}$")
        for label, n, model, limit in (("試答並上線", 0, "a-3", "0.12"), ("試答並上線", 1, "b-3", "0.12"),
                                       ("全部試答並上線", 0, "", "0.24")):
            with self.subTest(model=model):
                self.execute.reset_mock()
                review = self.view(await self.press(self.button(view, label, n)))
                text = layout_text(review)
                self.assertEqual("輸入 +5%" in text, model != "b-3")
                self.assertEqual("持平" in text, model != "a-3")
                self.assertIn(f"US${limit}", text)
                self.assertIn("也可能產生費用", text)
                await self.press(self.button(review, "取消"))
                self.execute.assert_not_awaited()
                interaction = await self.press(self.button(review, "確認付費試答並上線"))
                interaction.response.defer.assert_awaited_once()
                self.assertNoNewMessages(interaction)
                progress = interaction.edit_original_response.await_args_list[0].kwargs["view"]
                self.assertTrue(all(btn.disabled for btn in buttons_of(progress).values()))
                self.execute.assert_awaited_once_with(self.bot, "claude", "approve", "a" * 16, model)
                self.assertIn("已處理", layout_text(self.view(interaction)))

    async def test_foreign_stale_or_invalid_confirmation_never_starts_a_trial(self):
        view = self.view(await self.press("console:updates"))
        review = self.view(await self.press(self.button(view, "試答並上線")))
        confirm = self.button(review, "確認付費試答並上線")
        self.snapshot.reset_mock()
        await self.press(confirm, self.interaction(user_id=34))
        self.snapshot.assert_not_called()
        self.assertIn("畫面過期", layout_text(self.view(await self.press(confirm.rpartition(":")[0] + ":9"))))
        self.pages["claude"] = replace(self.pages["claude"], token="c" * 16, rows=self.rows[::-1])
        result = self.view(await self.press(confirm))
        self.assertIn("畫面過期", layout_text(result))
        self.assertIn("c" * 16, self.button(result, "試答並上線"))
        self.execute.assert_not_awaited()

    async def test_switch_provider_check_for_free_or_resume_only_that_candidate(self):
        view = self.view(await self.press("console:updates"))
        other = self.view(await self.press(self.button(view, "查看 OpenAI")))
        for hint in ("OpenAI", "已暫緩", "等待夜間金鑰", "夜間 未確認"):
            self.assertIn(hint, layout_text(other))
        self.assertFalse(any("試答" in b.label for b in buttons_of(other).values()))
        self.execute.assert_not_awaited()
        await self.press(self.button(other, "重新檢查"))
        await self.press(self.button(other, "恢復更新"))
        await self.press(self.button(view, "暫緩", 1))
        self.assertEqual(self.execute.await_args_list, [
            mock.call(self.bot, "openai", "refresh", "b" * 16, ""),
            mock.call(self.bot, "openai", "resume", "b" * 16, "c-2"),
            mock.call(self.bot, "claude", "defer", "a" * 16, "b-3"),
        ])

    async def test_rollback_uses_current_model_and_policy_changes_require_confirmation(self):
        view = self.view(await self.press("console:updates"))
        for label, title, op, model, hint in (
            ("回復至 a-1", "確認回復上一版", "rollback", "a-2", "`a-2` → `a-1`"),
            ("全自動", "確認改用全自動", "auto", "", "三倍以上仍需群主核准"),
            ("手動核准", "確認改用手動核准", "manual", "", "下次排程"),
        ):
            with self.subTest(label=label):
                self.execute.reset_mock()
                review = self.view(await self.press(self.button(view, label)))
                self.assertIn(hint, layout_text(review))
                self.execute.assert_not_awaited()
                await self.press(self.button(review, title))
                self.execute.assert_awaited_once_with(self.bot, "claude", op, "a" * 16, model)

    async def test_smart_policy_is_applied_to_the_selected_provider_and_the_display_is_refreshed(self):
        view = self.view(await self.press("console:updates:openai"))
        review = self.view(await self.press(self.button(view, "智慧更新")))
        self.assertIn("漲價需群主核准", layout_text(review))
        self.execute.assert_not_awaited()

        async def save(*args):
            self.pages["openai"] = replace(self.pages["openai"], mode="smart", token="d" * 16)
            return "已儲存"

        self.execute.side_effect = save
        result = self.view(await self.press(self.button(review, "確認改用智慧更新")))
        self.execute.assert_awaited_once_with(self.bot, "openai", "smart", "b" * 16, "")
        self.assertIn("已儲存", layout_text(result))
        self.assertIn("智慧更新", layout_text(result))
        self.assertIn("d" * 16, self.button(result, "手動核准"))

    async def test_disabled_provider_cannot_be_updated_even_from_an_old_button(self):
        view = self.view(await self.press("console:updates"))
        self.pages["claude"] = replace(self.pages["claude"], enabled=False)
        result = self.view(await self.press(self.button(view, "暫緩")))
        self.assertIn("已停用", layout_text(result))
        self.assertTrue(all(b.disabled for cid, b in buttons_of(result).items() if "claude_" in cid))
        self.assertIn("OpenAI", layout_text(self.view(await self.press("console:updates"))))
        self.execute.assert_not_awaited()

    def test_full_screen_fits_one_message(self):
        rows = tuple(replace(r, price="價" * 1200, result="錯" * 1200, previous=f"{i}-1") for i, r in enumerate(self.rows))
        view = admin_console.render_updates(replace(self.pages["claude"], rows=rows, note="字" * 1200), notice="字" * 1200)
        self.assertLessEqual(len(layout_text(view)), 4000)
        self.assertLessEqual(view._total_children, 40)
        assert_unique_ids(self, view)


class PersonaTestReplacedModelTests(unittest.IsolatedAsyncioTestCase):
    async def test_a_replaced_model_is_not_tested(self):
        """指定的模型已經從設定檔換下來：不跑（跑了會被轉給新的主模型，測不到它），回一句講明。"""
        from commands.personality_commands import PersonalityCommands
        from sys_settings import llm_settings
        retired = llm_settings.Replaced("old-main", "new-main", ("model",), 0.0)
        cog = SimpleNamespace(_track_task=mock.Mock())
        guild = SimpleNamespace(id=1)
        with mock.patch("commands.personality_commands.home_guild", return_value=guild), \
                mock.patch.object(llm_settings, "replaced_model", lambda name, path=None: retired if name == "old-main" else None), \
                mock.patch.object(asyncio, "create_task") as create_task:
            reply = await PersonalityCommands.start_persona_test(cog, SimpleNamespace(id=9), SimpleNamespace(id=7),
                                                                 model="old-main")
        self.assertIn("old-main 已經換下來", reply)
        self.assertIn("會被轉給 new-main", reply)
        create_task.assert_not_called()
        cog._track_task.assert_not_called()


class KnowledgeEveningTests(unittest.IsolatedAsyncioTestCase):
    """主控台「立即查證新詞」的 cog 本體：開關、總開關、排除清單、已有一輪在跑時直接回原因、不開跑；開跑時背景跑
    `run_evening`（不給時段結束）、做完私訊一行。`run_evening` 一律是替身（放在 setUp：改壞的程式也碰不到真的那輪）。"""

    def setUp(self):
        from commands import personality_commands
        from llm.ambient import ambient_knowledge
        from sys_settings.time_settings import APP_TZ
        self.pc, self.ak = personality_commands, ambient_knowledge
        self.at = datetime(2026, 12, 16, 15, 0, tzinfo=APP_TZ)
        self.outcome = ambient_knowledge.RoundOutcome("evening", "done", self.at, mode="on", usd=0.1234, left_over=2,
                                                      run_id=7)
        self.run_evening = self.enterContext(mock.patch.object(ambient_knowledge, "run_evening",
                                                               mock.AsyncMock(side_effect=lambda bot: self.outcome)))
        self.mode = SimpleNamespace(knowledge_mode="on")
        self.enterContext(mock.patch.object(personality_commands.switches, "current", side_effect=lambda: self.mode))
        self.ready = self.enterContext(mock.patch("services.llm_service.claude_ready_kind",
                                                         return_value=None))
        self.collecting = self.enterContext(mock.patch.object(ambient_knowledge, "collecting", return_value=set()))
        self.informed = []
        self.enterContext(mock.patch.object(personality_commands.owner_alerts, "inform",
                                            side_effect=lambda *a: self.informed.append(a)))
        self.spawned = []

        def fake_spawn(coro, *, name):
            task = asyncio.ensure_future(coro)
            self.spawned.append(task)
            return task
        self.enterContext(mock.patch.object(personality_commands, "spawn", fake_spawn))
        self.rows = [{"id": 6, "candidates": 99, "checked": 99, "written": 99, "detail": {}},
                     {"id": 7, "candidates": 5, "checked": 4, "written": 3, "detail": {"mode_note": None, "items": []}}]
        self.since = []

        def runs_since(since, *, kinds, detail):
            self.since.append((since, kinds, detail))
            return self.rows
        self.cog = personality_commands.PersonalityCommands(bot=SimpleNamespace(name="bot"))
        self.cog.knowledge_store = SimpleNamespace(runs_since=runs_since)

    async def finish(self) -> str:
        """等背景那輪跑完，回私訊的那一行（種類與 key 一起核對）。"""
        await asyncio.gather(*self.spawned)
        self.assertEqual(1, len(self.informed), "做完私訊一行")
        kind, key, line = self.informed[-1]
        self.assertEqual((kind, key), (self.ak.ALERT_KIND, "manual_evening"), "跟晚上那輪失敗的警報（evening）分開")
        return line

    async def test_switches_and_missing_exclusions_refuse_without_starting(self):
        for setup, expected in ((lambda: setattr(self.mode, "knowledge_mode", "off"), "knowledge_mode 關著"),
                                (lambda: setattr(self.ready, "return_value", "claude_off"), "claude_mode 關著"),
                                (lambda: setattr(self.collecting, "return_value", None), "還沒設夜間不讀的頻道")):
            self.mode.knowledge_mode, self.ready.return_value, self.collecting.return_value = "dry_run", None, set()
            setup()
            self.assertIn(expected, await self.cog.start_knowledge_evening())
        self.assertEqual([], self.spawned, "擋下的都沒開跑")
        self.run_evening.assert_not_awaited()

    async def test_a_running_round_or_a_second_press_is_refused(self):
        """排程那輪（或早上、本地補寫）正在跑：不排隊；自己剛開跑的那輪還沒做完，再按一次也一樣。"""
        async with self.ak._ROUND_LOCK:
            self.assertIn("已經有一輪在跑", await self.cog.start_knowledge_evening())
        self.assertEqual([], self.spawned)

        gate = asyncio.Event()

        async def slow(bot):
            await gate.wait()
            return self.outcome
        self.run_evening.side_effect = slow
        self.assertIn("開始了", await self.cog.start_knowledge_evening())
        self.assertIn("已經有一輪在跑", await self.cog.start_knowledge_evening())
        self.assertEqual(1, len(self.spawned), "連按兩次只跑一輪")
        gate.set()
        await self.finish()
        self.assertIn("開始了", await self.cog.start_knowledge_evening(), "做完之後可以再跑")
        await asyncio.gather(*self.spawned)

    async def test_it_runs_the_scheduled_round_in_the_background_and_reports_one_line(self):
        reply = await self.cog.start_knowledge_evening()
        self.assertIn("開始了", reply)
        self.assertIn("今天夜間的額度", reply)
        line = await self.finish()
        self.run_evening.assert_awaited_once_with(self.cog.bot)   # 不給 deadline：手動跑由它自己從現在起算
        self.assertEqual("🔎 新詞查證（手動）做完：寫入、挑了 5 個詞、查完 4 個、寫成可信 3 個、留到下一晚 2 個、"
                         "花 $0.12", line, "數字讀那一輪自己那一列")
        since, kinds, detail = self.since[-1]
        self.assertLessEqual(since, self.at, "照那一輪開始的時刻往前找")
        self.assertEqual((kinds, detail), (("evening",), True))

        self.informed.clear()
        self.outcome.mode, self.outcome.note = "dry_run", "時段快結束了，2 個詞留到下一晚"
        self.rows[1]["detail"] = {"mode_note": "照跑不寫才做完 1 晚（要 3 晚才寫入）",
                                  "items": [{"promote": True}, {"promote": False}, {"promote": True}]}
        await self.cog.start_knowledge_evening()
        line = await self.finish()
        self.assertIn("照跑不寫（照跑不寫才做完 1 晚（要 3 晚才寫入））", line)
        self.assertIn("會升 2 個（沒寫進資料庫）", line)
        self.assertNotIn("寫成可信", line, "照跑不寫沒寫進資料庫")
        self.assertTrue(line.endswith("｜時段快結束了，2 個詞留到下一晚"), line)

    async def test_skipped_failed_and_broken_rounds_say_why(self):
        from llm.storage.knowledge_store import KnowledgeStoreError
        self.outcome = self.ak.RoundOutcome("evening", "skipped", self.at, note="線上模型的總開關關著")
        await self.cog.start_knowledge_evening()
        self.assertEqual("🔎 新詞查證（手動）沒跑：線上模型的總開關關著", await self.finish())

        self.informed.clear()
        self.outcome = self.ak.RoundOutcome("evening", "failed", self.at, mode="on", failure="hermes_down",
                                            note="1／1 批失敗（hermes_down）", usd=0.5, left_over=3, run_id=7)
        await self.cog.start_knowledge_evening()
        line = await self.finish()
        self.assertTrue(line.startswith("⚠️ 新詞查證（手動）失敗（hermes_down）：1／1 批失敗（hermes_down）｜"), line)
        self.assertIn("留到下一晚 3 個、花 $0.50", line)

        self.informed.clear()

        def unreadable(*a, **k):
            raise KnowledgeStoreError("連不上")
        self.cog.knowledge_store.runs_since = unreadable
        with self.assertLogs(self.pc.logger, "WARNING"):
            await self.cog.start_knowledge_evening()
            line = await self.finish()
        self.assertIn("查了幾個詞讀不到", line, "執行紀錄讀不到：結果照講，只是少了數字")
        self.assertIn("花 $0.50", line)

        self.informed.clear()
        self.run_evening.side_effect = RuntimeError("寫不進執行紀錄")
        with self.assertLogs(self.pc.logger, "ERROR"):
            await self.cog.start_knowledge_evening()
            line = await self.finish()
        self.assertIn("出錯：RuntimeError", line, "開跑前就壞了也要私訊一行")


class GuildsScreenTests(ConsoleTestBase):
    """別人的伺服器：清單畫在主控台那一則上，「留著」「退出」和私訊上的按鈕是同一份處置（用真的 OwnerAlertCommands）。"""

    def setUp(self):
        super().setUp()
        from commands import owner_alert_commands as oac
        self.oac = oac
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        patcher = mock.patch.object(oac, "GUILD_ACCESS_FILE", os.path.join(tmp.name, "guild_access.json"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.guild.owner_id = OWNER
        self.bot.get_guild = lambda gid: next((g for g in self.bot.guilds if g.id == gid), None)
        self.cog = oac.OwnerAlertCommands(self.bot)
        self.cogs["OwnerAlertCommands"] = self.cog

    def foreign(self, gid, name, *, count=4):
        owner = SimpleNamespace(id=7, name="the_owner", display_name="擁有者")
        guild = SimpleNamespace(id=gid, name=name, owner_id=7, member_count=count, members=[owner],
                                get_member=lambda uid: owner if uid == 7 else None, leave=mock.AsyncMock())
        self.bot.guilds.append(guild)
        return guild

    def records(self):
        return self.oac._guild_records()

    async def test_lists_other_peoples_servers_with_the_undecided_first(self):
        self.foreign(901, "Alpha 小站", count=12)
        self.foreign(900, "別人的伺服器")
        await self.cog.decide_guild_access("keep", 901)
        interaction = await self.press("console:guilds")
        view = self.view(interaction)
        text = layout_text(view)
        self.assertIn("共 2 個，還沒決定 1 個", text)
        self.assertNotIn("觀星台", text, "群主自己的伺服器不列")
        self.assertLess(text.index("別人的伺服器"), text.index("Alpha 小站"), "還沒決定的排前面，不照名稱")
        # 名稱是對方取的：markdown 符號跳脫（底線不跳脫會變斜體）
        for part in ("（900）", "擁有者 the\\_owner（7）", "4 人", "🟡 還沒決定", "12 人", "📌 留著"):
            self.assertIn(part, text)
        buttons = buttons_of(view)
        self.assertFalse(buttons["console:guilds:keep:900"].disabled)
        self.assertFalse(buttons["console:guilds:leave:900"].disabled)
        self.assertTrue(buttons["console:guilds:keep:901"].disabled, "已經留著的「留著」灰掉")
        self.assertFalse(buttons["console:guilds:leave:901"].disabled, "留著之後照樣能退出")
        self.assertIn("console:home", buttons)
        self.assertNotIn("console:guilds:page:0", buttons, "一頁放得下就不放翻頁")
        self.assertLessEqual(view._total_children, 40)
        self.assertNoNewMessages(interaction)

    async def test_nothing_to_list(self):
        view = self.view(await self.press("console:guilds"))
        self.assertIn("沒有：機器人只在群主自己的伺服器裡", layout_text(view))
        self.assertEqual({"console:guilds", "console:home"}, set(buttons_of(view)))

    async def test_keep_shows_busy_then_records_the_same_decision_as_the_dm(self):
        target = self.foreign(900, "別人的伺服器")
        interaction = await self.press("console:guilds:keep:900")
        self.assertBusy(interaction, "⏳ 正在留著「別人的伺服器」")
        view = self.view(interaction)
        self.assertIn("已留著「別人的伺服器」", layout_text(view).split("\n")[2], "結果寫在標題下那一行")
        self.assertEqual(self.records()["900"]["state"], self.oac.GUILD_KEPT, "和私訊上按「留著」寫的是同一份紀錄")
        target.leave.assert_not_awaited()
        self.assertIn("📌 留著", layout_text(view))
        self.assertTrue(buttons_of(view)["console:guilds:keep:900"].disabled)
        # 重啟後不再私訊問這個伺服器：主控台寫的處置就是私訊那邊讀的那份
        restarted = self.oac.OwnerAlertCommands(self.bot)
        with mock.patch.object(restarted, "notify_foreign_guild", mock.AsyncMock()) as notify:
            await restarted.on_ready()
        notify.assert_not_awaited()
        self.assertNoNewMessages(interaction)

    async def test_leave_leaves_and_the_server_drops_off_the_list(self):
        target = self.foreign(900, "別人的伺服器")
        self.foreign(901, "還在的")
        interaction = await self.press("console:guilds:leave:900")
        self.assertBusy(interaction, "⏳ 正在退出「別人的伺服器」")
        target.leave.assert_awaited_once()
        view = self.view(interaction)
        self.assertIn("已退出「別人的伺服器」", layout_text(view))
        self.assertNotIn("console:guilds:leave:900", buttons_of(view), "Discord 的離開事件還沒到也不再列")
        self.assertIn("console:guilds:leave:901", buttons_of(view))

    async def test_names_in_the_busy_and_result_lines_are_escaped(self):
        """伺服器名稱是對方取的：清單、「處理中」那行、結果那行都跳脫 markdown，不會畫成連結、暴雷或粗體。"""
        name = "[重新偵測](https://example.com) ||藏|| **粗**"
        escaped = r"\[重新偵測](https://example.com) \|\|藏\|\| \*\*粗\*\*"
        self.foreign(900, name)
        self.foreign(901, name)
        for action, gid, busy, done in (("keep", 900, "⏳ 正在留著", "已留著"), ("leave", 901, "⏳ 正在退出", "已退出")):
            interaction = await self.press(f"console:guilds:{action}:{gid}")
            self.assertBusy(interaction, f"{busy}「{escaped}」")
            text = layout_text(self.view(interaction))
            self.assertIn(f"{done}「{escaped}」", text)
            self.assertNotIn("||藏||", text)

    def test_the_footnote_says_what_the_dm_says(self):
        """說明跟私訊同一份：機器人在那邊做什麼、留著與退出各是什麼。"""
        from utils.discord_members import FOREIGN_GUILD, FOREIGN_GUILD_IDLE, GUILD_ACCESS_CHOICES

        text = layout_text(admin_console.render_guilds([]))
        self.assertIn(FOREIGN_GUILD, text, "指令實際回的那句")
        self.assertIn(FOREIGN_GUILD_IDLE, text)
        self.assertIn(GUILD_ACCESS_CHOICES, text)

    async def test_the_owners_own_server_is_never_left_from_the_console(self):
        self.guild.leave = mock.AsyncMock()
        view = self.view(await self.press("console:guilds:leave:1"))
        self.guild.leave.assert_not_awaited()
        self.assertIn("這是群主自己的伺服器，不會退出", layout_text(view))

    async def test_only_the_owner_can_decide(self):
        target = self.foreign(900, "別人的伺服器")
        for custom_id in ("console:guilds", "console:guilds:keep:900", "console:guilds:leave:900"):
            stranger = await self.press(custom_id, self.interaction(user_id=7))
            self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
            stranger.response.edit_message.assert_not_awaited()
        target.leave.assert_not_awaited()
        self.assertEqual({}, self.records())

    async def test_more_servers_than_a_page_are_paged_without_losing_any(self):
        for n in range(12):
            self.foreign(900 + n, f"伺服器{n:02d}")
        for n in (0, 1, 2):
            await self.cog.decide_guild_access("keep", 900 + n)
        seen = []
        for page in range(4):
            view = self.view(await self.press(f"console:guilds:page:{page}"))
            self.assertLessEqual(view._total_children, 40)
            self.assertLessEqual(view.content_length(), 4000)
            text = layout_text(view)
            shown = [int(cid.rsplit(":", 1)[1]) for cid in buttons_of(view) if cid.startswith("console:guilds:leave:")]
            self.assertLessEqual(len(shown), admin_console.GUILDS_PAGE_SIZE)
            if page < 3:
                seen += shown
                self.assertIn(f"第 {page + 1}／3 頁", text)
            else:
                self.assertIn("第 3／3 頁", text, "頁碼超過夾回最後一頁")
        self.assertEqual(seen, [903 + n for n in range(9)] + [900, 901, 902], "一個不漏不重、還沒決定的在前")
        # 在第二頁的伺服器按留著：處理中停在它那一頁，做完回第一頁
        interaction = await self.press("console:guilds:keep:911")
        busy = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIn("console:guilds:leave:911", buttons_of(busy))
        self.assertIn("第 2／3 頁", layout_text(busy))
        self.assertIn("第 1／3 頁", layout_text(self.view(interaction)))

    async def test_a_failing_decision_restores_the_console(self):
        self.foreign(900, "別人的伺服器")
        with mock.patch.object(self.cog, "decide_guild_access", mock.AsyncMock(side_effect=RuntimeError("壞了"))), \
                self.assertLogs("commands.admin_console", "ERROR"):
            interaction = await self.press("console:guilds:leave:900")
        text = layout_text(self.view(interaction))
        self.assertIn("伺服器管理", text)
        self.assertIn("操作失敗", text)

    def test_the_cog_name_matches_the_real_cog(self):
        self.assertEqual(admin_console._GUILDS_COG, self.oac.OwnerAlertCommands.__cog_name__)


class ModelsScreenTests(ConsoleTestBase):
    """「模型」畫面：先切讀取中再畫；角色、格子、顯示卡、每顆一行；選單只列可以常駐的（加勾著但不能常駐的）；
    送出＝背景開始做、畫面回「開始了」、控制項灰著；操作中再按回「還在做」。"""

    def setUp(self):
        super().setUp()
        from llm.client.http_client import AvailableModel, BackendInventory, GpuMemory, LoadedModel
        from services.model_residency import ModelsScreen
        from sys_settings.llm_settings import LLMRuntimeConfig
        # 假的後端：Main、OCR 載著（OCR 釘了）；Gone 勾了常駐、清單上已經沒有；Small 是換入用的；Voice 是認不得的類型
        cfg = LLMRuntimeConfig.model_validate({
            "backend": "lemonade", "model": "Main", "ambient_model": "Main", "embed_model": "Emb", "ocr_model": "OCR",
            "moderation_model": "user.Small", "rerank_model": "RR",
            "backends": {"lemonade": {"swap_in_models": ["user.Small"], "resident_models": ["OCR", "Gone"]}}})
        listed = {n: AvailableModel(n, t, (), size) for n, t, size in (
            ("Main", "llm", 32.5), ("OCR", "llm", 2.1), ("Emb", "embedding", 0.6), ("Small", "llm", 4.4),
            ("Gemma", "llm", 14.4), ("Voice", "tts", 1.0))}
        inventory = BackendInventory(
            loaded={"Main": LoadedModel("Main", "llm", 11, False, True, True), "OCR": LoadedModel("OCR", "llm", 12, True, True, True)},
            max_models={"llm": 2, "embedding": 2}, gpus=(GpuMemory("a", "c", 13.4, 15.9), GpuMemory("b", "c", 12.5, 15.9)),
            available=listed)
        self.data = ModelsScreen(cfg, inventory, ("OCR", "Gone"), {"OCR": {"gpus": {"a": 0.0, "b": 2.4}}}, None, None)
        self.started = []

        def start(kind, **args):
            self.started.append((kind, args))
            return True, "⏳ 開始改常駐模型"
        self.cog = SimpleNamespace(residency=object(), residency_screen=mock.AsyncMock(side_effect=lambda: self.data),
                                   start_residency_op=start, resume_residency=mock.AsyncMock(return_value="✅ 已解除停用"))
        self.cogs["OwnerAlertCommands"] = self.cog

    async def test_the_main_menu_and_the_status_panel_lead_here_under_the_same_name(self):
        self.assertIn(("models", "模型"), [(screen, title) for screen, title, _, _ in admin_console.ACTIONS])
        from commands import admin_status
        from utils import owner_alerts
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        panel = await admin_status.render_status()
        self.assertIn("console:models", ids_of(panel))
        self.assertLessEqual(panel._total_children, 40)

    async def test_the_screen_reads_lemonade_first_then_lists_every_model(self):
        interaction = await self.press("console:models")
        self.assertIn("讀取 Lemonade", layout_text(interaction.response.edit_message.await_args.kwargs["view"]))
        view = self.view(interaction)
        text = layout_text(view)
        self.assertIn("主模型：Main（插話、人格跟主模型）", text)
        self.assertIn("讀字：OCR", text)
        self.assertIn("對話 2/2：Main、OCR📌", text)
        self.assertIn("第 1 張 13.4／15.9 GiB（剩 2.5）", text)
        self.assertIn("☑ **OCR**", text)
        self.assertIn("佔 0.0＋2.4 GiB（量過）", text)
        self.assertIn("☐ **Gemma**", text)
        self.assertIn("檔案 14.4 GB（沒量過）", text)
        self.assertIn("換入用（用時才換進來），不能常駐", text)
        self.assertIn("☑ **Gone**", text)
        self.assertIn("Lemonade 清單上沒有", text)
        [select] = [getattr(c, "item", c) for c in view.walk_children() if isinstance(getattr(c, "item", c), discord.ui.Select)]
        self.assertEqual("models:pick:0", select.custom_id)
        values = {o.value: o for o in select.options}
        self.assertNotIn("Small", values, "沒勾的換入用不列成選項")
        self.assertNotIn("Voice", values, "類型不認得、沒勾的不列")
        self.assertIn("Gone", values, "勾著但不能常駐的列出來，群主才取消得了")
        self.assertEqual("不能常駐，取消勾選", values["Gone"].description)
        self.assertTrue(values["OCR"].default)
        self.assertFalse(values["Gemma"].default)
        self.assertIn("要先換角色才能取消", values["Main"].description)
        self.assertEqual(0, select.min_values)
        self.assertIn("**Emb**　向量　", text)
        self.assertNotIn("向量・向量", text, "角色跟類型同名只寫一次")

    async def test_a_loaded_model_with_other_options_says_checking_reloads_it(self):
        from llm.client.http_client import LoadedModel
        cfg = self.data.config.model_copy(deep=True)
        cfg.backends["lemonade"].model_load_options["Gemma"] = {"ctx_size": 8192}
        inventory = self.data.inventory
        loaded = dict(inventory.loaded, Gemma=LoadedModel("Gemma", "llm", 13, False, True, True, {"ctx_size": 4096}))
        # ModelsScreen 是凍結的：複製一份、換掉這兩欄
        self.data = self.data.__class__(**{**self.data.__dict__, "config": cfg,
                                           "inventory": inventory.__class__(**{**inventory.__dict__, "loaded": loaded})})
        view = self.view(await self.press("console:models"))
        [select] = [getattr(c, "item", c) for c in view.walk_children() if isinstance(getattr(c, "item", c), discord.ui.Select)]
        self.assertIn("照設定檔的參數重載", {o.value: o for o in select.options}["Gemma"].description)

    async def test_submitting_the_select_starts_in_the_background_and_greys_the_controls(self):
        interaction = self.interaction()
        options = [discord.SelectOption(label=n, value=n) for n in ("Main", "OCR", "Gemma")]
        await admin_console.models_pick(interaction, 0, [o.value for o in options], ["Main", "Gemma"])
        self.assertEqual([("apply", {"page_models": ["Main", "OCR", "Gemma"], "picked": ["Main", "Gemma"]})], self.started)
        first = layout_text(interaction.response.edit_message.await_args.kwargs["view"])
        self.assertIn("讀取 Lemonade", first, "先回應（三秒內），再讀 Lemonade")
        self.assertIn("開始改常駐模型", first)
        self.data = self.data.__class__(**{**self.data.__dict__, "busy": "正在改常駐模型（12:00 開始；做完會私訊你）"})
        interaction = self.interaction()
        await admin_console.models_pick(interaction, 0, ["OCR"], [])
        view = self.view(interaction)
        self.assertIn("⏳ 正在改常駐模型", layout_text(view))
        [select] = [getattr(c, "item", c) for c in view.walk_children() if isinstance(getattr(c, "item", c), discord.ui.Select)]
        self.assertTrue(select.disabled, "操作中選單灰著")

    async def test_a_page_without_options_is_reported_stale(self):
        interaction = self.interaction()
        await admin_console.models_pick(interaction, 0, [], [])
        self.assertEqual([], self.started)
        self.assertIn("畫面過期", layout_text(self.view(interaction)))

    async def test_resume_button_only_when_stopped(self):
        view = self.view(await self.press("console:models"))
        self.assertNotIn("console:models:resume", ids_of(view))
        self.data = self.data.__class__(**{**self.data.__dict__, "stopped": "載不進來"})
        interaction = await self.press("console:models:resume")
        view = self.view(interaction)
        self.assertIn("✅ 已解除停用", layout_text(view))
        self.cog.resume_residency.assert_awaited_once()

    async def test_the_roles_screen_has_four_menus_and_no_embedding_menu(self):
        view = self.view(await self.press("console:models:roles"))
        text = layout_text(view)
        self.assertIn("向量：Emb（這裡不換", text)
        selects = {getattr(c, "item", c).custom_id: getattr(c, "item", c) for c in view.walk_children()
                   if isinstance(getattr(c, "item", c), discord.ui.Select)}
        self.assertEqual({"models:role:main", "models:role:ocr", "models:role:rerank", "models:role:moderation"} & set(selects),
                         {"models:role:main", "models:role:ocr", "models:role:moderation"}, "沒有重排模型可選時不放空選單")
        main = {o.value: o for o in selects["models:role:main"].options}
        self.assertTrue(main["Main"].default, "現在的那顆預設選起")
        self.assertNotIn("Small", main, "換入用的不能當主模型")
        self.assertNotIn("OCR", main, "讀字模型不能當主模型")
        self.assertIn("Small（換入用）", text)
        ocr = {o.value: o for o in selects["models:role:ocr"].options}
        self.assertIn("-", ocr, "可以選不用讀字模型")
        self.assertNotIn("Gemma", ocr, "沒標看圖的不列")
        self.assertLessEqual(view._total_children, 40)

    async def test_picking_the_same_model_says_nothing_changed_and_another_shows_the_plan(self):
        from services.model_residency import RolePlan
        plan = RolePlan("main", "Main", "Gemma", lines=["model：Main → Gemma"], warns=["⚠️ Gemma 沒登記思考強度"],
                        steps="拿顯示卡 → …")
        self.cog.role_plan = mock.AsyncMock(return_value=plan)
        interaction = self.interaction()
        await admin_console.models_role_picked(interaction, "main", "Main")
        self.assertIn("沒有變", layout_text(self.view(interaction)))
        interaction = self.interaction()
        await admin_console.models_role_picked(interaction, "main", "Gemma")
        self.assertIn("讀取 Lemonade", layout_text(interaction.response.edit_message.await_args.kwargs["view"]),
                      "先回應（三秒內），再讀 Lemonade")
        view = self.view(interaction)
        text = layout_text(view)
        self.assertIn("model：Main → Gemma", text)
        self.assertIn("⚠️ Gemma 沒登記思考強度", text)
        from services.model_residency import digest
        self.assertIn(f"models:do:main:{digest('Gemma')}:{digest('Main')}", ids_of(view))
        blocked = RolePlan("main", "Main", "Gemma", blocks=["Gemma 現在是讀字模型"])
        self.cog.role_plan = mock.AsyncMock(return_value=blocked)
        interaction = self.interaction()
        await admin_console.models_role_picked(interaction, "main", "Gemma")
        view = self.view(interaction)
        self.assertIn("⛔ Gemma 現在是讀字模型", layout_text(view))
        self.assertFalse([i for i in ids_of(view) if i and i.startswith("models:do:")], "有 ⛔ 不放確定")

    async def test_confirming_starts_in_the_background_and_a_stale_screen_is_refused(self):
        from services.model_residency import digest
        interaction = self.interaction()
        await admin_console.models_op(interaction, "main", digest("Gemma"), digest("Main"))
        self.assertEqual([("switch", {"role": "main", "new": "Gemma", "expect_old": "Main"})], self.started)
        self.assertIn("讀取 Lemonade", layout_text(interaction.response.edit_message.await_args.kwargs["view"]),
                      "先回應（三秒內），再讀 Lemonade")
        self.assertIn("開始", layout_text(self.view(interaction)))
        interaction = self.interaction()
        await admin_console.models_op(interaction, "main", digest("Gemma"), digest("Tiny"))
        self.assertIn("畫面過期", layout_text(self.view(interaction)))
        self.assertEqual(1, len(self.started))

    def test_the_select_custom_id_round_trips(self):
        select = admin_console.ResidencySelect(3, options=[discord.SelectOption(label="a", value="a")])
        self.assertEqual("models:pick:3", select.item.custom_id)
        self.assertEqual("3", admin_console.ResidencySelect.__discord_ui_compiled_template__.fullmatch("models:pick:3")["page"])
        self.assertIsNone(admin_console.ConsoleButton.__discord_ui_compiled_template__.fullmatch("models:pick:3"))
        from services.model_residency import digest
        op = admin_console.ModelOpButton("ocr", digest("A"), "-")
        m = admin_console.ModelOpButton.__discord_ui_compiled_template__.fullmatch(op.item.custom_id)
        self.assertEqual(("ocr", digest("A"), "-"), (m["role"], m["new"], m["old"]))
        role = admin_console.ModelRoleSelect("moderation", options=[discord.SelectOption(label="a", value="a")])
        self.assertEqual("models:role:moderation", role.item.custom_id)
        templates = [admin_console.ResidencySelect, admin_console.ModelRoleSelect, admin_console.ModelOpButton,
                     admin_console.ConsoleButton]
        for custom_id in ("models:pick:3", "models:role:main", op.item.custom_id, "console:models:roles"):
            hits = [t for t in templates if t.__discord_ui_compiled_template__.fullmatch(custom_id)]
            self.assertEqual(1, len(hits), f"{custom_id} 只認得一種")


class RolesScreenTests(ConsoleTestBase):
    """角色管理畫在主控台那一則上：列現況、勾選畫面分頁多選、寫 role_mapping。"""

    def setUp(self):
        super().setUp()
        self.roles.extend(role(10 + i, f"身分組{i:02d}", 10 + i) for i in range(30))
        self.config = FakeConfig({"role_mapping": {"Trader": [5], "Moderator": [0]}})
        patcher = mock.patch.object(management_commands, "ChannelConfig", self.config)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cog = management_commands.ManagementCommands(self.bot, intro_profile_service=mock.Mock())
        self.cogs["ManagementCommands"] = self.cog

    async def press_role(self, custom_id, interaction=None):
        interaction = interaction or self.interaction()
        if custom_id.startswith("roles:sel:"):
            raise AssertionError("選單用 select_of 拿")
        m = re.fullmatch(management_commands.ROLE_TEMPLATE, custom_id)
        self.assertIsNotNone(m, custom_id)
        await management_commands.RoleButton(m["action"], m["kind"], m["mode"], m["page"], label="x").callback(interaction)
        return interaction

    async def test_home_lists_the_mapping_and_opens_from_the_console(self):
        interaction = await self.press("console:roles")
        view = self.view(interaction)
        text = layout_text(view)
        self.assertIn("**Trader**　觀星者", text)
        self.assertIn("**Moderator**　未設定", text, "[0] 當沒設")
        buttons = buttons_of(view)
        self.assertEqual(list(buttons), ["roles:pick:trader:add:0", "roles:pick:trader:remove:0",
                                         "roles:pick:moderator:add:0", "roles:pick:moderator:remove:0", "console:home"])
        self.assertFalse(buttons["roles:pick:trader:remove:0"].disabled)
        self.assertTrue(buttons["roles:pick:moderator:remove:0"].disabled, "沒得減的那顆灰掉")
        self.assertNoNewMessages(interaction)

    async def test_pick_pages_past_25_and_applies_one_page(self):
        interaction = await self.press_role("roles:pick:trader:add:0")
        view = self.view(interaction)
        assert_unique_ids(self, view)
        select = select_of(view)
        self.assertEqual(select.custom_id, "roles:sel:trader:add:0")
        self.assertEqual(len(select.options), 25, "32 個身分組扣掉已設定的 1 個與 @everyone＝31 個，第一頁 25 個")
        self.assertEqual(select.max_values, 25)
        self.assertEqual(select.options[0].label, "身分組29", "由高到低列")
        self.assertIn("第 1／2 頁", layout_text(view))
        buttons = buttons_of(view)
        self.assertEqual(list(buttons), ["roles:pick:trader:add:0", "roles:pick:trader:add:1", "roles:home"])
        self.assertTrue(buttons["roles:pick:trader:add:0"].disabled)
        self.assertEqual(buttons["roles:home"].label, "↩️ 回上一層")
        self.assertNoNewMessages(interaction)

        interaction = await self.press_role("roles:pick:trader:add:1")
        view = self.view(interaction)
        self.assertEqual([o.label for o in select_of(view).options], ["身分組04", "身分組03", "身分組02", "身分組01", "身分組00", "旅人"])
        chooser = dynamic_select_of(view)
        # 模擬群主在選單勾了這兩個
        chooser.item._values = ["6", "10"]
        chosen = self.interaction()
        await chooser.callback(chosen)
        self.assertEqual(self.config.data["role_mapping"]["Trader"], [5, 6, 10])
        text = layout_text(self.view(chosen))
        self.assertIn("Trader 已新增 2 個身份組：**旅人**, **身分組00**", text)
        self.assertIn("**Trader**　身分組00、觀星者、旅人", text, "回主畫面、現況已更新，照伺服器裡的高低排")
        self.assertNoNewMessages(chosen)

    async def test_remove_lists_only_configured_and_drops_the_zero_sentinel(self):
        self.config.data["role_mapping"]["Moderator"] = [0, 6]
        interaction = await self.press_role("roles:pick:moderator:remove:0")
        view = self.view(interaction)
        self.assertEqual([o.value for o in select_of(view).options], ["6"], "只列已設定的，[0] 不算")
        chooser = dynamic_select_of(view)
        chooser.item._values = ["6"]
        chosen = self.interaction()
        await chooser.callback(chosen)
        self.assertEqual(self.config.data["role_mapping"]["Moderator"], [], "移除後舊的 0 也一起清掉")
        self.assertIn("Moderator 已移除 1 個身份組", layout_text(self.view(chosen)))
        interaction = await self.press_role("roles:pick:moderator:remove:0")
        self.assertIn("沒有已設定的身份組可移除", layout_text(self.view(interaction)), "沒得選退回主畫面並說原因")

    async def test_nothing_changes_when_the_picked_roles_are_already_there(self):
        chooser = management_commands.RoleSelect("trader", "add", 0, options=[discord.SelectOption(label="觀星者", value="5")])
        chooser.item._values = ["5"]
        chosen = self.interaction()
        await chooser.callback(chosen)
        self.assertEqual(self.config.writes, 0)
        self.assertIn("都已經在設定裡了", layout_text(self.view(chosen)))

    async def test_strangers_are_refused_and_failures_restore_the_screen(self):
        stranger = await self.press_role("roles:home", self.interaction(user_id=7))
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        stranger.response.edit_message.assert_not_awaited()
        with mock.patch.object(management_commands, "render_role_pick", side_effect=RuntimeError("boom")):
            with self.assertLogs("commands.management_commands", "ERROR"):
                interaction = await self.press_role("roles:pick:trader:add:0")
        text = layout_text(self.view(interaction))
        self.assertIn("操作失敗（RuntimeError）", text)
        self.assertIn("**Trader**", text, "換回角色管理主畫面")

    def test_custom_ids_round_trip_and_cog_registers_everything(self):
        m = re.fullmatch(management_commands.ROLE_TEMPLATE, "roles:pick:moderator:remove:3")
        self.assertEqual((m["action"], m["kind"], m["mode"], m["page"]), ("pick", "moderator", "remove", "3"))
        self.assertEqual(management_commands.RoleButton("home", label="x").item.custom_id, "roles:home")
        m = re.fullmatch(management_commands.ROLE_SELECT_TEMPLATE, management_commands.RoleSelect("trader", "add", 1).item.custom_id)
        self.assertEqual((m["kind"], m["mode"], m["page"]), ("trader", "add", "1"))
        import asyncio
        asyncio.run(self.cog.cog_load())
        # 名單寫死：少登記一個就是重啟後「此互動失敗」
        self.bot.add_dynamic_items.assert_called_once_with(
            channel_panel.PanelButton, channel_panel.PanelPickSelect, channel_panel.ChannelSelect, channel_panel.UnbindSelect,
            admin_console.ConsoleButton, admin_console.LegacyMenuButton, admin_console.ResidencySelect,
            admin_console.ModelRoleSelect, admin_console.ModelOpButton,
            management_commands.RoleButton, management_commands.RoleSelect)
        self.assertEqual(self.bot.add_view.call_count, 1, "只剩自我介紹面板是整張 persistent View")
        self.assertFalse(hasattr(management_commands, "ServerInfoView"))
        self.assertFalse(hasattr(management_commands, "RoleManagerView"))

    async def test_server_info_and_server_manager_open_the_console(self):
        with mock.patch.object(management_commands.admin_console, "send_console", mock.AsyncMock()) as send:
            interaction = self.interaction()
            await self.cog.server_info_cmd.callback(self.cog, interaction)
            send.assert_awaited_once_with(interaction, screen="info")
            contexts = self.cog.server_info_cmd.allowed_contexts
            self.assertTrue(contexts.guild and contexts.dm_channel and not contexts.private_channel)
            send.reset_mock()
            interaction = self.interaction()
            await self.cog.server_manager_cmd.callback(self.cog, interaction)
            send.assert_awaited_once_with(interaction)
        contexts = self.cog.server_manager_cmd.allowed_contexts
        self.assertTrue(contexts.guild and contexts.dm_channel and not contexts.private_channel)
        self.assertFalse(hasattr(self.cog, "set_channel_cmd"), "頻道設定只剩主控台這一條路")


class ModelTextLinesTests(unittest.TestCase):
    """AI 畫面上「回答裡換掉的字」那段：昨天、到昨天為止的 7 個整天，照功能列幾則換字、共幾字。"""

    NOW = datetime(2026, 11, 26, 9, tzinfo=admin_console.APP_TZ)

    def lines(self, stats):
        with mock.patch.object(admin_console, "model_text_stats", return_value=stats) as fake:
            text = admin_console.model_text_lines(now=self.NOW)
        # 讀 8 天＝今天加前 7 天；今天還沒過完，不算進去
        fake.assert_called_once_with(8, now=self.NOW)
        return text

    def test_yesterday_and_the_seven_whole_days_before_today(self):
        text = self.lines({
            "2026-11-19": {"askai": {"replies": 5, "fixed": 1, "chars": 3}},
            "2026-11-25": {"askai": {"replies": 2, "fixed": 1, "chars": 1}, "ambient": {"replies": 4, "fixed": 0, "chars": 0}},
            "2026-11-26": {"askai": {"replies": 9, "fixed": 9, "chars": 90}},
        })
        self.assertIn("只換詞表裡的詞", text, "說明講清楚 Big5 裡也有的簡體字只數得到詞表換掉的")
        self.assertIn("昨天：/askai 2 則有 1 則換字、共 1 字；插話 4 則都沒有", text)
        self.assertIn("近 7 天：/askai 7 則有 2 則換字、共 4 字；插話 4 則都沒有", text, "今天還沒過完，不算進去")

    def test_no_records_and_unreadable_stats(self):
        self.assertIn("昨天：沒有紀錄", self.lines({}))
        with mock.patch.object(admin_console, "model_text_stats", side_effect=ValueError("壞檔")), \
                self.assertLogs(admin_console.logger, "WARNING"):
            self.assertIn("統計讀不到", admin_console.model_text_lines(now=self.NOW))

    def test_the_ai_screen_shows_the_stats(self):
        with mock.patch.object(admin_console, "model_text_lines", return_value="**回答裡換掉的字**：測試"):
            view = admin_console.render_ai()
        self.assertIn("**回答裡換掉的字**：測試", layout_text(view))


class SharedHelperTests(unittest.IsolatedAsyncioTestCase):
    """面板共用的小工具。"""

    def test_paginate_clamps_the_page(self):
        self.assertEqual(paginate([], 3, 25), ([], 0, 1))
        self.assertEqual(paginate(list(range(30)), 5, 25), (list(range(25, 30)), 1, 2))
        self.assertEqual(paginate(list(range(30)), -1, 25), (list(range(25)), 0, 2))
        self.assertEqual(paginate(list(range(5)), 0, 0)[2], 5, "每頁至少 1 個")

    def test_role_helpers(self):
        roles = [role(1, "@everyone", 0, default=True), role(5, "觀星者", 2), role(6, "旅人", 1), role(7, "新人", 3)]
        guild = SimpleNamespace(roles=roles, get_role=lambda rid: next((r for r in roles if r.id == rid), None))
        self.assertEqual(discord_members.role_name(guild, 5), "觀星者")
        self.assertEqual(discord_members.role_name(guild, 404), "未知（ID: 404）")
        self.assertEqual(discord_members.roles_by_position(guild, [6, 404, 7]), [7, 6, 404], "不存在的排最後")
        self.assertEqual(discord_members.addable_role_ids(guild, [7]), [5, 6], "由高到低、@everyone 與已設定的不算")
        options = discord_members.role_select_options(guild, [5])
        self.assertEqual((options[0].label, options[0].value, options[0].description), ("觀星者", "5", "ID: 5"))
        self.assertEqual(discord_members.role_ids_changed([5], [5, 6], "add"), [6])
        self.assertEqual(discord_members.role_ids_changed([5], [5, 6], "remove"), [5])
        self.assertEqual(discord_members.role_ids_after([5], "add", [6, 6, 5]), [5, 6])
        self.assertEqual(discord_members.role_ids_after([5, 6], "remove", [5]), [6])
        self.assertEqual(discord_members.role_ids_after("bad", "add", [1]), [1], "設定檔裡不是清單當空的")

    def test_message_custom_ids_walks_into_the_new_layout(self):
        message = SimpleNamespace(components=[
            SimpleNamespace(children=[SimpleNamespace(children=[SimpleNamespace(content="x")], accessory=SimpleNamespace(custom_id="console:status")),
                                      SimpleNamespace(children=[SimpleNamespace(custom_id="chpanel:pick:0")])]),
            SimpleNamespace(children=[SimpleNamespace(custom_id="console:home"), SimpleNamespace(url="https://x", custom_id=None)]),
        ])
        self.assertEqual(discord_content.message_custom_ids(message), {"console:status", "chpanel:pick:0", "console:home"})
        self.assertEqual(discord_content.message_custom_ids(SimpleNamespace(components=None)), set())

    def test_screen_view_refuses_duplicate_custom_ids(self):
        box = admin_console.screen_box("## x")
        with self.assertRaises(ValueError) as caught:
            admin_console.screen_view(box, [admin_console.ConsoleButton("info", label="a")], [admin_console.ConsoleButton("info", label="b")])
        self.assertIn("console:info", str(caught.exception))
        view = admin_console.screen_view(admin_console.screen_box("## x"), [admin_console.ConsoleButton("info", label="a"), admin_console.back_button()])
        self.assertEqual([i for i in ids_of(view) if i], ["console:info", "console:home"])

    async def test_edit_screen_edits_the_response_or_the_original_message(self):
        fresh = SimpleNamespace(response=SimpleNamespace(is_done=lambda: False, edit_message=mock.AsyncMock()), edit_original_response=mock.AsyncMock())
        await discord_content.edit_screen(fresh, view="v")
        fresh.response.edit_message.assert_awaited_once_with(content=None, embed=None, view="v")
        fresh.edit_original_response.assert_not_awaited()
        done = SimpleNamespace(response=SimpleNamespace(is_done=lambda: True, edit_message=mock.AsyncMock()), edit_original_response=mock.AsyncMock())
        await discord_content.edit_screen(done, view="v", embed="e")
        done.edit_original_response.assert_awaited_once_with(content=None, embed="e", view="v")
        done.response.edit_message.assert_not_awaited()

    async def test_guarded_screen_rescues_and_logs_with_the_callers_logger(self):
        rescued = []
        log = logging.getLogger("guarded_screen_test")

        async def boom():
            raise RuntimeError("boom")

        async def rescue(notice):
            rescued.append(notice)
        with self.assertLogs("guarded_screen_test", "ERROR") as logs:
            await discord_content.guarded_screen(SimpleNamespace(), "面板：x", boom, rescue=rescue, log=log)
        self.assertIn("面板：x 失敗", logs.output[0])
        self.assertEqual(len(rescued), 1)
        self.assertIn("操作失敗（RuntimeError）", rescued[0])

        async def rescue_fails(notice):
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"message": "Unknown Message"})
        with self.assertLogs("guarded_screen_test", "WARNING") as logs:
            await discord_content.guarded_screen(SimpleNamespace(), "面板：y", boom, rescue=rescue_fails, log=log)
        self.assertEqual([r.levelname for r in logs.records], ["ERROR", "WARNING"])
        self.assertIn("面板可能已被刪", logs.output[-1])

        ok = mock.AsyncMock()
        await discord_content.guarded_screen(SimpleNamespace(), "面板：z", ok, rescue=rescue, log=log)
        ok.assert_awaited_once()
        self.assertEqual(len(rescued), 1, "沒出錯不救援")


class RollCallPanelInDmTests(unittest.IsolatedAsyncioTestCase):
    """點名管理面板只在群主私訊，而且只有一則訊息：入口私訊給按的人並刪掉公開頻道那張；每個操作都改面板這一則、
    子畫面有「回上一層」、要等的先變「處理中」；身分組選單由 bot 自己列、分頁；按鈕狀態在 custom_id 裡，重啟後照樣能按。"""

    def setUp(self):
        from commands import rollcall_commands
        from services.community import rollcall_service
        self.rc = rollcall_commands
        self.roles = [SimpleNamespace(id=100 + i, name=f"身分組{i:02d}", position=i + 1, managed=False, is_default=lambda: False)
                      for i in range(30)]
        everyone = SimpleNamespace(id=1, name="@everyone", position=0, managed=False, is_default=lambda: True)
        self.members = []

        async def fetch_members(limit=None):
            for m in self.members:
                yield m
        self.rollcall_channel = SimpleNamespace(id=77, name="幽靈點名", mention="<#77>",
                                                get_partial_message=mock.Mock(return_value=SimpleNamespace(delete=mock.AsyncMock())))
        self.guild = SimpleNamespace(id=1, name="觀星台", roles=[everyone, *self.roles], fetch_members=fetch_members,
                                     get_role=lambda rid: next((r for r in self.roles if r.id == rid), None),
                                     get_member=lambda uid: next((m for m in self.members if m.id == uid), None),
                                     fetch_member=mock.AsyncMock(side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"message": "Unknown Member"})))
        self.channels = {77: self.rollcall_channel}
        self.bot = SimpleNamespace(guilds=[self.guild], add_view=mock.Mock(), add_dynamic_items=mock.Mock(), remove_dynamic_items=mock.Mock(),
                                   get_channel=lambda cid: self.channels.get(cid),
                                   get_cog=lambda name: self.cog if name == "RollCallCommands" else None)
        self.panel = SimpleNamespace(id=9001, jump_url="https://discord.com/channels/@me/555/9001",
                                     edit=mock.AsyncMock(), delete=mock.AsyncMock())
        # 私訊頻道：故意沒有 mention（DMChannel 本來就沒有）
        self.dm = SimpleNamespace(id=555, send=mock.AsyncMock(return_value=self.panel), get_partial_message=mock.Mock(return_value=self.panel))
        self.data = {"rollcall_channel_id": 77, "rollcall_target_role_ids": [100, 101], "rollcall_exclude_role_ids": [102]}

        async def apply(fn, *args, **kwargs):
            fn(self.data)
            return dict(self.data)
        config = SimpleNamespace(load_config=lambda *a, **k: dict(self.data), update_config=mock.AsyncMock(side_effect=apply))
        self.runtime = SimpleNamespace(enabled=True, admin_panel_message_id=None, channel_id=None, pending={}, immunity={},
                                       stats={"total_kicked": 3, "total_passed": 8}, save=mock.Mock(),
                                       get_pending_list=lambda: [], is_pending=lambda uid: False, is_immune=lambda uid: False)
        for patcher in (mock.patch.object(rollcall_service, "RollCallRuntime", lambda: self.runtime),   # 不碰 settings/runtime/rollcall.json
                        mock.patch.object(rollcall_service, "ChannelConfig", config),
                        mock.patch.object(rollcall_commands, "ChannelConfig", config),
                        mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cog = rollcall_commands.RollCallCommands(self.bot)

    def interaction(self, *, user_id=OWNER, dm=True):
        state = {"done": False}

        async def mark_done(*args, **kwargs):
            state["done"] = True
        # 回應過（defer、send_message 或 edit_message）之後 is_done 變 True，後面的換畫面才會像真的一樣改原訊息
        return SimpleNamespace(
            guild=None if dm else self.guild, client=self.bot, data={},
            channel=self.dm if dm else self.rollcall_channel, channel_id=555 if dm else 77,
            user=SimpleNamespace(id=user_id, display_name="群主", create_dm=mock.AsyncMock(return_value=self.dm)),
            message=self.panel,
            response=SimpleNamespace(edit_message=mock.AsyncMock(side_effect=mark_done), send_message=mock.AsyncMock(side_effect=mark_done),
                                     defer=mock.AsyncMock(side_effect=mark_done), is_done=lambda: state["done"]),
            edit_original_response=mock.AsyncMock(),
            followup=SimpleNamespace(send=mock.AsyncMock()),
        )

    # ── 小工具 ──

    def home(self):
        return self.rc.render_home(self.cog.service, self.guild)[1]

    @staticmethod
    def item(view, custom_id):
        return next(c for c in view.children if c.custom_id == custom_id)

    @staticmethod
    def select(view):
        return next(c for c in view.children if isinstance(c.item, discord.ui.Select))

    @staticmethod
    def shown(interaction):
        """最後一次換畫面的 (embed, view)：改原訊息（處理中之後）優先，否則就是用回應改的那次。"""
        call = interaction.edit_original_response.await_args or interaction.response.edit_message.await_args
        return call.kwargs["embed"], call.kwargs["view"]

    async def press(self, view, custom_id, interaction=None):
        interaction = interaction or self.interaction()
        await self.item(view, custom_id).callback(interaction)
        return interaction

    def assertNoNewMessages(self, interaction):
        """面板操作不另發訊息：沒有回應新訊息、沒有 followup。"""
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()

    @staticmethod
    def field(embed, name):
        return next(f.value for f in embed.fields if f.name == name)

    # ── 入口 ──

    async def test_open_admin_panel_dms_the_owner_and_removes_the_public_panel(self):
        """從伺服器裡按：面板發到自己的私訊、公開頻道那張刪掉、位置記進 runtime、回連結（私訊頻道沒有 mention 也不炸）。"""
        old = SimpleNamespace(delete=mock.AsyncMock())
        self.runtime.admin_panel_message_id, self.runtime.channel_id = 1234, 77
        self.rollcall_channel.get_partial_message = mock.Mock(return_value=old)
        interaction = self.interaction(dm=False)
        await self.cog.open_admin_panel(interaction)
        interaction.response.defer.assert_awaited_once_with(thinking=True, ephemeral=True)
        self.rollcall_channel.get_partial_message.assert_called_once_with(1234)
        old.delete.assert_awaited_once()
        sent = self.dm.send.await_args.kwargs
        ids = [c.custom_id for c in sent["view"].children]
        self.assertIn("rollcall:btn:home", ids)
        self.assertIn("rollcall:btn:roles:target", ids)
        self.assertEqual(self.field(sent["embed"], "目標身份組"), "身分組00, 身分組01", "私訊裡 <@&id> 顯示不出來，要印名稱")
        self.assertEqual(self.field(sent["embed"], "點名頻道"), "<#77>")
        self.assertEqual((self.runtime.admin_panel_message_id, self.runtime.channel_id), (9001, 555))
        self.runtime.save.assert_called()
        reply = interaction.followup.send.await_args.args[0]
        self.assertIn("已私訊給你", reply)
        self.assertIn(self.panel.jump_url, reply)
        self.assertNotIn("⚠️", reply)

    async def test_old_panel_that_cannot_be_deleted_is_reported_not_swallowed(self):
        self.runtime.admin_panel_message_id, self.runtime.channel_id = 1234, 77
        response = SimpleNamespace(status=403, reason="Forbidden")
        stuck = SimpleNamespace(delete=mock.AsyncMock(side_effect=discord.Forbidden(response, {"message": "Missing Access"})))
        self.rollcall_channel.get_partial_message = mock.Mock(return_value=stuck)
        interaction = self.interaction()
        with self.assertLogs("commands.rollcall_commands", "WARNING"):
            await self.cog.open_admin_panel(interaction)
        self.dm.send.assert_awaited_once()
        reply = interaction.followup.send.await_args.args[0]
        self.assertIn("舊面板刪不掉", reply)
        self.assertIn("1234", reply)
        self.assertIn("<#77>", reply)

    async def test_closed_dm_is_reported_instead_of_hanging(self):
        response = SimpleNamespace(status=403, reason="Forbidden")
        self.dm.send = mock.AsyncMock(side_effect=discord.Forbidden(response, {"message": "Cannot send messages to this user"}))
        interaction = self.interaction()
        with self.assertLogs("commands.rollcall_commands", "WARNING"):
            await self.cog.open_admin_panel(interaction)
        reply = interaction.followup.send.await_args.args[0]
        self.assertIn("私訊發不出去", reply)
        self.assertIn("Cannot send messages to this user", reply)

    async def test_old_panel_button_moves_the_panel_to_dm(self):
        """重啟後舊面板（點名頻道那張）的按鈕還在：按了不是「此互動失敗」，而是把面板搬到私訊；一樣只有群主。"""
        match = re.fullmatch(self.rc.LEGACY_TEMPLATE, "rollcall_admin_refresh")
        legacy = await self.rc.LegacyPanelButton.from_custom_id(
            self.interaction(), discord.ui.Button(label="🔄 刷新狀態", custom_id="rollcall_admin_refresh"), match)
        self.assertIn(self.rc.LegacyPanelButton, self.rc.DYNAMIC_ITEMS, "沒登記就會變成「此互動失敗」")
        self.cog.open_admin_panel = mock.AsyncMock()
        stranger = self.interaction(user_id=7, dm=False)
        await legacy.callback(stranger)
        self.cog.open_admin_panel.assert_not_awaited()
        owner = self.interaction(dm=False)
        await legacy.callback(owner)
        self.cog.open_admin_panel.assert_awaited_once_with(owner)

    # ── 一則訊息、幾個畫面 ──

    async def test_panel_buttons_work_in_dm_for_the_owner_only(self):
        stranger = await self.press(self.home(), "rollcall:btn:home", self.interaction(user_id=7))
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        stranger.response.edit_message.assert_not_awaited()

        owner = await self.press(self.home(), "rollcall:btn:home")
        embed, view = self.shown(owner)
        self.assertEqual(self.field(embed, "排除身份組"), "身分組02")
        self.assertTrue(self.item(view, "rollcall:btn:enable").item.disabled, "已開啟：「開啟」那顆灰掉")
        self.assertFalse(self.item(view, "rollcall:btn:disable").item.disabled)
        self.assertNoNewMessages(owner)

    async def test_toggle_updates_the_same_message_and_flips_the_buttons(self):
        owner = await self.press(self.home(), "rollcall:btn:disable")
        self.assertFalse(self.runtime.enabled)
        self.runtime.save.assert_called()
        embed, view = self.shown(owner)
        self.assertIn("已關閉", embed.description)
        self.assertFalse(self.item(view, "rollcall:btn:enable").item.disabled)
        self.assertTrue(self.item(view, "rollcall:btn:disable").item.disabled)
        self.assertNoNewMessages(owner)

    async def test_sub_screens_replace_the_panel_and_go_back_up(self):
        """待回覆、身分組設定、勾選都換在面板這一則上；每個子畫面都有「回上一層」，回到上一個畫面。"""
        step = await self.press(self.home(), "rollcall:btn:pending")
        embed, view = self.shown(step)
        self.assertIn("待回覆", embed.title)
        self.assertIn("目前沒有待回覆", embed.description)
        self.assertEqual([c.custom_id for c in view.children], ["rollcall:btn:pending", "rollcall:btn:home"])
        self.assertEqual([c.item.label for c in view.children], ["🔄 刷新", "↩️ 回上一層"])
        self.assertNoNewMessages(step)

        back = await self.press(view, "rollcall:btn:home")
        embed, view = self.shown(back)
        self.assertIn("幽靈點名系統", embed.title)
        self.assertNoNewMessages(back)

        step = await self.press(view, "rollcall:btn:roles:target")
        embed, view = self.shown(step)
        self.assertEqual(embed.title, "🎯 目標身份組")
        self.assertIn("• 身分組01\n• 身分組00", embed.description, "目前設定由高到低列")
        self.assertEqual([c.custom_id for c in view.children],
                         ["rollcall:btn:pick:target:add:0", "rollcall:btn:pick:target:remove:0", "rollcall:btn:home"])
        self.assertNoNewMessages(step)

        step = await self.press(view, "rollcall:btn:pick:target:add:0")
        embed, view = self.shown(step)
        self.assertEqual(self.item(view, "rollcall:btn:roles:target").item.label, "↩️ 回上一層", "勾選畫面的上一層是那一組的設定畫面")
        back = await self.press(view, "rollcall:btn:roles:target")
        self.assertEqual(self.shown(back)[0].title, "🎯 目標身份組")
        self.assertNoNewMessages(back)

    async def test_scope_shows_busy_then_the_result_on_the_same_message(self):
        def member(uid, *roles):
            return SimpleNamespace(id=uid, bot=False, guild_permissions=SimpleNamespace(administrator=False), roles=list(roles))
        self.members = [member(1, self.roles[0]), member(2, self.roles[0], self.roles[5]), member(3, self.roles[0], self.roles[2])]
        interaction = await self.press(self.home(), "rollcall:btn:scope")
        busy = interaction.response.edit_message.await_args.kwargs
        self.assertIn("⏳", busy["embed"].description)
        self.assertTrue(all(c.item.disabled for c in busy["view"].children), "處理中按鈕全灰，不會以為沒按到再按一次")
        embed, view = self.shown(interaction)
        self.assertIn("點名範圍", embed.title)
        self.assertIn("身分組00（1 人）", embed.description)
        self.assertIn("身分組00 + 身分組05（1 人）", embed.description)
        self.assertNotIn("身分組02", embed.description, "排除身份組的人不算")
        self.assertEqual([c.custom_id for c in view.children], ["rollcall:btn:scope", "rollcall:btn:home"])
        self.assertNoNewMessages(interaction)

    async def test_manual_pick_explains_a_missing_rollcall_channel_on_the_panel(self):
        self.cog.service.do_roll_call = mock.AsyncMock(return_value=[])
        self.data["rollcall_channel_id"] = None
        interaction = await self.press(self.home(), "rollcall:btn:manual")
        embed, view = self.shown(interaction)
        self.assertIn("還沒綁點名頻道", embed.description)
        self.assertIn("未綁定", self.field(embed, "點名頻道"))
        self.cog.service.do_roll_call.assert_not_awaited()
        interaction.edit_original_response.assert_not_awaited()   # 擋下來就不用走「處理中」
        self.assertNoNewMessages(interaction)

        self.data["rollcall_channel_id"] = 77
        interaction = await self.press(self.home(), "rollcall:btn:manual")
        self.cog.service.do_roll_call.assert_awaited_once_with(manual=True)
        self.assertIn("⏳", interaction.response.edit_message.await_args.kwargs["embed"].description)
        embed, view = self.shown(interaction)
        self.assertIn("沒有符合資格", embed.description)
        self.assertFalse(self.item(view, "rollcall:btn:manual").item.disabled, "做完按鈕要回來")
        self.assertNoNewMessages(interaction)

        self.cog.service.do_roll_call = mock.AsyncMock(return_value=[SimpleNamespace(display_name="阿狗"), SimpleNamespace(display_name="米拉")])
        interaction = await self.press(self.home(), "rollcall:btn:manual")
        self.assertIn("已手動點名 2 人：阿狗, 米拉", self.shown(interaction)[0].description)

    async def test_picker_pages_past_25_and_applies_one_page(self):
        step = await self.press(self.rc.render_roles(self.cog.service, self.guild, "target")[1], "rollcall:btn:pick:target:add:0")
        embed, view = self.shown(step)
        self.assertFalse(any(isinstance(c.item, discord.ui.RoleSelect) for c in view.children), "原生身分組選單在私訊裡列不出東西")
        select = self.select(view)
        self.assertEqual(len(select.item.options), 25, "30 個身分組扣掉已設定的 2 個＝28 個，第一頁 25 個")
        self.assertEqual(select.item.max_values, 25)
        self.assertEqual(select.item.options[0].label, "身分組29", "由高到低列")
        self.assertEqual(select.custom_id, "rollcall:pick:target:add:0")
        self.assertIn("第 1／2 頁", embed.description)
        buttons = {c.item.label: c for c in view.children if isinstance(c.item, discord.ui.Button)}
        self.assertEqual(set(buttons), {"上一頁", "下一頁", "↩️ 回上一層"})
        self.assertTrue(buttons["上一頁"].item.disabled)
        self.assertEqual(buttons["下一頁"].custom_id, "rollcall:btn:pick:target:add:1")

        step = await self.press(view, "rollcall:btn:pick:target:add:1")
        embed, view = self.shown(step)
        select = self.select(view)
        self.assertEqual([o.label for o in select.item.options], ["身分組04", "身分組03", "身分組02"])
        self.assertEqual(select.custom_id, "rollcall:pick:target:add:1")
        self.assertTrue(self.item(view, "rollcall:btn:pick:target:add:1").item.disabled, "最後一頁「下一頁」灰掉")
        self.assertNoNewMessages(step)

        select.item._values = ["103", "104"]
        chosen = self.interaction()
        await select.callback(chosen)
        self.assertEqual(self.data["rollcall_target_role_ids"], [100, 101, 103, 104])
        embed, view = self.shown(chosen)
        self.assertEqual(embed.title, "🎯 目標身份組", "送出後回到那一組的設定畫面")
        self.assertIn("已新增 2 個身份組", embed.description)
        self.assertIn("身分組03", embed.description)
        self.assertNoNewMessages(chosen)

    async def test_remove_picker_lists_only_configured_roles(self):
        step = await self.press(self.rc.render_roles(self.cog.service, self.guild, "exclude")[1], "rollcall:btn:pick:exclude:remove:0")
        embed, view = self.shown(step)
        select = self.select(view)
        self.assertEqual([o.label for o in select.item.options], ["身分組02"])
        self.assertEqual([c.item.label for c in view.children if isinstance(c.item, discord.ui.Button)], ["↩️ 回上一層"], "一頁放得下就不放翻頁")
        select.item._values = ["102"]
        chosen = self.interaction()
        await select.callback(chosen)
        self.assertEqual(self.data["rollcall_exclude_role_ids"], [])
        embed, view = self.shown(chosen)
        self.assertIn("已移除 1 個身份組", embed.description)
        self.assertTrue(self.item(view, "rollcall:btn:pick:exclude:remove:0").item.disabled, "沒東西可移除那顆灰掉")
        self.assertNoNewMessages(chosen)

    async def test_picker_clamps_the_page_and_explains_when_nothing_to_pick(self):
        embed, view = self.rc.render_pick(self.cog.service, self.guild, "target", "add", 99)
        self.assertIn("第 2／2 頁", embed.description, "頁碼超過就夾回最後一頁（身分組刪掉後頁數會變少）")
        self.data["rollcall_target_role_ids"] = [r.id for r in self.roles]
        embed, view = self.rc.render_pick(self.cog.service, self.guild, "target", "add", 0)
        self.assertEqual(embed.title, "🎯 目標身份組", "沒得選就退回設定畫面")
        self.assertIn("沒有可新增的", embed.description)
        self.assertTrue(self.item(view, "rollcall:btn:pick:target:add:0").item.disabled)

    async def test_pending_list_names_the_members(self):
        """私訊裡 <@id> 要靠客戶端快取才顯示得出名字：清單自己印名字，離開的人也要看得出來。"""
        self.members = [SimpleNamespace(id=1, display_name="阿狗")]
        self.runtime.get_pending_list = lambda: [
            {"user_id": 1, "deadline": "2099-01-08T14:00:00+08:00"},
            {"user_id": 2, "deadline": "2099-01-09T14:00:00+08:00"},
        ]
        interaction = await self.press(self.home(), "rollcall:btn:pending")
        text = self.shown(interaction)[0].description
        self.assertIn("阿狗（<@1>）", text)
        self.assertIn("已離開？（<@2>）", text)
        self.assertNoNewMessages(interaction)

    async def test_a_failing_action_restores_the_panel_instead_of_leaving_it_grey(self):
        self.cog.service.do_roll_call = mock.AsyncMock(side_effect=RuntimeError("boom"))
        with self.assertLogs("commands.rollcall_commands", "ERROR"):
            interaction = await self.press(self.home(), "rollcall:btn:manual")
        embed, view = self.shown(interaction)
        self.assertIn("操作失敗", embed.description)
        self.assertIn("RuntimeError", embed.description)
        self.assertFalse(self.item(view, "rollcall:btn:manual").item.disabled, "不能停在「處理中」全灰")
        self.assertNoNewMessages(interaction)

    async def test_rescue_failing_too_is_logged_once_not_raised(self):
        """做到一半面板被刪（群主重開面板、手動刪掉）：救援畫面也改不了時只記一行，例外不再往外丟。"""
        self.cog.service.do_roll_call = mock.AsyncMock(return_value=[])
        interaction = self.interaction()
        interaction.edit_original_response = mock.AsyncMock(
            side_effect=discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), {"message": "Unknown Message"}))
        with self.assertLogs("commands.rollcall_commands", "WARNING") as logs:
            await self.press(self.home(), "rollcall:btn:manual", interaction)
        self.assertEqual([r.levelname for r in logs.records], ["ERROR", "WARNING"])
        self.assertIn("面板可能已被刪", logs.output[-1])

    async def test_manual_pick_is_refused_while_another_pick_is_running(self):
        """自動排程或另一個裝置的手動點名還在跑：面板講原因，不再抽一批。"""
        self.cog.service.do_roll_call = mock.AsyncMock(return_value=[])
        async with self.cog.service._pick_lock:
            interaction = await self.press(self.home(), "rollcall:btn:manual")
        self.assertIn("正在抽選中", self.shown(interaction)[0].description)
        self.cog.service.do_roll_call.assert_not_awaited()
        self.assertNoNewMessages(interaction)

    # ── 重啟 ──

    async def test_buttons_and_select_survive_a_restart(self):
        """狀態都在 custom_id 裡：每個畫面的 custom_id 都對得上樣板、從 custom_id 還原得回同一顆；cog 登記的是 DynamicItem，不是整張 View。"""
        service = self.cog.service
        for _, view in (self.rc.render_home(service, self.guild), self.rc.render_roles(service, self.guild, "exclude"),
                        self.rc.render_pick(service, self.guild, "target", "add", 1), (await self.rc.render_pending(service, self.guild))):
            for c in view.children:
                template = self.rc.PICK_TEMPLATE if isinstance(c.item, discord.ui.Select) else self.rc.BUTTON_TEMPLATE
                self.assertIsNotNone(re.fullmatch(template, c.custom_id), c.custom_id)
            ids = [c.custom_id for c in view.children]
            self.assertEqual(len(ids), len(set(ids)), f"同一則訊息的 custom_id 不能重複：{ids}")

        match = re.fullmatch(self.rc.BUTTON_TEMPLATE, "rollcall:btn:pick:exclude:remove:3")
        button = await self.rc.RollCallButton.from_custom_id(
            self.interaction(), discord.ui.Button(label="下一頁", custom_id="rollcall:btn:pick:exclude:remove:3"), match)
        self.assertEqual((button.action, button.key, button.mode, button.page), ("pick", "exclude", "remove", 3))
        match = re.fullmatch(self.rc.BUTTON_TEMPLATE, "rollcall:btn:roles:target")
        button = await self.rc.RollCallButton.from_custom_id(
            self.interaction(), discord.ui.Button(label="x", custom_id="rollcall:btn:roles:target"), match)
        self.assertEqual((button.action, button.key, button.mode, button.page), ("roles", "target", None, 0))
        match = re.fullmatch(self.rc.PICK_TEMPLATE, "rollcall:pick:target:add:1")
        select = await self.rc.RollCallPickSelect.from_custom_id(
            self.interaction(), discord.ui.Select(custom_id="rollcall:pick:target:add:1",
                                                  options=[discord.SelectOption(label="身分組04", value="104")]), match)
        self.assertEqual((select.key, select.mode, select.page), ("target", "add", 1))
        self.assertEqual([o.value for o in select.item.options], ["104"])

        service.start = mock.AsyncMock()
        await self.cog.cog_load()
        # 名單寫死：拿 DYNAMIC_ITEMS 比自己什麼都過，少登記一個就是重啟後「此互動失敗」
        self.bot.add_dynamic_items.assert_called_once_with(
            self.rc.RollCallButton, self.rc.RollCallPickSelect, self.rc.LegacyPanelButton)
        self.assertEqual(self.bot.add_view.call_count, 1, "只有點名訊息的回覆按鈕是整張 persistent View")
        self.assertIsInstance(self.bot.add_view.call_args.args[0], self.rc.RollCallResponseView)

    async def test_slash_command_is_owner_only_and_allowed_in_dm(self):
        command = self.cog.send_admin_panel
        self.assertTrue(command.allowed_contexts.dm_channel and command.allowed_contexts.guild)
        self.cog.open_admin_panel = mock.AsyncMock()
        stranger = self.interaction(user_id=7)
        await command.callback(self.cog, stranger)
        self.cog.open_admin_panel.assert_not_awaited()
        owner = self.interaction()
        await command.callback(self.cog, owner)
        self.cog.open_admin_panel.assert_awaited_once_with(owner)


if __name__ == "__main__":
    unittest.main()
