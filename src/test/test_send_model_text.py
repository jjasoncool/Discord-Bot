"""送出模型文字 utils.discord_content.send_model_text、回覆還在的那則（ReplySender）與 Bot 的提及預設。

守的底線：
  1. 模型寫的文字送出時不會通知任何人：@everyone、身分組、<@某人> 都擋掉；呼叫端指定的人（/askai 的發問者）
     只在第一段被 @，後面的段落一樣不 @。
  2. 長文照 split_message 切段，每段都經同一份提及設定送出，回傳各段的訊息；放得進一則的不切。
  3. /askai、插話、日記三條送出模型文字的路都走 send_model_text，不自己組 AllowedMentions；這三條加上乾爹串送出前
     都拿掉模型照抄的「名字#尾碼」（strip_reply_anchors）。
  4. Bot 的全域預設擋 @everyone 與身分組：沒指定提及設定的送出（轉貼外站內容）也通知不到全伺服器。
  5. 回覆一串回覆對象（ReplySender）：照順序回第一則還在的；Discord 說那則不在（兩種講法）就換下一則，之後的送出從
     上一次指到的那則接著找；都不在才不帶回覆。別的送出錯誤照樣往外丟、不換下一則；附件每試一次重做一份；
     換下一則與不帶回覆都記在呼叫端給的 logger。
"""

import asyncio
import io
import logging
import os
import re
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

import discord

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from utils import discord_content  # noqa: E402
from utils.discord_content import DISCORD_MESSAGE_LIMIT, ReplySender, send_model_text, sent_ids  # noqa: E402

SRC = os.path.dirname(HERE)


def _read(rel):
    with open(os.path.join(SRC, rel), encoding="utf-8") as fh:
        return fh.read()


class SendModelTextTests(unittest.TestCase):
    def setUp(self):
        self.send = mock.AsyncMock(side_effect=lambda part, **kw: SimpleNamespace(content=part, kwargs=kw))

    def _mentions(self, call):
        return call.kwargs["allowed_mentions"]

    def test_model_text_never_pings_anyone(self):
        text = "@everyone 大家好 <@&123> <@456> 來看"
        sent = asyncio.run(send_model_text(self.send, text))
        self.assertEqual(1, len(sent))
        mentions = self._mentions(self.send.await_args)
        self.assertFalse(mentions.everyone)
        self.assertFalse(mentions.roles)
        self.assertFalse(mentions.users)
        self.assertFalse(mentions.replied_user)
        self.assertEqual(text, self.send.await_args.args[0])

    def test_only_the_first_part_pings_the_users_the_caller_names(self):
        asker = SimpleNamespace(id=42)
        text = "第一段\n" + ("x" * DISCORD_MESSAGE_LIMIT) + "\n第二段"
        sent = asyncio.run(send_model_text(self.send, text, mention_users=[asker]))
        self.assertEqual(2, len(sent))
        first, second = self.send.await_args_list
        self.assertEqual([asker], self._mentions(first).users)
        self.assertFalse(self._mentions(first).everyone)
        self.assertIs(False, self._mentions(second).users)
        self.assertTrue(second.args[0].endswith("第二段"))

    def test_text_that_fits_one_message_is_sent_whole(self):
        # 切段留了補 || 的餘裕，但放得進一則的不該為了那個餘裕切出一則只剩幾個字的
        for size in (DISCORD_MESSAGE_LIMIT - 5, DISCORD_MESSAGE_LIMIT):
            with self.subTest(size=size):
                self.send.reset_mock()
                text = ("好長一句。" * DISCORD_MESSAGE_LIMIT)[:size]
                sent = asyncio.run(send_model_text(self.send, text))
                self.assertEqual(1, len(sent))
                self.assertEqual(text, self.send.await_args.args[0])

    def test_parts_are_split_to_fit_discord(self):
        text = "\n".join("一行" * 100 for _ in range(30))
        sent = asyncio.run(send_model_text(self.send, text))
        self.assertGreater(len(sent), 1)
        for call in self.send.await_args_list:
            self.assertLessEqual(len(call.args[0]), DISCORD_MESSAGE_LIMIT)


def _discord_error(status, code, message, errors=None):
    """Discord 回的錯誤（discord.py 照回應的 JSON 組 code 與 text）。"""
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"),
                                 {"code": code, "message": message, **({"errors": errors} if errors else {})})


