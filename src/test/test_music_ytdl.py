"""點歌的 yt-dlp 設定與串流網址（`music/ytdl.py`）。

守的底線：
  - 不指定 YouTube 用戶端，交給 yt-dlp 的預設：寫死的用戶端被 YouTube 改成只給 SABR 串流時，每首新歌都抓不到
  - 每組設定都只載入 YouTube 的解析器：群友貼的別的網址一個位元組都不連
  - 交給 ffmpeg 的串流網址等到 `available_at` 才回：在那之前 YouTube 一律回 403，ffmpeg 一開就結束、那首被跳過
  - 時刻離譜時最多等 `MAX_STREAM_WAIT_SECONDS`，不把播放卡住

yt-dlp 不連網：`extract_single` 換成回固定資料；時間用 `FakeClock`，不真的等。
播放器那段借 `test_music_reconnect` 的假語音連線與假 ffmpeg 音源。
"""
import asyncio
import os
import sys
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from music import player as music_player  # noqa: E402
from music import ytdl  # noqa: E402
from music.models import Song  # noqa: E402
from test import test_music_reconnect as voice_fakes  # noqa: E402  只拿假連線，模組名不會被當成測試再跑一次
from test.fake_clock import FakeClock  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
