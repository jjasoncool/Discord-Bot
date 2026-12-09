"""要群主介入的狀況：`utils/owner_alerts.py` 的警報匯流排、`commands/owner_alert_commands.py` 的私訊＋「重新偵測」與
「機器人狀態」、`utils/discord_members.require_access(allow_dm=)`、`utils/dm_notifier.send_dm(view=, files=)`、`LLMService.probe`。

守的底線：
- 下層任何執行緒 `emit` 一把警報，群主收到一則私訊、底下一顆「重新偵測」；同一把一小時內只送一次，嚴重度升高照送，
  解除後再壞會再送
- listener 還沒接上時發的警報不會丟，接上就補送（一直沒接上的行程只留最近幾則）；接的人出錯不影響發警報的那條請求
- 按鈕只有群主能按（私訊裡也是）；按了跑那種狀況登記的重測，結果補在同一則訊息底下：成功就解除警報、按鈕變「已恢復」停用，
  失敗按鈕留著（那則還記著，之後後端自己好了要回寫）；重測函式出錯也要把按鈕還回去；同一次重測順便解除的其他警報，
  它們的私訊也標成已恢復；從「機器人狀態」面板按的，結果寫在面板上、整個面板重畫（重新整理與各項目的按鈕都還在）
- 通知一則一則依序送：同一把先「壞了」後「好了」，「好了」回寫得到「壞了」那則
- 自癒成功那種一行通知沒有按鈕，順便把放棄那則標成已恢復
- 「那一把還在不在」（`is_active`）、「這一種還有哪幾把」（`active(kind=)`）只查不改，key 照清理後的樣子比；解除後回 False
- 「機器人狀態」是主控台的一個畫面（`admin_status`，那邊自己的測試守）；從面板按重測，結果寫在面板最上面、整個面板重畫
- 私訊裡傳文字不會叫出任何選單（主控台只由 /server_manager 進）
- Lemonade 的重測：清自癒紀錄、向量與聊天模型各真的算一次，各自照結果解除自己的警報；按的那一把照它那顆的結果回報；
  向量模型好了才回填向量、聊天模型好了才叫醒 Telegram 補判
- 自癒放棄中的模型行程換了（群主重啟 Lemonade）：自動重新偵測；好了一行通知、舊警報標已恢復；還是壞就重發一則警報
- 讀字模型在不在吃模型常駐那一輪的快照（交給 /askai 的讀圖核心）：只在讀圖開關開著、/askai 的元件在時；不另開一條輪詢
- 模型常駐每分鐘一輪（cog 卸下時停）、登記「模型常駐」那一項；「全部重測」碰到它只看、不解除停用
- `LLMService.probe` 真的算一次：拿著閘門、不重試；碰到後端壞掉的 5xx（叫過重開）再探一次；失敗回報原因（帶後端講的那句話）
- `LLMService.probe_as_is`（讀字模型的重測）：拿閘門、不先推載入、不自癒、不重試，壞了回報
- `LLMService.probe_reply`（照一般請求的思考設定送一題）：拿閘門（等有上限）、先確認載入、不自癒、不重試，思考開關照頂層、
  強度照給的；沒寫出字算失敗，撞長度上限、逾時、後端回錯誤碼各自標出種類；用時才換進來的模型不換、算沒測到
  不往外丟；等不到閘門也回報；用完就丟的連線池會關掉
- `OWNER_ID` 沒設：不送、不炸
- 私訊的 `view`、`file`、`files` 有給才帶；私訊的單檔上限跟沒加成的伺服器一樣，比加成過的伺服器小（私訊用不到加成）
- 別人把 bot 拉進他的伺服器（擁有者不是群主）：私訊群主那個伺服器的樣子（人數、擁有者、誰什麼時候拉的、給了哪些權限、
  裡面的主伺服器群友）與「留著」「退出」，只有群主按得了；開機時還沒決定的每個行程提醒一次，按過留著就不再提醒；
  退出後紀錄拿掉，再被拉進去會重新私訊。主控台與狀態面板看的清單只有別人的伺服器、還沒決定的排前面；剛退出的不列、
  不會再退一次、開機的提醒也不送，退出失敗照樣列著。對方取的伺服器名稱與帳號名稱在私訊與結果那一行都跳脫 markdown。那邊來的事件在總入口就丟掉、斜線指令與 require_access 都擋（在自己伺服器是
  管理員不等於是我們的管理員）；私訊裡認主伺服器、每天的維護都只看群主擁有的伺服器

執行：
    cd src && python -m unittest test.test_owner_alerts -v
"""
import asyncio
import contextlib
import os
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import discord

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import admin_status
from commands import owner_alert_commands as oac
from services import llm_service
from utils.discord_content import DM_UPLOAD_LIMIT, layout_text, upload_limit
from services.llm_service import LLMService, ProbeResult
from utils import discord_members, dm_notifier, owner_alerts
from utils.owner_alerts import RetestResult

OWNER = 42


class BusTests(unittest.TestCase):
    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        self.now = 0.0
        patcher = mock.patch.object(owner_alerts, "_clock", lambda: self.now)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.got = []
        owner_alerts.set_listener(self.got.append)

    def test_emit_once_per_hour_until_resolved(self):
        self.assertTrue(owner_alerts.emit("lemonade", "emb", "壞了"))
        self.assertFalse(owner_alerts.emit("lemonade", "emb", "還是壞"), "一小時內同一把不重送")
        self.assertEqual([a.text for a in self.got], ["壞了"])
        self.assertEqual([a.text for a in owner_alerts.active()], ["還是壞"], "狀態面板看得到最新的文字")
        self.now = owner_alerts.RESEND_SECONDS + 1
        self.assertTrue(owner_alerts.emit("lemonade", "emb", "一小時後還壞"))
        owner_alerts.resolve("lemonade", "emb")
        self.assertTrue(owner_alerts.emit("lemonade", "emb", "解除後又壞"), "解除後再壞馬上再送")
        self.assertEqual(len(self.got), 3)
        self.assertEqual(self.got[-1].since, self.now, "解除後是新的一把，時間重算")

    def test_escalation_is_sent_despite_the_hourly_dedupe(self):
        """先送了「還會再試」的警告，之後「放棄了、要你處理」不能被一小時去重吃掉；降級或同級照舊不重送。"""
        self.assertTrue(owner_alerts.emit("lemonade", "emb", "重開了還是壞", severity="warning"))
        self.assertFalse(owner_alerts.emit("lemonade", "emb", "第二次還是壞", severity="warning"))
        self.assertTrue(owner_alerts.emit("lemonade", "emb", "放棄", severity="error"))
        self.assertFalse(owner_alerts.emit("lemonade", "emb", "放棄（更新）", severity="error"))
        self.assertFalse(owner_alerts.emit("lemonade", "emb", "又一次警告", severity="warning"))
        self.assertFalse(owner_alerts.emit("lemonade", "emb", "又放棄", severity="error"),
                         "中間被去重的警告不算：最後送出去的已經是放棄，同級不重送")
        self.assertEqual([a.text for a in self.got], ["重開了還是壞", "放棄"])

    def test_backlog_without_a_listener_is_capped(self):
        """沒接 listener 的行程（search-mcp 這類）通知送不出去：待送的只留最近幾則，不會一直長。"""
        owner_alerts.set_listener(None)
        for i in range(owner_alerts._PENDING_MAX + 20):
            owner_alerts.inform("lemonade", f"m{i}", f"第 {i} 則")
        late = []
        owner_alerts.set_listener(late.append)
        self.assertEqual(len(late), owner_alerts._PENDING_MAX)
        self.assertEqual(late[-1].text, f"第 {owner_alerts._PENDING_MAX + 19} 則", "留的是最近的")

    def test_backlog_is_delivered_when_listener_attaches(self):
        owner_alerts.set_listener(None)
        owner_alerts.emit("pgvector", "raw", "連不上")
        owner_alerts.inform("pgvector", "raw", "好了")
        late = []
        owner_alerts.set_listener(late.append)
        self.assertEqual([(a.severity, a.text) for a in late], [("error", "連不上"), ("info", "好了")])
        self.assertEqual(owner_alerts.active(), [], "一行通知順便解除")

    def test_inform_resolves_and_has_no_button_semantics(self):
        owner_alerts.emit("lemonade", "emb", "壞了")
        owner_alerts.inform("lemonade", "emb", "救回來了")
        self.assertEqual([a.severity for a in self.got], ["error", "info"])
        self.assertEqual(owner_alerts.active(), [])

    def test_is_active_and_active_by_kind_only_look(self):
        owner_alerts.emit("model_residency", "Big Model/7B", "不在")
        owner_alerts.emit("lemonade", "emb", "壞了")
        self.assertTrue(owner_alerts.is_active("model_residency", "Big Model/7B"), "key 照清理後的樣子比")
        self.assertFalse(owner_alerts.is_active("lemonade", "Big Model/7B"))
        self.assertEqual([a.key for a in owner_alerts.active(kind="model_residency")], ["Big_Model_7B"])
        self.assertEqual(len(owner_alerts.active()), 2, "查詢不會解除任何一把")
        self.assertFalse(owner_alerts.emit("model_residency", "Big Model/7B", "不在"), "只查不改：去重照舊")
        owner_alerts.resolve("model_residency", "Big Model/7B")
        self.assertFalse(owner_alerts.is_active("model_residency", "Big Model/7B"))

    def test_retest_resolves_only_on_success(self):
        calls = []

        async def retest(key):
            calls.append(key)
            return RetestResult(key == "good", "詳情")

        owner_alerts.register("x", title="X", retest=retest)
        owner_alerts.emit("x", "good", "a")
        owner_alerts.emit("x", "bad", "b")
        self.assertTrue(asyncio.run(owner_alerts.retest("x", "good")).ok)
        self.assertFalse(asyncio.run(owner_alerts.retest("x", "bad")).ok)
        self.assertEqual(calls, ["good", "bad"])
        self.assertEqual([a.key for a in owner_alerts.active()], ["bad"])
        self.assertFalse(asyncio.run(owner_alerts.retest("nope", "k")).ok, "沒登記的沒有重測")
        self.assertEqual(owner_alerts.title("x"), "X")
        self.assertEqual(owner_alerts.title("nope"), "nope")

    def test_status_line_accepts_sync_async_and_failures(self):
        async def slow():
            return "async 狀態"

        def boom():
            raise RuntimeError("查不到")

        owner_alerts.register("a", title="A", status=lambda: "同步狀態")
        owner_alerts.register("b", title="B", status=slow)
        owner_alerts.register("c", title="C", status=boom)
        owner_alerts.register("d", title="D")
        self.assertEqual(asyncio.run(owner_alerts.status_line("a")), "同步狀態")
        self.assertEqual(asyncio.run(owner_alerts.status_line("b")), "async 狀態")
        with self.assertLogs("utils.owner_alerts", "WARNING"):
            self.assertIn("RuntimeError", asyncio.run(owner_alerts.status_line("c")))
        self.assertEqual(asyncio.run(owner_alerts.status_line("d")), "")
        self.assertEqual([k.kind for k in owner_alerts.kinds()], ["a", "b", "c", "d"], "照登記順序")

    def test_key_is_made_safe_for_custom_ids(self):
        self.assertEqual(owner_alerts.clean_key("Qwen3-Embedding-0.6B-GGUF"), "Qwen3-Embedding-0.6B-GGUF")
        self.assertEqual(owner_alerts.clean_key("a b:c/d"), "a_b_c_d")
        self.assertEqual(len(owner_alerts.clean_key("x" * 200)), 60)
        self.assertEqual(owner_alerts.clean_key(""), "_")
        owner_alerts.emit("k", "a b", "t")
        self.assertEqual(owner_alerts.active()[0].key, "a_b")
        self.assertIsNotNone(owner_alerts.resolve("k", "a b"), "解除時用原本的 key 也找得到")

    def test_listener_errors_are_swallowed(self):
        owner_alerts.set_listener(lambda alert: (_ for _ in ()).throw(RuntimeError("dm broke")))
        with self.assertLogs("utils.owner_alerts", "WARNING"):
            self.assertTrue(owner_alerts.emit("k", "a", "t"))

    def test_emit_from_another_thread(self):
        thread = threading.Thread(target=owner_alerts.emit, args=("k", "a", "從別的執行緒"))
        thread.start()
        thread.join(2)
        self.assertEqual([a.text for a in self.got], ["從別的執行緒"])


