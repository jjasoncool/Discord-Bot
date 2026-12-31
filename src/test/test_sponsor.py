"""乾爹串的登記、一輪對話、面板、交辦研究（`sponsor_store`、`thread_chat`、`sponsor_commands`、`research`）。

守的底線：
  - 算不算回過照回答的回覆指向：途中他又講的留到下一輪；暫停、鎖串、排隊中、沒回成的小字不算回答
  - 只回這串的擁有者，帳記在他與這一串；照抄的「名字#尾碼」只留名字，回覆不 @ 人
  - 暫時的失敗那題下一輪一起回；這題本身造成的（想太久、400／413／422）請他換個問法、算回過
  - 失去加成就鎖串、恢復後解開，啟動時補做；啟動時查不到他還在不在加成的那串先不動
  - 交辦研究的預算扣掉還沒確認的報價、排著跑著的研究與夜間正在跑那批還沒花完的；確認時重查額度

同檔另有圖與等預覽、排隊中、面板按鈕與綁定、舊串選單自動更新、做檔交檔幾組。
模型、Discord、用量帳、Hermes 都是假的；登記表注入假資料庫，不碰正式的表。
"""
import collections
import contextlib
import copy
import itertools
import json
import os
import sys
import tempfile
import unittest
from dataclasses import replace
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

import aiohttp  # noqa: E402
import discord  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import sponsor_commands as sc  # noqa: E402
from llm.sponsor import research as rs  # noqa: E402
from services.hermes_jobs import HermesJob, JobResult  # noqa: E402
from llm.sponsor import thread_chat as tc  # noqa: E402
from llm.storage import sponsor_store as ss  # noqa: E402
from services.claude_documents import DOCUMENT_FEATURE, Delivery, DocFile, DocOrder, DocumentRound  # noqa: E402
from services.claude_usage import SPONSOR, BudgetToday, Charge, Notice  # noqa: E402
from sys_settings.llm_settings import ClaudeDocuments, ClaudeSettings, is_online_model  # noqa: E402
from services.llm_service import GenerateReplyResult  # noqa: E402
from sys_settings import sponsor_settings  # noqa: E402
from sys_settings.sponsor_settings import SponsorSettings, available_models  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402
from llm.preprocess import chat_line, person_anchor, vision_image  # noqa: E402
from llm.preprocess.vision_image import VisionFetch  # noqa: E402
from test.test_askai_flow import _FakeChatJobs, _decision  # noqa: E402

NOW = datetime(2026, 11, 26, 16, 0, tzinfo=APP_TZ)


def setUpModule():
    unittest.enterModuleContext(mock.patch.object(ClaudeSettings, "workspace_key", return_value="fake"))


def _enable_gpt(case):
    case.switch.openai_mode = "on"
    case.enterContext(mock.patch.object(sponsor_settings.OpenAISettings, "workspace_key", return_value="fake"))


class FakeDb:
    """登記表的假資料庫：`_Cursor` 照 `sponsor_store` 的 SQL 常數認是哪一句，在記憶體裡做。"""

    def __init__(self):
        # thread_id → 一列，欄位順序跟表一樣：(thread_id, guild_id, owner_id, model, created_at, last_active_at)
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
        elif sql in (ss._SQL_SET_MODEL, ss._SQL_REPLACE_MODEL):
            model, tid, *expected = params
            self.rowcount = 0
            if tid in self.db.rows and (not expected or self.db.rows[tid][3] == expected[0]):
                row = self.db.rows[tid]
                self.db.rows[tid] = (*row[:3], model, *row[4:])
                self.rowcount = 1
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
    """乾爹串的登記表（`sponsor_store`）與「這是不是乾爹串」的判斷。"""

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

    def test_an_upgrade_does_not_overwrite_a_manual_choice(self):
        self.store.add(self.thread(501))
        self.assertTrue(self.store.set_model(501, "gpt-6.2-sol"))
        self.assertFalse(self.store.set_model(501, "claude-sonnet-6", expected="claude-sonnet-5-5"))
        self.assertEqual("gpt-6.2-sol", self.store.get(501).model)

    def test_an_owners_threads_newest_activity_first_with_paging(self):
        for tid, hour in ((501, 10), (502, 12), (503, 11)):
            self.store.add(self.thread(tid))
            self.store.touch(tid, NOW.replace(hour=hour))
        self.store.add(self.thread(601, owner=8))
        self.assertEqual([502, 503, 501], [t.thread_id for t in self.store.owner_threads(7, limit=10)])
        self.assertEqual([503], [t.thread_id for t in self.store.owner_threads(7, limit=1, offset=1)])
        self.assertEqual((3, 1, 0), (self.store.owner_count(7), self.store.owner_count(8), self.store.owner_count(9)))

    def test_the_models_and_settings_sponsors_get(self):
        models = available_models(current=SimpleNamespace(claude_mode="on", openai_mode="off"))
        self.assertTrue(next(iter(models)).startswith("claude-sonnet-"), "第一個是預設")
        for model in models:
            self.assertTrue(is_online_model(model), f"{model} 不在價目表上，會被送到本地後端")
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


def _msg(author, content, minute, *, components=(), embeds=(), kind=discord.MessageType.default, attachments=(),
         mid=None, reference=None):
    return SimpleNamespace(author=author, content=content, created_at=NOW + timedelta(minutes=minute), type=kind,
                           components=list(components), embeds=list(embeds), attachments=list(attachments), guild=None,
                           id=mid, reference=reference)


def _pic(name, ext="png"):
    """擁有者貼的一張圖（網址記著是哪一張，假的抓圖照它找）。"""
    return SimpleNamespace(filename=f"{name}.{ext}", url=f"p://{name}", proxy_url=None, width=None, height=None)


def _pasted(name, *, url=None, ext="gif"):
    """貼成網址的圖：Discord 把貼上的網址直接顯示成那張圖的嵌入，縮圖網址是 p://<name>（假的抓圖照它找）。"""
    return SimpleNamespace(type="image", url=url or f"https://cdn.discordapp.com/attachments/1/2/{name}.{ext}",
                           title=None, description=None, image=None,
                           thumbnail=SimpleNamespace(url=f"p://{name}", proxy_url=f"https://media.discordapp.net/{name}",
                                                     width=None, height=None, content_type=f"image/{ext}",
                                                     flags=SimpleNamespace(animated=ext == "gif")))


def _reply_to(message_id):
    """bot 的回答回覆某一則（Discord 讀回來的 reference）。"""
    return discord.MessageReference(message_id=message_id, channel_id=THREAD)


class _Resolved(discord.Message):
    """Discord 跟著回覆一起附上的那則（isinstance(…, discord.Message) 成立；不呼叫 discord 的建構子）。"""

    created_at = None   # discord.Message 照 id 算的唯讀屬性：換成一般欄位

    def __init__(self, source):  # noqa: D107
        for key, value in vars(source).items():
            setattr(self, key, value)


OWNER_M, BOT_M, OTHER_M = _person(OWNER, "甲"), _person(BOT, "琇紫", bot=True), _person(OTHER, "乙")
#: 真的切段送出（看每段的送出參數用）；其他測試換成只記文字的假函式
REAL_SEND_MODEL_TEXT = tc.send_model_text


class SplitHistoryTests(unittest.TestCase):
    """讀串時哪些話算回過、哪些留到這一輪回（`split_history`）。"""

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

    def test_what_the_owner_says_while_she_answers_is_still_pending(self):
        """回答回覆它這一輪回的最後一則：回答途中他又講的（時間在回答之前）還沒回，下一輪要回它。"""
        history = [
            _msg(OWNER_M, "第一句", 1, mid=101),
            _msg(OWNER_M, "第二句", 2, mid=102),
            _msg(BOT_M, "回答一", 3, mid=103, kind=discord.MessageType.reply, reference=_reply_to(101)),
        ]
        lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
        self.assertEqual(["第二句"], [m.content for m in pending])
        self.assertEqual(["甲#1111: 第一句", "琇紫#5555: 回答一"], [line.split("] ", 1)[1] for line in lines])
        history += [_msg(OWNER_M, "第三句", 4, mid=104),
                    _msg(BOT_M, "回答二", 5, mid=105, kind=discord.MessageType.reply, reference=_reply_to(104))]
        lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
        self.assertEqual([], pending, "已回的不重答")
        self.assertEqual(["第一句", "回答一", "第二句", "第三句", "回答二"], [line.split(": ", 1)[1] for line in lines],
                         "途中講的跟下一句併成一題")

    def test_an_answer_that_replies_to_nothing_answers_everything_before_it(self):
        """以前的回答、或回覆的那則被刪了（照常送出、沒有回覆）：算回了在它之前的全部。"""
        history = [_msg(OWNER_M, "第一句", 1, mid=101), _msg(OWNER_M, "第二句", 2, mid=102),
                   _msg(BOT_M, "回答", 3, mid=103)]
        self.assertEqual([], tc.split_history(history, owner_id=OWNER, bot_id=BOT)[1])

    def test_a_link_preview_on_an_answer_keeps_it_an_answer(self):
        """回答裡沒包 <> 的網址，Discord 自動加連結預覽：那則還是回答，不然上一題會跟下一句併成一題重答。網頁設了
        og:type=rich、帶欄位的推文預覽也是 rich，跟 bot 自己做的嵌入分不出來，所以嵌入一律不看。"""
        tweet = discord.Embed(description="推文內容", url="https://x.com/a/status/1").add_field(name="讚", value="12")
        previews = {kind: discord.Embed.from_dict({"type": kind}) for kind in ("link", "article", "video", "image", "gifv",
                                                                               "rich")}
        previews["rich_tweet"] = tweet
        for kind, embed in previews.items():
            with self.subTest(kind=kind):
                history = [_msg(OWNER_M, "官網在哪", 1, mid=101),
                           _msg(BOT_M, "在 https://a.example", 2, mid=102, kind=discord.MessageType.reply,
                                reference=_reply_to(101), embeds=[embed]),
                           _msg(OWNER_M, "謝啦", 3, mid=103)]
                lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
                self.assertEqual(["謝啦"], [m.content for m in pending])
                self.assertEqual(2, len(lines))

    def test_the_lines_the_thread_posts_are_notices_not_answers(self):
        """暫停中、加成後才能繼續、沒回成（含本地接手也沒回成，原因最長的那句）、排隊中、鎖起來：都不算回答過他前面的話，那幾則下一輪接著回。"""
        history = [_msg(OWNER_M, "第一句", 1, mid=101), _msg(BOT_M, f"-# {tc.PAUSED}", 2, mid=102),
                   _msg(OWNER_M, "第二句", 3, mid=103), _msg(BOT_M, tc.NOT_BOOSTING, 4, mid=104),
                   _msg(OWNER_M, "第三句", 5, mid=105), _msg(BOT_M, tc.FAILED, 6, mid=106),
                   _msg(BOT_M, tc.QUEUED, 7, mid=107), _msg(BOT_M, tc.LOCKED, 8, mid=108),
                   _msg(BOT_M, tc.LOCAL_FAILED.format(reason=tc.REASON_PERSON_DAY_QUOTA), 9, mid=109)]
        lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
        self.assertEqual(([], ["第一句", "第二句", "第三句"]), (lines, [m.content for m in pending]))

    def test_a_small_line_that_replies_settles_up_to_what_it_points_to(self):
        """整則小字而有回覆指向（這題答不出來、請他換個問法）：指到的那則與更早的算回了，之後講的還沒；那行去掉小字記號
        當成她的一句進前文（模型才知道那題沒答出來、不再回它）。整則小字沒有回覆指向的照舊只是提示。"""
        for who in ("這題", f"{tc.REASON_UNAVAILABLE}，本地的琇紫"):
            with self.subTest(who=who):
                settled = tc.CONTENT_FAILED.format(who=who, what="想太久，沒整理出答案")
                history = [_msg(OWNER_M, "第一句", 1, mid=101), _msg(OWNER_M, "第二句", 2, mid=102),
                           _msg(BOT_M, settled, 3, mid=103, kind=discord.MessageType.reply, reference=_reply_to(101)),
                           _msg(OWNER_M, "第三句", 4, mid=104), _msg(BOT_M, tc.FAILED, 5, mid=105)]
                lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
                self.assertEqual(["第二句", "第三句"], [m.content for m in pending])
                self.assertEqual(["甲#1111: 第一句", f"琇紫#5555: {settled.removeprefix('-# ')}"],
                                 [line.split("] ", 1)[1] for line in lines], "那行去掉小字記號、接在那題後面")

    def test_the_small_last_part_of_a_split_answer_stays_out(self):
        """回答切段時最後的小字（來源、額度提醒、本地接手的原因）可能自己成一段：也是帶回覆指向的整則小字，但不是答不出來
        的那行，照指向算回過、不進前文。"""
        history = [_msg(OWNER_M, "第一句", 1, mid=101),
                   _msg(BOT_M, "很長的回答", 2, mid=102, kind=discord.MessageType.reply, reference=_reply_to(101)),
                   _msg(BOT_M, "-# 來源：<https://a.example>\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。", 3, mid=103,
                        kind=discord.MessageType.reply, reference=_reply_to(101)),
                   _msg(OWNER_M, "第二句", 4, mid=104)]
        lines, pending = tc.split_history(history, owner_id=OWNER, bot_id=BOT)
        self.assertEqual(["甲#1111: 第一句", "琇紫#5555: 很長的回答"], [line.split("] ", 1)[1] for line in lines])
        self.assertEqual(["第二句"], [m.content for m in pending])


def _discord_error(status, code, message, errors=None):
    """Discord 回的錯誤（discord.py 照回應的 JSON 組 code 與 text）。"""
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"),
                                 {"code": code, "message": message, **({"errors": errors} if errors else {})})


def _reply_gone():
    """回覆一則已經不在的訊息、又要求它在（fail_if_not_exists=True）時 Discord 回的錯：400、表單錯誤落在 message_reference。"""
    return _discord_error(400, 50035, "Invalid Form Body", {"message_reference": {"_errors": [
        {"code": "MESSAGE_REFERENCE_UNKNOWN_MESSAGE", "message": "Unknown message"}]}})


class _Channel:
    """假的乾爹串：送出的每一則（回答與提示）照時間接在串的最後，跟 Discord 一樣下一輪讀串時讀得到；id 越晚越大。
    回覆一則不在的訊息、又要求它在時跟 Discord 一樣拒絕（記在 `refused`、什麼都沒貼）。"""

    def __init__(self, history):
        self.id = THREAD
        self.name = "乾爹串"
        self.history_msgs = []
        self.sent = []
        self.send_kwargs = []
        self.refused = []
        self.tried = []             # 每次送出的內容（含被拒絕的）
        self.files_tried = []       # 每次送出帶的附件（檔名, 內容）（含被拒絕的）
        self.fail_send = None       # 送某一則時丟的錯：給內容、回例外或 None
        self.gone = _reply_gone     # 要回覆的那則不在時 Discord 回的錯
        self.after_send = None      # 每一則貼出去之後要做的事（給貼出去的那則）：模擬送到一半時群友刪掉訊息
        self.fail_history = None    # 讀串時丟的錯
        self.deleted = []
        self.locked = self.archived = False
        self.edits = []
        self.fail_edit = False
        self.guild = SimpleNamespace(id=9, name="觀星台", me=BOT_M)
        self.last_id = 1000         # 刪掉的 id 不再發（跟 Discord 一樣）
        self.fetchable = {}         # 讀到的訊息以外、照回覆讀得到的那幾則：id → 訊息
        self.fetched = []           # 照回覆讀過的 id
        for message in history:
            self._append(message)

    def _append(self, message):
        last = self.history_msgs[-1] if self.history_msgs else None
        if message.id is None:
            message.id = self.last_id + 1
        self.last_id = max(self.last_id, message.id)
        if last is not None and message.created_at <= last.created_at:
            message.created_at = last.created_at + timedelta(seconds=1)
        self.history_msgs.append(message)
        return message

    def add(self, author, content):
        """擁有者（或別人）接著講一則。"""
        return self._append(_msg(author, content, 0))

    def remove(self, *messages):
        """群友刪掉這幾則。"""
        for message in messages:
            self.history_msgs.remove(message)

    async def fetch_message(self, message_id):
        self.fetched.append(message_id)
        for message in self.history_msgs:
            if message.id == message_id:
                return message
        if message_id not in self.fetchable:
            raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Message")
        return self.fetchable[message_id]

    def history(self, *, limit):
        async def gen():
            if self.fail_history is not None:
                raise self.fail_history
            for message in list(reversed(self.history_msgs))[:limit]:
                await asyncio.sleep(0)      # 跟真的一樣會讓出：改壞成停不下來的迴圈時測試逾時轉紅，不會卡住
                yield message
        return gen()

    async def send(self, content=None, **kwargs):
        self.tried.append(content)
        # 附件照 discord.py 的樣子讀到底（送一次就讀完，同一份 File 再送一次是空的）；每次送出各記一份
        self.files_tried.append([(f.filename, f.fp.read()) for f in kwargs.get("files") or []])
        await asyncio.sleep(0)      # 跟真的一樣會讓出：不讓出時「送出途中又有人講話」這類交錯測不到
        error = self.fail_send(content) if self.fail_send is not None else None
        if error is not None:
            raise error
        reference = kwargs.get("reference")
        if (reference is not None and reference.fail_if_not_exists
                and reference.message_id not in {m.id for m in self.history_msgs}):
            self.refused.append(reference.message_id)
            raise self.gone()
        self.sent.append(content)
        self.send_kwargs.append(kwargs)
        posted = self._append(_msg(BOT_M, content, 0, components=[kwargs["view"]] if kwargs.get("view") else (),
                                   kind=discord.MessageType.reply if reference else discord.MessageType.default,
                                   reference=reference))
        if self.after_send is not None:
            self.after_send(posted)
        channel = self

        class Sent:
            id = posted.id

            async def delete(self):
                channel.deleted.append(content)
                channel.history_msgs.remove(posted)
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
    """`LLMCommands` 的替身（`askai_tools`／`tool_reply`）：照 results 依序回答，記下每次叫的參數。"""

    def __init__(self, case):
        self.test = case
        self.results = []
        self.calls = []
        self.tools_asked = []
        self.web_calls = []
        self.decide_output = mock.AsyncMock(return_value=None)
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


def _failed(kind, detail=None, reply="⚠️ 無法連線到 LLM 服務。"):
    return GenerateReplyResult(reply=reply, prompt_record_log="", messages_sent=[], error_kind=kind, error_detail=detail)


class ThreadChatTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = ss.SponsorStore(db=FakeDb())
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.store.add(ss.SponsorThread(THREAD, 9, OWNER, "claude-opus-5-5", NOW, NOW))
        self.switch = SimpleNamespace(sponsor_chat_mode="on", claude_document_mode="off", claude_mode="on", openai_mode="off")
        self.sponsor = True
        self.sent_text = []
        self.systems = []
        self.archived = []
        self.during_call = None
        self.rag_calls = []
        self.name_map_ids = []
        self.name_map = []
        self.engine = _Engine(self)
        self.slept = []          # 讀串前等預覽睡過的每一次（秒）
        self.on_sleep = {}       # 第幾次睡完要做的事：Discord 的更新事件就地改訊息、他又講了一句

        async def fake_sleep(seconds):
            self.slept.append(seconds)
            action = self.on_sleep.pop(len(self.slept), None)
            if action is not None and asyncio.iscoroutine(done := action()):
                await done
            await asyncio.sleep(0)
        self.enterContext(mock.patch.object(chat_line, "_async_sleep", fake_sleep))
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
        return [await send(text)]      # 回答也接在串的最後，下一輪讀串時讀得到

    async def _archive(self, client, store, owner_id, settings, *, now):
        self.archived.append(owner_id)
        return []

    def channel(self, *extra):
        return _Channel([_msg(OWNER_M, "上次的問題", 0), _msg(BOT_M, "上次的回答", 1), *extra])

    async def say(self, text="今天抽哪個池好", author=OWNER_M, channel=None):
        channel = channel or self.channel(_msg(author, text, 5))
        event = next((m for m in reversed(channel.history_msgs) if m.author.id == author.id and m.content == text), None)
        message = SimpleNamespace(id=event.id if event else -1, author=author, channel=channel, content=text,
                                  attachments=event.attachments if event else [])
        await asyncio.wait_for(self.chat.handle(message), 2)     # 改壞成停不下來時逾時轉紅，不卡住
        return channel

    async def handle(self, message, channel):
        """串裡的這一則交給乾爹串：就是串裡那個訊息物件（Discord 的更新事件就地改它，長出來的預覽看得到）。"""
        message.channel = channel
        await asyncio.wait_for(self.chat.handle(message), 2)

    def rest_reads(self, channel):
        """讀串照 Discord 的讀法：讀回來的是讀的那一刻的複本，之後才長出的預覽不在上面。回每次讀串前已經睡了幾次。"""
        reads = []
        history = channel.history

        def read(*, limit):
            reads.append(len(self.slept))

            async def snapshot():
                async for message in history(limit=limit):
                    yield copy.copy(message)
            return snapshot()
        channel.history = read
        return reads

    async def test_a_message_from_the_owner_is_answered_with_claude_billed_to_this_thread(self):
        from llm.client.gpu_gate import Priority, current_priority

        priorities = []
        self.during_call = lambda _: priorities.append(current_priority())
        channel = await self.say("这期抽哪個池好")
        self.assertEqual([Priority.DIRECT], priorities)
        self.assertEqual(Priority.BACKGROUND, current_priority())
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
        self.assertEqual(["好喔"], channel.sent, "只貼回答，沒有別的提示")

    async def test_the_answer_replies_to_the_last_message_it_answers_without_pinging(self):
        """每段回答都回覆這一輪回的最後一則（他講了兩句就回覆第二句），並要求那則還在；被回的人不 @。"""
        self.enterContext(mock.patch.object(tc, "send_model_text", REAL_SEND_MODEL_TEXT))
        self.engine.results = [GenerateReplyResult(reply="長" * 2500, prompt_record_log="", messages_sent=[])]
        channel = self.channel(_msg(OWNER_M, "第一句", 5), _msg(OWNER_M, "第二句", 6))
        second = channel.history_msgs[-1]
        await self.say("第二句", channel=channel)
        self.assertEqual("第一句\n第二句", self.engine.calls[0]["prompt"], "兩句併成一題")
        self.assertEqual(2, len(channel.send_kwargs), "切成兩段")
        for kwargs in channel.send_kwargs:
            reference = kwargs["reference"]
            self.assertEqual((second.id, THREAD, True), (reference.message_id, reference.channel_id,
                                                         reference.fail_if_not_exists),
                             "每段都要求被回的那則還在（被刪了才找得到別則回）")
            self.assertFalse(kwargs["allowed_mentions"].replied_user)
        channel.add(OWNER_M, "第三句")
        self.assertEqual(["第三句"], [m.content for m in tc.split_history(
            channel.history_msgs, owner_id=OWNER, bot_id=BOT)[1]], "兩段都算回過")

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

    def pictures(self, frames):
        """抓圖換成假的：`frames` 是網址 → 抓到的幀（沒列的抓不到）；回抓過的網址。"""
        fetched = []

        async def fetch(session, image, *, max_frames=4, **kwargs):
            fetched.append(image.url)
            return VisionFetch(list(frames.get(image.url, []))[:max_frames])

        self.enterContext(mock.patch.object(vision_image, "fetch_for_vision", fetch))
        return fetched

    @staticmethod
    def posted(message):
        return f"甲#1111 {message.created_at.astimezone(APP_TZ):%H:%M}"

    async def test_one_moving_picture_comes_with_its_frames_and_the_list_says_whose(self):
        """收圖跟插話同一套額度：動圖只收一張（帶它的幾幀），第二張動圖不收；清單講每張是他幾點哪一則貼的。"""
        fetched = self.pictures({"p://g1": ["G1", "G2", "G3", "G4", "G5"], "p://g2": ["H1"]})
        moving = _msg(OWNER_M, "動起來", 5, attachments=[_pic("g1", "gif"), _pic("g2", "gif")])
        await self.say("動起來", channel=self.channel(moving))
        call = self.engine.calls[0]
        self.assertEqual(["G1", "G2", "G3", "G4"], call["images"])
        self.assertEqual(["p://g1"], fetched, "動圖的名額用完，第二張不抓")
        posted = self.posted(moving)
        self.assertEqual(f"這次附了 4 張圖，照順序：\n・第 1～4 張：{posted} 貼的動圖，同一張圖照時間順序的 4 幀"
                         f"（那則寫「動起來」；那則貼了 2 張，這次只附 1 張）\n{tc.PICTURE_RULE}", call["image_note"])

    async def test_the_frames_have_a_total_cap(self):
        self.chat.settings = SponsorSettings(image_max_count=2)   # 所有圖加起來的幀數上限；靜態圖一張算一幀
        self.pictures({f"p://{name}": [name.upper()] for name in ("a", "b", "c")})
        channel = self.channel(_msg(OWNER_M, "三張", 5, attachments=[_pic("a"), _pic("b"), _pic("c")]))
        await self.say("三張", channel=channel)
        self.assertEqual(["A", "B"], self.engine.calls[0]["images"])

    async def test_a_picture_that_was_not_fetched_is_named_in_the_prompt_only(self):
        """沒抓到的圖在給模型的題目裡那則後面講明（不然會自己編看不到的理由）；人物卡、查情報用的照他打的。
        沒附到的別則也講。"""
        self.pictures({"p://ok": ["OK"]})
        latest = _msg(OWNER_M, "還有這張", 6, attachments=[_pic("ok")])
        await self.say("還有這張", channel=self.channel(_msg(OWNER_M, "這張", 5, attachments=[_pic("gone")]), latest))
        call = self.engine.calls[0]
        self.assertEqual("這張 (圖)（這張圖沒抓到）\n還有這張 (圖)", call["prompt"])
        self.assertEqual("這張 (圖)\n還有這張 (圖)", call["question"])
        self.assertEqual(f"這次附了 1 張圖，照順序：\n・第 1 張：{self.posted(latest)} 貼的（那則寫「還有這張」）"
                         f"\n{tc.PICTURE_RULE}", call["image_note"], "沒抓到的那則已經在題目裡講了，不再列成沒附")

    async def test_pictures_left_out_by_the_cap_are_listed_as_unseen(self):
        self.chat.settings = SponsorSettings(history_images=1)
        self.pictures({"p://a": ["A"], "p://b": ["B"]})
        first = _msg(OWNER_M, "第一張", 5, attachments=[_pic("a")])
        await self.say("第二張", channel=self.channel(first, _msg(OWNER_M, "第二張", 6, attachments=[_pic("b")])))
        note = self.engine.calls[0]["image_note"]
        self.assertIn(f"他這一輪貼的其他圖（{self.posted(first)} 那則）這次沒附，那些你沒看到。", note)
        self.assertTrue(note.endswith(tc.PICTURE_RULE), "最後請她先帶到圖的重點：之後幾輪看不到圖")

    async def test_the_local_takeover_gets_the_same_pictures_and_list(self):
        self.pictures({"p://a": ["A"]})
        self.engine.results = [_failed("claude_quota", "user", reply="")]
        await self.say("看", channel=self.channel(_msg(OWNER_M, "看", 5, attachments=[_pic("a")])))
        claude, local = self.engine.calls
        self.assertEqual((["A"], claude["image_note"], claude["prompt"]), (local["images"], local["image_note"], local["prompt"]))
        self.assertIsNotNone(local["image_note"])

    async def test_the_knowledge_entries_are_matched_once_a_round_from_what_he_typed(self):
        """夜間資料庫的條目一輪只比對一次：Claude 沒答、本地接手的那次用同一份，決策紀錄只記一行。在問哪個詞照他打的
        原文認：題目裡貼圖的那則後面接了 (圖)，照它認不出問句。"""
        from llm.ambient import ambient_knowledge as ak
        from llm.storage.knowledge_store import Published

        entry = Published(term_id=1, term="翻模", full_match=False, aliases=(), sense_id=10, meaning="抄襲別人的設計",
                          group_usage="", category="meme")
        store = SimpleNamespace(trusted_published=lambda: [entry], entities=lambda: [])
        self.enterContext(mock.patch.object(ak, "_CACHE", ak.KnowledgeCache(store)))
        self.enterContext(mock.patch.object(
            ak, "switches", SimpleNamespace(current=lambda: SimpleNamespace(knowledge_inject_mode="on"))))
        self.pictures({"p://a": ["A"]})
        self.engine.results = [_failed("claude_quota", "user", reply="")]
        with self.assertLogs(ak.logger, "INFO") as logs:
            await self.say("翻模是什麼", channel=self.channel(_msg(OWNER_M, "翻模是什麼", 5, attachments=[_pic("a")])))
        claude, local = self.engine.calls
        self.assertEqual("翻模是什麼 (圖)", claude["question"])
        self.assertEqual((["翻模（梗）：抄襲別人的設計"],) * 2, (claude["knowledge_context"], local["knowledge_context"]))
        (line,) = [text for text in logs.output if "夜間資料庫" in text]
        self.assertIn("（乾爹串）", line)
        self.assertIn("翻模（P0，問題，帶了", line, "直接問的那個詞")

    async def test_no_pictures_means_no_list(self):
        await self.say("嗨")
        self.assertEqual((None, None), (self.engine.calls[0]["images"], self.engine.calls[0]["image_note"]))

    async def test_pictures_come_only_from_this_rounds_messages(self):
        """前一輪已經回過的那則帶的圖不再送：那題回過了，再看一次只會把舊圖安到新問題上。"""
        self.pictures({"p://old": ["OLD"], "p://new": ["NEW"]})
        channel = _Channel([_msg(OWNER_M, "看這張", 0, attachments=[_pic("old")]), _msg(BOT_M, "是貓", 1),
                            _msg(OWNER_M, "這張呢", 5, attachments=[_pic("new")])])
        await self.say("這張呢", channel=channel)
        self.assertEqual(["NEW"], self.engine.calls[0]["images"])

    async def test_at_most_three_pictures_and_the_newest_first(self):
        self.pictures({f"p://{name}": [name.upper()] for name in ("a1", "a2", "b1", "b2")})
        channel = self.channel(_msg(OWNER_M, "第一組", 5, attachments=[_pic("a1"), _pic("a2")]),
                               _msg(OWNER_M, "第二組", 6, attachments=[_pic("b1"), _pic("b2")]))
        await self.say("第二組", channel=channel)
        self.assertEqual({"B1", "B2", "A1"}, set(self.engine.calls[0]["images"]), "近的那則先收，收滿 3 張就停")

    async def test_pictures_are_marked_like_the_other_chat_lines(self):
        """貼了圖的那則接 `(圖)`／`(圖×N)`（跟聊天紀錄其他地方同一個標記，模型才知道圖掛在哪一句）；只貼圖的也算一題。"""
        self.pictures({"p://a": ["A"], "p://b": ["B"]})
        channel = _Channel([_msg(OWNER_M, "看這張", 0, attachments=[_pic("old")]), _msg(BOT_M, "是貓", 1),
                            _msg(OWNER_M, "", 5, attachments=[_pic("a"), _pic("b")])])
        await self.say("", channel=channel)
        call = self.engine.calls[0]
        self.assertEqual("(圖×2)", call["prompt"])
        self.assertTrue(call["chat_context"][0].endswith("甲#1111: 看這張 (圖)"))

    async def test_pictures_stop_being_fetched_after_two_fail(self):
        """抓不到兩張就不再抓（圖床卡住時一張要等好幾十秒）：更早貼的那張不去抓，三則照樣都在題目裡講沒抓到（一張都沒附
        就沒有圖片清單，不講的話模型不知道第一則有圖）。"""
        fetched = self.pictures({"p://c": ["C"]})
        channel = self.channel(_msg(OWNER_M, "第一張", 4, mid=101, attachments=[_pic("c")]),
                               _msg(OWNER_M, "第二張", 5, mid=102, attachments=[_pic("a")]),
                               _msg(OWNER_M, "第三張", 6, mid=103, attachments=[_pic("b")]))
        await self.say("第三張", channel=channel)
        call = self.engine.calls[0]
        self.assertEqual(["p://b", "p://a"], fetched, "近的先抓")
        self.assertIsNone(call["images"])
        self.assertEqual(["第一張 (圖)（這張圖沒抓到）", "第二張 (圖)（這張圖沒抓到）", "第三張 (圖)（這張圖沒抓到）"],
                         call["prompt"].splitlines(), call["prompt"])

    async def test_a_picture_that_cannot_be_fetched_is_left_out(self):
        self.pictures({"p://ok": ["OK"]})
        channel = self.channel(_msg(OWNER_M, "兩張", 5, attachments=[_pic("ok"), _pic("gone")]))
        await self.say("兩張", channel=channel)
        self.assertEqual(["OK"], self.engine.calls[0]["images"])

    @staticmethod
    def _replying(content, minute, target_id, *, mid, channel_id=THREAD, attachments=()):
        """他用 Discord 的回覆指著某一則講的話。"""
        return _msg(OWNER_M, content, minute, mid=mid, kind=discord.MessageType.reply, attachments=attachments,
                    reference=discord.MessageReference(message_id=target_id, channel_id=channel_id))

    async def test_the_picture_of_the_message_he_replies_to_comes_after_this_rounds(self):
        """他回覆前面那張圖來問：這一輪他貼的先收，再收他回覆的那則貼的；清單講明是他回覆的那則（寫成聊天紀錄的行首，
        常是前幾輪、甚至前幾天的）。"""
        fetched = self.pictures({"p://old": ["OLD"], "p://new": ["NEW"]})
        old = _msg(OWNER_M, "看這張", 0, mid=101, attachments=[_pic("old")])
        channel = _Channel([old, _msg(BOT_M, "是貓", 1, mid=102, kind=discord.MessageType.reply, reference=_reply_to(101)),
                            _msg(OWNER_M, "這張呢", 5, mid=103, attachments=[_pic("new")]),
                            self._replying("剛剛那隻叫什麼", 6, 101, mid=104)])
        await self.say("剛剛那隻叫什麼", channel=channel)
        call = self.engine.calls[0]
        self.assertEqual(["NEW", "OLD"], call["images"])
        self.assertEqual(["p://new", "p://old"], fetched)
        self.assertEqual("\n".join([
            "這次附了 2 張圖，照順序：",
            f"・第 1 張：{self.posted(channel.history_msgs[2])} 貼的（那則寫「這張呢」）",
            "・第 2 張：他回覆的那則（[11/26 16:00] 甲#1111）貼的（那則寫「看這張」）",
            tc.PICTURE_RULE]), call["image_note"])
        self.assertEqual([], channel.fetched, "在前文裡的不另外讀")

    async def test_a_replied_message_outside_the_history_is_read_once(self):
        """他回覆的那則不在讀到的前文裡：照回覆讀一次，讀到就附；讀不到照樣回答；回覆指到別的頻道的不讀。"""
        self.pictures({"p://far": ["FAR"]})
        far = _msg(OWNER_M, "很久以前那張", 0, mid=50, attachments=[_pic("far")])
        channel = _Channel([self._replying("這隻呢", 5, 50, mid=103)])
        channel.fetchable = {50: far}
        await self.say("這隻呢", channel=channel)
        self.assertEqual(["FAR"], self.engine.calls[-1]["images"])
        self.assertEqual([50], channel.fetched)

        channel = _Channel([self._replying("這隻呢", 5, 50, mid=103)])
        await self.say("這隻呢", channel=channel)
        self.assertEqual([50], channel.fetched)
        self.assertIsNone(self.engine.calls[-1]["images"])
        self.assertEqual(["好喔"], channel.sent, "讀不到只是少那張圖，照樣回答")

        channel = _Channel([self._replying("這隻呢", 5, 50, mid=103, channel_id=999)])
        channel.fetchable = {50: far}
        await self.say("這隻呢", channel=channel)
        self.assertEqual([], channel.fetched, "只認這串裡的")

    async def test_the_replied_picture_waits_for_room(self):
        """這一輪他貼的就收滿了：他回覆的那則不收，也不去讀它。"""
        self.chat.settings = SponsorSettings(history_images=1)
        fetched = self.pictures({"p://new": ["NEW"], "p://far": ["FAR"]})
        channel = _Channel([self._replying("比比看", 5, 50, mid=103, attachments=[_pic("new")])])
        channel.fetchable = {50: _msg(OWNER_M, "很久以前那張", 0, mid=50, attachments=[_pic("far")])}
        await self.say("比比看", channel=channel)
        self.assertEqual(["NEW"], self.engine.calls[0]["images"])
        self.assertEqual((["p://new"], []), (fetched, channel.fetched))

    async def test_the_copy_discord_sends_with_the_reply_is_not_read_again(self):
        """他回覆的那則不在讀到的前文裡、Discord 卻一起附上了：直接用那份，不另外讀。"""
        self.pictures({"p://far": ["FAR"]})
        reply = self._replying("這隻呢", 5, 50, mid=103)
        reply.reference.resolved = _Resolved(_msg(OWNER_M, "很久以前那張", 0, mid=50, attachments=[_pic("far")]))
        channel = _Channel([reply])
        await self.say("這隻呢", channel=channel)
        self.assertEqual(["FAR"], self.engine.calls[0]["images"])
        self.assertEqual([], channel.fetched)

    async def test_a_message_replied_to_twice_comes_once(self):
        """這一輪兩則回覆同一則：那張只收一次、只讀一次；回覆這一輪自己貼的那則不算回覆的那則（已經收過）。"""
        fetched = self.pictures({"p://now": ["NOW"], "p://far": ["FAR"]})
        channel = _Channel([_msg(OWNER_M, "這張", 4, mid=102, attachments=[_pic("now")]),
                            self._replying("這隻呢", 5, 50, mid=103), self._replying("還有這隻", 6, 50, mid=104),
                            self._replying("跟這張比", 7, 102, mid=105)])
        channel.fetchable = {50: _msg(OWNER_M, "很久以前那張", 0, mid=50, attachments=[_pic("far")])}
        await self.say("跟這張比", channel=channel)
        self.assertEqual(["NOW", "FAR"], self.engine.calls[0]["images"])
        self.assertEqual((["p://now", "p://far"], [50]), (fetched, channel.fetched))

    async def test_earlier_pictures_not_attached_are_named_with_her_earlier_answers(self):
        """前幾輪貼的圖這次沒附：一張都沒附時接在題目最後，講那些圖這次沒附、她前面的回答是當時看得到的圖寫的、講到那些
        圖只照那些回答講（不叫她不要講圖：那樣她會拒答接著聊的追問）；有附別的圖時寫進圖片清單。查情報、人物卡用的照他打的。"""
        self.pictures({"p://new": ["NEW"]})
        old = _msg(OWNER_M, "看這張", 0, mid=101, attachments=[_pic("old")])
        answer = _msg(BOT_M, "是貓", 1, mid=102, kind=discord.MessageType.reply, reference=_reply_to(101))
        await self.say("那牠叫什麼", channel=_Channel([old, answer, _msg(OWNER_M, "那牠叫什麼", 5, mid=103)]))
        call = self.engine.calls[0]
        label = "[11/26 16:00] 甲#1111（那則寫「看這張」）"
        self.assertEqual((None, None), (call["images"], call["image_note"]))
        self.assertEqual(f"那牠叫什麼\n（聊天紀錄裡標 (圖) 的行（{label}）這次都沒附，那些圖你沒看到，{tc.EARLIER_SEEN}）",
                         call["prompt"])
        self.assertNotIn("不要講圖裡的東西", call["prompt"])
        self.assertEqual("那牠叫什麼", call["question"])

        old = _msg(OWNER_M, "看這張", 0, mid=101, attachments=[_pic("old")])
        answer = _msg(BOT_M, "是貓", 1, mid=102, kind=discord.MessageType.reply, reference=_reply_to(101))
        await self.say("這張呢", channel=_Channel([old, answer, _msg(OWNER_M, "這張呢", 5, mid=103,
                                                                       attachments=[_pic("new")])]))
        call = self.engine.calls[1]
        self.assertEqual("這張呢 (圖)", call["prompt"])
        self.assertIn(f"聊天紀錄裡其他標 (圖) 的行（{label}）這次沒附，那些圖你沒看到。{tc.EARLIER_SEEN}。", call["image_note"])

    async def test_a_picture_he_pasted_as_a_link_is_his_picture(self):
        """貼成網址的圖算他貼的：收進來、題目那則接 `(圖)`、清單照他貼的寫。"""
        fetched = self.pictures({"p://cat": ["C1", "C2"]})
        gif = _pasted("cat")
        pasted = _msg(OWNER_M, gif.url, 5, embeds=[gif])
        await self.handle(pasted, self.channel(pasted))
        self.assertEqual([], self.slept, "已經有預覽，不等")
        call = self.engine.calls[0]
        self.assertEqual((["C1", "C2"], ["p://cat"]), (call["images"], fetched))
        self.assertEqual(f"{gif.url} (圖)", call["prompt"])
        self.assertTrue(call["image_note"].startswith(f"這次附了 2 張圖，照順序：\n・第 1～2 張：{self.posted(pasted)} 貼的動圖"))

    async def test_the_picture_pasted_in_the_message_he_replies_to_comes_too(self):
        fetched = self.pictures({"p://old": ["OLD"]})
        old = _msg(OWNER_M, "https://cdn.discordapp.com/attachments/1/2/old.png", 0, mid=101,
                   embeds=[_pasted("old", ext="png")])
        channel = _Channel([old, _msg(BOT_M, "是貓", 1, mid=102, kind=discord.MessageType.reply, reference=_reply_to(101)),
                            self._replying("剛剛那隻叫什麼", 6, 101, mid=104)])
        await self.say("剛剛那隻叫什麼", channel=channel)
        call = self.engine.calls[0]
        self.assertEqual((["OLD"], ["p://old"]), (call["images"], fetched))
        self.assertIn("・第 1 張：他回覆的那則（[11/26 16:00] 甲#1111）貼的", call["image_note"])

    async def test_a_picture_on_her_answer_is_not_one_he_posted(self):
        """他回覆她的回答：回答裡的網址長出的圖片嵌入是 bot 的，不收。"""
        fetched = self.pictures({"p://x": ["X"]})
        answer = _msg(BOT_M, "在 https://a.example/x.png", 1, mid=102, kind=discord.MessageType.reply,
                      reference=_reply_to(101), embeds=[_pasted("x", url="https://a.example/x.png", ext="png")])
        channel = _Channel([_msg(OWNER_M, "圖在哪", 0, mid=101), answer, self._replying("這張是什麼", 6, 102, mid=104)])
        await self.say("這張是什麼", channel=channel)
        self.assertEqual((None, []), (self.engine.calls[0]["images"], fetched))

    async def test_his_link_waits_for_its_preview_before_the_thread_is_read(self):
        """他剛貼的網址 Discord 還沒長出預覽：讀串前等它長出來（讀回來的串之後不會再變），那張圖才認得、收得到。
        純文字不等。"""
        fetched = self.pictures({"p://cat": ["C1"]})
        gif = _pasted("cat", ext="png")
        pasted = _msg(OWNER_M, gif.url, 5)
        channel = self.channel(pasted)
        reads = self.rest_reads(channel)
        self.on_sleep = {2: lambda: setattr(pasted, "embeds", [gif])}
        await self.handle(pasted, channel)
        # 每 0.5 秒看一次長出預覽沒；第 2 次睡完才長出來
        self.assertEqual(([0.5, 0.5], [2]), (self.slept, reads), "長出預覽才讀串")
        call = self.engine.calls[0]
        self.assertEqual((["C1"], ["p://cat"]), (call["images"], fetched))
        self.assertEqual(f"{gif.url} (圖)", call["prompt"])

        self.slept.clear()
        plain = _msg(OWNER_M, "今天抽哪個池好", 5)
        channel = self.channel(plain)
        reads = self.rest_reads(channel)
        await self.handle(plain, channel)
        self.assertEqual(([], [0]), (self.slept, reads))

    async def test_a_switch_during_link_preview_applies_to_both_messages(self):
        _enable_gpt(self)
        first = _msg(OWNER_M, "https://a.example/1", 5)
        channel = self.channel(first)

        async def switch_then_post():
            self.store.set_model(THREAD, "gpt-6.2-sol")
            await self.handle(channel._append(_msg(OWNER_M, "換完再問", 6)), channel)

        self.on_sleep = {1: switch_then_post}
        await self.handle(first, channel)
        self.assertEqual([("gpt-6.2-sol", "https://a.example/1\n換完再問")],
                         [(call["model"], call["prompt"]) for call in self.engine.calls])

    async def test_what_he_posts_while_waiting_is_waited_for_too(self):
        """等預覽的時候他又貼了網址：一起等到也長出來才讀串，兩張都收。等的時間幾批共用一個時限（不是每批各等一次），
        時限到了還沒等完的那則這次照樣讀進來、下一輪不再等。"""
        fetched = self.pictures({"p://a": ["A"], "p://b": ["B"]})
        first, second = _pasted("a", ext="png"), _pasted("b", ext="png")

        async def round_with(first_url, second_url, grows):
            """他貼第一則、第一次睡完又貼第二則；`grows`：第幾次睡完哪一則長出預覽。回（睡了幾次, 每次讀串前睡了幾次）。"""
            self.slept.clear()
            m1, m2 = _msg(OWNER_M, first_url, 5), _msg(OWNER_M, second_url, 6)
            channel = self.channel(m1)
            reads = self.rest_reads(channel)

            async def posts_again():
                channel._append(m2)
                await self.handle(m2, channel)      # 正在跑：記下來，不另外跑
            self.on_sleep = {1: posts_again, **{n: (lambda m=(m1, m2)[i], e=embed: setattr(m, "embeds", [e]))
                                                 for n, (i, embed) in grows.items()}}
            await self.handle(m1, channel)
            return len(self.slept), reads

        self.assertEqual((4, [4, 4]), await round_with(first.url, second.url, {2: (0, first), 4: (1, second)}),
                         "第二則也長出預覽才讀串")
        self.assertEqual(["p://b", "p://a"], fetched)
        self.assertEqual(f"{first.url} (圖)\n{second.url} (圖)", self.engine.calls[0]["prompt"])
        # 第一則睡 2 次長出來、第二則一直沒長：第二批只剩 2 秒（睡 4 次）
        self.assertEqual((6, [6, 6]), await round_with(first.url, "https://a.example/2", {2: (0, first)}))
        # 都沒長出來：第一批就用完時限，第二則這次照樣讀進來，下一輪不再等
        self.assertEqual((6, [6, 6]), await round_with("https://a.example/1", "https://a.example/2", {}))

    async def test_the_wait_follows_the_setting(self):
        """等多久照設定：一直沒長出預覽的連結等到 `link_preview_wait_seconds` 就讀串。"""
        self.chat.settings = SponsorSettings(link_preview_wait_seconds=1.0)
        pasted = _msg(OWNER_M, "https://a.example/x", 5)
        channel = self.channel(pasted)
        reads = self.rest_reads(channel)
        await self.handle(pasted, channel)
        self.assertEqual(([0.5, 0.5], [2]), (self.slept, reads))

    async def test_a_link_posted_while_she_answers_is_waited_for_in_the_next_round(self):
        """回答途中他貼了網址、預覽還沒長出來：下一輪讀串前等它。"""
        fetched = self.pictures({"p://b": ["B"]})
        gif = _pasted("b", ext="png")
        self.engine.block = asyncio.Event()
        first = _msg(OWNER_M, "第一句", 5)
        channel = self.channel(first)
        reads = self.rest_reads(channel)
        task = asyncio.create_task(self.handle(first, channel))

        async def asked():
            while not self.engine.calls:       # 第一輪已經讀完串、正在等模型
                await asyncio.sleep(0.01)
        await asyncio.wait_for(asked(), 2)
        later = channel._append(_msg(OWNER_M, gif.url, 0))
        await self.handle(later, channel)
        self.assertEqual([], self.slept, "正在跑：不另外等、不另外讀")
        self.on_sleep = {1: lambda: setattr(later, "embeds", [gif])}
        self.engine.block.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual([0, 1], reads, "第二輪等它長出預覽才讀串")
        self.assertEqual(["p://b"], fetched)
        self.assertEqual(f"{gif.url} (圖)", self.engine.calls[1]["prompt"])

    async def test_someone_elses_link_is_not_waited_for(self):
        """別人在串裡貼網址：不理，不等也不讀串；他的話正在答的時候別人貼的，下一輪也不等。"""
        channel = self.channel(_msg(OWNER_M, "還沒回的", 4))
        reads = self.rest_reads(channel)
        await self.handle(channel._append(_msg(OTHER_M, "https://a.example/x", 5)), channel)
        self.assertEqual(([], []), (self.slept, reads))

        self.engine.block = asyncio.Event()
        first = _msg(OWNER_M, "第一句", 5)
        channel = self.channel(first)
        reads = self.rest_reads(channel)
        task = asyncio.create_task(self.handle(first, channel))

        async def asked():
            while not self.engine.calls:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(asked(), 2)
        await self.handle(channel._append(_msg(OTHER_M, "https://a.example/x", 0)), channel)
        await self.handle(channel._append(_msg(OWNER_M, "第二句", 0)), channel)
        self.engine.block.set()
        await asyncio.wait_for(task, 2)
        self.assertEqual(([], [0, 0]), (self.slept, reads))
        self.assertEqual(["第一句", "第二句"], [call["prompt"] for call in self.engine.calls])

    async def test_a_link_turned_away_while_she_answers_is_not_waited_for(self):
        """正在答的時候功能暫停了、或他沒在加成了：那時他貼的網址回一句暫停或鎖串就結束，之後恢復了他再講一句，
        下一輪讀串前不等那個網址。"""
        for turn_away in ("paused", "not_boosting"):
            with self.subTest(turn_away):
                self.slept.clear()
                self.engine.calls.clear()
                self.engine.block = asyncio.Event()
                first = _msg(OWNER_M, "第一句", 5)
                channel = self.channel(first)
                reads = self.rest_reads(channel)
                task = asyncio.create_task(self.handle(first, channel))

                async def asked():
                    while not self.engine.calls:
                        await asyncio.sleep(0.01)
                await asyncio.wait_for(asked(), 2)
                if turn_away == "paused":
                    self.switch.sponsor_chat_mode = "off"
                else:
                    self.sponsor = False
                await self.handle(channel._append(_msg(OWNER_M, "https://a.example/x", 0)), channel)
                self.switch.sponsor_chat_mode, self.sponsor = "on", True
                await self.handle(channel._append(_msg(OWNER_M, "第二句", 0)), channel)
                self.engine.block.set()
                await asyncio.wait_for(task, 2)
                self.assertEqual(([], [0, 0]), (self.slept, reads))
                self.assertEqual(2, len(self.engine.calls), "第二句照樣回")

    async def test_others_bots_and_unknown_threads_are_ignored(self):
        waiting = self.channel(_msg(OWNER_M, "還沒回的", 4), _msg(OTHER_M, "我也要", 5))
        await self.say("我也要", author=OTHER_M, channel=waiting)
        await self.say("自己講話", author=BOT_M, channel=waiting)
        stranger = self.channel(_msg(OWNER_M, "嗨", 5))
        stranger.id = 999
        await self.say("嗨", channel=stranger)
        mismatched = self.channel(_msg(OWNER_M, "嗨", 5))
        mismatched.guild.id += 1
        await self.say("嗨", channel=mismatched)
        self.engine.decide_output.assert_not_awaited()
        self.assertEqual([], self.engine.calls)

    async def test_paused_gets_one_line_and_no_model(self):
        """暫停中貼一行小字、不叫模型；那句不算回答，開了之後他再講一句，兩句一起回。"""
        self.switch.sponsor_chat_mode = "off"
        channel = await self.say("第一句")
        self.assertEqual([f"-# {tc.PAUSED}"], channel.sent)
        self.assertEqual([], self.engine.calls)
        self.switch.sponsor_chat_mode = "on"
        channel.add(OWNER_M, "第二句")
        await self.say("第二句", channel=channel)
        self.assertEqual(["第一句\n第二句"], [call["prompt"] for call in self.engine.calls])

    async def test_a_round_without_a_result_is_answered_with_the_next_words(self):
        """這一輪沒有結果：貼一行小字（照實說再講一句就接著回），那題不算回過，他再講一句時一起回。"""
        self.engine.results = [None]
        channel = await self.say("第一句")
        self.assertEqual([tc.FAILED], channel.sent)
        self.assertEqual([], self.sent_text)
        self.assertIn("再講一句", tc.FAILED)
        channel.add(OWNER_M, "第二句")
        await self.say("第二句", channel=channel)
        self.assertEqual(["第一句", "第一句\n第二句"], [call["prompt"] for call in self.engine.calls])
        self.assertEqual(["好喔"], self.sent_text)

    async def test_a_passing_failure_keeps_the_question_for_the_next_words(self):
        """暫時的失敗（逾時、連不上、換模型沒做成、後端 5xx、限流與逾時、金鑰權限端點這類設定問題的 4xx、狀態碼不明、
        回應格式異常、未預期的錯誤）：錯誤訊息不當她的回答送，貼一整則小字、不帶回覆，那題不算回過，他再講一句時兩句
        一起回。Claude 沒答、本地接手也暫時失敗的講原因。"""
        cases = [("timeout", None), ("connection", None), ("model_swap", None), ("http_error", "500"),
                 ("http_error", "429"), ("http_error", "408"), ("http_error", "401"), ("http_error", "403"),
                 ("http_error", "404"), ("http_error", None), ("empty_content", None), ("unknown_format", None),
                 ("unknown", None)]
        for takeover in (True, False):
            for kind, detail in cases:
                with self.subTest(takeover=takeover, kind=kind, detail=detail):
                    self.engine.calls.clear()
                    self.sent_text.clear()
                    self.engine.results = [*([_failed("claude_unavailable", reply="")] if takeover else []),
                                           _failed(kind, detail)]
                    channel = await self.say("第一句")
                    self.assertEqual(["claude-opus-5-5", "本地模型"][: 2 if takeover else 1],
                                     [call["model"] for call in self.engine.calls])
                    notice = "-# ⚠️ 線上模型暫時用不了，本地的琇紫也沒回成，再講一句就會接著回。" if takeover else tc.FAILED
                    self.assertEqual([notice], channel.sent)
                    self.assertEqual([{}], channel.send_kwargs, "不帶回覆")
                    self.assertEqual([], self.sent_text, "錯誤訊息不當她的回答送")
                    channel.add(OWNER_M, "第二句")
                    await self.say("第二句", channel=channel)
                    self.assertEqual("第一句\n第二句", self.engine.calls[-1]["prompt"], "那題留到下一輪")
                    self.assertEqual(["好喔"], self.sent_text)

    async def test_a_question_she_cannot_answer_is_settled_so_the_next_words_stand_alone(self):
        """這題本身造成的失敗（想太久、工具呼叫漏成文字、後端回 400／413／422 不收這個請求）：再帶同一題也一樣失敗，
        所以貼一則小字請他換個問法、回覆那題（那題算回過）；他再講一句時題目只有新的那句，那行去掉小字記號接在那題後面
        進前文。本地接手的講原因。"""
        cases = [("length", None, "想太久"), ("tool_text", None, "查到一半"), ("http_error", "400", "沒答出來"),
                 ("http_error", "413", "沒答出來"), ("http_error", "422", "沒答出來")]
        for takeover in (False, True):
            for kind, detail, what in cases:
                with self.subTest(takeover=takeover, kind=kind, detail=detail):
                    self.engine.calls.clear()
                    self.sent_text.clear()
                    self.engine.results = [*([_failed("claude_unavailable", reply="")] if takeover else []),
                                           _failed(kind, detail)]
                    channel = self.channel(_msg(OWNER_M, "第一句", 5))
                    first = channel.history_msgs[-1]
                    await self.say("第一句", channel=channel)
                    self.assertEqual(1, len(channel.sent))
                    line = channel.sent[0]
                    self.assertTrue(line.startswith("-# ⚠️ ") and "\n" not in line, "一整則小字")
                    self.assertIn(what, line)
                    self.assertIn("換個問法", line)
                    self.assertEqual(takeover, line.startswith("-# ⚠️ 線上模型暫時用不了，本地的琇紫"), "本地接手的講原因")
                    reference = channel.send_kwargs[0]["reference"]
                    self.assertEqual((first.id, True), (reference.message_id, reference.fail_if_not_exists), "回覆那題")
                    self.assertFalse(channel.send_kwargs[0]["allowed_mentions"].replied_user, "不 @ 他")
                    self.assertEqual([], self.sent_text, "錯誤訊息不當她的回答送")
                    channel.add(OWNER_M, "第二句")
                    await self.say("第二句", channel=channel)
                    call = self.engine.calls[-1]
                    self.assertEqual("第二句", call["prompt"], "答不出來的那題不再帶")
                    self.assertTrue(call["chat_context"][-2].endswith("甲#1111: 第一句"), "那題算回過、留在前文")
                    self.assertTrue(call["chat_context"][-1].endswith(f"琇紫#5555: {line.removeprefix('-# ')}"),
                                    "那行去掉小字記號當成她的一句：模型知道那題沒答出來")
                    self.assertEqual(["好喔"], self.sent_text)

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

    async def test_the_thread_switches_providers_only_when_asked_and_keeps_context(self):
        _enable_gpt(self)
        self.switch.claude_mode = "off"
        self.switch.claude_document_mode = "on"
        await self.say()
        self.assertEqual(["本地模型"], [c["model"] for c in self.engine.calls])
        self.assertIn("第一則", self.sent_text[0])
        self.assertFalse(self.engine.tools_asked[0]["allow_paid_web"])
        self.assertEqual("claude-opus-5-5", self.store.get(THREAD).model)

        self.store.set_model(THREAD, "gpt-6.2-sol")
        await self.say()
        call, tools = self.engine.calls[-1], self.engine.tools_asked[-1]
        self.assertEqual("gpt-6.2-sol", call["model"])
        self.assertIn("上次的回答", str(call["chat_context"]))
        self.assertEqual(str(OWNER), call["claude"].charge.user_id)
        self.assertTrue(tools["hermes"])
        self.assertNotIn("documents", tools)

    async def test_thread_web_fallback_charges_the_same_provider_owner_and_thread(self):
        """串走真的工具授權與組裝，檢查給搜尋端的帳。另一家接手備援或本地接手回答都不能跨家扣錢。"""
        from commands import llm_commands as lc
        _enable_gpt(self)
        self.store.set_model(THREAD, "gpt-6.3-astra")
        self.switch.askai_web_search_mode, self.switch.askai_intel_search_mode = "tool", "off"
        self.switch.askai_chat_search_mode = "off"
        self.engine.askai_tools = lc.LLMCommands.__new__(lc.LLMCommands).askai_tools
        self.enterContext(mock.patch.object(lc.switches, "current", return_value=self.switch))
        self.enterContext(mock.patch.object(lc, "_tool_audience", return_value="sponsor"))
        search = self.enterContext(mock.patch.object(lc, "remote_web_search"))
        charge = Charge(SPONSOR, "web_fallback", user_id=str(OWNER), ref=str(THREAD), provider="openai")
        for claude, fallback in (("off", "on"), ("off", "record"), ("off", "off"), ("on", "on")):
            with self.subTest(claude=claude, fallback=fallback):
                search.reset_mock()
                self.switch.claude_mode, self.switch.claude_web_fallback_mode = claude, fallback
                await self.say()
                if claude == "off" and fallback != "off":
                    search.assert_called_once_with(charge)
                else:
                    search.assert_called_once_with()
        self.switch.claude_mode = "off"
        search.reset_mock()
        self.engine.results = [_failed("claude_unavailable", "credit")]
        await self.say()
        self.assertEqual([mock.call(charge), mock.call()], search.call_args_list)

    async def test_the_same_model_series_upgrades_once_and_says_so(self):
        self.store.set_model(THREAD, "claude-sonnet-5")
        await self.say()
        self.assertEqual("claude-sonnet-5-5", self.store.get(THREAD).model)
        self.assertIn("Sonnet 5.5", self.sent_text[0])
        await self.say()
        self.assertEqual(["claude-sonnet-5-5"] * 2, [c["model"] for c in self.engine.calls])
        self.assertEqual("好喔", self.sent_text[1])

    async def test_when_claude_cannot_answer_the_local_model_takes_over_without_the_local_only_layer(self):
        self.engine.results = [GenerateReplyResult(reply="", prompt_record_log="", messages_sent=[], error_kind="claude_quota",
                                                   error_detail="user")]
        await self.say()
        self.assertEqual(["claude-opus-5-5", "本地模型"], [c["model"] for c in self.engine.calls])
        self.assertIsNone(self.engine.calls[1]["claude"])
        self.assertEqual([False, False], [s["local_layer"] for s in self.systems], "本地接手也不帶那段尺度")
        self.assertEqual(["好喔\n-# 你這期的乾爹額度不夠，這次由本地的琇紫接手。"], self.sent_text)

    async def test_a_refusal_stands(self):
        self.engine.results = [GenerateReplyResult(reply="⚠️ 這題被擋下了", prompt_record_log="", messages_sent=[],
                                                   error_kind="claude_refusal")]
        channel = await self.say()
        self.assertEqual(1, len(self.engine.calls))
        self.assertEqual(["⚠️ 這題被擋下了"], self.sent_text)
        self.assertEqual([], tc.split_history(channel.history_msgs, owner_id=OWNER, bot_id=BOT)[1], "擋下照舊算回過")

    async def test_copied_anchors_in_the_answer_keep_only_the_name(self):
        """模型照抄的「名字#尾碼」（含 bot 自己的）只留名字；來源網址與拒絕訊息故意放同樣的尾碼，那兩處不動。"""
        self.enterContext(mock.patch.object(person_anchor, "_extended", {}))   # 別的測試的撞號名單不帶進來
        channel = self.channel(_msg(OWNER_M, "今天抽哪個池好", 5))
        channel.guild.members = [OWNER_M, OTHER_M, _person(3333, "這位")]
        # 這裡的換字形只換「这」：模型把繁體名字寫成簡體再照抄尾碼，先換字形才對得上名單裡的原名
        self.engine.results = [GenerateReplyResult(reply="@乙#2222 跟琇紫#5555、这位#3333 都說抽限定", prompt_record_log="",
                                                   messages_sent=[])]
        self.engine.web_calls = [{"fallback_source": "claude", "fallback_urls": ["https://a.example/乙#2222"]}]
        await self.say(channel=channel)
        self.assertEqual(["乙 跟琇紫、這位 都說抽限定\n-# 來源：<https://a.example/乙#2222>"], self.sent_text)

        self.engine.web_calls = []
        self.engine.results = [GenerateReplyResult(reply="⚠️ 乙#2222 這題被擋下了", prompt_record_log="", messages_sent=[],
                                                   error_kind="claude_refusal")]
        channel.add(OWNER_M, "再問一次")
        await self.say("再問一次", channel=channel)
        self.assertEqual("⚠️ 乙#2222 這題被擋下了", self.sent_text[-1])

    async def test_the_owners_own_notices_and_the_sources_are_added(self):
        self.during_call = lambda kwargs: kwargs["claude"] and kwargs["claude"].notices.extend(
            [Notice(f"user:{OWNER}", 0.8, 8.0, 10.0), Notice("pool", 0.8, 80.0, 100.0)])
        self.engine.web_calls = [{"fallback_source": "claude", "fallback_urls": ["https://a.example"]}]
        await self.say()
        # 只附本人的門檻：這期總額（pool）的不給乾爹看
        self.assertEqual(["好喔\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。\n-# 來源：<https://a.example>"], self.sent_text)

    async def test_the_claude_attempts_own_notices_stay_when_the_local_model_answers(self):
        self.engine.results = [_failed("claude_quota", "pool", reply="")]
        self.during_call = lambda kwargs: kwargs["claude"] and kwargs["claude"].notices.extend(
            [Notice(f"user:{OWNER}", 0.8, 8.0, 10.0), Notice("pool", 1.0, 100.2, 100.0)])
        await self.say()
        self.assertEqual(["claude-opus-5-5", "本地模型"], [c["model"] for c in self.engine.calls])
        self.assertEqual([f"好喔\n-# {tc.REASON_POOL_QUOTA}，這次由本地的琇紫接手。"
                          "\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。"], self.sent_text,
                         "Claude 那次新跨過的本人門檻：本地接手的回答後面照樣講；總池的通知群主")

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
                self.assertEqual(([tc.QUEUED, "好喔"], [tc.QUEUED]), (channel.sent, channel.deleted))
                self.assertEqual(["好喔"], self.sent_text, "回答照送一次")
                self.assertNotIn(tc.QUEUED, [m.content for m in channel.history_msgs], "串裡不留排隊中")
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
        await asyncio.wait_for(self.engine.late, 2)
        self.assertEqual((["好喔", tc.QUEUED], [tc.QUEUED]), (channel.sent, channel.deleted))

    async def test_messages_during_a_reply_are_answered_in_the_next_round(self):
        """他講第一句 → 開始答 → 又講第二句 → 回答貼出（時間在第二句之後）：下一輪回第二句，第一句不重答。"""
        self.engine.block = asyncio.Event()
        channel = self.channel(_msg(OWNER_M, "第一句", 5))
        first = asyncio.create_task(self.say("第一句", channel=channel))

        async def asked():
            while not self.engine.calls:       # 第一輪已經讀完串、正在等模型
                await asyncio.sleep(0.01)
        await asyncio.wait_for(asked(), 2)     # 第一輪沒叫到模型就逾時轉紅，不卡住
        channel.add(OWNER_M, "第二句")
        await self.say("第二句", channel=channel)      # 正在跑：不另外跑
        self.assertEqual(1, len(self.engine.calls))
        self.engine.block.set()
        await asyncio.wait_for(first, 2)       # 跑完一輪停不下來就逾時轉紅，不卡住
        self.assertEqual(["第一句", "第二句"], [call["prompt"] for call in self.engine.calls],
                         "跑完再讀一次串，途中講的那句下一輪回")
        self.assertTrue(self.engine.calls[1]["chat_context"][-1].endswith("琇紫#5555: 好喔"), "上一輪的回答在前文裡")
        self.assertEqual(["好喔", "好喔"], channel.sent)
        await self.say("第二句", channel=channel)
        self.assertEqual(2, len(self.engine.calls), "都回過了：同一則再進來不重答")

    async def test_when_the_message_she_replies_to_is_deleted_she_replies_to_one_still_there(self):
        """回答途中他刪掉要回的那則、又講了一句：不改成不帶回覆（那樣新的那句會被算成回過），改回覆這一輪還在的最新一則；
        這一輪的都不在就回覆讀到的最後一則回答；連它也不在才不帶回覆。Discord 說那則不在有兩種講法（表單錯誤落在
        message_reference、10008 Unknown Message），都要認得。"""
        self.enterContext(mock.patch.object(tc, "send_model_text", REAL_SEND_MODEL_TEXT))
        cases = {"剩第一句": lambda first, second, last: [second],
                 "這一輪的都不在": lambda first, second, last: [first, second],
                 "連回答也不在": lambda first, second, last: [first, second, last]}
        errors = {"表單錯誤": _reply_gone, "Unknown Message": lambda: _discord_error(404, 10008, "Unknown Message")}
        for (case, gone), (error_name, error) in itertools.product(cases.items(), errors.items()):
            with self.subTest(case=case, error=error_name):
                self.engine.results = [GenerateReplyResult(reply="長" * 2500, prompt_record_log="", messages_sent=[])]
                channel = self.channel(_msg(OWNER_M, "第一句", 5), _msg(OWNER_M, "第二句", 6))
                channel.gone = error
                last, first, second = channel.history_msgs[1], channel.history_msgs[2], channel.history_msgs[3]

                def meanwhile(_kwargs, channel=channel, removed=gone(first, second, last)):
                    channel.remove(*removed)
                    channel.add(OWNER_M, "回答途中講的")
                self.during_call = meanwhile
                expected = {"剩第一句": first.id, "這一輪的都不在": last.id, "連回答也不在": None}[case]
                if expected is None:
                    with self.assertLogs(tc.logger, "WARNING"):
                        await self.say("第二句", channel=channel)
                else:
                    await self.say("第二句", channel=channel)
                self.assertEqual(2, len(channel.send_kwargs), "兩段都送出")
                references = [kwargs.get("reference") for kwargs in channel.send_kwargs]
                self.assertEqual([expected, expected], [ref.message_id if ref else None for ref in references])
                pending = [m.content for m in tc.split_history(channel.history_msgs, owner_id=OWNER, bot_id=BOT)[1]]
                if expected is None:
                    self.assertEqual([], pending, "沒有回覆指向：算回了之前全部（已知的限制，只剩這條路時才走）")
                    continue
                self.assertEqual([True, True], [ref.fail_if_not_exists for ref in references])
                self.assertEqual(["回答途中講的"], pending, "回答途中講的還沒回")

    async def test_a_first_question_retyped_while_she_answers_is_answered_next(self):
        """新串的第一句在回答途中被刪掉重打：要回的那則不在、也還沒有回答，退回回覆這一輪讀到的 bot 講過的那則（責任聲明，
        擁有者刪不掉）；系統訊息（bot 把他加進串）不能回覆，不選它。重打的那句比它新，下一輪接著回，不被算成回過。"""
        self.enterContext(mock.patch.object(tc, "send_model_text", REAL_SEND_MODEL_TEXT))
        disclaimer = _msg(BOT_M, "", 0, components=["模型選單"])
        channel = _Channel([disclaimer, _msg(BOT_M, "", 1, kind=discord.MessageType.recipient_add),
                            _msg(OWNER_M, "第一句打錯", 5)])
        typo = channel.history_msgs[-1]

        def meanwhile(_kwargs):
            channel.remove(typo)
            channel.add(OWNER_M, "第一句")
        self.during_call = meanwhile
        await self.say("第一句打錯", channel=channel)
        reference = channel.send_kwargs[0]["reference"]
        self.assertEqual((disclaimer.id, True), (reference.message_id, reference.fail_if_not_exists),
                         "回覆責任聲明（還在、比重打的那句舊），不回系統訊息、不改成不帶回覆")
        self.assertEqual(["第一句"], [m.content for m in tc.split_history(
            channel.history_msgs, owner_id=OWNER, bot_id=BOT)[1]], "重打的那句沒被吞掉")
        self.during_call = None
        await self.say("第一句", channel=channel)
        self.assertEqual(["第一句打錯", "第一句"], [call["prompt"] for call in self.engine.calls], "下一輪回重打的那句")

    async def test_each_part_needs_the_message_it_replies_to(self):
        """切段的後面幾段也要求被回的那則還在：送到一半那則被刪了，照同一份退路往下找（從前一段指的那則接著找）；
        回答途中講的照樣下一輪回。"""
        self.enterContext(mock.patch.object(tc, "send_model_text", REAL_SEND_MODEL_TEXT))
        self.engine.results = [GenerateReplyResult(reply="長" * 2500, prompt_record_log="", messages_sent=[])]
        channel = self.channel(_msg(OWNER_M, "第一句", 5), _msg(OWNER_M, "第二句", 6))
        first, second = channel.history_msgs[2], channel.history_msgs[3]

        def first_part_out(posted):
            channel.after_send = None
            channel.remove(second)
            channel.add(OWNER_M, "送到一半時講的")
        channel.after_send = first_part_out
        await self.say("第二句", channel=channel)
        references = [kwargs["reference"] for kwargs in channel.send_kwargs]
        self.assertEqual([(second.id, True), (first.id, True)],
                         [(ref.message_id, ref.fail_if_not_exists) for ref in references],
                         "第二段要回的那則不在了：改回覆下一則還在的，不帶著不在的那則照送")
        self.assertEqual([second.id], channel.refused)
        self.assertEqual(["送到一半時講的"], [m.content for m in tc.split_history(
            channel.history_msgs, owner_id=OWNER, bot_id=BOT)[1]])

    async def test_an_error_in_the_middle_of_a_round_posts_one_line_and_keeps_the_question(self):
        """一輪途中丟例外（工具輪、讀串、送出時 Discord 5xx、要回覆的那則以外的送出錯誤）：記 ERROR、貼一行沒回成（不帶回覆），
        那題留到下一輪，他再講一句時兩句一起回。"""
        def broken_model(_kwargs):
            raise RuntimeError("Hermes 的工作炸了")

        unavailable = _discord_error(503, 0, "Service Unavailable")
        not_the_reply = _discord_error(400, 50035, "Invalid Form Body", {"content": {"_errors": [
            {"code": "BASE_TYPE_MAX_LENGTH", "message": "Must be 2000 or fewer in length."}]}})
        setups = {
            "工具輪": lambda channel: setattr(self, "during_call", broken_model),
            "讀串": lambda channel: setattr(channel, "fail_history", unavailable),
            "送出": lambda channel: setattr(channel, "fail_send", lambda content: unavailable if content == "好喔" else None),
            "送出的表單錯誤": lambda channel: setattr(channel, "fail_send",
                                               lambda content: not_the_reply if content == "好喔" else None),
        }
        for case, setup in setups.items():
            with self.subTest(case=case):
                self.engine.calls.clear()
                self.sent_text.clear()
                self.during_call = None
                channel = self.channel(_msg(OWNER_M, "第一句", 5))
                setup(channel)
                with self.assertLogs(tc.logger, "ERROR"):
                    await self.say("第一句", channel=channel)
                self.assertEqual(([tc.FAILED], [{}]), (channel.sent, channel.send_kwargs), "貼一行沒回成、不帶回覆")
                self.assertLessEqual(channel.tried.count("好喔"), 1, "不是回覆的那則不在：不換別則回、不重送")
                self.during_call = channel.fail_send = channel.fail_history = None
                channel.add(OWNER_M, "第二句")
                await self.say("第二句", channel=channel)
                self.assertEqual("第一句\n第二句", self.engine.calls[-1]["prompt"], "那題留到下一輪")

    async def test_a_round_that_fails_after_an_answered_round_still_says_so(self):
        """第一輪答完、途中他又講話，第二輪出錯：上一輪送出過不算這一輪送出過，照樣貼沒回成（那題留到下一輪）。"""
        self.engine.block = asyncio.Event()
        channel = self.channel(_msg(OWNER_M, "第一句", 5))
        first = asyncio.create_task(self.say("第一句", channel=channel))

        async def asked():
            while not self.engine.calls:
                await asyncio.sleep(0.01)
        await asyncio.wait_for(asked(), 2)
        channel.add(OWNER_M, "第二句")
        await self.say("第二句", channel=channel)

        def second_round_breaks(_kwargs):
            if len(self.engine.calls) == 2:
                raise RuntimeError("第二輪炸了")
        self.during_call = second_round_breaks
        with self.assertLogs(tc.logger, "ERROR"):
            self.engine.block.set()
            await asyncio.wait_for(first, 2)
        self.assertEqual(["第一句", "第二句"], [call["prompt"] for call in self.engine.calls])
        self.assertEqual(["好喔", tc.FAILED], channel.sent, "第二輪沒回成也要講")

    async def test_an_error_after_the_answer_went_out_posts_nothing_more(self):
        """回答整個送出之後才出錯（封存多開的串時炸了）：記 ERROR，不再貼沒回成（題目已經回過）；沒回成那行也貼不出去時
        只記 log，不往外丟。"""
        async def broken_archive(*_args, **_kwargs):
            raise RuntimeError("封存炸了")
        self.enterContext(mock.patch.object(tc, "archive_extra_threads", broken_archive))
        with self.assertLogs(tc.logger, "ERROR"):
            channel = await self.say("第一句")
        self.assertEqual(["好喔"], channel.sent)
        unavailable = _discord_error(503, 0, "Service Unavailable")
        dead = self.channel(_msg(OWNER_M, "第一句", 5))
        dead.fail_send = lambda content: unavailable
        with self.assertLogs(tc.logger, "WARNING") as logs:
            await self.say("第一句", channel=dead)
        self.assertEqual([], dead.sent)
        self.assertTrue(any("貼不出去" in line for line in logs.output))


