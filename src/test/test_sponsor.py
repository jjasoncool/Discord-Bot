"""乾爹串的登記與判斷（`llm/storage/sponsor_store.py`）、串裡一則訊息怎麼處理（`llm/sponsor/thread_chat.py`）。

守的底線：
  - 是不是乾爹串：id 在記憶體的集合裡，或上層頻道是 config.json 綁的乾爹頻道；乾爹頻道沒綁（缺 key 或佔位符）時
    只看集合；頻道 id 不是數字當成不是
  - 啟動時從資料庫載回集合；讀不到記一筆警告、回 False、集合不動
  - 登記一串（`add`）、刪一串（`delete`）同時更新集合；資料庫的例外換成 SponsorStoreError，表在第一次用到時才建
  - 查一串、更新最後活動時間與模型；擁有者的串照最後活動時間新到舊、可分頁，另有總數（別人的不算）
  - 乾爹可選的模型都在 Claude 清單上、第一個是 Sonnet；閒置封存時間是 Discord 收的值
  - 讀串：只留擁有者的一般訊息與 bot 的回答（提示、別人的話、系統訊息不留——bot 改串名的那則也不算回答；回答最後的
    小字去掉）；最後一則回答之後擁有者講的那幾則是這一輪的問題
  - 一則訊息：bot 與別人的不理；開關關著回暫停中；沒在加成就鎖起來（貼一行小字，鎖不起來或鎖著還講得了話才回「加成後才能繼續」）；照這串的模型、帶 /askai 同一套工具
    叫模型（帳記在這位乾爹、這一串，思考 low、上限 16K，查詢字不進 log），人設用乾爹串規則；人物卡跟 /askai 一樣分：
    本人的進發問者資料（不放會變的時間，隔幾分鐘再問也一字不差；日期與時間在 user 段），他 @ 的人進 target_profile
    （沒卡的給提示、@ 琇紫不算），其他人的卡加名字對照；送出換字形、附小字
    （本人的額度門檻、網搜來源）；回完更新最後活動、封存多開的串
  - Claude 沒答改由本地接手（人設不帶只給本地的守則，最後說明一句）；被 Claude 擋下照拒絕；跑的時候進來的併到下一輪
  - 取消加成：串鎖起來、重新加成解開（成員更新只看這個伺服器的加成；封存沒鎖的不動；解開封存的串要先解封、再封存回去）；
    啟動時補做錯過的（鎖著的看 Discord 列的封存串、開著的看快取；查不到擁有者的那串不動，查到不在伺服器才鎖）；交給 Hermes 時位子都滿了串裡貼排隊中、開始就刪（比這一輪結束還晚送到的也刪）
  - 多開的串：最近的幾串留著，其餘還沒閒置到自動封存的封存；已封存、閒置夠久的不動；封存失敗記警告
  - 新串叫「新的對話」，擁有者講第一句後改成那句的前 20 字；乾爹串的訊息由 `hand_to_sponsor` 交給乾爹功能（沒載入就不理）
  - 面板（`commands/sponsor_commands.py`）：載入時清掉 Hermes 對話上次留下的 session；三顆按鈕；面板上按的回一則新的、過往對話裡按的改那一則；開串要開關開著、
    個人額度（照今天的上限，最後幾天放寬）與這期總額都還有，私人討論串、關邀請、閒置封存、第一則是責任聲明與模型選單、開完封存多開的，登記不進去就刪串；
    過往對話一頁 10 串、每串花費與連結、翻頁；刪除要確認、只有開串的人刪得掉、Discord 沒刪成就不刪登記；
    額度算還能聊幾則、問幾題（總額剩得比個人少照總額）與重置日，不給乾爹看共用的總額度；模型選單只有開串的人能改；綁乾爹頻道時發面板、置頂隱私說明（舊的刪掉）；
    頻道登記的 key 跟 sponsor_store 同一個
  - 交辦研究（`llm/sponsor/research.py`）：開關、Claude 停用時不收單；只在自己的串；今天的個人上限扣掉這期已用與自己
    排著、跑著的研究的預算，這期總額扣掉全部已用、所有研究的預留與夜間正在跑那批還沒花完的預算（照夜間工作區讀），不夠最低就不收；預算＝min(單件上限, 剩的)、模型照這一串；報價寫一般花費、上限、前面幾件；確認
    只有下單的人、只一次、過期取消；取消只能還沒開始的；跑完照結果寫表、清掉題目、報告貼回那一串（做完的照原樣加標題，
    沒做完的說原因與已花多少，附本人門檻與來源；結算沒寫完改讀用量帳；Hermes 遇錯自己收尾的回答不算報告，照轉送端點
    記的原因講）；重啟時跑到一半的標中斷、收 Hermes、告知已花多少，
    排著的照排；工作者交辦研究先跑；`/research` 的報價貼在串裡、按鈕換成結果
  - 入口接線（訊息、編輯、刪除、表情、關鍵字監控一開頭就問）由 test_shared_conventions 的守衛看
  - 測試模式：沒注入資料庫的登記表直接丟錯（啟動時的載入也一樣，記警告、不碰正式的表）

執行：
    cd src && python -m unittest test.test_sponsor -v
"""
import contextlib
import os
import sys
import unittest
from datetime import datetime
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import psycopg2  # noqa: E402

import asyncio  # noqa: E402
from datetime import timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import discord  # noqa: E402

from commands import sponsor_commands as sc  # noqa: E402
from llm.sponsor import research as rs  # noqa: E402
from services.hermes_jobs import HermesJob, JobResult  # noqa: E402
from llm.sponsor import thread_chat as tc  # noqa: E402
from llm.storage import sponsor_store as ss  # noqa: E402
from services.claude_usage import BudgetToday, Notice  # noqa: E402
from services.llm_service import GenerateReplyResult  # noqa: E402
from sys_settings.llm_settings import is_claude_model  # noqa: E402
from sys_settings.sponsor_settings import SPONSOR_MODELS, SponsorSettings  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402

NOW = datetime(2026, 11, 26, 16, 0, tzinfo=APP_TZ)


class FakeDb:
    def __init__(self):
        self.rows: dict[int, tuple] = {}
        self.statements: list[str] = []
        self.fail = False

    @contextlib.contextmanager
    def pgvector_cursor(self, *, commit: bool = False):
        if self.fail:
            raise psycopg2.OperationalError("could not connect\nmore")
        yield _Cursor(self)


class _Cursor:
    def __init__(self, db):
        self.db = db
        self.out = []
        self.one = None

    def execute(self, sql, params=()):
        self.db.statements.append(sql)
        if sql == ss._DDL or sql == "CREATE SCHEMA IF NOT EXISTS cloud_llm":
            return
        if sql == ss._SQL_ADD:
            self.db.rows.setdefault(params[0], params)
        elif sql == ss._SQL_DELETE:
            self.db.rows.pop(params[0], None)
        elif sql == ss._SQL_ALL_IDS:
            self.out = [(tid,) for tid in self.db.rows]
        elif sql == ss._SQL_GET:
            self.one = self.db.rows.get(params[0])
        elif sql == ss._SQL_TOUCH:
            at, tid = params
            if tid in self.db.rows:
                self.db.rows[tid] = (*self.db.rows[tid][:5], at)
        elif sql == ss._SQL_SET_MODEL:
            model, tid = params
            if tid in self.db.rows:
                row = self.db.rows[tid]
                self.db.rows[tid] = (*row[:3], model, *row[4:])
        elif sql == ss._SQL_OWNER:
            owner, limit, offset = params
            mine = sorted((r for r in self.db.rows.values() if r[2] == owner), key=lambda r: (r[5], r[0]), reverse=True)
            self.out = mine[offset:offset + limit]
        elif sql == ss._SQL_OWNER_COUNT:
            self.one = (sum(1 for r in self.db.rows.values() if r[2] == params[0]),)
        else:
            raise AssertionError(f"假表不認得這條語句：{sql[:60]}")

    def fetchall(self):
        return list(self.out)

    def fetchone(self):
        return self.one


class SponsorThreadTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.config = {}
        self.enterContext(mock.patch.object(ss.ChannelConfig, "load_config", lambda *args, **kwargs: dict(self.config)))
        self.db = FakeDb()
        self.store = ss.SponsorStore(db=self.db)

    def thread(self, tid=501, owner=7):
        return ss.SponsorThread(thread_id=tid, guild_id=1, owner_id=owner, model="claude-sonnet-5-5",
                                created_at=NOW, last_active_at=NOW)

    def test_a_thread_is_known_by_id_or_by_its_parent_channel(self):
        self.assertFalse(ss.is_sponsor_thread(501))
        ss.remember_thread(501)
        self.assertTrue(ss.is_sponsor_thread(501))
        self.assertTrue(ss.is_sponsor_thread("501"))
        self.assertFalse(ss.is_sponsor_thread(502, parent_id=900), "乾爹頻道沒綁就只看集合")
        self.config[ss.SPONSOR_CHANNEL_KEY] = ss.ChannelConfig.DEFAULT_ID
        self.assertFalse(ss.is_sponsor_thread(502, parent_id=ss.ChannelConfig.DEFAULT_ID), "佔位符不算綁了")
        self.config[ss.SPONSOR_CHANNEL_KEY] = 900
        self.assertTrue(ss.is_sponsor_thread(502, parent_id=900), "開在乾爹頻道底下的串（還沒登記也算）")
        self.assertFalse(ss.is_sponsor_thread(503, parent_id=901))
        self.assertFalse(ss.is_sponsor_thread(None))
        self.assertFalse(ss.is_sponsor_thread("not-a-number", parent_id=900))
        ss.forget_thread(501)
        self.assertFalse(ss.is_sponsor_thread(501))

    def test_add_and_delete_keep_the_set_in_step_with_the_table(self):
        self.store.add(self.thread(501))
        self.assertTrue(ss.is_sponsor_thread(501))
        self.assertEqual(self.store.all_ids(), {501})
        self.store.delete(501)
        self.assertFalse(ss.is_sponsor_thread(501))
        self.assertEqual(self.store.all_ids(), set())
        self.assertEqual(self.db.statements.count(ss._DDL), 1, "表只在第一次用到時建一次")

    def test_loading_at_startup_fills_the_set_and_a_failure_leaves_it_alone(self):
        self.db.rows = {601: (), 602: ()}
        with self.assertLogs(ss.logger, "INFO"):
            self.assertTrue(ss.load_thread_ids(self.store))
        self.assertTrue(ss.is_sponsor_thread(601) and ss.is_sponsor_thread(602))
        broken = FakeDb()
        broken.fail = True
        with self.assertLogs(ss.logger, "WARNING"):
            self.assertFalse(ss.load_thread_ids(ss.SponsorStore(db=broken)))
        self.assertTrue(ss.is_sponsor_thread(601), "讀不到時集合不動")

    def test_one_thread_its_activity_and_its_model(self):
        self.assertIsNone(self.store.get(501))
        self.store.add(self.thread(501))
        later = NOW.replace(hour=18)
        self.store.touch(501, later)
        self.store.set_model(501, "claude-opus-5-5")
        got = self.store.get(501)
        self.assertEqual((501, 7, "claude-opus-5-5", NOW, later),
                         (got.thread_id, got.owner_id, got.model, got.created_at, got.last_active_at))

    def test_an_owners_threads_newest_activity_first_with_paging(self):
        for tid, hour in ((501, 10), (502, 12), (503, 11)):
            self.store.add(self.thread(tid))
            self.store.touch(tid, NOW.replace(hour=hour))
        self.store.add(self.thread(601, owner=8))
        self.assertEqual([502, 503, 501], [t.thread_id for t in self.store.owner_threads(7, limit=10)])
        self.assertEqual([503], [t.thread_id for t in self.store.owner_threads(7, limit=1, offset=1)])
        self.assertEqual((3, 1, 0), (self.store.owner_count(7), self.store.owner_count(8), self.store.owner_count(9)))

    def test_the_models_and_settings_sponsors_get(self):
        self.assertEqual("claude-sonnet-5-5", next(iter(SPONSOR_MODELS)), "第一個是預設")
        for model in SPONSOR_MODELS:
            self.assertTrue(is_claude_model(model), f"{model} 不在 Claude 清單上，會被送到本地後端")
        settings = SponsorSettings()
        self.assertIn(settings.idle_archive_minutes, (60, 1440, 4320, 10080), "Discord 只收這幾個值")
        self.assertGreaterEqual(settings.max_tokens, 16000, "Claude 的上限連思考一起算")

    def test_without_a_fake_db_the_real_table_is_never_touched(self):
        with self.assertRaises(RuntimeError):
            ss.SponsorStore().all_ids()

    def test_database_errors_become_store_errors(self):
        self.db.fail = True
        with self.assertRaises(ss.SponsorStoreError) as ctx:
            self.store.add(self.thread())
        self.assertEqual(str(ctx.exception), "OperationalError: could not connect")
        self.assertFalse(ss.is_sponsor_thread(501), "沒寫進表就不記進集合")


