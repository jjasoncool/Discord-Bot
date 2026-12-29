"""機器人狀態面板（`commands/admin_status.py`）與警報的燈號（`utils.owner_alerts` 的 `Status`／`status_of`）。

守的底線：
  - 燈號：error 警報紅、warning 警報至少黃；狀態函式自己出錯算黃，不讓整個面板炸掉
  - 面板只有一則：元件不超過 40、文字不超過 4000（超過 Discord 整則退件），放不下時正常的收成一行
  - 狀態只讀記下的現況，查資料庫、連線只在重測；Claude 重測不花錢，沒測到就講沒測到，不寫成還是壞
  - 只有群主按得了；補跑 04:00 維護先確認，已經有一輪在跑就不再開
  - 備份紅了私訊群主一次（還紅著不再送），回到綠解除

同檔另有各項的判準：Discord 權限、爬蟲、線上模型 API 與預算、轉送與做檔、AI 插話、X 貼文查詢、夜間資料庫、別人的伺服器。
bot、各項的現況與給群主的私訊都是假的。
"""
import json
import os
import re
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import discord

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import admin_status
from llm.retrievers.images.reader import OcrWatch
from settings import channel_registry
from settings.channel_registry import ChannelSetting
from utils import link_fix, owner_alerts
from utils.discord_content import layout_text
from sys_settings.llm_settings import ClaudeDocuments
from sys_settings.time_settings import APP_TZ
from utils.owner_alerts import RetestResult, Status

OWNER = 42
TEXT, FORUM = discord.ChannelType.text, discord.ChannelType.forum


def make_interaction(*, user_id=OWNER, dm=True, guilds=()):
    state = {"done": False}

    async def mark_done(*args, **kwargs):
        state["done"] = True
    # 回應過（defer、send_message 或 edit_message）之後 is_done 變 True，後面的換畫面才會像真的一樣改原訊息
    return SimpleNamespace(
        guild=None if dm else SimpleNamespace(id=1), data={}, channel=SimpleNamespace(id=5),
        client=SimpleNamespace(get_cog=lambda name: None, guilds=list(guilds)),
        user=SimpleNamespace(id=user_id, display_name="群主"),
        message=SimpleNamespace(content="", flags=SimpleNamespace(ephemeral=False), edit=mock.AsyncMock()),
        response=SimpleNamespace(edit_message=mock.AsyncMock(side_effect=mark_done), send_message=mock.AsyncMock(side_effect=mark_done),
                                 defer=mock.AsyncMock(side_effect=mark_done), send_modal=mock.AsyncMock(side_effect=mark_done),
                                 is_done=lambda: state["done"]),
        followup=SimpleNamespace(send=mock.AsyncMock()),
        edit_original_response=mock.AsyncMock(),
    )


def shown_view(interaction):
    """最後一次換畫面的 view：改原訊息（defer 之後）優先，否則就是用回應改的那次。"""
    call = interaction.edit_original_response.await_args or interaction.response.edit_message.await_args
    return call.kwargs["view"]


def ids_of(view):
    return [getattr(getattr(c, "item", c), "custom_id", None) for c in view.walk_children()]


def assert_unique_ids(testcase, view):
    """同一則訊息的 custom_id 不能重複（Discord 會整則退件、錯誤看不出是哪兩顆撞）。"""
    ids = [i for i in ids_of(view) if i]
    testcase.assertEqual(len(ids), len(set(ids)), f"custom_id 重複：{sorted(i for i in set(ids) if ids.count(i) > 1)}")


class StatusLevelTests(unittest.IsolatedAsyncioTestCase):
    """`owner_alerts.status_of` 的燈號：警報、狀態函式回的字串或 Status、狀態函式出錯，各算什麼燈。"""

    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        owner_alerts.set_listener(lambda alert: None)

    async def test_alerts_override_the_status_function(self):
        owner_alerts.register("k", title="K", status=lambda: "一切正常")
        self.assertEqual(await owner_alerts.status_of("k"), Status("ok", "一切正常"))
        owner_alerts.emit("k", "a", "有點怪", severity="warning")
        self.assertEqual((await owner_alerts.status_of("k")).level, "watch", "warning 警報至少黃")
        owner_alerts.emit("k", "a", "壞了", severity="error")
        self.assertEqual((await owner_alerts.status_of("k")).level, "alert")
        self.assertEqual(await owner_alerts.status_line("k"), "一切正常", "說明照狀態函式")

    async def test_status_object_and_failures(self):
        owner_alerts.register("w", title="W", status=lambda: Status("watch", "觀察中"))
        self.assertEqual(await owner_alerts.status_of("w"), Status("watch", "觀察中"))

        async def boom():
            raise RuntimeError("查不到")
        owner_alerts.register("x", title="X", status=boom)
        with self.assertLogs(owner_alerts.logger, "WARNING"):
            status = await owner_alerts.status_of("x")
        self.assertEqual(status.level, "watch")
        self.assertIn("RuntimeError", status.text)
        owner_alerts.register("n", title="N")
        owner_alerts.emit("n", "a", "沒狀態函式只有警報")
        self.assertEqual(await owner_alerts.status_of("n"), Status("alert", "沒狀態函式只有警報"))


class RenderTests(unittest.IsolatedAsyncioTestCase):
    """面板怎麼畫：收合與展開、元件與文字上限、只有群主按得了、全部重測、看詳細、補跑 04:00 維護。"""

    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        owner_alerts.set_listener(lambda alert: None)
        for kind in admin_status.KIND_ORDER:
            owner_alerts.register(kind, title=kind.upper(), status=lambda: "ok", retest=mock.AsyncMock(return_value=RetestResult(True, "好")))
        patcher = mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_collapsed_panel_groups_the_green_ones(self):
        owner_alerts.emit("scraper", "article", "2 小時沒推送")
        owner_alerts.register("web_search", title="WEB", status=lambda: Status("watch", "duckduckgo 暫避"),
                              retest=mock.AsyncMock(return_value=RetestResult(True, "好")))
        view = await admin_status.render_status()
        self.assertTrue(view.is_persistent())
        text = layout_text(view)
        self.assertIn(f"1 項要你處理、1 項觀察中、{len(admin_status.KIND_ORDER) - 2} 項正常", text)
        self.assertIn("🔴 **SCRAPER**", text)
        self.assertIn("🟡 **WEB**", text)
        self.assertIn(f"🟢 正常 {len(admin_status.KIND_ORDER) - 2} 項：", text)
        self.assertNotIn("🟢 **DISCORD_PERM**", text, "正常的收成一行")
        ids = ids_of(view)
        self.assertIn("owner:panel:0:scraper:article", ids, "有警報的那項重測帶那一把的 key")
        self.assertIn("owner:panel:0:web_search:*", ids)
        self.assertIn("owner:status:expand", ids)
        for action in ("all", "refresh", "details", "maintenance"):
            self.assertIn(f"owner:status:{action}", ids)
        self.assertNotIn("owner:status:collapse", ids)
        self.assertIn("console:home", ids, "面板是主控台的一個畫面，要有回主控台")
        self.assertEqual(ids.count("owner:status:expand"), 1, "「展開」只在收合那一列右邊；底排再放一顆同 id 的，Discord 會整則退件")
        assert_unique_ids(self, view)
        all_red = await admin_status.render_status()
        assert_unique_ids(self, all_red)
        self.assertEqual(view.children[0].accent_colour, discord.Color.red(), "整體顏色跟最壞的走")

    async def test_expanded_panel_lists_everything_within_the_component_limit(self):
        view = await admin_status.render_status(expanded=True, headline="🔁 全部重測：9 項正常")
        text = layout_text(view)
        for kind in admin_status.KIND_ORDER:
            self.assertIn(f"🟢 **{kind.upper()}**", text)
        self.assertIn("全部重測：9 項正常", text, "結果寫在面板最上面")
        ids = ids_of(view)
        self.assertIn("owner:status:collapse", ids)
        for action in ("refresh1", "all1", "details1", "maintenance1"):
            self.assertIn(f"owner:status:{action}", ids, "按鈕記得面板是展開的")
        self.assertIn("owner:panel:1:web_search:*", ids, "放得下的前幾項帶重測按鈕、記得面板是展開的")
        self.assertEqual(view.children[0].accent_colour, discord.Color.green())
        components = view.to_components()
        self.assertLessEqual(view._total_children, 40)
        self.assertEqual(len(components), 3, "一個容器加兩排按鈕（一排最多 5 顆）")
        assert_unique_ids(self, view)
        self.assertNotIn("owner:status:expand", ids, "展開中沒有「展開」")
        self.assertLessEqual(view.content_length(), 4000)

    def test_custom_ids_round_trip(self):
        button = admin_status.PanelRetestButton("pgvector", "raw flush", True)
        m = admin_status.PanelRetestButton.__discord_ui_compiled_template__.fullmatch(button.item.custom_id)
        self.assertEqual((m["expanded"], m["kind"], m["key"]), ("1", "pgvector", "raw_flush"))
        self.assertIsNotNone(admin_status.StatusButton.__discord_ui_compiled_template__.fullmatch(admin_status.STATUS_REFRESH_ID),
                             "舊面板上的重新整理照樣能按")
        m = admin_status.StatusButton.__discord_ui_compiled_template__.fullmatch("owner:status:details1:2")
        self.assertEqual((m["action"], m["expanded"], m["page"]), ("details", "1", "2"))
        button = admin_status.StatusButton("details", True, 2, label="下一頁 ▶")
        self.assertEqual(button.item.custom_id, "owner:status:details1:2")
        self.assertEqual(admin_status.StatusButton("refresh", False, label="重新整理").item.custom_id, "owner:status:refresh")

    async def test_buttons_refuse_strangers_and_redraw_for_the_owner(self):
        stranger = make_interaction(user_id=7)
        await admin_status.StatusButton("refresh", label="重新整理").callback(stranger)
        stranger.response.edit_message.assert_not_awaited()
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        stranger = make_interaction(user_id=7)
        await admin_status.PanelRetestButton("pgvector", "*", False).callback(stranger)
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        owner = make_interaction()
        await admin_status.StatusButton("expand", label="展開").callback(owner)
        kwargs = owner.response.edit_message.await_args.kwargs
        self.assertEqual(set(kwargs), {"view", "content", "embed"}, "舊的 embed 版面板按下去也要換得成新版版面")
        self.assertIsNone(kwargs["content"])
        self.assertIsNone(kwargs["embed"])
        self.assertIn("owner:status:collapse", ids_of(kwargs["view"]))

    async def test_a_tenth_kind_keeps_the_buttons_that_matter(self):
        """登記表再多一項（market），全部展開時每項都帶按鈕放不下：正常的那幾項改成一行字，有事的那項照樣有自己的重測按鈕。"""
        owner_alerts.register("market", title="MARKET", status=lambda: Status("watch", "匯入還沒做完"),
                              retest=mock.AsyncMock())
        view = await admin_status.render_status(expanded=True)
        self.assertLessEqual(view._total_children, 40)
        text = layout_text(view)
        for kind in list(admin_status.KIND_ORDER) + ["market"]:
            self.assertIn(f"**{kind.upper()}**", text)
        self.assertNotIn("放不下", text)
        self.assertIn("owner:panel:1:market:*", ids_of(view))
        assert_unique_ids(self, view)

    async def test_more_kinds_than_fit_are_folded_into_one_line(self):
        """登記表是開放的：要處理的多到連按鈕都放不下時，面板不能炸（40 個元件上限），放不下的收成一行請按看詳細。"""
        for extra in ("ytdlp", "loop_crash", "disk", "a1", "a2", "a3", "a4", "a5", "a6", "a7"):
            owner_alerts.register(extra, title=extra.upper(), status=lambda: Status("alert", "x"), retest=mock.AsyncMock())
        view = await admin_status.render_status(expanded=True, headline="🔁 全部重測")
        self.assertLessEqual(view._total_children, 40)
        text = layout_text(view)
        for kind in list(admin_status.KIND_ORDER) + ["ytdlp", "loop_crash", "disk", "a1", "a7"]:
            self.assertIn(kind.upper(), text, f"{kind} 要出現在面板上（列或收成的那行）")
        self.assertIn("放不下，按「看詳細」", text)
        view = await admin_status.render_status(expanded=False)
        self.assertLessEqual(view._total_children, 40)

    async def test_text_stays_within_the_discord_limit(self):
        for kind in admin_status.KIND_ORDER:
            owner_alerts.register(kind, title=kind.upper(), status=lambda: Status("alert", "壞" * 700), retest=mock.AsyncMock())
        view = await admin_status.render_status(expanded=True, headline="h" * 600)
        text = layout_text(view)
        self.assertLessEqual(len(text), 4000)
        self.assertIn("…（看詳細）", text, "截掉的要說完整內容在看詳細")

    async def test_retest_all_runs_every_kind_and_redraws(self):
        order = []

        def retest_for(kind, ok=True):
            async def run(key):
                order.append(kind)
                return RetestResult(ok, "好" if ok else "還是壞")
            return run
        for kind in admin_status.KIND_ORDER:
            owner_alerts.register(kind, title=kind.upper(), status=lambda: "ok", retest=retest_for(kind, ok=kind != "intel"))
        interaction = make_interaction()
        await admin_status.retest_all(interaction)
        interaction.response.defer.assert_awaited_once()
        self.assertEqual(order[-3:], ["image_read", "ambient", "lemonade"], "會拿顯示卡的最後測，模型後端最後一個")
        self.assertEqual(sorted(order), sorted(admin_status.KIND_ORDER))
        interaction.response.edit_message.assert_not_awaited()
        text = layout_text(interaction.edit_original_response.await_args.kwargs["view"])
        self.assertIn(f"全部重測：{len(admin_status.KIND_ORDER) - 1} 項正常、1 項還是壞、0 項沒測到（INTEL）", text)

    async def test_details_is_a_paged_screen_on_the_same_message(self):
        """看詳細換在面板這一則上：每一項的完整說明、還沒解除的警報；太長就分頁（上一頁／下一頁），回上一層回到面板。"""
        owner_alerts.emit("pgvector", "raw", "原始備份連續 3 輪寫不進去")
        interaction = make_interaction()
        await admin_status.StatusButton("details", True, label="看詳細").callback(interaction)
        interaction.response.send_message.assert_not_awaited()
        interaction.followup.send.assert_not_awaited()
        kwargs = interaction.response.edit_message.await_args.kwargs
        self.assertIsNone(kwargs["content"])
        text = layout_text(kwargs["view"])
        self.assertIn("🔴 **PGVECTOR**", text)
        self.assertIn("還沒解除的警報", text)
        self.assertIn("原始備份連續 3 輪寫不進去", text)
        self.assertIn("第 1／1 頁", text)
        self.assertEqual([i for i in ids_of(kwargs["view"]) if i], ["owner:status:refresh1"], "一頁放得下就只有回上一層，回去時面板還是展開的")

        for kind in admin_status.KIND_ORDER:
            owner_alerts.register(kind, title=kind.upper(), status=lambda: Status("alert", "壞" * 900), retest=mock.AsyncMock())
        view = await admin_status.render_details(page=99)
        text = layout_text(view)
        self.assertLessEqual(view.content_length(), 4000)
        page = re.search(r"第 (\d+)／(\d+) 頁", text)
        self.assertIsNotNone(page)
        self.assertGreater(int(page.group(2)), 1)
        self.assertEqual(page.group(1), page.group(2), "頁碼超過夾回最後一頁")
        last = int(page.group(2)) - 1                                   # custom_id 的頁碼從 0 起算
        ids = ids_of(view)
        self.assertIn(f"owner:status:details:{last - 1}", ids, "上一頁")
        self.assertIn(f"owner:status:details:{last}", ids, "最後一頁的下一頁指著自己、灰掉")
        buttons = {getattr(c, "item", c).custom_id: getattr(c, "item", c) for c in view.walk_children() if isinstance(getattr(c, "item", c), discord.ui.Button)}
        self.assertTrue(buttons[f"owner:status:details:{last}"].disabled)
        self.assertFalse(buttons[f"owner:status:details:{last - 1}"].disabled)
        first = layout_text(await admin_status.render_details(page=0))
        self.assertIn(f"第 1／{page.group(2)} 頁", first)
        self.assertNotEqual(first, text, "每頁內容不同")

    async def test_a_failing_screen_is_rescued_with_a_minimal_panel(self):
        """畫面算到一半出錯：不能漏到 discord.py 變「此互動失敗」，換成只剩「重新整理」「回主控台」的畫面並標錯誤。"""
        with mock.patch.object(admin_status, "render_details", mock.AsyncMock(side_effect=RuntimeError("boom"))):
            interaction = make_interaction()
            with self.assertLogs("commands.admin_status", "ERROR"):
                await admin_status.StatusButton("details", True, label="看詳細").callback(interaction)
        view = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIn("操作失敗（RuntimeError）", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["owner:status:refresh1", "console:home"], "救援畫面不再算狀態，不會再失敗")
        interaction.response.send_message.assert_not_awaited()

    async def test_maintenance_confirms_on_the_same_message_then_runs(self):
        """「跑今天的 04:00 維護」先把面板換成確認畫面（確定跑／取消都在這一則上）；確定後背景跑、面板最上面寫一行。"""
        interaction = make_interaction(guilds=[SimpleNamespace(id=1)])
        await admin_status.StatusButton("maintenance", True, label="跑今天的 04:00 維護").callback(interaction)
        interaction.response.send_message.assert_not_awaited()
        view = interaction.response.edit_message.await_args.kwargs["view"]
        self.assertIn("補跑今天的 04:00 維護", layout_text(view))
        self.assertEqual([i for i in ids_of(view) if i], ["owner:status:go1", "owner:status:refresh1"], "確定跑、取消（回展開的面板）")

        run_once = mock.AsyncMock(return_value=True)
        informed = []
        # 背景跑的換成直接排進事件迴圈：下面讓出一次（sleep(0)）就跑完，才測得到做完的那行通知
        with mock.patch("llm.persona.daily_maintenance.run_once", run_once), \
                mock.patch("llm.persona.daily_maintenance.is_running", return_value=False), \
                mock.patch.object(admin_status.owner_alerts, "inform", lambda *a: informed.append(a)), \
                mock.patch.object(admin_status, "spawn", lambda coro, name=None: __import__("asyncio").ensure_future(coro)):
            confirm = make_interaction(guilds=[SimpleNamespace(id=1)])
            await admin_status.StatusButton("go", True, label="確定跑").callback(confirm)
            await __import__("asyncio").sleep(0)
        panel = confirm.response.edit_message.await_args.kwargs["view"]
        self.assertIn("開始跑維護", layout_text(panel))
        self.assertIn("owner:status:collapse", ids_of(panel), "回到展開的面板")
        confirm.response.send_message.assert_not_awaited()
        run_once.assert_awaited_once()
        self.assertEqual(informed[0][:2], ("maintenance", "manual"))
        self.assertIn("做完了", informed[0][2])

        with mock.patch("llm.persona.daily_maintenance.is_running", return_value=True), \
                mock.patch("llm.persona.daily_maintenance.run_once", run_once):
            again = make_interaction(guilds=[SimpleNamespace(id=1)])
            await admin_status.StatusButton("go", False, label="確定跑").callback(again)
        self.assertIn("已經有一輪維護在跑", layout_text(again.response.edit_message.await_args.kwargs["view"]))
        self.assertEqual(run_once.await_count, 1, "有一輪在跑就不再跑")


