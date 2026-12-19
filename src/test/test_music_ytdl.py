"""點歌的 yt-dlp 設定（`music/ytdl.py`）。

守的底線：
  - 不指定 YouTube 用戶端，交給 yt-dlp 的預設：寫死的用戶端被 YouTube 改成只給 SABR 串流時，每首新歌都抓不到
  - 每組設定都只載入 YouTube 的解析器：群友貼的別的網址一個位元組都不連
"""
import os
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from music import ytdl  # noqa: E402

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


if __name__ == "__main__":
    unittest.main()
