"""/askai 的聊天脈絡檢索只在「伺服器裡、讀得到歷史」的頻道抓訊息，而且不靠 discord 的型別判斷；bot 自己那段帶得到
發問者前幾題的問答。

守的底線：
  - 私訊（沒有 guild）不抓歷史，回空的脈絡
  - 沒有 `history` 的頻道（分類、論壇）不抓歷史，回空的脈絡
  - 文字頻道、thread（有 guild、有 history）會抓歷史
  - 判斷看的是能力（guild、history），不是 discord 的類別：服務層不 import discord（守衛 `test_layering`）
  - 發問者幾小時內問 bot 的 /askai 問答照時間全帶進 bot 自己那段（`_own_exchanges`），切成幾則的回答整題帶；
    別人問的、太舊的不帶；超過字數從最舊的那題起不帶；其餘 bot 的話照原本挑幾則，不跟這些重複、不被它們佔掉名額

hermetic：假的 interaction 與頻道，BM25 與向量排名都換成假的結果，不碰模型與資料庫。

執行：
    cd src && python -m unittest test.test_context_retriever_channel -v
"""

import logging
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess.chat_line import ASKAI_ANSWER_LINE, ASKAI_QUESTION_LINE  # noqa: E402
from llm.retrievers import context_retriever as cr  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402


class _Channel:
    def __init__(self, *, guild, with_history=True):
        self.id = 5
        self.guild = guild
        self.history_calls = 0
        if with_history:
            self.history = self._history   # 像文字頻道、thread
        # 沒給 history 就像分類、論壇頻道：discord.py 的這些類別沒有 history()

    def _history(self, limit):
        self.history_calls += 1

        async def gen():
            if False:
                yield None
        return gen()


def _interaction(channel):
    return SimpleNamespace(channel=channel, client=SimpleNamespace(user=SimpleNamespace(id=1)))


class ChannelGateTests(unittest.IsolatedAsyncioTestCase):
    async def _run(self, channel):
        with mock.patch.object(cr, "_build_bm25_rank", return_value={}), \
             mock.patch.object(cr, "_build_vector_rank", return_value={}):
            return await cr.retrieve_discord_context(
                _interaction(channel), "今汐怎麼配隊",
                max_context_messages=20, min_recent_context=5, max_relevant_context=5, max_context_to_send=10,
                taipei_tz=APP_TZ, logger=logging.getLogger("test"),
            )

    async def test_dm_without_guild_is_skipped(self):
        channel = _Channel(guild=None)
        with self.assertNoLogs("test", level="WARNING"):   # 是安靜地跳過，不是讀失敗被接住
            context, bot_context, meta = await self._run(channel)
        self.assertEqual((context, bot_context), ([], []))
        self.assertEqual(channel.history_calls, 0, "私訊不該去讀歷史")
        self.assertEqual(meta["fetched_count"], 0)

    async def test_channel_without_history_is_skipped(self):
        channel = _Channel(guild=SimpleNamespace(id=9), with_history=False)
        with self.assertNoLogs("test", level="WARNING"):
            context, bot_context, _ = await self._run(channel)
        self.assertEqual((context, bot_context), ([], []))

    async def test_guild_text_channel_is_read(self):
        channel = _Channel(guild=SimpleNamespace(id=9))
        _, _, meta = await self._run(channel)
        self.assertEqual(channel.history_calls, 1, "伺服器裡的文字頻道要讀歷史")
        self.assertEqual(meta["fetched_count"], 0)


BOT = SimpleNamespace(id=999, bot=True, display_name="琇紫", name="琇紫")
ASKER = SimpleNamespace(id=1111, bot=False, display_name="甲", name="甲")
OTHER = SimpleNamespace(id=2222, bot=False, display_name="乙", name="乙")
#: 這題送出的時刻；前幾題往前算
ASKED_AT = datetime(2026, 12, 12, 14, 0, tzinfo=timezone.utc)