OWNER, BOT, OTHER, THREAD = 1111, 5555, 2222, 501


def _person(uid, name, bot=False):
    return SimpleNamespace(id=uid, display_name=name, name=name, bot=bot)


def _msg(author, content, minute, *, components=(), embeds=(), kind=discord.MessageType.default, attachments=()):
    return SimpleNamespace(author=author, content=content, created_at=NOW + timedelta(minutes=minute), type=kind,
                           components=list(components), embeds=list(embeds), attachments=list(attachments), guild=None)


OWNER_M, BOT_M, OTHER_M = _person(OWNER, "甲"), _person(BOT, "琇紫", bot=True), _person(OTHER, "乙")


class SplitHistoryTests(unittest.TestCase):
    def test_only_the_owner_and_the_bots_answers_and_the_unanswered_tail(self):
        history = [
            _msg(BOT_M, "責任聲明", 0, components=["模型選單"]),
            _msg(OWNER_M, "第一句", 1),
            _msg(BOT_M, "回答一\n-# 你這期的乾爹額度已用到 80%", 2),
            _msg(OTHER_M, "路人亂入", 3),
            _msg(BOT_M, "-# 加成後才能繼續的那種提示", 4),
            _msg(OWNER_M, "", 5, kind=discord.MessageType.thread_created),
            _msg(OWNER_M, "第二句", 6),
            _msg(OWNER_M, "第三句", 7),
        ]
        lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
        self.assertEqual(2, len(lines))
        self.assertTrue(lines[0].endswith("甲#1111: 第一句"))
        self.assertTrue(lines[1].endswith("琇紫#5555: 回答一"), "回答最後的小字去掉")
        self.assertEqual(["第二句", "第三句"], [m.content for m in pending], "最後一則回答之後擁有者講的")

    def test_a_rename_by_the_bot_is_not_an_answer(self):
        """bot 改串名時 Discord 貼一則系統訊息（內容是新串名、作者是 bot）：不是琇紫講的話，也不算回答過後來的問題。"""
        history = [
            _msg(OWNER_M, "4.0有什麼新角色", 0),
            _msg(BOT_M, "有這幾位", 1),
            _msg(OWNER_M, "那配隊呢", 2),
            _msg(BOT_M, "4.0有什麼新角色", 3, kind=discord.MessageType.channel_name_change),
        ]
        lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
        self.assertEqual(2, len(lines))
        self.assertTrue(lines[1].endswith("琇紫#5555: 有這幾位"))
        self.assertEqual(["那配隊呢"], [m.content for m in pending])

    def test_everything_answered_means_nothing_pending(self):
        lines, pending = tc.split_history([_msg(OWNER_M, "嗨", 0), _msg(BOT_M, "嗨嗨", 1)], owner_id=OWNER, bot_id=BOT)
        self.assertEqual(([2], []), ([len(lines)], pending))


class _Channel:
    def __init__(self, history):
        self.id = THREAD
        self.name = "乾爹串"
        self.history_msgs = history
        self.sent = []
        self.deleted = []
        self.locked = self.archived = False
        self.edits = []
        self.fail_edit = False
        self.guild = SimpleNamespace(id=9, name="觀星台", me=BOT_M)

    def history(self, *, limit):
        async def gen():
            for message in list(reversed(self.history_msgs))[:limit]:
                yield message
        return gen()

    async def send(self, content=None, **kwargs):
        self.sent.append(content)
        channel = self

        class Sent:
            async def delete(self):
                channel.deleted.append(content)
        return Sent()

    async def edit(self, **kwargs):
        if self.fail_edit:
            raise discord.HTTPException(SimpleNamespace(status=403, reason="x"), "Missing Permissions")
        self.edits.append(kwargs)
        self.locked = kwargs.get("locked", self.locked)
        self.archived = kwargs.get("archived", self.archived)
        return self

    def typing(self):
        @contextlib.asynccontextmanager
        async def typing():
            yield
        return typing()


class _Engine:
    def __init__(self, test):
        self.test = test
        self.results = []
        self.calls = []
        self.tools_asked = []
        self.web_calls = []
        self.llm_service = SimpleNamespace(resolve_request_model=lambda: "本地模型", resolve_request_think=lambda: True)
        self.block = None
        self.queue = None        # "start"＝排隊後開始；"no_start"＝排隊後沒開成；"late"＝排隊中在背景送、沒開成
        self.late = None

    async def askai_tools(self, **kwargs):
        self.tools_asked.append(kwargs)
        return SimpleNamespace(web=SimpleNamespace(calls=self.web_calls))

    async def tool_reply(self, tools, **kwargs):
        self.calls.append(kwargs)
        if self.queue == "late" and kwargs.get("on_queued") is not None:
            self.late = asyncio.ensure_future(kwargs["on_queued"]())
            await asyncio.sleep(0)       # 已經在送（卡在 Discord 那邊）
        elif self.queue and kwargs.get("on_queued") is not None:
            await kwargs["on_queued"]()
            if self.queue == "start":
                await kwargs["on_started"]()
        if self.block is not None:
            await self.block.wait()
        if self.test.during_call:
            self.test.during_call(kwargs)
        return self.results.pop(0) if self.results else GenerateReplyResult(reply="好喔", prompt_record_log="", messages_sent=[])


class ThreadChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = ss.SponsorStore(db=FakeDb())
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.store.add(ss.SponsorThread(THREAD, 9, OWNER, "claude-opus-5-5", NOW, NOW))
        self.switch = SimpleNamespace(sponsor_chat_mode="on")
        self.sponsor = True
        self.sent_text = []
        self.systems = []
        self.archived = []
        self.during_call = None
        self.rag_calls = []
        self.name_map_ids = []
        self.name_map = []
        self.engine = _Engine(self)
        for name, value in (
            ("switches", SimpleNamespace(current=lambda: self.switch)),
            ("is_sponsor", lambda member: self.sponsor),
            ("persona_system", lambda **kw: self.systems.append(kw) or f"SYSTEM:{kw['model']}"),
            ("retrieve_rag_context_sync", lambda *a, **k: self.rag_calls.append(k) or (
                [{"person_id": str(OTHER), "content": "乙的人物卡"}, {"person_id": str(OWNER), "content": "甲的人物卡"}], {})),
            ("name_map_lines", lambda guild_id, ids, names: self.name_map_ids.append(list(ids)) or list(self.name_map)),
            ("member_names_from_guild", lambda guild: {}),
            ("model_text", lambda text, *, feature: text.replace("这", "這")),
            ("send_model_text", self._send),
            ("archive_extra_threads", self._archive),
        ):
            self.enterContext(mock.patch.object(tc, name, value))
        self.chat = tc.ThreadChat(self.engine, client=None, store=self.store, now=lambda: NOW + timedelta(hours=1))

    async def _send(self, send, text, **kwargs):
        self.sent_text.append(text)

    async def _archive(self, client, store, owner_id, settings, *, now):
        self.archived.append(owner_id)
        return []

    def channel(self, *extra):
        return _Channel([_msg(OWNER_M, "上次的問題", 0), _msg(BOT_M, "上次的回答", 1), *extra])

    async def say(self, text="今天抽哪個池好", author=OWNER_M, channel=None):
        channel = channel or self.channel(_msg(author, text, 5))
        message = SimpleNamespace(author=author, channel=channel, content=text)
        await self.chat.handle(message)
        return channel

    async def test_a_message_from_the_owner_is_answered_with_claude_billed_to_this_thread(self):
        channel = await self.say("这期抽哪個池好")
        asked = self.engine.tools_asked[0]
        self.assertEqual(("claude-opus-5-5", str(THREAD)), (asked["model"], asked["ref"]), "照這串的模型、網搜備援記在這串")
        call = self.engine.calls[0]
        claude = call["claude"]
        self.assertEqual(("sponsor", "sponsor_chat", str(OWNER), str(THREAD)),
                         (claude.charge.workspace, claude.charge.feature, claude.charge.user_id, claude.charge.ref))
        self.assertEqual(("medium", 16000, 16000), (claude.effort, claude.max_tokens, call["max_tokens"]))
        self.assertFalse(call["log_queries"], "串的內容不進 log")
        self.assertEqual(("claude-opus-5-5", "SYSTEM:claude-opus-5-5"), (call["model"], call["system"]))
        self.assertEqual(tc.SPONSOR_RULES_PATH, self.systems[0]["rules"])
        self.assertEqual("这期抽哪個池好", call["prompt"])
        self.assertEqual(2, len(call["chat_context"]), "之前的一問一答當聊天紀錄")
        self.assertIn("persona_summary: 甲的人物卡", call["asker_profile"], "發問者資料只放本人的卡")
        self.assertNotIn("乙的人物卡", call["asker_profile"])
        self.assertEqual(["乙的人物卡"], call["persona_context"], "問到的其他人的卡放其他人的卡")
        self.assertIsNone(call["target_profiles"], "沒 @ 人")
        self.assertEqual(["好喔"], self.sent_text)
        self.assertEqual([OWNER], self.archived, "回完看要不要封存多開的串")
        self.engine.results = [GenerateReplyResult(reply="这樣", prompt_record_log="", messages_sent=[])]
        await self.say("再問一次")
        self.assertEqual("這樣", self.sent_text[-1], "送出前換字形")
        self.assertEqual(NOW + timedelta(hours=1), self.store.get(THREAD).last_active_at)
        self.assertEqual([], channel.sent)

    async def test_people_the_owner_mentions_come_with_their_cards(self):
        """跟 /askai 一樣：他 @ 的人的卡放 target_profile，沒卡的給一句提示；其他人的卡後面接名字對照；@ 琇紫不算。"""
        self.name_map = ["【名字對照】", "- 乙#2222 也叫：小乙"]
        text = f"<@{OTHER}> 跟 <@4444> 是怎樣的人 <@{BOT}>"
        channel = self.channel(_msg(OWNER_M, text, 5))
        channel.guild.get_member = lambda uid: {OTHER: OTHER_M}.get(uid)
        await self.say(text, channel=channel)
        call = self.engine.calls[0]
        self.assertEqual([str(OTHER), "4444"], self.rag_calls[0]["mentioned_user_ids"], "檢索要知道他 @ 了誰")
        self.assertEqual("乙的人物卡", call["target_profiles"][0])
        self.assertEqual(2, len(call["target_profiles"]))
        self.assertIn("尚無此人的 persona 紀錄", call["target_profiles"][1])
        self.assertEqual(["【名字對照】", "- 乙#2222 也叫：小乙"], call["persona_context"])
        self.assertEqual([OWNER, str(OTHER), "4444", str(OTHER), str(OWNER)], self.name_map_ids[0],
                         "名字對照：本人、他 @ 的人、有卡的人")

    async def test_the_owner_block_stays_the_same_minute_to_minute(self):
        """提示詞快取對的是 system 的前段：隔幾分鐘再講，發問者資料一字不差，現在幾點放在 user 段。"""
        times = iter([NOW + timedelta(minutes=40), NOW + timedelta(minutes=47)])
        self.chat.now = lambda: next(times)
        before, after = self.channel(_msg(OWNER_M, "第一句", 5)), self.channel(_msg(OWNER_M, "第二句", 5))
        before.name, after.name = "新的對話", "第一句"   # 第一則回答後串名改成問題
        await self.say("第一句", channel=before)
        await self.say("第二句", channel=after)
        first, second = self.engine.calls
        self.assertEqual(first["asker_profile"], second["asker_profile"])
        self.assertEqual(("2026-11-26（星期四），現在 16:40", "2026-11-26（星期四），現在 16:47"),
                         (first["today"], second["today"]))

    async def test_others_bots_and_unknown_threads_are_ignored(self):
        waiting = self.channel(_msg(OWNER_M, "還沒回的", 4), _msg(OTHER_M, "我也要", 5))
        await self.say("我也要", author=OTHER_M, channel=waiting)
        await self.say("自己講話", author=BOT_M, channel=waiting)
        stranger = self.channel(_msg(OWNER_M, "嗨", 5))
        stranger.id = 999
        await self.say("嗨", channel=stranger)
        self.assertEqual([], self.engine.calls)

    async def test_paused_gets_one_line_and_no_model(self):
        self.switch.sponsor_chat_mode = "off"
        channel = await self.say()
        self.assertEqual([tc.PAUSED], channel.sent)
        self.assertEqual([], self.engine.calls)

    async def test_an_owner_who_stopped_boosting_gets_the_thread_locked_once(self):
        """沒在加成了：鎖起來（還看得到、不能講話）並貼一行小字，不叫模型；已經鎖著他還講得了話（有管理討論串的權限）
        就回一句，不重鎖、不重貼。"""
        self.sponsor = False
        channel = self.channel(_msg(OWNER_M, "還能聊嗎", 5))
        await self.say("還能聊嗎", channel=channel)
        self.assertEqual(([{"locked": True}], [tc.LOCKED]), (channel.edits, channel.sent), "先鎖再貼")
        await self.say("還能聊嗎", channel=channel)
        self.assertEqual(1, len(channel.edits), "已經鎖著：不重鎖")
        self.assertEqual([tc.LOCKED, tc.NOT_BOOSTING], channel.sent, "不重貼那行，但回一句：不然他講什麼都沒有回應")
        self.assertEqual([], self.engine.calls)
        self.assertTrue(tc.LOCKED.startswith("-# "), "整則小字：讀串時不帶給模型")
        stuck = self.channel(_msg(OWNER_M, "嗨", 5))
        stuck.fail_edit = True
        with self.assertLogs(tc.logger, "WARNING"):
            await self.say("嗨", channel=stuck)
        self.assertEqual([tc.NOT_BOOSTING], stuck.sent, "鎖不起來（權限不夠）就照舊回一句")

    async def test_when_claude_cannot_answer_the_local_model_takes_over_without_the_local_only_layer(self):
        self.engine.results = [GenerateReplyResult(reply="", prompt_record_log="", messages_sent=[], error_kind="claude_quota",
                                                   error_detail="user")]
        await self.say()
        self.assertEqual(["claude-opus-5-5", "本地模型"], [c["model"] for c in self.engine.calls])
        self.assertIsNone(self.engine.calls[1]["claude"])
        self.assertEqual([False, False], [s["local_layer"] for s in self.systems], "本地接手也不帶那段尺度")
        self.assertEqual(["好喔\n-# 你這期的乾爹額度用完了，這次由本地的琇紫接手。"], self.sent_text)

    async def test_a_refusal_stands(self):
        self.engine.results = [GenerateReplyResult(reply="⚠️ 這題被擋下了", prompt_record_log="", messages_sent=[],
                                                   error_kind="claude_refusal")]
        await self.say()
        self.assertEqual(1, len(self.engine.calls))
        self.assertEqual(["⚠️ 這題被擋下了"], self.sent_text)

    async def test_the_owners_own_notices_and_the_sources_are_added(self):
        self.during_call = lambda kwargs: kwargs["claude"] and kwargs["claude"].notices.extend(
            [Notice(f"user:{OWNER}", 0.8, 8.0, 10.0), Notice("pool", 0.8, 80.0, 100.0)])
        self.engine.web_calls = [{"fallback_source": "claude", "fallback_urls": ["https://a.example"]}]
        await self.say()
        self.assertEqual(["好喔\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。\n-# 來源：<https://a.example>"], self.sent_text)

    async def test_sources_a_hermes_job_recorded_are_added(self):
        """交給 Hermes 時網搜來源記在 claude（轉送端點記的），不在 bot 自己網搜工具的呼叫紀錄裡。"""
        self.during_call = lambda kwargs: kwargs["claude"].sources.append("https://h.example")
        await self.say()
        self.assertEqual(["好喔\n-# 來源：<https://h.example>"], self.sent_text)

    async def test_a_queued_line_shows_while_the_chat_slots_are_full(self):
        """交給 Hermes 的對話位子都滿了：串裡貼一行小字排隊中，開始就刪；沒開成（開始不會來）這一輪結束也刪。"""
        for queue in ("start", "no_start"):
            with self.subTest(queue=queue):
                self.engine.queue = queue
                self.sent_text.clear()
                channel = await self.say()
                self.assertEqual(([tc.QUEUED], [tc.QUEUED]), (channel.sent, channel.deleted))
                self.assertEqual(["好喔"], self.sent_text, "回答照送一次")
        lines, _pending = tc.split_history([_msg(OWNER_M, "問", 0), _msg(BOT_M, tc.QUEUED, 1), _msg(BOT_M, "答", 2)],
                                           owner_id=OWNER, bot_id=BOT)
        self.assertEqual(2, len(lines), "排隊中那行不帶給模型")

    async def test_a_queued_line_that_lands_after_the_round_ended_is_removed(self):
        """排隊中是在背景送的：沒開成、這一輪先結束了，晚到的那則一送到就刪，不留在串裡。"""
        self.engine.queue = "late"
        channel = self.channel(_msg(OWNER_M, "今天抽哪個池好", 5))
        gate = asyncio.Event()
        send = channel.send

        async def slow_send(content=None, **kwargs):
            if content == tc.QUEUED:
                await gate.wait()      # Discord 限流：這一輪結束了才送到
            return await send(content, **kwargs)

        channel.send = slow_send
        await self.say(channel=channel)
        self.assertEqual(["好喔"], self.sent_text)
        gate.set()
        await self.engine.late
        self.assertEqual(([tc.QUEUED], [tc.QUEUED]), (channel.sent, channel.deleted))

    async def test_messages_during_a_reply_are_answered_in_the_next_round(self):
        self.engine.block = asyncio.Event()
        channel = self.channel(_msg(OWNER_M, "第一句", 5))
        first = asyncio.create_task(self.say("第一句", channel=channel))
        await asyncio.sleep(0.05)
        await self.say("第二句", channel=channel)      # 正在跑：不另外跑
        self.assertEqual(1, len(self.engine.calls))
        self.engine.block.set()
        await first
        self.assertEqual(2, len(self.engine.calls), "跑完再看一次，有新的就再跑一輪")


class _LockThread:
    def __init__(self, tid, *, archived=False, locked=False):
        self.id, self.archived, self.locked = tid, archived, locked
        self.edits, self.sent = [], []

    async def edit(self, **kwargs):
        self.edits.append(kwargs)
        self.archived = kwargs.get("archived", self.archived)
        self.locked = kwargs.get("locked", self.locked)
        return self

    async def send(self, content=None, **kwargs):
        self.sent.append(content)


