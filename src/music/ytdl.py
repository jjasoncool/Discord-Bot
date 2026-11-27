"""點歌用的 yt-dlp：關鍵字搜尋、取單首的串流資訊、展開歌單、背景下載到本機快取。

架構定位：功能層（`music`），依賴 yt-dlp。上層：`music.player`（點歌、播放、歌單）、`music.cog`（歌單標題預熱）。

介面：
- `YTDLSource.create_song(query)`：點歌的統一入口；網址走 `extract_single`（只取一首），其他當關鍵字搜尋（`search`）。
- `extract_single(url)`／`search(query)`／`extract_playlist_title(url)` 與展開歌單、`download_to_cache(url)`、`get_cache_path(video_id)`。
- `YTDLSource.ONLY_YOUTUBE`：網址不是 YouTube 時回給點歌的人的話。

規則：
- 只載入 YouTube 的解析器（`ALLOWED_EXTRACTORS`）：點歌的網址是群友打的，通用解析器什麼網頁都去抓，內部網路的位址也會連；
  不是 YouTube 的網址一個位元組都不連，回 `ONLY_YOUTUBE`，不把連不上、404 這類原文回給點歌的人（拿來試得出內網開了什麼）。
- 關鍵字搜尋自己加 `ytsearch:` 前綴：yt-dlp 的 `default_search` 寫在通用解析器裡，那個解析器沒載入。
- 同時只跑一個下載（`_download_semaphore`），下載限速，留頻寬給串流播放。
"""
import os
import re
import glob
import logging
import yt_dlp
import asyncio
from sys_settings.paths import APP_ROOT
from .exceptions import YTDLError
from .models import Song


def _unsupported_url(exc: BaseException) -> bool:
    """yt-dlp 的錯誤是不是「沒有允許的解析器對得上這個網址」（`end` 那個丟的）。"""
    inner = getattr(exc, "exc_info", None) or (None, None, None)
    return isinstance(exc, yt_dlp.utils.DownloadError) and isinstance(inner[1], yt_dlp.utils.UnsupportedError)

logger = logging.getLogger(__name__)

CACHE_DIR = str(APP_ROOT / "music" / "cache")