def make_interaction(*, user_id=OWNER, dm=True, content="🛑 放棄了", panel=False):
    state = {"done": False}

    async def mark_done(*args, **kwargs):
        state["done"] = True
    # 回應過（defer、send_message 或 edit_message）之後 is_done 變 True，後面的換畫面才會像真的一樣改原訊息
    return SimpleNamespace(
        guild=None if dm else SimpleNamespace(id=1), data={}, channel=SimpleNamespace(id=5),
        client=SimpleNamespace(get_cog=lambda name: None, guilds=[]),
        user=SimpleNamespace(id=user_id, display_name="群主"),
        message=SimpleNamespace(content="" if panel else content, embeds=["status-embed"] if panel else [],
                                flags=SimpleNamespace(ephemeral=False), edit=mock.AsyncMock()),
        response=SimpleNamespace(edit_message=mock.AsyncMock(side_effect=mark_done), send_message=mock.AsyncMock(side_effect=mark_done),
                                 defer=mock.AsyncMock(side_effect=mark_done), is_done=lambda: state["done"]),
        followup=SimpleNamespace(send=mock.AsyncMock()),
        edit_original_response=mock.AsyncMock(),
    )


def button_of(view):
    [child] = [c for c in view.children if isinstance(getattr(c, "item", c), discord.ui.Button)]
    return getattr(child, "item", child)


class CogTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        self.sent = []
        self.owner_user = SimpleNamespace(id=OWNER, name="群主")

        async def fake_send_dm(user, *, content=None, embed=None, file=None, view=None):
            await asyncio.sleep(0)      # 真的送要等 Discord 回來，讓別的通知有機會插隊
            message = SimpleNamespace(content=content, view=view, edit=mock.AsyncMock())
            self.sent.append(message)
            return message

        self.bot = SimpleNamespace(
            add_dynamic_items=mock.Mock(), remove_dynamic_items=mock.Mock(),
            get_cog=lambda name: None,
            telegram_relay_worker=None,
        )
        self.cog = oac.OwnerAlertCommands(self.bot)
        # 重測成功會回填正式資料庫的向量：每個測試都換成替身，程式改壞了也碰不到正式資料
        self.backfill = mock.Mock(return_value=0)
        for p in (mock.patch.object(oac, "send_dm", fake_send_dm),
                  mock.patch.object(oac, "resolve_user", mock.AsyncMock(return_value=self.owner_user)),
                  mock.patch("llm.storage.ai_interactions_store.backfill_embeddings", self.backfill),
                  # 其餘八項的狀態函式會去讀設定檔、算權限：這裡只測通知與 Lemonade 那項，不登記它們
                  mock.patch.object(oac.admin_status, "register_kinds", mock.Mock()),
                  mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})):
            p.start()
            self.addCleanup(p.stop)

    async def asyncSetUp(self):
        self.bot.loop = asyncio.get_running_loop()
        await self.cog.cog_load()
        self.addAsyncCleanup(self.cog.cog_unload)
        self.bot.add_dynamic_items.assert_called_once_with(oac.RetestButton, oac.GuildAccessButton,
                                                           *admin_status.DYNAMIC_ITEMS)

    async def test_alert_becomes_a_dm_with_a_retest_button(self):
        await self.cog.deliver(owner_alerts.Alert("lemonade", "emb", "🛑 放棄", "error", 0.0, 0.0))
        [message] = self.sent
        self.assertEqual(message.content, "🛑 放棄")
        button = button_of(message.view)
        self.assertEqual(button.custom_id, "owner:retest:lemonade:emb")
        self.assertFalse(button.disabled)
        m = oac.RetestButton.__discord_ui_compiled_template__.fullmatch(button.custom_id)
        self.assertEqual((m["kind"], m["key"]), ("lemonade", "emb"), "重啟後從 custom_id 解析得回")

    async def test_emit_from_a_thread_reaches_the_owner(self):
        done = asyncio.Event()
        original = self.cog.deliver

        async def deliver(alert):
            await original(alert)
            done.set()
        self.cog.deliver = deliver
        threading.Thread(target=owner_alerts.emit, args=("lemonade", "emb", "從執行緒")).start()
        await asyncio.wait_for(done.wait(), 5)
        self.assertEqual([m.content for m in self.sent], ["從執行緒"])

    async def test_info_marks_the_old_alert_message_as_recovered(self):
        await self.cog.deliver(owner_alerts.Alert("lemonade", "emb", "🛑 放棄", "error", 0.0, 0.0))
        old = self.sent[0]
        await self.cog.deliver(owner_alerts.Alert("lemonade", "emb", "🔧 救回來了", "info", 0.0, 0.0))
        self.assertEqual(self.sent[1].content, "🔧 救回來了")
        self.assertIsNone(self.sent[1].view, "一行通知沒有按鈕")
        kwargs = old.edit.await_args.kwargs
        self.assertIn("已恢復", kwargs["content"])
        self.assertTrue(button_of(kwargs["view"]).disabled)

    async def test_pressing_retest_runs_it_and_writes_back(self):
        retest = mock.AsyncMock(return_value=RetestResult(True, "向量模型 0.4 秒"))
        owner_alerts.register("lemonade", title="模型後端", retest=retest)
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        interaction = make_interaction()
        await self.cog.handle_retest(interaction, "lemonade", "emb")
        retest.assert_awaited_once_with("emb")
        busy = interaction.response.edit_message.await_args.kwargs
        self.assertTrue(button_of(busy["view"]).disabled, "跑的時候按鈕先停用，不能連按")
        final = interaction.edit_original_response.await_args.kwargs
        self.assertIn("🛑 放棄", final["content"], "原本的文字留著")
        self.assertIn("重新偵測：正常", final["content"])
        self.assertIn("向量模型 0.4 秒", final["content"])
        button = button_of(final["view"])
        self.assertTrue(button.disabled)
        self.assertEqual(button.label, "已恢復")
        self.assertEqual(owner_alerts.active(), [], "成功就解除")

    async def test_untested_retest_is_not_written_as_broken(self):
        """顯示卡被佔著、這次根本沒測到：不能寫「❌ 還是壞」，按鈕留著讓群主晚點再按。"""
        retest = mock.AsyncMock(return_value=RetestResult(False, "向量模型沒測到（顯示卡被別的工作佔著）", untested=True))
        owner_alerts.register("lemonade", title="模型後端", retest=retest)
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        interaction = make_interaction()
        await self.cog.handle_retest(interaction, "lemonade", "emb")
        final = interaction.edit_original_response.await_args.kwargs
        self.assertIn("⏳", final["content"])
        self.assertIn("這次沒測到", final["content"])
        self.assertNotIn("還是壞", final["content"])
        self.assertFalse(button_of(final["view"]).disabled)

    async def test_a_newer_dm_for_the_same_alert_closes_the_older_one(self):
        """同一把先送了警告、後來升級成放棄又送一則：舊那則收掉（按鈕停用、指向新那則），只留一顆能按的按鈕。"""
        owner_alerts.emit("lemonade", "emb", "⚠️ 重開了還是壞", severity="warning")
        await asyncio.sleep(0.01)
        owner_alerts.emit("lemonade", "emb", "🛑 放棄", severity="error")
        await asyncio.sleep(0.01)
        self.assertEqual(len(self.sent), 2)
        old = self.sent[0].edit.await_args.kwargs
        self.assertIn("見下一則", old["content"])
        self.assertTrue(button_of(old["view"]).disabled)
        owner_alerts.inform("lemonade", "emb", "🔧 已重開並確認能算")
        await asyncio.sleep(0.01)
        self.assertIn("已恢復", self.sent[1].edit.await_args.kwargs["content"], "恢復時回寫的是最新那則")

    async def test_automatic_retest_closes_dms_of_alerts_it_resolves_on_the_side(self):
        """自動重測順便測好了另一顆（它還掛著之前的警告）：那則私訊也要補「已恢復」，不能面板綠燈、私訊還叫人處理。"""
        owner_alerts.emit("lemonade", "chat", "⚠️ 重開了還是壞", severity="warning")
        await asyncio.sleep(0.01)
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(True, "chat", 1.0)}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]),
                                        replaced_backends=mock.Mock(return_value=["emb"]))
        await self.cog.check_backend_restarts()
        await asyncio.sleep(0.01)
        self.assertEqual(owner_alerts.active(), [])
        self.assertIn("已恢復", self.sent[0].edit.await_args.kwargs["content"])

    async def test_failed_retest_keeps_the_button(self):
        owner_alerts.register("lemonade", title="模型後端", retest=mock.AsyncMock(return_value=RetestResult(False, "還是 5xx")))
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        interaction = make_interaction()
        await self.cog.handle_retest(interaction, "lemonade", "emb")
        final = interaction.edit_original_response.await_args.kwargs
        self.assertIn("還是壞", final["content"])
        self.assertIn("還是 5xx", final["content"])
        self.assertFalse(button_of(final["view"]).disabled)
        self.assertEqual([a.key for a in owner_alerts.active()], ["emb"])

    async def test_retest_resolving_other_alerts_marks_their_messages_too(self):
        async def retest(key):
            owner_alerts.resolve("lemonade", "chat")
            return RetestResult(True)
        owner_alerts.register("lemonade", title="模型後端", retest=retest)
        owner_alerts.emit("lemonade", "emb", "emb 壞")
        owner_alerts.emit("lemonade", "chat", "chat 壞")
        await self.cog.deliver(owner_alerts.active()[1])
        chat_message = self.sent[0]
        await self.cog.handle_retest(make_interaction(), "lemonade", "emb")
        self.assertIn("已恢復", chat_message.edit.await_args.kwargs["content"])

    async def test_retest_from_the_status_panel_redraws_the_panel(self):
        owner_alerts.register("lemonade", title="模型後端", retest=mock.AsyncMock(return_value=RetestResult(True, "都正常")),
                              status=lambda: "這一小時沒有重開過")
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        await self.cog.deliver(owner_alerts.active()[0])
        dm = self.sent[0]
        panel = make_interaction(panel=True)
        await self.cog.handle_retest(panel, "lemonade", "emb", panel_expanded=True)
        panel.response.defer.assert_awaited_once()
        panel.response.edit_message.assert_not_awaited()
        kwargs = panel.edit_original_response.await_args.kwargs
        self.assertEqual(set(kwargs), {"view", "content", "embed"}, "改成新版版面要明確清掉 content 與 embed")
        self.assertIsNone(kwargs["content"])
        self.assertIsNone(kwargs["embed"])
        text = layout_text(kwargs["view"])
        self.assertIn("重新偵測：正常——都正常", text, "結果寫在面板最上面")
        self.assertIn("🟢 **模型後端**", text, "面板重畫成現況")
        ids = [getattr(getattr(c, "item", c), "custom_id", None) for c in kwargs["view"].walk_children()]
        self.assertIn("owner:status:refresh1", ids, "重新整理還在（面板是展開的）")
        self.assertIn("owner:panel:1:lemonade:*", ids, "沒警報了，重測按鈕的 key 變回 *")
        self.assertIn("已恢復", dm.edit.await_args.kwargs["content"], "警報那則私訊也標成已恢復")

    async def test_old_embed_panel_button_redraws_as_the_new_panel(self):
        """升級前發出去的 embed 版狀態面板還在私訊裡：上面的重測按鈕沒帶展開旗標，要當面板處理、換成新版版面，不能只剩一顆按鈕。"""
        owner_alerts.register("lemonade", title="模型後端", retest=mock.AsyncMock(return_value=RetestResult(True, "都正常")),
                              status=lambda: "這一小時沒有重開過")
        old_panel = make_interaction(panel=True)     # message.embeds 非空、flags 沒有 components_v2
        await self.cog.handle_retest(old_panel, "lemonade", "*")
        old_panel.response.defer.assert_awaited_once()
        kwargs = old_panel.edit_original_response.await_args.kwargs
        self.assertIsInstance(kwargs["view"], discord.ui.LayoutView)
        self.assertIsNone(kwargs["content"])
        self.assertIsNone(kwargs["embed"])
        self.assertIn("正常 2 項：模型後端", layout_text(kwargs["view"]), "重畫成新版面板（沒展開，正常的收成一行）")

    async def test_retest_all_only_probes_lemonade_without_resetting(self):
        """面板的「全部重測」只是看看：模型後端只探測，不清自癒紀錄與放棄名單。"""
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(True, "chat", 1.3)}
        llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda embedding: probes[embedding]),
                              probe_backend=mock.AsyncMock(), replaced_backends=lambda: [])
        self.cog._llm = llm
        interaction = make_interaction()
        interaction.client.get_cog = lambda name: self.cog if name == "OwnerAlertCommands" else None
        with mock.patch.object(oac.lemonade_admin, "reset_cache") as reset, \
                mock.patch.object(oac.lemonade_admin, "release"), \
                mock.patch.object(oac.lemonade_admin, "heal_state", return_value=([], {})), \
                mock.patch.object(oac.lemonade_admin, "heal_summary", return_value="這一小時沒有重開過"):
            await admin_status.retest_all(interaction)
        reset.assert_not_called()
        self.assertEqual(llm.probe.await_count, 2, "兩顆主模型各算一次")
        text = layout_text(interaction.edit_original_response.await_args.kwargs["view"])
        self.assertIn("2 項正常", text)
        self.assertIn("沒清自癒紀錄", text)
        self.assertIn("模型常駐只看現況、沒解除停用", text)

    async def test_retest_all_only_looks_at_residency_without_resuming(self):
        """「全部重測」碰到模型常駐只看（look），不解除停用（resume 只給私訊與那一列的重測）。"""
        self.cog.residency = SimpleNamespace(look=mock.AsyncMock(return_value=RetestResult(False, "停用中")),
                                             resume=mock.AsyncMock(), status=lambda: Status("alert", "停用中"))
        owner_alerts.register(oac.model_residency.ALERT_KIND, title="模型常駐", retest=self.cog.retest_residency,
                              status=self.cog.residency.status)
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(return_value=ProbeResult(True, "m", 0.1)),
                                        probe_backend=mock.AsyncMock(), replaced_backends=lambda: [])
        interaction = make_interaction()
        interaction.client.get_cog = lambda name: self.cog if name == "OwnerAlertCommands" else None
        with mock.patch.object(oac.lemonade_admin, "release"), \
                mock.patch.object(oac.lemonade_admin, "heal_state", return_value=([], {})), \
                mock.patch.object(oac.lemonade_admin, "heal_summary", return_value="沒有"):
            await admin_status.retest_all(interaction)
        self.cog.residency.look.assert_awaited_once()
        self.cog.residency.resume.assert_not_awaited()

    async def test_a_residency_retest_passes_its_key(self):
        """私訊與那一列的「重新偵測」帶著警報的 key 交給模型常駐：只有停用那一則解除停用（判斷在模型常駐）。"""
        self.cog.residency = SimpleNamespace(retest=mock.AsyncMock(return_value=RetestResult(False, "看過了")))
        await self.cog.retest_residency("slots_llm")
        self.cog.residency.retest.assert_awaited_once_with("slots_llm")

    async def test_a_console_result_line_does_not_clear_the_stop_alert(self):
        """主控台「模型」做完私訊一行（key console）；收拾不了而停用時，停用警報（key stopped）要留著。"""
        kind = oac.model_residency.ALERT_KIND
        owner_alerts.emit(kind, oac.model_residency.STOPPED_KEY, "🛑 停用", severity="error")
        self.cog.residency = SimpleNamespace(try_start=lambda label: True, busy_with=None,
                                             run_op=mock.AsyncMock(return_value="❌ 收拾不了，自動載入已停用"))
        started, line = self.cog.start_residency_op("apply", page_models=["a"], picked=[])
        self.assertTrue(started)
        self.assertIn("開始", line)
        for _ in range(20):
            await asyncio.sleep(0)
        self.assertTrue(owner_alerts.is_active(kind, oac.model_residency.STOPPED_KEY))
        self.assertTrue(any("收拾不了" in (m.content or "") for m in self.sent), "結果私訊出去")

    async def test_a_second_console_operation_while_one_runs_is_told_to_wait(self):
        from datetime import datetime
        self.cog.residency = SimpleNamespace(try_start=lambda label: False,
                                             busy_with=("改常駐模型", datetime(2026, 12, 7, 10, 31)))
        started, line = self.cog.start_residency_op("apply", page_models=["a"], picked=[])
        self.assertFalse(started)
        self.assertIn("上一個操作還在做（改常駐模型，10:31 開始）", line)

    async def test_the_residency_loop_runs_while_the_cog_is_loaded(self):
        self.assertIsNotNone(self.cog.residency)
        self.assertFalse(self.cog._residency_watch.done())
        self.assertIn(oac.model_residency.ALERT_KIND, [spec.kind for spec in owner_alerts.kinds()])
        task = self.cog._residency_watch
        await self.cog.cog_unload()
        await asyncio.sleep(0)
        self.assertTrue(task.cancelled() or task.done())

    async def test_failed_retest_keeps_the_dm_for_a_later_heal(self):
        owner_alerts.register("lemonade", title="模型後端", retest=mock.AsyncMock(return_value=RetestResult(False, "還是 5xx")))
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        await self.cog.deliver(owner_alerts.active()[0])
        dm = self.sent[0]
        press = make_interaction()
        press.message = dm
        await self.cog.handle_retest(press, "lemonade", "emb")
        await self.cog.deliver(owner_alerts.Alert("lemonade", "emb", "🔧 自己好了", "info", 0.0, 0.0))
        content = dm.edit.await_args.kwargs["content"]
        self.assertIn("還是 5xx", content, "回寫在重測失敗那一行之後")
        self.assertIn("已恢復", content)

    async def test_retest_exception_restores_the_button(self):
        owner_alerts.register("lemonade", title="模型後端", retest=mock.AsyncMock(side_effect=RuntimeError("rules file missing")))
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        interaction = make_interaction()
        with self.assertLogs("commands.owner_alert_commands", "ERROR"):
            await self.cog.handle_retest(interaction, "lemonade", "emb")
        final = interaction.edit_original_response.await_args.kwargs
        self.assertIn("重測出錯：RuntimeError", final["content"])
        self.assertFalse(button_of(final["view"]).disabled, "不能停在「偵測中」")
        self.assertEqual([a.key for a in owner_alerts.active()], ["emb"])

    async def test_notifications_are_delivered_in_order(self):
        error = owner_alerts.Alert("lemonade", "emb", "🛑 壞了", "error", 0.0, 0.0)
        info = owner_alerts.Alert("lemonade", "emb", "🔧 好了", "info", 0.0, 0.0)
        await asyncio.gather(self.cog.deliver(error), self.cog.deliver(info))
        self.assertEqual([m.content for m in self.sent], ["🛑 壞了", "🔧 好了"])
        self.assertIn("已恢復", self.sent[0].edit.await_args.kwargs["content"], "「好了」回寫得到「壞了」那則")

    async def test_only_the_owner_can_press(self):
        retest = mock.AsyncMock(return_value=RetestResult(True))
        owner_alerts.register("lemonade", title="模型後端", retest=retest)
        stranger = make_interaction(user_id=7)
        await self.cog.handle_retest(stranger, "lemonade", "emb")
        retest.assert_not_awaited()
        stranger.response.edit_message.assert_not_awaited()
        self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
            nobody = make_interaction()
            await self.cog.handle_retest(nobody, "lemonade", "emb")
        retest.assert_not_awaited()

    def test_status_panel_is_a_console_screen_not_a_separate_message(self):
        self.assertFalse(hasattr(self.cog, "show_status"), "機器人狀態由主控台直接畫 admin_status.render_status，不另發訊息")

    def test_no_dm_listener_anymore(self):
        self.assertFalse(hasattr(self.cog, "on_dm"), "私訊裡傳文字不再叫出選單，主控台只由 /server_manager 進")

    async def test_lemonade_status_levels(self):
        with mock.patch.object(oac.lemonade_admin, "heal_state", return_value=([], {})), \
                mock.patch.object(oac.lemonade_admin, "heal_summary", return_value="這一小時沒有重開過"):
            self.assertEqual((await self.cog.lemonade_status()).level, "ok")
        with mock.patch.object(oac.lemonade_admin, "heal_state", return_value=([], {"emb": 2})), \
                mock.patch.object(oac.lemonade_admin, "heal_summary", return_value="emb 這一小時重開 2 次"):
            self.assertEqual((await self.cog.lemonade_status()).level, "watch", "重開過但沒放棄＝觀察")
        with mock.patch.object(oac.lemonade_admin, "heal_state", return_value=(["emb"], {})), \
                mock.patch.object(oac.lemonade_admin, "heal_summary", return_value="emb 已放棄"):
            self.assertEqual((await self.cog.lemonade_status()).level, "alert")

    async def test_without_owner_id_nothing_is_sent(self):
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
            self.assertIsNone(await self.cog.deliver(owner_alerts.Alert("k", "a", "t", "error", 0.0, 0.0)))
        self.assertEqual(self.sent, [])

    async def test_lemonade_retest_resets_probes_and_wakes_things_up(self):
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(True, "chat", 1.3)}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]))
        worker = SimpleNamespace(running=True, wake_recheck=mock.Mock())
        self.bot.telegram_relay_worker = worker
        owner_alerts.emit("lemonade", "emb", "a")
        owner_alerts.emit("lemonade", "chat", "b")
        with mock.patch.object(oac.lemonade_admin, "reset_cache") as reset, \
             mock.patch("llm.storage.ai_interactions_store.backfill_embeddings") as backfill, \
             mock.patch.object(oac, "spawn") as spawn:
            result = await self.cog.retest_lemonade("emb")
        reset.assert_called_once()
        self.assertTrue(result.ok)
        self.assertIn("向量模型 0.4 秒", result.text)
        self.assertIn("聊天模型 1.3 秒", result.text)
        self.assertEqual(owner_alerts.active(), [], "兩顆模型的警報一起解除")
        # spawn 也用來送通知：只看回填那一筆；沒真的跑的 coroutine 收掉
        names = [c.kwargs.get("name") for c in spawn.call_args_list]
        self.assertEqual(names.count("ai_interactions 向量回填"), 1, names)
        for c in spawn.call_args_list:
            c.args[0].close()
        worker.wake_recheck.assert_called_once()

    async def test_lemonade_retest_judges_each_model_on_its_own(self):
        """向量好了、聊天還壞：向量那把解除並回填，聊天那把留著、不叫醒補判；按哪一把就回報那顆的結果。"""
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(False, "chat", 60.0, "LlmTimeoutError: 60s")}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]))
        self.bot.telegram_relay_worker = SimpleNamespace(running=True, wake_recheck=mock.Mock())
        owner_alerts.emit("lemonade", "emb", "a")
        owner_alerts.emit("lemonade", "chat", "b")
        with mock.patch.object(oac.lemonade_admin, "reset_cache"), mock.patch.object(oac, "spawn") as spawn:
            on_chat = await self.cog.retest_lemonade("chat")
            on_emb = await self.cog.retest_lemonade("emb")
            on_other = await self.cog.retest_lemonade("*")
        self.assertFalse(on_chat.ok)
        self.assertTrue(on_emb.ok, "向量那把只看向量模型")
        self.assertFalse(on_other.ok, "不是這兩顆的要兩顆都好")
        self.assertIn("聊天模型失敗（LlmTimeoutError: 60s）", on_chat.text)
        names = [c.kwargs.get("name") for c in spawn.call_args_list]
        self.assertIn("ai_interactions 向量回填", names, "向量模型好了就回填")
        for c in spawn.call_args_list:
            c.args[0].close()
        self.bot.telegram_relay_worker.wake_recheck.assert_not_called()
        self.assertEqual([a.key for a in owner_alerts.active()], ["chat"])

    async def test_backend_restart_is_noticed_and_retested(self):
        """放棄中的模型行程換了（群主重啟了 Lemonade）：自動重新偵測；好了一行通知、舊警報那則標已恢復。"""
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        await asyncio.sleep(0.01)
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(True, "chat", 1.0)}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]),
                                        replaced_backends=mock.Mock(return_value=["emb"]))
        with mock.patch.object(oac.lemonade_admin, "reset_cache"), \
             mock.patch("llm.storage.ai_interactions_store.backfill_embeddings"):
            await self.cog.check_backend_restarts()
            await asyncio.sleep(0.01)
        self.assertEqual(owner_alerts.active(), [])
        self.assertIn("偵測到 emb 的行程換了", self.sent[-1].content)
        self.assertIn("正常", self.sent[-1].content)
        self.sent[0].edit.assert_awaited()
        self.assertIn("已恢復", self.sent[0].edit.await_args.kwargs["content"])

    async def test_backend_restart_that_did_not_help_is_a_new_alert(self):
        """重啟了還是壞：當新的一輪重發警報（一小時去重不擋），群主才知道重啟沒解決。"""
        owner_alerts.emit("lemonade", "emb", "🛑 放棄")
        await asyncio.sleep(0.01)
        probes = {True: ProbeResult(False, "emb", 0.4, "LlmAPIError: HTTP 500：ErrorDeviceLost"),
                  False: ProbeResult(True, "chat", 1.0)}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]),
                                        replaced_backends=mock.Mock(return_value=["emb"]))
        with mock.patch.object(oac.lemonade_admin, "reset_cache"):
            await self.cog.check_backend_restarts()
            await asyncio.sleep(0.01)
        self.backfill.assert_not_called()      # 向量模型還壞：回填只會每筆都失敗
        self.assertEqual(len(self.sent), 2, "重啟後還是壞要再送一則")
        self.assertIn("還是壞", self.sent[-1].content)
        self.assertIn("ErrorDeviceLost", self.sent[-1].content)
        self.assertIsNotNone(self.sent[-1].view, "要人介入的警報帶重新偵測按鈕")
        self.assertEqual([a.key for a in owner_alerts.active()], ["emb"])

    async def test_no_given_up_model_means_nothing_happens(self):
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(), replaced_backends=mock.Mock(return_value=[]))
        await self.cog.check_backend_restarts()
        self.cog._llm.probe.assert_not_awaited()
        self.assertEqual(self.sent, [])

    async def test_automatic_retest_keeps_other_models_given_up(self):
        """只有換了行程的那顆自動重測：不清全部紀錄（別顆沒人修，還是放棄著），只放測過能算的。"""
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(False, "chat", 1.0, "HTTP 500")}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]),
                                        replaced_backends=mock.Mock(return_value=["emb"]))
        with mock.patch.object(oac.lemonade_admin, "reset_cache") as reset, \
             mock.patch.object(oac.lemonade_admin, "release") as release:
            await self.cog.check_backend_restarts()
            await asyncio.sleep(0.01)
        reset.assert_not_called()
        release.assert_called_once_with(["emb"])

    async def test_busy_gpu_is_retried_next_minute_not_reported_broken(self):
        """顯示卡被別的工作佔著、根本沒測到：不能叫群主去重開機，下一分鐘再測。"""
        busy = ProbeResult(False, "emb", 90.0, "顯示卡被別的工作佔著", busy=True)
        probes = {True: busy, False: ProbeResult(True, "chat", 1.0)}
        replaced = mock.Mock(return_value=["emb"])
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]),
                                        replaced_backends=replaced)
        await self.cog.check_backend_restarts()
        await asyncio.sleep(0.01)
        self.assertEqual(self.sent, [])
        replaced.return_value = []                   # 同一個行程只報一次：下一分鐘靠自己記著要再測
        probes[True] = ProbeResult(True, "emb", 0.4)
        await self.cog.check_backend_restarts()
        await asyncio.sleep(0.01)
        self.assertIn("正常", self.sent[-1].content)

    async def test_lemonade_retest_reports_untested_when_the_gpu_was_busy(self):
        probes = {True: ProbeResult(False, "emb", 90.0, "顯示卡被別的工作佔著", busy=True),
                  False: ProbeResult(True, "chat", 1.0)}
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]))
        with mock.patch.object(oac.lemonade_admin, "reset_cache"):
            on_emb = await self.cog.retest_lemonade("emb")
            on_chat = await self.cog.retest_lemonade("chat")
        self.assertFalse(on_emb.ok)
        self.assertTrue(on_emb.untested)
        self.assertIn("向量模型沒測到", on_emb.text)
        self.assertTrue(on_chat.ok)

    async def test_retest_of_another_model_tests_that_model(self):
        """按 reranker 的警報重測：要真的測 reranker，不能只看兩顆主模型就解除。"""
        probes = {True: ProbeResult(True, "emb", 0.4), False: ProbeResult(True, "chat", 1.0)}
        backend = mock.AsyncMock(return_value=ProbeResult(False, "rr", 0.1, "LlmAPIError: HTTP 500"))
        self.cog._llm = SimpleNamespace(probe=mock.AsyncMock(side_effect=lambda *, embedding: probes[embedding]),
                                        probe_backend=backend)
        owner_alerts.emit("lemonade", "rr", "壞了")
        with mock.patch.object(oac.lemonade_admin, "reset_cache"):
            result = await self.cog.retest_lemonade("rr")
        backend.assert_awaited_once_with("rr")
        self.assertFalse(result.ok)
        self.assertIn("rr失敗", result.text)
        self.assertEqual([a.key for a in owner_alerts.active()], ["rr"])

    async def test_the_residency_tick_feeds_the_reader_only_while_image_reading_is_on(self):
        from services.model_residency import ResidencyTick
        observed, resumed, wanted = [], [], []
        reader = SimpleNamespace(observe_ocr=observed.append, resume_ocr=lambda: resumed.append(1))
        cog = SimpleNamespace(image_reader=lambda: reader)

        async def tick(*, want_snapshot=False):
            wanted.append(want_snapshot)
            return ResidencyTick({"ocr": {"pid": 1}}, reloaded=("ocr",))
        self.cog.residency = SimpleNamespace(tick=tick)
        self.cog._llm = SimpleNamespace(resolve_ocr_model=lambda: "ocr")
        for mode, has_cog, expected in (("on", True, 1), ("off", True, 0), ("on", False, 0)):
            with self.subTest(mode=mode, has_cog=has_cog):
                observed.clear()
                self.bot.get_cog = lambda name, has_cog=has_cog: cog if has_cog and name == "LLMCommands" else None
                with mock.patch.object(oac.switches, "current", return_value=SimpleNamespace(askai_image_read_mode=mode)):
                    await self.cog.check_residency()
                self.assertEqual(len(observed), expected)
        self.assertEqual([True, False, False], wanted, "讀圖關著不要快照")
        self.assertEqual([1], resumed, "常駐剛載回讀字模型：讀圖那邊的出錯停用提早結束")

    async def test_only_one_minute_loop_watches_the_models(self):
        self.assertFalse(hasattr(self.cog, "_ocr_watch"), "讀字模型不另開一條輪詢")
        self.assertFalse(hasattr(self.cog, "check_ocr"))

    async def test_this_process_heals_only_while_the_cog_is_loaded(self):
        self.assertTrue(oac.lemonade_admin._HEAL_ENABLED)
        await self.cog.cog_unload()
        self.assertFalse(oac.lemonade_admin._HEAL_ENABLED)
        await self.cog.cog_load()

    def test_appended_line_survives_a_long_message(self):
        """同一則重測很多次會一直變長：最新那行一定要看得到，截掉的是前面舊的。"""
        content = "🛑 放棄" + "x" * 3000
        out = oac._append_line(content, "❌ 21:00 重新偵測：還是壞")
        self.assertLessEqual(len(out), oac._MESSAGE_MAX)
        self.assertTrue(out.endswith("❌ 21:00 重新偵測：還是壞"))
        self.assertEqual(oac._append_line("短", "新"), "短\n新")


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_passes_in_dm_only_with_allow_dm(self):
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            owner = make_interaction()
            self.assertTrue(await discord_members.require_access(owner, owner_only=True, allow_dm=True))
            owner.response.send_message.assert_not_awaited()
            self.assertFalse(await discord_members.require_access(owner, owner_only=True))
            self.assertIn("伺服器", owner.response.send_message.await_args.kwargs["content"])
            stranger = make_interaction(user_id=7)
            self.assertFalse(await discord_members.require_access(stranger, owner_only=True, allow_dm=True))
            self.assertIn("擁有者", stranger.response.send_message.await_args.kwargs["content"])
            admin = make_interaction()
            self.assertTrue(await discord_members.require_access(admin, admin_only=True, allow_dm=True),
                            "私訊裡看不到身分組：allow_dm 一律只放群主，管理員限定的操作群主也能從私訊用")
            not_owner = make_interaction(user_id=7)
            self.assertFalse(await discord_members.require_access(not_owner, admin_only=True, allow_dm=True))
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
            self.assertFalse(await discord_members.require_access(make_interaction(user_id=0), owner_only=True, allow_dm=True))

    def test_home_guild(self):
        guild = SimpleNamespace(id=1, owner_id=OWNER)
        foreign = SimpleNamespace(id=2, owner_id=7)
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            self.assertIs(discord_members.home_guild(SimpleNamespace(guild=guild, client=SimpleNamespace(guilds=[]))), guild)
            self.assertIs(discord_members.home_guild(SimpleNamespace(guild=None, client=SimpleNamespace(guilds=[guild]))), guild)
            self.assertIs(discord_members.home_guild(SimpleNamespace(guild=None, client=SimpleNamespace(guilds=[foreign, guild]))),
                          guild, "別人把 bot 拉進去的伺服器不算：私訊裡照樣認得出主伺服器")
            self.assertIsNone(discord_members.home_guild(SimpleNamespace(guild=None, client=SimpleNamespace(guilds=[guild, guild]))))
            self.assertIsNone(discord_members.home_guild(SimpleNamespace(guild=None, client=SimpleNamespace(guilds=[]))))

    def test_only_servers_the_owner_owns_are_served(self):
        mine, theirs, unknown = (SimpleNamespace(id=1, owner_id=OWNER), SimpleNamespace(id=2, owner_id=7),
                                 SimpleNamespace(id=3))
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            self.assertTrue(discord_members.guild_allowed(mine))
            self.assertFalse(discord_members.guild_allowed(theirs))
            self.assertTrue(discord_members.guild_allowed(unknown), "認不出擁有者的假物件不擋")
            self.assertTrue(discord_members.guild_allowed(None))
            self.assertEqual(discord_members.served_guilds(SimpleNamespace(guilds=[theirs, mine])), [mine])
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
            self.assertTrue(discord_members.guild_allowed(theirs), "沒設群主分不出誰的伺服器：一律算可以")

    async def test_require_access_refuses_other_peoples_servers(self):
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            inside = make_interaction(user_id=7, dm=False)
            inside.guild = SimpleNamespace(id=2, owner_id=7)
            inside.user = SimpleNamespace(id=7, guild_permissions=SimpleNamespace(administrator=True))
            self.assertFalse(await discord_members.require_access(inside, admin_only=True),
                             "在自己的伺服器是管理員，不等於是我們的管理員")
            self.assertEqual(inside.response.send_message.await_args.kwargs["content"], discord_members.FOREIGN_GUILD)
            self.assertFalse(await discord_members.require_access(inside), "沒要求的操作也不做")
            home = make_interaction(user_id=7, dm=False)
            home.guild = SimpleNamespace(id=1, owner_id=OWNER)
            self.assertTrue(await discord_members.require_access(home))

    def test_a_server_still_loading_is_not_served(self):
        # 剛連上、資料還沒到的空殼分不出是誰的：先算不行；假物件沒有 unavailable，照舊算可以
        shell = SimpleNamespace(id=900, owner_id=None, unavailable=True)
        mine = SimpleNamespace(id=1, owner_id=OWNER, unavailable=False)
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            self.assertFalse(discord_members.guild_allowed(shell))
            self.assertTrue(discord_members.guild_allowed(SimpleNamespace(id=3, owner_id=None)))
            mocked = mock.MagicMock(spec=discord.Guild)
            mocked.owner_id = None
            self.assertTrue(discord_members.guild_allowed(mocked), "Mock 的 unavailable 不是真的 True：照舊算可以")
            self.assertEqual([mine], discord_members.served_guilds(SimpleNamespace(guilds=[shell, mine])))
            self.assertIs(mine, discord_members.main_guild(SimpleNamespace(guilds=[shell, mine])))
        with mock.patch.dict(os.environ, {"OWNER_ID": "0"}):
            self.assertTrue(discord_members.guild_allowed(shell), "沒設群主時一律算可以")

    def test_a_real_loading_shell_and_a_disconnected_main_server(self):
        # 真的 discord.Guild：剛連上只有 id 的空殼算不行；主伺服器斷線（GUILD_DELETE 之後 unavailable、擁有者還在）照樣算可以
        state = mock.MagicMock()
        shell = discord.Guild(data={"id": "900", "unavailable": True}, state=state)
        offline = discord.Guild(data={"id": "1", "unavailable": True, "owner_id": str(OWNER)}, state=state)
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            self.assertFalse(discord_members.guild_allowed(shell))
            self.assertTrue(discord_members.guild_allowed(offline))
            self.assertTrue(discord_members.guild_loading(shell))
            self.assertFalse(discord_members.guild_loading(offline), "斷線的主伺服器帶著擁有者：不是空殼")
            self.assertEqual([offline], discord_members.served_guilds(SimpleNamespace(guilds=[shell, offline])))
            asking = SimpleNamespace(guild_id=1, guild=None, client=SimpleNamespace(get_guild={1: offline}.get))
            self.assertIsNone(discord_members.interaction_refusal(asking), "斷線的主伺服器互動不擋")

    def test_the_dm_reason_says_wait_while_the_only_server_is_loading(self):
        shell = SimpleNamespace(id=1, owner_id=None, unavailable=True)
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            self.assertEqual(discord_members.GUILD_LOADING, discord_members.no_home_guild_reason(SimpleNamespace(guilds=[shell])))
            both = SimpleNamespace(guilds=[SimpleNamespace(id=1, owner_id=OWNER), SimpleNamespace(id=2, owner_id=OWNER)])
            self.assertEqual(discord_members.NO_HOME_GUILD, discord_members.no_home_guild_reason(both))

    async def test_a_server_still_loading_asks_to_wait(self):
        # 自己的伺服器剛連上時也是空殼：請對方稍等，不說成別人的伺服器
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            waiting = make_interaction(user_id=7, dm=False)
            waiting.guild, waiting.guild_id = SimpleNamespace(id=1, owner_id=None), 1
            waiting.client.get_guild = {1: SimpleNamespace(id=1, owner_id=None, unavailable=True)}.get
            self.assertFalse(await discord_members.require_access(waiting))
            kwargs = waiting.response.send_message.await_args.kwargs
            self.assertEqual((discord_members.GUILD_LOADING, True), (kwargs["content"], kwargs["ephemeral"]))

    async def test_a_server_the_bot_is_not_in_is_refused(self):
        # 只裝了指令、bot 本人不在的伺服器：互動帶的伺服器是 Discord 給的部分資料，沒有擁有者；要照 bot 的快取認
        cached = {1: SimpleNamespace(id=1, owner_id=OWNER)}
        with mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)}):
            outside = make_interaction(user_id=7, dm=False)
            outside.guild, outside.guild_id, outside.client.get_guild = SimpleNamespace(id=900, owner_id=None), 900, cached.get
            outside.user = SimpleNamespace(id=7, guild_permissions=SimpleNamespace(administrator=True))
            self.assertFalse(await discord_members.require_access(outside, admin_only=True), "快取裡沒有：bot 不在那裡")
            kwargs = outside.response.send_message.await_args.kwargs
            self.assertEqual((discord_members.FOREIGN_GUILD, True), (kwargs["content"], kwargs["ephemeral"]))
            home = make_interaction(user_id=7, dm=False)
            home.guild, home.guild_id, home.client.get_guild = SimpleNamespace(id=1, owner_id=None), 1, cached.get
            self.assertTrue(await discord_members.require_access(home), "快取裡有、擁有者是群主：照舊放行")