class NoHomeGuildTests(unittest.IsolatedAsyncioTestCase):
    """私訊裡找不到服務的伺服器時那句照 no_home_guild_reason：剛連上、資料還沒到是請稍等，不是「不只一個伺服器」。"""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.shell = SimpleNamespace(id=1, owner_id=None, unavailable=True)
        self.two = [SimpleNamespace(id=1, owner_id=OWNER), SimpleNamespace(id=2, owner_id=OWNER)]

    async def test_running_the_maintenance_from_dms(self):
        from utils.discord_members import GUILD_LOADING, NO_HOME_GUILD
        for guilds, expected in (([self.shell], GUILD_LOADING), (self.two, NO_HOME_GUILD)):
            confirm = make_interaction(guilds=guilds)
            with mock.patch("llm.persona.daily_maintenance.run_once", mock.AsyncMock()) as run_once:
                await admin_status.StatusButton("go", True, label="確定跑").callback(confirm)
            self.assertEqual(expected, confirm.response.send_message.await_args.kwargs["content"])
            run_once.assert_not_awaited()

    async def test_starting_a_persona_test_from_dms(self):
        from commands.personality_commands import PersonalityCommands
        from utils.discord_members import GUILD_LOADING, NO_HOME_GUILD
        for guilds, expected in (([self.shell], GUILD_LOADING), (self.two, NO_HOME_GUILD)):
            reply = await PersonalityCommands.start_persona_test(None, make_interaction(guilds=guilds), SimpleNamespace(id=7))
            self.assertEqual(expected, reply)


class FakeConfig:
    def __init__(self, data):
        self.data = data

    def load_config(self, caller="unknown"):
        return dict(self.data)

    async def get_configured_id(self, key, caller="unknown"):
        value = self.data.get(key)
        return int(value) if value else None


def perms(**overrides):
    base = dict(view_channel=True, send_messages=True, embed_links=True, attach_files=True,
                send_messages_in_threads=True, create_public_threads=True, connect=True, speak=True)
    base.update(overrides)
    return SimpleNamespace(**base)


