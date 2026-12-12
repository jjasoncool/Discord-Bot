"""chat_line 共用格式化層單元測試。

覆蓋 askai / ambient / 日記三條路徑共用的組行邏輯：名字錨點、時間戳（完整 vs time_only）、
單行空白壓縮、max_len 截斷、自訂 emoji 不殘留 raw 代碼。
發話者標籤：bot 自己的加「(你自己)」；誰幾點貼的；圖的 log 寫每張的出處（不是哪一則訊息的寫 -）；
「標 (圖) 卻沒附」的兩句說明沒有那幾行時不給、一張都沒附那句最後要她怎麼做可以換；行首「[時間] 名字#尾碼」單獨拿得到、跟組好的行一字不差；
「在問某張圖」要有指著某張圖的寫法（地圖、圖鑑、這張卡不算，提及與表情記號裡的字不算）；
bot 的自動轉貼認得出是替誰轉的、轉的是哪一則（Discord 一起附上原訊息時；原訊息已刪時只附上 id，兩個都認不出）。
`(圖)` 標記數貼的圖：附件與貼成網址的圖（Discord 把貼上的網址直接顯示成那張圖）一起數；網址照原樣留、標記接在後面、
GIF 的標題照樣當預覽接在最後；格式模型看不懂的網址圖不標，推特 GIF 的轉檔網址（avif，抓得到裡面那支 mp4）照標。

執行：
    cd src && python -m pytest test/test_chat_line.py -v
或：
    cd src && python -m unittest test.test_chat_line -v
"""

import os
import sys
import unittest
import unittest.mock
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess.chat_line import (
    asks_about_a_picture,
    fetch_recent_lines,
    format_chat_line,
    line_label,
    name_with_anchor,
    picture_log,
    posted_by,
    repost_original,
    repost_poster,
    semantic_message_text,
    speaker_label,
    unseen_line,
    unseen_note,
)

TZ8 = timezone(timedelta(hours=8))


def _msg(content="", *, author_name="老哥", author_id=123456789012341234, bot=False,
         created=datetime(2026, 6, 25, 15, 30, tzinfo=timezone.utc), stickers=()):
    """造一個夠用的假 discord.Message（只放 chat_line 會碰到的欄位）。"""
    author = SimpleNamespace(display_name=author_name, name=author_name, id=author_id, bot=bot)
    return SimpleNamespace(content=content, author=author, created_at=created, stickers=list(stickers))


class _FakeChannel:
    """假頻道：history(**kwargs) 回 async iterator（依 discord 慣例 newest-first 餵入）。"""

    def __init__(self, msgs_newest_first, *, raise_exc=None):
        self._msgs = msgs_newest_first
        self._raise = raise_exc

    def history(self, **kwargs):
        msgs = self._msgs[: kwargs.get("limit")]
        raise_exc = self._raise

        async def _gen():
            if raise_exc is not None:
                raise raise_exc
            for m in msgs:
                yield m

        return _gen()


class NameAnchorTests(unittest.TestCase):
    def test_appends_last4_of_id(self):
        self.assertEqual(name_with_anchor(_msg().author), "老哥#1234")

    def test_fallback_to_name_when_no_display(self):
        author = SimpleNamespace(display_name=None, name="純帳號", id=999888)
        self.assertEqual(name_with_anchor(author), "純帳號#9888")

    def test_no_id_no_anchor(self):
        author = SimpleNamespace(display_name="無id", name="無id", id="")
        self.assertEqual(name_with_anchor(author), "無id")