class _Listed:
    """吐出固定訊息（新到舊）的頻道。"""

    def __init__(self, newest_first):
        self.id = 5
        self.guild = SimpleNamespace(id=9)
        self._messages = newest_first

    def history(self, limit):
        async def gen():
            for msg in self._messages[:limit]:
                yield msg
        return gen()


def _msg(mid, content, author, minutes_ago, *, interaction=None, asker=None):
    """一則訊息；`interaction` 是 Discord 附的互動 id（同一次 /askai 切成幾則的回答都一樣），`asker` 是那次互動的人。"""
    metadata = None if interaction is None else SimpleNamespace(id=interaction, user=asker)
    return SimpleNamespace(id=mid, content=content, author=author, interaction_metadata=metadata,
                           created_at=ASKED_AT - timedelta(minutes=minutes_ago), reference=None, stickers=[],
                           attachments=[], embeds=[], mentions=[], channel=SimpleNamespace(id=5), guild=None)


def _answer(mid, asker, minutes_ago, question, answer="回答", *, interaction=True):
    """`_askai_send` 貼出去的第一段：@發問者、問題、回答；`interaction=False` 是訊息上沒有互動資料的樣子。"""
    text = "\n".join([f"<@{asker.id}>", f"{ASKAI_QUESTION_LINE} {question}", f"{ASKAI_ANSWER_LINE}：** {answer}"])
    return _msg(mid, text, BOT, minutes_ago, interaction=mid * 10 if interaction else None,
                asker=asker if interaction else None)


