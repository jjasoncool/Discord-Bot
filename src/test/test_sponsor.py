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


if __name__ == "__main__":
    unittest.main()
