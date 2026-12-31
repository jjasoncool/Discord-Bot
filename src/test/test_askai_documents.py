"""/askai 高階做檔的交檔處（`commands/askai_documents.py`）。
回答與交檔那則是公開的，所以花費、門檻、跟錢有關的原因只給本人。

守的底線：
  - 公開那則回覆回答的最後一段、不 @ 人、只附成品，不寫花費與跟錢有關的原因；重啟時做到一半只講檔沒做完
  - 只給本人的：花費與他自己的門檻（別人的、這期總額的不給）；互動過期或送不出去改私訊，私訊送不到只記 log
  - 沒有回答可回覆、或公開那則貼不出去：不公開貼，檔私訊給本人，放不進私訊上限的寫在文字裡
  - bot 在這個頻道貼得了附檔與回覆、發問者自己也能附加檔案，才給做檔工具
  - 一題結束：有貼出回答才放行交檔；一段都沒貼出去就在背景取消這一輪；bot 停機中不動，留給重啟收尾

同檔另驗補充、選圖與等候按鈕只接受本人確認，線上代判兩輪共用預扣上限。頻道、互動、私訊與做檔服務都是假的。
"""
import asyncio
import logging
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from commands import askai_documents as ad, llm_commands as lc  # noqa: E402
from utils import output_intent  # noqa: E402
from services.claude_documents import DOCUMENT_FEATURE, REASONS, Delivery, DocFile, DocOrder  # noqa: E402
from services.claude_usage import SPONSOR, Charge, Notice, notice_line  # noqa: E402
from utils.discord_content import DM_UPLOAD_LIMIT, channel_url, masked_link  # noqa: E402
from utils.discord_members import bot_owner_id  # noqa: E402

ASKER, OTHER = 4242, 777
CHANNEL, GUILD, OTHER_GUILD = 5001, 6001, 6002
#: 回答貼出去的兩段：第一段 901、最後一段 902；回覆對象從最後一段往前排
FIRST_PART, LAST_PART = 901, 902
MB = 1024 * 1024
OWN = Notice(f"user:{ASKER}", 0.8, 8.0, 10.0)
OTHERS = Notice(f"user:{OTHER}", 0.8, 8.0, 10.0)
POOL = Notice("pool", 0.8, 80.0, 100.0)
#: 開單時跟錢有關的拒絕（服務給本人的那句原話）
MONEY = "做不了：額度不夠（剩 $0.10；做一份最少要 $0.50，還要留 $1.00 給這次的回答）"


def _discord_error(status, code, message, errors=None):
    """Discord 回的錯誤（discord.py 照回應的 JSON 組 code 與 text）。"""
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"),
                                 {"code": code, "message": message, **({"errors": errors} if errors else {})})


def _reply_gone():
    """回覆一則已經不在的訊息、又要求它在時 Discord 回的錯：400、表單錯誤落在 message_reference。"""
    return _discord_error(400, 50035, "Invalid Form Body", {"message_reference": {"_errors": [
        {"code": "MESSAGE_REFERENCE_UNKNOWN_MESSAGE", "message": "Unknown message"}]}})


def _read(files):
    """送出的附件（檔名, 內容）。"""
    return [(item.filename, item.fp.read()) for item in files or []]


class _Message:
    def __init__(self, message_id, channel_id):
        self.id = message_id
        self.jump_url = channel_url(GUILD, channel_id, message_id)


class _Channel:
    """`get_partial_messageable` 拿到的頻道：送出的每一則記下來；回覆一則不在的訊息、又要求它在時跟 Discord 一樣拒絕。"""

    def __init__(self, channel_id=CHANNEL, *, gone=(), fail=None):
        self.id = channel_id
        self.gone = set(gone)
        self.fail = fail
        self.sent = []
        self.refused = []
        self.next_id = 9000

    async def send(self, content=None, *, reference=None, files=None, **kwargs):
        await asyncio.sleep(0)
        if self.fail is not None:
            raise self.fail
        if reference is not None and reference.message_id in self.gone:
            self.refused.append(reference.message_id)
            raise _reply_gone()
        self.next_id += 1
        self.sent.append(SimpleNamespace(content=content, reference=reference, files=_read(files), kwargs=kwargs))
        return _Message(self.next_id, self.id)


class _User:
    def __init__(self, user_id=ASKER, *, dm_closed=False):
        self.id = user_id
        self.name = "乾爹"
        self.dm_closed = dm_closed
        self.dms = []

    async def send(self, **kwargs):
        await asyncio.sleep(0)
        if self.dm_closed:
            raise discord.Forbidden(SimpleNamespace(status=403, reason="x"), "Cannot send messages to this user")
        self.dms.append(SimpleNamespace(content=kwargs.get("content"), files=_read(kwargs.get("files"))))
        return SimpleNamespace(id=len(self.dms))


