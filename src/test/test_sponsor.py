"""乾爹串的登記與判斷（`llm/storage/sponsor_store.py`）、串裡一則訊息怎麼處理（`llm/sponsor/thread_chat.py`）。

守的底線：
  - 是不是乾爹串：id 在記憶體的集合裡，或上層頻道是 config.json 綁的乾爹頻道；乾爹頻道沒綁（缺 key 或佔位符）時
    只看集合；頻道 id 不是數字當成不是
  - 啟動時從資料庫載回集合；讀不到記一筆警告、回 False、集合不動
  - 登記一串（`add`）、刪一串（`delete`）同時更新集合；資料庫的例外換成 SponsorStoreError，表在第一次用到時才建
  - 查一串、更新最後活動時間與模型；擁有者的串照最後活動時間新到舊、可分頁，另有總數（別人的不算）
  - 乾爹可選的模型都在 Claude 清單上、第一個是 Sonnet；閒置封存時間是 Discord 收的值
  - 讀串：只留擁有者的一般訊息與 bot 的回答（提示、別人的話、系統訊息不留；回答最後的小字去掉）；最後一則回答之後
    擁有者講的那幾則是這一輪的問題
  - 一則訊息：bot 與別人的不理；開關關著回暫停中；沒在加成回「加成後才能繼續」；照這串的模型、帶 /askai 同一套工具
    叫模型（帳記在這位乾爹、這一串，思考 low、上限 16K，查詢字不進 log），人設用乾爹串規則；送出換字形、附小字
    （本人的額度門檻、網搜來源）；回完更新最後活動、封存多開的串
  - Claude 沒答改由本地接手（人設不帶只給本地的守則，最後說明一句）；被 Claude 擋下照拒絕；跑的時候進來的併到下一輪
  - 多開的串：最近的幾串留著，其餘還沒閒置到自動封存的封存；已封存、閒置夠久的不動；封存失敗記警告
  - 新串叫「新的對話」，擁有者講第一句後改成那句的前 20 字；乾爹串的訊息由 `hand_to_sponsor` 交給乾爹功能（沒載入就不理）
  - 面板（`commands/sponsor_commands.py`）：三顆按鈕；面板上按的回一則新的、過往對話裡按的改那一則；開串要開關開著、
    個人額度還有，私人討論串、關邀請、閒置封存、第一則是責任聲明與模型選單、開完封存多開的，登記不進去就刪串；
    過往對話一頁 10 串、每串花費與連結、翻頁；刪除要確認、只有開串的人刪得掉、Discord 沒刪成就不刪登記；
    額度算還能聊幾則、問幾題與重置日；模型選單只有開串的人能改；綁乾爹頻道時發面板、置頂隱私說明（舊的刪掉）；
    頻道登記的 key 跟 sponsor_store 同一個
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
from llm.sponsor import thread_chat as tc  # noqa: E402
from llm.storage import sponsor_store as ss  # noqa: E402
from services.claude_usage import Notice  # noqa: E402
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
        if sql == ss._DDL:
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

    def test_everything_answered_means_nothing_pending(self):
        lines, pending = tc.split_history([_msg(OWNER_M, "嗨", 0), _msg(BOT_M, "嗨嗨", 1)], owner_id=OWNER, bot_id=BOT)
        self.assertEqual(([2], []), ([len(lines)], pending))


class _Channel:
    def __init__(self, history):
        self.id = THREAD
        self.name = "乾爹串"
        self.history_msgs = history
        self.sent = []
        self.guild = SimpleNamespace(id=9, name="觀星台", me=BOT_M)

    def history(self, *, limit):
        async def gen():
            for message in list(reversed(self.history_msgs))[:limit]:
                yield message
        return gen()

    async def send(self, content=None, **kwargs):
        self.sent.append(content)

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

    async def askai_tools(self, **kwargs):
        self.tools_asked.append(kwargs)
        return SimpleNamespace(web=SimpleNamespace(calls=self.web_calls))

    async def tool_reply(self, tools, **kwargs):
        self.calls.append(kwargs)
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
        self.engine = _Engine(self)
        for name, value in (
            ("switches", SimpleNamespace(current=lambda: self.switch)),
            ("is_sponsor", lambda member: self.sponsor),
            ("persona_system", lambda **kw: self.systems.append(kw) or f"SYSTEM:{kw['model']}"),
            ("retrieve_rag_context_sync", lambda *a, **k: ([{"person_id": str(OTHER), "content": "乙的人物卡"},
                                                             {"person_id": str(OWNER), "content": "甲的人物卡"}], {})),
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
        self.assertEqual(("low", 16000, 16000), (claude.effort, claude.max_tokens, call["max_tokens"]))
        self.assertFalse(call["log_queries"], "串的內容不進 log")
        self.assertEqual(("claude-opus-5-5", "SYSTEM:claude-opus-5-5"), (call["model"], call["system"]))
        self.assertEqual(tc.SPONSOR_RULES_PATH, self.systems[0]["rules"])
        self.assertEqual("这期抽哪個池好", call["prompt"])
        self.assertEqual(2, len(call["chat_context"]), "之前的一問一答當聊天紀錄")
        self.assertIn("persona_summary: 甲的人物卡", call["asker_profile"], "只帶本人的卡")
        self.assertNotIn("乙的人物卡", call["asker_profile"])
        self.assertEqual(["好喔"], self.sent_text)
        self.assertEqual([OWNER], self.archived, "回完看要不要封存多開的串")
        self.engine.results = [GenerateReplyResult(reply="这樣", prompt_record_log="", messages_sent=[])]
        await self.say("再問一次")
        self.assertEqual("這樣", self.sent_text[-1], "送出前換字形")
        self.assertEqual(NOW + timedelta(hours=1), self.store.get(THREAD).last_active_at)
        self.assertEqual([], channel.sent)

    async def test_others_bots_and_unknown_threads_are_ignored(self):
        waiting = self.channel(_msg(OWNER_M, "還沒回的", 4), _msg(OTHER_M, "我也要", 5))
        await self.say("我也要", author=OTHER_M, channel=waiting)
        await self.say("自己講話", author=BOT_M, channel=waiting)
        stranger = self.channel(_msg(OWNER_M, "嗨", 5))
        stranger.id = 999
        await self.say("嗨", channel=stranger)
        self.assertEqual([], self.engine.calls)

    async def test_paused_or_not_boosting_gets_one_line_and_no_model(self):
        self.switch.sponsor_chat_mode = "off"
        channel = await self.say()
        self.assertEqual([tc.PAUSED], channel.sent)
        self.switch.sponsor_chat_mode = "on"
        self.sponsor = False
        channel = await self.say()
        self.assertEqual([tc.NOT_BOOSTING], channel.sent)
        self.assertEqual([], self.engine.calls)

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


class _Ledger:
    def __init__(self):
        self.used = {None: 30.0, str(OWNER): 2.5}
        self.costs = {}
        self.fail = False

    async def aspent(self, workspace, user_id=None):
        if self.fail:
            raise sc.LedgerError("down")
        return self.used.get(user_id, 0.0)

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

    def test_the_panel_has_three_buttons_and_the_disclaimer(self):
        view = sc.render_panel()
        self.assertEqual(["sponsor:open", "sponsor:history:0", "sponsor:quota"], _ids(view))
        self.assertIn("管理員看得到私人討論串",
                      "\n".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)))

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
        self.ledger.used[str(OWNER)] = 0.0
        self.store._db.fail = True
        with self.assertLogs(sc.logger, "ERROR"):
            self.assertIn("沒開成", await self.cog.open_thread(interaction))
        self.assertTrue(made[0][1].deleted, "登記不進去就把串刪掉")

    async def test_quota_counts_what_is_left(self):
        text = await self.cog.quota(OWNER)
        self.assertIn("你用了 $2.50／$10", text)
        self.assertIn("大約還能聊 375 則，或問 75 題 /askai 高階", text)
        self.assertIn("12/01 重置。乾爹總池還剩 $70.00", text)
        self.ledger.fail = True
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertIn("查不到", await self.cog.quota(OWNER))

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


if __name__ == "__main__":
    unittest.main()