class SpeakerAndPictureNoteTests(unittest.TestCase):
    def test_the_bot_itself_is_marked(self):
        bot = SimpleNamespace(display_name="琇紫", name="琇紫", id=555512345678)
        self.assertEqual("琇紫#5678(你自己)", speaker_label(bot, 555512345678))
        self.assertEqual("琇紫#5678", speaker_label(bot, 1))
        self.assertEqual("琇紫#5678", speaker_label(bot))

    def test_who_posted_and_when(self):
        msg = _msg("看", author_name="甲", author_id=11111111)
        self.assertEqual("甲#1111 23:30", posted_by(msg, TZ8))
        self.assertEqual("甲#1111(你自己) 23:30", posted_by(msg, TZ8, 11111111))

    def test_picture_log_names_each_source(self):
        msg = _msg("看", author_name="甲", author_id=11111111)
        pics = [SimpleNamespace(role="trigger", kind="attached", source=msg, frames=["a", "b"]),
                SimpleNamespace(role="question", kind="embedded", source=None, frames=["c"])]
        self.assertEqual("trigger/attached 甲#1111 23:30×2；question/embedded -×1", picture_log(pics, TZ8))

    def test_the_line_label_is_the_head_of_the_line(self):
        bot_id = 555512345678
        for author_id in (11111111, bot_id):
            msg = _msg("看", author_name="甲", author_id=author_id)
            msg.attachments, msg.mentions, msg.embeds, msg.reference, msg.guild = [], [], [], None, None
            for time_only in (False, True):
                with self.subTest(author_id=author_id, time_only=time_only):
                    label = line_label(msg, TZ8, time_only=time_only, self_id=bot_id)
                    self.assertEqual(f"{label}: 看", format_chat_line(msg, TZ8, time_only=time_only, self_id=bot_id))
        self.assertEqual("[2026-06-25 23:30] 甲#5678(你自己)", line_label(msg, TZ8, self_id=bot_id))

    def test_unseen_notes_need_lines_to_name(self):
        self.assertEqual(("", ""), (unseen_line([]), unseen_note([])))
        self.assertEqual("聊天紀錄裡其他標 (圖) 的行（#1、#3）這次沒附，那些圖你沒看到。", unseen_line(["#1", "#3"]))
        self.assertEqual("（聊天紀錄裡標 (圖) 的行（#2）這次都沒附，那些圖你沒看到，不要講圖裡的東西）", unseen_note(["#2"]))
        self.assertEqual("（聊天紀錄裡標 (圖) 的行（#2）這次都沒附，那些圖你沒看到，照你前面的回答講）",
                         unseen_note(["#2"], then="照你前面的回答講"), "最後要她怎麼做由呼叫端換")

    def test_a_link_repost_names_the_member_it_was_posted_for(self):
        """bot 的自動轉貼是替原訊息的作者轉的（Discord 一起附上的那份）；沒附上、或不是轉貼的回 None。"""
        poster = SimpleNamespace(id=2222, display_name="乙", name="乙")
        bot = SimpleNamespace(id=5555, display_name="琇紫", name="琇紫", bot=True)
        repost = SimpleNamespace(author=bot, content="https://fixupx.com/a/status/1",
                                 reference=SimpleNamespace(message_id=1, resolved=SimpleNamespace(author=poster)))
        original = repost.reference.resolved
        self.assertIs(poster, repost_poster(repost))
        self.assertIs(original, repost_original(repost))
        repost.reference.resolved = SimpleNamespace(id=1)        # 原訊息已刪：Discord 只附上 id
        self.assertEqual((None, None), (repost_poster(repost), repost_original(repost)))
        repost.reference.resolved = None
        self.assertEqual((None, None), (repost_poster(repost), repost_original(repost)))
        said = SimpleNamespace(author=bot, content="這是我自己講的", reference=SimpleNamespace(
            message_id=1, resolved=SimpleNamespace(author=poster)))
        self.assertEqual((None, None), (repost_poster(said), repost_original(said)), "bot 自己的話不是轉貼")

    def test_asking_about_a_picture_needs_words_that_point_at_one(self):
        """要有指著某張圖的寫法才算；地圖、圖鑑、「這張卡」不算；提及與表情記號裡的名字不算他打的字。"""
        for text in ("上面那張是什麼", "這張跟那張哪隻比較可愛", "剛剛那個圖在講什麼", "這圖好好笑", "圖裡的角色是誰",
                     "上一張呢", "<@123> 這張是什麼"):
            with self.subTest(text=text):
                self.assertTrue(asks_about_a_picture(text))
        for text in ("嗨", "地圖在哪", "圖鑑有收嗎", "這張卡好用嗎", "<:這張:123> 早安", "<@1> 早", "", None):
            with self.subTest(text=text):
                self.assertFalse(asks_about_a_picture(text))


class SemanticTextTests(unittest.TestCase):
    def test_plain_text_passthrough(self):
        # 純文字走 emoji fast-path，不動內容（壓縮交給 format_chat_line）
        self.assertEqual(semantic_message_text(_msg("今天天氣不錯")), "今天天氣不錯")

    def test_custom_emoji_code_not_left_raw(self):
        # 不論字典有沒有登錄，raw <:name:id> 都不該殘留在輸出
        out = semantic_message_text(_msg("讚<:dogehehe:1279489099534827611>"))
        self.assertNotIn("<:", out)
        self.assertNotIn("1279489099534827611", out)


