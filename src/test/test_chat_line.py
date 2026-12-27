"""聊天行的格式（`llm.preprocess.chat_line`），/askai、插話、日記共用。

守的底線：
  - 一行是「[時間] 名字#尾碼: 內容」，尾碼預設是 id 末 4 碼；預設壓成一行，換行會拆壞行的結構
  - bot 自己的行加「(你自己)」，自動轉貼認得出是替誰轉的，X 轉貼的附件不重複算圖
  - `line_label` 跟組好的行首一字不差：/askai 的聊天紀錄沒有編號，靠它指出哪一行
  - `(圖)` 標記數附件加上貼成網址的圖；模型看不懂格式的網址圖不標
  - 在問某張圖要有指著圖的寫法，地圖、圖鑑、這張卡不算：寧可沒附，也不把別人的圖混進回答

同檔另有 `fetch_recent_lines`、`picture_log`、「標 (圖) 卻沒附」的說明幾組。訊息與頻道都是假的。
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
from llm.preprocess import vision_image
from llm.preprocess.chat_line import (
    asks_about_a_picture,
    fetch_recent_lines,
    format_chat_line,
    is_link_repost,
    line_label,
    name_with_anchor,
    picture_log,
    posted_by,
    preview_images,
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
    """給模型認人與認圖的字：誰講的、誰幾點貼的、圖的出處與沒附的說明、自動轉貼替誰轉、在不在問某張圖。"""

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
                SimpleNamespace(role="question", kind="embedded", source=None, frames=["c"])]   # 不是哪一則訊息的圖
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


class PhotoRepostTests(unittest.TestCase):
    """X 附圖轉貼只算連結預覽。插話會另查原文，/askai 讀聊天紀錄靠這份預覽看圖。"""

    def setUp(self):
        self.original = _msg("https://x.com/a/status/42")
        self.repost = _msg(f"<{self.original.content}>", author_name="琇紫", author_id=5555, bot=True)
        self.repost.reference = SimpleNamespace(message_id=1, resolved=self.original)
        self.repost.attachments = [SimpleNamespace(filename=f"x_42_{i}.jpg", url=f"https://example.org/{i}.jpg")
                                   for i in range(1, 6)]

    def test_photos_are_attributed_to_the_poster_without_collecting_attachments_twice(self):
        self.assertIs(repost_poster(self.repost), self.original.author)
        self.assertEqual([], vision_image.attached_images(self.repost))
        self.assertEqual("[23:30] 琇紫#5555: <https://x.com/a/status/42>（自動轉貼 #1 的連結）",
                         format_chat_line(self.repost, TZ8, time_only=True, repost_target="#1"))

    def test_reposted_images_are_only_available_as_x_previews_in_order(self):
        first, second = self.repost.attachments[:2]
        first.proxy_url = "https://example.org/proxy.jpg"
        self.assertEqual([], preview_images(self.repost, limit=2))
        self.assertEqual([], preview_images(self.repost, limit=0, skip_tweets=False))
        images = preview_images(self.repost, limit=2, skip_tweets=False)
        self.assertEqual([first.url, second.url], [image.url for image in images])
        self.assertEqual(first.proxy_url, images[0].proxy_url)

    def test_ineligible_attachments_do_not_take_a_preview_slot(self):
        images = self.repost.attachments
        images[0].flags = SimpleNamespace(spoiler=True)
        images[1].filename = "SPOILER_photo.jpg"
        images[2].filename = "a.txt"
        images[3].url = None
        previews = preview_images(self.repost, limit=1, skip_tweets=False)
        self.assertEqual([images[4].url], [image.url for image in previews])
        self.repost.content = f"||{self.repost.content}||"
        self.assertEqual([], preview_images(self.repost, limit=1, skip_tweets=False))

    def test_spoiler_repost_stays_hidden_even_when_the_original_was_deleted(self):
        self.repost.content = f"||{self.repost.content}||"
        self.repost.attachments = [SimpleNamespace(filename="SPOILER_photo.png", url="https://example.org/photo.png")]
        for resolved in (SimpleNamespace(id=1), None):
            with self.subTest(resolved=resolved):
                self.repost.reference.resolved = resolved
                self.assertTrue(is_link_repost(self.repost))
                self.assertIsNone(repost_poster(self.repost))
                self.assertEqual([], vision_image.attached_images(self.repost, spoilers=True))

    def test_other_photos_and_replies_are_left_alone(self):
        for change in (dict(author=self.original.author), dict(reference=None), dict(reference=SimpleNamespace(message_id=None)),
                       dict(content=self.original.content),
                       dict(content=f"分享 {self.repost.content}"), dict(attachments=[]),
                       dict(attachments=[SimpleNamespace(filename="a.txt")])):
            with self.subTest(change=change):
                msg = SimpleNamespace(**(vars(self.repost) | change))
                self.assertFalse(is_link_repost(msg))
                if "attachments" not in change:
                    self.assertEqual(self.repost.attachments, vision_image.vision_attachments(msg))

    def test_replying_to_a_repost_only_calls_the_bot_with_an_explicit_mention(self):
        from llm.ambient import ambient_reply

        bot = SimpleNamespace(user=self.repost.author)
        repost = unittest.mock.Mock(spec=ambient_reply.discord.Message, **vars(self.repost))
        reply = SimpleNamespace(reference=SimpleNamespace(resolved=repost), mentions=[bot.user], content="有趣")
        self.assertFalse(ambient_reply._is_directed(bot, reply))
        reply.content = f"<@{bot.user.id}> 這是什麼？"
        self.assertTrue(ambient_reply._is_directed(bot, reply))


class SemanticTextTests(unittest.TestCase):
    """一則訊息給模型讀的文字（`semantic_message_text`）：純文字原樣，自訂表情不留原始代碼。"""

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