class ForeignGuildTests(unittest.IsolatedAsyncioTestCase):
    """別人把 bot 拉進他的伺服器：私訊群主那個伺服器的樣子、「留著」「退出」只有群主按得了、紀錄跟著 bot 的進出。"""

    BOT_ID = 555

    def setUp(self):
        owner_alerts.reset()
        self.addCleanup(owner_alerts.reset)
        self.sent = []

        async def fake_send_dm(user, *, content=None, embed=None, file=None, view=None):
            message = SimpleNamespace(content=content, view=view, edit=mock.AsyncMock())
            self.sent.append(message)
            return message

        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.access_file = os.path.join(tmp.name, "guild_access.json")
        friend = SimpleNamespace(id=31, bot=False, display_name="主伺服器的阿明")
        owner_home = SimpleNamespace(id=7, bot=False, display_name="對方在主伺服器的暱稱")
        self.home = SimpleNamespace(id=1, name="主伺服器", owner_id=OWNER, members=[friend, owner_home])
        self.foreign = self._guild(900, admin=True)
        self.bot = SimpleNamespace(add_dynamic_items=mock.Mock(), remove_dynamic_items=mock.Mock(),
                                   get_cog=lambda name: None, telegram_relay_worker=None,
                                   user=SimpleNamespace(id=self.BOT_ID), guilds=[self.home, self.foreign],
                                   get_guild=lambda gid: {1: self.home, 900: self.foreign}.get(gid))
        self.cog = oac.OwnerAlertCommands(self.bot)
        for p in (mock.patch.object(oac, "send_dm", fake_send_dm),
                  mock.patch.object(oac, "resolve_user", mock.AsyncMock(return_value=SimpleNamespace(id=OWNER))),
                  mock.patch.object(oac, "GUILD_ACCESS_FILE", self.access_file),
                  mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})):
            p.start()
            self.addCleanup(p.stop)

    def _guild(self, gid, *, admin=False, audit=True):
        bot_member = SimpleNamespace(id=self.BOT_ID, bot=True, display_name="bot")
        members = [SimpleNamespace(id=7, bot=False, name="the_owner", display_name="擁有者"),
                   SimpleNamespace(id=31, bot=False, display_name="阿明"),
                   SimpleNamespace(id=99, bot=False, display_name="路人"), bot_member]
        entry = SimpleNamespace(target=SimpleNamespace(id=self.BOT_ID), user=SimpleNamespace(id=7, name="the_owner"),
                                created_at=datetime(2026, 11, 20, 3, 12, 50, tzinfo=timezone.utc))

        async def audit_logs(**kwargs):
            yield SimpleNamespace(target=SimpleNamespace(id=1234), user=None, created_at=None)
            yield entry
        guild = SimpleNamespace(
            id=gid, name="別人的伺服器", owner_id=7, member_count=len(members), members=members,
            me=SimpleNamespace(guild_permissions=discord.Permissions(administrator=admin, view_audit_log=audit),
                               joined_at=datetime(2026, 11, 20, 3, 12, 50, tzinfo=timezone.utc)),
            get_member=lambda uid: next((m for m in members if m.id == uid), None),
            audit_logs=audit_logs, leave=mock.AsyncMock())
        return guild

    def _records(self):
        with mock.patch.object(oac, "GUILD_ACCESS_FILE", self.access_file):
            return oac._guild_records()

    async def test_join_sends_the_owner_a_dm_with_keep_and_leave(self):
        await self.cog.on_guild_join(self.foreign)
        [message] = self.sent
        for part in ("別人的伺服器（900）", "真人 3、機器人 1", "the\\_owner（7）", "對方在主伺服器的暱稱",
                     "11-20 11:12", "系統管理員", "檢視稽核紀錄", "主伺服器的阿明"):
            self.assertIn(part, message.content)
        self.assertNotIn("路人", message.content, "不在主伺服器的人不列名字")
        self.assertEqual([c.item.custom_id for c in message.view.children],
                         ["guild_access:keep:900", "guild_access:leave:900"])
        self.assertEqual(self._records()["900"]["state"], oac.GUILD_PENDING)
        m = oac.GuildAccessButton.__discord_ui_compiled_template__.fullmatch("guild_access:leave:900")
        self.assertEqual((m["action"], m["guild_id"]), ("leave", "900"), "重啟後從 custom_id 解析得回")

    async def test_the_owners_own_servers_send_nothing(self):
        await self.cog.on_guild_join(self.home)
        await self.cog.on_ready()
        self.assertEqual(len(self.sent), 1, "只有別人的那個")
        self.assertIn("900", self.sent[0].content)

    async def test_startup_reminds_once_per_process_and_not_after_keep(self):
        await self.cog.on_ready()
        await self.cog.on_ready()     # 重連會再觸發
        self.assertEqual(len(self.sent), 1)
        await self.cog.handle_guild_access(make_interaction(), "keep", 900)
        again = oac.OwnerAlertCommands(self.bot)
        await again.on_ready()
        self.assertEqual(len(self.sent), 1, "按過「留著」的，重開機也不再提醒")

    async def test_without_audit_permission_the_inviter_is_unknown(self):
        self.bot.guilds = [self.home, self._guild(901, audit=False)]
        await self.cog.on_ready()
        self.assertIn("誰拉的：查不到（對方沒給機器人看稽核紀錄的權限）", self.sent[0].content)
        self.assertIn("只有一般權限", self.sent[0].content)

    async def test_keep_records_the_decision_and_leave_stays_available(self):
        await self.cog.on_guild_join(self.foreign)
        interaction = make_interaction(content=self.sent[0].content)
        await self.cog.handle_guild_access(interaction, "keep", 900)
        self.assertEqual(self._records()["900"]["state"], oac.GUILD_KEPT)
        kwargs = interaction.response.edit_message.await_args.kwargs
        self.assertIn("已留著", kwargs["content"])
        self.assertEqual([c.item.disabled for c in kwargs["view"].children], [True, False])
        self.foreign.leave.assert_not_awaited()

    async def test_leave_leaves_and_the_record_goes_away(self):
        await self.cog.on_guild_join(self.foreign)
        interaction = make_interaction(content=self.sent[0].content)
        await self.cog.handle_guild_access(interaction, "leave", 900)
        self.foreign.leave.assert_awaited_once()
        self.assertIn("已退出", interaction.response.edit_message.await_args.kwargs["content"])
        await self.cog.on_guild_remove(self.foreign)
        self.assertNotIn("900", self._records())
        await self.cog.on_guild_join(self.foreign)
        self.assertEqual(len(self.sent), 2, "再被拉進去會重新私訊")

    async def test_a_server_still_loading_at_startup_is_left_alone(self):
        # READY 時主伺服器暫時不可用（空殼）：不能當成別人的伺服器私訊群主，附的「退出」會真的離開主伺服器
        shell = SimpleNamespace(id=1, name="", owner_id=None, unavailable=True, members=[])
        self.bot.guilds = [shell]
        with mock.patch.object(self.cog, "notify_foreign_guild", mock.AsyncMock()) as notify:
            await self.cog.on_ready()
        notify.assert_not_awaited()
        await self.cog.on_ready()
        self.assertEqual([], self.sent)
        self.assertFalse(os.path.exists(self.access_file), "guild_access.json 不寫")
        self.assertIsNone(await self.cog.notify_foreign_guild(shell), "直接叫也擋")
        await self.cog.on_guild_remove(shell)
        self.assertEqual([], self.sent)
        self.assertFalse(os.path.exists(self.access_file))

    async def test_a_foreign_server_waits_until_the_main_server_has_arrived(self):
        # 開機時伺服器一個一個到：別人的伺服器比主伺服器先到時，私訊會寫成擁有者不在主伺服器、群友沒有；全部到了才送
        shell = SimpleNamespace(id=1, name="", owner_id=None, unavailable=True, members=[])
        self.bot.guilds = [shell, self.foreign]
        await self.cog.on_guild_available(self.foreign)
        await self.cog.on_ready()
        await self.cog.on_guild_join(self.foreign)
        self.assertEqual([], self.sent, "主伺服器還沒到")
        self.bot.guilds = [self.home, self.foreign]
        await self.cog.on_guild_available(self.home)
        [message] = self.sent
        self.assertIn("別人的伺服器（900）", message.content)
        self.assertIn("在主伺服器的暱稱是「對方在主伺服器的暱稱」", message.content)
        self.assertIn("主伺服器的阿明", message.content)
        await self.cog.on_guild_available(self.foreign)
        await self.cog.on_ready()
        self.assertEqual(1, len(self.sent), "同一個伺服器不送兩次")

    async def test_the_owners_own_server_is_never_left_from_the_dm(self):
        self.home.leave = mock.AsyncMock()
        leave = make_interaction(content="舊的私訊")
        await self.cog.handle_guild_access(leave, "leave", 1)
        self.home.leave.assert_not_awaited()
        self.assertIn("這是群主自己的伺服器，不會退出", leave.response.edit_message.await_args.kwargs["content"])
        await self.cog.handle_guild_access(make_interaction(content="舊的私訊"), "keep", 1)
        self.assertFalse(os.path.exists(self.access_file), "不改紀錄")
        shell = SimpleNamespace(id=1, name="", owner_id=None, unavailable=True, leave=mock.AsyncMock())
        self.bot.get_guild = lambda gid: shell
        waiting = make_interaction(content="舊的私訊")
        await self.cog.handle_guild_access(waiting, "leave", 1)
        shell.leave.assert_not_awaited()
        self.assertIn(discord_members.GUILD_LOADING, waiting.response.edit_message.await_args.kwargs["content"])

    async def test_the_list_has_other_peoples_servers_undecided_first(self):
        """主控台與狀態面板看的清單：只有別人的伺服器（群主自己的、資料還沒到的空殼不列），還沒決定的排前面。"""
        kept = self._guild(901)
        kept.name = "Alpha"
        shell = SimpleNamespace(id=2, name="", owner_id=None, unavailable=True, members=[])
        self.bot.guilds = [self.home, kept, self.foreign, shell]
        self.bot.get_guild = lambda gid: {1: self.home, 900: self.foreign, 901: kept}.get(gid)
        await self.cog.decide_guild_access("keep", 901)
        entries = await self.cog.foreign_guilds()
        self.assertEqual([(e.guild_id, e.kept) for e in entries], [(900, False), (901, True)],
                         "「Alpha」照名稱排在前面，但已經留著，排到還沒決定的後面")
        first = entries[0]
        self.assertEqual((first.name, first.owner_id, first.owner_name, first.member_count),
                         ("別人的伺服器", 7, "the_owner", 4))

    async def test_after_leaving_the_server_is_not_listed_or_left_twice(self):
        """按了退出、Discord 的離開事件還沒到：清單先不列，再按一次不會再叫一次退出；之後再被拉進去照樣列。"""
        result = await self.cog.decide_guild_access("leave", 900)
        self.assertIn("已退出", result.line)
        self.assertEqual((result.keep_enabled, result.leave_enabled), (False, False))
        self.assertEqual([], await self.cog.foreign_guilds())
        again = await self.cog.decide_guild_access("leave", 900)
        self.assertIn("已經不在", again.line)
        self.foreign.leave.assert_awaited_once()
        await self.cog.on_guild_join(self.foreign)
        self.assertEqual([900], [e.guild_id for e in await self.cog.foreign_guilds()])

    async def test_a_server_left_from_the_console_gets_no_startup_reminder(self):
        """開機時伺服器還沒到齊就從主控台退出：最後一個到了才判斷提醒，那時剛退出的離開事件可能還沒到，不能再私訊它。"""
        shell = SimpleNamespace(id=1, name="", owner_id=None, unavailable=True, members=[])
        self.bot.guilds = [shell, self.foreign]
        await self.cog.on_ready()
        await self.cog.decide_guild_access("leave", 900)
        self.bot.guilds = [self.home, self.foreign]
        await self.cog.on_guild_available(self.home)
        self.assertEqual([], self.sent)

    async def test_names_from_the_other_server_are_escaped(self):
        """伺服器名稱、對方的帳號名稱是別人取的：私訊與結果那一行都跳脫 markdown；說明跟主控台同一份。"""
        self.foreign.name = "[重新偵測](https://example.com) ||藏||"
        escaped = r"\[重新偵測](https://example.com) \|\|藏\|\|"
        for member in self.foreign.members:
            if member.id == 7:
                member.name = "the_**owner**"
        await self.cog.on_guild_join(self.foreign)
        [message] = self.sent
        self.assertIn(f"伺服器：{escaped}（900）", message.content)
        self.assertIn(r"擁有者：the\_\*\*owner\*\*（7）", message.content)
        self.assertNotIn("||藏||", message.content)
        self.assertIn(discord_members.FOREIGN_GUILD_IDLE, message.content)
        self.assertIn(discord_members.GUILD_ACCESS_CHOICES, message.content)
        kept = await self.cog.decide_guild_access("keep", 900)
        self.assertIn(f"已留著「{escaped}」", kept.line)
        left = await self.cog.decide_guild_access("leave", 900)
        self.assertIn(f"已退出「{escaped}」", left.line)

    async def test_a_failed_leave_keeps_the_server_listed(self):
        self.foreign.leave.side_effect = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        with self.assertLogs(oac.logger, "WARNING"):
            result = await self.cog.decide_guild_access("leave", 900)
        self.assertIn("退出失敗", result.line)
        self.assertEqual((result.keep_enabled, result.leave_enabled), (True, True))
        self.assertEqual([900], [e.guild_id for e in await self.cog.foreign_guilds()])

    async def test_only_the_owner_can_decide(self):
        await self.cog.on_guild_join(self.foreign)
        stranger = make_interaction(user_id=7)
        await self.cog.handle_guild_access(stranger, "leave", 900)
        await self.cog.handle_guild_access(stranger, "keep", 900)
        self.foreign.leave.assert_not_awaited()
        self.assertEqual(self._records()["900"]["state"], oac.GUILD_PENDING)
        stranger.response.edit_message.assert_not_awaited()


