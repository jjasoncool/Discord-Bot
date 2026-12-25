"""點歌：yt-dlp 的設定與串流網址（`music/ytdl.py`）、打歌名的選歌清單（`music/announcer.py` 的 `SongRequestModal`）。

守的底線：
  - 每組 yt-dlp 設定都只載入 YouTube 的解析器、不指定用戶端；交給 ffmpeg 的串流網址等到 `available_at` 才回（最多等一段）
  - 打歌名不直接加：列前幾筆（不列直播與預告）只給本人看，選了才加那一首；一張清單只加得進一首
  - 搜不到、清單上都不是時提醒把歌手講清楚或貼連結；選的那首放不了清單留著；貼網址照舊直接加
  - 人不在頻道就取消：選的時候、抓完那首要加進去之前各看一次
  - 加進去了就發公開那則、順位照加進去那一刻：改清單那則失敗、等 Discord 的時候佇列變了都不影響
  - 點歌失敗只回本人，一定記一行 log（誰、打了什麼、原始錯誤）
  - 抓不到的原因只有 `unplayable_reason` 一份：點歌與播放器跳過講的一樣，年齡限制也講得出來

yt-dlp 不連網：`YoutubeDL`、`extract_single`、`search_videos` 換成回固定資料；時間用 `FakeClock`，不真的等。
播放器那段借 `test_music_reconnect` 的假語音連線與假 ffmpeg 音源；Discord 的互動換成記下呼叫的假物件。
"""
import asyncio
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
import discord  # noqa: E402
import yt_dlp  # noqa: E402
from music import announcer  # noqa: E402
from music import player as music_player  # noqa: E402
from music import ytdl  # noqa: E402
from music.exceptions import YTDLError  # noqa: E402
from music.models import Song  # noqa: E402
from music.ytdl import SearchResult  # noqa: E402
from test import test_music_reconnect as voice_fakes  # noqa: E402  只拿假連線，模組名不會被當成測試再跑一次
from test.fake_clock import FakeClock  # noqa: E402

# yt-dlp 真正會丟的訊息（經 extract_single 包成 YTDLError 的樣子）
AGE_ERROR = ("yt-dlp 單曲提取失敗: ERROR: [youtube] aaaaaaaaaaa: Sign in to confirm your age. This video may be inappropriate "
             "for some users. Use --cookies-from-browser or --cookies for the authentication.")
COPYRIGHT_ERROR = ("yt-dlp 單曲提取失敗: ERROR: [youtube] aaaaaaaaaaa: Video unavailable. This video contains content "
                   "from SME, who has blocked it in your country on copyright grounds")
PRIVATE_ERROR = ("yt-dlp 單曲提取失敗: ERROR: [youtube] aaaaaaaaaaa: Private video. Sign in if you've been granted access "
                 "to this video. Use --cookies-from-browser or --cookies for the authentication.")
GONE_ERROR = "yt-dlp 單曲提取失敗: ERROR: [youtube] aaaaaaaaaaa: Video unavailable"
# 影片還在，只是 YouTube 這時只給拿不到下載網址的格式
FORMAT_ERROR = ("yt-dlp 單曲提取失敗: ERROR: [youtube] aaaaaaaaaaa: Requested format is not available. "
                "Use --list-formats for a list of available formats")
AGE_REASON = "有年齡限制，YouTube 要登入才給看"


OPTION_SETS = ("YTDL_OPTIONS", "SINGLE_OPTIONS", "DOWNLOAD_OPTIONS", "SEARCH_OPTIONS")


class OptionTests(unittest.TestCase):
    def test_every_option_set_leaves_client_choice_to_yt_dlp(self):
        for name in OPTION_SETS:
            youtube_args = getattr(ytdl.YTDLSource, name).get("extractor_args", {}).get("youtube", {})
            self.assertNotIn("player_client", youtube_args, f"{name} 寫死了 YouTube 用戶端")

    def test_every_option_set_loads_only_youtube_extractors(self):
        for name in OPTION_SETS:
            self.assertEqual(ytdl.YTDLSource.ALLOWED_EXTRACTORS,
                             getattr(ytdl.YTDLSource, name).get("allowed_extractors"), name)


class ExtractStreamTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = FakeClock(start=1000.0)
        self.enterContext(mock.patch.object(ytdl, "_clock", self.clock.now))
        self.enterContext(mock.patch.object(ytdl, "_sleep", self.clock.sleep))

    def returns(self, info):
        self.enterContext(mock.patch.object(ytdl.YTDLSource, "extract_single", mock.AsyncMock(return_value=info)))

    async def test_waits_until_the_url_is_available(self):
        self.returns({"url": "u", "available_at": 1005})
        info = await ytdl.YTDLSource.extract_stream("https://youtu.be/x")
        self.assertEqual("u", info["url"])
        self.assertEqual(1005, self.clock.now(), "要剛好等到 available_at：早了網址讀不到，晚了每首白等")

    async def test_returns_at_once_when_already_available_or_not_given(self):
        for info in ({"url": "u", "available_at": 990}, {"url": "u"}):
            self.returns(info)
            await ytdl.YTDLSource.extract_stream("https://youtu.be/x")
            self.assertEqual(1000, self.clock.now(), f"{info} 不用等")

    async def test_wait_is_capped(self):
        self.returns({"url": "u", "available_at": 1000 + 3600})
        with self.assertLogs(ytdl.logger, "WARNING"):
            await ytdl.YTDLSource.extract_stream("https://youtu.be/x")
        self.assertEqual(1000 + ytdl.MAX_STREAM_WAIT_SECONDS, self.clock.now())


class PlayerStreamTests(voice_fakes.VoiceReconnectTestCase):
    """沒快取的歌走串流：播放器交給 ffmpeg 的網址要等過 available_at（`_play_next` 要經 `extract_stream`）。"""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.voice = voice_fakes.FakeVoiceClient(self.guild, self.channel, connected=True)
        self.guild.voice_client = self.voice
        self.player.voice_client = self.voice
        self.player.queue.add_to_main([Song(title="一", url="", webpage_url="https://youtu.be/vid1", duration=300)])
        self.enterContext(mock.patch.object(ytdl, "_clock", self.clock.now))
        self.enterContext(mock.patch.object(ytdl, "_sleep", self.clock.sleep))
        self.opened_at: list[float] = []

        def fake_ffmpeg(path, **kwargs):
            self.opened_at.append(self.clock.now())
            return voice_fakes.FakeSource(path, **kwargs)

        self.enterContext(mock.patch.object(music_player.discord, "FFmpegPCMAudio", fake_ffmpeg))
        self.enterContext(mock.patch.object(music_player.YTDLSource, "get_cache_path", staticmethod(lambda video_id: None)))
        self.enterContext(mock.patch.object(music_player.YTDLSource, "extract_single", mock.AsyncMock(
            return_value={"url": "https://stream/vid1", "available_at": self.clock.now() + 5})))
        self.enterContext(mock.patch.object(music_player.YTDLSource, "download_to_cache", mock.AsyncMock()))
        self.enterContext(mock.patch.object(music_player.MusicPlayer, "_save_last_position", staticmethod(lambda vid: None)))
        self.enterContext(mock.patch.object(music_player.MusicPlayer, "_prefetch_next", mock.AsyncMock()))

    async def test_stream_url_reaches_ffmpeg_only_after_it_is_available(self):
        start = self.clock.now()
        task = asyncio.create_task(self.player._play_next())
        await voice_fakes.until(lambda: self.voice.sources)
        self.assertEqual("https://stream/vid1", self.voice.sources[0].path)
        self.assertEqual([start + 5], self.opened_at, "廣告時間還沒過就交給 ffmpeg，YouTube 回 403、那首會被跳過")
        self.voice.end_playback(connected=True)
        await task

    async def test_age_restricted_song_is_skipped_with_the_shared_reason(self):
        """播放器跳過那則的原因跟點歌講的同一句（`unplayable_reason`）。"""
        self.player.announcer = SimpleNamespace(send_skipped_notice=mock.AsyncMock())
        music_player.YTDLSource.extract_single.side_effect = YTDLError(AGE_ERROR)
        await self.player._play_next()
        song, reason = self.player.announcer.send_skipped_notice.await_args.args
        self.assertEqual("一", song.title)
        self.assertEqual(AGE_REASON, reason)
        self.assertFalse(self.voice.sources, "抓不到的歌不交給 ffmpeg")