class FormatChatLineTests(unittest.TestCase):
    def test_full_timestamp_default(self):
        # UTC 15:30 → 台北 23:30；預設帶完整日期
        line = format_chat_line(_msg("哈囉"), TZ8)
        self.assertEqual(line, "[2026-06-25 23:30] 老哥#1234: 哈囉")

    def test_time_only(self):
        line = format_chat_line(_msg("哈囉"), TZ8, time_only=True)
        self.assertEqual(line, "[23:30] 老哥#1234: 哈囉")

    def test_whitespace_collapsed_to_single_line(self):
        # 換行 / 多空白壓成單行，避免破壞 [時間] 名: 內容 行結構
        line = format_chat_line(_msg("第一行\n第二行   有空白"), TZ8, time_only=True)
        self.assertEqual(line, "[23:30] 老哥#1234: 第一行 第二行 有空白")

    def test_max_len_truncates_content_only(self):
        line = format_chat_line(_msg("一二三四五六七八九十"), TZ8, time_only=True, max_len=5)
        self.assertEqual(line, "[23:30] 老哥#1234: 一二三四五…")

    def test_max_len_no_truncate_when_within(self):
        line = format_chat_line(_msg("短"), TZ8, time_only=True, max_len=5)
        self.assertEqual(line, "[23:30] 老哥#1234: 短")

    def test_compact_false_preserves_whitespace(self):
        # compact=False（ambient/日記走這條）：保留換行與多空白
        line = format_chat_line(_msg("第一行\n第二行   有空白"), TZ8, time_only=True, compact=False)
        self.assertEqual(line, "[23:30] 老哥#1234: 第一行\n第二行   有空白")


def _pasted(content, *, kind="image", content_type="image/gif", title=None, attachments=(),
            thumb="https://media.discordapp.net/x/thumb?ex=1"):
    """貼成網址的圖：Discord 把貼上的網址直接顯示成那張圖的嵌入（Discord 自己的附件網址縮圖是簽過名的那份，
    別的網站的縮圖網址就是貼的網址）。"""
    msg = _msg(content)
    msg.attachments = [SimpleNamespace(filename=name) for name in attachments]
    msg.embeds = [SimpleNamespace(type=kind, url=content, title=title, description=None, image=None,
                                  thumbnail=SimpleNamespace(url=thumb, proxy_url=None, content_type=content_type,
                                                            flags=SimpleNamespace(animated=True)))]
    return msg


class PostedPictureMarkerTests(unittest.TestCase):
    def test_a_picture_pasted_as_a_link_is_marked_like_an_attached_one(self):
        gif = "https://cdn.discordapp.com/attachments/1/2/cat.gif"
        self.assertEqual(f"[23:30] 老哥#1234: {gif} (圖)", format_chat_line(_pasted(gif), TZ8, time_only=True))
        self.assertEqual(f"[23:30] 老哥#1234: {gif} (圖×3)",
                         format_chat_line(_pasted(gif, attachments=("a.png", "b.jpg")), TZ8, time_only=True))
        klipy = "https://klipy.com/gifs/cat-dance"
        self.assertEqual(f"[23:30] 老哥#1234: {klipy} (圖) [預覽：貓咪跳舞]",
                         format_chat_line(_pasted(klipy, kind="gifv", content_type=None, title="貓咪跳舞"), TZ8,
                                          time_only=True), "網址、標記、GIF 的標題照這個順序")
        for avif in ("https://a.example/cat.avif", "https://gifconvert.vxtwitter.com/x.avif?url=1"):
            self.assertEqual(f"[23:30] 老哥#1234: {avif}",
                             format_chat_line(_pasted(avif, content_type="image/avif", thumb=avif), TZ8, time_only=True),
                             "模型看不懂的格式不標")
        tweet_gif = ("https://gifconvert.vxtwitter.com/convert.avif"
                     "?url=https://video.twimg.com/tweet_video/HYDt6_EXUAEBwby.mp4")
        self.assertEqual(f"[23:30] 老哥#1234: {tweet_gif} (圖)",
                         format_chat_line(_pasted(tweet_gif, content_type="image/avif", thumb=tweet_gif), TZ8,
                                          time_only=True),
                         "推特 GIF 的轉檔網址抓那支 mp4，照貼的圖標")