class OwnExchangeTests(unittest.IsolatedAsyncioTestCase):
    """發問者前幾題的問答不靠關鍵字挑：他問「你第一題怎麼說」時，照這句的字挑不到那題。"""

    async def _run(self, newest_first, *, bm25=None, max_chars=8000, hours=3.0):
        interaction = SimpleNamespace(channel=_Listed(newest_first), client=SimpleNamespace(user=BOT),
                                      created_at=ASKED_AT)
        with mock.patch.object(cr, "_build_bm25_rank", bm25 or (lambda **kw: {})), \
             mock.patch.object(cr, "_build_vector_rank", return_value={}), \
             mock.patch.object(cr, "_build_discord_context_item",
                               lambda msg, tz, **_: {"content": msg.content, "message_id": str(msg.id)}):
            _, bot_context, meta = await cr.retrieve_discord_context(
                interaction, "你第一題怎麼說", max_context_messages=100, min_recent_context=5, max_relevant_context=5,
                max_context_to_send=50, taipei_tz=APP_TZ, logger=logging.getLogger("test"),
                own_exchanges=cr.OwnExchanges(asker_id=ASKER.id, window_seconds=hours * 3600, max_chars=max_chars))
        return [int(item["message_id"]) for item in bot_context], meta

    async def test_the_askers_recent_exchanges_all_come_in_time_order(self):
        newest_first = [
            _msg(31, "插話：今天好熱", BOT, 1),
            _answer(9, ASKER, 5, "第三題"),
            _msg(30, "插話：好想睡", BOT, 30),
            _msg(81, "（第二題的後半段）", BOT, 64, interaction=80),
            _msg(70, "乙插一句", OTHER, 64.5),
            _answer(8, ASKER, 65, "第二題，答案很長"),
            _answer(6, OTHER, 70, "乙問的"),
            _answer(5, ASKER, 170, "第一題"),
            _answer(4, ASKER, 4 * 60 + 1, "四小時前的"),
        ]
        ids, meta = await self._run(newest_first)    # 關鍵字一則都沒挑到
        self.assertEqual([5, 8, 81, 9], ids, "他三小時內的三題照時間全帶，切成兩則的那題整題帶；別人問的、太舊的不帶")
        self.assertEqual(3, meta["own_exchange_count"])

    async def test_others_and_old_ones_are_not_carried_when_keywords_do_not_pick_them(self):
        newest_first = [
            _answer(9, ASKER, 5, "第二題"),
            *(_msg(30 + n, f"插話第 {n} 句", BOT, 10 + n) for n in range(4)),
            _answer(6, OTHER, 70, "乙問的"),
            _answer(5, ASKER, 170, "第一題"),
            _answer(4, ASKER, 4 * 60 + 1, "四小時前的"),
        ]

        def bm25(*, question, messages):
            # 他自己的問答排最前：沒先從候選裡拿掉的話，會佔掉挑三則的名額
            ranks = {"9": 1, "5": 2, "4": 9, "6": 8, "30": 3, "31": 4, "32": 5, "33": 6}
            return {str(m.id): ranks[str(m.id)] for m in messages if str(m.id) in ranks}

        ids, _ = await self._run(newest_first, bm25=bm25)
        self.assertEqual([5, 32, 31, 30, 9], ids, "他的兩題全帶，其餘照關鍵字挑三則；別人問的、四小時前的沒挑到就不帶")

    async def test_askai_headers_are_rewritten_so_she_does_not_copy_them(self):
        # 原樣的「❓ 問題／💬 回答」標頭放進前文時，她重答會照抄進回答，貼出去變成兩層標頭
        interaction = SimpleNamespace(channel=_Listed([_answer(9, ASKER, 5, "第一題", "丙")]),
                                      client=SimpleNamespace(user=BOT), created_at=ASKED_AT)
        with mock.patch.object(cr, "_build_bm25_rank", lambda **kw: {}), \
             mock.patch.object(cr, "_build_vector_rank", return_value={}), \
             mock.patch.object(cr, "_build_discord_context_item",
                               lambda msg, tz, **_: {"content": msg.content, "message_id": str(msg.id)}):
            _, bot_context, _ = await cr.retrieve_discord_context(
                interaction, "你第一題怎麼說", max_context_messages=100, min_recent_context=5, max_relevant_context=5,
                max_context_to_send=50, taipei_tz=APP_TZ, logger=logging.getLogger("test"),
                own_exchanges=cr.OwnExchanges(asker_id=ASKER.id, window_seconds=3 * 3600, max_chars=8000))
        content = bot_context[0]["content"]
        self.assertIn("問： 第一題", content)
        self.assertIn("答： 丙", content)
        self.assertNotIn(ASKAI_QUESTION_LINE, content)
        self.assertNotIn(ASKAI_ANSWER_LINE, content)

    async def test_over_the_char_limit_the_oldest_exchange_is_dropped(self):
        first, second, third = (_answer(5, ASKER, 100, "第一題", "長" * 300), _answer(8, ASKER, 60, "第二題"),
                                _answer(9, ASKER, 5, "第三題"))
        limit = len(second.content) + len(third.content) + len(first.content) - 1
        chatter = [_msg(30 + n, f"插話 {n}", BOT, 1 + n) for n in range(4)]
        ids, meta = await self._run([*chatter, third, second, first], max_chars=limit)
        self.assertEqual([8, 9], ids, "合計超過字數：從最舊的那題起不帶（關鍵字也沒挑到）")
        self.assertEqual(2, meta["own_exchange_count"])

    async def test_without_interaction_data_the_mention_and_the_next_part_are_used(self):
        newest_first = [
            _msg(12, "（隔太久，不算後半段）", BOT, 60 - 1),
            _msg(11, "（第一題的後半段）", BOT, 60 - 0.05),
            _answer(10, ASKER, 60, "第一題", interaction=False),
            _answer(6, OTHER, 70, "乙問的", interaction=False),
        ]
        bm25 = lambda **kw: {}   # noqa: E731
        ids, meta = await self._run([_msg(30 + n, f"插話 {n}", BOT, 1 + n) for n in range(4)] + newest_first,
                                    bm25=bm25)
        self.assertEqual([10, 11], ids, "照開頭 @ 的人認；緊接在後的那則算同一題，隔了一分鐘的不算")
        self.assertEqual(1, meta["own_exchange_count"])


if __name__ == "__main__":
    unittest.main()