def _order(thread_id=THREAD, targets=(), formats=("docx",)):
    """一張做檔單（服務開的那種）；做檔本身在 test_claude_documents 測。"""
    return DocOrder(order_id="doc-1", feature="sponsor_chat",
                    charge=Charge(SPONSOR, DOCUMENT_FEATURE, user_id=str(OWNER), ref=str(thread_id)), thread_id=thread_id,
                    formats=tuple(formats), reply_targets=list(targets), config=ClaudeDocuments())


class DocumentRoundTests(unittest.IsolatedAsyncioTestCase):
    """用固定分類結果驗乾爹串只用本人本次的要求和附圖。補地點只接追問送達後的下一則，避免聊天誤扣款。"""

    _send, _archive, handle = ThreadChatTests._send, ThreadChatTests._archive, ThreadChatTests.handle
    say = ThreadChatTests.say

    async def asyncSetUp(self):
        from commands import llm_commands as lc

        self.enterContext(mock.patch.object(lc, "note_foreground_activity"))
        await ThreadChatTests.asyncSetUp(self)
        self.switch.claude_document_mode = "on"
        self.decisions = {
            self.WEATHER: _decision("clarify", check="place"),
            **{f"{self.WEATHER}\n地點：{city}": _decision("xlsx", search=True)
               for city in ("台北市", "高雄市", "台中市", "新竹市")},
            "幫我做一份鳴潮社群活動 Word": _decision("docx"),
            "幫我做一份鳴潮活動 Word": _decision("docx"),
            "幫我畫一張星空下的城市": _decision("image", encoding="png"),
            "幫我畫一張星空下的城市，輸出 JPG": _decision("image", encoding="jpeg"),
            "幫我把這張圖的背景改成雪山": _decision("edit", encoding="png"),
            "把這張圖改成水彩風格": _decision("edit", encoding="png"),
            "參考這張": _decision("clarify", check="change"),
            "幫我做一份社群活動預算 Excel": _decision("xlsx"),
        }
        self.local = self.engine.llm_service.chat_with_tools = mock.AsyncMock(side_effect=self.classify)
        self.jobs = _FakeChatJobs()
        cog = lc.LLMCommands.__new__(lc.LLMCommands)
        cog.llm_service = self.engine.llm_service
        cog._chat_jobs = lambda: self.jobs
        self.enterContext(mock.patch.object(lc, "is_sponsor", lambda member: self.sponsor and member.id == OWNER))
        bridge = sc._Engine(SimpleNamespace(get_cog=lambda name: cog))
        self.engine.decide_output.side_effect = bridge.decide_output
        self.engine.pick_reference = bridge.pick_reference
        self.engine.create_output = mock.AsyncMock()
        self.knowledge = self.enterContext(mock.patch.object(self.chat, "_knowledge", return_value=None))

    def classify(self, *, messages, **kwargs):
        payload = json.loads(messages[1]["content"])
        question = payload["question"]
        prior = payload.get("pending_place_request")
        key = f"{prior}\n地點：{question}" if prior else question
        fields = self.decisions.get(key, _decision("chat")).model_dump()
        if "subject" in kwargs["response_format"]["json_schema"]["schema"]["properties"]:
            fields["subject"] = "藍鵲"
        if prior:
            fields["resume"] = key in self.decisions
        return SimpleNamespace(content=json.dumps(fields), finish_reason="stop", usage={}, tool_calls=[])

    def channel(self, *extra):
        channel = ThreadChatTests.channel(self, *extra)
        channel.guild.get_member = lambda uid: OWNER_M if uid == OWNER else None
        channel.permissions_for = lambda member: SimpleNamespace(attach_files=True)
        return channel

    def select_gpt(self):
        _enable_gpt(self)
        self.store.set_model(THREAD, "gpt-6.2-sol")

    WEATHER = "抓今天天氣變化做成excel"

    async def ask_location(self):
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已收到")
        channel = await self.say(self.WEATHER)
        self.assertEqual(1, len(channel.sent))
        self.assertIn("地點", channel.sent[0])
        self.assertIn("5 分鐘", channel.sent[0])
        self.assertIn("額度", channel.sent[0])
        self.engine.create_output.assert_not_awaited()
        return channel

    async def test_the_next_city_resumes_only_the_weather_document_once(self):
        self.select_gpt()
        channel = await self.ask_location()
        answer = channel.add(OWNER_M, "台北市")
        await self.handle(answer, channel)
        await self.handle(answer, channel)
        self.assertEqual(2, self.engine.decide_output.await_count)
        prior = self.engine.decide_output.await_args.kwargs["prior"]
        self.assertIsNotNone(prior)
        self.assertEqual((self.WEATHER, "gpt-6.2-sol", True), (prior.question, prior.model, prior.needs_location))
        self.engine.create_output.assert_awaited_once()
        call = self.engine.create_output.await_args
        plan = call.args[0]
        self.assertEqual((self.WEATHER + "\n地點：台北市", "xlsx", "gpt-6.2-sol"), (plan.question, plan.fmt, plan.model))
        self.assertTrue(plan.needs_search)
        self.assertEqual(answer.id, channel.send_kwargs[-1]["reference"].message_id)
        self.assertEqual(([], [], []), (self.engine.calls, self.engine.tools_asked, self.rag_calls))
        self.knowledge.assert_not_awaited()
        await self.handle(channel.add(OWNER_M, "高雄市"), channel)
        self.engine.create_output.assert_awaited_once()
        self.assertEqual(["高雄市"], [call["prompt"] for call in self.engine.calls])

    async def test_another_thread_or_member_cannot_answer_the_location_question(self):
        channel = await self.ask_location()
        await self.handle(channel.add(OTHER_M, "台中市"), channel)
        other = self.channel()
        other.id = THREAD + 1
        self.store.add(ss.SponsorThread(other.id, 9, OWNER, "claude-opus-5-5", NOW, NOW))
        await self.handle(other.add(OWNER_M, "新竹市"), other)
        self.engine.create_output.assert_not_awaited()
        await self.handle(channel.add(OWNER_M, "台北市"), channel)
        self.engine.create_output.assert_awaited_once()
        plan = self.engine.create_output.await_args.args[0]
        self.assertEqual(("claude-opus-5-5", self.WEATHER + "\n地點：台北市"), (plan.model, plan.question))

    async def test_only_an_immediate_plain_city_on_the_same_model_can_continue(self):
        ThreadChatTests.pictures(self, {"p://圖": ["圖"]})
        _enable_gpt(self)
        for case in ("改問別題", "好的", "謝謝", "另附圖片", "引用訊息", "同輪併入其他問題", "過期", "暫停後恢復", "重啟"):
            with self.subTest(case):
                self.engine.create_output.reset_mock()
                self.engine.calls.clear()
                clock = mock.Mock(return_value=0)
                self.chat._locations = tc.outputs.LocationQuestions(clock=clock)
                channel = await self.ask_location()
                if case in ("改問別題", "好的", "謝謝"):
                    text = "台北市有什麼景點？" if case == "改問別題" else case
                    await self.handle(channel.add(OWNER_M, text), channel)
                    self.assertEqual([text], [call["prompt"] for call in self.engine.calls])
                elif case == "另附圖片":
                    await self.handle(channel._append(_msg(OWNER_M, "台北市", 5, attachments=[_pic("圖")])), channel)
                    self.assertIsNone(self.engine.decide_output.await_args.kwargs["prior"])
                elif case == "引用訊息":
                    answer = _msg(OWNER_M, "台北市", 5, kind=discord.MessageType.reply, reference=_reply_to(1001))
                    await self.handle(channel._append(answer), channel)
                    self.assertIsNone(self.engine.decide_output.await_args.kwargs["prior"])
                elif case == "同輪併入其他問題":
                    channel.add(OWNER_M, "換個話題")
                elif case == "重啟":
                    self.chat = tc.ThreadChat(self.engine, client=None, store=self.store, now=lambda: NOW)
                    self.enterContext(mock.patch.object(self.chat, "_knowledge", return_value=None))
                elif case == "過期":
                    clock.return_value = 301
                else:
                    with mock.patch.object(self.switch, "sponsor_chat_mode", "off"):
                        await self.handle(channel.add(OWNER_M, "台北市"), channel)
                await self.handle(channel.add(OWNER_M, "高雄市"), channel)
                self.assertIsNone(self.engine.decide_output.await_args.kwargs["prior"])
                self.engine.create_output.assert_not_awaited()

    async def test_a_city_is_not_forwarded_if_the_original_model_changed_or_was_disabled(self):
        _enable_gpt(self)
        for case in ("換成 GPT", "停用 Claude"):
            with self.subTest(case):
                self.engine.create_output.reset_mock()
                self.engine.calls.clear()
                self.engine.tools_asked.clear()
                self.store.set_model(THREAD, "claude-opus-5-5")
                channel = await self.ask_location()
                if case == "換成 GPT":
                    self.store.set_model(THREAD, "gpt-6.2-sol")
                else:
                    self.switch.claude_mode = "off"
                self.local.reset_mock()
                await self.handle(channel.add(OWNER_M, "台北市"), channel)
                self.local.assert_not_awaited()
                self.assertEqual([], self.jobs.specs)
                self.engine.create_output.assert_not_awaited()
                self.assertEqual(([], []), (self.engine.calls, self.engine.tools_asked))
                self.assertIn("模型", channel.sent[-1])

    async def test_a_question_not_delivered_or_without_a_model_does_not_wait_for_a_city(self):
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已收到")
        with mock.patch.object(self.switch, "claude_mode", "off"):
            channel = await self.say(self.WEATHER)
            self.assertEqual([tc.outputs.CHOOSE_MODEL], channel.sent)
        await self.handle(channel.add(OWNER_M, "台北市"), channel)
        self.engine.create_output.assert_not_awaited()
        channel = self.channel()
        channel.fail_send = lambda text: None if text == tc.FAILED else _discord_error(503, 0, "Unavailable")
        question = channel.add(OWNER_M, self.WEATHER)
        with self.assertLogs(tc.logger, "ERROR"):
            await self.handle(question, channel)
        channel.remove(question)
        channel.fail_send = None
        await self.handle(channel.add(OWNER_M, "台北市"), channel)
        self.engine.create_output.assert_not_awaited()

    async def test_a_city_sent_before_the_prompt_is_visible_is_not_confirmation(self):
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已收到")
        channel = self.channel()
        send = channel.send

        async def during_prompt(*args, **kwargs):
            channel.send = send
            await self.handle(channel.add(OWNER_M, "台北市"), channel)
            return await send(*args, **kwargs)

        channel.send = during_prompt
        await self.handle(channel.add(OWNER_M, self.WEATHER), channel)
        self.engine.create_output.assert_not_awaited()
        self.assertEqual(["台北市"], [call["prompt"] for call in self.engine.calls])

    async def test_a_delayed_event_from_before_the_prompt_cannot_confirm_payment(self):
        channel = await self.ask_location()
        prompt = channel.history_msgs[-1]
        earlier = _msg(OWNER_M, "台北市", 5, mid=prompt.id)
        prompt.id += 1
        channel.last_id = prompt.id
        channel.history_msgs.insert(-1, earlier)
        await self.handle(earlier, channel)
        self.assertIsNone(self.engine.decide_output.await_args.kwargs["prior"])
        self.engine.create_output.assert_not_awaited()

    async def test_missing_details_are_not_a_request_to_combine_the_next_message(self):
        channel = await self.say("參考這張")
        self.assertIn("完整需求", channel.sent[0])
        await self.handle(channel.add(OWNER_M, "台北市"), channel)
        self.assertIsNone(self.engine.decide_output.await_args.kwargs["prior"])
        self.engine.create_output.assert_not_awaited()
        self.assertEqual(["台北市"], [call["prompt"] for call in self.engine.calls])

    async def test_online_decision_cost_is_a_notice_and_cannot_settle_the_question(self):
        """代判和回答分開記。代判只拿到這一則，費用不能算已回答，也不進下一輪的聊天紀錄。"""
        self.select_gpt()
        self.local.side_effect = ConnectionError
        self.jobs.result = JobResult("j", "completed", output=_decision("chat").model_dump_json(),
                                     estimate_usd=0.01, spent_usd=0.0042)
        with mock.patch.object(sc.askai_documents, "gpu_choice", return_value="online") as choose:
            channel = await self.say("今天吃什麼")
        choose.assert_awaited_once()
        self.assertTrue(choose.await_args.kwargs["private_thread"])
        self.assertEqual((channel.guild.id, channel.id, OWNER), choose.await_args.kwargs["scope"])
        self.assertEqual("gpt-6.2-sol", choose.await_args.kwargs["model"])
        (spec,) = self.jobs.specs
        self.assertEqual(("gpt-6.2-sol", "sponsor_chat", str(OWNER), str(THREAD)),
                         (spec.model, spec.charge.feature, spec.charge.user_id, spec.charge.ref))
        self.assertEqual({"question": "今天吃什麼", "attachments": []}, json.loads(spec.input))
        self.assertEqual(frozenset(), spec.allowed_tools)
        self.assertTrue(spec.single_request)
        self.assertFalse(spec.log_queries)
        self.assertTrue(await spec.authorize())
        with mock.patch.object(self, "sponsor", False):
            self.assertFalse(await spec.authorize())
        self.assertEqual(2, len(channel.sent))
        self.assertIn("0.0042", channel.sent[0])
        self.assertNotIn("reference", channel.send_kwargs[0])
        self.assertEqual(discord.AllowedMentions.none().to_dict(), channel.send_kwargs[0]["allowed_mentions"].to_dict())
        lines, pending = tc.split_history(channel.history_msgs[:-1], owner_id=OWNER, bot_id=BOT)
        self.assertEqual(["今天吃什麼"], [message.content for message in pending])
        self.assertNotIn("0.0042", str(lines))
        self.assertEqual("好喔", channel.sent[-1])
        self.engine.create_output.assert_not_awaited()

    async def test_model_change_during_local_classification_stops_fallback_and_delivery(self):
        self.select_gpt()

        def unavailable(**kwargs):
            self.store.set_model(THREAD, "claude-opus-5-5")
            raise ConnectionError

        self.local.side_effect = unavailable
        channel = await self.say("幫我畫一張星空下的城市")
        self.assertIn("模型", channel.sent[0])
        self.assertEqual(([], []), (self.jobs.specs, self.engine.calls))
        self.engine.create_output.assert_not_awaited()

    async def test_deleting_a_message_during_an_extended_wait_stops_both_chat_and_creation(self):
        self.select_gpt()
        for text in ("今天吃什麼", "幫我畫一張星空下的城市"):
            original = _msg(OWNER_M, text, 5)
            channel = self.channel(original)
            started = False

            def after_wait(**kwargs):
                nonlocal started
                if not started:
                    started = True
                    raise TimeoutError
                if original in channel.history_msgs:
                    channel.remove(original)
                return self.classify(**kwargs)

            self.local.side_effect = after_wait
            with mock.patch.object(sc.askai_documents, "gpu_choice", return_value="wait") as prompt:
                await self.handle(original, channel)
            prompt.assert_awaited_once()
            self.assertIn("變更", channel.sent[-1])
            self.assertFalse(self.jobs.specs)
            self.assertFalse(self.engine.calls)
            self.engine.create_output.assert_not_awaited()

    async def test_thread_cancel_does_not_fall_through_to_chat_or_replay(self):
        self.select_gpt()
        self.local.side_effect = TimeoutError()
        original = _msg(OWNER_M, "幫我畫一張星空下的城市", 5)
        channel = self.channel(original)
        with mock.patch.object(sc.askai_documents, "gpu_choice", return_value="cancel") as prompt:
            await self.handle(original, channel)
            await self.handle(original, channel)
        prompt.assert_awaited_once()
        self.assertIn("取消", channel.sent[-1])
        self.assertFalse(self.jobs.specs)
        self.assertFalse(self.engine.calls)
        self.engine.create_output.assert_not_awaited()

    async def open_order(self, plan, *, docs: DocumentRound, authorize, **kwargs):
        self.assertTrue(await authorize())
        docs.add(_order(docs.thread_id, docs.reply_targets, (plan.fmt,)))
        return tc.outputs.OutputDelivery(public="Word 做好後會貼在下面")

    async def test_claude_order_goes_to_the_existing_desk_after_the_reply(self):
        self.engine.create_output.side_effect = self.open_order
        channel = await self.say("幫我做一份鳴潮社群活動 Word")
        call = self.engine.create_output.await_args
        self.assertEqual(("claude-opus-5-5", "docx"), (call.args[0].model, call.args[0].fmt))
        docs = call.kwargs["docs"]
        previous, question, answer = channel.history_msgs[-3:]
        self.assertEqual((THREAD, [question.id, previous.id]), (docs.thread_id, docs.reply_targets))
        self.assertEqual(["Word 做好後會貼在下面"], channel.sent)
        self.assertTrue(docs.closed)
        self.assertTrue(docs.orders[0].handed_over.is_set())
        self.assertEqual([question.id, previous.id, answer.id], docs.orders[0].reply_targets)
        self.assertEqual([], self.engine.calls)

    async def test_an_open_order_is_released_even_if_the_reply_failed(self):
        self.engine.create_output.side_effect = self.open_order
        channel = self.channel(_msg(OWNER_M, "幫我做一份鳴潮社群活動 Word", 5))
        channel.fail_send = lambda text: None if text == tc.FAILED else _discord_error(503, 0, "Unavailable")
        with self.assertLogs(tc.logger, "ERROR"):
            await self.handle(channel.history_msgs[-1], channel)
        docs = self.engine.create_output.await_args.kwargs["docs"]
        self.assertTrue(docs.closed)
        self.assertTrue(docs.orders[0].handed_over.is_set())
        self.assertEqual(docs.reply_targets, docs.orders[0].reply_targets)
        self.assertEqual([tc.FAILED], channel.sent)

    async def test_claude_excel_obeys_the_sponsor_thread_setting_before_spending(self):
        from test.test_askai_flow import _EXCEL_REQUEST, _check_excel, _excel_harness

        self.decisions[_EXCEL_REQUEST] = _decision("xlsx")
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                h = _excel_harness(self, "sponsor_chat", enabled=enabled)
                self.switch = h.switch
                self.engine.create_output.side_effect = sc._Engine(SimpleNamespace(get_cog=lambda name: h.cog)).create_output
                channel = await self.say(_EXCEL_REQUEST)
                self.assertEqual(([], []), (self.engine.calls, self.engine.tools_asked))
                self.assertEqual("claude-opus-5-5", self.store.get(THREAD).model)
                _check_excel(self, h, feature="sponsor_chat", model="claude-opus-5-5", enabled=enabled,
                             reply="".join(channel.sent))

    async def test_no_paid_tool_or_previous_draft_in_ordinary_chat(self):
        draft = SimpleNamespace(filename="上次的原稿.md", read=mock.AsyncMock())
        channel = self.channel(_msg(OWNER_M, "幫我做一份鳴潮社群活動 Word", 3, mid=1003),
                               _msg(OWNER_M, "明天的池", 4),
                               _msg(BOT_M, "做好了：報告.docx\n-# 這份花了 $0.30", 5, kind=discord.MessageType.reply,
                                    reference=_reply_to(1003), attachments=[draft]))
        await self.handle(channel.add(OWNER_M, "還有多久"), channel)
        call = self.engine.calls[0]
        self.assertEqual("明天的池\n還有多久", call["prompt"])
        self.assertTrue(any(line.endswith(": 做好了：報告.docx") for line in call["chat_context"]))
        self.assertNotIn("documents", self.engine.tools_asked[0])
        self.engine.create_output.assert_not_awaited()
        draft.read.assert_not_awaited()

    async def test_gpt_makes_only_the_latest_question_and_delivers_it_once(self):
        """走共用入口，確認只送本人最新一句給產圖服務，沒有額外的 Hermes 確認。"""
        from commands import llm_commands as lc

        self.select_gpt()
        channel = self.channel(_msg(OWNER_M, "幫我做一份旅遊 PDF", 3, attachments=[_pic("舊圖")]))
        question = channel.add(OWNER_M, "幫我畫一張星空下的城市")

        cog = lc.LLMCommands.__new__(lc.LLMCommands)
        cog.tool_reply = mock.AsyncMock()
        self.engine.create_output.side_effect = sc._Engine(SimpleNamespace(get_cog=lambda name: cog)).create_output
        self.enterContext(mock.patch.object(lc, "_tool_audience", return_value="sponsor"))
        self.enterContext(mock.patch.object(tc.outputs, "offers", return_value={"image": SimpleNamespace(model="圖片模型")}))
        result = tc.outputs.Result(["這次 $0.05"], tc.outputs.GeneratedOutput(None, b"PNG", "星空.png"))
        generate = self.enterContext(mock.patch.object(tc.outputs, "generate", return_value=result))
        with mock.patch.object(tc, "_line") as line:
            await self.handle(question, channel)
            await self.handle(question, channel)
            line.assert_not_called()
        self.engine.decide_output.assert_awaited_once()
        decision = self.engine.decide_output.await_args
        self.assertEqual((question.content, "gpt-6.2-sol"), decision.args)
        self.assertEqual(([], OWNER_M, channel.guild, "sponsor_chat", str(THREAD), None),
                         tuple(decision.kwargs[k] for k in ("attachments", "user", "guild", "feature", "ref", "prior")))
        self.engine.create_output.assert_awaited_once()
        cog.tool_reply.assert_not_awaited()
        generate.assert_awaited_once()
        self.assertEqual(("sponsor_chat", question.content, OWNER, str(THREAD), "gpt-6.2-sol", None),
                         tuple(generate.await_args.kwargs[k]
                               for k in ("feature", "prompt", "user_id", "ref", "premium", "reference")))
        call = self.engine.create_output.await_args
        self.assertEqual(tc.outputs.OutputPlan(question.content, "gpt-6.2-sol", "image"), call.args[0])
        self.assertEqual((OWNER_M, channel.guild, "sponsor_chat", str(THREAD), tc.discord_upload_limit(channel.guild)),
                         tuple(call.kwargs[k] for k in ("user", "guild", "feature", "ref", "limit")))
        self.assertIn("\n-# 這次 $0.05", channel.sent[0])
        self.assertEqual([[("星空.png", b"PNG")]], channel.files_tried)
        self.assertEqual(question.id, channel.send_kwargs[0]["reference"].message_id)
        self.assertEqual(discord.AllowedMentions.none().to_dict(), channel.send_kwargs[0]["allowed_mentions"].to_dict())
        context, pending = tc.split_history(channel.history_msgs, owner_id=OWNER, bot_id=BOT)
        self.assertEqual([], pending)
        self.assertNotIn("$0.05", str(context))
        self.assertEqual(([], [], [], []), (self.engine.calls, self.engine.tools_asked, self.rag_calls, channel.fetched))
        self.knowledge.assert_not_awaited()

    async def test_incomplete_unsupported_and_disabled_requests_do_not_start_chat_or_production(self):
        for text, attached, check, expected in (
                ("幫我做成 Word", [], "details", "內容"),
                ("幫我做一份鳴潮活動文件", [], "details", "格式"),
                ("把前面的資料做成簡報", [], "source", "前文"),
                ("幫我做一份鳴潮活動 Word 和 PDF", [], "multiple", "一個"),
                ("幫我畫一張星空下的城市", [], None, "GPT"),
                ("幫我做一份鳴潮活動 Word", [_pic("附圖")], None, tc.outputs.TEXT_ONLY)):
            with self.subTest(text):
                if check:
                    self.decisions[text] = _decision("clarify", check=check)
                channel = self.channel(_msg(OWNER_M, text, 3, attachments=attached))
                await self.handle(channel.history_msgs[-1], channel)
                self.assertIn(expected, channel.sent[0])
                if check:
                    self.assertIn("完整需求", channel.sent[0])
                    self.assertNotIn("view", channel.send_kwargs[0])
                self.assertEqual(channel.history_msgs[-2].id, channel.send_kwargs[0]["reference"].message_id)
        self.switch.claude_mode = "off"
        channel = await self.say("幫我做一份鳴潮活動 Word")
        self.assertEqual([tc.outputs.CHOOSE_MODEL], channel.sent)
        self.engine.create_output.assert_not_awaited()
        self.assertEqual([], self.engine.calls)

    async def test_unsupported_formats_show_available_options_even_when_the_selected_model_is_disabled(self):
        """機器人沒開放的格式直接說明，切換模型也沒有用。"""
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")

        async def rejected(question):
            with self.subTest(question):
                self.decisions[question] = _decision("unsupported")
                channel = await self.say(question)
                self.assertEqual(1, len(channel.sent))
                reply = channel.sent[0].casefold()
                self.assertIn("機器人不支援輸出", reply)
                self.assertIn("png", reply)
                self.assertIn("excel", reply)
                self.assertNotRegex(reply, r"(?:換|選|改用)(?:到|為|成|擇|用)?\s*gpt")
                self.assertNotIn(tc.outputs.CHOOSE_MODEL.casefold(), reply)

        await rejected("幫我做一份鳴潮活動手冊 EPUB")
        self.select_gpt()
        await rejected("幫我畫一張星空下的城市，輸出 SVG")
        await rejected("幫我做一份活動海報 PSD")
        self.switch.openai_mode = "off"
        await rejected("幫我把鳴潮活動手冊輸出成 .xyzabc")
        self.engine.create_output.assert_not_awaited()
        self.assertEqual(([], []), (self.engine.calls, self.engine.tools_asked))
        self.knowledge.assert_not_awaited()

    async def test_gpt_uses_the_requested_image_format_in_the_private_thread(self):
        self.select_gpt()
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        for requested, fmt in (("JPG", "jpeg"), ("JPEG", "jpeg"), ("WebP", "webp")):
            with self.subTest(requested):
                self.engine.create_output.reset_mock()
                question = f"幫我畫一張星空下的城市，輸出 {requested}"
                self.decisions[question] = _decision("image", encoding=fmt)
                await self.say(question)
                self.engine.create_output.assert_awaited_once()
                plan = self.engine.create_output.await_args.args[0]
                self.assertEqual(tc.outputs.OutputPlan(question, "gpt-6.2-sol", fmt), plan)
        self.assertEqual(([], []), (self.engine.calls, self.engine.tools_asked))
        self.knowledge.assert_not_awaited()

    async def test_gpt_edits_only_the_image_attached_to_the_latest_request(self):
        self.select_gpt()
        fetched = ThreadChatTests.pictures(self, {})
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        for ext, mime in (("png", "image/png"), ("jpg", "image/jpeg"), ("webp", "image/webp")):
            with self.subTest(ext):
                self.engine.create_output.reset_mock()
                picture = mock.Mock(spec=discord.Attachment, **vars(_pic("本人附圖", ext)), content_type=mime,
                                    size=512, flags=SimpleNamespace(animated=False, spoiler=False))
                current = _msg(OWNER_M, "幫我把這張圖的背景改成雪山", 5, attachments=[picture])
                channel = self.channel(_msg(OWNER_M, "這是上次的圖", 3, attachments=[_pic("舊圖")]), current)
                await self.handle(current, channel)
                self.engine.create_output.assert_awaited_once()
                call = self.engine.create_output.await_args
                self.assertIs(picture, call.kwargs.get("reference"))
                self.assertEqual((current.content, "gpt-6.2-sol"), (call.args[0].question, call.args[0].model))
                self.assertEqual(current.id, channel.send_kwargs[0]["reference"].message_id)
        self.assertEqual(([], [], []), (self.engine.calls, self.engine.tools_asked, fetched))
        self.knowledge.assert_not_awaited()

    async def test_identify_then_edit_classifies_only_the_current_text_and_type_twice(self):
        self.select_gpt()
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        picture = mock.Mock(spec=discord.Attachment, **vars(_pic("本人附圖")), id=43, content_type="image/png",
                            size=512, flags=SimpleNamespace(animated=False, spoiler=False))
        question = "先辨識圖片中的人物，再把她的外套改成藍色，做成 WebP"
        self.decisions[question] = _decision("edit", identify=True, encoding="webp")
        current = _msg(OWNER_M, question, 5, attachments=[picture])
        channel = self.channel(_msg(OWNER_M, "另一張圖", 3, attachments=[_pic("舊圖")]), current)
        await self.handle(current, channel)
        payloads = [json.loads(call.kwargs["messages"][1]["content"]) for call in self.local.await_args_list]
        self.assertEqual([{"question": question, "attachments": ["png"]}] * 2, payloads)
        self.assertEqual([current.id], channel.fetched)
        self.engine.create_output.assert_awaited_once()
        call = self.engine.create_output.await_args
        self.assertEqual((question, "webp", True), (call.args[0].question, call.args[0].fmt, call.args[0].with_reference))
        self.assertIs(picture, call.kwargs["reference"])
        self.assertEqual(([], [], []), (self.jobs.specs, self.engine.calls, self.rag_calls))
        self.knowledge.assert_not_awaited()

    async def _choose_reference(self):
        """私人串的同一題先點圖，確認前不能付費。"""
        from commands import llm_commands as lc

        self.select_gpt()
        self.switch.askai_web_search_mode = "tool"
        self.enterContext(mock.patch.object(lc.switches, "current", return_value=self.switch))
        self.enterContext(mock.patch.object(lc, "_member_name_screen", return_value=mock.AsyncMock(return_value=None)))
        offer = SimpleNamespace(price=SimpleNamespace(image_input=1))
        self.enterContext(mock.patch.object(tc.outputs, "offers", return_value={"image": offer}))
        web = mock.AsyncMock()
        web.search_images.return_value = [dict(url="https://site.example/bird", image_url="https://img.example/bird")]
        self.enterContext(mock.patch.object(lc, "_web_tools", return_value=web))
        self.enterContext(mock.patch.object(tc.openai_images, "load_candidate", return_value=b"checked"))
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="完成")
        question = "請搜尋臺灣藍鵲的圖片，再參考牠畫一張水彩"
        self.decisions[question] = _decision("image", search=True, encoding="png")
        channel = await self.say(question)
        web.search_images.assert_awaited_once_with("藍鵲")
        view = channel.send_kwargs[0]["view"]
        view.message = mock.AsyncMock()
        original = channel.history_msgs[-2]
        await self.handle(original, channel)
        web.search_images.assert_awaited_once()
        interaction = SimpleNamespace(user=OWNER_M, guild=channel.guild, channel_id=channel.id,
                                      response=mock.AsyncMock(), followup=mock.AsyncMock())
        await next(b for b in view.children if b.label == "選擇 1").callback(interaction)
        self.engine.create_output.assert_not_awaited()
        confirm = next(b for b in view.children if b.label == "確認製作")
        return channel, original, confirm, interaction

    async def test_search_and_choose_replies_to_the_original_not_newer_messages(self):
        channel, original, confirm, event = await self._choose_reference()
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(
            "完成", file=DocFile("image", "askai.png", b"finished"),
            reference=DocFile("jpeg", "reference.jpg", b"checked"))
        channel.add(OWNER_M, "另一個問題")
        await confirm.callback(event)
        await confirm.callback(event)
        self.engine.create_output.assert_awaited_once()
        call = self.engine.create_output.await_args
        self.assertEqual("sponsor_chat", call.kwargs["feature"])
        self.assertEqual(b"checked", call.kwargs["reference"].data)
        self.assertEqual([("askai.png", b"finished"), ("reference.jpg", b"checked")], channel.files_tried[-1])
        self.assertEqual(original.content, call.args[0].question)
        self.assertEqual(original.id, channel.send_kwargs[-1]["reference"].message_id)
        self.assertTrue(await call.kwargs["authorize"]())
        channel.remove(original)
        self.assertFalse(await call.kwargs["authorize"]())

    async def test_editing_the_request_cancels_a_pending_reference(self):
        _, original, confirm, event = await self._choose_reference()
        original.content = "不要製作了"
        await confirm.callback(event)
        self.engine.create_output.assert_not_awaited()
        self.assertIn("未製作", event.followup.send.await_args.args[0])

    async def test_confirmation_waits_for_the_active_turn_and_queues_new_messages(self):
        channel, _, confirm, event = await self._choose_reference()
        previous = self.chat._turns[THREAD] = tc._Turn()
        waiting = asyncio.Event()
        event.followup.send.side_effect = lambda *args, **kwargs: waiting.set()
        async def create(*args, **kwargs):
            self.assertIn(THREAD, self.chat._turns)
            await self.handle(channel.add(OWNER_M, "接著聊天"), channel)
            self.assertFalse(self.engine.calls)
            return tc.outputs.OutputDelivery(public="已完成")

        self.engine.create_output.side_effect = create
        pending = asyncio.create_task(confirm.callback(event))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            self.engine.create_output.assert_not_awaited()
            self.chat._turns.pop(THREAD)
            previous.finished.set()
            await asyncio.wait_for(pending, 2)
            self.engine.create_output.assert_awaited_once()
            self.assertEqual(1, len(self.engine.calls))
            self.assertNotIn(THREAD, self.chat._turns)
        finally:
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    async def test_reference_removed_or_replaced_during_classification_cannot_be_sent(self):
        self.select_gpt()
        picture = mock.Mock(spec=discord.Attachment, **vars(_pic("本人附圖")), id=43, content_type="image/png",
                            size=512, flags=SimpleNamespace(animated=False, spoiler=False))
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        for change in ("刪除", "更換附件", "修改要求", "其他人"):
            with self.subTest(change):
                current = _msg(OWNER_M, "幫我把這張圖的背景改成雪山", 5, attachments=[picture])
                channel = self.channel(current)
                latest = copy.copy(current)
                if change == "刪除":
                    latest = None
                elif change == "更換附件":
                    latest.attachments = [SimpleNamespace(id=44)]
                elif change == "修改要求":
                    latest.content = "不用了"
                else:
                    latest.author = OTHER_M
                with mock.patch.object(channel, "fetch_message", return_value=latest):
                    await self.handle(current, channel)
                self.assertIn("沒有製作", channel.sent[0])
                self.engine.create_output.assert_not_awaited()
        self.assertEqual(([], []), (self.jobs.specs, self.engine.calls))

    async def test_edits_need_gpt_one_current_image_and_an_explicit_change(self):
        fetched = ThreadChatTests.pictures(self, {})
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        edit = "幫我把這張圖的背景改成雪山"

        async def rejected(message, *, older=None):
            self.engine.calls.clear()
            self.engine.tools_asked.clear()
            self.engine.create_output.reset_mock()
            self.knowledge.reset_mock()
            fetched.clear()
            channel = self.channel(older, message) if older else self.channel(message)
            await self.handle(message, channel)
            self.assertEqual(1, len(channel.sent))
            self.assertEqual([], channel.fetched)
            self.engine.create_output.assert_not_awaited()
            self.assertEqual(([], [], []), (self.engine.calls, self.engine.tools_asked, fetched))
            self.knowledge.assert_not_awaited()
            return channel.sent[0]

        with self.subTest("Claude"):
            reply = await rejected(_msg(OWNER_M, edit, 5, attachments=[_pic("原圖")]))
            self.assertIn("GPT", reply)
            self.assertEqual("claude-opus-5-5", self.store.get(THREAD).model)
        self.select_gpt()
        with self.subTest("多張"):
            await rejected(_msg(OWNER_M, edit, 5, attachments=[_pic("甲"), _pic("乙")]))
        with self.subTest("只引用舊圖"):
            older = _msg(OWNER_M, "之前的圖", 3, mid=1003, attachments=[_pic("舊圖")])
            await rejected(_msg(OWNER_M, edit, 5, kind=discord.MessageType.reply, reference=_reply_to(older.id)),
                           older=older)
        with self.subTest("缺少要修改的內容"):
            await rejected(_msg(OWNER_M, "參考這張", 5, attachments=[_pic("原圖")]))

    async def test_asking_what_is_in_an_attachment_still_uses_ordinary_chat(self):
        self.select_gpt()
        fetched = ThreadChatTests.pictures(self, {"p://本人附圖": ["原圖"]})
        message = _msg(OWNER_M, "這張圖裡有什麼？", 5, attachments=[_pic("本人附圖")])
        await self.handle(message, self.channel(message))
        self.engine.create_output.assert_not_awaited()
        self.assertEqual(["p://本人附圖"], fetched)
        self.assertEqual([["原圖"]], [call["images"] for call in self.engine.calls])

    async def test_jpg_requires_the_owner_to_select_an_available_gpt(self):
        question = "幫我畫一張星空下的城市，輸出 JPG"
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        with self.subTest("Claude"):
            channel = await self.say(question)
            self.assertRegex(channel.sent[0], r"(?:換|選|改用)(?:到|為|成|擇|用)?\s*GPT")
            self.assertEqual("claude-opus-5-5", self.store.get(THREAD).model)
        self.select_gpt()
        self.switch.openai_mode = "off"
        with self.subTest("GPT 已停用"):
            channel = await self.say(question)
            self.assertEqual([tc.outputs.CHOOSE_MODEL], channel.sent)
        self.switch.openai_mode = "on"
        self.store.set_model(THREAD, "")
        with self.subTest("未選模型"):
            channel = await self.say(question)
            self.assertEqual([tc.outputs.CHOOSE_MODEL], channel.sent)
        self.engine.create_output.assert_not_awaited()
        self.assertEqual(([], []), (self.engine.calls, self.engine.tools_asked))
        self.knowledge.assert_not_awaited()

    async def test_a_deleted_trigger_does_not_replay_a_previous_unanswered_request(self):
        channel = self.channel(_msg(OWNER_M, "幫我做一份鳴潮活動 Word", 3))
        deleted = channel.add(OWNER_M, "幫我做一份鳴潮活動 Word")
        channel.remove(deleted)
        await self.handle(deleted, channel)
        self.engine.decide_output.assert_not_awaited()
        self.engine.create_output.assert_not_awaited()
        self.assertNotIn("documents", self.engine.tools_asked[0])

    async def test_an_edit_between_the_event_and_the_history_read_cannot_trigger_payment(self):
        self.select_gpt()
        channel = self.channel()
        latest = channel.add(OWNER_M, "先不要畫了")
        original = copy.copy(latest)
        original.content = "幫我畫一張星空下的城市"
        await self.handle(original, channel)
        self.engine.decide_output.assert_not_awaited()
        self.engine.create_output.assert_not_awaited()
        self.assertNotIn("documents", self.engine.tools_asked[0])

    async def test_replaced_reference_does_not_authorize_the_new_attachment(self):
        self.select_gpt()
        before, after = _pic("原圖"), _pic("後來的圖")
        before.id, after.id = 42, 43
        latest = _msg(OWNER_M, "把這張圖改成水彩風格", 5, attachments=[after])
        channel = self.channel(latest)
        original = copy.copy(latest)
        original.attachments = [before]
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(public="已送出")
        await self.handle(original, channel)
        self.engine.decide_output.assert_not_awaited()
        self.engine.create_output.assert_not_awaited()
        self.assertIn("附件已變更", channel.sent[0])
        self.assertEqual([], self.engine.calls)

    async def test_permission_role_thread_and_provider_are_checked_again_before_spending(self):
        self.select_gpt()
        channel = self.channel()

        async def create(plan, *, authorize, **kwargs):
            self.assertTrue(await authorize())
            for obj, attr, value in (
                    (self, "sponsor", False), (channel, "locked", True),
                    (self.switch, "sponsor_chat_mode", "off"), (self.switch, "openai_mode", "off"),
                    (channel, "permissions_for", lambda member: SimpleNamespace(attach_files=False))):
                with self.subTest(attr), mock.patch.object(obj, attr, value):
                    self.assertFalse(await authorize())
            self.store.set_model(THREAD, "claude-opus-5-5")
            self.assertFalse(await authorize())
            self.store.delete(THREAD)
            self.assertFalse(await authorize())
            return tc.outputs.OutputDelivery(public="已停止")

        self.engine.create_output.side_effect = create
        await self.handle(channel.add(OWNER_M, "幫我畫一張星空下的城市"), channel)
        self.assertEqual(["已停止"], channel.sent)

    async def test_next_message_during_generation_is_answered_separately(self):
        self.select_gpt()
        channel = self.channel()

        async def create(plan, **kwargs):
            await self.handle(channel.add(OWNER_M, "明天是哪天"), channel)
            return tc.outputs.OutputDelivery(public="試算表做好了", file=DocFile("xlsx", "表格.xlsx", b"xlsx"))

        self.engine.create_output.side_effect = create
        question = channel.add(OWNER_M, "幫我做一份社群活動預算 Excel")
        await self.handle(question, channel)
        self.engine.create_output.assert_awaited_once()
        self.assertEqual("xlsx", self.engine.create_output.await_args.args[0].fmt)
        self.assertEqual(["明天是哪天"], [c["prompt"] for c in self.engine.calls])
        self.assertEqual(question.id, channel.send_kwargs[0]["reference"].message_id)
        self.assertEqual(["試算表做好了", "好喔"], channel.sent)

    async def test_upload_failure_keeps_the_price_without_remaking_the_file(self):
        self.select_gpt()
        channel = self.channel()
        channel.fail_send = lambda text: _discord_error(400, 0, "Too large") if text.startswith("做好了") else None
        self.engine.create_output.return_value = tc.outputs.OutputDelivery(
            public="做好了", private=["這次 $0.05"], file=DocFile("image", "星空.png", b"PNG"))
        await self.handle(channel.add(OWNER_M, "幫我畫一張星空下的城市"), channel)
        self.engine.create_output.assert_awaited_once()
        self.assertEqual([[("星空.png", b"PNG")], []], channel.files_tried)
        self.assertIn("無法送出", channel.sent[0])
        self.assertIn("$0.05", channel.sent[0])