class ThreadLockTests(unittest.IsolatedAsyncioTestCase):
    """取消加成：串鎖起來（還看得到、不能講話），重新加成就解開；只看這個伺服器的加成；啟動時補做錯過的。"""

    async def asyncSetUp(self):
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.store = ss.SponsorStore(db=FakeDb())
        self.sponsors = set()
        self.enterContext(mock.patch.object(tc, "is_sponsor", lambda member: getattr(member, "id", None) in self.sponsors))
        self.threads = {}
        self.enterContext(mock.patch.object(tc, "fetch_thread", self._fetch))

    async def _fetch(self, client, tid, **kwargs):
        return self.threads.get(tid)

    def add(self, tid, owner=OWNER, guild=9, **state):
        self.store.add(ss.SponsorThread(tid, guild, owner, "claude-opus-5-5", NOW, NOW))
        self.threads[tid] = _LockThread(tid, **state)
        return self.threads[tid]

    async def test_locking_and_unlocking_one_thread(self):
        open_ = _LockThread(1)
        self.assertTrue(await tc.set_thread_lock(open_, True))
        self.assertEqual(([{"locked": True}], [tc.LOCKED]), (open_.edits, open_.sent))
        self.assertFalse(await tc.set_thread_lock(open_, True), "已經鎖著")
        self.assertTrue(await tc.set_thread_lock(open_, False))
        self.assertEqual({"locked": False}, open_.edits[-1])
        archived = _LockThread(2, archived=True)
        self.assertFalse(await tc.set_thread_lock(archived, True), "封存的改不了：擁有者講話解封時再鎖")
        locked_archived = _LockThread(3, archived=True, locked=True)
        self.assertTrue(await tc.set_thread_lock(locked_archived, False))
        self.assertEqual([{"archived": False, "locked": False}, {"archived": True}], locked_archived.edits,
                         "先解封才改得動，改完照原樣封存回去")
        self.assertEqual([], locked_archived.sent)

    async def test_an_owner_who_stops_or_starts_boosting_gets_this_guilds_threads_changed(self):
        mine, other_guild, someone_else = self.add(601), self.add(602, guild=8), self.add(603, owner=OTHER)
        member = SimpleNamespace(id=OWNER, guild=SimpleNamespace(id=9))
        self.assertEqual(1, await tc.sync_owner_locks(None, self.store, member))
        self.assertEqual((True, False, False), (mine.locked, other_guild.locked, someone_else.locked),
                         "只改這個伺服器、這個人的串")
        self.sponsors.add(OWNER)
        self.assertEqual(1, await tc.sync_owner_locks(None, self.store, member))
        self.assertFalse(mine.locked)

    async def test_after_a_restart_missed_changes_are_made_up(self):
        self.sponsors.add(OWNER)
        relocked = self.add(701, archived=True, locked=True)                     # 他又加成了：解開
        to_lock = self.add(702, owner=OTHER)                                      # 乙沒在加成、串開著：鎖
        left_alone = self.add(703, owner=OTHER, archived=True)                    # 封存沒鎖：講話時才鎖
        stranger = _LockThread(704, locked=True)                                  # 沒登記的串不動
        archived = [relocked, left_alone]

        async def archived_threads(*, private, limit):
            self.assertTrue(private)
            for thread in archived:
                yield thread

        members = {OWNER: SimpleNamespace(id=OWNER), OTHER: SimpleNamespace(id=OTHER)}
        guild = SimpleNamespace(get_member=lambda uid: members.get(uid))
        channel = SimpleNamespace(threads=[to_lock, stranger], archived_threads=archived_threads, guild=guild)
        self.assertEqual(2, await tc.reconcile_locks(self.store, channel))
        self.assertEqual((False, True, False, True), (relocked.locked, to_lock.locked, left_alone.locked, stranger.locked))
        self.assertEqual([], left_alone.edits + stranger.edits)

    async def test_an_owner_who_cannot_be_looked_up_keeps_the_thread_as_it_is(self):
        """啟動時成員不在快取、向 API 查又出錯：分不出他還在不在加成，那串先不動（鎖了他就講不了話、等不到下一次）；
        查到他已經不在伺服器才鎖。"""
        self.sponsors.add(OWNER)
        unknown, gone = self.add(801), self.add(802, owner=OTHER)

        async def fetch_member(uid):
            if uid == OWNER:
                raise discord.HTTPException(SimpleNamespace(status=503, reason="x"), "Service Unavailable")
            raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Member")

        async def no_archived(*, private, limit):
            return
            yield

        guild = SimpleNamespace(get_member=lambda uid: None, fetch_member=fetch_member)
        channel = SimpleNamespace(threads=[unknown, gone], archived_threads=no_archived, guild=guild)
        with self.assertLogs(tc.logger, "WARNING"):
            self.assertEqual(1, await tc.reconcile_locks(self.store, channel))
        self.assertEqual((False, True), (unknown.locked, gone.locked))
        self.assertEqual([], unknown.edits)


class ArchiveExtraThreadsTests(unittest.IsolatedAsyncioTestCase):
    async def test_the_newest_stay_open_and_the_rest_are_archived(self):
        store = ss.SponsorStore(db=FakeDb())
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        hours = {501: 1, 502: 2, 503: 3, 504: 5, 505: 30}
        for tid, h in hours.items():
            store.add(ss.SponsorThread(tid, 9, OWNER, "claude-sonnet-5-5", NOW, NOW))
            store.touch(tid, NOW - timedelta(hours=h))
        edited = []
        threads = {tid: SimpleNamespace(archived=(tid == 504), edit=None) for tid in hours}

        def make_edit(tid):
            async def edit(**kwargs):
                if tid == 503 and kwargs.get("archived") and self.fail:
                    raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
                edited.append((tid, kwargs))
            return edit

        for tid, thread in threads.items():
            thread.edit = make_edit(tid)

        async def fetch(client, tid, **kwargs):
            return threads.get(tid)

        self.enterContext(mock.patch.object(tc, "fetch_thread", fetch))
        self.fail = False
        archived = await tc.archive_extra_threads(None, store, OWNER, tc.SponsorSettings(), now=NOW)
        self.assertEqual([503], archived, "留最近 2 串；504 已封存、505 閒置超過一天 Discord 自己封存了")
        self.assertEqual([(503, {"archived": True})], edited)
        self.fail = True
        with self.assertLogs(tc.logger, "WARNING"):
            self.assertEqual([], await tc.archive_extra_threads(None, store, OWNER, tc.SponsorSettings(), now=NOW))


class ThreadRenameAndHandOffTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = ThreadChatTests.asyncSetUp
    _send, _archive, channel, say = ThreadChatTests._send, ThreadChatTests._archive, ThreadChatTests.channel, ThreadChatTests.say

    async def test_a_new_thread_is_named_after_the_first_words(self):
        channel = self.channel(_msg(OWNER_M, "幫我看看這期的深塔要怎麼配隊比較好打", 5))
        channel.name = tc.NEW_THREAD_NAME
        renamed = []

        async def edit(**kwargs):
            renamed.append(kwargs)

        channel.edit = edit
        await self.say("幫我看看這期的深塔要怎麼配隊比較好打", channel=channel)
        self.assertEqual([{"name": "幫我看看這期的深塔要怎麼配隊比較好打"[:20]}], renamed)

    def test_the_hand_off_spawns_the_reply_only_when_the_feature_is_loaded(self):
        spawned = []
        chat = SimpleNamespace(handle=lambda message: ("handle", message))
        with mock.patch.object(tc, "spawn", lambda coro, name: spawned.append((coro, name))):
            self.assertIsNone(tc.hand_to_sponsor(SimpleNamespace(get_cog=lambda name: SimpleNamespace(chat=chat)), "訊息"))
            tc.hand_to_sponsor(SimpleNamespace(get_cog=lambda name: None), "訊息")
        self.assertEqual([(("handle", "訊息"), "乾爹串回話")], spawned)


def _ids(view):
    return [getattr(getattr(c, "item", c), "custom_id", None) for c in view.walk_children()
            if getattr(getattr(c, "item", c), "custom_id", None)]


def _today(*, total=200.0, spent=130.0, person=10.0, relaxed=False, last_day=False):
    return BudgetToday(total_usd=total, spent_usd=spent, days_left=4, sponsor_reserve_usd=20.0, nightly_usd=5.0,
                       person_usd=person, web_day_limit=10, web_night_limit=40, relaxed=relaxed, last_day=last_day,
                       base_person_usd=10.0)


class _Ledger:
    def __init__(self):
        self.used = {None: 30.0, str(OWNER): 2.5}
        self.today = _today()
        self.costs = {}
        self.fail = False

    async def aspent(self, workspace, user_id=None):
        if self.fail:
            raise sc.LedgerError("down")
        return self.used.get(user_id, 0.0)

    async def abudget_today(self, now=None):
        if self.fail:
            raise sc.LedgerError("down")
        return self.today

    async def aspent_by_refs(self, refs):
        return {ref: self.costs[ref] for ref in refs if ref in self.costs}

    def period(self):
        return datetime(2026, 11, 1, tzinfo=APP_TZ), datetime(2026, 12, 1, tzinfo=APP_TZ)


class _Thread:
    def __init__(self, tid, name="一串"):
        self.id = tid
        self.name = name
        self.mention = f"<#{tid}>"
        self.archived = False
        self.sent, self.added, self.deleted = [], [], False
        self.fail_delete = False

    async def send(self, **kwargs):
        self.sent.append(kwargs)

    async def add_user(self, user):
        self.added.append(user.id)

    async def delete(self):
        if self.fail_delete:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        self.deleted = True


class SponsorPanelTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.store = ss.SponsorStore(db=FakeDb())
        self.ledger = _Ledger()
        self.switch = SimpleNamespace(sponsor_chat_mode="on")
        self.threads = {}
        self.archived = []
        bot = SimpleNamespace(add_dynamic_items=lambda *items: None, get_cog=lambda name: None)
        for name, value in (("get_ledger", lambda: self.ledger), ("switches", SimpleNamespace(current=lambda: self.switch)),
                            ("fetch_thread", self._fetch), ("archive_extra_threads", self._archive)):
            self.enterContext(mock.patch.object(sc, name, value))
        self.cog = sc.SponsorCommands(bot, store=self.store)
        self.cog.research.stop_for_thread = mock.AsyncMock()

    async def _fetch(self, client, tid, **kwargs):
        return self.threads.get(tid)

    async def _archive(self, client, store, owner_id, settings, *, now):
        self.archived.append(owner_id)

    def _interaction(self, *, user_id=OWNER, ephemeral=False):
        made = []

        async def create_thread(**kwargs):
            thread = _Thread(9000 + len(made))
            made.append((kwargs, thread))
            self.threads[thread.id] = thread
            return thread

        calls = []

        async def record(name, *args, **kwargs):
            calls.append((name, args, kwargs))

        response = SimpleNamespace(defer=lambda **kw: record("defer", **kw),
                                   send_message=lambda *a, **kw: record("send_message", *a, **kw))
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=user_id), guild=SimpleNamespace(id=9), channel=SimpleNamespace(create_thread=create_thread),
            message=SimpleNamespace(flags=SimpleNamespace(ephemeral=ephemeral)), response=response,
            followup=SimpleNamespace(send=lambda **kw: record("followup", **kw)),
            edit_original_response=lambda **kw: record("edit", **kw))
        return interaction, made, calls

    def test_the_panel_has_three_buttons(self):
        view = sc.render_panel()
        self.assertEqual(["sponsor:open", "sponsor:history:0", "sponsor:quota"], _ids(view))

    def test_the_first_message_offers_the_models_with_the_default_first(self):
        view = sc.first_message(777)
        select = next(c.item for c in view.walk_children() if getattr(getattr(c, "item", None), "custom_id", "") == "sponsor:model:777")
        self.assertEqual(list(sc.SPONSOR_MODELS), [o.value for o in select.options])
        self.assertTrue(select.options[0].default)

    async def test_opening_a_thread(self):
        interaction, made, _calls = self._interaction()
        text = await self.cog.open_thread(interaction)
        (kwargs, thread), = made
        self.assertEqual((discord.ChannelType.private_thread, False, 1440, tc.NEW_THREAD_NAME),
                         (kwargs["type"], kwargs["invitable"], kwargs["auto_archive_duration"], kwargs["name"]))
        self.assertEqual([OWNER], thread.added)
        self.assertEqual((OWNER, sc.DEFAULT_MODEL), (self.store.get(thread.id).owner_id, self.store.get(thread.id).model))
        self.assertTrue(ss.is_sponsor_thread(thread.id))
        self.assertIn("sponsor:model:", "".join(_ids(thread.sent[0]["view"])), "第一則是責任聲明與模型選單")
        self.assertEqual([OWNER], self.archived)
        self.assertEqual(f"開好了：<#{thread.id}>", text)

    async def test_no_thread_while_paused_or_out_of_quota_and_none_left_behind_when_not_recorded(self):
        interaction, made, _ = self._interaction()
        self.switch.sponsor_chat_mode = "off"
        self.assertEqual(tc.PAUSED, await self.cog.open_thread(interaction))
        self.switch.sponsor_chat_mode = "on"
        self.ledger.used[str(OWNER)] = 10.0
        self.assertIn("12/01 重置", await self.cog.open_thread(interaction))
        self.assertEqual([], made)
        self.ledger.today = _today(person=12.0)
        self.assertIn("開好了", await self.cog.open_thread(interaction), "這期最後幾天放寬了上限")
        made.clear()
        self.ledger.used[str(OWNER)] = 0.0
        self.ledger.today = _today(spent=200.0)
        self.assertIn("這期的 Claude 總額度用完了", await self.cog.open_thread(interaction))
        self.assertEqual([], made)
        self.ledger.today = _today()
        self.store._db.fail = True
        with self.assertLogs(sc.logger, "ERROR"):
            self.assertIn("沒開成", await self.cog.open_thread(interaction))
        self.assertTrue(made[0][1].deleted, "登記不進去就把串刪掉")

    async def test_out_of_quota_in_the_relaxed_days_says_today_not_the_reset_day(self):
        # 放寬的最後幾天上限每天重算：說法跟結算時給本人的提醒同一句，明天就能再用
        interaction, made, _ = self._interaction()
        self.ledger.used[str(OWNER)] = 12.5
        self.ledger.today = _today(person=12.0, relaxed=True)
        text = await self.cog.open_thread(interaction)
        self.assertTrue(text.startswith("你今天的乾爹額度用完了（$12.50／$12），明天會照這期剩下的錢重算上限。"), text)
        self.assertNotIn("重置", text)
        self.assertEqual([], made)
        self.ledger.today = _today(person=12.0, relaxed=True, last_day=True)
        self.assertIn("明天開始新的一期，上限回到 $10。", await self.cog.open_thread(interaction), "這期最後一天")

    async def test_quota_counts_what_is_left(self):
        text = await self.cog.quota(OWNER)
        self.assertIn("你用了 $2.50／$10.00", text)
        self.assertIn("大約還能聊 375 則，或問 75 題 /askai 高階", text)
        self.assertIn("12/01 重置。", text)
        self.assertNotIn("總額度", text, "不給乾爹看共用的總額度")
        self.ledger.today = _today(spent=198.5, person=15.0)
        text = await self.cog.quota(OWNER)
        self.assertIn("你用了 $2.50／$15.00", text, "上限照今天的（最後幾天放寬）")
        self.assertIn("大約還能聊 75 則", text, "總額剩得比個人少時照總額算")
        self.ledger.fail = True
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertIn("查不到", await self.cog.quota(OWNER))

    async def test_quota_in_the_relaxed_days_is_todays(self):
        # 放寬的最後幾天上限每天重算：跟提醒、開串同一個說法，不講重置日；最後一天講明天開始新的一期
        self.ledger.today = _today(person=48.5, relaxed=True)
        text = await self.cog.quota(OWNER)
        self.assertIn("你今天的乾爹額度已用 $2.50／$48.50（這期最後幾天上限每天重算）", text)
        self.assertIn("明天會照這期剩下的錢重算上限。", text)
        self.assertNotIn("總額度", text)
        self.assertNotIn("重置", text)
        self.ledger.today = _today(person=48.5, relaxed=True, last_day=True)
        self.assertIn("明天開始新的一期，上限回到 $10。", await self.cog.quota(OWNER))

    async def test_history_pages_through_ones_own_threads(self):
        for i in range(12):
            self.store.add(ss.SponsorThread(600 + i, 9, OWNER, "claude-sonnet-5-5", NOW, NOW))
            self.store.touch(600 + i, NOW + timedelta(minutes=i))
            self.threads[600 + i] = _Thread(600 + i, name=f"第{i}串")
        self.store.add(ss.SponsorThread(700, 9, OTHER, "claude-sonnet-5-5", NOW, NOW))
        self.ledger.costs = {"611": 0.42}
        first = await self.cog.history(OWNER, 0)
        text = "\n".join(i.content for i in first.walk_children() if isinstance(i, discord.ui.TextDisplay))
        self.assertIn("第11串 · $0.42 · <#611>", text, "最近動過的在前、每串花費與連結")
        self.assertNotIn("<#700>", text, "只列自己的")
        self.assertEqual(10, sum(1 for cid in _ids(first) if cid.startswith("sponsor:delete:")))
        self.assertIn("第 1／2 頁，共 12 串", text)
        second = await self.cog.history(OWNER, 1)
        self.assertEqual(2, sum(1 for cid in _ids(second) if cid.startswith("sponsor:delete:")))
        buttons = {c.item.label: c.item.disabled for c in second.walk_children() if hasattr(c, "item")
                   and getattr(c.item, "label", None) in ("上一頁", "下一頁")}
        self.assertEqual({"上一頁": False, "下一頁": True}, buttons)
        beyond = await self.cog.history(OWNER, 5)
        self.assertIn("第 2／2 頁", "\n".join(i.content for i in beyond.walk_children() if isinstance(i, discord.ui.TextDisplay)),
                      "頁碼超過（刪了幾串後按下一頁）就停在最後一頁")

    async def test_deleting_needs_a_confirm_and_only_the_owner_can(self):
        self.store.add(ss.SponsorThread(601, 9, OWNER, "claude-sonnet-5-5", NOW, NOW))
        thread = self.threads[601] = _Thread(601, name="舊對話")
        confirm = await self.cog.ask_delete(OWNER, 601)
        self.assertIn("sponsor:confirm:601", _ids(confirm))
        refused = await self.cog.delete(OTHER, 601)
        self.assertIn("不是你開的", "\n".join(i.content for i in refused.walk_children() if isinstance(i, discord.ui.TextDisplay)))
        self.assertIsNotNone(self.store.get(601))
        thread.fail_delete = True
        with self.assertLogs(sc.logger, "WARNING"):
            await self.cog.delete(OWNER, 601)
        self.assertIsNotNone(self.store.get(601), "Discord 沒刪成就不刪登記")
        thread.fail_delete = False
        await self.cog.delete(OWNER, 601)
        self.assertTrue(thread.deleted)
        self.assertIsNone(self.store.get(601))
        self.cog.research.stop_for_thread.assert_awaited_with(601)
        self.assertFalse(ss.is_sponsor_thread(601))

    async def test_only_the_owner_picks_the_model(self):
        self.store.add(ss.SponsorThread(601, 9, OWNER, "claude-sonnet-5-5", NOW, NOW))
        interaction, _made, calls = self._interaction(user_id=OTHER)
        await self.cog.choose_model(interaction, 601, "claude-opus-5-5")
        self.assertEqual("claude-sonnet-5-5", self.store.get(601).model)
        interaction, _made, calls = self._interaction()
        await self.cog.choose_model(interaction, 601, "claude-opus-5-5")
        self.assertEqual("claude-opus-5-5", self.store.get(601).model)
        self.assertEqual(("之後用 Opus 5.5 回答。",), calls[0][1])

    async def test_panel_buttons_reply_anew_and_history_buttons_edit_in_place(self):
        interaction, _made, calls = self._interaction(ephemeral=False)
        await self.cog.press(interaction, "quota", None)
        self.assertEqual(["defer", "followup"], [c[0] for c in calls])
        self.assertEqual({"ephemeral": True, "thinking": True}, calls[0][2])
        interaction, _made, calls = self._interaction(ephemeral=True)
        await self.cog.press(interaction, "history", 0)
        self.assertEqual(["defer", "edit"], [c[0] for c in calls])
        self.assertEqual({}, calls[0][2], "改原本那一則：不另開「思考中」")

    async def test_binding_the_channel_posts_the_panel_and_pins_the_privacy_note(self):
        posted, notes = [], []

        class Note:
            def __init__(self, nid, fail_pin=False):
                self.id, self.fail_pin, self.pinned, self.deleted = nid, fail_pin, False, False

            async def pin(self):
                if self.fail_pin:
                    raise discord.HTTPException(SimpleNamespace(status=403, reason="x"), "no")
                self.pinned = True

            async def delete(self):
                self.deleted = True

        async def bump(channel):
            posted.append(channel)

        async def send(content):
            notes.append(Note(800 + len(notes), fail_pin=len(notes) == 1))
            return notes[-1]

        async def fetch_message(mid):
            return next(n for n in notes if n.id == mid)

        runtime = {}
        channel = SimpleNamespace(send=send, fetch_message=fetch_message)
        self.cog._bumper = SimpleNamespace(bump=bump)
        with mock.patch.object(sc.panel_bump, "load_runtime", lambda path: dict(runtime)), \
                mock.patch.object(sc.panel_bump, "update_runtime", lambda path, **kw: runtime.update(kw)):
            self.assertEqual("已發面板與置頂的隱私說明。", await self.cog.post_panel(channel))
            with self.assertLogs(sc.logger, "WARNING"):
                self.assertIn("置頂失敗", await self.cog.post_panel(channel))
        self.assertEqual([channel, channel], posted)
        self.assertTrue(notes[0].pinned and notes[0].deleted, "再綁一次就刪掉舊的那則")
        self.assertEqual(801, runtime["privacy_message_id"])

    async def test_a_boost_change_relocks_that_owners_threads(self):
        synced = []

        async def sync(client, store, member):
            synced.append(member.id)
            return 0

        boosting = {OWNER}
        with mock.patch.object(sc, "sync_owner_locks", sync), \
                mock.patch.object(sc, "is_sponsor", lambda member: member.id in boosting):
            await self.cog.on_member_update(SimpleNamespace(id=OTHER), SimpleNamespace(id=OTHER))   # 沒變
            boosting.add(OTHER)
            await self.cog.on_member_update(SimpleNamespace(id=9999), SimpleNamespace(id=OTHER))
            await eventually(lambda: synced)
        self.assertEqual([OTHER], synced)

    async def test_loading_clears_the_chat_sessions_left_in_hermes(self):
        purged = []

        class Jobs:
            async def purge_chat_sessions(self):
                purged.append(True)
                return 0

        with mock.patch.object(sc, "HermesJobs", Jobs), \
                mock.patch.object(sc.SponsorCommands, "_start_research", mock.AsyncMock()):
            await self.cog.cog_load()
            await eventually(lambda: purged)
        self.assertEqual([True], purged, "對話的 session 不記在工作表：啟動時照 id 的樣子清")

    def test_the_channel_registry_uses_the_stores_key(self):
        from settings import channel_registry
        found = [s for s in channel_registry._REGISTRY if s.config_key == ss.SPONSOR_CHANNEL_KEY]
        self.assertEqual(1, len(found))
        self.assertIsNotNone(found[0].on_set, "綁定後要發面板")

    def test_custom_ids_round_trip_through_the_templates(self):
        import re
        for cid in ("sponsor:open", "sponsor:history:3", "sponsor:quota", "sponsor:delete:601", "sponsor:confirm:601"):
            self.assertIsNotNone(re.fullmatch(sc.BUTTON_TEMPLATE, cid), cid)
        self.assertIsNotNone(re.fullmatch(sc.MODEL_TEMPLATE, "sponsor:model:601"))