class KindTests(unittest.IsolatedAsyncioTestCase):
    """各項各自的判準，用假的 bot 與假的現況。"""

    def setUp(self):
        admin_status._LAST_PROBE.clear()
        self.addCleanup(admin_status._LAST_PROBE.clear)
        self.config = FakeConfig({"article_monitor_channel_id": 11, "trade_forum_channel_id": 22,
                                  "event_schedule_enabled": True, "event_schedule_dry_run": True})
        self.registry = [
            ChannelSetting("官方文章更新", TEXT, "article_monitor_channel_id", discord.Color.blue(), "公告"),
            ChannelSetting("交易頻道", FORUM, "trade_forum_channel_id", discord.Color.blue(), "交易"),
            ChannelSetting("AI 插話頻道", TEXT, "ambient_chat_channel_id", discord.Color.blue(), "插話"),
        ]
        self.channel_perms = {11: perms(), 22: perms()}
        channels = {cid: SimpleNamespace(id=cid, type=TEXT if cid == 11 else FORUM,
                                         permissions_for=lambda me, cid=cid: self.channel_perms[cid]) for cid in (11, 22)}
        self.guild = SimpleNamespace(id=1, channels=list(channels.values()), get_channel=channels.get,
                                     me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_events=True, kick_members=True)))
        self.bot = SimpleNamespace(guilds=[self.guild], get_cog=lambda name: None, _notify_server=object(),
                                   telegram_relay_worker=None, failed_extensions=[])
        #: search-mcp 回報的瀏覽器備援現況（None＝這個行程還沒查過）；別的測試檔查過網路也不會帶進來
        self.browser_layer = None
        for p in (mock.patch.object(channel_registry, "_REGISTRY", self.registry),
                  mock.patch.object(channel_registry, "ChannelConfig", self.config),
                  mock.patch.object(admin_status, "ChannelConfig", self.config),
                  mock.patch.object(admin_status, "last_browser_status", lambda: self.browser_layer),
                  mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})):
            p.start()
            self.addCleanup(p.stop)

    async def test_discord_permissions(self):
        self.assertEqual((await admin_status.discord_perm_status(self.bot)).level, "ok")
        self.channel_perms[22] = perms(attach_files=False)
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual(status.level, "watch")
        self.assertIn("附加檔案", status.text)
        self.channel_perms[11] = perms(send_messages=False)
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual(status.level, "alert")
        self.assertIn("官方文章更新（<#11>）缺「發送訊息」", status.text)
        self.channel_perms[11] = perms(view_channel=False)
        self.assertIn("官方文章更新（<#11>）缺「檢視頻道」", (await admin_status.discord_perm_status(self.bot)).text,
                      "用 Discord 介面上的名稱，跟讀不到頻道時講的一樣")
        self.channel_perms[11] = perms()
        self.guild.me.guild_permissions.manage_events = False
        self.assertEqual((await admin_status.discord_perm_status(self.bot)).level, "watch", "dry_run 中缺管理活動只是觀察")
        self.config.data["event_schedule_dry_run"] = False
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual(status.level, "alert")
        self.assertIn("管理活動", status.text)
        self.guild.get_channel = lambda cid: None
        self.assertIn("找不到頻道", (await admin_status.discord_perm_status(self.bot)).text)

    async def test_a_kept_foreign_server_does_not_skip_the_permission_check(self):
        # 群主按了「留著」的別人的伺服器也在 bot.guilds 裡：服務的只有一個，照樣檢查它的權限
        self.guild.owner_id = OWNER
        self.bot.guilds = [SimpleNamespace(id=900, owner_id=7), self.guild]
        self.channel_perms[11] = perms(send_messages=False)
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual("alert", status.level, status.text)
        self.assertIn("官方文章更新（<#11>）缺「發送訊息」", status.text)

    async def test_the_sponsor_channel_needs_the_thread_permissions(self):
        self.registry.append(ChannelSetting("乾爹頻道", TEXT, "sponsor_channel_id", discord.Color.magenta(), "乾爹"))
        self.config.data["sponsor_channel_id"] = 11
        full = dict(create_private_threads=True, manage_threads=True, pin_messages=True, read_message_history=True)
        self.channel_perms[11] = perms(**full)
        self.assertEqual("ok", (await admin_status.discord_perm_status(self.bot)).level)

        # Discord 把釘選從「管理訊息」拆出來了：只有管理訊息釘不了
        self.channel_perms[11] = perms(**{**full, "pin_messages": False, "manage_messages": True})
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual("alert", status.level, "只有管理訊息要紅")
        self.assertIn("乾爹頻道（<#11>）缺「釘選訊息」", status.text)

        # 翻殘留面板、讀釘選都要讀取訊息歷史
        self.channel_perms[11] = perms(**{**full, "read_message_history": False})
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual("alert", status.level)
        self.assertIn("乾爹頻道（<#11>）缺「讀取訊息歷史」", status.text)

        self.channel_perms[11] = perms(**{**full, "create_private_threads": False, "pin_messages": False})
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual("alert", status.level)
        self.assertIn("乾爹頻道（<#11>）缺「建立私人討論串、釘選訊息」", status.text)
        self.assertNotIn("官方文章更新（<#11>）缺", status.text, "別的功能綁同一個頻道不另外要求")

    async def test_list_items_are_skipped_by_the_channel_checks(self):
        """清單類（夜間不讀的頻道）的值是一串 id：權限與設定檢查只看單一頻道的項目，不會把清單當成頻道 id 讀。"""
        channel_registry.register_list("夜間不讀的頻道", channel_registry.KNOWLEDGE_EXCLUDE_KEY, pick_types=(TEXT,),
                                       color=discord.Color.dark_grey(), desc="夜間")
        self.config.data[channel_registry.KNOWLEDGE_EXCLUDE_KEY] = [11, 22]
        status = await admin_status.discord_perm_status(self.bot)
        self.assertEqual(status.level, "ok")
        self.assertNotIn("夜間不讀", status.text)
        with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(
                telegram_filter_mode="on", ambient_search_mode="dry_run", askai_intel_search_mode="on", askai_web_search_mode="tool")):
            status = await admin_status.settings_status(self.bot)
        self.assertIn("沒綁的頻道：AI 插話頻道", status.text)
        self.assertNotIn("夜間不讀", status.text, "清單類不算沒綁")

    def test_scraper_quiet_thresholds(self):
        # 門檻：公告 45 分鐘、其他來源 3 小時；下面各取超過一點的 1 小時、4 小時
        now = time.time()
        with mock.patch.object(admin_status.notify_server, "last_notify_at",
                               return_value={"article": now - 60, "bahamut": now - 4 * 3600}), \
                mock.patch.object(admin_status.notify_server, "rejected_count", return_value=0), \
                mock.patch.object(admin_status, "_STARTED", now - 60):
            status = admin_status.scraper_status(self.bot)
        self.assertEqual(status.level, "watch", "巴哈 4 小時沒推送＝觀察")
        self.assertIn("bahamut", status.text)
        with mock.patch.object(admin_status.notify_server, "last_notify_at", return_value={"article": now - 3600}), \
                mock.patch.object(admin_status.notify_server, "rejected_count", return_value=0), \
                mock.patch.object(admin_status, "_STARTED", now - 60):
            status = admin_status.scraper_status(self.bot)
        self.assertEqual(status.level, "alert", "公告 1 小時沒推送＝紅")
        self.bot._notify_server = None
        self.assertEqual(admin_status.scraper_status(self.bot).level, "alert")

    def test_web_search_levels(self):
        # 暫避表在 search-mcp：面板顯示最近一次查詢時它回報的那份，不連線
        now = time.time()
        with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_web_search_mode="off")):
            self.assertEqual(admin_status.web_search_status(self.bot).level, "ok")
        tool = mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_web_search_mode="tool"))
        with tool, mock.patch.object(admin_status, "last_blocked_engines",
                                     return_value=(now - 60, {"duckduckgo": now + 600.0})):
            status = admin_status.web_search_status(self.bot)
        self.assertEqual(status.level, "watch")
        self.assertIn("duckduckgo 暫避到", status.text)
        with tool, mock.patch.object(admin_status, "last_blocked_engines",
                                     return_value=(now - 3600, {"duckduckgo": now - 10.0})):
            status = admin_status.web_search_status(self.bot)
        self.assertEqual(status.level, "ok", "到點的不算")
        self.assertIn(f"{admin_status._stamp(now - 3600)} 看到的", status.text, "這是那個時候的快照，不是現況")
        with tool, mock.patch.object(admin_status, "last_blocked_engines", return_value=None):
            status = admin_status.web_search_status(self.bot)
        self.assertEqual(status.level, "ok")
        self.assertIn("還沒查過", status.text)

    def test_web_search_shows_the_browser_fallback_and_turns_yellow_when_an_engine_rests(self):
        now = time.time()
        tool = mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_web_search_mode="tool"))
        quiet = mock.patch.object(admin_status, "last_blocked_engines", return_value=(now - 60, {}))

        def layer(**more):
            engines = {"bing": {"label": "Bing", "used": 2, "limit": 25, "until": 0.0, "reason": "", "since": 0.0},
                       "duckduckgo": {"label": "DuckDuckGo", "used": 5, "limit": 25, "until": 0.0, "reason": "", "since": 0.0}}
            return {"at": now - 60, "mode": "on", "used": 7, "limit": 60, "problem": "", "engines": engines, **more}

        with tool, quiet:
            plain = admin_status.web_search_status(self.bot)
            self.browser_layer = layer()
            healthy = admin_status.web_search_status(self.bot)
            self.browser_layer = layer(mode="off")
            off = admin_status.web_search_status(self.bot)
            rested = layer()
            rested["engines"]["bing"].update(until=now + 3600, reason="blocked")
            rested["engines"]["duckduckgo"].update(until=now - 5, reason="layout")
            self.browser_layer = rested
            resting = admin_status.web_search_status(self.bot)
            self.browser_layer = layer(problem="瀏覽器服務連不上（ClientConnectorError）")
            down = admin_status.web_search_status(self.bot)
        self.assertNotIn("瀏覽器備援", plain.text, "還沒查過：不知道那一層的樣子，不寫")
        self.assertEqual(healthy.level, "ok")
        self.assertIn("瀏覽器備援今天開了 7/60 頁", healthy.text)
        self.assertIn(f"{admin_status._stamp(now - 60)} 看到的", healthy.text)
        self.assertEqual((off.level, "瀏覽器備援關著" in off.text), ("ok", True))
        self.assertEqual(resting.level, "watch", "SearXNG 正常、備援有引擎停用：標黃")
        self.assertIn(f"Bing 停用到 {admin_status._stamp(now + 3600)}（被要求驗證）", resting.text)
        self.assertNotIn("DuckDuckGo 停用", resting.text, "到點的不算")
        self.assertEqual(down.level, "watch")
        self.assertIn("連不上", down.text)

        self.browser_layer = rested
        with tool, mock.patch.object(admin_status, "last_blocked_engines", return_value=(now - 60, {"yahoo": now + 600.0})):
            self.assertEqual(admin_status.web_search_status(self.bot).level, "watch")
        admin_status._remember("web_search", Status("alert", "SearXNG 這次壞了：timeout"))
        with tool, quiet:
            self.assertEqual(admin_status.web_search_status(self.bot).level, "alert", "SearXNG 那一段紅的照紅，不被蓋成黃")
        self.assertIn(admin_status.WEB_ALERT_KIND, admin_status.KIND_ORDER, "引擎停用的警報發在面板上有的那一項")

    @staticmethod
    def _web_reply(results=0, *, error=None, silent=(), **meta):
        from llm.retrievers.web import WebResult, WebRetrievalOutcome
        hits = [WebResult(title="t", url=f"https://n.example/{n}", snippet="s", engine="yahoo") for n in range(results)]
        return WebRetrievalOutcome(results=hits, answers=[],
                                   meta={"error": error, "engines": "yahoo,duckduckgo",
                                         "unresponsive_engines": [list(item) for item in silent], **meta})

    async def test_web_search_retest_asks_search_mcp_to_clear_its_blocked_engines(self):
        asked = []

        async def remote(query, **kw):
            asked.append(kw)
            return self.web_reply

        self.web_reply = self._web_reply(2, silent=[("duckduckgo", "CAPTCHA")], cleared_engines=["duckduckgo"])
        with mock.patch.object(admin_status, "remote_search_web", remote):
            result = await admin_status.web_search_retest(self.bot, "*")
            self.assertEqual(asked, [{"reset_blocked": True, "browser": False}],
                             "清的是 search-mcp 那份暫避表，不帶號碼牌；不走瀏覽器備援（查到了會把 SearXNG 壞掉蓋過去）")
            self.assertTrue(result.ok, "一部分引擎沒回應但查得到：算好的")
            self.assertIn("已清掉 duckduckgo 的暫避", result.text)
            self.assertIn("1 個引擎沒回應", result.text)
            self.assertNotIn("瀏覽器備援", result.text)
            self.browser_layer = {"at": time.time(), "mode": "on", "used": 3, "limit": 60, "problem": "", "engines": {
                "bing": {"label": "Bing", "used": 3, "limit": 25, "until": time.time() + 600, "reason": "layout", "since": 1.0}}}
            result = await admin_status.web_search_retest(self.bot, "browser_bing")
            self.assertTrue(result.ok, "重測看的是 SearXNG")
            self.assertIn("Bing 停用到", result.text, "那一層還停用著的引擎接在後面講")
            self.assertIn("可能改版", result.text)
            self.browser_layer = None
            self.web_reply = self._web_reply(error="搜尋服務連不上或逾時（ConnectError）", not_searched=True)
            result = await admin_status.web_search_retest(self.bot, "*")
        self.assertFalse(result.ok)
        self.assertIn("search-mcp 沒查成", result.text)
        with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_web_search_mode="tool")):
            self.assertEqual(admin_status.web_search_status(self.bot).level, "alert", "剛探測失敗，狀態列也紅")

    async def test_web_search_retest_is_red_when_search_mcp_answers_but_searxng_did_not_search(self):
        broken = {
            "SearXNG 逾時": (self._web_reply(error="timeout"), "timeout"),
            "SearXNG 回 5xx": (self._web_reply(error="http_502"), "http_502"),
            "要用的引擎全沒回應（沒有錯誤碼、0 筆）": (
                self._web_reply(silent=[("yahoo", "timeout"), ("duckduckgo", "CAPTCHA")]), "引擎全沒回應"),
            "主搜的引擎全沒回應、補查也逾時": (
                self._web_reply(silent=[("yahoo", "timeout"), ("duckduckgo", "CAPTCHA")],
                                fallback={"attempted": True, "result_count": 0, "error": "timeout", "broken": "timeout"}),
                "引擎全沒回應"),
        }
        for label, (reply, reason) in broken.items():
            with self.subTest(label), mock.patch.object(admin_status, "remote_search_web",
                                                        mock.AsyncMock(return_value=reply)):
                result = await admin_status.web_search_retest(self.bot, "*")
                self.assertFalse(result.ok)
                self.assertIn("SearXNG 這次壞了", result.text)
                self.assertIn(reason, result.text)
        fine = {"引擎都回了、0 筆": self._web_reply(), "一個引擎回 0 筆、另一個被擋": self._web_reply(silent=[("duckduckgo", "CAPTCHA")]),
                "主搜的引擎全沒回應、補查正常回 0 筆": self._web_reply(
                    silent=[("yahoo", "timeout"), ("duckduckgo", "CAPTCHA")],
                    fallback={"attempted": True, "result_count": 0, "error": None, "broken": None})}
        for label, reply in fine.items():
            with self.subTest(label), mock.patch.object(admin_status, "remote_search_web",
                                                        mock.AsyncMock(return_value=reply)):
                self.assertTrue((await admin_status.web_search_retest(self.bot, "*")).ok)

    async def test_web_search_retest_says_when_the_shared_key_is_not_set(self):
        from llm.retrievers.intel import client as intel_client
        from sys_settings.notify_settings import NotifyServerSettings

        no_key = mock.patch.object(intel_client, "NotifyServerSettings", lambda: NotifyServerSettings(search_relay_key=""))
        sent = mock.patch.object(intel_client, "_connect", side_effect=AssertionError("金鑰沒設不該送出"))
        with no_key, sent, self.assertLogs("llm.retrievers.intel.client", "WARNING"):
            result = await admin_status.web_search_retest(self.bot, "*")
        self.assertFalse(result.ok)
        self.assertIn("NOTIFY_SEARCH_RELAY_KEY", result.text, "群主看得出是金鑰沒設")

    def test_gpu_lock_levels(self):
        # 沒人拿、bot 自己用＝綠；別的行程拿著、產圖佔著＝黃；別的行程佔滿 15 分鐘、bot 改成不等直接打（skip_remaining_s）＝紅
        cases = [
            ({"holder": None, "locked_here": False, "other_process": False, "skip_remaining_s": 0.0}, "ok"),
            ({"holder": "llm", "locked_here": True, "other_process": None, "skip_remaining_s": 0.0}, "ok"),
            ({"holder": None, "locked_here": False, "other_process": True, "skip_remaining_s": 0.0}, "watch"),
            ({"holder": "imagegen", "locked_here": True, "other_process": None, "skip_remaining_s": 0.0}, "watch"),
            ({"holder": None, "locked_here": False, "other_process": True, "skip_remaining_s": 500.0}, "alert"),
        ]
        for state, level in cases:
            with mock.patch.object(admin_status.gpu_gate, "cross_process_status", return_value=state):
                self.assertEqual(admin_status.gpu_lock_status(self.bot).level, level, state)

    def test_pgvector_levels(self):
        with mock.patch.object(admin_status.raw_message_store, "flush_health",
                               return_value={"last_ok_at": time.time() - 30, "consecutive_failures": 0, "buffered": 2}), \
                mock.patch.object(admin_status.store_chat, "buffer_status",
                                  return_value={"size": 0, "edits": 0, "paused_s": 0.0, "dropped": 0}):
            self.assertEqual(admin_status.pgvector_status(self.bot).level, "ok")
        with mock.patch.object(admin_status.raw_message_store, "flush_health",
                               return_value={"last_ok_at": None, "consecutive_failures": 3, "buffered": 80}), \
                mock.patch.object(admin_status.store_chat, "buffer_status",
                                  return_value={"size": 17, "edits": 0, "paused_s": 120.0, "dropped": 0}):
            status = admin_status.pgvector_status(self.bot)
        self.assertEqual(status.level, "alert")
        self.assertIn("連續 3 輪寫不進去", status.text)
        self.assertIn("放回 17 則", status.text)

    def test_telegram_levels(self):
        self.assertEqual(admin_status.telegram_status(self.bot).level, "alert", "worker 沒在跑")
        self.bot.telegram_relay_worker = SimpleNamespace(
            running=True, status=lambda: {"running": True, "listening": True, "queued": 3, "processing": 0, "last_polled_pk": 9})
        self.assertEqual(admin_status.telegram_status(self.bot).level, "ok")
        admin_status._LAST_PROBE["telegram_scraper"] = (time.time() - 60, Status("alert", "查 telegram_messages 失敗"))
        status = admin_status.telegram_status(self.bot)
        self.assertEqual(status.level, "alert", "一小時內的探測失敗算")
        self.assertIn("探測：查 telegram_messages 失敗", status.text)
        admin_status._LAST_PROBE["telegram_scraper"] = (time.time() - 7200, Status("alert", "查 telegram_messages 失敗"))
        status = admin_status.telegram_status(self.bot)
        self.assertEqual(status.level, "ok", "兩小時前的探測不再影響燈號，只留註記")
        self.assertIn("探測：", status.text)
        self.bot.telegram_relay_worker.status = lambda: {"running": True, "listening": False, "queued": 0, "processing": 0, "last_polled_pk": 9}
        self.assertEqual(admin_status.telegram_status(self.bot).level, "alert")

    async def test_telegram_retest_restarts_through_the_bot_hook(self):
        latest = SimpleNamespace(timestamp=lambda: time.time() - 600, astimezone=lambda tz: SimpleNamespace(strftime=lambda f: "11-01 09:00"))
        worker = SimpleNamespace(running=True, repository=SimpleNamespace(latest_message_time=mock.AsyncMock(return_value=latest)))

        async def start():
            self.bot.telegram_relay_worker = worker
        self.bot.start_telegram_relay = mock.AsyncMock(side_effect=start)
        result = await admin_status.telegram_retest(self.bot, "*")
        self.bot.start_telegram_relay.assert_awaited_once()
        self.assertTrue(result.ok)
        self.assertIn("11-01 09:00", result.text)

    def test_scraper_rejections_only_count_when_recent(self):
        now = time.time()
        with mock.patch.object(admin_status.notify_server, "last_notify_at", return_value={"article": now - 60}), \
                mock.patch.object(admin_status.notify_server, "rejected_count", return_value=3), \
                mock.patch.object(admin_status.notify_server, "last_rejected_at", return_value=now - 2 * 3600):
            self.assertEqual(admin_status.scraper_status(self.bot).level, "ok", "兩小時前被拒的不算，修好就會綠")
        with mock.patch.object(admin_status.notify_server, "last_notify_at", return_value={"article": now - 60}), \
                mock.patch.object(admin_status.notify_server, "rejected_count", return_value=3), \
                mock.patch.object(admin_status.notify_server, "last_rejected_at", return_value=now - 60):
            status = admin_status.scraper_status(self.bot)
        self.assertEqual(status.level, "watch")
        self.assertIn("密鑰不符被拒", status.text)

    async def test_settings_levels(self):
        with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(
                telegram_filter_mode="on", ambient_search_mode="dry_run", askai_intel_search_mode="on", askai_web_search_mode="tool")):
            status = await admin_status.settings_status(self.bot)
            self.assertEqual(status.level, "watch", "活動排程 dry_run＝觀察")
            self.assertIn("dry_run", status.text)
            self.assertIn("AI 插話頻道沒綁", status.text)
            self.bot.failed_extensions = ["commands.llm_commands"]
            status = await admin_status.settings_status(self.bot)
            self.assertEqual(status.level, "alert")
            self.assertIn("llm_commands", status.text)
            self.bot.failed_extensions = []
            with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
                self.assertIn("OWNER_ID 沒設", (await admin_status.settings_status(self.bot)).text)
            self.assertNotIn("別款遊戲名單", status.text)
            with mock.patch.object(admin_status, "other_games_problem", return_value="ValidationError"):
                status = await admin_status.settings_status(self.bot)
            self.assertIn("別款遊戲名單讀不到", status.text)
            self.assertIn("ValidationError", status.text)

    async def test_tool_access_table_problems_show_on_the_settings_line(self):
        """工具授權表一律不給工具＝紅、沿用上一次或缺了功能的列＝黃，說是哪個問題；沒問題不提。"""
        self.config.data.update(event_schedule_dry_run=False, ambient_chat_channel_id=33)
        switch = SimpleNamespace(telegram_filter_mode="on", ambient_search_mode="on", askai_intel_search_mode="on",
                                 askai_web_search_mode="tool")
        problem = admin_status.tool_access.TableProblem
        self.enterContext(mock.patch.object(admin_status, "other_games_problem", return_value=None))
        with mock.patch.object(admin_status.switches, "current", return_value=switch):
            with mock.patch.object(admin_status.tool_access, "table_problem", return_value=None):
                status = await admin_status.settings_status(self.bot)
            self.assertEqual("ok", status.level, status.text)
            self.assertNotIn("授權表", status.text)
            for denies_all, level in ((True, "alert"), (False, "watch")):
                with self.subTest(denies_all=denies_all):
                    with mock.patch.object(admin_status.tool_access, "table_problem",
                                           return_value=problem("工具授權表寫壞了（askai2）", denies_all)):
                        status = await admin_status.settings_status(self.bot)
                    self.assertEqual(level, status.level)
                    self.assertIn("工具授權表寫壞了（askai2）", status.text)

    async def test_probe_results_feed_the_status_line(self):
        with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_intel_search_mode="on", ambient_search_mode="off")):
            self.assertIn("還沒探測過", admin_status.intel_status(self.bot).text)
            with mock.patch.object(admin_status, "prepare_intel_session", mock.AsyncMock(return_value=None)):
                result = await admin_status.intel_retest(self.bot, "*")
            self.assertFalse(result.ok)
            self.assertEqual(admin_status.intel_status(self.bot).level, "alert", "探測失敗後狀態列也紅")
            with mock.patch.object(admin_status, "prepare_intel_session",
                                   mock.AsyncMock(return_value=SimpleNamespace(tool_names=["search", "fetch"]))):
                result = await admin_status.intel_retest(self.bot, "*")
            self.assertTrue(result.ok)
            self.assertEqual(admin_status.intel_status(self.bot).level, "ok")
            self.assertIn("2 個工具", admin_status.intel_status(self.bot).text)

    async def test_image_reading_status_and_retest(self):
        configured = {"model": None}
        paused = {"seconds": 0.0}
        probes = []
        verdict = {"value": RetestResult(True, "讀字模型 讀字模型 讀了一張小圖（1.0 秒）")}

        async def probe_ocr():
            probes.append(1)
            return verdict["value"]

        reader = SimpleNamespace(ocr_paused_seconds=lambda: paused["seconds"], probe_ocr=probe_ocr,
                                 ocr_watch=lambda: OcrWatch())
        cog = SimpleNamespace(llm_service=SimpleNamespace(resolve_ocr_model=lambda: configured["model"]),
                              image_reader=lambda: reader, image_reader_if_built=lambda: reader)
        self.bot.get_cog = lambda name: cog if name == "LLMCommands" else None

        def modes(image, intel="on"):
            return mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(
                askai_image_read_mode=image, askai_intel_search_mode=intel))

        resolved = []
        with mock.patch.object(admin_status.owner_alerts, "resolve", lambda kind, key: resolved.append((kind, key))):
            with modes("off"):
                self.assertEqual(admin_status.image_read_status(self.bot).level, "ok")
                self.assertEqual(resolved, [], "狀態函式只讀現況，不動警報")
                for key in ("*", "ocr", "store"):
                    result = await admin_status.image_read_retest(self.bot, key)
                    self.assertTrue(result.ok)
                self.assertEqual(probes, [], "開關關著不探測、不建元件")
            self.assertEqual(sorted(set(resolved)), [("image_read", "ocr"), ("image_read", "store")], "重測時解除讀圖的警報")
            with modes("on", intel="off"):
                status = admin_status.image_read_status(self.bot)
                self.assertEqual(status.level, "watch")
                self.assertIn("情報搜尋關著", status.text)
            with modes("on"):
                self.assertEqual(admin_status.image_read_status(self.bot).level, "watch", "沒設定讀字模型：主模型代讀")
                configured["model"] = "讀字模型"
                self.assertEqual(admin_status.image_read_status(self.bot).level, "ok")
                paused["seconds"] = 1500
                status = admin_status.image_read_status(self.bot)
                self.assertEqual(status.level, "watch")
                self.assertIn("25 分鐘", status.text)
                result = await admin_status.image_read_retest(self.bot, "*")
                self.assertTrue(result.ok)
                self.assertEqual(probes, [1], "重測交給讀圖核心真的讀一張小圖")
                verdict["value"] = RetestResult(False, "顯示卡被別的工作佔著，這次沒測到", untested=True)
                result = await admin_status.image_read_retest(self.bot, "ocr")
                self.assertEqual((result.ok, result.untested), (False, True), "沒測到照實帶出去，不能寫成還是壞")
                self.bot.get_cog = lambda name: None
                status = admin_status.image_read_status(self.bot)
                self.assertEqual(status.level, "watch")
                self.assertIn("LLMCommands 沒有載入", status.text)
                self.assertFalse((await admin_status.image_read_retest(self.bot, "ocr")).ok)

    def test_image_reading_status_follows_the_minute_check(self):
        """讀字模型那一列照每分鐘檢查記下的樣子標燈（不打網路）：在＝綠、不在＝黃並接一句模型常駐的現況。"""
        watch = {"value": OcrWatch()}
        reader = SimpleNamespace(ocr_paused_seconds=lambda: 0.0, ocr_watch=lambda: watch["value"])
        cog = SimpleNamespace(llm_service=SimpleNamespace(resolve_ocr_model=lambda: "讀字模型"),
                              image_reader_if_built=lambda: reader)
        owner = SimpleNamespace(residency=SimpleNamespace(describe=lambda model: f"{model}：勾了常駐，不見了滿兩分鐘會自己載回"))
        self.bot.get_cog = lambda name: {"LLMCommands": cog, "OwnerAlertCommands": owner}.get(name)
        now = time.time()

        def status(**fields):
            watch["value"] = OcrWatch(**fields)
            with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(
                    askai_image_read_mode="on", askai_intel_search_mode="on")):
                return admin_status.image_read_status(self.bot)

        self.assertEqual(status().level, "ok")
        self.assertIn("還沒查過", status().text)
        present = status(checked_at=now, state="present", pid=26232, pinned=True)
        self.assertEqual(present.level, "ok")
        self.assertIn("26232", present.text)
        self.assertIn("已釘選", present.text)
        absent = status(checked_at=now, state="absent", missing_since=now - 600)
        self.assertEqual(absent.level, "watch", "不見了不再是固定的綠燈")
        self.assertIn("10 分鐘", absent.text)
        self.assertIn("勾了常駐，不見了滿兩分鐘會自己載回", absent.text, "接常駐的現況")
        self.assertEqual(status(checked_at=now, state="unknown").level, "watch")

    async def test_image_store_retest_really_tries_to_write(self):
        self.bot.get_cog = lambda name: SimpleNamespace() if name == "LLMCommands" else None
        checks = []

        class Store:
            def check_writable(self):
                checks.append(1)

            def get_many(self, urls):
                raise AssertionError("只讀一次不算存放好了")

        with mock.patch.object(admin_status, "ImageTextStore", Store), \
                mock.patch.object(admin_status.owner_alerts, "resolve", lambda kind, key: None):
            with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_image_read_mode="off")):
                self.assertTrue((await admin_status.image_read_retest(self.bot, "store")).ok)
            self.assertEqual(checks, [], "開關關著不為了重測去建表")
            with mock.patch.object(admin_status.switches, "current", return_value=SimpleNamespace(askai_image_read_mode="on")):
                self.assertTrue((await admin_status.image_read_retest(self.bot, "store")).ok)
            self.assertEqual(checks, [1])