#: Discord 說要回覆的那則不在的兩種講法：表單錯誤落在 message_reference、10008 Unknown Message
GONE_ERRORS = {
    "表單錯誤": lambda: _discord_error(400, 50035, "Invalid Form Body", {"message_reference": {"_errors": [
        {"code": "MESSAGE_REFERENCE_UNKNOWN_MESSAGE", "message": "Unknown message"}]}}),
    "Unknown Message": lambda: _discord_error(404, 10008, "Unknown Message"),
}


class _Channel:
    """假的頻道：回覆一則不在 `present` 裡、又要求它在的訊息時跟 Discord 一樣拒絕（什麼都沒貼）。
    `tried` 記每次送出指向哪一則（沒帶回覆是 None，含被拒絕的），`files_tried` 記每次帶的附件內容。"""

    def __init__(self, present, gone=GONE_ERRORS["表單錯誤"]):
        self.id = 77
        self.present = set(present)
        self.gone = gone
        self.fail = None            # 送出時丟的別的錯
        self.after_send = None      # 每貼出一則之後要做的事：模擬送到一半時那則被刪
        self.tried = []
        self.files_tried = []
        self.posted = []
        self.next_id = 1000

    async def send(self, content=None, **kwargs):
        reference = kwargs.get("reference")
        self.tried.append(reference.message_id if reference is not None else None)
        # 附件照 discord.py 的樣子讀到底：送一次就讀完，同一份 File 再送一次是空的
        self.files_tried.append([f.fp.read() for f in kwargs.get("files") or []])
        await asyncio.sleep(0)      # 跟真的一樣會讓出：改壞成停不下來時逾時轉紅，不會卡住整套測試
        if self.fail is not None:
            raise self.fail
        if reference is not None and reference.fail_if_not_exists and reference.message_id not in self.present:
            raise self.gone()
        self.next_id += 1
        posted = SimpleNamespace(id=self.next_id, content=content, reference=reference, kwargs=kwargs)
        self.posted.append(posted)
        if self.after_send is not None:
            self.after_send(posted)
        return posted


async def _run(awaitable):
    return await asyncio.wait_for(awaitable, 2)