async def eventually(condition, timeout=3.0):
    """等到 condition() 成立（工作者在執行緒裡讀表，輪幾次事件迴圈不一定夠）；逾時就照當下的結果。"""
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)


class FakeJobs:
    """記憶體裡的 hermes_jobs 表：照 services.hermes_jobs 那幾條語句的意思做（語句本身在 Postgres 暫存表上另外實跑過）。"""

    def __init__(self):
        self.rows: dict[str, HermesJob] = {}
        self.fail_update = False

    def add(self, job):
        self.rows[job.job_id] = job

    def get(self, job_id):
        return self.rows.get(job_id)

    def update(self, job_id, expect=None, **fields):
        import dataclasses
        if self.fail_update:
            raise rs.HermesStoreError("down")
        row = self.rows.get(job_id)
        if row is None or (expect is not None and row.status not in ((expect,) if isinstance(expect, str) else expect)):
            return False
        self.rows[job_id] = dataclasses.replace(row, **fields)
        return True

    def _order(self, job):
        return (job.kind != "research", job.created_at, job.job_id)

    def next_queued(self):
        queued = sorted((j for j in self.rows.values() if j.status == "queued"), key=self._order)
        return queued[0] if queued else None

    def with_status(self, status):
        return sorted((j for j in self.rows.values() if j.status == status), key=lambda j: (j.created_at, j.job_id))

    def with_statuses(self, statuses):
        return sorted((j for j in self.rows.values() if j.status in statuses), key=lambda j: (j.created_at, j.job_id))

    def queued_before(self, job_id):
        me = self.rows[job_id]
        return sum(1 for j in self.rows.values() if j.status == "queued" and j.job_id != job_id
                   and self._order(j) < self._order(me))

    def expire_quotes(self, before, now):
        stale = [j.job_id for j in self.rows.values() if j.status == "quoted" and j.created_at < before]
        for job_id in stale:
            self.update(job_id, status="cancelled", topic=None, finished_at=now)
        return len(stale)

    def cancel_for_thread(self, thread_id, now):
        for job in list(self.rows.values()):
            if job.thread_id == thread_id and job.status in ("quoted", "queued"):
                self.update(job.job_id, status="cancelled", topic=None, finished_at=now)
        return [j for j in self.rows.values() if j.thread_id == thread_id and j.status == "running"]


class _Runner:
    def __init__(self):
        self.result = JobResult(job_id="", status="completed", output="報告內容", spent_usd=0.42,
                                notices=[Notice(f"user:{OWNER}", 0.8, 8.0, 10.0), Notice("pool", 0.8, 80.0, 100.0)],
                                sources=["https://a.example"], run_id="run_1")
        self.specs, self.cleaned, self.stopped = [], [], []
        self.error = None

    async def run(self, spec, on_started=None):
        self.specs.append(spec)
        await on_started("run_1")
        if self.error:
            raise self.error
        return self.result

    async def cleanup(self, job_id, run_id=None):
        self.cleaned.append((job_id, run_id))

    async def stop(self, job_id):
        self.stopped.append(job_id)
        return True


class _ResearchLedger:
    def __init__(self):
        self.used, self.pool, self.refs = 2.0, 30.0, {}
        self.total, self.person = 100.0, 10.0
        self.relaxed, self.last_day = False, False

    async def abudget_today(self, now=None):
        return _today(total=self.total, spent=self.pool, person=self.person, relaxed=self.relaxed,
                      last_day=self.last_day)

    async def aspent(self, workspace, user_id=None):
        return self.used if user_id else self.pool

    async def aspent_by_refs(self, refs):
        return {r: self.refs[r] for r in refs if r in self.refs}

    async def ausage_by_refs(self, refs, *, workspace="sponsor"):
        self.workspaces = getattr(self, "workspaces", []) + [workspace]
        return {r: SimpleNamespace(usd=self.refs[r]) for r in refs if r in self.refs}


def _research_job(job_id, *, user=str(OTHER), status="queued", budget=2.0, created=NOW, thread=777):
    return HermesJob(job_id=job_id, kind="research", workspace="sponsor", user_id=user, thread_id=thread, model="m",
                     status=status, topic="別人的", budget_usd=budget, max_seconds=900, created_at=created)


class ResearchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.threads = ss.SponsorStore(db=FakeDb())
        self.threads.add(ss.SponsorThread(THREAD, 9, OWNER, "claude-opus-5-5", NOW, NOW))
        self.jobs, self.runner, self.ledger = FakeJobs(), _Runner(), _ResearchLedger()
        self.posted = []
        self.clock = [NOW]
        self.switch = SimpleNamespace(sponsor_research_mode="on", claude_mode="on")
        self.unreachable = False
        self.enterContext(mock.patch.object(rs, "switches", SimpleNamespace(current=lambda: self.switch)))
        from services import llm_service
        self.llm_service = llm_service
        # 能不能送照真的 claude_ready_kind 判：總開關看同一個 switch
        self.enterContext(mock.patch.object(llm_service, "switches", SimpleNamespace(current=lambda: self.switch)))
        self.enterContext(mock.patch.object(llm_service, "claude_unreachable", lambda: self.unreachable))
        self.enterContext(mock.patch.object(rs.hot_files, "read_text", lambda path, label=None: "研究規則"))

        async def post(thread_id, text):
            self.posted.append((thread_id, text))

        self.research = rs.Research(runner=self.runner, jobs=self.jobs, threads=self.threads, ledger=self.ledger, post=post,
                                    now=lambda: self.clock[0])

    async def queued(self, topic="題目"):
        quote = await self.research.order(OWNER, THREAD, topic)
        reply = await self.research.confirm(quote.job_id, OWNER)
        self.assertTrue(reply.final, reply.text)
        return quote.job_id

    async def test_an_order_is_quoted_with_the_threads_model_and_a_budget(self):
        quote = await self.research.order(OWNER, THREAD, "  這期的深塔怎麼打  ")
        job = self.jobs.get(quote.job_id)
        self.assertTrue(quote.job_id.startswith("job-"))
        self.assertEqual(("quoted", "research", "sponsor", str(OWNER), THREAD, "claude-opus-5-5", "這期的深塔怎麼打", 2.0, 900),
                         (job.status, job.kind, job.workspace, job.user_id, job.thread_id, job.model, job.topic,
                          job.budget_usd, job.max_seconds))
        for words in ("0.3～0.6 美元", "最多 $2.00", "15 分鐘", "前面還有 0 件", "30 分鐘內有效"):
            self.assertIn(words, quote.text)

    async def test_orders_are_refused_when_paused_elsewhere_or_unreachable(self):
        self.switch.sponsor_research_mode = "off"
        self.assertIn("暫停收單", await self.research.order(OWNER, THREAD, "題目"))
        self.switch.sponsor_research_mode, self.switch.claude_mode = "on", "off"
        self.assertIn("線上模型暫停中", await self.research.order(OWNER, THREAD, "題目"))
        self.switch.claude_mode, self.unreachable = "on", True
        self.assertIn("連不上", await self.research.order(OWNER, THREAD, "題目"))
        self.unreachable = False
        self.assertIn("自己的乾爹串", await self.research.order(OTHER, THREAD, "題目"))
        self.assertIn("自己的乾爹串", await self.research.order(OWNER, 999, "題目"))
        self.assertEqual("題目是空的。", await self.research.order(OWNER, THREAD, "  "))
        self.assertEqual({}, self.jobs.rows)

    async def test_open_quotes_and_queued_research_are_reserved(self):
        self.ledger.used = 6.5                                   # 剩 3.5
        first = await self.research.order(OWNER, THREAD, "一")
        self.assertEqual(2.0, self.jobs.get(first.job_id).budget_usd)
        second = await self.research.order(OWNER, THREAD, "二")
        self.assertAlmostEqual(1.5, self.jobs.get(second.job_id).budget_usd, msg="還沒確認的報價也先預留")
        self.assertIn("不夠交辦研究", await self.research.order(OWNER, THREAD, "三"))
        self.clock[0] = NOW + timedelta(minutes=31)
        third = await self.research.order(OWNER, THREAD, "三")
        self.assertEqual(2.0, self.jobs.get(third.job_id).budget_usd, "過期的報價不再預留（也清掉了）")
        self.assertEqual(("cancelled", None), (self.jobs.get(first.job_id).status, self.jobs.get(first.job_id).topic))

    async def test_a_running_jobs_spend_is_not_counted_twice(self):
        self.jobs.add(_research_job("job-run", user=str(OWNER), status="running"))
        self.ledger.used, self.ledger.refs["job-run"] = 8.0, 1.5    # 這期已用 8 裡有 1.5 是跑著那件花的
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.assertAlmostEqual(1.5, self.jobs.get(quote.job_id).budget_usd, msg="10 − 8 − (2 − 1.5)")

    async def test_the_cap_and_total_come_from_todays_budget(self):
        self.ledger.used, self.ledger.person = 9.0, 12.0          # 最後幾天放寬到 12：自己還剩 3
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.assertEqual(2.0, self.jobs.get(quote.job_id).budget_usd, "照今天的上限，不是原本的 10")
        self.ledger.used, self.ledger.person, self.ledger.pool = 0.0, 10.0, 99.0   # 這期總額只剩 1（夜間也在用）
        quote = await self.research.order(OWNER, THREAD, "題目二")
        self.assertIn("不夠交辦研究", quote, "總額扣掉自己那張報價的預留只剩負的")

    async def test_other_sponsors_reservations_count_only_against_the_pool(self):
        self.jobs.add(_research_job("job-other"))
        self.ledger.used = 7.5                                   # 自己剩 2.5
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.assertEqual(2.0, self.jobs.get(quote.job_id).budget_usd)
        self.assertIn("前面還有 1 件", quote.text)
        self.ledger.used, self.ledger.pool = 5.0, 97.0           # 自己還剩 3（扣掉自己的報價 2），總池剩 3、兩件預留共 4
        self.assertIn("不夠交辦研究", await self.research.order(OWNER, THREAD, "題目二"), "總池也要扣掉所有人的預留")

    async def test_in_the_relaxed_days_a_short_cap_is_todays(self):
        # 放寬的最後幾天卡在個人上限：講今天的、明天重算，跟提醒同一個說法；卡在這期總額時照舊講這期
        self.ledger.relaxed, self.ledger.used, self.ledger.person = True, 9.8, 10.0
        text = await self.research.order(OWNER, THREAD, "題目")
        self.assertTrue(text.startswith("你今天的乾爹額度不夠交辦研究了（剩 $0.20"), text)
        self.assertTrue(text.endswith("明天會照這期剩下的錢重算上限。"), text)
        self.ledger.used, self.ledger.pool = 0.0, 99.9
        self.assertTrue((await self.research.order(OWNER, THREAD, "題目")).startswith("這期的額度不夠交辦研究了"),
                        "總額不夠不是個人上限的事")
        self.ledger.used, self.ledger.pool = 9.9, 99.8                    # 個人剩 0.1、總額剩 0.2，都不夠一件
        self.assertTrue((await self.research.order(OWNER, THREAD, "題目")).startswith("這期的額度不夠交辦研究了"),
                        "兩邊都不夠：這期的錢不夠，不說明天")

    async def test_promised_money_is_read_in_one_query(self):
        # 分三次讀（報價、排著、跑著）時，中間有一件往前換了狀態會兩份清單各出現一次、預算算兩次
        self.jobs.add(_research_job("job-other"))
        one_status = self.jobs.with_status

        def with_status(status):
            if status != "queued":           # 「前面還有幾件」只讀排著的；讀報價、跑著的是分次讀預留
                raise AssertionError("預留分幾次讀會重複算")
            return one_status(status)
        self.jobs.with_status = with_status
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.assertIn("前面還有 1 件", quote.text)

    async def test_a_running_nightly_batch_counts_against_the_pool(self):
        # 夜間正在跑的那批也從這期總額拿錢：它還沒花完的預算要扣掉，不然確認時看起來夠、跑到一半被總額擋下
        self.jobs.add(HermesJob(job_id="job-nightly-r1-b1", kind="nightly", workspace="nightly", user_id=None,
                                thread_id=None, model="m", status="running", topic="夜間", budget_usd=1.5, max_seconds=60,
                                created_at=NOW))
        self.ledger.refs["job-nightly-r1-b1"] = 0.5
        self.ledger.used, self.ledger.pool = 0.0, 99.0            # 總額剩 1.0，夜間那批還要 1.0：不扣的話照樣收單
        self.assertIn("不夠交辦研究", await self.research.order(OWNER, THREAD, "題目"))
        self.assertIn("nightly", self.ledger.workspaces, "夜間那件的花費照夜間工作區讀")
        self.ledger.pool = 96.0                                   # 總額剩 4：扣掉夜間的 1.0 還夠一件
        quote = await self.research.order(OWNER, THREAD, "題目二")
        self.assertEqual(2.0, self.jobs.get(quote.job_id).budget_usd)

    async def test_confirming_is_for_the_orderer_once_and_before_it_expires(self):
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.assertEqual(rs.Reply("只有下單的人能確認。", final=False), await self.research.confirm(quote.job_id, OTHER))
        reply = await self.research.confirm(quote.job_id, OWNER)
        self.assertTrue(reply.final and "前面還有 0 件" in reply.text)
        self.assertEqual("queued", self.jobs.get(quote.job_id).status)
        self.assertTrue(self.research._wake.is_set(), "叫醒工作者")
        self.assertIn("確認或取消過了", (await self.research.confirm(quote.job_id, OWNER)).text)
        late = await self.research.order(OWNER, THREAD, "晚了")
        self.clock[0] = NOW + timedelta(minutes=31)
        self.assertIn("過期", (await self.research.confirm(late.job_id, OWNER)).text)
        self.assertEqual(("cancelled", None), (self.jobs.get(late.job_id).status, self.jobs.get(late.job_id).topic))

    async def test_confirming_rechecks_the_quota_and_keeps_the_buttons_when_paused_or_failing(self):
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.switch.sponsor_research_mode = "off"
        reply = await self.research.confirm(quote.job_id, OWNER)
        self.assertEqual(("交辦研究暫停收單中。", False), (reply.text, reply.final), "暫停時按鈕留著")
        self.switch.sponsor_research_mode = "on"
        self.jobs.fail_update = True
        with self.assertLogs(rs.logger, "WARNING"):
            self.assertFalse((await self.research.confirm(quote.job_id, OWNER)).final, "出錯時按鈕留著再按一次")
        self.jobs.fail_update = False
        self.ledger.used = 9.0                                   # 別的地方花掉了，剩 1
        reply = await self.research.confirm(quote.job_id, OWNER)
        self.assertTrue(reply.final and "最多 $1.00" in reply.text)
        self.assertAlmostEqual(1.0, self.jobs.get(quote.job_id).budget_usd, msg="額度變少就把預算降下來")
        self.ledger.used = 9.9
        tight = _research_job("job-tight", user=str(OWNER), status="quoted", budget=0.6, created=NOW, thread=THREAD)
        self.jobs.add(tight)
        reply = await self.research.confirm("job-tight", OWNER)
        self.assertTrue(reply.final and "額度不夠了" in reply.text)
        self.assertEqual("cancelled", self.jobs.get("job-tight").status)

    async def test_a_quote_cancelled_while_confirming_stays_cancelled(self):
        import dataclasses
        quote = await self.research.order(OWNER, THREAD, "題目")
        stale = self.jobs.get(quote.job_id)
        await self.research.cancel(quote.job_id, OWNER)
        real_get = self.jobs.get
        self.jobs.get = lambda job_id: stale if job_id == quote.job_id else real_get(job_id)   # 確認讀到的是取消前的樣子
        reply = await self.research.confirm(quote.job_id, OWNER)
        self.assertEqual(rs.Reply("這張單已經確認或取消過了。", final=True), reply)
        self.assertEqual("cancelled", real_get(quote.job_id).status, "比對後才改：取消過的不會又被排進去")

    async def test_only_unstarted_research_can_be_cancelled(self):
        quote = await self.research.order(OWNER, THREAD, "題目")
        self.assertEqual(rs.Reply("已取消，沒有扣額度。", final=True), await self.research.cancel(quote.job_id, OWNER))
        self.assertEqual(("cancelled", None), (self.jobs.get(quote.job_id).status, self.jobs.get(quote.job_id).topic))
        running = await self.research.order(OWNER, THREAD, "跑著的")
        self.jobs.update(running.job_id, status="running")
        self.assertIn("取消不了", (await self.research.cancel(running.job_id, OWNER)).text)
        self.assertEqual("running", self.jobs.get(running.job_id).status)

    async def test_a_finished_report_is_posted_as_is_with_a_title(self):
        job_id = await self.queued("這期的深塔怎麼打\n補充說明")
        await self.research.run_one(self.jobs.next_queued())
        spec = self.runner.specs[0]
        self.assertEqual((job_id, "claude-opus-5-5", "研究規則", 900), (spec.job_id, spec.model, spec.instructions, spec.max_seconds))
        self.assertTrue(spec.input.startswith("今天是 2026-11-26") and spec.input.endswith("這期的深塔怎麼打\n補充說明"))
        self.assertEqual(("sponsor", "research", str(OWNER), job_id),
                         (spec.charge.workspace, spec.charge.feature, spec.charge.user_id, spec.charge.ref))
        job = self.jobs.get(job_id)
        self.assertEqual(("done", None, 0.42, "completed", "run_1"),
                         (job.status, job.topic, job.spent_usd, job.result, job.run_id), "跑完清掉題目")
        self.assertEqual([(THREAD, "**交辦研究：這期的深塔怎麼打**\n報告內容\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。"
                                   "\n-# 來源：<https://a.example>")], self.posted)

    async def test_an_unfinished_job_says_why_and_reads_the_ledger_when_cost_is_incomplete(self):
        job_id = await self.queued()
        self.runner.result = JobResult(job_id=job_id, status="timeout", output="Operation interrupted", spent_usd=1.1,
                                       cost_complete=False)
        self.ledger.refs[job_id] = 1.95
        await self.research.run_one(self.jobs.next_queued())
        self.assertEqual("failed", self.jobs.get(job_id).status)
        self.assertEqual([(THREAD, "**交辦研究：題目**\n這次研究沒做完：超過時間上限，被叫停了。已花 $1.95。")], self.posted,
                         "沒做完的 output 不當報告；花費以用量帳為準")

    async def test_hermes_wrapping_up_after_an_error_is_not_a_report(self):
        cases = (
            (("claude_quota", "user"), None, "你這期的乾爹額度用完了"),
            (("claude_quota", "pool"), None, "這期的 Claude 額度用完了"),
            (("claude_unavailable", "job_budget"), None, "這件研究的預算用完了"),
            (("claude_unavailable", "connection"), None, "線上模型那邊出了錯"),
            (None, "cyber", "被 Claude 的安全規則擋下了"),
        )
        for failure, refusal, reason in cases:
            with self.subTest(failure=failure, refusal=refusal):
                self.posted.clear()
                job_id = await self.queued()
                self.runner.result = JobResult(job_id=job_id, status="completed", output="I ran into an API error.",
                                               spent_usd=0.3, failure=failure, refusal=refusal)
                await self.research.run_one(self.jobs.next_queued())
                self.assertEqual("failed", self.jobs.get(job_id).status)
                self.assertEqual([(THREAD, f"**交辦研究：題目**\n這次研究沒做完：{reason}。已花 $0.30。")], self.posted,
                                 "Hermes 遇錯自己收尾的那段英文不當報告貼出去")

    async def test_an_error_after_starting_is_cleaned_up_not_left_running(self):
        job_id = await self.queued()
        self.runner.error = RuntimeError("boom")
        self.ledger.refs[job_id] = 0.2
        with self.assertLogs(rs.logger, "ERROR"):
            await self.research.run_one(self.jobs.next_queued())
        job = self.jobs.get(job_id)
        self.assertEqual(("failed", None, 0.2, "error"), (job.status, job.topic, job.spent_usd, job.result))
        self.assertEqual([(job_id, "run_1")], self.runner.cleaned, "Hermes 那邊收掉")
        self.assertIn("bot 這邊出了錯", self.posted[0][1])

    async def test_a_cancelled_or_threadless_job_is_not_run(self):
        job_id = await self.queued()
        snapshot = self.jobs.next_queued()
        await self.research.cancel(job_id, OWNER)
        await self.research.run_one(snapshot)
        self.assertEqual([], self.runner.specs, "工作者拿到的是舊的快照：比對後才改，取消的不跑")
        orphan = await self.queued()
        self.threads.delete(THREAD)
        with self.assertLogs(rs.logger, "INFO"):
            await self.research.run_one(self.jobs.next_queued())
        self.assertEqual(("cancelled", None), (self.jobs.get(orphan).status, self.jobs.get(orphan).topic), "串刪了就不跑、不扣錢")
        self.assertEqual([], self.runner.specs)

    async def test_deleting_a_thread_cancels_its_pending_research_and_stops_the_running_one(self):
        waiting = await self.queued()
        self.jobs.add(_research_job("job-run", user=str(OWNER), status="running", thread=THREAD))
        self.jobs.add(_research_job("job-elsewhere"))
        await self.research.stop_for_thread(THREAD)
        self.assertEqual(("cancelled", None), (self.jobs.get(waiting).status, self.jobs.get(waiting).topic))
        self.assertEqual(["job-run"], self.runner.stopped)
        self.assertEqual("queued", self.jobs.get("job-elsewhere").status)

    async def test_a_restart_interrupts_running_research_and_keeps_the_queue(self):
        running = await self.research.order(OWNER, THREAD, "跑著的")
        self.jobs.update(running.job_id, status="running", run_id="run_9")
        waiting = await self.queued("排著的")
        self.ledger.refs[running.job_id] = 0.73
        self.research._wake.clear()
        await self.research.recover()
        job = self.jobs.get(running.job_id)
        self.assertEqual(("interrupted", None, 0.73), (job.status, job.topic, job.spent_usd))
        self.assertEqual([(running.job_id, "run_9")], self.runner.cleaned, "Hermes 那邊收掉")
        self.assertEqual([(THREAD, "研究中斷（bot 重新啟動），已花 $0.73。")], self.posted)
        self.assertEqual("queued", self.jobs.get(waiting).status, "排著的照排")
        self.assertTrue(self.research._wake.is_set())

    async def test_the_worker_runs_research_first_and_waits_while_claude_is_blocked(self):
        self.jobs.add(HermesJob(job_id="nightly-1", kind="nightly", workspace="nightly", user_id=None, thread_id=None,
                                model="m", status="queued", topic="夜間", budget_usd=1, max_seconds=60, created_at=NOW))
        self.clock[0] = NOW + timedelta(minutes=1)
        job_id = await self.queued()
        self.assertEqual(job_id, self.jobs.next_queued().job_id)
        self.switch.claude_mode = "off"
        worker = asyncio.get_running_loop().create_task(self.research.run_forever())
        await asyncio.sleep(0.3)
        self.assertEqual([], self.runner.specs, "總開關關著：排著的先不跑")
        self.switch.claude_mode = "on"
        self.research.kick()
        await eventually(lambda: self.runner.specs)
        worker.cancel()
        self.assertEqual([job_id], [spec.job_id for spec in self.runner.specs], "夜間的不是這個工作者跑")

    async def test_a_confirm_during_the_queue_read_is_not_lost(self):
        job_id = await self.queued()
        self.jobs.update(job_id, status="quoted")
        real_next = self.jobs.next_queued
        calls = []

        def next_queued():
            calls.append(1)
            if len(calls) == 1:
                found = real_next()                       # 讀的當下還沒有
                self.jobs.update(job_id, status="queued")  # 讀完、回到工作者之前有人確認了
                self.research.kick()
                return found
            return real_next()

        self.jobs.next_queued = next_queued
        worker = asyncio.get_running_loop().create_task(self.research.run_forever())
        await eventually(lambda: self.runner.specs)
        worker.cancel()
        self.assertEqual([job_id], [spec.job_id for spec in self.runner.specs])

    def test_relative_dates_are_spelled_out_for_hermes(self):
        text = rs.dated_topic("最近和上週的卡池", NOW)
        self.assertIn("今天是 2026-11-26", text)
        self.assertIn("「最近」指 2026-11-12～2026-11-26。", text)
        self.assertIn("「上週」指 2026-11-16～2026-11-22。", text)
        self.assertTrue(text.endswith("最近和上週的卡池"))
        self.assertNotIn("上週", rs.dated_topic("卡池", NOW))


class ResearchCommandTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        bot = SimpleNamespace(add_dynamic_items=lambda *items: None, get_cog=lambda name: None)
        self.cog = sc.SponsorCommands(bot, store=ss.SponsorStore(db=FakeDb()))
        self.replies = []

        async def access(interaction, **kwargs):
            return True

        self.enterContext(mock.patch.object(sc, "require_access", access))

    def interaction(self):
        async def record(kind, *args, **kwargs):
            self.replies.append((kind, args, kwargs))

        return SimpleNamespace(
            user=SimpleNamespace(id=OWNER), channel_id=THREAD,
            channel=SimpleNamespace(send=lambda **kw: record("channel", **kw)),
            response=SimpleNamespace(send_message=lambda *a, **kw: record("send", *a, **kw),
                                     edit_message=lambda **kw: record("edit", **kw),
                                     defer=lambda **kw: record("defer", **kw)),
            followup=SimpleNamespace(send=lambda *a, **kw: record("followup", *a, **kw)))

    async def test_a_quote_is_posted_in_the_thread_with_its_buttons(self):
        job_id = "job-" + "0" * 8 + "-0000-0000-0000-" + "0" * 12
        self.cog.research.order = mock.AsyncMock(return_value=rs.Quote(job_id=job_id, text="報價"))
        await sc.SponsorCommands.research_cmd.callback(self.cog, self.interaction(), "題目")
        self.assertEqual(["defer", "channel", "followup"], [r[0] for r in self.replies], "先回應再查額度；報價貼在串裡")
        self.assertEqual([f"research:confirm:{job_id}", f"research:cancel:{job_id}"], _ids(self.replies[1][2]["view"]))
        import re
        self.assertIsNotNone(re.fullmatch(sc.RESEARCH_TEMPLATE, f"research:confirm:{job_id}"))
        self.replies.clear()
        self.cog.research.order = mock.AsyncMock(return_value="交辦研究暫停收單中。")
        await sc.SponsorCommands.research_cmd.callback(self.cog, self.interaction(), "題目")
        self.assertEqual(("followup", ("交辦研究暫停收單中。",), {"ephemeral": True}), self.replies[-1])

    async def test_a_quote_that_cannot_be_posted_is_dropped(self):
        job_id = "job-" + "0" * 8 + "-0000-0000-0000-" + "0" * 12
        self.cog.research.order = mock.AsyncMock(return_value=rs.Quote(job_id=job_id, text="報價"))
        self.cog.research.drop = mock.AsyncMock()
        interaction = self.interaction()

        async def broken(**kwargs):
            raise discord.HTTPException(SimpleNamespace(status=403, reason="x"), "no")

        interaction.channel = SimpleNamespace(send=broken)
        with self.assertLogs(sc.logger, "WARNING"):
            await sc.SponsorCommands.research_cmd.callback(self.cog, interaction, "題目")
        self.cog.research.drop.assert_awaited_once_with(job_id)
        self.assertIn("報價貼不出去", self.replies[-1][1][0])

    async def test_pressing_the_quote_buttons(self):
        self.cog.research.confirm = mock.AsyncMock(return_value=rs.Reply("已排進去，前面還有 0 件。", final=True))
        await self.cog.press_research(self.interaction(), "confirm", "job-x")
        kind, _args, kwargs = self.replies[0]
        self.assertEqual("edit", kind, "有結果的那一則換成結果")
        self.assertEqual([], _ids(kwargs["view"]), "按鈕拿掉")
        self.cog.research.cancel = mock.AsyncMock(return_value=rs.Reply("⚠️ 這次沒取消成，請稍後再按一次。", final=False))
        await self.cog.press_research(self.interaction(), "cancel", "job-x")
        self.assertEqual(("send", ("⚠️ 這次沒取消成，請稍後再按一次。",), {"ephemeral": True}), self.replies[1],
                         "沒有結果的只回按的人、按鈕留著")


if __name__ == "__main__":
    unittest.main()