class ReasonTests(unittest.TestCase):
    def test_each_known_failure_gets_its_reason(self):
        cases = {
            AGE_ERROR: AGE_REASON,
            COPYRIGHT_ERROR: "版權限制，已被權利方封鎖",   # 訊息也有 unavailable：要先認 blocked
            PRIVATE_ERROR: "私人影片，無法存取",
            GONE_ERROR: "影片已不存在或被移除",
            FORMAT_ERROR: "無法取得串流資訊",   # 也有 not available：影片還在，不能說成已下架
            "yt-dlp 單曲提取失敗: timed out": "無法取得串流資訊",
        }
        for message, reason in cases.items():
            self.assertEqual(reason, ytdl.unplayable_reason(YTDLError(message)), message)


class FakeYoutubeDL:
    """yt-dlp 的替身：記下設定與網址，回 `reply`（是例外就丟出來）。"""

    calls: list[tuple[dict, str]] = []
    reply: object = None

    def __init__(self, options):
        self.options = options

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=False):
        FakeYoutubeDL.calls.append((self.options, url))
        if isinstance(FakeYoutubeDL.reply, BaseException):
            raise FakeYoutubeDL.reply
        return FakeYoutubeDL.reply


class FakeYtdlTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeYoutubeDL.calls = []
        self.enterContext(mock.patch.object(ytdl.yt_dlp, "YoutubeDL", FakeYoutubeDL))


class SearchTests(FakeYtdlTestCase):
    async def test_lists_the_top_results_without_live_streams(self):
        def entry(video_id, title, **extra):
            return {"_type": "url", "ie_key": "Youtube", "id": video_id, "title": title, "channel": "頻道 ",
                    "url": f"https://www.youtube.com/watch?v={video_id}", **extra}
        FakeYoutubeDL.reply = {"_type": "playlist", "entries": [
            entry("aaaaaaaaaaa", "稻香", duration=224.0, live_status=None),
            entry("bbbbbbbbbbb", "稻香 直播中", live_status="is_live"),
            entry("ccccccccccc", "稻香 首播預告", live_status="is_upcoming"),
            entry("ddddddddddd", "稻香 鋼琴版", duration=None, live_status="was_live"),
            entry("eeeeeeeeeee", "某個歌單", ie_key="YoutubeTab"),
        ]}
        results = await ytdl.YTDLSource.search_videos("稻香")

        options, url = FakeYoutubeDL.calls[0]
        self.assertEqual("ytsearch5:稻香", url)
        self.assertEqual("in_playlist", options.get("extract_flat"), "要扁平搜尋：不抓每一筆的格式，一秒內回")
        self.assertEqual([
            SearchResult("aaaaaaaaaaa", "稻香", "頻道", 224, "https://www.youtube.com/watch?v=aaaaaaaaaaa"),
            SearchResult("ddddddddddd", "稻香 鋼琴版", "頻道", 0, "https://www.youtube.com/watch?v=ddddddddddd"),
        ], results)

    async def test_search_failure_raises_ytdl_error(self):
        FakeYoutubeDL.reply = yt_dlp.utils.DownloadError("Unable to download API page")
        with self.assertRaises(YTDLError):
            await ytdl.YTDLSource.search_videos("稻香")


class NonYouTubeUrlTests(FakeYtdlTestCase):
    async def test_non_youtube_url_says_only_youtube(self):
        unsupported = yt_dlp.utils.UnsupportedError("http://10.0.0.1/")
        FakeYoutubeDL.reply = yt_dlp.utils.DownloadError("Unsupported URL", exc_info=(type(unsupported), unsupported, None))
        with self.assertRaises(YTDLError) as caught:
            await ytdl.YTDLSource.extract_single("http://10.0.0.1/")
        self.assertEqual(ytdl.YTDLSource.ONLY_YOUTUBE, ytdl.unplayable_reason(caught.exception))


