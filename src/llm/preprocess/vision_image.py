"""給 vision 模型的圖：抓網路上的圖、動圖拆關鍵幀、縮圖，以及格式降級備援。

架構定位：LLM 技術層（`llm.preprocess`）。依賴 Pillow、aiohttp、`utils.media_probe`（ffmpeg）；不 import discord，
Discord 的訊息、附件、預覽物件由呼叫端交進來、這裡只讀屬性。抓網址走 `utils.safe_fetch`；X 貼文的網址照
`utils.link_fix.TWEET_LINK_RE` 認。上層：插話（附件、連結預覽）、
/askai 與乾爹串（附圖、前文的圖；收圖的額度三邊共用）、看圖補字典、別的伺服器的表情、X 貼文、Telegram 過濾、
讀文章裡的圖（`llm.retrievers.images`：下載、縮圖），切圖（`image_slices`：鋪白底、下載檔案的格式）、
聊天行的 `(圖)` 標記與連結預覽（`chat_line`）。`chat_line`（連結預覽上的圖、自動轉貼的原貼者）在用到的函式裡才 import：
`chat_line` 在模組層 import 這個模組，反過來在模組層 import 會看誰先載入而壞掉。

介面：
- `remote_image(media)`：Discord 的附件或預覽上的圖 → `RemoteImage`（代理網址、原檔網址、寬高、會不會動；推特 GIF 的
  轉檔網址另記那支 mp4）。
- `tweet_gif_video(url)`：推特 GIF 的轉檔網址 → 它 `url=` 指的那支 mp4（不是就回 None）；`is_tweet_gif_mp4(url)`：抓那支
  mp4 時每一跳照它檢查。
- 讀 Discord 的嵌入（連結預覽也照這幾個判斷）：`embed_media(embed)` 嵌入上的那張圖（交給 `remote_image`）、
  `is_tweet_embed(embed)` X 貼文的嵌入、`has_spoiler_marks(msg)` 整則文字有暴雷記號、`is_linked_picture(msg, embed)`
  這個嵌入是不是貼成網址的圖（Discord 把貼上的網址直接顯示成那張圖）。
- `fetch_for_vision(session, image, max_frames=)`：先抓代理的縮小版、不行才抓原檔 → `VisionFetch`（給模型的圖、是不是太大）；
  推特 GIF 的轉檔網址只抓那支 mp4、拆成動圖的關鍵幀。
- `proxy_variant(image)`：向 Discord 媒體代理要的縮小版網址。
- `vision_frames(data, max_frames)`：下載到的圖 → 動圖的關鍵幀（PNG）或一張靜態圖（JPEG）。
- `download_images(session, urls, limit=)`：幾個網址各抓一張，縮到長邊 `STATIC_MAX_SIDE`、轉 JPEG（動圖取第一幀）；只用
  `DOWNLOAD_FORMATS` 這幾種格式的解析器開，打不開的（例：回 200 的錯誤頁）跳過。
- `extract_key_frames`／`select_key_frames`／`video_key_frames`：動圖、影片挑關鍵幀；`fit_for_vision`：縮圖轉 JPEG。
- `flatten(im)`：Pillow 圖轉 RGB，有透明度的先鋪白底。
- `is_vision_image`、`VISION_IMAGE_EXTS`、`DEFAULT_MAX_FRAMES`、`MAX_FETCH_BYTES`：全專案唯一一份的格式、幀數、大小上限。
- `is_photo_repost(msg)`：bot 回覆 X 貼文連結時附的圖只算連結預覽，由 `photo_repost_previews` 取用。
- 一輪收哪些圖（插話、/askai、乾爹串共用）：`posted_pictures(msg)`：一則訊息貼了幾張模型看得懂的圖（附件裡的
  `vision_attachments`＋貼成網址的圖；`is_spoiler(att)`：標成暴雷的附件）。各入口寫一張收圖表交給
  `gather_pictures(Gathered(PictureBudget(張數, 動圖, 總幀數, misses=)), 表)`，表從上往下就是收的順序：一項是一個出處
  `PictureSource`（一則訊息帶來的一種圖：`ATTACHED`、`PREVIEW`、`EMBEDDED`；訊息貼的圖用
  `attached_source(msg, role, spoilers=, clue=)` 包）或一組 `PictureGroup(role, 訊息清單或輪到才叫的函式,
  kind=, spoilers=, previews=, skip_tweets=)`；收完看 `Gathered.pictures`（`Picture` 清單，`picture_frames` 攤成送給
  模型的圖）與 `.sources`（處理過的出處：抓不到幾張、是不是太大）。
- 挑哪幾則：`own_run(訊息, 人, since=)`（緊接在前面連著貼的）、`posts_by(訊息, 人們, since=)`（這幾個人貼的），
  都吃新到舊的清單、只看清單裡有的、照原貼者認人（bot 的自動轉貼算原貼者的）。
- 跟模型講圖的事：`picture_list(pictures, origin)`（「這次附了 N 張圖」與每張的「第 a～b 張」）、`moving_note`／
  `preview_note`（動圖、連結預覽那張多講的字）、`partly_attached`（那則貼了幾張、這次附了幾張）、
  `unseen_pictures(labelled, pictures)`（哪幾則有圖卻沒附；同一張收到了的不算）、`missed_note(n)`（沒抓到）。

規則：
- 抓網路上的圖一律只在記憶體裡：下載、轉檔、交給模型，用完即丟，不寫硬碟。推特 GIF 的 mp4 例外：ffmpeg 要讀檔，
  寫進暫存資料夾、拆完就刪。
- 解碼、拆幀是 CPU 工作：`fetch_for_vision`、`download_images` 自己丟到執行緒；直接叫 `vision_frames`、`extract_key_frames` 的 async 呼叫端要自己丟。
- 一張抓不到只是少一張，不往外丟例外；`fetch_for_vision` 記一行 INFO 說兩邊各是什麼原因。
- 收圖的額度：張數、其中動圖幾張、總幀數；收得下才抓，抓不到記在那個出處（不算額度；呼叫端可以給抓不到幾張就停手，
  停手之後收得下的也記成沒抓到）。
- 收圖表（哪幾組、什麼順序、什麼時候收別人的）、role 名稱、額度數字、清單上每張怎麼寫是呼叫端的事；這裡只做包成出處、
  照表收、同一則同一種圖只收一次（跨兩次呼叫也算）、同一張貼成網址的圖一輪只抓一次、收滿就停（後面那幾組的函式不叫、
  async generator 不再往下要）。
- 空的出處（沒有要抓的、也沒有在手上的）不處理：不記成收過、不進 `.sources`。自己留著參照的出處，同一則同一種圖前面
  收過的話也不進 `.sources`、`missed` 停在 0。
- `attached_images` 只給這個模組自己包出處、算那則附了幾張用；各入口叫它共用元件守衛會擋：數幾張用
  `posted_pictures`，收圖用 `attached_source` 或 `PictureGroup`。
- 抓圖一律經 `utils.safe_fetch.fetch`（呼叫端給 `public_only_session()` 開的連線）：網址是群友、外人寫的，aiohttp
  預設會自己跟著轉址，轉到哪都不再檢查，一轉址就能把 bot 帶到任何地方（包括內部網路）。

例外與決策：
- 自己拆幀：實測當時的模型直接吃 gif 只讀得到第一幀（[全白, 紅圓, 藍方, 綠三角] 的動圖它答「空白」，追問幀數
  還會編）。拆成幾張 PNG 一起送：PNG 沒有 vision 後端不吃，拆幾張、拆哪幾張由我們決定。
- 挑「變化大」的幀、不等距抽樣：反應 gif 常常幾十幀都在原地抖，等距抽樣會拿到一疊幾乎一樣的圖、白吃 context。
- 挑幀用 Pillow 不用 OpenCV：灰階縮圖算差值用不到 OpenCV；缺 Pillow 時退回原圖照送。影片由 ffmpeg 先解畫格，
  再交給同一套挑幀規則——挑幀規則全專案只有一份。
- 縮圖：動圖 4 幀一起送、每幀長邊 512；靜態圖只送一張、長邊 1280，截圖上的字要看得清楚。輸出只有 JPEG、PNG：
  `llm_service` 一律標成 JPEG 送出，代理給的 webp 不是每個後端都吃。
- 先抓 Discord 媒體代理的縮小版：原檔有多大就得抓多大，一支 13 MB 的 GIF 原檔超過上限、代理縮成 512 只要 2.7 MB；
  別的網站的圖也都經過同一個代理。代理的參數是 Discord 用戶端自己在用、沒有正式文件，失效時靠退回原檔。
  原檔要用附件或預覽裡簽過名的網址：訊息裡貼的光網址，Discord 的 CDN 回 404；貼成網址的圖也是從嵌入抓。
- 收哪幾則的判斷寫在各組的訊息清單或函式裡，執行器不認入口：三邊的規則刻意不同（/askai 問到圖時別人的圖照樣補剩下的
  名額，插話不補）。
- 收過照（訊息, 種類）認：同一則的貼圖與預覽是兩種圖，各收一次（預覽就是那張圖本身的算貼的圖，不在預覽裡）。
  空的不記：同一則先被不收暴雷的那組濾成空的，後面收暴雷的那組還要收得到。
- 收滿只看張數與幀數，不看抓不到幾次：抓不到的次數用完時，收得下的圖不再抓、記成那個出處沒抓到，後面輪到才叫的組
  照叫，在手上的圖照收。呼叫端照樣跟模型講那幾則有圖沒看到（插話的回覆鏈、被 @ 的人往前讀到的；讀 Discord 有則數
  上限，不像抓圖會卡在圖床）：不講的話模型不知道有那張圖，會把手上別的圖當成他問的那張。
- 預覽那組不給預設的預覽個數、跳不跳過 X：每個入口要的不同，忘了給在建表時就出錯。
- 貼成網址的圖照 Discord 的嵌入種類認（image、gifv），不照網址：GIF 面板的網址沒有副檔名；`<網址>`、壓掉的預覽沒有
  嵌入，畫面上也不是圖，照種類認都對。不比對訊息文字：群友組不了嵌入，而 Discord 會改寫網址（百分比編碼）。bot 的
  不算：多半是它自己組的嵌入。格式只看 Discord 標的 `content_type`：直連圖檔都有標，GIF 面板的沒標要照收。推特 GIF 的
  轉檔網址例外（見下一條）。
- 推特 GIF 的轉檔網址（Discord 標成 avif、會動）：模型看不懂 avif，Discord 代理回 401、轉檔服務回 403，改抓 `url=` 指的
  那支 mp4 用 ffmpeg 拆幀，當貼的動圖收（佔動圖名額、標 `(圖)`）；預覽上的也照這樣抓、照舊算預覽。只收 video.twimg.com
  的 tweet_video mp4、每一跳都照它檢查：轉檔網址是群友寫的，`url=` 隨便填就能叫 bot 去抓任意網址。抓到的檔照 mp4 讀，
  不讓 ffmpeg 照內容猜格式。認的是嵌入上那張圖的網址，不比對訊息文字（理由同上一條）。轉檔服務的主機是固定名單：
  fxtwitter 的 GIF 網址本來就是 webp，照一般的圖抓。
- 貼成網址的圖跟附件同一種（ATTACHED）、同一個出處：多一種的話每個講圖的地方都要多認一種；預覽那邊照
  `is_linked_picture` 讓出來，同一張才不會收兩次。
- 檔名 `SPOILER_` 開頭的附件網址被貼成文字時，Discord 會不會遮起來沒核對：`spoilers=False` 保守不收。
- 同一張貼成網址的圖照網址認（拿掉 Discord 的簽章參數）：群友收藏的 GIF 一張會貼好幾次，每則都抓的話，拆成一幀的圖
  會佔滿額度、多幀的後幾則被動圖名額擋下、說成沒看到。抓不到的不再抓第二次：同一個網址第二次多半也抓不到。附件不認
  同一張：每次上傳都是另一個檔。
- GIF 面板的圖（gifv）算成貼的圖時當動圖要：縮圖會動卻沒標，當靜態圖要的話代理只回第一幀。動圖名額用完時第二張
  整張不收，跟附件的動圖同一條規則。縮圖標成 jpeg、png 的（imgur 的 .gif）照旗標：那是一張靜態圖，當動圖要也只拿得到
  一幀，動圖名額用完時反而整張不收。預覽不補：預覽那邊照旗標，不改它的現狀。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import inspect
import logging
import re
import shutil
import tempfile
from dataclasses import dataclass, field, replace
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit

from utils.link_fix import TWEET_LINK_RE, is_photo_repost_text
from utils.media_probe import probe_duration, run_media_tool
from utils.safe_fetch import fetch, public_only_session, public_url

logger = logging.getLogger(__name__)

# 送得進 vision 的副檔名——**全專案唯一一份**。ambient 插話、/askai、chat_history 的
# `(圖)` 標記都讀這裡：三邊各留一份的話，哪天加格式就會有人漏改，變成「標了看得到、
# 實際沒送進去」那種對不起來的狀態。
VISION_IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif")

# 單一動圖最多拆幾幀。也是唯一一份：兩邊各設一個常數遲早會漂移。
DEFAULT_MAX_FRAMES = 4

# 讀圖下載的檔案（網址出自群友貼文）只用這幾種格式的解析器開（Pillow 的格式名稱）：圖床實際只出這幾種，
# 其他格式（TIFF、JPEG 2000、ICO、ICNS、PSD…）的解析器不對任何人都能指定的檔案開放；ICO、ICNS 這類容器裡面
# 還包著一張不照宣告尺寸的圖，只看檔頭的像素數擋不住
DOWNLOAD_FORMATS = ("JPEG", "PNG", "GIF", "WEBP")

# 抓網路上的圖給模型：代理的縮小版、原檔都用這一個上限
MAX_FETCH_BYTES = 10 * 1024 * 1024
# 送給模型的圖的長邊：動圖一次送好幾幀，每幀要小；靜態圖只送一張，字要看得清楚
ANIMATED_MAX_SIDE = 512
STATIC_MAX_SIDE = 1280

_JPEG_MAGIC = b"\xff\xd8\xff"
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


def is_vision_image(filename: str) -> bool:
    """這個檔名送不送得進 vision。"""
    return (filename or "").lower().endswith(VISION_IMAGE_EXTS)

# 比較用的縮圖尺寸：算平均差值不需要原解析度，縮小快很多且結果幾乎一樣
_COMPARE_SIZE = (128, 128)
# 平均像素差門檻（0~255）。8~12 敏感、15~20 中等、25+ 只抓大幅變動。
_DIFF_THRESHOLD = 12.0
# 至少隔幾幀才考慮下一張，避免過渡期連續存進一堆相似幀
_MIN_FRAME_GAP = 2


def is_universal_image(data: bytes) -> bool:
    """是不是所有 vision 後端都吃的格式（jpeg / png）。用 magic bytes 判，不看副檔名。"""
    return bool(data) and (data.startswith(_JPEG_MAGIC) or data.startswith(_PNG_MAGIC))


def flatten(im):
    """轉 RGB；有透明度的先鋪白底。直接 convert 會把透明的地方變成黑色，透明背景上的深色線稿就整張黑掉。"""
    if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
        from PIL import Image

        rgba = im.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return im.convert("RGB")


def _to_png(im) -> bytes:
    buf = BytesIO()
    flatten(im).save(buf, format="PNG")
    return buf.getvalue()


def _mean_abs_diff(a, b) -> float:
    """兩張灰階縮圖的平均像素差（0~255）。用直方圖算，不必動用 numpy。"""
    from PIL import ImageChops

    hist = ImageChops.difference(a, b).histogram()
    total = sum(hist)
    if not total:
        return 0.0
    return sum(value * count for value, count in enumerate(hist)) / total


def select_key_frames(frames: Iterable, max_frames: int = DEFAULT_MAX_FRAMES) -> tuple[list, list[int]]:
    """一串依時間排好的幀（PIL Image）→ 變化夠大的關鍵幀（RGB）與它們的位置。挑幀規則全專案只有這一份。

    一定會收第一幀；末幀在還有名額時補進來，讓「最後長什麼樣」不會漏掉——很多梗圖的笑點就在最後一幀。
    `frames` 可以是邊解邊給的 iterator：名額滿了就不再往下讀。
    """
    kept: list = []
    kept_indices: list[int] = []
    if max_frames < 1:
        return kept, kept_indices
    prev_small = None
    last = None
    for idx, frame in enumerate(frames):
        # convert 一次拿到合成後的完整幀（partial frame 的 gif 直接取會破圖）
        full = flatten(frame)
        small = full.convert("L").resize(_COMPARE_SIZE)
        last = (idx, full, small)
        if prev_small is not None and (
            idx - kept_indices[-1] < _MIN_FRAME_GAP
            or _mean_abs_diff(small, prev_small) <= _DIFF_THRESHOLD
        ):
            continue
        kept.append(full)
        kept_indices.append(idx)
        prev_small = small
        # 收完就檢查：名額只有 1 張時只收第一幀
        if len(kept) >= max_frames:
            break

    # 末幀補課：還有名額、它本來沒被選中、而且跟最後收的那張不一樣 → 補上（梗圖的結果常在最後）。
    # 一樣的不補：影片只有一個關鍵畫格時，解出來的每格都是同一張，補了只是讓模型看兩次
    if (last is not None and len(kept) < max_frames and kept_indices[-1] != last[0]
            and _mean_abs_diff(last[2], prev_small) > _DIFF_THRESHOLD):
        kept.append(last[1])
        kept_indices.append(last[0])
    return kept, kept_indices


def extract_key_frames(data: bytes, max_frames: int = 4, *, max_side: int | None = None) -> list[bytes]:
    """動圖 → 變化夠大的關鍵幀（PNG，給了 `max_side` 就縮到長邊不超過它）；靜圖、非動圖、或拆不動時回 `[原圖]`。
    挑法見 `select_key_frames`。"""
    if not data or max_frames <= 1:
        return [data]
    try:
        from PIL import Image, ImageSequence

        with Image.open(BytesIO(data)) as im:
            n_frames = getattr(im, "n_frames", 1)
            if n_frames <= 1:
                return [data]
            kept, kept_indices = select_key_frames(ImageSequence.Iterator(im), max_frames)
            if max_side:
                for frame in kept:
                    frame.thumbnail((max_side, max_side))
            out = [_to_png(f) for f in kept]
    except Exception as exc:
        logger.debug("動圖拆幀失敗，原圖照送：%s", exc)
        return [data]

    logger.info("動圖拆幀：%d 幀 → 取 %s", n_frames, kept_indices)
    return out


def fit_for_vision(data: bytes, *, max_side: int = STATIC_MAX_SIDE, quality: int = 85,
                   formats: tuple[str, ...] | None = None) -> bytes | None:
    """縮到長邊不超過 `max_side`、轉成 JPEG（動圖取第一幀）。打不開回 None，由呼叫端決定要不要跳過這張。
    `formats`：只用這幾種格式的解析器開（下載來的檔案給 `DOWNLOAD_FORMATS`）；None 是 Pillow 認得的都開。

    JPEG 是所有 vision 後端都吃的格式（`llm_service` 也一律標成 `image/jpeg` 送出），體積比 PNG 小 5～10 倍。
    """
    if not data:
        return None
    try:
        from PIL import Image

        with Image.open(BytesIO(data), formats=formats) as im:
            im.seek(0)
            rgb = flatten(im)
        rgb.thumbnail((max_side, max_side))
        buf = BytesIO()
        rgb.save(buf, format="JPEG", quality=quality)
        return buf.getvalue()
    except Exception as exc:
        logger.debug("vision 縮圖失敗：%s", exc)
        return None


async def video_key_frames(path: str | Path, max_frames: int = DEFAULT_MAX_FRAMES, *, max_side: int = 1280,
                           sample_frames: int = 12, timeout: float = 60, keyframes_only: bool = True,
                           input_format: str | None = None) -> list[bytes]:
    """影片 → 關鍵幀（PNG，長邊不超過 `max_side`）；解不開、逾時回空清單。

    ffmpeg 只解關鍵畫格（`-skip_frame nokey`）、在整支影片平均取 `sample_frames` 格再交給 `select_key_frames`：
    完整解碼 4K 影片要 40 秒，只解關鍵畫格 2 秒。ffmpeg 直接輸出動態 PNG 到管線會產生壞檔（被當成單張），
    所以先輸出成一張張 PNG 再讀回來。CPU 工作（讀檔、挑幀）與暫存資料夾的刪除丟到執行緒，不卡 event loop；建資料夾
    直接做：丟到執行緒的話，剛好在建的時候被取消（插話被新訊息打斷），建好的資料夾沒人收。
    `keyframes_only=False` 每一格都解：推特 GIF 轉成的短片只有頭尾一兩個關鍵畫格，只解關鍵畫格只拿得到一張、
    看不到動作；這種片又小又短，全部解也快。`input_format` 指定照哪種格式讀（ffprobe 與 ffmpeg 都是）：內容是別人給的
    檔不要讓它照內容猜，猜成播放清單、concat 這類格式就會去讀別的檔。

    fps 濾鏡要 `eof_action=pass`：預設會在結尾丟掉最後一個輸入幀，只有一個關鍵畫格的短片（Telegram 的 GIF 轉
    mp4 多半如此，約一成影片）會一張都抽不出來，多個關鍵畫格的也可能漏掉最後一段。縮圖寬高各自不超過 `max_side`、
    照原比例縮（`force_original_aspect_ratio=decrease`）：只限寬的話直的片長邊會超過。
    """
    if max_frames < 1:
        return []
    duration = await probe_duration(str(path), input_format=input_format)
    if duration <= 0:
        return []
    tmp = Path(tempfile.mkdtemp(prefix="vision_video_"))
    try:
        cmd = [
            "ffmpeg", "-v", "error", "-nostdin", *(("-skip_frame", "nokey") if keyframes_only else ()),
            *(("-f", input_format) if input_format else ()), "-i", str(path),
            "-vf", f"fps={sample_frames}/{duration:.3f}:eof_action=pass,"
                   f"scale='min({max_side},iw)':'min({max_side},ih)':force_original_aspect_ratio=decrease",
            "-frames:v", str(sample_frames), str(tmp / "frame_%03d.png"),
        ]
        result = await run_media_tool(cmd, timeout=timeout)
        if result.timed_out:
            return []
        if result.returncode != 0:
            logger.warning("影片抽幀失敗（rc=%s）：%s %s", result.returncode, path, result.stderr.decode(errors="replace")[-300:])
            return []
        return await asyncio.to_thread(_pick_from_dir, tmp, max_frames)
    finally:
        await asyncio.to_thread(shutil.rmtree, tmp, True)


def _pick_from_dir(folder: Path, max_frames: int) -> list[bytes]:
    from PIL import Image

    def frames():
        for file in sorted(folder.glob("frame_*.png")):
            with Image.open(file) as im:
                yield im.convert("RGB")

    kept, kept_indices = select_key_frames(frames(), max_frames)
    logger.info("影片抽幀：取 %s", kept_indices)
    return [_to_png(f) for f in kept]


def to_png_first_frame(data: bytes) -> bytes:
    """把圖轉成 PNG（動畫取第一幀）；轉不動就原樣返回。

    給「後端連原格式都吃不下」的降級備援用——拆幀已經處理掉 gif，這裡剩下的是
    animated webp 之類的少數情況。
    """
    if not data:
        return data
    try:
        from PIL import Image

        with Image.open(BytesIO(data)) as im:
            im.seek(0)
            converted = _to_png(im)
    except Exception as exc:
        logger.debug("vision 圖片轉 PNG 失敗，原樣送出：%s", exc)
        return data
    logger.info("vision 圖片已退成 PNG 第一幀（%d → %d bytes）", len(data), len(converted))
    return converted


async def download_images(session, urls, *, limit: int, max_bytes: int = 5 * 1024 * 1024,
                          timeout: float = 8) -> list[str]:
    """下載網址上的圖 → base64 的 JPEG（給 vision 模型），最多 `limit` 張；縮圖、轉檔照 `fit_for_vision`（動圖取第一幀），
    只用 `DOWNLOAD_FORMATS` 的解析器開：網址是外人寫的，`llm_service` 也一律標成 JPEG 送出。

    任何一張失敗（逾時、非 200、太大、空檔、打不開）就跳過那張，不拋例外——圖只是補充，少一張不該擋住回覆。
    打不開的多半是回 200 的錯誤頁、佔位頁，照送的話模型收到的是一頁 HTML。
    X 貼文縮圖（`tweet_context`）、別的伺服器的表情／貼圖（`external_emoji`）與看圖補字典共用。
    """
    out: list[str] = []
    for url in urls:
        if len(out) >= limit:
            break
        data, why = await _fetch_bytes(session, url, max_bytes=max_bytes, timeout=timeout)
        if data is None:
            logger.debug("下載圖片失敗 %s：%s", url, why)
            continue
        image = await asyncio.to_thread(fit_for_vision, data, formats=DOWNLOAD_FORMATS)
        if image is None:
            logger.debug("下載的檔案不是打得開的圖 %s", url)
            continue
        out.append(base64.b64encode(image).decode("utf-8"))
    return out


@dataclass(frozen=True)
class RemoteImage:
    """網路上的一張圖：Discord 媒體代理的網址（能要縮小版）、原檔網址、原圖寬高（不知道是 None）、會不會動，
    認「同一張」的鍵（貼成網址的圖才有，見 `attached_images`），以及這張動圖其實是哪一支短片（推特 GIF 的轉檔網址
    才有，見 `tweet_gif_video`；有的話只抓這支片、不抓代理與原檔）。"""

    proxy_url: str | None
    url: str | None
    width: int | None = None
    height: int | None = None
    animated: bool = False
    same: str | None = None
    video: str | None = None


@dataclass(frozen=True)
class VisionFetch:
    """`fetch_for_vision` 的結果：給模型的圖（base64；抓不到是空清單），以及抓不到時是不是有一邊太大。"""

    frames: list[str]
    too_big: bool = False


#: 推特 GIF 的轉檔服務（把 video.twimg.com 上那支 mp4 轉成 avif）：Discord 顯示成一張會動的圖，模型卻看不懂 avif，
#: Discord 代理與轉檔服務也都不給抓。主機只收這幾個，查得到它們轉的是推特 GIF 才加
_TWEET_GIF_CONVERTERS = ("gifconvert.vxtwitter.com",)
#: 轉檔網址裡 `url=` 指的那支推特 GIF：只收這個主機、這個路徑形狀，轉檔網址不能拿來叫 bot 去抓任意網址
_TWEET_GIF_MP4 = re.compile(r"https://video\.twimg\.com/tweet_video/[A-Za-z0-9_-]+\.mp4")


def is_tweet_gif_mp4(url: str) -> bool:
    """這個網址是不是一支推特 GIF 的 mp4（`https://video.twimg.com/tweet_video/<檔名>.mp4`，沒有帳號密碼、埠、參數）。
    抓的時候每一跳都照它檢查。"""
    return isinstance(url, str) and _TWEET_GIF_MP4.fullmatch(url) is not None


def tweet_gif_video(url: str | None) -> str | None:
    """推特 GIF 的轉檔網址（主機在 `_TWEET_GIF_CONVERTERS`、https、沒有帳號密碼、預設埠、`url=` 只有一個而且是推特 GIF
    的 mp4）→ 那支 mp4 的網址；其他回 None。`url=` 經過百分比編碼的也認。

    轉檔網址本身不會被抓，只拿來認；真正擋住亂抓的是 mp4 的形狀：回的網址照 `is_tweet_gif_mp4` 整串比對過，抓的時候
    每一跳也照它檢查。
    """
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:          # 連接埠不是數字之類的壞網址
        return None
    if (parts.scheme.lower() != "https" or port not in (None, 443) or parts.username is not None
            or parts.password is not None or (parts.hostname or "") not in _TWEET_GIF_CONVERTERS):
        return None
    targets = [value for key, value in parse_qsl(parts.query, keep_blank_values=True) if key == "url"]
    return targets[0] if len(targets) == 1 and is_tweet_gif_mp4(targets[0]) else None


def remote_image(media) -> RemoteImage | None:
    """Discord 的附件或預覽上的圖（`Attachment`、`embed.thumbnail`／`embed.image`）→ `RemoteImage`；兩個網址都沒有回 None。

    只讀屬性、不認 discord 的型別（這層不 import discord）。旗標沒標「會動」的 GIF 也當動圖：
    舊的附件、別的網站的預覽不一定有旗標。推特 GIF 的轉檔網址記下那支 mp4、當動圖。
    """
    if media is None:
        return None
    proxy_url = getattr(media, "proxy_url", None) or None
    url = getattr(media, "url", None) or None
    if not (proxy_url or url):
        return None
    names = (getattr(media, "filename", None) or "", urlsplit(url or proxy_url).path)
    video = tweet_gif_video(url)
    animated = (video is not None
                or bool(getattr(getattr(media, "flags", None), "animated", False))
                or (getattr(media, "content_type", None) or "").lower() == "image/gif"
                or any(name.lower().endswith(".gif") for name in names))
    width = getattr(media, "width", None) or None
    height = getattr(media, "height", None) or None
    return RemoteImage(proxy_url, url, int(width) if width else None, int(height) if height else None, animated,
                       video=video)


def embed_media(embed):
    """嵌入上的那張圖（縮圖有網址就拿縮圖，沒有才拿大圖）；都沒有回 None。交給 `remote_image`。"""
    for part in (getattr(embed, "thumbnail", None), getattr(embed, "image", None)):
        if remote_image(part) is not None:
            return part
    return None


def is_tweet_embed(embed) -> bool:
    """X 貼文的嵌入（照嵌入的網址認）。"""
    return bool(TWEET_LINK_RE.match(getattr(embed, "url", None) or ""))


def has_spoiler_marks(msg) -> bool:
    """整則文字有暴雷記號 `||`：嵌入本身沒有暴雷欄位，只能從文字看；預覽、貼成網址的圖、等預覽都照它不給、不等。"""
    return "||" in (getattr(msg, "content", "") or "")


#: Discord 把貼上的網址直接顯示成那張圖本身的嵌入種類：直連圖檔是 image；GIF 面板（Klipy、Tenor）與 imgur 的 .gif 是 gifv
_PICTURE_EMBED_TYPES = ("image", "gifv")
#: GIF 面板的圖（gifv）縮圖標了這幾種格式（空字串＝沒標，Klipy）才可能會動：imgur 的縮圖標成 jpeg，是一張靜態圖
_MOVING_FORMATS = ("", "image/gif", "image/webp")


def _content_type(media) -> str:
    """Discord 給嵌入上那張圖標的格式（小寫、不帶參數）；沒標回空字串。"""
    return (getattr(media, "content_type", None) or "").split(";")[0].strip().lower()


def _readable_format(media) -> bool:
    """嵌入上那張圖的格式模型看不看得懂：Discord 有標 `content_type` 的照 `VISION_IMAGE_EXTS` 那幾種認，沒標的照收。"""
    content_type = _content_type(media)
    if not content_type:
        return True
    kind, _, subtype = content_type.partition("/")
    return kind == "image" and f".{subtype}" in VISION_IMAGE_EXTS


def is_linked_picture(msg, embed) -> bool:
    """這則的這個嵌入是不是貼成網址的圖：Discord 把貼上的網址直接顯示成那張圖（種類 image、gifv）、群友貼的、整則沒有
    暴雷記號、不是 X 貼文、嵌入上拿得到一張圖、格式模型看得懂（或是推特 GIF 的轉檔網址：抓那支 mp4 拆幀）。
    收圖照它算成貼的圖，連結預覽照它讓出來。"""
    if getattr(embed, "type", None) not in _PICTURE_EMBED_TYPES:
        return False
    if getattr(getattr(msg, "author", None), "bot", False) or has_spoiler_marks(msg) or is_tweet_embed(embed):
        return False
    media = embed_media(embed)
    return media is not None and (_readable_format(media) or tweet_gif_video(getattr(media, "url", None)) is not None)


def proxy_variant(image: RemoteImage) -> str | None:
    """向 Discord 媒體代理要的縮小版網址；沒有代理網址回 None。

    動圖要會動的 webp、長邊 `ANIMATED_MAX_SIDE`；靜態圖長邊 `STATIC_MAX_SIDE`、格式不換；比上限小的不放大。
    寬高照原圖比例自己算：兩個都給、比例不對，代理會把圖拉變形；不知道原圖寬高就不要尺寸。參數接在原本的
    簽章參數後面，簽章要原樣留著代理才認。
    """
    if not image.proxy_url:
        return None
    params: dict[str, str | int] = {}
    if image.animated:
        params.update(format="webp", animated="true")
    if image.width and image.height:
        side = ANIMATED_MAX_SIDE if image.animated else STATIC_MAX_SIDE
        scale = min(1.0, side / max(image.width, image.height))
        params.update(width=max(1, round(image.width * scale)), height=max(1, round(image.height * scale)))
    if not params:
        return image.proxy_url
    joiner = "" if image.proxy_url.endswith(("?", "&")) else ("&" if "?" in image.proxy_url else "?")
    return image.proxy_url + joiner + urlencode(params)


def vision_frames(data: bytes, max_frames: int = DEFAULT_MAX_FRAMES) -> list[bytes]:
    """下載到的圖 → 送給模型的圖：動圖拆最多 `max_frames` 張關鍵幀（PNG、長邊 `ANIMATED_MAX_SIDE`），靜態圖一張
    （JPEG、長邊 `STATIC_MAX_SIDE`）；打不開回空清單。CPU 工作，async 裡要丟到執行緒。"""
    if max_frames > 1:
        frames = extract_key_frames(data, max_frames, max_side=ANIMATED_MAX_SIDE)
        if frames != [data]:  # 回原檔＝靜態圖或拆不動，照靜態圖處理（動圖取第一幀）
            return frames
    single = fit_for_vision(data, max_side=STATIC_MAX_SIDE)
    return [single] if single else []


def _encoded_frames(data: bytes, max_frames: int) -> list[str]:
    return [base64.b64encode(f).decode("ascii") for f in vision_frames(data, max_frames)]


_TOO_BIG = "太大"


async def _fetch_bytes(session, url: str, *, max_bytes: int, timeout: float,
                       allowed: Callable[[str], bool] = public_url) -> tuple[bytes | None, str]:
    """抓一個網址 → (內容, "")；抓不到回 (None, 原因)。經 `safe_fetch.fetch`：每一跳都照 `allowed` 檢查、只連公開位址、
    邊讀邊算大小。"""
    try:
        got = await fetch(session, url, allowed=allowed, max_bytes=max_bytes, timeout=timeout)
    except Exception as exc:  # 邊界：一張圖抓不到只是少一張，不擋住回覆
        return None, type(exc).__name__
    return (got.data, "") if got.data is not None else (None, got.reason)


def _without_query(url: str | None) -> str:
    return urlsplit(url)._replace(query="").geturl() if url else "-"


async def fetch_for_vision(session, image: RemoteImage, *, max_frames: int = DEFAULT_MAX_FRAMES,
                           max_bytes: int = MAX_FETCH_BYTES, timeout: float = 20) -> VisionFetch:
    """網路上的一張圖 → 給模型的圖（見 `vision_frames`）。

    先抓代理的縮小版（`proxy_variant`），代理抓不到、太大或解不開才抓原檔，兩邊上限都是 `max_bytes`。
    兩邊都不行回空的 `frames`、記一行 INFO 寫兩邊各是什麼原因，`too_big` 說是不是有一邊太大。
    推特 GIF 的轉檔網址（`image.video`）只抓那支 mp4、拆成動圖的關鍵幀（見 `_clip_frames`），不抓代理與原檔：
    兩邊都不給抓，抓到了也是模型看不懂的 avif。
    拆幀、轉檔丟到執行緒，不卡 event loop（音樂、Discord 連線都在上面）。
    """
    if image.video is not None:
        return await _fetch_clip(session, image.video, max_frames=max_frames, max_bytes=max_bytes, timeout=timeout)
    tried: list[str] = []
    too_big = False
    for label, url in (("代理", proxy_variant(image)), ("原檔", image.url)):
        if not url:
            continue
        data, why = await _fetch_bytes(session, url, max_bytes=max_bytes, timeout=timeout)
        if data is None:
            too_big = too_big or why.startswith(_TOO_BIG)
            tried.append(f"{label} {why}")
            continue
        frames = await asyncio.to_thread(_encoded_frames, data, max_frames)
        if frames:
            return VisionFetch(frames)
        tried.append(f"{label} 解不開")
    logger.info("圖片沒抓到（%s）：%s", "；".join(tried) or "沒有網址", _without_query(image.url or image.proxy_url))
    return VisionFetch([], too_big=too_big)


async def _fetch_clip(session, url: str, *, max_frames: int, max_bytes: int, timeout: float) -> VisionFetch:
    """推特 GIF 的 mp4 → 動圖的關鍵幀；抓不到、太大、拆不出來回空的 `frames`、記一行 INFO。每一跳都只放推特 GIF 的 mp4。"""
    data, why = await _fetch_bytes(session, url, max_bytes=max_bytes, timeout=timeout, allowed=is_tweet_gif_mp4)
    if data is not None:
        frames = await _clip_frames(data, max_frames, timeout=timeout)
        if frames:
            return VisionFetch(frames)
        why = "拆不出幀"
    logger.info("圖片沒抓到（推特 GIF 影片 %s）：%s", why, url)
    return VisionFetch([], too_big=why.startswith(_TOO_BIG))


async def _clip_frames(data: bytes, max_frames: int, *, timeout: float) -> list[str]:
    """一支短片（記憶體裡的 mp4）→ 動圖的關鍵幀（base64 的 PNG、長邊 `ANIMATED_MAX_SIDE`）；拆不出來回空清單。

    ffmpeg 要讀檔：寫進暫存資料夾、拆完就刪；資料夾直接建（理由同 `video_key_frames`）。每一格都解
    （`keyframes_only=False`）：推特 GIF 的片關鍵畫格只有頭尾一兩個。照 mp4 讀（`input_format="mp4"`）：內容是對方給的。
    """
    try:
        folder = Path(tempfile.mkdtemp(prefix="vision_clip_"))
        clip = folder / "clip.mp4"
        # 寫檔的執行緒取消不了：被取消時也等它寫完才刪，不然刪到一半它又把檔寫進去
        writing = asyncio.ensure_future(asyncio.to_thread(clip.write_bytes, data))
        try:
            await asyncio.shield(writing)
            frames = await video_key_frames(clip, max_frames, max_side=ANIMATED_MAX_SIDE, timeout=timeout,
                                            keyframes_only=False, input_format="mp4")
        finally:
            await asyncio.wait([writing])
            await asyncio.to_thread(shutil.rmtree, folder, True)
    except Exception as exc:  # 邊界：一張圖拆不出來只是少一張
        logger.warning("推特 GIF 影片拆幀失敗：%s：%s", type(exc).__name__, exc)
        return []
    return [base64.b64encode(frame).decode("ascii") for frame in frames]


# ── 一輪收哪些圖：插話、/askai、乾爹串共用 ──────────────────────────────────

# 一張圖是那則訊息的哪一種：貼的圖（附件與貼成網址的圖）、連結預覽上的圖、X 貼文與別的伺服器的表情貼圖（已經在手上的）。
# 「聊天紀錄裡哪幾則有 (圖) 卻沒附」只認貼的圖：(圖) 標記數的就是它們
ATTACHED = "attached"
PREVIEW = "preview"
EMBEDDED = "embedded"


def _image_attachments(msg) -> list:
    return [att for att in getattr(msg, "attachments", None) or [] if is_vision_image(getattr(att, "filename", "") or "")]


def is_photo_repost(msg) -> bool:
    """bot 回覆原訊息的 X 圖片轉貼。只看回覆編號，原訊息已刪也能認出轉貼。"""
    return (bool(getattr(getattr(msg, "author", None), "bot", False))
            and getattr(getattr(msg, "reference", None), "message_id", None) is not None
            and is_photo_repost_text(getattr(msg, "content", "") or "")
            and bool(_image_attachments(msg)))


def vision_attachments(msg) -> list:
    """附件裡模型看得懂的圖。X 轉貼跟著連結收，另收附件會重複佔名額，也會繞過貼文的暴雷判斷。"""
    return [] if is_photo_repost(msg) else _image_attachments(msg)


def _linked_pictures(msg) -> list:
    """這則貼成網址的圖（嵌入，照 Discord 給的順序）。"""
    return [embed for embed in getattr(msg, "embeds", None) or [] if is_linked_picture(msg, embed)]


def posted_pictures(msg) -> list:
    """這則訊息貼的圖：附件裡的圖（附件物件）＋貼成網址的圖（嵌入），還沒抓，只拿來數與判斷有沒有。
    `(圖)` 標記、收圖、「哪幾則有圖沒附」都照它數。"""
    return [*vision_attachments(msg), *_linked_pictures(msg)]


def is_spoiler(att) -> bool:
    """群友標成暴雷的附件（Discord 照檔名開頭或附件的旗標認）。"""
    return ((getattr(att, "filename", "") or "").startswith("SPOILER_")
            or bool(getattr(getattr(att, "flags", None), "spoiler", False)))


#: Discord 附件網址的簽章參數：同一個檔每次讀到的簽章不同，認「同一張」時拿掉
_SIGNATURE_PARAMS = ("ex", "is", "hm")


def _same_picture(url: str | None) -> str | None:
    """貼成網址的圖認「同一張」的鍵：貼的網址拿掉 Discord 的簽章參數（主機小寫、路徑、其他參數照原樣）；沒有網址回 None。"""
    if not url:
        return None
    parts = urlsplit(url)
    query = urlencode([(key, value) for key, value in parse_qsl(parts.query, keep_blank_values=True)
                       if key not in _SIGNATURE_PARAMS])
    return parts.netloc.lower() + parts.path + (f"?{query}" if query else "")


def _spoiler_name(embed) -> bool:
    """貼成網址的圖，網址的檔名是 `SPOILER_` 開頭（別人標成暴雷的附件，網址被當文字貼上）。"""
    return urlsplit(getattr(embed, "url", None) or "").path.rsplit("/", 1)[-1].startswith("SPOILER_")


def _linked_image(embed, image: RemoteImage) -> RemoteImage:
    """貼成網址的圖：嵌入上那張圖（`image`）帶上認同一張的鍵；GIF 面板的（gifv）縮圖可能會動的當動圖。"""
    moving = getattr(embed, "type", None) == "gifv" and _content_type(embed_media(embed)) in _MOVING_FORMATS
    return replace(image, same=_same_picture(getattr(embed, "url", None)), animated=image.animated or moving)


def _remote_attachments(attachments, *, spoilers: bool) -> list[RemoteImage]:
    return [image for att in attachments
            if (spoilers or not is_spoiler(att)) and (image := remote_image(att)) is not None]


def photo_repost_previews(msg, *, limit: int) -> list[RemoteImage]:
    """X 圖片轉貼替代了原訊息的預覽。文字暴雷由聊天行擋，附件自己標的暴雷也要略過。"""
    return _remote_attachments(_image_attachments(msg), spoilers=False)[:limit]


def attached_images(msg, *, spoilers: bool = True) -> list[RemoteImage]:
    """這則訊息貼的圖換成 `RemoteImage`，還沒抓：附件在前（兩個網址都沒有的跳過），貼成網址的圖在後（從嵌入抓、帶
    認同一張的鍵、GIF 面板縮圖可能會動的當動圖）。`spoilers=False` 時標成暴雷的附件、檔名 `SPOILER_` 開頭的網址圖不給。"""
    images = _remote_attachments(vision_attachments(msg), spoilers=spoilers)
    images += [_linked_image(embed, image) for embed in _linked_pictures(msg)
               if (spoilers or not _spoiler_name(embed)) and (image := remote_image(embed_media(embed))) is not None]
    return images


@dataclass
class Picture:
    """給模型看的一張圖（動圖是同一張的幾幀），連同它是哪一則訊息帶來的；不是哪一則訊息的（/askai 的附圖選項、
    問題裡的圖）`source` 是 None。"""
    frames: list[str]
    source: Any
    role: str
    kind: str
    clue: str = ""      # 圖片清單上多講的一句（認得出這張的線索）
    same: str | None = None     # 認同一張的鍵（貼成網址的圖才有）


@dataclass
class PictureSource:
    """一則訊息帶來的一種圖：還沒抓的（附件、預覽）放 `remote`，已經在手上的（X 貼文、表情貼圖）放 `ready`。

    `missed`、`too_big` 由 `gather_pictures` 填：這個出處有幾張該抓卻沒抓到（抓了沒抓到，或抓不到的次數用完、收得下
    卻不再抓）、其中有沒有一張是太大（呼叫端照它在那則後面標「這張圖沒抓到」，或回發問的人「太大」）。
    """
    message: Any
    role: str
    kind: str
    remote: list[RemoteImage] = field(default_factory=list)
    ready: list[str] = field(default_factory=list)
    clue: str = ""
    missed: int = 0
    too_big: bool = False


class PictureBudget:
    """這一輪還收得下多少圖：張數、其中動圖幾張、總幀數各有上限。動圖拆成幾幀仍算一張。

    `misses` 是抓不到幾張就不再抓（None＝不限）：一張抓不到最久要等兩個網址各自逾時，外站的網址圖、/askai 聊天紀錄的
    候選又多，沒有它的話圖床卡住時整輪會被拖好幾分鐘（插話、/askai、乾爹串都給）。
    """

    def __init__(self, pictures: int, animated: int, frames: int, misses: Optional[int] = None) -> None:
        self.pictures = pictures
        self.animated = animated
        self.frames = frames
        self.misses = misses

    @property
    def full(self) -> bool:
        return self.pictures <= 0 or self.frames <= 0

    @property
    def gave_up(self) -> bool:
        """抓不到的已經夠多了：之後收得下的也不再抓。"""
        return self.misses is not None and self.misses <= 0

    def frames_for(self, image: RemoteImage) -> int:
        """這張可以拆幾幀；0＝收不下（滿了，或它是動圖而動圖的名額用完了）。

        動圖還有名額時每張都照動圖抓：沒標成會動的圖也可能會動，抓回來拆得出幾幀才知道。
        """
        if self.full:
            return 0
        if self.animated > 0:
            return min(DEFAULT_MAX_FRAMES, self.frames)
        return 0 if image.animated else 1

    def take(self, frames: list[str]) -> None:
        self.pictures -= 1
        self.frames -= len(frames)
        if len(frames) > 1:
            self.animated -= 1

    def missed(self) -> None:
        if self.misses is not None:
            self.misses -= 1


def attached_source(message, role: str, *, spoilers: bool = True, clue: str = "") -> PictureSource:
    """一則訊息貼的圖包成收圖的出處（還沒抓）；`spoilers=False` 時標成暴雷的不收；`clue` 是清單上認得出這張的那句。

    要自己留著這個出處看抓不到幾張的（插話最新那則、它回覆的那則），或回覆鏈上要換 role、加線索的，用它包。
    """
    return PictureSource(message, role, ATTACHED, remote=attached_images(message, spoilers=spoilers), clue=clue)


@dataclass(frozen=True)
class PictureGroup:
    """收圖表上的一組：同一個 role、同一種圖的幾則訊息，照順序一則一則包成出處。

    `items` 是訊息（或 `attached_source` 包好、要換 role 或加線索的出處）的清單，照收的順序；也可以是「輪到這組、
    額度還沒滿才叫」的函式：收到 `Gathered`（看前面收到了什麼決定這組收哪幾則），回清單、回清單的 awaitable，
    或回 async generator（一則一則往回讀的，收滿就不再往下要）。非同步的只收 async generator：收完由執行器叫它的
    `aclose` 關掉，自己寫的 async iterator 類別沒有 `aclose`，收完會出錯。
    """
    role: str
    items: Any
    kind: str = ATTACHED                  # ATTACHED（貼的圖）或 PREVIEW（連結預覽上的圖）
    spoilers: bool = True                 # ATTACHED：標成暴雷的附件收不收
    previews: Optional[int] = None        # PREVIEW 必給：一則最多看幾個預覽
    skip_tweets: Optional[bool] = None    # PREVIEW 必給：X 的預覽跳不跳過（有暴雷 || 的那則本來就不給預覽）

    def __post_init__(self) -> None:
        # 預覽要看幾個、跳不跳過 X，每個入口想要的不同（插話另外查 X、/askai 靠預覽看 X）：不給預設，忘了給就在建表時出錯
        if self.kind not in (ATTACHED, PREVIEW):
            raise ValueError(f"收圖表的一組只收貼的圖或預覽：{self.kind}")
        if self.kind == PREVIEW and (self.previews is None or self.skip_tweets is None):
            raise ValueError("預覽那組要給 previews 與 skip_tweets")


class Gathered:
    """一輪收圖的進度：額度、收到的圖（`pictures`，順序就是送給模型的順序）、處理過的出處（`sources`：抓不到幾張
    `missed`、有沒有太大 `too_big` 記在上面）、收過的那幾則、抓過的同一張。分兩次收的（插話先只收最新那則決定要不要
    往下做）把同一份交給下一次 `gather_pictures` 就接著收，收過的照樣跳過。"""

    def __init__(self, budget: PictureBudget) -> None:
        self.budget = budget
        self.pictures: list[Picture] = []
        self.sources: list[PictureSource] = []
        self._taken: set[tuple[Any, str]] = set()     # (訊息 id, 種類)
        self._same: set[str] = set()                  # 這一輪抓過的同一張（不論抓到沒）

    def _first_time(self, source: PictureSource) -> bool:
        """這則的這種圖第一次碰到就記下、回 True；收過回 False。沒有訊息的出處（附圖選項、問題裡的圖）不記，一律算第一次。"""
        message_id = getattr(source.message, "id", None)
        if message_id is None:
            return True
        key = (message_id, source.kind)
        if key in self._taken:
            return False
        self._taken.add(key)
        return True


class _Connection:
    """一次 `gather_pictures` 共用的連線：有要抓的才開，收完由它關。"""

    def __init__(self) -> None:
        self._session = None

    def open(self):
        if self._session is None:
            self._session = public_only_session()
        return self._session

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


def _source(group: PictureGroup, item) -> PictureSource:
    """組裡的一項換成出處：包好的照用，訊息照這組的 role 與種類包（沒有這種圖就是空的出處）。"""
    if isinstance(item, PictureSource):
        return item
    if group.kind == ATTACHED:
        return attached_source(item, group.role, spoilers=group.spoilers)
    # chat_line 在模組層 import 這個模組：放到模組層會看誰先載入而壞掉
    from llm.preprocess import chat_line

    return PictureSource(item, group.role, PREVIEW,
                         remote=chat_line.preview_images(item, limit=group.previews, skip_tweets=group.skip_tweets))


async def _take(got: Gathered, source: PictureSource, connection: _Connection) -> None:
    """收一個出處：空的不處理；這則這種圖收過就跳過；其他記進 `got.sources`，照額度抓、收進 `got.pictures`。

    收得下才抓（先抓 Discord 代理的縮小版、不行才抓原檔；動圖拆成幾張關鍵幀，後端直接吃 gif 只讀得到第一幀）。抓不到的
    記在出處的 `missed`（有一張是太大就標 `too_big`）；額度滿了的不抓、不算沒抓到。抓不到的到了 `budget.misses` 之後，
    收得下的也不抓、記成沒抓到：呼叫端照它跟模型講那則有圖沒看到。同一張貼成網址的圖這一輪抓過（不論抓到沒）就跳過，
    不算額度、不算沒抓到。
    """
    if not (source.remote or source.ready) or not got._first_time(source):
        return
    got.sources.append(source)
    budget = got.budget
    for image in source.remote:
        if image.same is not None and image.same in got._same:
            continue
        max_frames = budget.frames_for(image)
        if not max_frames:
            continue
        if budget.gave_up:
            source.missed += 1
            continue
        if image.same is not None:
            got._same.add(image.same)
        # 叫的時候才找 fetch_for_vision：測試換掉這個模組上的 fetch_for_vision 就換得到，不會真的連網
        fetched = await fetch_for_vision(connection.open(), image, max_frames=max_frames)
        if not fetched.frames:
            source.missed += 1
            source.too_big = source.too_big or fetched.too_big
            budget.missed()
            continue
        budget.take(fetched.frames)
        got.pictures.append(Picture(fetched.frames, source.message, source.role, source.kind, source.clue, image.same))
    for frame in source.ready:
        if budget.full:
            break
        budget.take([frame])
        got.pictures.append(Picture([frame], source.message, source.role, source.kind, source.clue))


async def gather_pictures(got: Gathered, table: Iterable[PictureSource | PictureGroup | None]) -> None:
    """照收圖表從上往下收進 `got`：表上一項是一個出處、一組（`PictureGroup`）或 None（跳過）。

    每一項、每一組開始前、組裡每收完一則都看額度，滿了整張表就結束：後面那幾組的函式不叫、async generator 不再往下要
    （已經開始的關掉）。結果在 `got.pictures` 與 `got.sources`。呼叫端自己留著參照的出處（看 `missed`、`too_big` 用），
    同一則同一種圖前面收過的話會被跳過、不進 `got.sources`、`missed` 停在 0：要讀它之前先確定它是那則那種圖第一次出現。
    連線有要抓的才開，一次呼叫最多開一個、收完就關。
    """
    connection = _Connection()
    try:
        for entry in table:
            if entry is None:
                continue
            if got.budget.full:
                return
            if isinstance(entry, PictureSource):
                await _take(got, entry, connection)
                continue
            items = entry.items(got) if callable(entry.items) else entry.items
            if inspect.isawaitable(items):
                items = await items
            if hasattr(items, "__aiter__"):
                async with contextlib.aclosing(items) as stream:
                    async for item in stream:
                        await _take(got, _source(entry, item), connection)
                        if got.budget.full:
                            break
            else:
                for item in items:
                    await _take(got, _source(entry, item), connection)
                    if got.budget.full:
                        break
    finally:
        await connection.close()


def _poster(message) -> str | None:
    """這則是誰貼的（id 字串，認不出回 None）：bot 的自動轉貼算原貼者的，沒附上原訊息的轉貼照 bot 算。
    id 一律照字串比：/askai 的 @ 是字串、作者 id 是整數。"""
    # chat_line 在模組層 import 這個模組：放到模組層會看誰先載入而壞掉
    from llm.preprocess import chat_line

    author = chat_line.repost_poster(message) or getattr(message, "author", None)
    poster_id = getattr(author, "id", None)
    return None if poster_id is None else str(poster_id)


def own_run(messages, person, *, since: datetime) -> list:
    """`person` 緊接在前面連著貼的那幾則（新到舊）：`messages` 是新到舊、連著的一段，碰到別人貼的、或比 `since` 早的就停。

    只看清單裡有的：呼叫端沒放進來的訊息（例如檢索濾掉的 bot 的話、提問之後才出現的）不算別人講話、不切斷。
    """
    person_id = str(person)
    run = []
    for message in messages:
        if message.created_at < since or _poster(message) != person_id:
            break
        run.append(message)
    return run


def posts_by(messages, people, *, since: datetime | None = None) -> list:
    """`messages`（新到舊）裡 `people` 貼的，照原順序；給了 `since` 只留那之後的。"""
    wanted = {str(person) for person in people}
    return [message for message in messages
            if _poster(message) in wanted and (since is None or message.created_at >= since)]


def picture_frames(pictures: Iterable[Picture]) -> list[str]:
    """收到的圖攤成送給模型的那一串（動圖的幾幀接在一起）。"""
    return [frame for picture in pictures for frame in picture.frames]


def missed_note(missed: int) -> str:
    """有圖沒抓到時接在那則後面的說明：模型手上沒有圖卻不知道，會自己編看不到的理由（曾從檔名猜成被暴雷蓋住）。"""
    if missed <= 0:
        return ""
    return "（這張圖沒抓到）" if missed == 1 else f"（有 {missed} 張圖沒抓到）"


def picture_list(pictures: list[Picture], origin: Callable[[int, Picture], str]) -> list[str]:
    """圖片清單的開頭與每張那一行：「這次附了 N 張圖，照順序：」「・第 a～b 張：{origin(位置, 圖)}」；沒附圖回空清單。

    張數照送出去的算：動圖拆成幾幀就佔幾張，模型才對得上手上第幾張是哪一張。每張是誰的、怎麼寫由呼叫端的 `origin` 決定。
    """
    if not pictures:
        return []
    lines = [f"這次附了 {sum(len(picture.frames) for picture in pictures)} 張圖，照順序："]
    first = 1
    for position, picture in enumerate(pictures):
        last = first + len(picture.frames) - 1
        which = f"第 {first} 張" if last == first else f"第 {first}～{last} 張"
        lines.append(f"・{which}：{origin(position, picture)}")
        first = last + 1
    return lines


def moving_note(frames: int) -> str:
    """清單上動圖那張多講的「動圖，同一張圖照時間順序的 N 幀」（不講的話模型以為是 N 張不同的圖）；不是動圖回空字串。"""
    return f"動圖，同一張圖照時間順序的 {frames} 幀" if frames > 1 else ""


def preview_note(frames: int) -> str:
    """清單上接在「…的連結預覽」後面的字：會動的講幾幀，不會動的是「縮圖」。"""
    return f"，會動，同一張圖照時間順序的 {frames} 幀" if frames > 1 else "縮圖"


def partly_attached(pictures: list[Picture], position: int) -> str:
    """清單上這張是那則貼的圖裡最後附上的一張，而那則貼的比附上的多：回「那則貼了 X 張，這次只附 Y 張」；其他回空字串。"""
    picture = pictures[position]
    source = picture.source
    if picture.kind != ATTACHED or source is None:
        return ""
    if any(later.source is not None and later.source.id == source.id and later.kind == picture.kind
           for later in pictures[position + 1:]):
        return ""
    posted = len(attached_images(source))
    got = sum(1 for other in pictures
              if other.source is not None and other.source.id == source.id and other.kind == ATTACHED)
    return f"那則貼了 {posted} 張，這次只附 {got} 張" if got < posted else ""


def unseen_pictures(labelled: Iterable[tuple[str, Any]], pictures: Iterable[Picture]) -> list[str]:
    """`labelled` 是 (那則在提示詞裡的稱呼, 訊息)：回貼了圖（附件或貼成網址的圖）、這次那則貼的圖卻一張都沒附上的那幾則
    的稱呼，照原順序。那則貼的每一張都跟收到的圖是同一張（同一個網址連貼）的不算：模型看過那張，看得到兩行網址一樣。"""
    pictures = list(pictures)
    attached = {getattr(picture.source, "id", None) for picture in pictures if picture.kind == ATTACHED}
    seen = {picture.same for picture in pictures if picture.same is not None}

    def unseen(msg) -> bool:
        if not posted_pictures(msg) or getattr(msg, "id", None) in attached:
            return False
        images = attached_images(msg)
        return not (images and all(image.same in seen for image in images))

    return [label for label, msg in labelled if unseen(msg)]