class _DeskClient:
    def __init__(self, channel=None):
        self.channel = channel

    def get_channel(self, cid):
        return self.channel if self.channel is not None and cid == self.channel.id else None

    async def fetch_channel(self, cid):
        raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Channel")


class ThreadDocumentDeskTests(unittest.IsolatedAsyncioTestCase):
    """乾爹串回覆本輪並交付一個附件，沒有成品才附原稿。"""

    async def asyncSetUp(self):
        self.store = ss.SponsorStore(db=FakeDb())
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.store.add(ss.SponsorThread(THREAD, 9, OWNER, "claude-opus-5-5", NOW, NOW))
        self.channel = _Channel([_msg(OWNER_M, "上次的問題", 0), _msg(BOT_M, "上次的回答", 1),
                                 _msg(OWNER_M, "幫我做成 Word", 2)])
        self.question, self.previous = self.channel.history_msgs[2], self.channel.history_msgs[1]
        self.answer = self.channel._append(_msg(BOT_M, "好，做好另外貼上來", 3, kind=discord.MessageType.reply,
                                                reference=_reply_to(self.question.id)))
        self.channel.guild.filesize_limit = 10 * 1024 * 1024
        self.desk = tc.ThreadDocumentDesk(_DeskClient(self.channel), self.store, now=lambda: NOW + timedelta(hours=2))
        self.order = _order(targets=[self.question.id, self.previous.id, self.answer.id])

    def delivery(self, **kwargs):
        values = dict(files=[DocFile("docx", "配隊.docx", b"PK-docx")], failed={}, too_big={},
                      draft=DocFile("md", "配隊.md", "# 配隊\n今汐".encode("utf-8")), cost_usd=0.3, notices=[])
        values.update(kwargs)
        return Delivery(**values)

    async def test_one_file_and_cost_reply_to_the_question_without_pinging(self):
        notices = [Notice(f"user:{OWNER}", 0.8, 8.0, 10.0), Notice(f"user:{OTHER}", 0.8, 8.0, 10.0),
                   Notice("pool", 0.8, 80.0, 100.0)]
        # 上傳上限照伺服器的，離上限留 512 KB
        self.assertEqual(10 * 1024 * 1024 - 512 * 1024, await self.desk.upload_limit(self.order))
        self.assertTrue(await self.desk.deliver(self.order, self.delivery(notices=notices)))
        kwargs = self.channel.send_kwargs[-1]
        self.assertEqual(self.question.id, kwargs["reference"].message_id, "跟回答回覆同一則")
        self.assertEqual(discord.AllowedMentions.none().to_dict(), kwargs["allowed_mentions"].to_dict())
        self.assertEqual([("配隊.docx", b"PK-docx")], self.channel.files_tried[-1])
        text = self.channel.sent[-1]
        self.assertEqual("做好了：配隊.docx", text.splitlines()[0])
        self.assertIn("-# 這份花了 $0.30", text)
        self.assertIn("-# 你這期的乾爹額度已用到 80%", text)
        self.assertEqual(2, text.count("-# "), "別人的門檻、這期總額不給乾爹看")
        self.assertEqual(NOW + timedelta(hours=2), self.store.get(THREAD).last_active_at, "交檔也算最後活動")

    async def test_a_deleted_question_moves_on_with_whole_files_and_the_answer_comes_last(self):
        self.channel.remove(self.question)
        self.assertTrue(await self.desk.deliver(self.order, self.delivery()))
        self.assertEqual([self.question.id], self.channel.refused)
        self.assertEqual(self.previous.id, self.channel.send_kwargs[-1]["reference"].message_id)
        self.assertEqual(2, len(self.channel.files_tried))
        self.assertEqual(self.channel.files_tried[0], self.channel.files_tried[1], "重送的附件跟第一次一樣完整")
        self.assertEqual(b"PK-docx", self.channel.files_tried[1][0][1])
        self.channel.remove(self.previous)
        self.assertTrue(await self.desk.deliver(self.order, self.delivery()))
        self.assertEqual(self.answer.id, self.channel.send_kwargs[-1]["reference"].message_id, "都刪了才回覆回答那則")

    async def test_what_failed_is_said_in_plain_words_with_the_draft(self):
        delivery = self.delivery(files=[], failed={"docx": "超過這份的上限"}, cost_usd=1.5)
        self.assertTrue(await self.desk.deliver(self.order, delivery))
        self.assertEqual("Word 沒做成：超過這份的上限\n-# 這份花了 $1.50", self.channel.sent[-1])
        self.assertEqual(["配隊.md"], [name for name, _data in self.channel.files_tried[-1]], "回答只寫了一兩句，原稿要給")
        big = self.delivery(files=[DocFile("docx", "配隊.docx", b"PK")], too_big={"pptx": (30 * 1024 * 1024, 10 * 1024 * 1024)})
        await self.desk.deliver(_order(targets=[self.question.id], formats=("docx", "pptx")), big)
        self.assertIn("簡報 太大（30.0 MB，這裡上限 10.0 MB）", self.channel.sent[-1])
        self.assertEqual(["配隊.docx"], [name for name, _data in self.channel.files_tried[-1]])

    async def test_a_file_that_may_be_unfinished_says_so(self):
        delivery = self.delivery(unfinished={"docx": "步驟太多，停下來了"})
        self.assertTrue(await self.desk.deliver(self.order, delivery))
        self.assertEqual(["做好了：配隊.docx", "Word 可能沒做完（步驟太多，停下來了），先附上做到的版本", "-# 這份花了 $0.30"],
                         self.channel.sent[-1].splitlines())

    async def test_an_interrupted_order_says_what_was_charged(self):
        delivery = self.delivery(files=[], draft=None, cost_usd=1.5, interrupted=True, reserved_cost=True)
        self.assertTrue(await self.desk.deliver(self.order, delivery))
        self.assertEqual("做檔中斷（bot 重新啟動），這份照上限記 $1.50", self.channel.sent[-1])
        self.assertEqual([], self.channel.files_tried[-1])

    async def test_a_gone_thread_or_a_failed_post_is_false_not_an_error(self):
        gone = tc.ThreadDocumentDesk(_DeskClient(None), self.store)
        self.assertIsNone(await gone.upload_limit(self.order))
        self.assertFalse(await gone.deliver(self.order, self.delivery()))
        self.channel.fail_send = lambda content: discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        with self.assertLogs(tc.logger, "WARNING"):
            self.assertFalse(await self.desk.deliver(self.order, self.delivery()))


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
    """用量帳的替身：`used` 是 aspent 回的這期已用（鍵是 user_id，None 是整個工作區），`today` 是今天的額度。"""

    def __init__(self):
        self.used = {None: 30.0, str(OWNER): 2.5}
        self.today = _today()
        self.openai = _today()
        self.costs = {}
        self.fail = False

    async def aspent(self, workspace, user_id=None):
        if self.fail:
            raise sc.LedgerError("down")
        return self.used.get(user_id, 0.0)

    async def abudget_today(self, now=None, *, provider="claude"):
        if self.fail:
            raise sc.LedgerError("down")
        return self.today if provider == "claude" else self.openai

    async def aspent_by_refs(self, refs):
        return {ref: self.costs[ref] for ref in refs if ref in self.costs}

    def period(self, *, provider="claude"):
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
        self.switch = SimpleNamespace(sponsor_chat_mode="on", claude_mode="on", openai_mode="off")
        self.threads = {}
        self.archived = []
        bot = SimpleNamespace(add_dynamic_items=lambda *items: None, get_cog=lambda name: None)
        for name, value in (("get_ledger", lambda: self.ledger), ("switches", SimpleNamespace(current=lambda: self.switch)),
                            ("fetch_thread", self._fetch), ("archive_extra_threads", self._archive)):
            self.enterContext(mock.patch.object(sc, name, value))
        self.documents = SimpleNamespace(desks={}, cancelled=[], recovered=0)
        self.documents.set_desk = lambda feature, desk: self.documents.desks.__setitem__(feature, desk)

        async def cancel_thread(thread_id):
            self.documents.cancelled.append(thread_id)

        async def recover():
            self.documents.recovered += 1

        async def sweep():
            pass
        self.documents.cancel_thread, self.documents.recover, self.documents.sweep = cancel_thread, recover, sweep
        self.cog = sc.SponsorCommands(bot, store=self.store, documents=self.documents)
        self.cog.research.stop_for_thread = mock.AsyncMock()
        bot.user = SimpleNamespace(id=999)
        self.guild = SimpleNamespace(id=9, threads=[])
        self.enterContext(mock.patch.object(sc, "served_guilds", return_value=[self.guild]))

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

        response = SimpleNamespace(is_done=lambda: any(name == "defer" for name, *_ in calls),
                                   defer=lambda **kw: record("defer", **kw),
                                   edit_message=lambda **kw: record("edit_message", **kw),
                                   send_message=lambda *a, **kw: record("send_message", *a, **kw))
        interaction = SimpleNamespace(
            user=SimpleNamespace(id=user_id), guild=SimpleNamespace(id=9), channel=SimpleNamespace(create_thread=create_thread),
            message=SimpleNamespace(flags=SimpleNamespace(ephemeral=ephemeral)), response=response,
            followup=SimpleNamespace(send=lambda *a, **kw: record("followup", *a, **kw)),
            edit_original_response=lambda **kw: record("edit", **kw))
        return interaction, made, calls

    def test_the_panel_has_three_buttons(self):
        view = sc.render_panel()
        self.assertEqual(["sponsor:open", "sponsor:history:0", "sponsor:quota"], _ids(view))

    def test_the_first_message_offers_the_models_with_the_default_first(self):
        view = sc.first_message(777)
        select = next(c.item for c in view.walk_children() if getattr(getattr(c, "item", None), "custom_id", "") == "sponsor:model:777")
        self.assertEqual(list(available_models(current=self.switch)), [o.value for o in select.options])
        self.assertTrue(select.options[0].default)

    def _old_menu(self, tid, *, model="claude-sonnet-5-5"):
        self.store.add(ss.SponsorThread(tid, self.guild.id, OWNER, model, NOW, NOW))
        thread = SimpleNamespace(id=tid, guild=self.guild, parent_id=None, archived=False, locked=False, reads=0)
        self.guild.threads.append(thread)
        message = SimpleNamespace(author=self.cog.bot.user, edit=mock.AsyncMock())

        def render(*, view, **kwargs):
            message.components = [discord.Container(row, None) if row["type"] == 17 else discord.ActionRow(row)
                                  for row in view.to_components()]

        render(view=sc.first_message(tid, selected=model, models=available_models(current=self.switch)))
        message.components.pop()  # 舊版只有下拉選單
        message.edit.side_effect = render
        member = SimpleNamespace(author=SimpleNamespace(id=OWNER), components=message.components, edit=mock.AsyncMock())
        other = SimpleNamespace(author=self.cog.bot.user, components=[], edit=mock.AsyncMock())

        async def history(*, limit, oldest_first):
            thread.reads += 1
            self.assertTrue(oldest_first)
            for item in [member, other, message][:limit]:
                yield item

        thread.history = history
        self.addCleanup(member.edit.assert_not_awaited)
        self.addCleanup(other.edit.assert_not_awaited)
        return thread, message

    async def test_old_menus_follow_the_switches_without_a_click_or_a_model_change(self):
        thread, message = self._old_menu(601)
        _enable_gpt(self)
        await self.cog._sync_menus()
        view = message.edit.await_args.kwargs["view"]
        select = next(c.item for c in view.walk_children() if isinstance(c, sc.ModelSelect))
        self.assertEqual(4, len(select.options))
        self.assertTrue(select.options[0].default)
        self.switch.claude_mode = "off"
        await self.cog._sync_menus()
        view = message.edit.await_args.kwargs["view"]
        select = next(c.item for c in view.walk_children() if isinstance(c, sc.ModelSelect))
        self.assertEqual(["gpt-6.2-sol", "gpt-6.3-astra"], [o.value for o in select.options])
        self.assertFalse(any(o.default for o in select.options))
        self.switch.openai_mode = "off"
        await self.cog._sync_menus()
        self.assertEqual(["sponsor:models:601"], _ids(message.edit.await_args.kwargs["view"]))
        await self.cog._sync_menus()
        self.assertEqual(3, thread.reads)
        self.switch.claude_mode = "on"
        await self.cog._sync_menus()
        view = message.edit.await_args.kwargs["view"]
        self.assertIn("目前使用 Sonnet", sc.layout_text(view))
        self.assertEqual(4, message.edit.await_count)
        self.assertEqual("claude-sonnet-5-5", self.store.get(601).model)

    async def test_only_open_threads_are_checked_and_a_failed_edit_is_retried(self):
        thread, message = self._old_menu(601)
        other, another = self._old_menu(602)
        thread.archived = other.locked = True
        await self.cog._sync_menus()
        self.assertEqual((0, 0), (thread.reads, other.reads))
        thread.archived = other.locked = False
        render = message.edit.side_effect
        message.edit.side_effect = asyncio.TimeoutError()
        with self.assertLogs(sc.logger, "WARNING"):
            await self.cog._sync_menus()
        another.edit.assert_awaited_once()
        message.edit.side_effect = render
        await self.cog._sync_menus()
        self.assertEqual(2, message.edit.await_count)
        self.assertEqual(1, other.reads)
        thread.archived = True
        await self.cog._sync_menus()
        thread.archived = False
        await self.cog._sync_menus()
        self.assertEqual(3, thread.reads)
        self.assertEqual(2, message.edit.await_count, "解封後確認選單還是新的就不用寫")

    async def test_catalog_changes_show_the_same_series_upgrade_and_leave_missing_menus_alone(self):
        _, message = self._old_menu(601)
        missing, unrelated = self._old_menu(602)
        unrelated.components = message.components  # 別串的控制項不能當成本串的選單
        await self.cog._sync_menus()
        models = {"claude-sonnet-5-6": ("Sonnet 5.6", "乾爹專屬")}
        with mock.patch.object(sc, "available_models", return_value=models):
            await self.cog._sync_menus()
            await self.cog._sync_menus()
        self.assertEqual(2, message.edit.await_count)
        self.assertIn("目前使用 Sonnet 5.6", sc.layout_text(message.edit.await_args.kwargs["view"]))
        self.assertEqual("claude-sonnet-5-5", self.store.get(601).model, "換代仍由對話送出前處理")
        unrelated.edit.assert_not_awaited()
        self.assertEqual(2, missing.reads)

    async def test_the_owner_can_choose_during_a_background_edit_without_losing_the_new_selection(self):
        _, message = self._old_menu(601)
        entered, release = asyncio.Event(), asyncio.Event()

        async def edit(**kwargs):
            entered.set()
            await release.wait()

        message.edit.side_effect = edit
        interaction, _, calls = self._interaction()
        sync = asyncio.create_task(self.cog._sync_menus())
        await asyncio.wait_for(entered.wait(), 2)
        choose = asyncio.create_task(self.cog.choose_model(interaction, 601, "claude-opus-5-5"))
        try:
            await eventually(lambda: calls)
            self.assertEqual(["defer"], [call[0] for call in calls])
        finally:
            release.set()
            await asyncio.gather(sync, choose)
        self.assertEqual("edit", calls[1][0])
        self.assertIn("目前使用 Opus", sc.layout_text(calls[1][2]["view"]))
        self.assertEqual("claude-opus-5-5", self.store.get(601).model)

    async def test_a_stale_select_offers_fresh_choices_and_warns_before_switching(self):
        _enable_gpt(self)
        self.switch.claude_mode = "off"
        self.store.add(ss.SponsorThread(601, 9, OWNER, "claude-sonnet-5-5", NOW, NOW))
        interaction, _made, calls = self._interaction()
        await self.cog.choose_model(interaction, 601, "claude-sonnet-5-5")
        self.assertEqual("claude-sonnet-5-5", self.store.get(601).model)
        view = calls[0][2]["view"]
        text = "".join(i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay))
        self.assertIn("最近 40 則", text)
        self.assertIn("交給新供應商", text)
        select = next(c.item for c in view.walk_children() if isinstance(c, sc.ModelSelect))
        self.assertEqual(["gpt-6.2-sol", "gpt-6.3-astra"], [o.value for o in select.options])
        self.assertFalse(any(o.default for o in select.options))
        self.assertIn("sponsor:models:601", _ids(view))
        self.assertTrue(calls[-1][2]["ephemeral"])
        await self.cog.choose_model(interaction, 601, select.options[-1].value)
        self.assertEqual("gpt-6.3-astra", self.store.get(601).model)
        self.switch.openai_mode = "off"
        await self.cog.choose_model(interaction, 601, None)
        self.assertEqual(["sponsor:models:601"], _ids(calls[-2][2]["view"]))

    async def test_a_new_thread_can_use_gpt_but_not_claudes_bonus_or_reset_date(self):
        self.switch.claude_mode = "off"
        interaction, made, _ = self._interaction()
        self.assertIn("沒有可用", await self.cog.open_thread(interaction))
        _enable_gpt(self)
        self.ledger.today = _today(person=12.0, relaxed=True)
        self.ledger.used[str(OWNER)] = 10.0
        self.assertIn("12/01 重置", await self.cog.open_thread(interaction))
        self.ledger.used[str(OWNER)] = 2.5
        self.ledger.openai = replace(_today(spent=200.0), days_left=0)
        message = await self.cog.open_thread(interaction)
        self.assertIn("GPT 的總額度用完", message)
        self.assertNotIn("重置", message)
        self.assertEqual([], made)
        self.ledger.openai = _today()
        self.assertIn("開好了", await self.cog.open_thread(interaction))
        self.assertEqual("gpt-6.2-sol", self.store.get(made[0][1].id).model)

    async def test_quota_combines_pools_only_up_to_the_shared_personal_limit(self):
        _enable_gpt(self)
        text = await self.cog.quota(OWNER)
        self.assertIn("大約還能聊 93 則", text)
        self.assertIn("Claude 可用 · GPT 可用", text)
        self.ledger.today = _today(person=15.0, relaxed=True)
        self.ledger.used[str(OWNER)] = 11.0
        self.assertIn("Claude 可用 · GPT 個人額度已用完", await self.cog.quota(OWNER))
        self.ledger.used[str(OWNER)] = 2.5
        self.ledger.today = _today(spent=200.0)
        self.ledger.openai = _today(spent=199.0)
        text = await self.cog.quota(OWNER)
        self.assertIn("大約還能聊 12 則", text)
        self.assertIn("Claude 服務額度已用完 · GPT 可用", text)

    async def test_opening_a_thread(self):
        interaction, made, _calls = self._interaction()
        text = await self.cog.open_thread(interaction)
        (kwargs, thread), = made
        self.assertEqual((discord.ChannelType.private_thread, False, 1440, tc.NEW_THREAD_NAME),
                         (kwargs["type"], kwargs["invitable"], kwargs["auto_archive_duration"], kwargs["name"]))
        self.assertEqual([OWNER], thread.added)
        self.assertEqual((OWNER, next(iter(available_models(current=self.switch)))),
                         (self.store.get(thread.id).owner_id, self.store.get(thread.id).model))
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
        # 剩 $7.50，照 SponsorSettings 估的每則 $0.08、每題 $0.10 算
        self.assertIn("大約還能聊 93 則，或問 75 題 /askai 高階", text)
        self.assertIn("12/01 重置。", text)
        self.assertNotIn("總額度", text, "不給乾爹看共用的總額度")
        self.ledger.today = _today(spent=198.5, person=15.0)
        text = await self.cog.quota(OWNER)
        self.assertIn("你用了 $2.50／$15.00", text, "上限照今天的（最後幾天放寬）")
        self.assertIn("大約還能聊 18 則", text, "總額剩得比個人少時照總額算")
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
        self.assertEqual([], self.documents.cancelled, "別人刪不了，那串做到一半的檔也不停")
        thread.fail_delete = True
        with self.assertLogs(sc.logger, "WARNING"):
            await self.cog.delete(OWNER, 601)
        self.assertIsNotNone(self.store.get(601), "Discord 沒刪成就不刪登記")
        thread.fail_delete = False
        await self.cog.delete(OWNER, 601)
        self.assertTrue(thread.deleted)
        self.assertIsNone(self.store.get(601))
        self.cog.research.stop_for_thread.assert_awaited_with(601)
        self.assertEqual(601, self.documents.cancelled[-1], "那串做到一半的檔停下來、照已花的結算")
        self.assertFalse(ss.is_sponsor_thread(601))

    async def test_only_the_owner_picks_the_model(self):
        self.store.add(ss.SponsorThread(601, 9, OWNER, "claude-sonnet-5-5", NOW, NOW))
        interaction, _made, calls = self._interaction(user_id=OTHER)
        await self.cog.choose_model(interaction, 601, "claude-opus-5-5")
        self.assertEqual("claude-sonnet-5-5", self.store.get(601).model)
        interaction, _made, calls = self._interaction()
        await self.cog.choose_model(interaction, 601, "claude-opus-5-5")
        self.assertEqual("claude-opus-5-5", self.store.get(601).model)
        self.assertEqual(("之後用 Opus 5.5 回答。",), calls[-1][1])
        self.assertTrue(calls[-1][2]["ephemeral"])

    async def test_panel_buttons_reply_anew_and_history_buttons_edit_in_place(self):
        """照按鈕所在那則分：過往對話那則只有本人看得到，就地改；公開的面板上按的另回一則。"""
        interaction, _made, calls = self._interaction(ephemeral=False)
        await self.cog.press(interaction, "quota", None)
        self.assertEqual(["defer", "followup"], [c[0] for c in calls])
        self.assertEqual({"ephemeral": True, "thinking": True}, calls[0][2])
        interaction, _made, calls = self._interaction(ephemeral=True)
        await self.cog.press(interaction, "history", 0)
        self.assertEqual(["defer", "edit"], [c[0] for c in calls])
        self.assertEqual({}, calls[0][2], "改原本那一則：不另開「思考中」")

    def test_the_usage_note_names_every_panel_button(self):
        """置頂說明講到的按鈕跟面板上的按鈕對得上：面板改了按鈕名稱，說明也要跟著改，群友才找得到。"""
        labels = [c.item.label for c in sc.render_panel().walk_children() if isinstance(c, sc.SponsorButton)]
        self.assertEqual(3, len(labels), "面板上的三顆按鈕都要走到")
        for label in labels:
            self.assertIn(f"「{label}」", sc.USAGE_NOTE, f"說明沒講到面板上的按鈕「{label}」")
        self.assertNotIn("重置", sc.USAGE_NOTE, "每期最後幾天額度畫面不講重置日，說明也不能講")
        self.assertNotIn("這期", sc.USAGE_NOTE, "每期最後幾天額度畫面講的是今天的額度，說明不能講「這期用了多少」")
        for note in ("Claude", "GPT", "產圖", "Word", "PDF", "簡報", "Excel", "同一則", "一次一份", "另計額度",
                     "查詢公開資料", "補查兩輪", "查證額度照計"):
            self.assertIn(note, sc.USAGE_NOTE)

    def test_sponsor_threads_hand_their_files_to_the_thread_desk(self):
        desk = self.documents.desks["sponsor_chat"]
        self.assertIsInstance(desk, tc.ThreadDocumentDesk)
        self.assertIs(self.store, desk.store)

    async def test_documents_are_recovered_once_after_connecting_and_swept_until_unloaded(self):
        sweeps = []

        def supervise(factory, *, name):
            coroutine = factory()
            sweeps.append((name, coroutine.cr_code.co_name))
            coroutine.close()
            return mock.Mock()

        with mock.patch.object(sc.SponsorCommands, "_reconcile_locks", mock.AsyncMock()), \
                mock.patch.object(sc, "supervise", supervise):
            await self.cog.on_ready()
            await self.cog.on_ready()          # 重新連線時 on_ready 會再觸發
            await eventually(lambda: self.documents.recovered)
        self.assertEqual(1, self.documents.recovered, "重啟收尾只做一次")
        self.assertEqual([("Claude 做檔清殘檔", "periodic"), ("乾爹模型選單", "periodic")], sweeps)
        await self.cog.cog_unload()
        self.cog._doc_sweep.cancel.assert_called_once()
        self.cog._menu_task.cancel.assert_called_once()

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


