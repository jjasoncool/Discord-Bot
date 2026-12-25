"""點歌用的 yt-dlp：搜尋候選、取單首的串流資訊、展開歌單、背景下載到本機快取。

架構定位：介面層（`music/`），依賴 yt-dlp。上層：`music.player`（點歌、播放、歌單）、`music.announcer`（點歌的搜尋清單）、
`music.cog`（歌單標題預熱）。

介面：
- `YTDLSource.is_url(query)`：點歌輸入是網址還是歌名。
- `YTDLSource.search_videos(query)`：打歌名時搜 YouTube 前幾筆（`SearchResult` 的清單），給點歌的人自己挑。
- `YTDLSource.create_song(url)`：照網址抓一首（`extract_single`）；點歌只收網址，打歌名的先經上面的搜尋、選好才交網址。
- `extract_single(url)`／`extract_playlist_title(url)` 與展開歌單、`download_to_cache(url)`、`get_cache_path(video_id)`。
- `extract_stream(url)`：同 `extract_single`，但等到串流網址讀得到才回；要馬上交給 ffmpeg 播的用這個。
- `unplayable_reason(exc)`：抓不到一首歌的原因換成給群友看的一句（播放器跳過、點歌失敗共用）。
- `YTDLSource.ONLY_YOUTUBE`：網址不是 YouTube 時回給點歌的人的話。

規則：
- 只載入 YouTube 的解析器（`ALLOWED_EXTRACTORS`）：點歌的網址是群友打的，通用解析器什麼網頁都去抓，內部網路的位址也會連；
  不是 YouTube 的網址一個位元組都不連，回 `ONLY_YOUTUBE`，不把連不上、404 這類原文回給點歌的人（拿來試得出內網開了什麼）。
- 搜尋自己加 `ytsearch5:` 這類前綴：yt-dlp 的 `default_search` 寫在通用解析器裡，那個解析器沒載入。
  搜尋用扁平模式（`extract_flat`）：清單只要標題、頻道、長度，不抓每一筆的格式，五筆一秒內回；直播中與預告不列（不是一首歌）。
- 不指定 YouTube 用戶端（`player_client`）：哪幾種用戶端拿得到有下載網址的格式由 YouTube 決定、隨時會變，
  yt-dlp 每版跟著換預設；寫死的那組一被 YouTube 改成只給 SABR 串流，就只剩縮圖、每首新歌都抓不到。
  映像要裝 deno（`yt-dlp[deno]`），yt-dlp 才解得開 YouTube 的 JS 檢查、用完整的預設用戶端。
- 串流網址在 YouTube 的片頭廣告時間過了之前一律回 403，yt-dlp 把那個時刻記在格式的 `available_at`：
  它自己的下載器會先等，交給 ffmpeg 的網址要經 `extract_stream` 等過。
- 同時只跑一個下載（`_download_semaphore`），下載限速，留頻寬給串流播放。
"""
import os
import re
import glob
import logging
import time
import yt_dlp
import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from sys_settings.paths import APP_ROOT
from .exceptions import YTDLError
from .models import Song


def _unsupported_url(exc: BaseException | None) -> bool:
    """yt-dlp 的錯誤是不是「沒有允許的解析器對得上這個網址」（`end` 那個丟的）。"""
    inner = getattr(exc, "exc_info", None) or (None, None, None)
    return isinstance(exc, yt_dlp.utils.DownloadError) and isinstance(inner[1], yt_dlp.utils.UnsupportedError)


def unplayable_reason(exc: BaseException) -> str:
    """抓不到一首歌的原因，換成給群友看的一句。

    照 yt-dlp 錯誤訊息裡的英文認，順序有意義：年齡限制最具體、放最前面，只認它自己那句（私人影片的提示也有 Sign in）；
    版權封鎖的訊息同時有 blocked 與 unavailable，要先認 blocked；拿不到格式（Requested format is not available）的影片還在、
    只是這時拿不到能播的格式，要在認 not available 之前歸到「無法取得串流資訊」，不說成已下架。
    """
    if _unsupported_url(exc) or _unsupported_url(exc.__cause__):
        return YTDLSource.ONLY_YOUTUBE
    message = str(exc).lower()
    if 'confirm your age' in message:
        return "有年齡限制，YouTube 要登入才給看"
    if 'copyright' in message or 'blocked' in message:
        return "版權限制，已被權利方封鎖"
    if 'private' in message:
        return "私人影片，無法存取"
    if 'requested format' in message:
        return "無法取得串流資訊"
    if 'unavailable' in message or 'not available' in message:
        return "影片已不存在或被移除"
    return "無法取得串流資訊"


@dataclass(frozen=True)
class SearchResult:
    """搜尋清單上的一筆：只有清單要列的欄位，選了才用 `url` 抓那首。"""
    video_id: str
    title: str
    channel: str
    duration: int  # 秒；0＝不知道
    url: str