class ForeignGuildEntryTests(unittest.IsolatedAsyncioTestCase):
    """總入口：別人伺服器來的事件整個丟掉（伺服器本身的進出照收）、斜線指令擋下；每天的維護跑在群主的伺服器。"""

    def setUp(self):
        import discord_bot
        self.discord_bot = discord_bot
        patcher = mock.patch.dict(os.environ, {"OWNER_ID": str(OWNER)})
        patcher.start()
        self.addCleanup(patcher.stop)

    @staticmethod
    def _guild(gid, owner_id):
        guild = mock.MagicMock(spec=discord.Guild)
        guild.id, guild.owner_id = gid, owner_id
        return guild

    def test_events_from_other_peoples_servers_never_reach_the_handlers(self):
        from discord.ext import commands as ext_commands
        home, foreign = self._guild(1, OWNER), self._guild(900, 7)
        bot = self.discord_bot.bot
        seen = []
        with mock.patch.object(ext_commands.Bot, "dispatch", lambda self, name, *a, **k: seen.append(name)), \
                mock.patch.object(bot, "get_guild", lambda gid: {1: home, 900: foreign}.get(gid)):
            bot.dispatch("message", SimpleNamespace(guild=foreign))
            bot.dispatch("raw_reaction_add", SimpleNamespace(guild_id=900))
            bot.dispatch("voice_state_update", SimpleNamespace(guild=foreign), None, None)
            self.assertEqual(seen, [], "訊息、raw 事件、成員事件都不往下傳")
            bot.dispatch("message", SimpleNamespace(guild=home))
            bot.dispatch("raw_message_delete", SimpleNamespace(guild_id=1))
            bot.dispatch("message", SimpleNamespace(guild=None))
            bot.dispatch("guild_join", foreign)
            bot.dispatch("guild_remove", foreign)
            bot.dispatch("ready")

            class Odd:
                @property
                def guild(self):
                    raise RuntimeError("壞掉的物件")
            bot.dispatch("message", Odd())
        self.assertEqual(seen, ["message", "raw_message_delete", "message", "guild_join", "guild_remove", "ready",
                                "message"], "主伺服器、私訊、伺服器進出照常；認不出伺服器的照常分派")

    async def test_slash_commands_in_other_peoples_servers_are_refused(self):
        sent = []

        async def fake_send(interaction, text, **kwargs):
            sent.append(text)
        check = self.discord_bot.GuardedTree.interaction_check
        with mock.patch.object(self.discord_bot, "safe_send_interaction_message", fake_send):
            self.assertFalse(await check(None, SimpleNamespace(guild=self._guild(900, 7), command=None)))
            self.assertEqual(sent, [discord_members.FOREIGN_GUILD])
            self.assertTrue(await check(None, SimpleNamespace(guild=self._guild(1, OWNER), command=None)))
            self.assertTrue(await check(None, SimpleNamespace(guild=None, command=None)), "私訊照各指令自己的規則")
            self.assertFalse(await check(None, SimpleNamespace(guild=self._guild(900, 7), command=None,
                                                               type=discord.InteractionType.autocomplete)))
        self.assertEqual(len(sent), 1, "自動完成不能回訊息：安靜擋掉")

    async def test_slash_commands_while_the_server_is_still_loading_ask_to_wait(self):
        sent = []

        async def fake_send(interaction, text, **kwargs):
            sent.append((text, kwargs.get("ephemeral")))
        shell = self._guild(1, None)
        shell.unavailable = True
        check = self.discord_bot.GuardedTree.interaction_check
        with mock.patch.object(self.discord_bot, "safe_send_interaction_message", fake_send):
            self.assertFalse(await check(None, SimpleNamespace(guild=self._guild(1, None), guild_id=1,
                                                               client=SimpleNamespace(get_guild={1: shell}.get),
                                                               command=None)))
        self.assertEqual([(discord_members.GUILD_LOADING, True)], sent, "請對方稍等，不說成別人的伺服器")

    def test_events_from_a_server_still_loading_are_held_back(self):
        from discord.ext import commands as ext_commands
        shell = self._guild(900, None)
        shell.unavailable = True
        seen = []
        bot = self.discord_bot.bot
        with mock.patch.object(ext_commands.Bot, "dispatch", lambda self, name, *a, **k: seen.append(name)):
            bot.dispatch("message", SimpleNamespace(guild=shell))
        self.assertEqual([], seen, "分不出是誰的伺服器：資料到之前不往下傳")

    async def test_slash_commands_from_a_server_the_bot_is_not_in_are_refused(self):
        # 只裝了指令、bot 本人不在的伺服器：互動帶的伺服器沒有擁有者，照 bot 的快取認，快取裡沒有就擋
        sent = []

        async def fake_send(interaction, text, **kwargs):
            sent.append((text, kwargs.get("ephemeral")))
        client = SimpleNamespace(get_guild={1: self._guild(1, OWNER)}.get)
        check = self.discord_bot.GuardedTree.interaction_check
        with mock.patch.object(self.discord_bot, "safe_send_interaction_message", fake_send):
            self.assertFalse(await check(None, SimpleNamespace(guild=self._guild(900, None), guild_id=900, client=client,
                                                               command=None)))
            self.assertEqual([(discord_members.FOREIGN_GUILD, True)], sent, "只有本人看得到的那句")
            self.assertTrue(await check(None, SimpleNamespace(guild=self._guild(1, None), guild_id=1, client=client,
                                                              command=None)), "快取裡有、擁有者是群主")
            self.assertTrue(await check(None, SimpleNamespace(guild=None, guild_id=None, client=client, command=None)),
                            "私訊照各指令自己的規則")

    async def test_daily_maintenance_runs_on_the_owners_server(self):
        from llm.persona import daily_maintenance
        from sys_settings.time_settings import APP_TZ
        home, foreign = SimpleNamespace(id=1, owner_id=OWNER), SimpleNamespace(id=900, owner_id=7)
        self.assertIs(discord_members.main_guild(SimpleNamespace(guilds=[foreign, home])), home,
                      "別人的伺服器排第一個時，主伺服器還是群主的那個")
        self.assertIsNone(discord_members.main_guild(SimpleNamespace(guilds=[foreign])))
        ran = []

        async def fake_run_once(guild):
            ran.append(guild)
        with mock.patch.object(daily_maintenance, "run_once", fake_run_once), \
                mock.patch.object(daily_maintenance, "_ran_on", None):
            await daily_maintenance._tick(SimpleNamespace(guilds=[foreign, home]), datetime(2026, 11, 29, 4, 5, tzinfo=APP_TZ))
        self.assertEqual([home], ran, "04:00 的維護跑在群主的伺服器")