def watch(video_id):
    return f"https://www.youtube.com/watch?v={video_id}"


RESULTS = [
    SearchResult("aaaaaaaaaaa", "稻香", "周杰倫 Jay Chou", 224, watch("aaaaaaaaaaa")),
    SearchResult("bbbbbbbbbbb", "稻香 *Live*", "", 3723, watch("bbbbbbbbbbb")),
    SearchResult("ccccccccccc", "稻香 鋼琴版", "琴房", 0, watch("ccccccccccc")),
]


class FakeInteraction:
    """Discord 互動的替身：回應、追加訊息、改原訊息都只記下來。"""

    def __init__(self, user):
        self.user = user
        self.response = SimpleNamespace(defer=mock.AsyncMock(), send_message=mock.AsyncMock())
        self.list_message = SimpleNamespace(edit=mock.AsyncMock())   # followup 送出的那則（選歌清單）
        self.followup = SimpleNamespace(send=mock.AsyncMock(return_value=self.list_message))
        self.edit_original_response = mock.AsyncMock()

    def sent(self):
        """追加送出的每一則：(文字, 是否只有本人看得到, view)。"""
        return [(call.args[0], call.kwargs.get("ephemeral", False), call.kwargs.get("view"))
                for call in self.followup.send.await_args_list]

    def last_edit(self):
        kwargs = self.edit_original_response.await_args.kwargs
        return kwargs["content"], kwargs["view"]


