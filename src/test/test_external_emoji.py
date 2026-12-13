"""別的伺服器的表情與貼圖給模型看圖（llm/preprocess/external_emoji.py）與共用圖片下載。

守的底線：
- 只處理別的伺服器的：表情名稱不在字典、貼圖不在本伺服器（快取還沒載完時看伺服器自己的清單）；本伺服器的不下載（描述由管理員維護）
- Lottie 動態貼圖沒有圖檔，跳過；每則最多 2 張
- 下載失敗或沒有對象時什麼都不加，不擋回覆；沒有對象時完全不連網
- 下載的圖一律縮到長邊上限、轉 JPEG；打不開的（回 200 的錯誤頁、不收的格式）跳過
- 插話（`_media_context`：文字、貼圖、伺服器都交進去，貼文的在前）與 /askai（test_askai_flow）都有接上

執行：
    cd src && python -m unittest test.test_external_emoji -v
"""

import asyncio
import base64
import io
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess import emoji_dictionary as ed  # noqa: E402
from llm.preprocess import external_emoji as xe  # noqa: E402
from llm.preprocess import vision_image  # noqa: E402

# 字典登錄過的就是本伺服器的表情，描述待填的（pending）也算
KNOWN = {"frog_angry": ed.EmojiEntry("frog_angry", "生氣", "negative"),
         "pending": ed.EmojiEntry("pending", "", None)}


def sticker(sid, name, fmt="png"):
    return SimpleNamespace(id=sid, name=name, format=SimpleNamespace(name=fmt),
                           url=f"https://media.discordapp.net/stickers/{sid}.{fmt}")


class TargetTests(unittest.TestCase):
    """從一則訊息挑出要附圖的表情與貼圖：只挑別的伺服器的。"""

    def targets(self, text, stickers=(), known_stickers=()):
        with mock.patch.object(ed, "entries", return_value=KNOWN), \
             mock.patch.object(xe.sticker_cache, "is_known", side_effect=lambda sid, guild=None: sid in known_stickers):
            return xe._targets(text, stickers)

    def test_a_sticker_of_this_server_counts_as_ours_before_the_cache_is_loaded(self):
        """重啟後快取還沒載完時，本伺服器的貼圖在伺服器自己的清單裡：不當成別的伺服器的、不附圖。"""
        guild = SimpleNamespace(stickers=[SimpleNamespace(id=10)])
        with mock.patch.object(ed, "entries", return_value=KNOWN), \
             mock.patch.object(xe.sticker_cache, "_sticker_cache", {}), \
             mock.patch.object(xe.sticker_dictionary, "lookup", return_value=None), \
             mock.patch.object(xe, "download_images", mock.AsyncMock(return_value=["圖"])) as download:
            got = asyncio.run(xe.external_emoji_context("", [sticker(10, "本服的"), sticker(11, "別人的")], guild=guild,
                                                        session=object()))
        self.assertEqual((["（附圖：別的伺服器的貼圖「別人的」）"], ["圖"]), got)
        self.assertEqual(1, download.await_count)

    def test_only_other_servers(self):
        got = self.targets("<:frog_angry:1> <:pending:2> <a:worryWDYM:3>",
                           [sticker(10, "NanaSussy"), sticker(11, "貓咪哭哭")], known_stickers={11})
        self.assertEqual(got, [("表情 :worryWDYM:", "https://cdn.discordapp.com/emojis/3.gif"),
                               ("貼圖「NanaSussy」", "https://media.discordapp.net/stickers/10.png")])

    def test_lottie_stickers_have_no_picture(self):
        self.assertEqual(self.targets("", [sticker(12, "動態", fmt="lottie")]), [])