class SendDmTests(unittest.IsolatedAsyncioTestCase):
    async def test_view_is_passed_only_when_given(self):
        user = SimpleNamespace(id=1, name="u", send=mock.AsyncMock(return_value="message"))
        self.assertEqual(await dm_notifier.send_dm(user, content="hi"), "message")
        self.assertNotIn("view", user.send.await_args.kwargs)
        self.assertNotIn("file", user.send.await_args.kwargs)
        view = object()
        await dm_notifier.send_dm(user, content="hi", view=view)
        self.assertIs(user.send.await_args.kwargs["view"], view)
        user.send.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "closed")
        self.assertIsNone(await dm_notifier.send_dm(user, content="hi"))
        self.assertIsNone(await dm_notifier.send_dm(None, content="hi"))

    async def test_several_files_are_passed_only_when_given(self):
        user = SimpleNamespace(id=1, name="u", send=mock.AsyncMock(return_value="message"))
        await dm_notifier.send_dm(user, content="hi")
        self.assertNotIn("files", user.send.await_args.kwargs, "沒給檔就不帶 files")
        files = [object(), object()]
        self.assertEqual(await dm_notifier.send_dm(user, content="hi", files=files), "message")
        self.assertIs(user.send.await_args.kwargs["files"], files)
        self.assertNotIn("file", user.send.await_args.kwargs, "只給 files 時不帶 file：兩個一起帶 discord.py 會拒絕")

    def test_a_dm_gets_the_upload_limit_of_a_server_without_boosts(self):
        unboosted = SimpleNamespace(filesize_limit=discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES)
        self.assertEqual(upload_limit(unboosted), DM_UPLOAD_LIMIT, "跟頻道留一樣的餘裕")
        boosted = SimpleNamespace(filesize_limit=50 * 1024 * 1024)
        self.assertLess(DM_UPLOAD_LIMIT, upload_limit(boosted), "放得進加成過的頻道，不代表放得進私訊")


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.service = LLMService.__new__(LLMService)
        # 設定檔路徑給一個不存在的檔：拿到閘門才決定送哪顆（gate_model）時沒有換下來的紀錄，照原名送
        self.service.settings = SimpleNamespace(gated_embed_timeout=5, llm_runtime_model_path="/nonexistent/llm.json")
        self.service.base_url = "http://backend.test"
        self.service._client = SimpleNamespace(admin="admin")
        self.runtime = SimpleNamespace(embed_model="emb", model="chat", backend="lemonade", backends={})
        self.service._load_runtime_config_cached = lambda: self.runtime
        self.service.resolve_request_model = lambda override=None: "chat"
        self.service._ensure_model_loaded = mock.AsyncMock()
        self.service._build_chat_extra_body = lambda **kw: {"chat_template_kwargs": {"enable_thinking": False}}
        self.gate_calls = []

        @contextlib.asynccontextmanager
        async def gate(owner="llm", lease_seconds=None):
            self.gate_calls.append(owner)
            yield
        patcher = mock.patch.object(llm_service, "gpu_exclusive", gate)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def test_embedding_probe_holds_the_gate_and_does_not_retry(self):
        embed = SimpleNamespace(get_text_embedding=mock.Mock(return_value=[0.1]), close=mock.Mock())
        with mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=embed) as factory:
            result = await self.service.probe(embedding=True)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.model, "emb")
        self.assertTrue(factory.call_args.kwargs["holding_gpu_gate"], "拿著閘門：短逾時、不重試")
        self.assertEqual(self.gate_calls, ["probe"])
        embed.get_text_embedding.assert_called_once_with("ping")

    async def test_embedding_failure_is_reported_not_raised(self):
        embed = SimpleNamespace(get_text_embedding=mock.Mock(side_effect=RuntimeError("ErrorDeviceLost")), close=mock.Mock())
        with mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=embed):
            result = await self.service.probe(embedding=True)
        self.assertFalse(result.ok)
        self.assertIn("ErrorDeviceLost", result.detail)
        self.runtime = None
        self.assertFalse((await self.service.probe(embedding=True)).ok, "沒有 runtime 設定不知道要測哪顆")

    async def test_failure_reason_carries_what_the_backend_said(self):
        """`str(LlmAPIError)` 只有「HTTP 500」：群主要看得到後端講的那句話（ErrorDeviceLost）。"""
        from llm.client.http_client import LlmAPIError
        wrapped = ('{"error":{"code":500,"details":{"response":{"error":{"code":500,'
                   '"message":"decode() failed: vk::CommandBuffer::end: ErrorDeviceLost"}}},"message":"outer"}}')
        embed = SimpleNamespace(get_text_embedding=mock.Mock(side_effect=LlmAPIError("HTTP 500", status=500, detail=wrapped)),
                                close=mock.Mock())
        with mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=embed):
            result = await self.service.probe(embedding=True)
        self.assertFalse(result.ok)
        self.assertIn("HTTP 500", result.detail)
        self.assertIn("vk::CommandBuffer::end: ErrorDeviceLost", result.detail)

    async def test_chat_probe_sends_one_token_without_retries(self):
        created = []

        class FakeClient:
            def __init__(self, **kwargs):
                created.append(kwargs)
                self.admin = kwargs["admin"]
                self.chat_completion = mock.AsyncMock(return_value={"choices": [{"message": {"content": "p"}}]})
                self.close = mock.Mock()
                self.aclose = mock.AsyncMock()

        with mock.patch.object(llm_service, "LlmHttpClient", FakeClient), \
             mock.patch.object(llm_service, "admin_for", return_value=SimpleNamespace(close=mock.Mock())):
            result = await self.service.probe(embedding=False)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.model, "chat")
        self.assertEqual(created[0]["max_retries"], 0)
        self.assertIsNotNone(created[0]["admin"], "後端壞掉的 5xx 照樣重載一次")
        self.service._ensure_model_loaded.assert_awaited_once_with("chat")
        self.assertEqual(created[0]["timeout"], 5.0)

    async def test_probe_tries_again_after_the_backend_was_reloaded(self):
        from llm.client.http_client import LlmAPIError
        broken = LlmAPIError("HTTP 500", status=500, detail='{"error":{"message":"decode() failed: vk::Queue::submit: ErrorDeviceLost"}}')
        embed = SimpleNamespace(get_text_embedding=mock.Mock(side_effect=[broken, [0.1]]), close=mock.Mock())
        with mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=embed):
            result = await self.service.probe(embedding=True)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(embed.get_text_embedding.call_count, 2, "重載過的 5xx 再探一次")
        self.assertEqual(embed.close.call_count, 2, "每次探完都把連線池關掉")
        plain = SimpleNamespace(get_text_embedding=mock.Mock(side_effect=RuntimeError("boom")), close=mock.Mock())
        with mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=plain):
            self.assertFalse((await self.service.probe(embedding=True)).ok)
        self.assertEqual(plain.get_text_embedding.call_count, 1, "不是後端壞掉的訊號就不再探")

    async def test_wedged_backend_is_probed_again_inside_the_same_gate(self):
        """卡死（拆信封認出來、當連不上丟）也會叫重開：重開救回來就要再探到；兩次在同一段閘門裡，中間不讓別人插隊。"""
        from llm.client.http_client import LlmConnectionError
        embed = SimpleNamespace(get_text_embedding=mock.Mock(side_effect=[LlmConnectionError("upstream 卡死"), [0.1]]),
                                close=mock.Mock())
        with mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=embed):
            result = await self.service.probe(embedding=True)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(embed.get_text_embedding.call_count, 2)
        self.assertEqual(self.gate_calls, ["probe"], "再探不重新排閘門")

    async def test_chat_probe_closes_its_own_clients(self):
        created = []

        class FakeClient:
            def __init__(self, **kwargs):
                created.append(self)
                self.admin = kwargs["admin"]
                self.chat_completion = mock.AsyncMock(return_value={"choices": [{}]})
                self.close = mock.Mock()
                self.aclose = mock.AsyncMock()

        admin = SimpleNamespace(close=mock.Mock())
        with mock.patch.object(llm_service, "LlmHttpClient", FakeClient), \
             mock.patch.object(llm_service, "admin_for", return_value=admin) as factory:
            self.assertTrue((await self.service.probe(embedding=False)).ok)
        factory.assert_called_once_with("lemonade", "http://backend.test", heal_load_timeout=5.0)   # 自癒每一步照探測的短時限
        [client] = created
        self.service._ensure_model_loaded.assert_awaited_once_with("chat")      # 一般的探測先確認載入、壞了照樣自癒
        self.assertIs(client.chat_completion.await_args.kwargs["self_heal"], True)
        client.close.assert_called_once()
        client.aclose.assert_awaited_once()
        admin.close.assert_called_once()
        self.assertIsNot(client.admin, self.service._client.admin, "探測用自己的 admin，關掉才不會關到正式的")

    async def test_chat_probe_reports_empty_and_timeout(self):
        class FakeClient:
            def __init__(self, **kwargs):
                self.admin = None
                self.chat_completion = mock.AsyncMock(return_value={"choices": []})
                self.close = mock.Mock()
                self.aclose = mock.AsyncMock()

        with mock.patch.object(llm_service, "LlmHttpClient", FakeClient), mock.patch.object(llm_service, "admin_for", return_value=None):
            result = await self.service.probe(embedding=False)
        self.assertFalse(result.ok)
        self.assertIn("choices", result.detail)

        @contextlib.asynccontextmanager
        async def taken(owner="llm", lease_seconds=None):
            await asyncio.sleep(10)                       # 別的工作一直佔著顯示卡
            yield

        with mock.patch.object(llm_service, "gpu_exclusive", taken), mock.patch.object(llm_service, "_PROBE_GATE_GRACE", 0.0):
            result = await self.service.probe(embedding=False, timeout=0.01)
        self.assertFalse(result.ok)
        self.assertTrue(result.busy, "沒測到不等於壞了")
        self.assertIn("沒測到", result.detail)

    async def test_probe_as_is_sends_once_without_loading_or_healing(self):
        """讀字模型的重測：拿閘門、不先推載入、不自癒、不重試、只寫幾個字；壞了回報、閘門等不到算沒測到。"""
        created = []

        class FakeClient:
            def __init__(self, **kwargs):
                created.append(kwargs)
                self.admin = None
                self.chat_completion = mock.AsyncMock(return_value={"choices": [{}]})
                self.close = mock.Mock()
                self.aclose = mock.AsyncMock()
                created[-1]["client"] = self

        messages = [{"role": "user", "content": "讀這張", "images": ["aGk="]}]
        with mock.patch.object(llm_service, "LlmHttpClient", FakeClient), mock.patch.object(llm_service, "admin_for", return_value=None):
            result = await self.service.probe_as_is("ocr", messages=messages, timeout=7)
        self.assertTrue(result.ok, result.detail)
        self.service._ensure_model_loaded.assert_not_awaited()
        self.assertEqual(self.gate_calls, ["probe"])
        [made] = created
        self.assertEqual(made["max_retries"], 0)
        call = made["client"].chat_completion.await_args.kwargs
        self.assertIs(call["self_heal"], False)
        self.assertEqual(call["model"], "ocr")
        self.assertEqual(call["extra_body"]["max_tokens"], 8)
        self.assertIsInstance(call["messages"][0]["content"], list, "圖轉成 OpenAI 的格式送")
        made["client"].close.assert_called_once()

        class Broken(FakeClient):
            def __init__(self, **kwargs):
                super().__init__(**kwargs)
                from llm.client.http_client import LlmAPIError
                self.chat_completion = mock.AsyncMock(side_effect=LlmAPIError("HTTP 500", status=500))

        with mock.patch.object(llm_service, "LlmHttpClient", Broken), mock.patch.object(llm_service, "admin_for", return_value=None):
            result = await self.service.probe_as_is("ocr", messages=messages)
        self.assertFalse(result.ok)
        self.assertIn("HTTP 500", result.detail)

    def _reply_client(self, choice=None, error=None):
        made = []

        class FakeClient:
            def __init__(self, **kwargs):
                made.append(self)
                self.kwargs = kwargs
                self.admin = None
                self.chat_completion = mock.AsyncMock(return_value={"choices": [choice]}, side_effect=error)
                self.close = mock.Mock()
                self.aclose = mock.AsyncMock()
        return FakeClient, made

    async def test_probe_reply_sends_with_the_request_thinking_settings_and_no_healing(self):
        """插話的重測：照一般請求的思考開關與給的強度送（`probe` 關著思考，測不到強度這顆收不收）；拿閘門、先確認載入、
        不重試、不自癒（重開模型是模型後端那一項的事）。"""
        built = []
        self.service._build_chat_extra_body = lambda **kw: built.append(kw) or {}
        self.service._needs_swap = lambda model: False
        FakeClient, made = self._reply_client({"message": {"content": "好"}, "finish_reason": "stop"})
        messages = [{"role": "user", "content": "回一個字：好"}]
        with mock.patch.object(llm_service, "LlmHttpClient", FakeClient), mock.patch.object(llm_service, "admin_for", return_value=None):
            result = await self.service.probe_reply("amb", messages=messages, max_tokens=300, reasoning_effort="low", timeout=9)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(self.gate_calls, ["probe"])
        self.service._ensure_model_loaded.assert_awaited_once_with("amb")
        [client] = made
        self.assertEqual((0, 9.0), (client.kwargs["max_retries"], client.kwargs["timeout"]))
        call = client.chat_completion.await_args.kwargs
        self.assertEqual(("amb", False, 300), (call["model"], call["self_heal"], call["extra_body"]["max_tokens"]))
        [kw] = built
        self.assertEqual(("amb", None, "low"), (kw["model"], kw["think"], kw["reasoning_effort"]),
                         "思考開關照頂層（None）、強度照給的，再由 _build_chat_extra_body 照那顆收的換")

    async def test_probe_reply_tells_what_kind_of_failure_it_was(self):
        from llm.client.http_client import LlmAPIError, LlmTimeoutError
        self.service._needs_swap = lambda model: False
        cases = [
            ({"message": {"content": ""}, "finish_reason": "stop"}, None, "empty_content"),
            ({"message": {"content": None, "reasoning_content": "想…"}, "finish_reason": "length"}, None, "length"),
            (None, LlmTimeoutError("read timeout", waited_for_reply=True), "timeout"),
            (None, LlmAPIError("HTTP 500", status=500, detail="bad effort"), "http_error"),
        ]
        for choice, error, kind in cases:
            FakeClient, _ = self._reply_client(choice, error)
            with self.subTest(kind=kind), mock.patch.object(llm_service, "LlmHttpClient", FakeClient), \
                 mock.patch.object(llm_service, "admin_for", return_value=None):
                result = await self.service.probe_reply("amb", messages=[], max_tokens=10)
                self.assertFalse(result.ok, "沒寫出字不算答得出來")
                self.assertFalse(result.busy)
                self.assertEqual(kind, result.kind)

    async def test_probe_reply_does_not_swap_a_model_in(self):
        self.service._needs_swap = lambda model: True
        FakeClient, made = self._reply_client({"message": {"content": "好"}})
        with mock.patch.object(llm_service, "LlmHttpClient", FakeClient):
            result = await self.service.probe_reply("small", messages=[], max_tokens=10)
        self.assertEqual((False, True), (result.ok, result.busy), "換一次要先卸主模型：不測、算沒測到")
        self.assertEqual(([], []), (self.gate_calls, made))

    async def test_probe_reply_gives_up_waiting_for_a_busy_gate(self):
        self.service._needs_swap = lambda model: False

        @contextlib.asynccontextmanager
        async def taken(owner="llm", lease_seconds=None):
            await asyncio.sleep(10)
            yield

        with mock.patch.object(llm_service, "gpu_exclusive", taken), mock.patch.object(llm_service, "_PROBE_GATE_GRACE", 0.0):
            result = await self.service.probe_reply("amb", messages=[], max_tokens=10, timeout=0.01)
        self.assertEqual((False, True), (result.ok, result.busy), "等不到閘門是沒測到，不是壞了")
        self.service._ensure_model_loaded.assert_not_awaited()

    async def test_time_limit_only_covers_waiting_for_the_gate(self):
        """拿到閘門之後不再整段限時：時間到在重開做到一半時取消，會先放掉閘門、執行緒裡的重開卻還在跑。"""
        released = []

        @contextlib.asynccontextmanager
        async def gate(owner="llm", lease_seconds=None):
            try:
                yield
            finally:
                released.append(owner)

        slow = SimpleNamespace(get_text_embedding=mock.Mock(side_effect=lambda text: (time.sleep(0.05), [0.1])[1]),
                               close=mock.Mock())
        with mock.patch.object(llm_service, "gpu_exclusive", gate), mock.patch.object(llm_service, "_PROBE_GATE_GRACE", 0.0), \
             mock.patch.object(llm_service, "make_safe_llm_embedding", return_value=slow):
            result = await self.service.probe(embedding=True, timeout=0.01)
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(released, ["probe"])

    async def test_other_models_are_checked_through_the_admin(self):
        self.service._client = SimpleNamespace(admin=SimpleNamespace(check=mock.Mock()))
        self.assertTrue((await self.service.probe_backend("rr")).ok)
        self.service._client.admin.check.assert_called_once_with("rr")
        self.assertEqual(self.gate_calls, ["probe"])
        self.service._client = SimpleNamespace(admin=None)
        result = await self.service.probe_backend("rr")
        self.assertFalse(result.ok)
        self.assertIn("沒辦法單獨測", result.detail)


if __name__ == "__main__":
    unittest.main()