class YTDLSource:
    # 同時只允許 1 個下載任務，避免多個 yt-dlp 同時搶頻寬/CPU
    _download_semaphore = asyncio.Semaphore(1)

    # 點歌的網址是群友打的：只載入 YouTube 那組解析器（快取與歌單也只有 YouTube）。不載入通用解析器（什麼網頁都去抓），
    # 內部網路的網址就連不過去；`end` 是 yt-dlp 的「都對不上」解析器，對不上時丟 UnsupportedError、不連網。
    # yt-dlp 拿這些字整個比對小寫的解析器名稱：YouTube 那組有的帶冒號（youtube:tab）、有的不帶（youtubeytbe 處理帶歌單的
    # youtu.be 短網址），所以寫成 youtube 開頭的都算
    ALLOWED_EXTRACTORS = ['youtube.*', 'end']
    #: 給點歌的人看的：網址不是 YouTube
    ONLY_YOUTUBE = "只能點 YouTube 的連結，或直接打歌名搜尋。"

    YTDL_OPTIONS = {
        'format': '251/bestaudio/best',
        'noplaylist': False,
        'quiet': True,
        'no_warnings': True,
        'ignoreerrors': True,
        'extractor_args': {'youtube': {'player_client': ['android', 'web']}},
        'allowed_extractors': ALLOWED_EXTRACTORS,
        'sleep_interval': 2,
        'max_sleep_interval': 5,
    }

    # 單首歌播放時用（優先 opus，避免即時轉碼 AAC 的 CPU 開銷）
    SINGLE_OPTIONS = {
        'format': '251/bestaudio/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'extractor_args': {'youtube': {'player_client': ['android', 'web']}},
        'allowed_extractors': ALLOWED_EXTRACTORS,
    }

    # 下載到本地快取用（統一轉為 opus，限速避免搶頻寬）
    DOWNLOAD_OPTIONS = {
        'format': '251/bestaudio/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'extractor_args': {'youtube': {'player_client': ['android', 'web']}},
        'allowed_extractors': ALLOWED_EXTRACTORS,
        'outtmpl': os.path.join(CACHE_DIR, '%(id)s.%(ext)s'),
        'ratelimit': 3145728,  # 限速 3MB/s，保留頻寬給串流播放
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'opus',
            'preferredquality': '0',  # 0 = 來源是 opus 時 codec copy，非 opus 時用最高品質轉檔
        }],
    }

    SEARCH_OPTIONS = {
        'format': '251/bestaudio/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'extractor_args': {'youtube': {'player_client': ['android', 'web']}},
        'allowed_extractors': ALLOWED_EXTRACTORS,
    }

    @staticmethod
    def _is_url(query: str) -> bool:
        return query.startswith(('http://', 'https://'))

    @staticmethod
    def _extract_video_id(url: str) -> str | None:
        """從 YouTube URL 提取 video ID"""
        patterns = [
            r'(?:v=|/v/|youtu\.be/)([a-zA-Z0-9_-]{11})',
        ]
        for pattern in patterns:
            match = re.search(pattern, url)
            if match:
                return match.group(1)
        return None

    @staticmethod
    def get_cache_path(video_id: str) -> str | None:
        """檢查快取是否存在，回傳檔案路徑（支援任何副檔名）"""
        matches = glob.glob(os.path.join(CACHE_DIR, f"{video_id}.*"))
        for path in matches:
            if os.path.getsize(path) > 0:
                return path
        return None

    @staticmethod
    async def download_to_cache(url: str):
        """背景下載音訊到本地快取，Semaphore 確保同時只有一個下載"""
        video_id = YTDLSource._extract_video_id(url)
        if not video_id:
            return
        if YTDLSource.get_cache_path(video_id):
            return

        os.makedirs(CACHE_DIR, exist_ok=True)
        loop = asyncio.get_event_loop()

        async with YTDLSource._download_semaphore:
            # 等待期間可能已被其他任務下載完
            if YTDLSource.get_cache_path(video_id):
                return
            try:
                def _download():
                    with yt_dlp.YoutubeDL(YTDLSource.DOWNLOAD_OPTIONS) as ydl:
                        ydl.download([url])
                await loop.run_in_executor(None, _download)
                logger.info(f"[MusicCache] 已快取: {video_id}")
            except Exception as e:
                logger.warning(f"[MusicCache] 下載快取失敗 {video_id}: {e}")

    @staticmethod
    async def extract_info(url: str) -> list[dict]:
        """提取 URL 的音訊資訊（支援歌單，一次性回傳）"""
        loop = asyncio.get_event_loop()
        try:
            def _extract():
                with yt_dlp.YoutubeDL(YTDLSource.YTDL_OPTIONS) as ydl:
                    return ydl.extract_info(url, download=False)
            info = await loop.run_in_executor(None, _extract)
            if 'entries' in info:
                return [e for e in info['entries'] if e]
            return [info]
        except Exception as e:
            raise YTDLError(f"yt-dlp 提取失敗: {e}") from e

    @staticmethod
    def _extract_playlist_sync(url: str):
        """同步提取歌單，使用 lazy extraction 逐首產出。回傳 (playlist_title, entries)。"""
        ydl_opts = YTDLSource.YTDL_OPTIONS.copy()
        ydl_opts['extract_flat'] = 'in_playlist'
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)
            if not info:
                return (None, [])
            title = info.get('title')
            if 'entries' not in info:
                return (title, [info])
            return (title, [e for e in info['entries'] if e])

    @staticmethod
    async def extract_playlist_title(url: str) -> str | None:
        """只抓歌單標題（playlistend=1，不展開整份歌單，快速），供自動命名用"""
        loop = asyncio.get_event_loop()

        def _extract():
            opts = YTDLSource.YTDL_OPTIONS.copy()
            opts['extract_flat'] = 'in_playlist'
            opts['playlistend'] = 1  # 只需第一筆即可拿到歌單標題
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False)
                return info.get('title') if info else None

        try:
            return await loop.run_in_executor(None, _extract)
        except Exception as e:
            logger.warning(f"[YTDLSource] 抓取歌單標題失敗: {e}")
            return None

    @staticmethod
    async def extract_single(url: str) -> dict:
        """取得單首歌的串流資訊（不展開歌單）"""
        loop = asyncio.get_event_loop()
        try:
            def _extract():
                with yt_dlp.YoutubeDL(YTDLSource.SINGLE_OPTIONS) as ydl:
                    return ydl.extract_info(url, download=False)
            info = await loop.run_in_executor(None, _extract)
            if 'entries' in info:
                entries = [e for e in info['entries'] if e]
                if entries:
                    return entries[0]
            return info
        except Exception as e:
            if _unsupported_url(e):
                raise YTDLError(YTDLSource.ONLY_YOUTUBE) from e
            raise YTDLError(f"yt-dlp 單曲提取失敗: {e}") from e

    @staticmethod
    async def search(query: str) -> Song:
        """關鍵字搜尋，回傳第一筆結果"""
        loop = asyncio.get_event_loop()
        try:
            def _search():
                # 前綴自己加：yt-dlp 的 default_search 寫在通用解析器裡，那個解析器沒載入
                with yt_dlp.YoutubeDL(YTDLSource.SEARCH_OPTIONS) as ydl:
                    return ydl.extract_info(f"ytsearch:{query}", download=False)
            info = await loop.run_in_executor(None, _search)
            if 'entries' in info:
                entries = [e for e in info['entries'] if e]
                if not entries:
                    raise YTDLError(f"找不到結果：{query}")
                return Song.from_info(entries[0])
            return Song.from_info(info)
        except YTDLError:
            raise
        except Exception as e:
            raise YTDLError(f"搜尋失敗: {e}") from e

    @staticmethod
    async def create_song(query: str) -> Song:
        """統一入口：URL 走 extract_single（只取一首），關鍵字走 search"""
        if YTDLSource._is_url(query):
            info = await YTDLSource.extract_single(query)
            return Song.from_info(info)
        return await YTDLSource.search(query)