class ReplySenderTests(unittest.IsolatedAsyncioTestCase):
    """回覆一串回覆對象中第一則還在的（乾爹串的回答與交檔都靠它）。"""

    def setUp(self):
        self.log = logging.getLogger("reply_sender_caller")

    async def test_replies_to_the_first_target_still_there(self):
        for name, gone in GONE_ERRORS.items():
            with self.subTest(error=name):
                channel = _Channel(present={2, 3}, gone=gone)
                posted = await _run(ReplySender(channel, [1, 2, 3], log=self.log)("回答"))
                self.assertEqual([1, 2], channel.tried, "第一則不在就換下一則，不跳過還在的")
                self.assertEqual((2, True), (posted.reference.message_id, posted.reference.fail_if_not_exists))
                self.assertEqual(["回答"], [p.content for p in channel.posted])

    async def test_later_sends_start_from_the_target_the_last_one_used(self):
        channel = _Channel(present={2, 3})
        send = ReplySender(channel, [1, 2, 3], log=self.log)
        await _run(send("第一段"))
        await _run(send("第二段"))
        self.assertEqual([1, 2, 2], channel.tried, "第二段從上一段指的那則接著找，不再試已經不在的")

    async def test_a_target_deleted_mid_answer_moves_the_rest_to_the_next_one(self):
        """當 send_model_text 的送出函式：第一段送出後被回的那則被刪了，第二段改回覆下一則，提及設定照樣帶著。"""
        channel = _Channel(present={1, 2})

        def first_part_out(_posted):
            channel.after_send = None
            channel.present.discard(1)
        channel.after_send = first_part_out
        text = "第一段\n" + "長" * DISCORD_MESSAGE_LIMIT + "\n第二段"
        sent = await _run(send_model_text(ReplySender(channel, [1, 2], log=self.log), text))
        self.assertEqual([1, 1, 2], channel.tried)
        self.assertEqual([1, 2], [p.reference.message_id for p in sent])
        self.assertTrue(all(p.kwargs["allowed_mentions"].replied_user is False for p in sent))

    async def test_no_reply_only_when_every_target_is_gone(self):
        channel = _Channel(present=set())
        with self.assertLogs(self.log, "WARNING") as logs:
            posted = await _run(ReplySender(channel, [1, 2], log=self.log)("回答"))
        self.assertEqual([1, 2, None], channel.tried)
        self.assertIsNone(posted.reference, "都不在才不帶回覆")
        self.assertEqual(1, len(logs.records))
        self.assertIn("這次不帶回覆", logs.records[0].getMessage())

    async def test_other_send_errors_propagate_without_trying_the_next_target(self):
        errors = {
            "伺服器出錯": _discord_error(500, 0, "Internal Server Error"),
            "沒權限": _discord_error(403, 50013, "Missing Permissions"),
            "別的欄位的表單錯誤": _discord_error(400, 50035, "Invalid Form Body", {"content": {"_errors": [
                {"code": "BASE_TYPE_MAX_LENGTH", "message": "Must be 2000 or fewer in length."}]}}),
        }
        for name, error in errors.items():
            with self.subTest(error=name):
                channel = _Channel(present={1, 2})
                channel.fail = error
                with self.assertRaises(discord.HTTPException) as raised:
                    await _run(ReplySender(channel, [1, 2], log=self.log)("回答"))
                self.assertIs(error, raised.exception)
                self.assertEqual([1], channel.tried, "不是那則不在的錯不換下一則")

    async def test_files_are_rebuilt_for_every_try(self):
        calls = []

        def files():
            calls.append(1)
            return [discord.File(io.BytesIO(b"report"), filename="report.pdf")]
        channel = _Channel(present=set())
        await _run(ReplySender(channel, [1, 2], log=self.log)("交檔", files_factory=files))
        self.assertEqual(3, len(calls), "每試一次重做一份")
        self.assertEqual([[b"report"]] * 3, channel.files_tried, "換下一則重送時附件不是空檔")

    async def test_logs_go_to_the_callers_logger(self):
        channel = _Channel(present=set())
        with self.assertNoLogs(discord_content.logger, "DEBUG"), self.assertLogs(self.log, "INFO") as logs:
            await _run(ReplySender(channel, [1, 2], log=self.log)("回答"))
        self.assertEqual(["INFO", "INFO", "WARNING"], [r.levelname for r in logs.records])
        self.assertIn("改回覆下一則", logs.records[0].getMessage())
        self.assertIn("message=1", logs.records[0].getMessage())

    def test_sent_ids_skips_messages_without_an_int_id(self):
        messages = [SimpleNamespace(id=5), None, SimpleNamespace(id=None), SimpleNamespace(id="7"),
                    SimpleNamespace(), SimpleNamespace(id=9)]
        self.assertEqual([5, 9], sent_ids(messages))
        self.assertEqual([], sent_ids(None))


class ModelTextCallersTests(unittest.TestCase):
    """三條送出路徑都走 send_model_text；Bot 的全域預設擋 everyone 與身分組。"""

    def test_askai_ambient_and_diary_use_the_shared_sender(self):
        for rel in ("commands/llm_commands.py", "llm/ambient/ambient_reply.py", "llm/ambient/ambient_diary.py"):
            src = _read(rel)
            self.assertIn("send_model_text(", src, rel)
            self.assertNotIn("AllowedMentions.none()", src, f"{rel} 不自己組提及設定")

    def test_askai_ambient_and_diary_fix_glyphs_before_sending(self):
        for rel, feature in (("commands/llm_commands.py", "askai"), ("llm/ambient/ambient_reply.py", "ambient"),
                             ("llm/ambient/ambient_diary.py", "diary")):
            self.assertIn(f'model_text(', _read(rel), rel)
            self.assertIn(f'feature="{feature}"', _read(rel), rel)

    def test_every_model_text_path_strips_anchors_before_sending(self):
        # 模型照抄 prompt 裡的「名字#尾碼」：四條送出模型文字的路都要在送出前拿掉，漏一條群友就看到尾碼
        for rel in ("commands/llm_commands.py", "llm/ambient/ambient_reply.py", "llm/ambient/ambient_diary.py",
                    "llm/sponsor/thread_chat.py"):
            self.assertIn("strip_reply_anchors(", _read(rel), rel)

    def test_bot_default_blocks_everyone_and_roles(self):
        src = _read("discord_bot.py")
        init = src[src.index("class MyBot"):src.index("async def setup_hook")]
        self.assertRegex(init, re.compile(r"allowed_mentions=discord\.AllowedMentions\(\s*everyone=False,\s*roles=False,\s*users=True"))


if __name__ == "__main__":
    unittest.main()