class FetchRecentLinesTests(unittest.IsolatedAsyncioTestCase):
    def _m(self, mins, content, *, uid, bot=False):
        # created 用分鐘區分先後；TZ 不影響時序測試
        return _msg(content, author_name=f"u{uid}", author_id=uid, bot=bot,
                    created=datetime(2026, 6, 25, 15, mins, tzinfo=timezone.utc))

    async def test_reversed_to_chronological(self):
        # 餵入 newest-first，輸出應為時序（舊→新）
        ch = _FakeChannel([
            self._m(30, "新", uid=111122223333444401),
            self._m(20, "中", uid=111122223333444402),
            self._m(10, "舊", uid=111122223333444403),
        ])
        lines, pids = await fetch_recent_lines(ch, tz=TZ8, limit=10)
        self.assertEqual([l.split(": ", 1)[1] for l in lines], ["舊", "中", "新"])
        self.assertIsNone(pids)  # 沒要求收集

    async def test_collect_participant_ids_skips_bot_in_iter_order(self):
        ch = _FakeChannel([
            self._m(30, "a", uid=900000000000000001),
            self._m(20, "b", uid=900000000000000002, bot=True),  # bot 不進 pids
            self._m(10, "c", uid=900000000000000001),  # 重複不重收
        ])
        lines, pids = await fetch_recent_lines(ch, tz=TZ8, limit=10, collect_participant_ids=True)
        self.assertEqual(pids, [900000000000000001])  # iteration(newest-first) 序、去重、排除 bot
        self.assertEqual(len(lines), 3)  # bot 的話仍進 lines（維持連續性）

    async def test_empty_message_skipped_but_counts_for_pid(self):
        ch = _FakeChannel([
            self._m(20, "", uid=800000000000000001),  # 空訊息：不進 lines，但 author 算 pid
            self._m(10, "嗨", uid=800000000000000002),
        ])
        lines, pids = await fetch_recent_lines(ch, tz=TZ8, limit=10, collect_participant_ids=True)
        self.assertEqual(len(lines), 1)
        self.assertEqual(pids, [800000000000000001, 800000000000000002])

    async def test_annotate_appends_notes_to_the_lines_it_names(self):
        old = self._m(10, "今天天氣很好", uid=700000000000000011)
        new = self._m(20, "對啊", uid=700000000000000012)
        old.id, new.id = 1, 2
        seen = []

        async def annotate(msgs):
            seen.append([m.id for m in msgs])
            return {1: "（改過，原本打：今天舔器很好）"}
        lines, _ = await fetch_recent_lines(_FakeChannel([new, old]), tz=TZ8, limit=10, annotate=annotate)
        self.assertTrue(lines[0].endswith("今天天氣很好（改過，原本打：今天舔器很好）"), lines[0])
        self.assertTrue(lines[1].endswith("對啊"))
        self.assertEqual([[1, 2]], seen, "收齊才叫一次，照時間順序")

    async def test_threaded_lines_put_the_note_before_the_reply_pointer(self):
        old = self._m(10, "你說呢", uid=700000000000000021)
        reply = self._m(20, "我要去洗澡", uid=700000000000000022)
        old.id, reply.id = 1, 2
        reply.reference = SimpleNamespace(message_id=1)

        async def annotate(msgs):
            return {2: "（改過，原本打：我要去死澡）"}
        lines, _ = await fetch_recent_lines(_FakeChannel([reply, old]), tz=TZ8, limit=10,
                                            thread_replies=True, annotate=annotate)
        self.assertTrue(lines[1].endswith("我要去洗澡（改過，原本打：我要去死澡） ↩#1"), lines[1])

    async def test_annotate_is_not_called_without_messages(self):
        annotate = unittest.mock.AsyncMock(return_value={})
        await fetch_recent_lines(_FakeChannel([]), tz=TZ8, limit=10, annotate=annotate)
        annotate.assert_not_awaited()

    async def test_max_len_applied(self):
        ch = _FakeChannel([self._m(10, "一二三四五六", uid=700000000000000001)])
        lines, _ = await fetch_recent_lines(ch, tz=TZ8, limit=10, max_len=3)
        self.assertTrue(lines[0].endswith("一二三…"))

    async def test_preserves_whitespace_strict_equivalence(self):
        # fetch_recent_lines 走 compact=False，ambient/日記拿到的內容不壓縮空白、換行照留
        ch = _FakeChannel([self._m(10, "a\nb  c", uid=600000000000000001)])
        lines, _ = await fetch_recent_lines(ch, tz=TZ8, limit=10)
        self.assertTrue(lines[0].endswith(": a\nb  c"))

    async def test_on_error_called_returns_partial(self):
        seen = []
        ch = _FakeChannel([], raise_exc=RuntimeError("boom"))
        lines, pids = await fetch_recent_lines(
            ch, tz=TZ8, limit=10, collect_participant_ids=True,
            on_error=lambda e: seen.append(str(e)),
        )
        self.assertEqual(lines, [])
        self.assertEqual(seen, ["boom"])


if __name__ == "__main__":
    unittest.main()