def _search_results(info: Mapping[str, Any] | None) -> list[SearchResult]:
    """扁平搜尋的結果換成清單；直播中、預告、不是影片的（頻道、歌單）不列。"""
    results = []
    for entry in (info or {}).get('entries') or []:
        if not entry or not entry.get('id'):
            continue
        if entry.get('ie_key') not in (None, 'Youtube'):
            continue
        if entry.get('live_status') in ('is_live', 'is_upcoming'):
            continue
        video_id = entry['id']
        results.append(SearchResult(
            video_id=video_id,
            title=(entry.get('title') or video_id).strip(),
            channel=(entry.get('channel') or entry.get('uploader') or '').strip(),
            duration=int(entry.get('duration') or 0),
            url=f"https://www.youtube.com/watch?v={video_id}",
        ))
    return results


logger = logging.getLogger(__name__)

# 看時間、睡覺經過這兩個名字，測試換成假時鐘
_clock = time.time
_sleep = asyncio.sleep

# 等串流網址能讀最多等這麼久：片頭廣告通常幾秒，時刻離譜時不把播放卡住，等完照樣交給 ffmpeg（讀不到就跳過那首）
MAX_STREAM_WAIT_SECONDS = 60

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
    #: 打歌名時列幾筆給人挑
    SEARCH_LIMIT = 5

    # 每組共用：優先 opus（251），避免即時轉碼 AAC 的 CPU 開銷；只載入 YouTube 的解析器；不指定用戶端（見模組說明）
    _COMMON_OPTIONS = {
        'format': '251/bestaudio/best',
        'noplaylist': True,
        'quiet': True,
        'no_warnings': True,
        'allowed_extractors': ALLOWED_EXTRACTORS,
    }

    # 展開歌單用
    YTDL_OPTIONS = {
        **_COMMON_OPTIONS,
        'noplaylist': False,
        'ignoreerrors': True,
        'sleep_interval': 2,
        'max_sleep_interval': 5,
    }

    # 單首歌播放時用
    SINGLE_OPTIONS = dict(_COMMON_OPTIONS)

    # 下載到本地快取用（統一轉為 opus，限速避免搶頻寬）
    DOWNLOAD_OPTIONS = {
        **_COMMON_OPTIONS,
        'outtmpl': os.path.join(CACHE_DIR, '%(id)s.%(ext)s'),
        'ratelimit': 3145728,  # 限速 3MB/s，保留頻寬給串流播放
        'postprocessors': [{
            'key': 'FFmpegExtractAudio',
            'preferredcodec': 'opus',
            'preferredquality': '0',  # 0 = 來源是 opus 時 codec copy，非 opus 時用最高品質轉檔
        }],
    }

    # 搜尋清單用：扁平模式只拿每筆的標題、頻道、長度，不抓格式（見模組說明）
    SEARCH_OPTIONS = {**_COMMON_OPTIONS, 'extract_flat': 'in_playlist'}

    @staticmethod
    def is_url(query: str) -> bool:
        """點歌輸入的是網址（照網址抓）還是歌名（先搜尋給人挑）。"""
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
    async def extract_stream(url: str) -> dict:
        """取得單首歌的串流資訊，等到網址讀得到（`available_at`）才回"""
        info = await YTDLSource.extract_single(url)
        wait = (info.get('available_at') or 0) - _clock()
        if wait > MAX_STREAM_WAIT_SECONDS:
            logger.warning(f"[YTDLSource] 串流網址要等 {wait:.0f} 秒才能讀，只等 {MAX_STREAM_WAIT_SECONDS} 秒: {url}")
            wait = MAX_STREAM_WAIT_SECONDS
        if wait > 0:
            await _sleep(wait)
        return info

    @staticmethod
    async def search_videos(query: str) -> list[SearchResult]:
        """打歌名時搜 YouTube 前 `SEARCH_LIMIT` 筆；搜不到回空清單，搜尋本身出錯丟 YTDLError。"""
        loop = asyncio.get_running_loop()

        def _search():
            with yt_dlp.YoutubeDL(YTDLSource.SEARCH_OPTIONS) as ydl:
                return ydl.extract_info(f"ytsearch{YTDLSource.SEARCH_LIMIT}:{query}", download=False)

        try:
            info = await loop.run_in_executor(None, _search)
        except Exception as e:
            raise YTDLError(f"搜尋失敗: {e}") from e
        return _search_results(info)

    @staticmethod
    async def create_song(url: str) -> Song:
        """照網址抓一首（不展開歌單）；不是 YouTube 的網址丟 YTDLError(ONLY_YOUTUBE)。"""
        info = await YTDLSource.extract_single(url)
        return Song.from_info(info)