class ClaudeKindTests(unittest.IsolatedAsyncioTestCase):
    """「Claude API」與「Claude 預算」兩項：燈號怎麼判、重測打哪幾段。"""

    def setUp(self):
        self.state = {"keys": ["sponsor"]}
        self.gaps = admin_status.llm_proxy.ChatToolGaps(clock=lambda: self.wall)
        self.wall = time.time()
        for patcher in (mock.patch.object(admin_status.llm_service, "claude_status", lambda: dict(self.state)),
                        mock.patch.object(admin_status.switches, "current", lambda: SimpleNamespace(claude_mode="on")),
                        mock.patch.object(admin_status.llm_proxy, "CHAT_TOOL_GAPS", self.gaps),
                        mock.patch.dict(admin_status._LAST_PROBE, clear=True)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def see(self, *offered, allowed=("mcp__intel__search", "mcp__intel__read_webpage", "mcp__bot_chat__chat_search")):
        self.gaps.observe(allowed=frozenset(allowed), offered=set(offered), bot_servers=("bot_chat", "bot_images"))

    def test_missing_chat_tools_turn_yellow_only_when_they_stay_missing(self):
        """Hermes 對話的請求少了授權的工具：剛少（bot 剛重啟、Hermes 還沒接回 bot 的工具）只列出來、不標黃；同一個工具
        連著少超過 10 分鐘才黃，說是設定（include、api_server）少了還是工具端點沒接上；帶回來就解除；紅不會被蓋成黃。"""
        self.state.update(ok_at=self.wall)
        self.see("mcp__intel__search", "mcp__intel__read_webpage")
        status = admin_status.claude_api_status(None)
        self.assertEqual("ok", status.level, "剛少：可能只是還沒接上")
        self.assertIn("對話少了 聊天紀錄搜尋（最近一次是", status.text)
        self.assertIn("bot 剛重啟", status.text)
        self.wall += 11 * 60
        self.see("mcp__intel__search")
        status = admin_status.claude_api_status(None)
        self.assertEqual("watch", status.level, "聊天紀錄搜尋連著少 11 分鐘")
        self.assertIn("一直少了 聊天紀錄搜尋", status.text)
        self.assertIn("工具端點", status.text)
        self.assertIn("對話少了 讀網頁（最近一次是", status.text, "讀網頁才剛少")
        self.assertNotIn("bot 剛重啟", status.text, "剛少的不是 bot 的工具，不講 bot 重啟")
        self.wall += 11 * 60
        self.see("mcp__intel__search")
        text = admin_status.claude_api_status(None).text
        self.assertIn("include", text, "讀網頁也一直少：看設定的 include")
        self.assertIn("platform_toolsets.api_server", text, "api_server 沒列那個條目也是整組都少")
        self.state.update(error_kind="credit", error_at=self.wall + 1, alert=True)
        self.assertEqual("alert", admin_status.claude_api_status(None).level)
        self.state.update(ok_at=self.wall + 2)
        self.see("mcp__intel__search", "mcp__intel__read_webpage", "mcp__bot_chat__chat_search")
        status = admin_status.claude_api_status(None)
        self.assertEqual("ok", status.level, "帶齊了就解除")
        self.assertNotIn("少了", status.text)

    def test_api_levels(self):
        now = time.time()
        # 沒金鑰＝不用 Claude＝綠；最近一次失敗比成功晚：發了警報紅、沒發黃
        self.state["keys"] = []
        self.assertEqual(admin_status.claude_api_status(None).level, "ok")
        self.state.update(keys=["sponsor"], ok_at=now - 60, error_kind="credit", error_at=now - 10, alert=True)
        status = admin_status.claude_api_status(None)
        self.assertEqual(status.level, "alert")
        self.assertIn("credit", status.text)
        self.state.update(alert=False)
        self.assertEqual(admin_status.claude_api_status(None).level, "watch")
        self.state.update(ok_at=now)
        self.assertEqual(admin_status.claude_api_status(None).level, "ok", "失敗之後又成功過就是綠")
        admin_status._remember("claude_api", admin_status.Status("alert", "sponsor 不通"))
        self.assertEqual(admin_status.claude_api_status(None).level, "alert", "剛重測失敗就是紅")

    async def test_api_retest_checks_both_legs_of_the_hermes_route(self):
        """重測打的是真的會用到的兩段：兩把金鑰到 Anthropic、bot 的對話金鑰到 Hermes；兩段都通才綠。"""
        legs = {"api": (True, "sponsor 通；nightly 沒設"), "chat": (True, "通")}
        asked = []          # 每次重測交給對話那段的 required

        class Relay:
            def __init__(self, settings):
                pass

            async def probe_keys(self, provider, *, refresh, pending):
                return legs["api"]

        class Jobs:
            def __init__(self, settings):
                pass

            async def probe_chat(self, *, required=False):
                asked.append(required)
                return legs["chat"]

        with mock.patch.object(admin_status, "ClaudeRelay", Relay), mock.patch.object(admin_status, "HermesJobs", Jobs):
            result = await admin_status.claude_api_retest(None, "")
            self.assertTrue(result.ok)
            self.assertEqual("Anthropic：sponsor 通；nightly 沒設；Hermes 對話：通", result.text)
            for leg, failed in (("api", (False, "sponsor 不通（auth，HTTP 401）")), ("chat", (False, "回 HTTP 401"))):
                with self.subTest(leg=leg):
                    kept = legs[leg]
                    legs[leg] = failed
                    result = await admin_status.claude_api_retest(None, "")
                    legs[leg] = kept
                    self.assertFalse(result.ok, "一段不通就不算好")
                    self.assertIn(failed[1], result.text)
                    self.assertEqual("alert", admin_status.claude_api_status(None).level, "狀態列跟著紅")
            self.assertTrue(asked and all(asked), "有 Claude 金鑰：對話金鑰一定要有（Claude 只經 Hermes）")
            asked.clear()
            self.state["keys"] = []
            await admin_status.claude_api_retest(None, "")
            self.assertEqual([False], asked, "兩把 Claude 金鑰都沒設：對話金鑰沒設不算失敗")

    def _ledger(self, ratios=(0.8, 1.0)):
        return SimpleNamespace(last_used={}, last_budget=None,
                               budget_config=lambda: SimpleNamespace(notice_ratios=ratios))

    def test_budget_levels_read_the_cached_usage(self):
        ledger = self._ledger()
        self.enterContext(mock.patch.object(admin_status.claude_usage, "billing_day_set", lambda: True))
        with mock.patch.object(admin_status.claude_usage, "get_ledger", lambda: ledger):
            self.assertIn("還沒算過", admin_status.claude_budget_status(None).text)
            ledger.last_used = {"pool": (100.0, 200.0), "user:7": (10.0, 10.0)}
            self.assertEqual(admin_status.claude_budget_status(None).level, "ok", "個人用完不算整體預算")
            # 用到 85%，過了第一個提醒門檻 0.8
            ledger.last_used["pool"] = (170.0, 200.0)
            self.assertEqual(admin_status.claude_budget_status(None).level, "watch")
            ledger.budget_config = lambda: SimpleNamespace(notice_ratios=(0.9, 1.0))
            self.assertEqual(admin_status.claude_budget_status(None).level, "ok", "門檻照設定檔")
            ledger.last_used["pool"] = (200.0, 200.0)
            ledger.last_budget = admin_status.claude_usage.BudgetToday(
                total_usd=200, spent_usd=200, days_left=3, sponsor_reserve_usd=20, nightly_usd=0, person_usd=10,
                web_day_limit=10, web_night_limit=40)
            status = admin_status.claude_budget_status(None)
            self.assertEqual(status.level, "alert")
            self.assertIn("這期總額 $200.00／$200", status.text)
            self.assertIn("今天夜間還能花 $0.00、替乾爹留 $20.00、還能用 3 天", status.text)

    async def test_budget_retest_reads_the_summary(self):
        from datetime import datetime

        ledger = self._ledger()

        async def asummary():
            ledger.last_used.update(pool=(20.0, 200.0))
            return SimpleNamespace(period_start=datetime(2026, 11, 15), period_end=datetime(2026, 12, 15),
                                   period_known=True)

        ledger.asummary = asummary
        billing_set = [True]
        self.enterContext(mock.patch.object(admin_status.claude_usage, "billing_day_set", lambda: billing_set[0]))
        with mock.patch.object(admin_status.claude_usage, "get_ledger", lambda: ledger):
            result = await admin_status.claude_budget_retest(None, "")
            self.assertTrue(result.ok)
            self.assertIn("11/15", result.text)
            billing_set[0] = False
            result = await admin_status.claude_budget_retest(None, "billing_day")
        self.assertFalse(result.ok, "結算日還沒設：那則通知不解除")
        self.assertTrue(result.text.startswith(admin_status.NO_BILLING_DAY))

    async def test_budget_retest_shows_each_providers_own_cycle(self):
        from datetime import datetime

        ledger = self._ledger()
        ledger.last_used = {"pool": (20, 200), "openai_pool": (9, 200)}
        ledger.budget_config = lambda **kwargs: SimpleNamespace(notice_ratios=(0.8, 1.0))
        claude = SimpleNamespace(period_start=datetime(2026, 12, 4), period_end=datetime(2027, 1, 4),
                                 period_known=True)
        openai = SimpleNamespace(period_start=datetime(2026, 12, 25), period_end=datetime(2027, 1, 25),
                                 period_known=True)

        async def asummary(*, provider="claude"):
            return {"claude": claude, "openai": openai}[provider]

        ledger.asummary = asummary
        self.enterContext(mock.patch.object(admin_status.claude_usage, "get_ledger", return_value=ledger))
        self.enterContext(mock.patch.object(admin_status.claude_usage, "billing_day_set", return_value=True))
        self.enterContext(mock.patch.object(admin_status.llm_service, "openai_status", return_value={"keys": True}))
        result = await admin_status.claude_budget_retest(None, "")
        self.assertIn("Claude 12/04 起，01/04 重算", result.text)
        self.assertIn("OpenAI 12/25 起，01/25 重算", result.text)
        openai.period_known = False
        result = await admin_status.claude_budget_retest(None, "")
        self.assertIn("OpenAI 尚未設定結算日", result.text)
        self.assertNotIn("01/25", result.text)

    def test_an_unset_billing_day_is_yellow_with_where_to_set_it(self):
        ledger = self._ledger()
        ledger.last_used = {"pool": (10.0, 200.0)}
        self.enterContext(mock.patch.object(admin_status.claude_usage, "get_ledger", lambda: ledger))
        self.enterContext(mock.patch.object(admin_status.claude_usage, "billing_day_set", lambda: False))
        status = admin_status.claude_budget_status(None)
        self.assertEqual("watch", status.level)
        self.assertTrue(status.text.startswith("結算日還沒設"))
        self.assertIn("主控台「線上模型用量」按「設定結算日（Claude）」", status.text)
        ledger.last_used = {"pool": (200.0, 200.0)}
        self.assertEqual("alert", admin_status.claude_budget_status(None).level, "用完了照樣紅")



class ClaudeRelayKindTests(unittest.IsolatedAsyncioTestCase):
    """「Claude 轉送與做檔」那一項：狀態只讀開關、兩個功能各自正在做幾張、/askai 高階擋在哪一道；重測重查做檔設定、用量帳與做檔單的表。"""

    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        owner_alerts.set_listener(lambda alert: None)
        from services import claude_documents, claude_usage
        self.docs, self.usage = claude_documents, claude_usage
        self.problems = []
        self.read_store = mock.Mock(return_value=[])
        # 兩個功能的張數不一樣：數錯功能才看得出來
        self.orders = SimpleNamespace(setup_problems=lambda cfg: list(self.problems),
                                      busy=lambda feature: {"sponsor_chat": 1, "askai_premium": 2}[feature],
                                      store=SimpleNamespace(unfinished=self.read_store))
        self.enterContext(mock.patch.object(claude_documents, "get_document_orders", lambda: self.orders))
        self.settings = ClaudeDocuments(askai_premium=("docx",))
        self.read_settings = mock.Mock(side_effect=lambda: self.settings)
        self.enterContext(mock.patch.object(claude_documents, "document_settings", self.read_settings))
        self.grant = mock.Mock(return_value=frozenset({claude_documents.DOCUMENT_TOOL_NAME}))
        self.enterContext(mock.patch.object(admin_status.tool_access, "allowed_tools", self.grant))
        self.budget_read = mock.AsyncMock()
        self.enterContext(mock.patch.object(claude_usage, "get_ledger",
                                            lambda: SimpleNamespace(abudget_today=self.budget_read)))

    def test_registered_as_its_own_row_after_claude_api(self):
        order = admin_status.KIND_ORDER
        self.assertEqual(order.index("claude_api") + 1, order.index(self.docs.ALERT_KIND))
        admin_status.register_kinds(SimpleNamespace())
        self.assertEqual("Claude 轉送與做檔", owner_alerts.title(self.docs.ALERT_KIND))

    def _status(self, **switch):
        on = dict(claude_mode="on", claude_document_mode="on", askai_premium_mode="on")
        with mock.patch.object(admin_status.switches, "current", lambda: SimpleNamespace(**{**on, **switch})):
            return admin_status.claude_relay_status(None)

    async def test_the_status_reads_the_switch_each_features_orders_and_what_askai_offers(self):
        status = self._status()
        self.assertEqual(("ok", "做檔開關 on；正在做：乾爹串 1 張、/askai 高階 2 張；/askai 高階做檔：Word"),
                         (status.level, status.text))
        self.grant.assert_called_once_with("askai_premium", "sponsor")
        self.read_store.assert_not_called()
        self.budget_read.assert_not_awaited()

    async def test_askai_premium_says_which_gate_is_closed(self):
        def no_settings():
            raise RuntimeError("讀不到")

        cases = [
            ("沒有開放的格式", dict(settings=ClaudeDocuments())),
            ("設定檔讀不到", dict(read=no_settings)),
            ("授權表沒給", dict(granted=frozenset())),
            ("askai_premium_mode 關著", dict(switch=dict(askai_premium_mode="off"))),
        ]
        for closed, case in cases:
            with self.subTest(closed):
                self.settings = case.get("settings", ClaudeDocuments(askai_premium=("docx",)))
                self.read_settings.side_effect = case.get("read", lambda: self.settings)
                self.grant.return_value = case.get("granted", frozenset({self.docs.DOCUMENT_TOOL_NAME}))
                status = self._status(**case.get("switch", {}))
                self.assertEqual("ok", status.level, "只寫出擋在哪一道；設定壞了由做檔的警報標燈")
                self.assertTrue(status.text.endswith(f"；/askai 高階做檔：{closed}"), status.text)
                self.assertIn("正在做：乾爹串 1 張、/askai 高階 2 張", status.text)

    async def test_other_errors_reading_the_settings_are_not_hidden(self):
        self.read_settings.side_effect = ValueError("壞掉的設定")
        with self.assertRaises(ValueError):
            self._status()

    async def test_the_document_alerts_are_rechecked_and_cleared_when_fixed(self):
        admin_status.register_kinds(SimpleNamespace())
        kind = self.docs.ALERT_KIND
        self.problems = ["規則檔是空的或讀不到"]
        owner_alerts.emit(kind, "doc_setup", "Claude 做檔沒設定好")
        result = await owner_alerts.retest(kind, "doc_setup")
        self.assertEqual((False, "規則檔是空的或讀不到"), (result.ok, result.text))
        self.problems = []
        self.assertTrue((await owner_alerts.retest(kind, "doc_setup")).ok)
        self.assertEqual([], owner_alerts.active(), "設定好了：解除")
        self.budget_read.side_effect = self.usage.LedgerError("down")
        result = await admin_status.claude_relay_retest(None, "doc_ledger")
        self.assertFalse(result.ok)
        self.assertIn("down", result.text)
        self.budget_read.side_effect = None
        self.assertTrue((await admin_status.claude_relay_retest(None, "doc_ledger")).ok)
        self.read_store.side_effect = self.docs.DocumentStoreError("down")
        self.assertFalse((await admin_status.claude_relay_retest(None, "doc_store")).ok)
        self.read_store.side_effect = None
        self.assertTrue((await admin_status.claude_relay_retest(None, "doc_store")).ok)

    async def test_relay_alerts_that_cannot_be_probed(self):
        for key in ("default_tool_search", "default_tools"):
            with self.subTest(key):
                result = await admin_status.claude_relay_retest(None, key)
                self.assertEqual((False, True), (result.ok, result.untested), "等下一件請求自己解除：不寫成還是壞")
                self.assertIn("自動解除", result.text)
        result = await admin_status.claude_relay_retest(None, "chat_tools")
        self.assertTrue(result.ok, "沒辦法主動測的：按了就解除，再發生會再通知")

    async def test_the_header_notices_are_acknowledged_as_sent_once_per_start(self):
        for key in ("job_header_learned", "job_header_missing", "job_header_shared"):
            with self.subTest(key):
                result = await admin_status.claude_relay_retest(None, key)
                self.assertTrue(result.ok, "按了就解除")
                self.assertIn("每次啟動只發一次", result.text)
                self.assertNotIn("再發生會再通知", result.text, "這幾種這個行程不會再發，不能說會再通知")


class AmbientStatusTests(unittest.IsolatedAsyncioTestCase):
    """AI 插話那一項：生成連續失敗時看得到（插話失敗只記 log，她不開口沒有人會發現）。"""

    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        self.enterContext(mock.patch.object(admin_status.ambient_reply, "not_running", lambda: None))

    def failures(self, streak, reason=None, seconds=None):
        return mock.patch.object(admin_status.ambient_reply, "failure_status", lambda: (streak, reason, seconds))

    def test_registered_with_a_retest_and_listed_on_the_panel(self):
        self.assertIn(admin_status.ambient_reply.ALERT_KIND, admin_status.KIND_ORDER)
        admin_status.register_kinds(SimpleNamespace())
        spec = {s.kind: s for s in owner_alerts.kinds()}[admin_status.ambient_reply.ALERT_KIND]
        self.assertEqual("AI 插話", spec.title)
        self.assertIsNotNone(spec.retest)

    def test_no_failures_is_green(self):
        with self.failures(0):
            self.assertEqual("ok", admin_status.ambient_status(None).level)

    def test_failures_below_the_alert_threshold_show_yellow_with_the_reason(self):
        with self.failures(2, "http_error 500", 125.0):
            status = admin_status.ambient_status(None)
        self.assertEqual("watch", status.level)
        for word in ("2", "http_error 500", "2 分鐘前"):
            self.assertIn(word, status.text)

    def test_the_row_reads_the_real_failure_count_and_age(self):
        """不替換插話那邊的計數：多久前要是真的經過的秒數，不是時鐘的讀數。"""
        ambient = admin_status.ambient_reply
        self.addCleanup(setattr, ambient, "_failure_streak", 0)
        self.addCleanup(setattr, ambient, "_last_failure", None)
        now = [5000.0]
        with mock.patch.object(ambient, "_clock", lambda: now[0]):
            ambient._note_generation("http_error", "500", "m")
            ambient._note_generation("http_error", "500", "m")
            now[0] += 125
            status = admin_status.ambient_status(None)
        self.assertEqual("watch", status.level)
        for word in ("連續 2 輪", "http_error 500", "2 分鐘前"):
            self.assertIn(word, status.text)

    def test_interjections_not_running_say_so(self):
        with mock.patch.object(admin_status.ambient_reply, "not_running", lambda: "還沒綁插話頻道"), self.failures(0):
            status = admin_status.ambient_status(None)
        self.assertEqual("ok", status.level)
        self.assertIn("還沒綁插話頻道", status.text)
        self.assertNotIn("生成正常", status.text, "沒在運作就沒有生成可說正常")

    def test_a_pause_is_yellow_so_it_is_not_forgotten(self):
        """暫停是騰顯示卡的臨時做法：忘了開回來，被 @ 也不回。"""
        with mock.patch.object(admin_status.ambient_reply, "not_running", lambda: admin_status.ambient_reply.PAUSED), \
                self.failures(0):
            status = admin_status.ambient_status(None)
        self.assertEqual("watch", status.level)
        self.assertIn("ambient_reply_mode", status.text)

    async def test_an_active_alert_turns_the_row_red(self):
        admin_status.register_kinds(SimpleNamespace())
        owner_alerts.emit(admin_status.ambient_reply.ALERT_KIND, "generate", "插話連續 3 輪生成失敗")
        with self.failures(3, "http_error 500", 10.0):
            self.assertEqual("alert", (await owner_alerts.status_of(admin_status.ambient_reply.ALERT_KIND)).level)

    async def test_the_retest_reports_what_the_probe_found(self):
        for found in (RetestResult(True, "答得出來"), RetestResult(False, "還是壞"),
                      RetestResult(False, "顯示卡被別的工作佔著", untested=True)):
            with self.subTest(found=found), mock.patch.object(admin_status.ambient_reply, "probe_generation",
                                                              mock.AsyncMock(return_value=found)):
                self.assertEqual(found, await admin_status.ambient_retest(None, "generate"), "沒測到要照實交回，不寫成還是壞")


class TweetLookupStatusTests(unittest.IsolatedAsyncioTestCase):
    """X 貼文查詢那一項：查詢整個壞掉時轉貼照轉、不出錯，要在面板上看得到；重測實際問一篇公開貼文。"""

    KIND = link_fix.ALERT_KIND

    def setUp(self):
        for reset in (owner_alerts.reset, link_fix.reset_lookup_health):
            reset()
            self.addCleanup(reset)
        self.sent = []
        owner_alerts.set_listener(self.sent.append)

    def recorded(self, **health):
        return mock.patch.object(link_fix, "lookup_health", lambda: link_fix.LookupHealth(**health))

    @staticmethod
    def lookup(answer):
        """`link_fix` 問查詢服務的那一步換成固定的結果（不連網）。"""
        return mock.patch.object(link_fix, "_lookup_tweet", mock.AsyncMock(return_value=link_fix._Lookup(*answer)))

    async def refuse(self, *tweet_ids):
        with self.lookup(("unknown", None, "HTTP 403")):
            for tweet_id in tweet_ids:
                await link_fix.fetch_tweet(None, tweet_id)

    def test_registered_with_a_retest_and_listed_on_the_panel(self):
        self.assertIn(self.KIND, admin_status.KIND_ORDER)
        admin_status.register_kinds(SimpleNamespace())
        spec = {s.kind: s for s in owner_alerts.kinds()}[self.KIND]
        self.assertEqual("X 貼文查詢", spec.title)
        self.assertIsNotNone(spec.retest)

    def test_nothing_asked_yet_and_a_recent_answer_are_green(self):
        with self.recorded():
            status = admin_status.tweet_lookup_status(None)
        self.assertEqual("ok", status.level)
        self.assertIn("還沒查過", status.text)
        with self.recorded(asked=True, answered_at=time.time() - 300):
            status = admin_status.tweet_lookup_status(None)
        self.assertEqual("ok", status.level)
        self.assertIn("5 分鐘前", status.text)

    def test_failures_below_the_alert_threshold_are_yellow_with_the_reason(self):
        with self.recorded(asked=True, failed=link_fix.LOOKUP_ALERT_AFTER - 1, reason="HTTP 403",
                           failed_since=time.time() - 2.5 * 3600):
            status = admin_status.tweet_lookup_status(None)
        self.assertEqual("watch", status.level)
        for word in ("2.5 小時前起", f"{link_fix.LOOKUP_ALERT_AFTER - 1} 篇", "HTTP 403", "限制級"):
            self.assertIn(word, status.text)

    def test_failures_at_the_threshold_are_red(self):
        with self.recorded(asked=True, failed=link_fix.LOOKUP_ALERT_AFTER, reason="逾時", failed_since=time.time() - 60):
            status = admin_status.tweet_lookup_status(None)
        self.assertEqual("alert", status.level)
        self.assertIn("逾時", status.text)

    async def test_the_row_follows_what_the_lookups_recorded(self):
        """不替換 `link_fix` 記的現況：查詢真的問不到幾篇，面板那一列就照著變。"""
        admin_status.register_kinds(SimpleNamespace())
        self.assertEqual("ok", (await owner_alerts.status_of(self.KIND)).level)
        await self.refuse("1", "2")
        status = await owner_alerts.status_of(self.KIND)
        self.assertEqual("watch", status.level)
        self.assertIn("2 篇", status.text)
        await self.refuse("3")
        self.assertEqual("alert", (await owner_alerts.status_of(self.KIND)).level)
        with self.lookup(("ok", {"id_str": "9"})):
            await link_fix.fetch_tweet(None, "9")
        self.assertEqual("ok", (await owner_alerts.status_of(self.KIND)).level)

    async def test_the_retest_reports_what_the_probe_found(self):
        with mock.patch.object(link_fix, "probe_lookup", mock.AsyncMock(return_value=(True, ""))):
            result = await admin_status.tweet_lookup_retest(None, "*")
        self.assertTrue(result.ok)
        self.assertIn(link_fix.PROBE_TWEET_ID, result.text)
        with mock.patch.object(link_fix, "probe_lookup", mock.AsyncMock(return_value=(False, "HTTP 403"))):
            result = await admin_status.tweet_lookup_retest(None, "*")
        self.assertFalse(result.ok or result.untested)
        self.assertIn("HTTP 403", result.text)

    async def test_a_retest_that_gets_an_answer_clears_the_alert_without_another_message(self):
        """重測成功：警報解除、那一列回到綠；結果由重測那邊顯示，不另外私訊一行恢復了。"""
        admin_status.register_kinds(SimpleNamespace())
        await self.refuse("1", "2", "3")
        self.assertTrue(owner_alerts.is_active(self.KIND, link_fix.ALERT_KEY))
        session = SimpleNamespace(close=mock.AsyncMock())
        with self.lookup(("ok", {"id_str": "20"})) as asked, \
                mock.patch.object(link_fix, "public_only_session", return_value=session):
            result = await owner_alerts.retest(self.KIND, link_fix.ALERT_KEY)
        self.assertTrue(result.ok)
        asked.assert_awaited_once_with(session, link_fix.PROBE_TWEET_ID)
        session.close.assert_awaited_once()
        self.assertFalse(owner_alerts.is_active(self.KIND, link_fix.ALERT_KEY))
        self.assertEqual("ok", (await owner_alerts.status_of(self.KIND)).level)
        self.assertEqual([alert.severity for alert in self.sent], ["error"], "只有當初那一則警報，沒有多一行通知")

    async def test_a_retest_that_still_fails_keeps_the_alert(self):
        admin_status.register_kinds(SimpleNamespace())
        await self.refuse("1", "2", "3")
        session = SimpleNamespace(close=mock.AsyncMock())
        with self.lookup(("unknown", None, "HTTP 403")), mock.patch.object(link_fix, "public_only_session", return_value=session):
            result = await owner_alerts.retest(self.KIND, link_fix.ALERT_KEY)
        self.assertFalse(result.ok)
        self.assertTrue(owner_alerts.is_active(self.KIND, link_fix.ALERT_KEY))
        self.assertEqual(len(self.sent), 1, "還壞著：不再送一則")


class KnowledgeStatusTests(unittest.IsolatedAsyncioTestCase):
    """夜間資料庫那一項：狀態不查資料庫，看開關、記憶體裡的發布清單與這個行程裡早晚、本地各自最近一輪；
    重測才讀資料庫的上一輪與各狀態數量。"""

    def setUp(self):
        admin_status._LAST_PROBE.pop("knowledge", None)
        self.addCleanup(admin_status._LAST_PROBE.pop, "knowledge", None)

    def mode(self, value, collect="off"):
        return mock.patch.object(admin_status.switches, "current",
                                 return_value=SimpleNamespace(knowledge_inject_mode=value, knowledge_mode=collect))

    def test_status_reads_only_the_switch_and_the_cached_list(self):
        with self.mode("off"), mock.patch.object(admin_status, "KnowledgeStore", side_effect=AssertionError("不該查資料庫")):
            status = admin_status.knowledge_status(None)
        self.assertEqual(status.level, "ok")
        self.assertIn("開關都關著（knowledge_inject_mode、knowledge_mode）", status.text)
        with self.mode("off", collect="dry_run"):
            self.assertIn("白天比對關著；收集與查證 dry_run", admin_status.knowledge_status(None).text)
        state = admin_status.ambient_knowledge.CacheState
        with self.mode("on"), mock.patch.object(admin_status.ambient_knowledge, "snapshot", return_value=state(0, None)):
            self.assertIn("還沒比對過", admin_status.knowledge_status(None).text)
        with self.mode("on"), mock.patch.object(admin_status.ambient_knowledge, "snapshot",
                                                return_value=state(3, time.monotonic() - 120)):
            status = admin_status.knowledge_status(None)
        self.assertIn("發布清單 3 個詞（2 分鐘前讀的）", status.text)
        self.assertEqual(status.level, "ok")
        with self.mode("on"), mock.patch.object(admin_status.ambient_knowledge, "snapshot",
                                                return_value=state(3, time.monotonic() - 1200, "連不上", time.monotonic() - 60)):
            status = admin_status.knowledge_status(None)
        self.assertEqual(status.level, "watch", "讀不到：白天沿用舊的，黃")
        self.assertIn("發布清單 60 秒前讀不到（連不上）；沿用 20 分鐘前讀到的 3 個詞", status.text)
        with self.mode("on"), mock.patch.object(admin_status.ambient_knowledge, "snapshot",
                                                return_value=state(0, None, "連不上", time.monotonic())):
            self.assertIn("一次都沒讀到", admin_status.knowledge_status(None).text)

    async def test_retest_does_not_touch_the_tables_while_switched_off(self):
        with self.mode("off"), mock.patch.object(admin_status, "KnowledgeStore", side_effect=AssertionError("不該建表")):
            result = await admin_status.knowledge_retest(None, "")
        self.assertTrue(result.ok)
        self.assertIn("不用測", result.text)

    async def test_retest_reports_the_last_run_and_the_counts(self):
        from datetime import datetime, timedelta
        from sys_settings.time_settings import APP_TZ

        now = datetime.now(APP_TZ)
        store = SimpleNamespace(sense_counts=lambda: {"trusted": 4, "pending": 2}, count_runs=lambda *a, **k: 0,
                                runs_since=lambda *a, **k: [])
        # 跑中超過 2 小時算可能中途停掉：30 分鐘的照常、3 小時的黃
        cases = [
            (None, "ok", "上一輪 還沒跑過"),
            (dict(kind="evening", status="done", started_at=now - timedelta(hours=1), candidates=12, checked=8,
                  written=3, usd=0.42, note=""), "ok", "晚上"),
            (dict(kind="morning", status="failed", started_at=now - timedelta(hours=1), candidates=0, checked=0,
                  written=0, usd=0.0, note="Hermes 不通"), "alert", "失敗"),
            (dict(kind="evening", status="running", started_at=now - timedelta(minutes=30), candidates=0, checked=0,
                  written=0, usd=0.0, note=""), "ok", "跑中"),
            (dict(kind="evening", status="running", started_at=now - timedelta(hours=3), candidates=0, checked=0,
                  written=0, usd=0.0, note=""), "watch", "可能中途停掉了"),
        ]
        for last, level, word in cases:
            store.last_runs = lambda last=last: {last["kind"]: last} if last else {}
            with self.mode("on"), mock.patch.object(admin_status, "KnowledgeStore", return_value=store):
                result = await admin_status.knowledge_retest(None, "")
            self.assertEqual(admin_status._LAST_PROBE["knowledge"][1].level, level, word)
            self.assertEqual(result.ok, level != "alert", word)
            self.assertIn(word, result.text)
            self.assertIn("詞義 可信 4、待確認 2、退回 0、退役 0", result.text)
        self.assertIn("候選 0、查證 0、寫入 0、$0.00（Hermes 不通）", (await self._retest_with(store, cases[2][0])).text)
        self.assertIn("候選 12、查證 8、寫入 3、$0.42", (await self._retest_with(store, cases[1][0])).text)

    async def test_retest_lists_both_rounds_so_a_morning_run_does_not_hide_an_evening_failure(self):
        from datetime import datetime, timedelta
        from types import SimpleNamespace
        from sys_settings.time_settings import APP_TZ

        now = datetime.now(APP_TZ)
        runs = {"evening": dict(kind="evening", mode="dry_run", status="failed", started_at=now - timedelta(hours=8),
                                candidates=5, checked=0, written=0, usd=0.1, note="Hermes 不通"),
                "morning": dict(kind="morning", mode="dry_run", status="done", started_at=now - timedelta(hours=1),
                                candidates=20, checked=12, written=0, usd=0.3, note="")}
        store = SimpleNamespace(sense_counts=lambda: {}, last_runs=lambda: runs, count_runs=lambda *a, **k: 2,
                                runs_since=lambda *a, **k: [])
        with self.mode("on"), mock.patch.object(admin_status, "KnowledgeStore", return_value=store):
            result = await admin_status.knowledge_retest(None, "")
        self.assertFalse(result.ok, "晚上那輪失敗：早上做完也照樣紅")
        self.assertIn("晚上", result.text)
        self.assertIn("早上", result.text)
        self.assertIn("照跑不寫（做完 2 晚）、失敗", result.text)

    async def test_retest_has_a_line_for_local_drafts_and_the_week_of_spending(self):
        from datetime import datetime, timedelta
        from sys_settings.time_settings import APP_TZ

        now = datetime.now(APP_TZ)
        local = dict(kind="local", mode="on", status="done", started_at=now - timedelta(hours=2), candidates=3, checked=3,
                     written=2, usd=0.0, note="")
        week = [dict(kind="evening", started_at=now - timedelta(days=2), usd=1.0, detail={"failure": "money", "left_over": 4}),
                dict(kind="morning", started_at=now - timedelta(days=2) + timedelta(hours=7), usd=0.4, detail={}),
                dict(kind="evening", started_at=now - timedelta(days=1), usd=0.6, detail={})]
        store = SimpleNamespace(sense_counts=lambda: {}, last_runs=lambda: {"local": local}, count_runs=lambda *a, **k: 0,
                                runs_since=lambda *a, **k: week)
        with self.mode("on"), mock.patch.object(admin_status, "KnowledgeStore", return_value=store):
            result = await admin_status.knowledge_retest(None, "")
        self.assertIn("本地補寫／試跑", result.text)
        self.assertIn("1 晚錢用到上限還留下詞", result.text)
        self.assertRegex(result.text, r"近 [23] 晚平均 \$")

    def test_status_shows_the_last_rounds_without_a_retest(self):
        from datetime import datetime
        from sys_settings.time_settings import APP_TZ

        outcome = admin_status.ambient_knowledge.RoundOutcome
        now = datetime.now(APP_TZ)
        state = admin_status.ambient_knowledge.CacheState(0, None)
        with self.mode("off", collect="dry_run"), \
                mock.patch.object(admin_status.ambient_knowledge, "snapshot", return_value=state), \
                mock.patch.object(admin_status.ambient_knowledge, "last_outcomes",
                                  return_value={"evening": outcome("evening", "failed", now, failure="hermes_down",
                                                                   note="Hermes 沒回應"),
                                                "morning": outcome("morning", "done", now, usd=0.3)}):
            status = admin_status.knowledge_status(None)
        self.assertEqual("alert", status.level, "晚上那輪失敗：不用重測就紅")
        self.assertIn("晚上那輪", status.text)
        with self.mode("off", collect="dry_run"), \
                mock.patch.object(admin_status.ambient_knowledge, "snapshot", return_value=state), \
                mock.patch.object(admin_status.ambient_knowledge, "last_outcomes",
                                  return_value={"evening": outcome("evening", "done", now, failure="money", left_over=5)}):
            status = admin_status.knowledge_status(None)
        self.assertEqual("watch", status.level, "錢用到上限還留下詞：黃")
        self.assertIn("留下 5 個詞", status.text)

    async def _retest_with(self, store, last):
        store.last_runs = lambda: {last["kind"]: last} if last else {}
        with self.mode("on"), mock.patch.object(admin_status, "KnowledgeStore", return_value=store):
            return await admin_status.knowledge_retest(None, "")

    async def test_retest_turns_red_when_the_database_is_unreachable(self):
        def broken():
            raise admin_status.KnowledgeStoreError("連不上")

        store = SimpleNamespace(last_runs=broken, sense_counts=lambda: {})
        with self.mode("on"), mock.patch.object(admin_status, "KnowledgeStore", return_value=store):
            result = await admin_status.knowledge_retest(None, "")
        self.assertFalse(result.ok)
        self.assertIn("夜間資料庫讀不到：連不上", result.text)
        with self.mode("on"), mock.patch.object(admin_status.ambient_knowledge, "snapshot",
                                                return_value=admin_status.ambient_knowledge.CacheState(0, None)):
            self.assertEqual(admin_status.knowledge_status(None).level, "alert", "剛重測失敗，狀態列也紅")


class BackupStatusTests(unittest.IsolatedAsyncioTestCase):
    """備份那一項：只讀主機的備份腳本寫的狀態檔；定期檢查紅了私訊一次、回到綠解除。"""

    def setUp(self):
        folder = tempfile.mkdtemp(prefix="backup_status_")
        self.addCleanup(shutil.rmtree, folder, True)
        self.path = Path(folder) / "backup_status.json"
        patcher = mock.patch.object(admin_status, "BACKUP_STATUS_FILE", self.path)
        patcher.start()
        self.addCleanup(patcher.stop)
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        self.sent = []
        owner_alerts.set_listener(self.sent.append)
        round_patch = mock.patch.object(admin_status, "_backup_alerted_round", None)
        round_patch.start()
        self.addCleanup(round_patch.stop)

    def write(self, *, ok, finished_hours_ago, success_hours_ago=None, error=None, size=3 * 1024 ** 3):
        """照備份腳本的欄位寫一份狀態檔；回上次成功的時刻。"""
        now = datetime.now(APP_TZ).replace(microsecond=0)
        finished = now - timedelta(hours=finished_hours_ago)
        success = now - timedelta(hours=success_hours_ago) if success_hours_ago is not None else None
        self.path.write_text(json.dumps({
            "date": finished.date().isoformat(), "ok": ok, "started_at": (finished - timedelta(minutes=9)).isoformat(),
            "finished_at": finished.isoformat(), "size_bytes": size if ok else None, "error": error,
            "last_success_date": success.date().isoformat() if success else None,
            "last_success_at": success.isoformat() if success else None,
            "last_success_size_bytes": size if success else None,
        }), encoding="utf-8")
        return success

    def test_a_missing_file_is_yellow_and_says_the_schedule_may_not_be_installed(self):
        self.assertEqual(admin_status.backup_status(None), Status("watch", "還沒有備份紀錄：主機上還沒跑過備份"))

    def test_a_recent_success_is_green_with_its_date_size_and_time(self):
        success = self.write(ok=True, finished_hours_ago=2, success_hours_ago=2)
        status = admin_status.backup_status(None)
        self.assertEqual(status.level, "ok")
        self.assertEqual(status.text, f"上次成功 {success.date().isoformat()}（{success:%m-%d %H:%M} 做完，3.0 GB）")
        self.write(ok=True, finished_hours_ago=29, success_hours_ago=29, size=400 * 1024 ** 2)
        self.assertEqual(admin_status.backup_status(None).level, "ok", "30 小時內都算綠")
        self.assertIn("400 MB", admin_status.backup_status(None).text)

    def test_an_old_success_is_red(self):
        self.write(ok=True, finished_hours_ago=31, success_hours_ago=31)
        status = admin_status.backup_status(None)
        self.assertEqual(status.level, "alert")
        self.assertIn("超過 31 小時沒有成功的備份", status.text)
        self.assertIn("上次成功", status.text)

    def test_a_failure_after_the_last_success_is_red_with_the_error(self):
        success = self.write(ok=False, finished_hours_ago=1, success_hours_ago=25, error="剩餘空間不夠：只剩 3.0 GB")
        status = admin_status.backup_status(None)
        self.assertEqual(status.level, "alert", "就算上次成功還在 30 小時內，最後一次失敗了也要紅")
        self.assertIn("那輪失敗：剩餘空間不夠：只剩 3.0 GB", status.text)
        self.assertIn(f"上次成功 {success.date().isoformat()}（{success:%m-%d %H:%M} 做完，3.0 GB）", status.text)
        self.write(ok=False, finished_hours_ago=1, error="pg_dump 失敗")
        status = admin_status.backup_status(None)
        self.assertEqual(status.level, "alert")
        self.assertIn("還沒有成功過", status.text)

    def test_a_broken_file_is_red(self):
        self.path.write_text("{", encoding="utf-8")
        status = admin_status.backup_status(None)
        self.assertEqual(status.level, "alert")
        self.assertIn("看不出備份有沒有成功", status.text)

    async def test_the_retest_just_rereads_the_file(self):
        result = await admin_status.backup_retest(None, "*")
        self.assertTrue(result.ok, "還沒有檔是黃，不算壞")
        self.write(ok=False, finished_hours_ago=1, success_hours_ago=25, error="pg_dump 失敗")
        result = await admin_status.backup_retest(None, "daily")
        self.assertFalse(result.ok)
        self.assertIn("pg_dump 失敗", result.text)
        self.write(ok=True, finished_hours_ago=0, success_hours_ago=0)
        self.assertTrue((await admin_status.backup_retest(None, "daily")).ok)

    async def test_a_red_backup_messages_the_owner_once_and_resolves_when_green(self):
        admin_status.register_kinds(SimpleNamespace())
        self.write(ok=False, finished_hours_ago=1, success_hours_ago=25, error="pg_dump 失敗")
        await admin_status.check_backup()
        await admin_status.check_backup()
        with mock.patch.object(owner_alerts, "_clock", return_value=owner_alerts._clock() + 7200):
            await admin_status.check_backup()
        self.assertEqual(len(self.sent), 1, "還紅著不再送，也不跟一小時重送")
        alert = self.sent[0]
        self.assertEqual((alert.kind, alert.key, alert.severity), ("backup", "daily", "error"))
        self.assertIn("pg_dump 失敗", alert.text)
        self.assertEqual((await owner_alerts.status_of("backup")).level, "alert")
        self.path.unlink()
        await admin_status.check_backup()
        self.assertEqual(len(self.sent), 1)
        self.assertTrue(owner_alerts.active(), "黃（沒有檔）不解除")
        self.write(ok=True, finished_hours_ago=0, success_hours_ago=0)
        await admin_status.check_backup()
        self.assertEqual([a.severity for a in self.sent], ["error", "info"])
        self.assertIn("每日備份恢復正常", self.sent[1].text)
        self.assertEqual(owner_alerts.active(), [])
        self.assertEqual((await owner_alerts.status_of("backup")).level, "ok")
        await admin_status.check_backup()
        self.assertEqual(len(self.sent), 2, "綠了就不再講")

    async def test_the_dm_says_to_rerun_on_the_host_and_an_unchanged_file_is_not_called_still_broken(self):
        """重測只重讀狀態檔：主機還沒重跑（還是發警報時那輪）回「沒測到」並附指令；重跑了又失敗才說還是壞。"""
        self.write(ok=False, finished_hours_ago=1, success_hours_ago=25, error="剩餘空間不夠")
        await admin_status.check_backup()
        self.assertIn(admin_status.BACKUP_RERUN, self.sent[0].text)
        result = await admin_status.backup_retest(None, "daily")
        self.assertTrue(result.untested and not result.ok)
        self.assertIn("還沒有新的一輪", result.text)
        self.assertIn(admin_status.BACKUP_RERUN, result.text)
        self.write(ok=False, finished_hours_ago=0, success_hours_ago=25, error="pg_dump 失敗")
        result = await admin_status.backup_retest(None, "daily")
        self.assertFalse(result.untested or result.ok, "重跑了又失敗：照實說還是壞")
        self.assertIn("pg_dump 失敗", result.text)

    def test_registered_as_its_own_row_before_settings(self):
        order = admin_status.KIND_ORDER
        self.assertLess(order.index("backup"), order.index("settings"))
        admin_status.register_kinds(SimpleNamespace())
        self.assertEqual(owner_alerts.title("backup"), "備份")


class ForeignGuildsStatusTests(unittest.IsolatedAsyncioTestCase):
    """「別人的伺服器」那一項：有還沒決定的黃、都留著或沒有綠；說明（看詳細）列名稱與處置；沒有重測按鈕。"""

    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        owner_alerts.set_listener(lambda alert: None)
        self.entries = []
        cog = SimpleNamespace(foreign_guilds=mock.AsyncMock(side_effect=lambda: list(self.entries)))
        self.bot = SimpleNamespace(get_cog=lambda name: cog if name == "OwnerAlertCommands" else None)

    @staticmethod
    def entry(gid, name, kept):
        from commands.owner_alert_commands import ForeignGuild
        return ForeignGuild(guild_id=gid, name=name, owner_id=7, owner_name="the_owner", member_count=4, kept=kept)

    async def test_undecided_is_yellow_and_names_are_listed(self):
        status = await admin_status.foreign_guilds_status(self.bot)
        self.assertEqual("ok", status.level)
        self.assertIn("沒有", status.text)
        self.entries = [self.entry(900, "別人的伺服器", False), self.entry(901, "Alpha", True)]
        status = await admin_status.foreign_guilds_status(self.bot)
        self.assertEqual("watch", status.level)
        self.assertIn("還沒決定 1 個：別人的伺服器（900）", status.text)
        self.assertIn("留著 1 個：Alpha（901）", status.text)
        self.assertIn("主控台的「別人的伺服器」", status.text)
        self.entries = [self.entry(901, "Alpha", True)]
        self.assertEqual("ok", (await admin_status.foreign_guilds_status(self.bot)).level, "都留著是綠")
        self.entries = [self.entry(1000 + n, f"站{n}", False) for n in range(15)]
        status = await admin_status.foreign_guilds_status(self.bot)
        self.assertIn("等 15 個", status.text)
        self.assertLessEqual(len(status.text), 700)

    async def test_names_are_escaped(self):
        """伺服器名稱是對方取的：遮罩連結、暴雷、粗體都不能照畫出來。"""
        self.entries = [self.entry(900, "[重新偵測](https://example.com) ||藏|| **粗**", False)]
        status = await admin_status.foreign_guilds_status(self.bot)
        self.assertIn(r"\[重新偵測](https://example.com) \|\|藏\|\| \*\*粗\*\*（900）", status.text)
        self.assertNotIn("||藏||", status.text)

    async def test_without_the_cog_it_says_so(self):
        status = await admin_status.foreign_guilds_status(SimpleNamespace(get_cog=lambda name: None))
        self.assertEqual("watch", status.level)
        self.assertIn("沒有載入", status.text)

    async def test_the_panel_row_and_the_details(self):
        admin_status.register_kinds(self.bot)
        [spec] = [s for s in owner_alerts.kinds() if s.kind == "foreign_guilds"]
        self.assertEqual("別人的伺服器", spec.title)
        self.assertIsNone(spec.retest, "沒有東西可探測：處置在主控台")
        self.entries = [self.entry(900, "別人的伺服器", False)]
        status = await owner_alerts.status_of("foreign_guilds")
        self.assertEqual("watch", status.level)
        details = "\n".join(admin_status._details_pages([(spec, status, "*")]))
        self.assertIn("🟡 **別人的伺服器**：還沒決定 1 個：別人的伺服器（900）", details)
        owner_alerts.reset()
        owner_alerts.register("foreign_guilds", title="別人的伺服器", status=lambda: admin_status.foreign_guilds_status(self.bot))
        view = await admin_status.render_status()
        self.assertIn("🟡 **別人的伺服器**", layout_text(view))
        self.assertNotIn("owner:panel:0:foreign_guilds:*", ids_of(view), "沒有重測按鈕")
        assert_unique_ids(self, view)


if __name__ == "__main__":
    unittest.main()