class SongRequestTests(unittest.IsolatedAsyncioTestCase):
    """面板的點歌視窗：歌名 → 清單 → 選一首；網址 → 直接加。"""

    async def asyncSetUp(self):
        bot = SimpleNamespace(get_channel=lambda channel_id: None, loop=asyncio.get_running_loop())
        self.player = music_player.MusicPlayer(bot, SimpleNamespace(voice_channel_id=42, audio_mode="pcm"))
        self.cog = SimpleNamespace(config=SimpleNamespace(voice_channel_id=42), player=self.player)
        self.user = SimpleNamespace(id=7, display_name="小明", voice=SimpleNamespace(channel=SimpleNamespace(id=42)))
        self.search = mock.AsyncMock(return_value=list(RESULTS))
        self.enterContext(mock.patch.object(ytdl.YTDLSource, "search_videos", self.search))
        self.fetched: list[str] = []
        self.broken: dict[str, str] = {}
        self.gate: asyncio.Event | None = None
        self.while_fetching = lambda: None   # 抓歌那幾秒裡發生的事

        async def fake_extract(url):
            self.fetched.append(url)
            if self.gate is not None:
                await self.gate.wait()
            self.while_fetching()
            if url in self.broken:
                raise YTDLError(self.broken[url])
            title = next((r.title for r in RESULTS if r.url == url), "貼的那首")
            return {"url": f"https://stream/{url[-11:]}", "title": title, "webpage_url": url, "duration": 200}

        self.enterContext(mock.patch.object(ytdl.YTDLSource, "extract_single", fake_extract))

    async def submit(self, text):
        modal = announcer.SongRequestModal(self.cog)
        modal.query._value = text   # Discord 送來的輸入就放在這裡
        interaction = FakeInteraction(self.user)
        await modal.on_submit(interaction)
        return interaction

    async def listing(self, text="稻香"):
        """打歌名、回選歌清單那則的文字與 view。"""
        interaction = await self.submit(text)
        [(content, ephemeral, view)] = interaction.sent()
        self.assertTrue(ephemeral, "清單只給點歌的人看")
        return content, view

    async def choose(self, view, index, interaction=None):
        """從清單的下拉選單選第 index 筆（從 0 起），走選單自己的 callback。"""
        interaction = interaction or FakeInteraction(self.user)
        select = view.children[0]
        select._values = [str(index)]   # Discord 送來的選擇就放在這裡
        await select.callback(interaction)
        return interaction

    def queued(self):
        return [(song.title, song.requested_by_id) for song in self.player.queue.interrupt_queue]

    async def test_song_name_lists_results_to_pick_from(self):
        content, view = await self.listing()
        self.search.assert_awaited_once_with("稻香")
        self.assertEqual([
            "🔎 搜尋「稻香」的前 3 筆，選一首加進點歌：",
            "1. 稻香｜周杰倫 Jay Chou｜3:44",
            "2. 稻香 \\*Live\\*｜1:02:03",
            "3. 稻香 鋼琴版｜琴房",
            f"都不是？{announcer.CLARIFY_HINT}",
        ], content.split("\n"))
        options = view.children[0].options
        self.assertEqual(["1. 稻香", "2. 稻香 *Live*", "3. 稻香 鋼琴版"], [o.label for o in options])
        self.assertEqual(["周杰倫 Jay Chou・3:44", "1:02:03", "琴房"], [o.description for o in options])
        self.assertEqual([], self.fetched, "還沒選就不抓、不加")
        self.assertEqual([], self.queued())

    async def test_picking_adds_that_song(self):
        _, view = await self.listing()
        interaction = await self.choose(view, 1)
        self.assertEqual([watch("bbbbbbbbbbb")], self.fetched)
        self.assertEqual([("稻香 *Live*", 7)], self.queued())
        self.assertEqual(("✅ 已加進點歌：**稻香 \\*Live\\***", None), interaction.last_edit(), "清單換成結果、拿掉選單")
        self.assertEqual([("<@7> 點了 **稻香 \\*Live\\***（排隊第 1 順位）", False, None)], interaction.sent())

    async def test_picking_twice_adds_one_song(self):
        """抓歌要幾秒，這段時間又選了一次：只加得進一首。"""
        _, view = await self.listing()
        self.gate = asyncio.Event()
        first = asyncio.create_task(self.choose(view, 0))
        await voice_fakes.until(lambda: self.fetched)
        second = asyncio.create_task(self.choose(view, 2))
        for _ in range(20):
            await asyncio.sleep(0)
        self.gate.set()
        await asyncio.gather(first, second)
        self.assertEqual([("稻香", 7)], self.queued())
        self.assertEqual([watch("aaaaaaaaaaa")], self.fetched)
        self.assertTrue(view.is_finished(), "加過一首就收掉清單")

    async def test_unplayable_pick_keeps_the_list(self):
        _, view = await self.listing()
        self.broken[watch("aaaaaaaaaaa")] = AGE_ERROR
        with self.assertLogs(announcer.logger, "WARNING") as logs:
            interaction = await self.choose(view, 0)
        content, kept = interaction.last_edit()
        lines = content.split("\n")
        self.assertEqual(f"❌ 第 1 首放不了：{AGE_REASON}。選別首試試。", lines[0])
        self.assertEqual("1. 稻香｜周杰倫 Jay Chou｜3:44", lines[2], "清單照樣列著")
        self.assertIs(view, kept, "選單留著讓他改選")
        self.assertEqual([], self.queued())
        self.assertEqual([], interaction.sent(), "放不了不發公開那則")
        line = logs.output[0]
        for part in ("小明", "7", "稻香", "Sign in to confirm your age"):
            self.assertIn(part, line)

        await self.choose(view, 2)
        self.assertEqual([("稻香 鋼琴版", 7)], self.queued())

    async def test_leaving_voice_before_picking_cancels(self):
        _, view = await self.listing()
        self.user.voice = None
        with self.assertLogs(announcer.logger, "INFO") as logs:
            interaction = await self.choose(view, 0)
        self.assertEqual((announcer.LEFT_CHANNEL, None), interaction.last_edit())
        self.assertEqual([], self.fetched)
        self.assertEqual([], self.queued())
        self.assertEqual("INFO", logs.records[0].levelname, "人不在頻道不是錯，記 INFO")

    async def test_leaving_while_the_song_is_fetched_cancels(self):
        """抓歌比離開後的寬限久：離開時的移除早跑完了，這首不能晚一步加進去。"""
        def leave():
            self.user.voice = None
        self.while_fetching = leave
        _, view = await self.listing()
        with self.assertLogs(announcer.logger, "INFO") as logs:
            picked = await self.choose(view, 0)
        self.assertEqual([], self.queued())
        self.assertEqual((announcer.LEFT_CHANNEL, None), picked.last_edit())
        self.assertEqual([], picked.sent(), "沒加進去不發公開那則")
        self.assertEqual("INFO", logs.records[0].levelname)

        self.user.voice = SimpleNamespace(channel=SimpleNamespace(id=42))
        self.while_fetching = leave
        posted = await self.submit("https://youtu.be/zzzzzzzzzzz")
        self.assertEqual([], self.queued(), "貼網址的也一樣")
        self.assertEqual([(announcer.LEFT_CHANNEL, True, None)], posted.sent())

    async def test_list_edit_failure_still_announces(self):
        """歌已經加進去，改清單那則碰上 Discord 出錯：公開那則照發，不然本人以為沒點到、再點一次就排兩首。"""
        _, view = await self.listing()
        interaction = FakeInteraction(self.user)
        interaction.edit_original_response.side_effect = discord.DiscordServerError(
            SimpleNamespace(status=503, reason="Service Unavailable"), "")
        with self.assertLogs(announcer.logger, "WARNING") as logs:
            await self.choose(view, 0, interaction)
        self.assertEqual([("稻香", 7)], self.queued())
        self.assertEqual([("<@7> 點了 **稻香**（排隊第 1 順位）", False, None)], interaction.sent())
        self.assertIn("503", logs.output[0])

    async def test_queue_position_is_taken_when_the_song_is_added(self):
        """改清單那則要等 Discord 回應，這段時間播到這首、佇列空了：公開那則照樣寫加進去那一刻的順位。"""
        _, view = await self.listing()
        interaction = FakeInteraction(self.user)
        interaction.edit_original_response.side_effect = lambda **kwargs: self.player.queue.get_next()
        await self.choose(view, 0, interaction)
        self.assertEqual([("<@7> 點了 **稻香**（排隊第 1 順位）", False, None)], interaction.sent())

    async def test_no_results_asks_for_the_singer_or_a_link(self):
        self.search.return_value = []
        with self.assertLogs(announcer.logger, "WARNING") as logs:
            interaction = await self.submit("要愛愛")
        self.assertEqual([(f"❌ YouTube 沒搜到「要愛愛」。{announcer.CLARIFY_HINT}", True, None)], interaction.sent())
        self.assertIn("要愛愛", logs.output[0])
        self.assertIn("小明", logs.output[0])

    async def test_search_failure_is_told_and_logged(self):
        self.search.side_effect = YTDLError("搜尋失敗: Unable to download API page")
        with self.assertLogs(announcer.logger, "WARNING") as logs:
            interaction = await self.submit("稻香")
        self.assertEqual([("❌ 點歌失敗：搜尋失敗，晚點再試。", True, None)], interaction.sent())
        self.assertIn("Unable to download API page", logs.output[0])

    async def test_url_is_added_without_a_list(self):
        interaction = await self.submit("https://youtu.be/zzzzzzzzzzz")
        self.search.assert_not_awaited()
        self.assertEqual(["https://youtu.be/zzzzzzzzzzz"], self.fetched)
        self.assertEqual([("貼的那首", 7)], self.queued())
        self.assertEqual([("<@7> 點了 **貼的那首**（排隊第 1 順位）", False, None)], interaction.sent())

    async def test_url_failure_tells_the_reason(self):
        self.broken["https://youtu.be/zzzzzzzzzzz"] = COPYRIGHT_ERROR
        with self.assertLogs(announcer.logger, "WARNING") as logs:
            interaction = await self.submit("https://youtu.be/zzzzzzzzzzz")
        self.assertEqual([("❌ 點歌失敗：版權限制，已被權利方封鎖", True, None)], interaction.sent())
        self.assertIn("copyright", logs.output[0])

    async def test_list_times_out(self):
        interaction = await self.submit("稻香")
        [(_, _, view)] = interaction.sent()
        await view.on_timeout()
        interaction.list_message.edit.assert_awaited_once_with(content=announcer.PICK_TIMED_OUT, view=None)


if __name__ == "__main__":
    unittest.main()