BOT_ME = SimpleNamespace(id=1)


class _PanelChannel:
    """乾爹頻道的替身：記著頻道裡還在的訊息（面板、說明、釘選通知），刪掉就拿掉；`broken` 裡的那幾則刪不掉，`flaky`
    裡的第一次刪不掉、再刪就刪得掉；每一則試著刪了幾次記在 `attempts`。
    釘選照 Discord 的樣子：成功後頻道多一則 bot 貼的釘選通知（`pin_notice=False` 時不貼），`pin_fails` 時丟 403。
    `pins_error`／`history_error` 設了就在讀釘選、讀最近的訊息時丟它。bot 在這裡的權限是 `perms`：照 Discord 的樣子，
    缺「讀取訊息歷史」時讀釘選與最近的訊息不報錯、回空的。"""

    def __init__(self, cid, guild, ids):
        self.id, self.guild, self._ids = cid, guild, ids
        self.messages: dict[int, SimpleNamespace] = {}
        self.broken: set[int] = set()
        self.flaky: set[int] = set()
        self.attempts: collections.Counter = collections.Counter()
        self.pin_fails = False
        self.pin_notice = True
        self.pins_error = None
        self.history_error = None
        self.perms = discord.Permissions(view_channel=True, read_message_history=True)

    def permissions_for(self, member):
        return self.perms

    def add(self, content="", *, view=None, author=BOT_ME, kind=discord.MessageType.default, reference=None,
            pinned=False):
        message = SimpleNamespace(id=next(self._ids), content=content, view=view, author=author, type=kind,
                                  reference=reference, pinned=pinned,
                                  components=list(view.children) if view is not None else [])

        async def pin():
            if self.pin_fails:
                raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")
            message.pinned = True
            if self.pin_notice:
                self.add(kind=discord.MessageType.pins_add, reference=SimpleNamespace(message_id=message.id))
        message.pin = pin
        message.delete = self.get_partial_message(message.id).delete
        self.messages[message.id] = message
        return message

    async def send(self, content=None, *, view=None):
        return self.add(content or "", view=view)

    def get_partial_message(self, mid):
        async def delete():
            self.attempts[mid] += 1
            if mid in self.broken or mid in self.flaky:
                self.flaky.discard(mid)
                raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
            if self.messages.pop(mid, None) is None:
                raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        return SimpleNamespace(delete=delete)

    async def history(self, limit):
        if self.history_error is not None:
            raise self.history_error
        readable = self.perms.read_message_history
        for message in [m for _, m in sorted(self.messages.items(), reverse=True) if readable][:limit]:
            yield message

    async def pins(self, limit=50):
        if self.pins_error is not None:
            raise self.pins_error
        readable = self.perms.read_message_history
        for message in [m for _, m in sorted(self.messages.items(), reverse=True) if m.pinned and readable][:limit]:
            yield message

    def notice(self, note_id, *, author=BOT_ME):
        """一則釘選通知（Discord 在有人釘選後貼的），指向 `note_id`。"""
        return self.add(kind=discord.MessageType.pins_add, author=author, reference=SimpleNamespace(message_id=note_id))

    def kinds(self) -> list[str]:
        def kind(m):
            if m.type == discord.MessageType.pins_add:
                return "pin notice"
            return "panel" if m.view is not None else ("note" if m.content == sc.USAGE_NOTE else m.content)
        return sorted(kind(m) for m in self.messages.values())

    def note(self):
        return next(m for m in self.messages.values() if m.content == sc.USAGE_NOTE)