class ContextTests(unittest.TestCase):
    """`external_emoji_context` 組給模型的說明與圖。"""

    def run_context(self, text, stickers=(), download=None):
        download = download or mock.AsyncMock(side_effect=lambda session, urls, limit: [f"img:{urls[0]}"])
        with mock.patch.object(ed, "entries", return_value=KNOWN), \
             mock.patch.object(xe.sticker_cache, "is_known", return_value=False), \
             mock.patch.object(xe, "download_images", download):
            return asyncio.run(xe.external_emoji_context(text, stickers, session=object())), download

    def test_note_and_images(self):
        (notes, images), _ = self.run_context("<:worryWDYM:3>", [sticker(10, "NanaSussy")])
        self.assertEqual(notes, ["（附圖：別的伺服器的表情 :worryWDYM:、貼圖「NanaSussy」）"])
        self.assertEqual(len(images), 2)

    def test_at_most_two(self):
        (_, images), _ = self.run_context("<:a1:1> <:a2:2> <:a3:3>")
        self.assertEqual(len(images), xe.MAX_IMAGES)

    def test_failed_download_adds_nothing(self):
        (out, _) = self.run_context("<:worryWDYM:3>", download=mock.AsyncMock(return_value=[]))
        self.assertEqual(out, ([], []))

    def test_nothing_to_show_never_touches_the_network(self):
        (out, download) = self.run_context("<:frog_angry:1> 普通的話")
        self.assertEqual(out, ([], []))
        download.assert_not_called()
        # 呼叫端沒給連線時（/askai、插話都是）：連線都不該開
        import aiohttp
        with mock.patch.object(ed, "entries", return_value=KNOWN), \
             mock.patch.object(aiohttp, "ClientSession") as opened:
            asyncio.run(xe.external_emoji_context("<:frog_angry:1> 普通的話"))
        opened.assert_not_called()


class _Resp:
    """假的 aiohttp 回應：safe_fetch 看狀態與標頭，再從 content.iter_chunked 一塊塊讀（content 就是自己）。"""

    def __init__(self, status, body):
        self.status, self.body = status, body
        self.headers, self.content_length = {}, None
        self.content = self

    async def iter_chunked(self, n):
        for start in range(0, len(self.body), n):
            yield self.body[start:start + n]

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _picture(size, fmt="PNG"):
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGBA", size, (200, 30, 30, 128)).save(buf, format=fmt)
    return buf.getvalue()


class DownloadTests(unittest.TestCase):
    def download(self, pages, *, limit):
        session = SimpleNamespace(get=lambda url, **kwargs: pages[url.rsplit("/", 1)[-1]])
        return asyncio.run(vision_image.download_images(session, [f"https://cdn.example/{name}" for name in pages],
                                                        limit=limit, max_bytes=50_000))

    def test_only_pictures_that_open_come_back_as_shrunk_jpegs(self):
        pages = {"small": _Resp(200, _picture((10, 10))), "page": _Resp(200, b"<html>not found</html>"),
                 "bitmap": _Resp(200, _picture((10, 10), "BMP")), "bad": _Resp(404, b""),
                 "big": _Resp(200, b"x" * 60_000), "wide": _Resp(200, _picture((3000, 40)))}
        got = [base64.b64decode(b64) for b64 in self.download(pages, limit=5)]
        self.assertEqual(2, len(got), "錯誤頁、不收的格式、404、太大的跳過")
        self.assertTrue(all(image.startswith(b"\xff\xd8\xff") for image in got), "一律轉成 JPEG")
        from PIL import Image

        with Image.open(io.BytesIO(got[1])) as wide:
            self.assertEqual(1280, max(wide.size), "大圖縮到長邊上限")

    def test_stops_at_the_limit(self):
        pages = {"a": _Resp(200, _picture((10, 10))), "b": _Resp(200, _picture((12, 12)))}
        self.assertEqual(1, len(self.download(pages, limit=1)))


class AmbientMediaTests(unittest.TestCase):
    """插話的 `_media_context`：一則訊息的文字與貼圖交給 X 貼文、表情兩個零件，說明與圖都是貼文的在前。
    最新那則、被回覆那則都走它，照行為測在 test_ambient_pass_flow。"""

    def test_text_stickers_and_guild_reach_both_and_tweets_come_first(self):
        from llm.ambient import ambient_reply

        calls = []

        async def tweets(text):
            calls.append(("tweets", text))
            return ["（X 貼文）"], ["TW"]

        async def emojis(text, stickers=(), *, guild=None, session=None):
            calls.append(("emoji", text, list(stickers), guild))
            return ["（附圖：表情）"], ["EM"]

        guild, st = SimpleNamespace(id=1), sticker(10, "NanaSussy")
        msg = SimpleNamespace(content="看 https://x.com/a/status/1", stickers=[st], guild=guild)
        with mock.patch.object(ambient_reply, "expand_tweets", tweets), \
             mock.patch.object(ambient_reply, "external_emoji_context", emojis):
            got = asyncio.run(ambient_reply._media_context(msg))
        self.assertEqual((["（X 貼文）", "（附圖：表情）"], ["TW", "EM"]), got)
        self.assertEqual([("tweets", msg.content), ("emoji", msg.content, [st], guild)], calls)


if __name__ == "__main__":
    unittest.main()