class _Guild:
    def __init__(self, guild_id=GUILD, *, limit=25 * MB, members=()):
        self.id = guild_id
        self.filesize_limit = limit
        self.owner_id = bot_owner_id()
        self.members = {member.id: member for member in members}

    def get_member(self, user_id):
        return self.members.get(user_id)

    async def fetch_member(self, user_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown Member")


class _Client:
    def __init__(self, *, guilds=(), channels=(), closed=False):
        self.guilds = list(guilds)
        self.channels = {channel.id: channel for channel in channels}
        self.closed = closed
        self.partial = []

    def get_partial_messageable(self, channel_id, *, guild_id=None):
        self.partial.append((channel_id, guild_id))
        return self.channels[channel_id]

    def is_closed(self):
        return self.closed

    def get_user(self, user_id):
        return None

    async def fetch_user(self, user_id):
        raise discord.NotFound(SimpleNamespace(status=404, reason="x"), "Unknown User")


class _Followup:
    def __init__(self, fail=None):
        self.fail = fail
        self.sent = []

    async def send(self, content=None, **kwargs):
        await asyncio.sleep(0)
        if self.fail is not None:
            raise self.fail
        self.sent.append(SimpleNamespace(content=content, kwargs=kwargs))


class _Interaction:
    def __init__(self, client, guild, *, expired=False, channel=None, app=None, perms=None, followup=None):
        self.client = client
        self.guild = guild
        self.channel_id = CHANNEL
        self.user = SimpleNamespace(id=ASKER)
        self.followup = followup or _Followup()
        self.expired = expired
        self.channel = channel if channel is not None else SimpleNamespace(type=discord.ChannelType.text)
        self.app_permissions = app
        self.permissions = perms

    def is_expired(self):
        return self.expired


def _order(origin=None, *, targets=(LAST_PART, FIRST_PART), formats=("docx",), spent=0.0, notices=()):
    """一張 /askai 的做檔單（服務開的那種）；做檔本身在 test_claude_documents 測。"""
    return DocOrder(order_id="doc-1", feature=ad.FEATURE,
                    charge=Charge(SPONSOR, DOCUMENT_FEATURE, user_id=str(ASKER), ref="ask-4242-1"),
                    thread_id=CHANNEL, formats=tuple(formats), reply_targets=list(targets), lock=ad.lock_for(ASKER),
                    origin=origin, spent_usd=spent, notices=list(notices))


def _delivery(**kwargs):
    values = dict(files=[DocFile("docx", "配隊.docx", b"PK-docx")], failed={}, too_big={},
                  draft=DocFile("md", "配隊.md", "# 配隊".encode("utf-8")), cost_usd=0.3, notices=[])
    values.update(kwargs)
    return Delivery(**values)


class DeskTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.user = _User()
        self.guild = _Guild(members=[self.user])
        self.channel = _Channel()
        self.client = _Client(guilds=[self.guild], channels=[self.channel])
        self.desk = ad.AskaiDocumentDesk(self.client)
        self.interaction = _Interaction(self.client, self.guild)

    async def deliver(self, order, delivery):
        return await asyncio.wait_for(self.desk.deliver(order, delivery), 2)


class PublicPostTests(DeskTestBase):
    """公開那則：回覆回答的最後一段、只附成品、不 @、不寫錢。"""

    async def test_files_reply_to_the_last_part_without_pinging_or_money(self):
        self.assertTrue(await self.deliver(_order(self.interaction), _delivery()))
        self.assertEqual([(CHANNEL, GUILD)], self.client.partial, "交在下指令的頻道")
        post = self.channel.sent[-1]
        self.assertEqual(LAST_PART, post.reference.message_id)
        self.assertEqual(discord.AllowedMentions.none().to_dict(), post.kwargs["allowed_mentions"].to_dict())
        self.assertEqual([("配隊.docx", b"PK-docx")], post.files, "不附原稿")
        self.assertEqual("做好了：配隊.docx", post.content)
        self.assertNotIn("$", post.content)

    async def test_a_deleted_last_part_moves_to_the_part_before_with_whole_files(self):
        self.channel.gone = {LAST_PART}
        self.assertTrue(await self.deliver(_order(self.interaction), _delivery()))
        self.assertEqual([LAST_PART], self.channel.refused)
        self.assertEqual(FIRST_PART, self.channel.sent[-1].reference.message_id)
        self.assertEqual([("配隊.docx", b"PK-docx")], self.channel.sent[-1].files)

    async def test_money_reasons_stay_out_of_the_public_message(self):
        delivery = _delivery(failed={"pdf": REASONS["low_budget"], "pptx": REASONS["timeout"]},
                             unfinished={"docx": REASONS["usd_cap"]})
        order = _order(self.interaction, formats=("docx", "pdf", "pptx"))
        self.assertTrue(await self.deliver(order, delivery))
        public = self.channel.sent[-1].content
        self.assertEqual(["做好了：配隊.docx", "Word 可能沒做完，先附上做到的版本", "PDF 沒做成", "簡報 沒做成：做太久"],
                         public.splitlines())
        private = self.interaction.followup.sent[-1].content
        self.assertIn("Word 可能沒做完：超過這份的上限", private)
        self.assertIn("PDF 沒做成：剩的額度不夠做完這份", private)
        self.assertNotIn("做太久", private, "公開那則講過的不再講")

    async def test_too_big_asks_to_ask_again(self):
        delivery = _delivery(too_big={"pptx": (30 * MB, 24 * MB)})
        self.assertTrue(await self.deliver(_order(self.interaction, formats=("docx", "pptx")), delivery))
        self.assertEqual("簡報 太大（30.0 MB，這裡上限 24.0 MB）" + ad.TOO_BIG_TAIL,
                         self.channel.sent[-1].content.splitlines()[-1])

    async def test_interrupted_says_one_line_publicly_and_the_cost_by_dm(self):
        delivery = _delivery(files=[], draft=None, cost_usd=1.5, notices=[OWN, OTHERS, POOL], interrupted=True,
                             reserved_cost=True)
        await self.deliver(_order(None), delivery)
        post = self.channel.sent[-1]
        self.assertEqual(ad.INTERRUPTED_PUBLIC, post.content)
        self.assertEqual(LAST_PART, post.reference.message_id)
        self.assertEqual([], post.files)
        link = masked_link("那題的回答", channel_url(GUILD, CHANNEL, FIRST_PART))
        self.assertEqual([f"/askai 做檔：{link}", "做檔中斷（bot 重新啟動），這份照上限記 $1.50", notice_line(OWN)],
                         self.user.dms[-1].content.splitlines())
        self.assertEqual(1, len(self.user.dms))

    async def test_interrupted_before_the_answer_posts_nothing(self):
        delivery = _delivery(files=[], draft=None, cost_usd=1.5, interrupted=True, reserved_cost=False)
        self.assertFalse(await self.deliver(_order(None, targets=()), delivery))
        self.assertEqual([], self.channel.sent)
        self.assertEqual([f"/askai 做檔：{masked_link('問那題的頻道', channel_url(GUILD, CHANNEL))}",
                          "做檔中斷（bot 重新啟動），這份記 $1.50"], self.user.dms[-1].content.splitlines())
        self.assertEqual(1, len(self.user.dms))


class UnpostedTests(DeskTestBase):
    """沒有回答可以回覆、或公開那則貼不出去：檔私訊給本人。"""

    async def test_no_answer_to_reply_to_posts_nothing_and_dms_the_files(self):
        self.assertFalse(await self.deliver(_order(None, targets=()), _delivery(notices=[OWN])))
        self.assertEqual([], self.channel.sent, "沒有回答可以掛就不公開貼")
        text, files = self.user.dms
        self.assertEqual([f"/askai 做檔：{masked_link('問那題的頻道', channel_url(GUILD, CHANNEL))}",
                          "檔沒貼在頻道裡（那題的回答沒貼出來）", "做好了：配隊.docx",
                          "這份檔花了 $0.30（記在你的乾爹額度）", notice_line(OWN)], text.content.splitlines())
        self.assertEqual([], text.files, "先送文字")
        self.assertEqual([("配隊.docx", b"PK-docx")], files.files, "再送檔，不附原稿")

    async def test_a_failed_post_dms_what_fits_and_names_the_rest(self):
        self.channel.fail = _discord_error(403, 50013, "Missing Permissions")
        big = DocFile("pdf", "配隊.pdf", b"x" * (DM_UPLOAD_LIMIT + 1))
        delivery = _delivery(files=[DocFile("docx", "配隊.docx", b"PK-docx"), big],
                             failed={"pptx": REASONS["low_budget"]})
        order = _order(self.interaction, formats=("docx", "pdf", "pptx"))
        with self.assertLogs(ad.logger, "WARNING"):
            self.assertFalse(await self.deliver(order, delivery))
        self.assertEqual([], self.interaction.followup.sent, "要附檔就走私訊")
        text, files = self.user.dms
        lines = text.content.splitlines()
        self.assertEqual(f"/askai 做檔：{masked_link('那題的回答', channel_url(GUILD, CHANNEL, FIRST_PART))}", lines[0])
        self.assertIn("檔沒貼在頻道裡（貼不進那個頻道）", lines)
        self.assertIn("簡報 沒做成：剩的額度不夠做完這份", lines, "私訊裡跟錢有關的原因照寫")
        size = (DM_UPLOAD_LIMIT + 1) / MB
        self.assertIn(f"配隊.pdf 太大（{size:.1f} MB），私訊放不下（上限 {DM_UPLOAD_LIMIT / MB:.1f} MB）", lines)
        self.assertEqual([("配隊.docx", b"PK-docx")], files.files)

    async def test_nothing_fits_in_a_dm_sends_only_the_text(self):
        self.channel.fail = _discord_error(503, 0, "Service Unavailable")
        big = DocFile("docx", "配隊.docx", b"x" * (DM_UPLOAD_LIMIT + 1))
        with self.assertLogs(ad.logger, "WARNING"):
            self.assertFalse(await self.deliver(_order(self.interaction), _delivery(files=[big])))
        self.assertEqual(1, len(self.user.dms), "沒有放得進的檔就不送空的那則")
        self.assertIn("配隊.docx 太大", self.user.dms[0].content)


class AskerMessageTests(DeskTestBase):
    """只給本人的那則：互動還在用只有本人看得到的一則，不然私訊。"""

    async def test_a_live_interaction_gets_an_ephemeral_message_with_the_cost_and_own_notices(self):
        self.assertTrue(await self.deliver(_order(self.interaction), _delivery(notices=[OWN, OTHERS, POOL])))
        message = self.interaction.followup.sent[-1]
        self.assertTrue(message.kwargs["ephemeral"])
        self.assertEqual(discord.AllowedMentions.none().to_dict(), message.kwargs["allowed_mentions"].to_dict())
        self.assertEqual(["這份檔花了 $0.30（記在你的乾爹額度）", notice_line(OWN)], message.content.splitlines())
        self.assertEqual([], self.user.dms)

    async def test_an_expired_interaction_goes_by_dm_with_a_link_to_the_files(self):
        self.interaction.expired = True
        self.assertTrue(await self.deliver(_order(self.interaction), _delivery()))
        self.assertEqual([], self.interaction.followup.sent)
        posted = self.channel.sent[-1]
        self.assertEqual(1, len(self.user.dms))
        link = masked_link("做好的檔", channel_url(GUILD, CHANNEL, self.channel.next_id))
        self.assertEqual([f"/askai 做檔：{link}", "這份檔花了 $0.30（記在你的乾爹額度）"],
                         self.user.dms[0].content.splitlines())
        self.assertNotIn("$", posted.content)

    async def test_an_ephemeral_send_error_falls_back_to_a_dm(self):
        self.interaction.followup.fail = _discord_error(404, 10015, "Unknown Webhook")
        with self.assertLogs(ad.logger, "INFO") as logs:
            self.assertTrue(await self.deliver(_order(self.interaction), _delivery()))
        self.assertTrue(any("改私訊" in line for line in logs.output))
        self.assertIn("這份檔花了 $0.30（記在你的乾爹額度）", self.user.dms[-1].content)

    async def test_a_dm_that_cannot_be_sent_is_only_logged(self):
        self.user.dm_closed = True
        with self.assertLogs(ad.logger, "INFO") as logs:
            self.assertTrue(await self.deliver(_order(None), _delivery()))
        self.assertTrue(any("本人那則沒送到" in line for line in logs.output))
        self.assertEqual({logging.INFO}, {record.levelno for record in logs.records})
        self.assertEqual(1, len(self.channel.sent), "公開那則照樣貼")


class UploadLimitTests(DeskTestBase):
    """回 None 時做檔服務就不下載、不交檔；斷言裡扣的 512 KB 是 upload_limit 留給整個請求的餘裕。"""

    async def test_the_interactions_guild_then_the_main_guild_then_none(self):
        boosted = _Guild(OTHER_GUILD, limit=100 * MB)
        self.interaction.guild = boosted
        self.assertEqual(100 * MB - 512 * 1024, await self.desk.upload_limit(_order(self.interaction)))
        self.assertEqual(25 * MB - 512 * 1024, await self.desk.upload_limit(_order(None)), "重啟後照主伺服器")
        self.client.guilds = []
        self.assertIsNone(await self.desk.upload_limit(_order(None)))


_BOT_NEEDS = ("view_channel", "attach_files", "read_message_history", "send_messages")


def _perms(*names, **flags):
    return discord.Permissions(**{name: True for name in names}, **flags)


class FilesPostableTests(unittest.TestCase):
    """bot 與發問者都貼得了檔才給做檔工具。"""

    def postable(self, *, channel=None, app=None, perms=None):
        interaction = _Interaction(_Client(), _Guild(), channel=channel,
                                   app=app if app is not None else _perms(*_BOT_NEEDS),
                                   perms=perms if perms is not None else _perms("attach_files"))
        return ad.files_postable(interaction)

    def test_a_text_channel_with_every_permission_is_postable(self):
        self.assertTrue(self.postable())

    def test_each_missing_bot_permission_is_not(self):
        for name in _BOT_NEEDS:
            with self.subTest(missing=name):
                self.assertFalse(self.postable(app=_perms(*(n for n in _BOT_NEEDS if n != name))))

    def test_the_asker_has_to_be_able_to_attach_files(self):
        self.assertFalse(self.postable(perms=_perms("send_messages")))

    def test_threads_need_send_messages_in_threads(self):
        thread = SimpleNamespace(type=discord.ChannelType.public_thread, locked=False)
        in_threads = _perms("view_channel", "attach_files", "read_message_history", "send_messages_in_threads")
        self.assertTrue(self.postable(channel=thread, app=in_threads))
        self.assertFalse(self.postable(channel=thread, app=_perms(*_BOT_NEEDS)))

    def test_a_locked_thread_needs_manage_threads(self):
        thread = SimpleNamespace(type=discord.ChannelType.public_thread, locked=True)
        base = ("view_channel", "attach_files", "read_message_history", "send_messages_in_threads")
        self.assertFalse(self.postable(channel=thread, app=_perms(*base)))
        self.assertTrue(self.postable(channel=thread, app=_perms(*base, "manage_threads")))

    def test_a_private_thread_needs_the_bot_in_it_or_manage_threads(self):
        base = ("view_channel", "attach_files", "read_message_history", "send_messages_in_threads")
        outside = SimpleNamespace(type=discord.ChannelType.private_thread, locked=False, me=None)
        inside = SimpleNamespace(type=discord.ChannelType.private_thread, locked=False, me=object())
        self.assertFalse(self.postable(channel=outside, app=_perms(*base)))
        self.assertTrue(self.postable(channel=inside, app=_perms(*base)))
        self.assertTrue(self.postable(channel=outside, app=_perms(*base, "manage_threads")))


class _Orders:
    """假的做檔服務：`cancel_round` 回事先指定的「這次停在交檔之前」的單。"""

    def __init__(self, stopped=()):
        self.stopped = list(stopped)
        self.rounds = []
        self.called = asyncio.Event()

    async def cancel_round(self, docs):
        await asyncio.sleep(0)
        docs.cancelled = docs.closed = True
        self.rounds.append(docs)
        self.called.set()
        return list(self.stopped)


class RoundTests(DeskTestBase):
    """一題的一輪：交檔在下指令的頻道、一人一把鍵；結束時放行或取消。"""

    def test_a_round_delivers_in_the_channel_with_one_key_per_person(self):
        docs = ad.document_round(self.interaction)
        self.assertEqual((CHANNEL, [], f"askai:{ASKER}"), (docs.thread_id, docs.reply_targets, docs.lock))
        self.assertIs(self.interaction, docs.origin)
        self.assertEqual(ad.lock_for(ASKER), docs.lock)

    async def test_ending_with_an_answer_hands_over_from_the_last_part(self):
        orders = _Orders()
        docs = ad.document_round(self.interaction)
        order = _order(self.interaction, targets=())
        docs.add(order)
        sent = [SimpleNamespace(id=FIRST_PART), SimpleNamespace(id=LAST_PART), SimpleNamespace(id=None)]
        with mock.patch.object(ad, "get_document_orders", return_value=orders):
            ad.end_round(self.interaction, docs, sent)
            await asyncio.sleep(0)
        self.assertTrue(order.handed_over.is_set())
        self.assertEqual([LAST_PART, FIRST_PART], order.reply_targets)
        self.assertEqual([], orders.rounds)

    async def test_ending_without_an_answer_cancels_the_round_in_the_background(self):
        orders = _Orders()
        docs = ad.document_round(self.interaction)
        order = _order(self.interaction, targets=())
        docs.add(order)
        with mock.patch.object(ad, "get_document_orders", return_value=orders):
            ad.end_round(self.interaction, docs, [])
            await asyncio.wait_for(orders.called.wait(), 2)
        self.assertEqual([docs], orders.rounds)
        self.assertFalse(order.handed_over.is_set())

    async def test_a_money_refusal_after_the_answer_goes_to_the_asker_alone(self):
        """回答是公開的：這一輪的跟錢有關的拒絕只給本人；回答那邊已經拿走要送的之後才來的，在背景另送一則。"""
        docs = ad.document_round(self.interaction)
        self.assertTrue(docs.private_money)
        self.assertEqual([], docs.take_private_notes(), "回答那邊送過了")
        docs.note_private(MONEY)
        for _ in range(10):
            await asyncio.sleep(0)
        self.assertEqual([f"-# {MONEY}"], [message.content for message in self.interaction.followup.sent])
        self.assertTrue(self.interaction.followup.sent[0].kwargs["ephemeral"])
        self.assertEqual([], self.channel.sent, "不公開貼")

    async def test_a_money_refusal_left_when_the_answer_broke_off_is_still_told(self):
        """回答送到一半出錯：跟回答一起送的那則沒送成，結束時照樣只給本人。"""
        docs = ad.document_round(self.interaction)
        docs.note_private(MONEY)
        with mock.patch.object(ad, "get_document_orders", return_value=_Orders()):
            ad.end_round(self.interaction, docs, [SimpleNamespace(id=LAST_PART)])
            for _ in range(10):
                await asyncio.sleep(0)
        self.assertEqual([f"-# {MONEY}"], [message.content for message in self.interaction.followup.sent])
        self.assertTrue(self.interaction.followup.sent[0].kwargs["ephemeral"])
        self.assertEqual([], docs.private_notes)

    async def test_nothing_happens_while_the_bot_shuts_down(self):
        orders = _Orders()
        self.client.closed = True
        docs = ad.document_round(self.interaction)
        order = _order(self.interaction, targets=())
        docs.add(order)
        with mock.patch.object(ad, "get_document_orders", return_value=orders):
            for sent in ([SimpleNamespace(id=LAST_PART)], []):
                ad.end_round(self.interaction, docs, sent)
            for _ in range(5):
                await asyncio.sleep(0)
        self.assertEqual([], orders.rounds)
        self.assertFalse(docs.closed)
        self.assertFalse(order.handed_over.is_set(), "單留給重啟收尾")


class CancelTests(DeskTestBase):
    """取消一輪：只對這次停在交檔之前、花了錢或跨了本人門檻的單講，只講給本人。"""

    async def cancel(self, docs, stopped):
        orders = _Orders(stopped)
        with mock.patch.object(ad, "get_document_orders", return_value=orders):
            await asyncio.wait_for(ad.cancel_round(self.client, docs), 2)
        self.assertEqual([docs], orders.rounds)

    async def test_only_orders_stopped_before_delivery_that_cost_something_are_told(self):
        docs = ad.document_round(self.interaction)
        spent = _order(self.interaction, targets=(), spent=0.4, notices=[OWN, POOL])
        free = _order(self.interaction, targets=())
        delivered = _order(self.interaction, targets=(), spent=1.0)
        crossed = _order(self.interaction, targets=(), notices=[OWN, OTHERS])
        for order in (spent, free, delivered, crossed):
            docs.add(order)
        await self.cancel(docs, [spent, free, crossed])
        told = [message.content.splitlines() for message in self.interaction.followup.sent]
        self.assertEqual([["這題取消了，檔也不貼了；這份記 $0.40", notice_line(OWN)],
                          ["這題取消了，檔也不貼了；這份記 $0.00", notice_line(OWN)]], told)
        self.assertTrue(all(message.kwargs["ephemeral"] for message in self.interaction.followup.sent))
        self.assertEqual([], self.channel.sent, "不公開講")

    async def test_a_money_refusal_is_told_only_to_the_asker_when_no_answer_was_posted(self):
        docs = ad.document_round(self.interaction)
        docs.note_private(MONEY)
        await self.cancel(docs, [])
        self.assertEqual([[f"-# {MONEY}"]], [message.content.splitlines() for message in self.interaction.followup.sent])
        self.assertTrue(self.interaction.followup.sent[0].kwargs["ephemeral"])
        self.assertEqual([], self.channel.sent, "不公開講")

    async def test_a_money_refusal_after_the_interaction_expired_goes_by_dm(self):
        self.interaction.expired = True
        docs = ad.document_round(self.interaction)
        docs.note_private(MONEY)
        await self.cancel(docs, [])
        link = masked_link("問那題的頻道", channel_url(GUILD, CHANNEL))
        self.assertEqual([f"/askai 做檔：{link}", f"-# {MONEY}"], self.user.dms[-1].content.splitlines())
        self.assertEqual([], self.interaction.followup.sent)

    async def test_a_cancel_after_the_interaction_expired_goes_by_dm(self):
        self.interaction.expired = True
        docs = ad.document_round(self.interaction)
        order = _order(self.interaction, targets=(), spent=0.4)
        docs.add(order)
        await self.cancel(docs, [order])
        link = masked_link("問那題的頻道", channel_url(GUILD, CHANNEL))
        self.assertEqual([f"/askai 做檔：{link}", "這題取消了，檔也不貼了；這份記 $0.40"],
                         self.user.dms[-1].content.splitlines())


class GpuChoiceTests(unittest.IsolatedAsyncioTestCase):
    """用真正的排隊狀態和按鈕搭配假 Discord，檢查交棒和付費同意不會同時生效。"""

    def choice(self, send, **changes):
        options = dict(scope=(GUILD, CHANNEL, ASKER), send=send, model="測試模型", remaining=0.057, rounds=1,
                       private_thread=False, busy=True)
        return ad.gpu_choice(**{**options, **changes})

    async def show(self, **changes):
        self.message = mock.AsyncMock()
        send = mock.AsyncMock(return_value=self.message)
        self.task = asyncio.create_task(self.choice(send, **changes))
        self.addAsyncCleanup(self.finish)
        await asyncio.sleep(0)
        send.assert_awaited_once()
        self.text = send.await_args.args[0]
        self.view = send.await_args.kwargs["view"]
        self.buttons = {button.label: button for button in self.view.children}

    async def finish(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)

    async def result(self):
        return await asyncio.wait_for(self.task, 2)

    def pending(self):
        turn = asyncio.Event()

        async def request(*, gate_wait_seconds, gate_acquired):
            await turn.wait()
            gate_acquired()

        pending = output_intent.PendingGpu(request)

        async def cleanup():
            pending.task.cancel()
            await asyncio.gather(pending.task, return_exceptions=True)

        self.addAsyncCleanup(cleanup)
        return turn, pending

    async def test_acquiring_before_send_skips_the_buttons(self):
        turn, pending = self.pending()
        turn.set()
        await pending.task
        send = mock.AsyncMock()
        self.assertEqual("local", await self.choice(send, pending=pending))
        send.assert_not_awaited()

    async def test_acquiring_while_sending_a_prompt_closes_it_even_if_edit_fails(self):
        turn, pending = self.pending()
        message = mock.AsyncMock()
        message.edit.side_effect = _reply_gone()

        async def sending(text, *, view):
            self.assertFalse(view.is_finished())
            turn.set()
            await pending.task
            return message

        result = await asyncio.wait_for(self.choice(sending, pending=pending), 2)
        self.assertEqual("local", result)
        message.edit.assert_awaited_once()
        self.assertIsNone(message.edit.await_args.kwargs["view"])
        self.assertIn("輪到", message.edit.await_args.kwargs["content"])
        self.assertFalse(pending.withdrawn)

    async def test_auto_start_retires_a_prompt_and_rejects_late_clicks(self):
        turn, pending = self.pending()
        await self.show(pending=pending, private_thread=True)
        self.assertIn("原順位", self.text)
        self.assertIn("自動", self.text)
        self.assertNotIn("逾時會取消", self.text)
        self.assertFalse(self.task.done())
        turn.set()
        self.assertEqual("local", await self.result())
        self.assertTrue(self.message.edit.await_args.kwargs["content"].startswith("-# "))
        for label in ("線上代判", "取消"):
            owner = RevisionTests.origin()
            await self.buttons[label].callback(owner)
            owner.response.edit_message.assert_not_awaited()
            owner.response.send_message.assert_awaited_once()
            self.assertNotIn("重新提問", owner.response.send_message.await_args.args[0])
        self.assertFalse(pending.withdrawn)

    async def test_handoff_during_wait_ack_cannot_be_overwritten_by_the_waiting_prompt(self):
        turn, pending = self.pending()
        await self.show(pending=pending)
        owner = RevisionTests.origin()

        async def handoff():
            turn.set()
            await pending.task
            return object()

        owner.response.defer.side_effect = handoff
        await self.buttons["繼續等待"].callback(owner)
        owner.response.edit_message.assert_not_awaited()
        self.assertEqual("local", await self.result())
        self.message.edit.assert_awaited_once()
        self.assertIn("輪到", self.message.edit.await_args.kwargs["content"])

    async def test_same_tick_handoff_wins_even_before_the_ready_callback_runs(self):
        for label in ("線上代判", "取消"):
            with self.subTest(label=label):
                _, pending = self.pending()
                await self.show(pending=pending)
                pending.ready.set_result(None)
                owner = RevisionTests.origin()
                await self.buttons[label].callback(owner)
                self.assertEqual("local", await self.result())
                owner.response.edit_message.assert_not_awaited()
                self.assertFalse(pending.withdrawn)

    async def test_only_a_successful_withdrawal_can_switch_to_online_or_cancel(self):
        for label, result in (("線上代判", "online"), ("取消", "cancel")):
            with self.subTest(label=label):
                _, pending = self.pending()
                await self.show(pending=pending)
                other = RevisionTests.origin(uid=OTHER)
                await self.buttons[label].callback(other)
                self.assertFalse(pending.withdrawn)
                owner = RevisionTests.origin()

                async def acknowledge(**kwargs):
                    self.assertTrue(pending.withdrawn, "等 Discord 確認期間不可再取得本地執行權")
                    self.assertFalse(self.task.done())
                    return object()

                owner.response.edit_message.side_effect = acknowledge
                await self.buttons[label].callback(owner)
                self.assertEqual(result, await self.result())
                self.assertFalse(pending.ready.done())

                _, pending = self.pending()
                await self.show(pending=pending)
                owner = RevisionTests.origin()
                with mock.patch.object(pending, "withdraw", return_value=False):
                    await self.buttons[label].callback(owner)
                self.assertEqual("local", await self.result())
                owner.response.edit_message.assert_not_awaited()

    async def test_wait_button_or_no_click_keeps_the_same_request_queued(self):
        for cause in ("等待", "按鈕逾時", "整體逾時"):
            with self.subTest(cause=cause):
                turn, pending = self.pending()
                with mock.patch.object(ad, "_CHOICE_SECONDS", 0 if cause == "整體逾時" else 60):
                    await self.show(pending=pending)
                    if cause == "等待":
                        await self.buttons["繼續等待"].callback(RevisionTests.origin())
                    elif cause == "按鈕逾時":
                        await self.view.on_timeout()
                    self.assertEqual("wait", await self.result())
                if cause != "等待":
                    self.message.edit.assert_awaited_once()
                    self.assertIn("保留原順位", self.message.edit.await_args.kwargs["content"])
                self.assertFalse(pending.withdrawn)
                self.assertFalse(pending.ready.done())
                turn.set()
                await pending.task
                self.assertTrue(pending.ready.done())

    async def test_payment_needs_discord_ack_after_leaving_the_queue(self):
        _, pending = self.pending()
        await self.show(pending=pending)
        owner = RevisionTests.origin()
        owner.response.edit_message.side_effect = TimeoutError
        await self.buttons["線上代判"].callback(owner)
        self.assertEqual("cancel", await self.result())
        self.assertTrue(pending.withdrawn)
        self.assertFalse(pending.ready.done())

    async def test_wait_ack_failure_cannot_cancel_the_original_request(self):
        turn, pending = self.pending()
        await self.show(pending=pending)
        owner = RevisionTests.origin()
        owner.response.defer.side_effect = TimeoutError
        await self.buttons["繼續等待"].callback(owner)
        self.assertEqual("wait", await self.result())
        self.assertFalse(pending.withdrawn)
        self.assertNotIn("取消", self.message.edit.await_args.kwargs["content"])
        turn.set()
        await pending.task
        self.assertTrue(pending.ready.done())

    async def test_cancellation_withdraws_before_waiting_for_the_discord_edit(self):
        turn, pending = self.pending()
        await self.show(pending=pending)

        async def editing(**kwargs):
            self.assertTrue(pending.withdrawn)
            turn.set()
            await asyncio.gather(pending.task, return_exceptions=True)
            self.assertFalse(pending.ready.done())

        self.message.edit.side_effect = editing
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.result()
        self.message.edit.assert_awaited_once()

    async def test_bad_delivery_cannot_be_mistaken_for_a_pending_prompt_timeout(self):
        for send in (mock.AsyncMock(return_value=None), mock.AsyncMock(side_effect=TimeoutError)):
            _, pending = self.pending()
            self.assertEqual("cancel", await self.choice(send, pending=pending))
            self.assertFalse(pending.ready.done())

    async def test_only_the_asker_in_the_original_channel_can_choose(self):
        await self.show()
        self.assertEqual({"繼續等待", "線上代判", "取消"}, set(self.buttons))
        self.assertIn(f"{output_intent.GPU_WAIT_SECONDS} 秒", self.text)
        self.assertIn(f"再排隊 {output_intent.GPU_RETRY_SECONDS} 秒", self.text)
        self.assertIn("仍未輪到就顯示選項", self.text)
        self.assertFalse(self.text.startswith("-# "))
        for other in (RevisionTests.origin(uid=OTHER), RevisionTests.origin(guild_id=OTHER_GUILD),
                      RevisionTests.origin(channel_id=1)):
            await self.buttons["線上代判"].callback(other)
            other.response.send_message.assert_awaited_once()
            self.assertTrue(other.response.send_message.await_args.kwargs["ephemeral"])
            other.response.edit_message.assert_not_awaited()
            self.assertFalse(self.view.is_finished())
        owner = RevisionTests.origin()
        await self.buttons["繼續等待"].callback(owner)
        self.assertEqual("wait", await self.result())
        self.assertIsNone(owner.response.edit_message.await_args.kwargs["view"])

    async def test_private_thread_shows_the_remaining_allowance_and_keeps_the_choice_out_of_chat(self):
        await self.show(private_thread=True, busy=False)
        self.assertTrue(self.text.startswith("-# "))
        self.assertNotIn("\n", self.text)
        for word in ("暫時無法", "重試", "原題", "測試模型", "1 輪", "US$0.057", "另計"):
            self.assertIn(word, self.text)
        self.assertNotIn("顯示卡忙碌", self.text)
        owner = RevisionTests.origin()
        await self.buttons["線上代判"].callback(owner)
        self.assertEqual("online", await self.result())
        edited = owner.response.edit_message.await_args.kwargs
        self.assertTrue(edited["content"].startswith("-# "))
        self.assertIsNone(edited["view"])

    async def test_no_online_choice_without_an_eligible_model_or_allowance(self):
        for changes in ({"model": None}, {"remaining": 0.0}, {"rounds": 0}):
            with self.subTest(**changes):
                await self.show(**changes)
                self.assertEqual({"繼續等待", "取消"}, set(self.buttons))
                self.assertNotIn("線上代判", self.text)
                await self.buttons["取消"].callback(RevisionTests.origin())
                self.assertEqual("cancel", await self.result())

    async def test_second_click_cannot_authorize_payment_while_the_first_ack_is_pending(self):
        await self.show()
        owner = RevisionTests.origin()
        late = RevisionTests.origin()

        async def during_ack(**kwargs):
            await self.buttons["線上代判"].callback(late)
            self.assertFalse(self.task.done())
            return object()

        owner.response.edit_message.side_effect = during_ack
        await self.buttons["取消"].callback(owner)
        self.assertEqual("cancel", await self.result())
        late.response.send_message.assert_awaited_once()
        late.response.edit_message.assert_not_awaited()
        await self.buttons["線上代判"].callback(late)
        self.assertEqual(2, late.response.send_message.await_count)

    async def test_expired_prompt_cannot_be_revived(self):
        await self.show()
        self.view.deadline = 0
        owner = RevisionTests.origin()
        await self.buttons["線上代判"].callback(owner)
        owner.response.send_message.assert_awaited_once()
        await self.view.on_timeout()
        self.assertEqual("cancel", await self.result())
        self.assertIsNone(self.message.edit.await_args.kwargs["view"])

    async def test_timeout_and_failed_discord_requests_never_choose_online(self):
        for send in (mock.AsyncMock(return_value=None), mock.AsyncMock(side_effect=TimeoutError)):
            self.assertEqual("cancel", await self.choice(send))
            self.assertTrue(send.await_args.kwargs["view"].is_finished())
        with mock.patch.object(ad, "_CHOICE_SECONDS", 0):
            await self.show()
            self.assertEqual("cancel", await self.result())
            self.assertIsNone(self.message.edit.await_args.kwargs["view"])
        for failure in (None, _reply_gone(), TimeoutError()):
            with self.subTest(failure=failure):
                await self.show()
                owner = RevisionTests.origin()
                owner.response.edit_message = mock.AsyncMock(return_value=None, side_effect=failure)
                await self.buttons["線上代判"].callback(owner)
                self.assertEqual("cancel", await self.result())
                self.message.edit.assert_awaited_once()

    async def test_cancelling_the_waiting_task_invalidates_the_buttons(self):
        await self.show()
        self.task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await self.task
        self.message.edit.assert_awaited_once()
        owner = RevisionTests.origin()
        await self.buttons["線上代判"].callback(owner)
        owner.response.edit_message.assert_not_awaited()
        owner.response.send_message.assert_awaited_once()


class RevisionTests(unittest.IsolatedAsyncioTestCase):
    """用真正的按鈕和表單跑到入隊前。Discord、分類回覆、權限和佇列使用替身。"""

    def setUp(self):
        self.enterContext(mock.patch.object(lc, "note_foreground_activity"))
        self.cog = lc.LLMCommands.__new__(lc.LLMCommands)
        self.cog.llm_service = SimpleNamespace(resolve_request_model=lambda: "local",
                                               chat_with_tools=mock.AsyncMock(side_effect=ConnectionError))
        self.run_job = mock.AsyncMock()
        self.cog._hermes_chat = SimpleNamespace(run=self.run_job)
        self.model = "gpt-6.2-sol"
        self.interaction = self.origin()
        self.enterContext(mock.patch.object(lc, "is_sponsor", return_value=True))
        self.enterContext(mock.patch.object(lc, "is_sponsor_thread", return_value=False))
        self.enterContext(mock.patch.object(lc, "require_access", return_value=True))
        self.enterContext(mock.patch.object(lc, "_premium_menu", return_value={self.model: ("GPT", "")}))
        self.enterContext(mock.patch.object(ad, "files_postable", return_value=True))
        self.reply = self.enterContext(mock.patch.object(lc, "safe_send_interaction_message"))
        self.cog._ensure_askai_worker = mock.Mock()

    @staticmethod
    def origin(uid=ASKER, channel_id=CHANNEL, guild_id=GUILD):
        user = SimpleNamespace(id=uid)
        return SimpleNamespace(id=111, user=user, channel_id=channel_id, channel=SimpleNamespace(id=channel_id),
                               guild=SimpleNamespace(id=guild_id, get_member=lambda who: user),
                               response=mock.AsyncMock(), is_expired=lambda: False)

    async def form(self, draft, revised):
        owner = self.origin()
        await draft.revise.callback(owner)
        form = owner.response.send_modal.await_args.args[0]
        self.assertIn(draft.question, form.children[0].content)
        self.assertEqual(form.text.default or "", draft.supplement)
        form.text._refresh_state(owner, {"value": revised})
        return form

    async def search(self, *, count=3, produce=True, query="藍鵲"):
        from test.test_askai_flow import _RecordedQueue, _decision

        self.queue = _RecordedQueue()
        self.enterContext(mock.patch.object(lc, "ASKAI_PREMIUM_QUEUE", self.queue))
        self.enterContext(mock.patch.object(lc.switches, "current", return_value=SimpleNamespace(askai_web_search_mode="tool")))
        decision = _decision("image", encoding="png", search=True) if produce else _decision("images", search=True)
        decision = output_intent.CheckedImageDecision(**decision.model_dump(), subject=query)
        self.enterContext(mock.patch.object(output_intent, "classify", return_value=decision))
        offer = SimpleNamespace(price=SimpleNamespace(image_input=1))
        self.enterContext(mock.patch.object(lc.openai_outputs, "offers", return_value={"image": offer}))
        self.enterContext(mock.patch.object(lc, "_member_name_screen", return_value=mock.AsyncMock(return_value=None)))
        self.web = mock.AsyncMock()
        self.web.search_images.return_value = [
            {"title": "臺灣藍鵲", "url": f"https://example.org/page/{i}",
             "image_url": f"https://example.org/full/{i}", "thumbnail_url": f"https://example.org/thumb/{i}"}
            for i in range(count)]
        tools = self.enterContext(mock.patch.object(lc, "_web_tools", return_value=self.web))
        self.load = self.enterContext(mock.patch.object(ad.openai_images, "load_candidate"))
        self.load.side_effect = lambda c, preview=False: (c.thumbnail if preview else c.image).encode()
        self.question = "參考網路上的藍鵲畫一張圖" if produce else "幫我找藍鵲的圖片"
        self.reply.return_value = mock.AsyncMock()
        await self.cog._start_askai(self.interaction, self.question, None, self.model if produce else None,
                                    supplement="水彩風" if produce else "")
        self.assertFalse(tools.call_args.kwargs["allow_paid"])
        self.assertTrue(self.reply.await_args.kwargs["ephemeral"])
        self.assertFalse(self.queue.items)
        self.run_job.assert_not_awaited()
        return self.reply.await_args.kwargs.get("view")

    @staticmethod
    def button(view, label):
        return next(child for child in view.children if label in child.label)

    async def test_search_only_has_sources_but_no_production_buttons(self):
        view = await self.search(produce=False)
        self.web.search_images.assert_awaited_once_with("藍鵲")
        self.assertIsNone(view)
        sent = self.reply.await_args.kwargs
        self.assertNotIn("view", sent)
        self.assertEqual([f"https://example.org/page/{i}" for i in range(3)], [e.url for e in sent["embeds"]])
        self.assertEqual([f"https://example.org/thumb/{i}".encode() for i in range(3)],
                         [f.fp.read() for f in sent["files"]])
        self.cog._ensure_askai_worker.assert_not_called()

    async def test_search_only_keeps_the_results_when_navigation_ends(self):
        view = await self.search(count=4, produce=False)
        await view.on_timeout()
        view.message.edit.assert_awaited_once_with(view=None)
        view = await self.search(count=4, produce=False)
        await self.button(view, "再找一批").callback(self.origin())
        self.assertTrue(view.is_finished())
        last = view.message.edit.await_args.kwargs
        self.assertEqual("https://example.org/page/3", last["embeds"][0].url)
        self.assertIsNone(last["view"])

    async def test_no_results_for_search_only_omits_view_and_upload(self):
        self.assertIsNone(await self.search(count=0, produce=False))
        self.assertNotIn("view", self.reply.await_args.kwargs)
        self.assertNotIn("files", self.reply.await_args.kwargs)
        self.assertIn("沒有找到", self.reply.await_args.args[1])

    async def test_only_the_confirmed_pixels_enter_the_queue_once(self):
        view = await self.search()
        self.assertIn("搜尋主體「藍鵲」", self.reply.await_args.args[1])
        self.assertNotIn("水彩風", self.reply.await_args.args[1])
        select = self.button(view, "選擇 2")
        for event in (self.origin(uid=OTHER), self.origin(channel_id=2)):
            await select.callback(event)
            event.response.send_message.assert_awaited_once()
        self.assertEqual(3, self.load.await_count)
        await select.callback(self.origin())
        self.assertFalse(self.queue.items)
        preview = view.message.edit.await_args.kwargs["attachments"][0].fp.read()
        self.assertEqual(b"https://example.org/full/1", preview)
        self.assertIn("網路參考圖也會一起公開", view.message.edit.await_args.kwargs["content"])
        confirm = self.button(view, "確認製作")
        await asyncio.gather(confirm.callback(self.origin()), confirm.callback(self.origin()))
        self.assertEqual(1, len(self.queue.items), "同一份選圖不能重複入隊扣款")
        item, = self.queue.items
        self.assertEqual((self.question, "水彩風", self.model), (item.plan.original, item.plan.supplement, item.model))
        self.assertTrue(item.plan.with_reference)
        self.assertFalse(item.plan.find_images)
        self.assertEqual(preview, await ad.openai_images.load_reference(item.image))
        self.assertTrue(item.image.from_web)
        self.assertTrue(item.image.share)
        self.assertEqual(4, self.load.await_count)

    async def test_missing_results_allow_one_upload_after_exhausting_search(self):
        view = await self.search(count=0)
        self.web.search_images.assert_awaited_once()
        event = self.origin()
        await self.button(view, "上傳").callback(event)
        form = event.response.send_modal.await_args.args[0]
        self.assertEqual((1, 1), (form.file.min_values, form.file.max_values))
        image = SimpleNamespace(filename="bird.png")
        form.file._values = [image]
        with mock.patch.object(ad.openai_images, "load_reference", return_value=b"safe") as prepare:
            await form.on_submit(self.origin())
            prepare.assert_awaited_once_with(image)
            await form.on_submit(self.origin())
            self.assertFalse(self.queue.items)
            await self.button(view, "確認製作").callback(self.origin())
        item, = self.queue.items
        self.assertEqual((self.question, "水彩風"), (item.plan.original, item.plan.supplement))
        self.assertEqual((b"safe", False), (item.image.data, item.image.from_web))
        self.assertFalse(item.image.share)

    async def test_fallback_upload_sharing_is_only_enabled_by_the_owner_on_the_final_preview(self):
        view = await self.search(count=0)
        event = self.origin()
        await self.button(view, "上傳").callback(event)
        form = event.response.send_modal.await_args.args[0]
        form.file._values = [SimpleNamespace(filename="bird.png")]
        with mock.patch.object(ad.openai_images, "load_reference", return_value=b"confirmed"):
            await form.on_submit(self.origin())
        self.assertIn("製作並公開參考圖", view.message.edit.await_args.kwargs["content"])
        share = self.button(view, "製作並公開參考圖")
        await share.callback(self.origin(uid=OTHER))
        self.assertFalse(self.queue.items)
        await share.callback(self.origin())
        item, = self.queue.items
        self.assertTrue(item.image.share)
        self.assertFalse(item.image.from_web)
        self.assertEqual(b"confirmed", item.image.data)

    async def test_manual_subject_reuses_the_question_without_reclassification(self):
        view = await self.search(query="")
        self.web.search_images.assert_not_awaited()
        self.assertIn("沒有送出", self.reply.await_args.args[1])
        event = self.origin()
        await self.button(view, "填寫搜尋名稱").callback(event)
        form = event.response.send_modal.await_args.args[0]
        form.name_input._refresh_state(event, {"value": "藍鵲"})
        await form.on_submit(self.origin(uid=OTHER))
        self.web.search_images.assert_not_awaited()
        await form.on_submit(self.origin())
        self.web.search_images.assert_awaited_once_with("藍鵲")
        self.assertIn("搜尋主體「藍鵲」", view.message.edit.await_args.kwargs["content"])
        await self.button(view, "選擇 1").callback(self.origin())
        await self.button(view, "確認製作").callback(self.origin())
        item, = self.queue.items
        self.assertEqual(self.question + "\n補充：水彩風", item.question)
        self.cog.llm_service.chat_with_tools.assert_not_awaited()
        self.run_job.assert_not_awaited()

    async def test_manual_subject_cannot_send_the_entire_prompt_or_an_unrelated_target(self):
        view = await self.search(query="")
        for text in (self.question + "\n補充：水彩風", "貓頭鷹"):
            event = self.origin()
            await self.button(view, "填寫搜尋名稱").callback(event)
            form = event.response.send_modal.await_args.args[0]
            form.name_input._refresh_state(event, {"value": text})
            await form.on_submit(event)
        self.web.search_images.assert_not_awaited()
        self.assertFalse(self.queue.items)
        self.assertFalse(any("搜尋名稱" in button.label for button in view.children))

    async def test_broken_last_image_and_declined_candidates_do_not_auto_order(self):
        view = await self.search(count=4)
        first = self.button(view, "選擇 1")
        await self.button(view, "再找一批").callback(self.origin())
        await first.callback(self.origin())
        self.assertIsNone(view.selected)
        self.load.side_effect = None
        self.load.return_value = None
        await self.button(view, "選擇 1").callback(self.origin())
        event = self.origin()
        await self.button(view, "上傳").callback(event)
        form = event.response.send_modal.await_args.args[0]
        await self.button(view, "取消").callback(self.origin())
        form.file._values = [SimpleNamespace(filename="bird.png")]
        with mock.patch.object(ad.openai_images, "load_reference") as prepare:
            await form.on_submit(self.origin())
            prepare.assert_not_awaited()
        self.assertFalse(self.queue.items)

    async def test_reselection_invalidates_the_old_confirmation_and_checks_expiry(self):
        view = await self.search()
        await self.button(view, "選擇 1").callback(self.origin())
        confirm = self.button(view, "確認製作")
        await self.button(view, "重新選擇").callback(self.origin())
        await self.button(view, "選擇 2").callback(self.origin())
        await confirm.callback(self.origin())
        view.deadline = 0
        await self.button(view, "確認製作").callback(self.origin())
        self.assertFalse(self.queue.items)

    async def test_permission_revoked_after_preview_prevents_delivery(self):
        view = await self.search()
        await self.button(view, "選擇 1").callback(self.origin())
        with mock.patch.object(self.cog, "_allow_output", return_value=False):
            event = self.origin()
            event.followup = mock.AsyncMock()
            await self.button(view, "確認製作").callback(event)
            event.followup.send.assert_awaited_once()
        self.assertFalse(self.queue.items)

    async def test_unsafe_query_does_not_send_the_original_text(self):
        view = await self.search(query="https://private.example")
        self.web.search_images.assert_not_awaited()
        self.assertIsNotNone(self.button(view, "上傳"))
        self.load.assert_not_awaited()

    async def test_only_the_original_context_can_submit_and_only_once(self):
        submit = mock.AsyncMock()
        draft = ad.ReviseRequest(self.interaction, "準備一份文件", submit)
        first = await self.form(draft, "製作一份台中一日遊 PDF")
        second = await self.form(draft, "製作一份台南一日遊 PDF")
        for other in (self.origin(uid=OTHER), self.origin(channel_id=1), self.origin(guild_id=OTHER_GUILD)):
            await first.on_submit(other)
            other.response.send_message.assert_awaited_once()
        submit.assert_not_awaited()
        await asyncio.gather(first.on_submit(self.interaction), second.on_submit(self.origin()))
        submit.assert_awaited_once_with(self.interaction, "製作一份台中一日遊 PDF")

    async def test_cancel_and_expiry_also_invalidate_already_open_forms(self):
        submit = mock.AsyncMock()
        for cancel in (True, False):
            draft = ad.ReviseRequest(self.interaction, "請畫圖", submit)
            form = await self.form(draft, "請畫一隻貓")
            if cancel:
                await draft.cancel.callback(self.interaction)
            else:
                draft.deadline = 0
            await form.on_submit(self.origin())
        submit.assert_not_awaited()

    async def test_two_revisions_keep_the_same_attachment_and_submit_the_final_text_once(self):
        from test.test_askai_flow import _RecordedQueue, _decision

        pending = _decision("clarify", check="change")
        classify = self.enterContext(mock.patch.object(output_intent, "classify", side_effect=[
            pending, pending, _decision("edit", encoding="jpeg")]))
        queue = _RecordedQueue()
        items = queue.items
        self.enterContext(mock.patch.object(lc, "ASKAI_PREMIUM_QUEUE", queue))
        image = SimpleNamespace(filename="PRIVATE.png")
        await self.cog._start_askai(self.interaction, "參考這張", image, self.model)
        for previous, revised in (("", "換個畫風"), ("換個畫風", "改成水彩海景，輸出 JPG")):
            view = self.reply.await_args.kwargs["view"]
            self.assertEqual(previous, view.supplement)
            prompt, controls = self.reply.await_args_list[-2:]
            self.assertNotIn("view", prompt.kwargs)
            self.assertTrue(prompt.kwargs["ephemeral"])
            self.assertIn("參考這張", prompt.args[1])
            self.assertIn("修改", prompt.args[1])
            self.assertIn("公開", controls.args[1])
            self.assertTrue(self.reply.await_args.kwargs["ephemeral"])
            self.assertFalse(items)
            form = await self.form(view, revised)
            await form.on_submit(self.origin())
        self.assertEqual(classify.await_count, 3)
        self.assertEqual([call.args[3] for call in classify.await_args_list], [["png"]] * 3)
        self.assertEqual(len(items), 1)
        self.assertEqual((items[0].plan.fmt, items[0].model, items[0].question),
                         ("jpeg", self.model, f"參考這張\n補充：{revised}"))
        self.assertEqual(("參考這張", revised), (items[0].plan.original, items[0].plan.supplement))
        self.assertEqual(items[0].question, classify.await_args.args[2])
        self.assertIs(items[0].image, image)
        self.run_job.assert_not_awaited()

    async def test_revoked_model_stops_the_revision_before_classification(self):
        from test.test_askai_flow import _decision

        classify = self.enterContext(mock.patch.object(output_intent, "classify", return_value=_decision("clarify")))
        await self.cog._start_askai(self.interaction, "做一份文件", None, self.model)
        form = await self.form(self.reply.await_args.kwargs["view"], "幫我做活動公告 PDF")
        with mock.patch.object(lc, "_premium_menu", return_value={}):
            await form.on_submit(self.origin())
        self.assertEqual(1, classify.await_count)
        self.cog._ensure_askai_worker.assert_not_called()

    async def decide(self, *, budget=None, prior=None, question="幫我製作一份公告 PDF", feature=ad.FEATURE):
        self.notify = mock.AsyncMock()
        return await self.cog.decide_output(
            question, self.model, attachments=(), user=self.interaction.user, guild=self.interaction.guild,
            feature=feature, ref="request", authorize=mock.AsyncMock(return_value=True), notify=self.notify,
            prior=prior, budget=budget, choose=mock.AsyncMock(return_value="online"))

    @staticmethod
    def answer(task, **changes):
        from test.test_askai_flow import _decision

        return lc.JobResult("fake", "completed", output=_decision(task, **changes).model_dump_json(),
                            spent_usd=0.003, estimate_usd=0.043)

    async def test_local_failure_shares_reservations_across_two_online_jobs(self):
        for model in (self.model, "claude-sonnet-5-5"):
            self.model = model
            self.run_job.reset_mock()
            self.run_job.side_effect = [self.answer("pdf"), self.answer("pdf")]
            with mock.patch.object(lc, "check_claude_request"):
                plan = await self.decide()
            self.assertEqual(plan.fmt, "pdf")
            first, second = (call.args[0] for call in self.run_job.await_args_list)
            for job in (first, second):
                self.assertEqual(job.model, model)
                self.assertTrue(job.single_request)
                self.assertEqual(job.allowed_tools, frozenset())
                self.assertTrue(await job.authorize())
            self.assertAlmostEqual(0.10, first.budget_usd)
            self.assertAlmostEqual(0.057, second.budget_usd)
            self.notify.assert_awaited_once()

    async def test_revisions_do_not_reset_the_backup_allowance(self):
        self.run_job.side_effect = [self.answer("clarify", check="place"), self.answer("pdf")]
        with mock.patch.object(lc, "check_claude_request"):
            first = await self.decide()
            stopped = await self.decide(budget=first.budget)
        self.assertTrue(first.clarify)
        self.assertIn("0.10", stopped.error)
        self.assertEqual(self.run_job.await_count, 2)
        self.assertAlmostEqual(self.run_job.await_args.args[0].budget_usd, 0.057)

    async def test_a_paid_refusal_or_an_unsettled_result_stops_here(self):
        for attr, value in (("refusal", "refusal"), ("cost_complete", False), ("estimate_usd", 0.12),
                            ("failure", ("claude_unavailable", "job_budget"))):
            result = self.answer("pdf")
            setattr(result, attr, value)
            self.run_job.side_effect = [result]
            self.run_job.reset_mock()
            with mock.patch.object(lc, "check_claude_request"):
                plan = await self.decide()
            self.assertTrue(plan.error)
            self.run_job.assert_awaited_once()

    async def test_thread_only_resumes_a_confirmed_place_for_the_original_model(self):
        prior = lc.openai_outputs.OutputPlan("今天天氣做成 Excel", self.model, "", needs_location=True, clarify=True)
        decision = output_intent.CheckedPlaceDecision(task="xlsx", check="ok", encoding="none",
                                                     identify=False, lookup="required", resume=True)
        with mock.patch.object(output_intent, "classify", return_value=decision) as classify:
            plan = await self.decide(prior=prior, question="高雄市", feature="sponsor_chat")
            self.assertEqual(plan.question, "今天天氣做成 Excel\n地點：高雄市")
            self.assertEqual(classify.await_args.kwargs["prior"], prior.question)
            self.model = "claude-sonnet-5-5"
            stopped = await self.decide(prior=prior, question="台南市", feature="sponsor_chat")
            self.assertTrue(stopped.error)
            classify.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