class _Config:
    """config.json 的替身（綁定寫、解除綁定讀與刪 key、發面板前確認還綁著）。"""

    def __init__(self, data):
        self.data = data

    async def get_configured_id(self, key, caller=""):
        return self.data.get(key)

    async def update_config(self, apply, caller=""):
        apply(self.data)
        return dict(self.data)


class SponsorPanelLifecycleTests(unittest.IsolatedAsyncioTestCase):
    """綁定、換頻道、解除：面板與置頂說明跟著頻道走（真的 PanelBumper，紀錄寫在暫存檔）。"""

    async def asyncSetUp(self):
        self.path = os.path.join(self.enterContext(tempfile.TemporaryDirectory()), "sponsor_panel.json")
        self.enterContext(mock.patch.object(sc, "PANEL_PATH", self.path))
        self.enterContext(mock.patch.object(ss, "_thread_ids", set()))
        self.bot = SimpleNamespace(add_dynamic_items=lambda *items: None,
                                   get_cog=lambda name: self.cog if name == "SponsorCommands" else None)
        self.cog = sc.SponsorCommands(self.bot, store=ss.SponsorStore(db=FakeDb()))
        ids = itertools.count(800)
        self.guild = SimpleNamespace(me=BOT_ME, channels={})
        self.guild.get_channel = self.guild.channels.get
        self.a, self.b = _PanelChannel(100, self.guild, ids), _PanelChannel(200, self.guild, ids)
        self.guild.channels.update({100: self.a, 200: self.b})
        from settings import channel_registry
        self.registry = channel_registry
        self.setting = next(s for s in channel_registry._REGISTRY if s.config_key == ss.SPONSOR_CHANNEL_KEY)
        self.config = _Config({})
        self.enterContext(mock.patch.object(sc, "ChannelConfig", self.config))
        self.enterContext(mock.patch.object(channel_registry, "ChannelConfig", self.config))

    def runtime(self) -> dict:
        return sc.panel_bump.load_runtime(self.path)

    def record(self) -> tuple:
        """（面板頻道, 面板 id, 說明頻道, 說明 id）；說明 id 存在 privacy_message_id 那個鍵。"""
        runtime = self.runtime()
        return tuple(runtime.get(k) for k in ("panel_channel_id", "panel_message_id", "note_channel_id",
                                              "privacy_message_id"))

    def old_binding(self):
        """舊程式綁過兩次留下的樣子：紀錄只有面板兩欄與說明 id；說明是舊版的，頻道裡兩則 bot 的釘選通知
        （一則指向已經刪掉的更舊的說明、一則指向現在這則），中間夾著群友的話。"""
        panel = self.a.add(view=sc.render_panel())
        self.a.notice(1)
        self.a.add("大家好", author=SimpleNamespace(id=5))
        note = self.a.add("**隱私說明**：舊版", pinned=True)
        self.a.notice(note.id)
        sc.panel_bump.update_runtime(self.path, panel_channel_id=100, panel_message_id=panel.id,
                                     privacy_message_id=note.id)
        return panel, note

    async def post(self, channel):
        """綁到 `channel`：照綁定的順序先寫設定、再發面板。"""
        self.config.data[ss.SPONSOR_CHANNEL_KEY] = channel.id
        return await self.cog.post_panel(channel)

    async def unbind(self, channel_id=100):
        self.config.data[ss.SPONSOR_CHANNEL_KEY] = channel_id
        return await self.registry.unbind(self.setting, bot=self.bot, guild=self.guild)

    async def test_binding_the_channel_posts_the_panel_and_pins_the_usage_note(self):
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        first = self.a.note()
        self.assertTrue(first.pinned)
        self.assertEqual(["note", "panel"], self.a.kinds(), "釘選通知刪掉，頻道裡只留面板與說明")
        self.assertEqual((100, first.id), self.record()[2:], "說明的頻道與 id 都記下")

        self.a.pin_fails = True
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.post(self.a)
        self.assertIn("置頂失敗", text)
        self.assertIn("「釘選訊息」", text, "Discord 把釘選從「管理訊息」拆出來了，講新的名稱")
        self.assertNotIn(first.id, self.a.messages, "再綁一次就刪掉舊的那則")
        self.assertEqual(["note", "panel"], self.a.kinds())
        self.assertEqual(self.a.note().id, self.record()[3])

    async def test_only_the_bots_pin_notices_are_deleted(self):
        others = []
        real_add = self.a.add

        def add(*args, **kwargs):
            message = real_add(*args, **kwargs)
            if message.type == discord.MessageType.pins_add and not others:
                # 通知後面緊接著來的（比它新）：bot 釘別則的通知、群友釘這則的通知、bot 回這則的一般訊息
                note_ref = SimpleNamespace(message_id=message.reference.message_id)
                others.extend([
                    real_add(kind=discord.MessageType.pins_add, reference=SimpleNamespace(message_id=1)),
                    real_add(kind=discord.MessageType.pins_add, author=SimpleNamespace(id=5), reference=note_ref),
                    real_add("收到", reference=note_ref)])
            return message
        self.a.add = add
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        self.assertEqual(["note", "panel", "pin notice", "收到"], self.a.kinds(),
                         "bot 貼的釘選通知都刪（bot 在這裡只釘說明，指向別則的是以前的說明留下的），群友的通知與一般訊息不動")
        self.assertNotIn(others[0].id, self.a.messages)
        self.assertTrue(all(m.id in self.a.messages for m in others[1:]))

    async def test_a_pin_notice_that_is_missing_or_stuck_is_reported(self):
        warned = "已發面板與置頂的說明。\n⚠️ 這次的釘選通知沒刪掉，請到這個頻道手動刪除。"
        self.a.pin_notice = False
        with self.assertLogs(sc.logger, "WARNING") as logs:
            self.assertEqual(warned, await self.post(self.a), "找不到：可能在更上面，請群主看一下")
        self.assertIn("找不到釘選通知", "\n".join(logs.output))

        self.a.pin_notice = True
        real_add = self.a.add

        def add_stuck(*args, **kwargs):
            message = real_add(*args, **kwargs)
            if message.type == discord.MessageType.pins_add:
                self.a.broken.add(message.id)
            return message
        self.a.add = add_stuck
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertEqual(warned, await self.post(self.a), "刪不掉：說明已經釘好，通知留在頻道要人刪")
        self.assertEqual(["note", "panel", "pin notice"], self.a.kinds())

        self.a.add = real_add
        self.a.broken.clear()
        self.a.history_error = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertTrue((await self.post(self.a)).startswith(warned), "讀不到最近的訊息也算沒刪掉")

    async def test_rebinding_to_another_channel_moves_the_panel_and_the_note(self):
        await self.post(self.a)
        self.assertEqual(["note", "panel"], self.a.kinds())
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.b))
        self.assertEqual([], self.a.kinds(), "舊頻道的面板與說明都刪掉")
        self.assertEqual(["note", "panel"], self.b.kinds())
        note = self.b.note()
        self.assertTrue(note.pinned)
        self.assertEqual((200, 200, note.id), (self.record()[0], *self.record()[2:]))

    async def test_rebinding_says_which_old_message_was_left(self):
        await self.post(self.a)
        self.a.broken.add(self.a.note().id)
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.post(self.b)
        self.assertIn("⚠️ 舊的說明沒刪掉，請到原本的頻道手動刪除。", text)
        self.assertTrue(text.startswith("已發面板與置頂的說明。"))

        stuck_in_a = self.a.note().id
        self.a.broken.clear()       # 能刪了：再綁回 A 時翻釘選就清掉
        panel_id = self.record()[1]
        self.b.broken.update({panel_id, self.b.note().id})
        with self.assertLogs(level="WARNING"):
            text = await self.post(self.a)
        self.assertIn("⚠️ 舊的面板與說明沒刪掉，請到原本的頻道手動刪除。", text)
        self.assertNotIn(stuck_in_a, self.a.messages, "上次沒刪掉的舊說明，再綁時翻釘選清掉")

        self.a.broken.add(self.record()[1])
        with self.assertLogs("utils.panel_bump", "WARNING"):
            text = await self.post(self.a)
        self.assertIn("⚠️ 舊的面板沒刪掉", text)
        self.assertNotIn("說明沒刪掉", text)

    async def test_unbinding_deletes_the_panel_and_the_note(self):
        await self.post(self.a)
        unbound = await self.unbind()
        self.assertEqual(100, unbound.previous)
        self.assertIn("已刪掉面板與置頂的說明", unbound.note, "綁定畫面標題下那行講刪掉了")
        self.assertEqual([], self.a.kinds())
        self.assertEqual((None,) * 4, self.record(), "紀錄清掉")
        await self.post(self.a)
        self.assertEqual(["note", "panel"], self.a.kinds(), "再綁一次照常發")

    async def test_the_note_is_found_by_its_own_record_after_the_panel_record_is_gone(self):
        await self.post(self.a)
        sc.panel_bump.update_runtime(self.path, panel_channel_id=None, panel_message_id=None)
        unbound = await self.unbind(200)
        self.assertEqual([], self.a.kinds(), "說明照自己記的頻道找到、刪掉；沒有面板紀錄時說明所在的頻道也翻一次找殘留面板")
        self.assertEqual("已刪掉面板與置頂的說明。", unbound.note)
        self.assertEqual((None,) * 4, self.record())

    async def test_unbinding_b_deletes_the_panel_and_the_note_left_in_a(self):
        await self.post(self.a)
        unbound = await self.unbind(200)
        self.assertEqual([], self.a.kinds(), "紀錄在 A：A 的面板與說明都刪掉")
        self.assertIn("已刪掉面板與置頂的說明", unbound.note)
        self.assertEqual((None,) * 4, self.record())

    async def test_unbinding_a_channel_that_is_gone_still_cleans_where_the_panel_is(self):
        await self.post(self.a)
        unbound = await self.unbind(300)
        self.assertEqual([], self.a.kinds(), "綁的頻道不在了：照紀錄到面板與說明所在的頻道刪")
        self.assertIn("已刪掉面板與置頂的說明", unbound.note)
        self.assertEqual((None,) * 4, self.record())

    async def test_an_old_record_with_only_the_note_id_is_cleaned_on_unbind(self):
        old_note = self.a.add("**隱私說明**：舊版", pinned=True)
        stray_panel = self.a.add(view=sc.render_panel())
        sc.panel_bump.update_runtime(self.path, privacy_message_id=old_note.id)
        unbound = await self.unbind(100)
        self.assertNotIn(old_note.id, self.a.messages, "舊格式的紀錄：到綁的頻道照 id 刪")
        self.assertNotIn(stray_panel.id, self.a.messages, "沒有面板紀錄：翻頻道清掉殘留的面板")
        self.assertIn("已刪掉面板與置頂的說明", unbound.note)
        self.assertEqual((None,) * 4, self.record())

    async def test_without_a_note_record_the_pinned_note_is_found(self):
        human = SimpleNamespace(id=5)
        old_note = self.a.add("**隱私說明**：舊版", pinned=True)
        newer_note = self.a.add(sc.USAGE_NOTE, pinned=True)
        keep = [self.a.add("**說明** 群友自己釘的", author=human, pinned=True),
                self.a.add("**說明** 沒釘的", pinned=False),
                self.a.add("活動公告", pinned=True)]
        self.assertTrue(sc.USAGE_NOTE.startswith(sc.NOTE_PREFIXES), "現在的說明也認得出來")
        self.assertEqual("已刪掉置頂的說明。\n面板本來就不在了。", (await self.unbind(100)).note, "沒發過面板就不講刪掉了")
        self.assertFalse({old_note.id, newer_note.id} & set(self.a.messages), "bot 釘的說明（新舊版）都刪掉")
        self.assertTrue(all(m.id in self.a.messages for m in keep), "別人釘的、沒釘的、不是說明的不動")

        stale = self.b.add("**隱私說明**：舊版", pinned=True)
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.b))
        self.assertNotIn(stale.id, self.b.messages, "綁定時紀錄不見也到釘選裡找")
        self.assertEqual(["note", "panel"], self.b.kinds())

    async def test_unbinding_says_so_when_the_panel_is_left(self):
        await self.post(self.a)
        self.bot.get_cog = lambda name: None
        self.assertEqual("⚠️ 乾爹功能模組尚未載入，面板與置頂的說明沒有刪。", (await self.unbind()).note)
        self.bot.get_cog = lambda name: self.cog
        with mock.patch.object(self.cog, "remove_panel", mock.AsyncMock(side_effect=RuntimeError("boom"))), \
                self.assertLogs(self.registry.logger, "ERROR"):
            self.assertIn("沒有刪掉", (await self.unbind()).note, "出錯不讓解除失敗，只講沒刪")
        self.assertEqual(["note", "panel"], self.a.kinds())

    async def test_a_note_that_cannot_be_deleted_is_reported_and_kept(self):
        await self.post(self.a)
        note_id = self.runtime()["privacy_message_id"]
        self.a.broken.add(note_id)
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.cog.remove_panel(self.guild, 100)
        self.assertIn("置頂的說明沒有刪掉", text)
        self.assertEqual(1, self.a.attempts[note_id], "照 id 刪不掉的那則，翻釘選時不再刪一次")
        self.assertNotIn("面板與", text, "面板刪掉了，只講說明")
        self.assertEqual(["note"], self.a.kinds())
        self.assertEqual((100, note_id), self.record()[2:], "說明的兩欄都留著，再綁一次時再刪")

    async def test_a_deleted_channel_only_clears_the_record(self):
        await self.post(self.a)
        del self.guild.channels[100]
        self.assertEqual("原本的頻道已經不在，紀錄清掉了。", await self.cog.remove_panel(self.guild, 100),
                         "頻道不在了不能說「已刪掉」")
        self.assertEqual((None,) * 4, self.record())

    async def test_an_old_binding_and_its_pin_notices_are_cleaned_then_rebound(self):
        self.old_binding()
        unbound = await self.unbind(100)
        self.assertEqual("已刪掉面板、置頂的說明與 2 則釘選通知。", unbound.note, "刪了幾則釘選通知講出來")
        self.assertEqual(["大家好"], self.a.kinds(), "面板、說明、兩則舊的釘選通知都刪掉，群友的話不動")
        self.assertEqual((None,) * 4, self.record())

        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        self.assertEqual(["note", "panel", "大家好"], self.a.kinds(), "再綁只剩新的面板與說明（新的釘選通知也刪了）")

    async def test_an_old_binding_moved_to_b_cleans_a(self):
        self.old_binding()
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.b))
        self.assertEqual(["大家好"], self.a.kinds(), "A 的面板、說明、舊的釘選通知都刪掉")
        self.assertEqual(["note", "panel"], self.b.kinds())
        self.assertEqual((200, 200, self.b.note().id), (self.record()[0], *self.record()[2:]))

    async def test_old_pin_notices_that_are_left_are_reported(self):
        _, note = self.old_binding()
        stuck = self.a.notice(note.id)
        self.a.broken.add(stuck.id)
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.post(self.a)
        self.assertEqual("已發面板與置頂的說明。\n⚠️ 舊的釘選通知沒刪掉，請到這個頻道手動刪除。", text)

        with self.assertLogs(sc.logger, "WARNING"):
            unbound = await self.unbind(100)
        self.assertIn("已刪掉面板與置頂的說明。", unbound.note)
        self.assertIn("⚠️ 釘選通知沒有刪掉，請到原本的頻道手動刪除。", unbound.note)
        self.assertEqual((None, None, 100, None), self.record(), "說明刪掉了；通知還在，記著頻道")

        self.a.broken.clear()
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        self.a.history_error = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        with self.assertLogs(sc.logger, "WARNING"):
            unbound = await self.unbind(100)
        self.assertEqual("已刪掉面板與置頂的說明。\n⚠️ 讀不到原本的頻道的訊息，沒辦法確認還有沒有面板或釘選通知；"
                         "請到原本的頻道看一下，有的話手動刪除。", unbound.note,
                         "讀不到最近的訊息：只講沒辦法確認，不說成沒刪掉；不是缺權限就不叫人補權限")

    async def test_a_stray_panel_that_cannot_be_deleted_is_reported(self):
        stray = self.a.add(view=sc.render_panel())
        self.a.broken.add(stray.id)
        with self.assertLogs("utils.panel_bump", "WARNING"):
            text = await self.post(self.a)
        self.assertIn("⚠️ 舊的面板沒刪掉，請到這個頻道手動刪除。", text,
                      "沒有紀錄時翻到的殘留面板刪不掉也要講；綁的還是同一個頻道，不叫人到「原本的頻道」")

        sc.panel_bump.update_runtime(self.path, panel_channel_id=None, panel_message_id=None)
        with self.assertLogs("utils.panel_bump", "WARNING"):
            unbound = await self.unbind(100)
        self.assertIn("已刪掉面板與置頂的說明。", unbound.note)
        self.assertIn("⚠️ 還有面板沒有刪掉，請到原本的頻道手動刪除。", unbound.note, "這次發的刪掉了、舊的殘留還在：兩個都講")
        self.assertEqual(["panel"], self.a.kinds(), "只剩刪不掉的那則")

    async def test_unreadable_pins_leave_the_note_and_a_missing_channel_is_gone(self):
        human_pin = self.a.add("**說明**：群友釘的", author=SimpleNamespace(id=5), pinned=True)
        self.a.add("**隱私說明**：舊版", pinned=True)
        self.a.pins_error = discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")
        with self.assertLogs(sc.logger, "WARNING"):
            unbound = await self.unbind(100)
        self.assertIn("⚠️ 讀不到原本的頻道的訊息（缺「檢視頻道」權限），沒辦法確認還有沒有置頂的說明；", unbound.note,
                      "讀不到釘選：說明可能還在，但不能說成沒刪掉；403 是看不到頻道")
        self.assertNotIn("沒有刪掉", unbound.note)
        self.assertEqual(100, self.record()[2], "記下說明在哪個頻道")

        self.a.pins_error = discord.NotFound(SimpleNamespace(status=404, reason="x"), "unknown channel")
        unbound = await self.unbind(100)
        self.assertIn("置頂的說明所在的頻道已經不在，紀錄清掉了。", unbound.note, "釘選回找不到：頻道已經不在")
        self.assertNotIn("沒有刪掉", unbound.note)
        self.assertEqual((None,) * 4, self.record())
        self.assertIn(human_pin.id, self.a.messages)

    async def test_a_note_left_on_unbind_is_found_in_its_channel_next_time(self):
        _, note = self.old_binding()
        self.a.broken.add(note.id)
        with self.assertLogs(sc.logger, "WARNING"):
            self.assertIn("⚠️ 置頂的說明沒有刪掉", await self.cog.remove_panel(self.guild, 100))
        self.assertEqual((None, None, 100, note.id), self.record(), "面板紀錄清掉了，說明在哪個頻道另外記下")

        self.a.broken.clear()
        await self.post(self.b)
        self.assertNotIn(note.id, self.a.messages, "換到 B 綁時照記下的頻道找到 A 的說明")

    async def test_posting_twice_at_once_leaves_one_panel_and_one_note(self):
        real_send = self.a.send

        async def slow_send(content=None, *, view=None):
            # 說明比面板慢送到：沒排隊時，第二次會在第一次記下說明之前讀到同一份舊紀錄
            for _ in range(1 if view is not None else 10):
                await asyncio.sleep(0)
            return await real_send(content, view=view)
        self.a.send = slow_send
        await asyncio.gather(self.post(self.a), self.post(self.a))
        self.assertEqual(["note", "panel"], self.a.kinds(), "主控台重發與綁定同時來：排隊做，不多留一則說明")
        self.assertEqual(self.a.note().id, self.record()[3])

    async def test_a_repost_queued_behind_an_unbind_posts_nothing(self):
        """主控台重發讀設定時還綁著、排在解除後面：輪到它時已經解除，不能在原本的頻道又發一份。"""
        await self.post(self.a)
        gate = asyncio.Event()
        real_remove = self.cog._bumper.remove

        async def slow_remove(*channels):
            await gate.wait()
            return await real_remove(*channels)
        self.cog._bumper.remove = slow_remove
        unbinding = asyncio.create_task(self.unbind(100))
        await eventually(self.cog._panel_lock.locked)
        repost = asyncio.create_task(self.cog.post_panel(self.a))
        await asyncio.sleep(0)
        gate.set()
        self.assertEqual("已刪掉面板與置頂的說明。", (await asyncio.wait_for(unbinding, 2)).note)
        not_bound = "這個頻道已經不是乾爹頻道（剛解除或換了頻道），面板沒有發。"
        self.assertEqual(not_bound, await asyncio.wait_for(repost, 2))
        self.assertEqual([], self.a.kinds(), "解除後頻道裡什麼都不留")
        self.assertEqual((None,) * 4, self.record())

        # 進來時還綁著、等鎖的時候被解除或換到 B：拿到鎖之後才確認
        for after in (None, 200):
            self.config.data[ss.SPONSOR_CHANNEL_KEY] = 100
            async with self.cog._panel_lock:           # 前一次發面板或收面板還在跑
                repost = asyncio.create_task(self.cog.post_panel(self.a))
                await asyncio.sleep(0)
                self.config.data[ss.SPONSOR_CHANNEL_KEY] = after
            self.assertEqual(not_bound, await asyncio.wait_for(repost, 2), after)
            self.assertEqual([], self.a.kinds(), after)

    async def test_unbinding_with_nothing_posted_says_nothing_was_there(self):
        """面板從來沒發成功、紀錄也不見：翻了綁的頻道什麼都沒有，不能講「已刪掉」。"""
        self.assertEqual("面板與置頂的說明本來就不在了。", (await self.unbind(100)).note)
        self.assertEqual((None,) * 4, self.record())

        await self.post(self.a)
        self.a.messages.pop(self.a.note().id)          # 說明被人手動刪了
        self.assertEqual("已刪掉面板。\n置頂的說明本來就不在了。", (await self.unbind(100)).note)
        self.assertEqual([], self.a.kinds())

    async def test_a_pinned_note_found_without_a_record_that_cannot_be_deleted_is_left(self):
        old_note = self.a.add("**隱私說明**：舊版", pinned=True)
        self.a.broken.add(old_note.id)
        with self.assertLogs(sc.logger, "WARNING"):
            note = (await self.unbind(100)).note
        self.assertIn("⚠️ 置頂的說明沒有刪掉，請到原本的頻道手動刪除。", note, "從釘選找到卻刪不掉：說明還在")
        self.assertNotIn("已刪掉", note)
        self.assertEqual((None, None, 100, None), self.record(), "記下說明在哪個頻道，下次再刪")

    async def test_old_pin_notices_further_back_are_found(self):
        """以前的說明留下的釘選通知可能被群友的話壓在上面：前後各夾超過 5 則別的訊息也要翻到。"""
        human = SimpleNamespace(id=5)
        self.a.notice(1)
        chat = [self.a.add(f"聊天{n}", author=human) for n in range(6)]
        self.a.notice(2)
        chat += [self.a.add(f"聊天{n}", author=human) for n in range(6, 12)]
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        self.assertEqual(sorted(["note", "panel"] + [m.content for m in chat]), self.a.kinds(), "兩則舊的通知都刪掉")

    async def test_a_channel_gone_on_discord_is_not_left_to_the_owner(self):
        """快取裡還有、Discord 上已經刪掉的頻道：翻最近的訊息與釘選回找不到，殘留跟著不見，不叫群主去那裡刪。"""
        await self.post(self.a)
        self.a.history_error = discord.NotFound(SimpleNamespace(status=404, reason="x"), "unknown channel")
        self.assertEqual("已刪掉面板與置頂的說明。", (await self.unbind(100)).note, "舊的釘選通知不能算沒刪掉")
        self.assertEqual((None,) * 4, self.record())

        self.a.add(view=sc.render_panel())
        self.a.add("**隱私說明**：舊版", pinned=True)
        self.a.pins_error = self.a.history_error
        note = (await self.unbind(100)).note
        self.assertEqual("面板本來就不在了。\n置頂的說明所在的頻道已經不在，紀錄清掉了。", note)
        self.assertNotIn("手動刪除", note)
        self.assertEqual((None,) * 4, self.record())

    async def test_unreadable_recent_messages_leave_the_stray_panel_without_raising(self):
        self.a.add(view=sc.render_panel())
        old_note = self.a.add("**隱私說明**：舊版", pinned=True)
        self.a.history_error = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        with self.assertLogs(level="WARNING"):
            note = (await self.unbind(100)).note
        self.assertEqual("已刪掉置頂的說明。\n⚠️ 讀不到原本的頻道的訊息，沒辦法確認還有沒有面板或釘選通知；"
                         "請到原本的頻道看一下，有的話手動刪除。", note)
        self.assertNotIn(old_note.id, self.a.messages)
        self.assertEqual((None, None, 100, None), self.record(), "通知可能還在：記著頻道")

    async def test_without_the_member_cache_old_notes_and_notices_are_unsure(self):
        """沒有成員快取時認不出哪些是 bot 貼的：不能說都不在了，也不能說成沒刪掉（不知道有沒有），只講沒辦法確認。"""
        self.a.add("**隱私說明**：舊版", pinned=True)
        self.a.notice(1)
        self.guild.me = None
        with self.assertLogs(sc.logger, "WARNING"):
            note = (await self.unbind(100)).note
        self.assertEqual("⚠️ 沒辦法確認原本的頻道還有沒有面板、置頂的說明或釘選通知；請到原本的頻道看一下，有的話手動刪除。",
                         note, "殘留面板也認不出是不是 bot 的：不能說本來就不在")
        self.assertNotIn("沒有刪掉", note)
        self.assertEqual((None, None, 100, None), self.record())

        with self.assertLogs(level="WARNING"):
            text = await self.post(self.b)
        self.assertIn("⚠️ 沒辦法確認原本的頻道與這個頻道有沒有舊的面板、說明或釘選通知；"
                      "請到原本的頻道與這個頻道看一下，有的話手動刪除。", text, "綁定時也一樣，不叫人再綁一次")

    async def test_a_failed_binding_lists_the_permissions_the_panel_needs(self):
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")
        with mock.patch.object(self.cog, "post_panel", mock.AsyncMock(side_effect=forbidden)), \
                self.assertLogs(self.registry.logger, "ERROR"):
            note = await self.registry.apply(self.setting, bot=self.bot, guild=self.guild, channel=self.a)
        self.assertIn("面板發送失敗", note)
        for name in ("檢視頻道", "發送訊息", "讀取訊息歷史", "釘選訊息", "建立私人討論串"):
            self.assertIn(f"{name}", note, "翻殘留與讀釘選要讀取訊息歷史")

    async def test_without_read_history_deleted_messages_are_not_called_left(self):
        """缺「讀取訊息歷史」：照 id 刪得掉，翻釘選與最近的訊息 Discord 回空的（不報錯）。刪掉的講刪掉，翻不到的只講
        沒辦法確認（不能說成本來就不在），再綁一次也不能把解除時已經刪掉的說成沒刪掉。"""
        await self.post(self.a)
        self.a.perms = discord.Permissions(view_channel=True, read_message_history=False)
        with self.assertLogs(level="WARNING"):
            unbound = await self.unbind(100)
        self.assertEqual("已刪掉面板與置頂的說明。\n⚠️ 讀不到原本的頻道的訊息（缺「讀取訊息歷史」權限），沒辦法確認還有沒有"
                         "面板、置頂的說明或釘選通知；請到原本的頻道看一下，有的話手動刪除。", unbound.note)
        self.assertEqual([], self.a.kinds())

        with self.assertLogs(level="WARNING"):
            text = await self.post(self.a)
        self.assertEqual("已發面板與置頂的說明。\n⚠️ 這次的釘選通知沒刪掉，請到這個頻道手動刪除。\n"
                         "⚠️ 讀不到這個頻道的訊息（缺「讀取訊息歷史」權限），沒辦法確認有沒有舊的面板、說明或釘選通知；"
                         "補了權限再綁一次。", text)
        self.assertNotIn("舊的面板、說明與釘選通知沒刪掉", text)

        self.a.perms = discord.Permissions(view_channel=True, read_message_history=True)
        self.a.history_error = self.a.pins_error = discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
        with self.assertLogs(level="WARNING"):
            await self.unbind(100)
        with self.assertLogs(level="WARNING"):
            text = await self.post(self.a)
        self.assertIn("⚠️ 讀不到這個頻道的訊息，沒辦法確認有沒有舊的面板、說明或釘選通知；晚點再綁一次。", text,
                      "不是缺權限：不叫人補權限")
        self.assertNotIn("權限", text)

    async def test_unbinding_sweeps_pins_and_recent_messages_after_deleting_by_id(self):
        """照 id 刪完再翻一次：舊程式漏刪的殘留面板與 bot 釘的舊說明一起清掉，群友釘的不動。"""
        await self.post(self.a)
        stray = self.a.add(view=sc.render_panel())
        old_note = self.a.add("**隱私說明**：舊版", pinned=True)
        human_pin = self.a.add("**說明**：群友釘的", author=SimpleNamespace(id=5), pinned=True)
        self.assertEqual("已刪掉面板與置頂的說明。", (await self.unbind(100)).note)
        self.assertFalse({stray.id, old_note.id} & set(self.a.messages), "殘留面板與舊說明都刪掉")
        self.assertEqual([human_pin.content], self.a.kinds())
        self.assertEqual((None,) * 4, self.record())

    async def test_a_note_that_never_got_pinned_is_not_called_pinned(self):
        self.a.pin_fails = True
        with self.assertLogs(sc.logger, "WARNING"):
            await self.post(self.a)
        self.a.pin_fails = False
        self.assertEqual("已刪掉面板與說明。", (await self.unbind(100)).note, "沒釘上的說明不講「置頂的」")

        await self.post(self.a)
        self.assertEqual("已刪掉面板與置頂的說明。", (await self.unbind(100)).note)

    async def test_a_pin_that_fails_for_other_reasons_does_not_ask_for_permissions(self):
        async def pin():
            raise aiohttp.ClientConnectionError("reset")
        real_send = self.a.send

        async def send(content=None, *, view=None):
            message = await real_send(content, view=view)
            if view is None:
                message.pin = pin
            return message
        self.a.send = send
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.post(self.a)
        self.assertEqual("已發面板與說明；⚠️ 置頂失敗，晚點再綁定一次。", text, "連線斷了不是缺權限，也不往外丟")

    async def test_a_note_that_cannot_be_sent_is_not_a_failed_panel(self):
        """面板已經發了、說明發不出去（Discord 出錯、連線斷）：講說明沒發出去，不說成面板發送失敗。"""
        await self.post(self.a)
        real_send = self.a.send
        for error in (discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom"),
                      aiohttp.ClientConnectionError("reset")):
            async def send(content=None, *, view=None, error=error):
                if view is None:
                    raise error
                return await real_send(content, view=view)
            self.a.send = send
            with self.assertLogs(sc.logger, "WARNING"):
                note = await self.registry.apply(self.setting, bot=self.bot, guild=self.guild, channel=self.a)
            self.assertEqual("\n已發面板；⚠️ 置頂的說明沒發出去，晚點再綁一次就會補發。", note, repr(error))
            self.assertEqual(["panel"], self.a.kinds(), "舊的說明刪掉了、新的面板在")
            self.assertEqual((100, None), (self.record()[2], self.record()[3]), "舊說明刪掉了：紀錄清掉，下次不再找它")

        self.a.send = real_send
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a), "再綁一次就補發")
        self.assertEqual(["note", "panel"], self.a.kinds())

    async def test_a_members_pin_notice_for_another_message_is_kept(self):
        """群友釘別則訊息的通知：綁定、解除都不動（bot 只刪自己貼的通知）。"""
        human = SimpleNamespace(id=5)
        human_notice = self.a.notice(1, author=human)
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        self.assertIn(human_notice.id, self.a.messages, "綁定時不刪")
        self.assertEqual("已刪掉面板與置頂的說明。", (await self.unbind(100)).note)
        self.assertIn(human_notice.id, self.a.messages, "解除時也不刪")

    async def test_moving_to_a_channel_with_old_pin_notices_cleans_both(self):
        """A 換到 B：B 以前綁過、留著 bot 的舊釘選通知，也要清掉；刪不掉的講在哪個頻道。"""
        await self.post(self.a)
        chat = self.b.add("聊天", author=SimpleNamespace(id=5))
        old_in_b = self.b.notice(1)
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.b))
        self.assertNotIn(old_in_b.id, self.b.messages, "新頻道上以前留下的通知刪掉")
        self.assertEqual(["note", "panel", chat.content], self.b.kinds())
        self.assertEqual([], self.a.kinds())

        stuck_in_a = self.a.notice(2)
        stuck_in_b = self.b.notice(3)
        self.a.broken.add(stuck_in_a.id)
        self.b.broken.add(stuck_in_b.id)
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.post(self.a)
        self.assertIn("⚠️ 舊的釘選通知沒刪掉，請到原本的頻道與這個頻道手動刪除。", text, "兩邊都有刪不掉的：兩邊都講")

    async def test_rebinding_the_same_channel_sweeps_like_unbinding(self):
        """不先解除、直接再綁：照 id 刪完也翻一次釘選與最近的訊息，舊程式漏刪的舊說明與殘留面板一起清掉；照 id 刪不掉的
        面板不再刪一次（只講一次沒刪掉）。"""
        await self.post(self.a)
        old_note = self.a.add("**隱私說明**：舊版", pinned=True)
        stray = self.a.add(view=sc.render_panel())
        human_pin = self.a.add("**說明**：群友釘的", author=SimpleNamespace(id=5), pinned=True)
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.a))
        self.assertFalse({old_note.id, stray.id} & set(self.a.messages), "舊說明與殘留面板都清掉")
        self.assertEqual(sorted(["note", "panel", human_pin.content]), self.a.kinds())

        panel_id = self.record()[1]
        self.a.broken.add(panel_id)
        with self.assertLogs("utils.panel_bump", "WARNING"):
            text = await self.post(self.a)
        self.assertEqual("已發面板與置頂的說明。\n⚠️ 舊的面板沒刪掉，請到這個頻道手動刪除。", text)
        self.assertEqual(1, self.a.attempts[panel_id], "照 id 刪不掉的那則，翻殘留時不再刪一次")

    async def test_rebinding_elsewhere_when_the_old_channel_is_unreadable_says_go_look(self):
        """換頻道時讀不到原本的頻道：再綁一次也不會回去翻原本的頻道，所以不叫人補權限再綁，請人自己去看。"""
        await self.post(self.a)
        self.a.history_error = self.a.pins_error = discord.Forbidden(SimpleNamespace(status=403, reason="x"), "no")
        with self.assertLogs(level="WARNING"):
            text = await self.post(self.b)
        self.assertEqual("已發面板與置頂的說明。\n⚠️ 讀不到原本的頻道的訊息（缺「檢視頻道」權限），沒辦法確認有沒有舊的"
                         "面板、說明或釘選通知；請到原本的頻道看一下，有的話手動刪除。", text)
        self.assertEqual(["note", "panel"], self.b.kinds())

    async def test_a_panel_that_fails_by_id_is_not_swept_again_on_unbind(self):
        """解除時面板照 id 刪失敗、翻殘留時又碰到同一則：不再刪一次，照實講面板沒刪掉（不說「已刪掉面板…還有面板」），
        紀錄留著下次再刪。"""
        await self.post(self.a)
        panel_id = self.record()[1]
        self.a.flaky.add(panel_id)
        with self.assertLogs("utils.panel_bump", "WARNING"):
            unbound = await self.unbind(100)
        self.assertEqual("已刪掉置頂的說明。\n⚠️ 面板沒有刪掉，請到原本的頻道手動刪除。", unbound.note)
        self.assertEqual(1, self.a.attempts[panel_id])
        self.assertIn(panel_id, self.a.messages)
        self.assertEqual((100, panel_id), self.record()[:2], "面板紀錄留著，下次置底照 id 再刪")

    async def test_an_old_note_left_behind_is_still_found_when_the_new_one_cannot_be_sent(self):
        """舊格式的紀錄（沒記說明在哪個頻道）換到 B 綁、A 的舊說明刪不掉、B 的說明又發不出去：紀錄留著指向 A 的舊說明
        （置底把面板紀錄換成 B 之前先記下 A），下次綁定照紀錄到 A 刪掉。"""
        _, old_note = self.old_binding()
        self.a.broken.add(old_note.id)
        real_send = self.b.send

        async def note_fails(content=None, *, view=None):
            if view is None:
                raise discord.HTTPException(SimpleNamespace(status=500, reason="x"), "boom")
            return await real_send(content, view=view)
        self.b.send = note_fails
        with self.assertLogs(sc.logger, "WARNING"):
            text = await self.post(self.b)
        self.assertTrue(text.startswith("已發面板；⚠️ 置頂的說明沒發出去"), text)
        self.assertIn("⚠️ 舊的說明沒刪掉，請到原本的頻道手動刪除。", text)
        self.assertEqual((200, 100, old_note.id), (self.record()[0], *self.record()[2:]),
                         "面板紀錄換成 B，說明的紀錄還指向 A 的舊說明")

        self.a.broken.clear()
        self.b.send = real_send
        self.assertEqual("已發面板與置頂的說明。", await self.post(self.b))
        self.assertNotIn(old_note.id, self.a.messages, "下次綁定照紀錄到 A 刪掉")
        self.assertEqual(["note", "panel"], self.b.kinds())

    async def test_a_note_deleted_by_id_is_not_called_gone_with_its_channel(self):
        """照 id 刪掉了說明、翻釘選時 Discord 卻回找不到：有一次讀得到就不能說「所在的頻道已經不在」。"""
        await self.post(self.a)
        self.a.pins_error = discord.NotFound(SimpleNamespace(status=404, reason="x"), "unknown channel")
        self.assertEqual("已刪掉面板與置頂的說明。", (await self.unbind(100)).note)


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
    """用量帳的替身：`used` 是這位乾爹這期已用、`pool` 是這期總額已用（總額 `total`、個人上限 `person`），
    `refs` 照工作編號記花費。"""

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
        self.switch = SimpleNamespace(sponsor_research_mode="on", claude_mode="on", openai_mode="off")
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

    async def test_no_gpt_research_quote_or_execution(self):
        _enable_gpt(self)
        self.threads.set_model(THREAD, "gpt-6.2-sol")
        self.assertIn("只支援 Claude", await self.research.order(OWNER, THREAD, "題目"))
        self.assertEqual({}, self.jobs.rows)
        job = replace(_research_job("job-gpt", user=str(OWNER), thread=THREAD), model="gpt-6.2-sol")
        self.jobs.add(job)
        await self.research.run_one(job)
        self.assertEqual("cancelled", self.jobs.get(job.job_id).status)
        self.assertEqual([], self.runner.specs)

    async def test_orders_are_refused_when_paused_elsewhere_or_unreachable(self):
        self.switch.sponsor_research_mode = "off"
        self.assertIn("暫停收單", await self.research.order(OWNER, THREAD, "題目"))
        self.switch.sponsor_research_mode, self.switch.claude_mode = "on", "off"
        self.assertIn("Claude 暫停中", await self.research.order(OWNER, THREAD, "題目"))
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
        from sys_settings import tool_access
        self.assertEqual(tool_access.wire_names(tool_access.allowed_tools("research", "sponsor")), spec.allowed_tools,
                         "放行的工具照授權表的研究那列登記給轉送端點")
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
            (("claude_quota", "user"), None, "你這期的乾爹額度不夠"),
            (("claude_quota", "pool"), None, "這期的 Claude 總額度不夠"),
            (("claude_unavailable", "credit"), None, "Claude 的服務額度不足"),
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

    async def test_a_report_that_cannot_be_built_does_not_fail_a_finished_job(self):
        job_id = await self.queued()
        with mock.patch.object(rs.Research, "_report", side_effect=RuntimeError("組不出來")), \
                self.assertLogs(rs.logger, "ERROR"):
            await self.research.run_one(self.jobs.next_queued())
        job = self.jobs.get(job_id)
        self.assertEqual(("done", 0.42, "completed"), (job.status, job.spent_usd, job.result),
                         "做完、花了錢的那件照記好的結果，不被標成失敗")
        self.assertEqual([], self.runner.cleaned, "做完的不叫 cleanup")
        self.assertEqual([(THREAD, "報告內容\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。\n-# 來源：<https://a.example>")],
                         self.posted, "報告照原樣貼出去；本人新跨過的門檻每期只講一次、用到 Claude 網搜的來源，照樣附上")

    async def test_a_note_that_cannot_be_built_either_does_not_stop_the_report(self):
        job_id = await self.queued()
        with mock.patch.object(rs.Research, "_report", side_effect=RuntimeError("組不出來")), \
                mock.patch.object(rs, "source_note", side_effect=RuntimeError("來源也組不出來")), \
                self.assertLogs(rs.logger, "ERROR"):
            await self.research.run_one(self.jobs.next_queued())
        self.assertEqual("done", self.jobs.get(job_id).status)
        self.assertEqual([(THREAD, "報告內容\n-# 你這期的乾爹額度已用到 80%（$8.00／$10）。")], self.posted,
                         "附不上的那行就算了，報告與門檻照樣貼")

    async def test_a_topic_that_cannot_be_built_fails_the_job_instead_of_blocking_the_queue(self):
        job_id = await self.queued()
        with mock.patch.object(rs, "research_tools", side_effect=RuntimeError("組不出來")), \
                self.assertLogs(rs.logger, "ERROR"):
            await self.research.run_one(self.jobs.next_queued())
        job = self.jobs.get(job_id)
        self.assertEqual(("failed", None, "error"), (job.status, job.topic, job.result))
        self.assertIsNone(self.jobs.next_queued(), "不留在排著：留著會一直排最前面，後面的研究都跑不了")
        self.assertEqual([], self.runner.specs, "沒交給 Hermes")
        self.assertEqual(1, len(self.posted))
        self.assertIn("bot 這邊出了錯", self.posted[0][1], "在串裡說一句")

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
        # 研究比夜間那件晚排進來，照樣排在前面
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
        """Hermes 不知道今天幾號：題目前面加日期，「最近」「上週」換成日期範圍。"""
        text = rs.dated_topic("最近和上週的卡池", NOW)
        self.assertIn("今天是 2026-11-26", text)
        self.assertIn("「最近」指 2026-11-12～2026-11-26。", text)
        self.assertIn("「上週」指 2026-11-16～2026-11-22。", text)
        self.assertTrue(text.endswith("最近和上週的卡池"))
        self.assertNotIn("上週", rs.dated_topic("卡池", NOW))

    def test_other_spellings_of_last_week_are_spelled_out_too(self):
        self.assertIn("「上週」指 2026-11-16～2026-11-22。", rs.dated_topic("上周的卡池", NOW))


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
        # 工作編號照真的長相（job-<uuid>），按鈕 custom_id 的範本才認得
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
