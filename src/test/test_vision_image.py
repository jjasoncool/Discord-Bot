"""vision 圖片前處理測試：動圖拆關鍵幀 + 格式降級備援 + 抓網路上的圖。

拆幀的重點不是「拆出幾張」，是**只留變化大的**——反應 gif 常常幾十幀都在原地抖，
等距抽樣會拿到一疊幾乎一樣的圖，白白吃掉 context 額度（總上限 9 張）。
影片挑幀預設只解關鍵畫格；要每一格都解時，只有一個關鍵畫格的短片也抽得出動作與最後一段。
影片挑幀的每幀長邊不超過給的上限（直的、橫的都是），比上限小的不放大；被取消時暫存資料夾不留（剛好在建資料夾時取消也一樣）；
指定了格式就照那個格式讀（ffprobe 與 ffmpeg 都是），偽裝成 mp4 的 concat 檔不會被跟著去讀別的檔。
推特 GIF 的轉檔網址（gifconvert.vxtwitter.com 的 avif，`url=` 指著 video.twimg.com/tweet_video 底下的 mp4）：只認固定的
轉檔主機、https、沒有帳號密碼、預設埠、`url=` 只有一個而且是推特 GIF 的 mp4（百分比編碼的也認），其他一律不認；認得的
當動圖、只抓那支 mp4 一次（不抓代理與原檔、每一跳都只放推特 GIF 的 mp4、10 MB 上限），照 mp4 讀、每一格都解，拆成動圖的
關鍵幀（PNG、長邊 512、最多照給的幀數），暫存的片拆完就刪（取消時也是）；太大、抓不到、拆不出來、拆的時候出任何錯都是
沒抓到、不丟例外、太大另外標。
貼的這種網址算這則貼的動圖（`(圖)` 照標、佔動圖名額、名額用完整張不收、算沒附）；bot 轉貼的預覽上有這種圖照預覽抓。

抓圖守的底線：先抓 Discord 代理的縮小版、不行才抓原檔，兩邊上限都是 10 MB；代理的寬高照原圖比例、
簽章參數原樣留著；動圖給最多 4 張 PNG 關鍵幀（長邊 512），靜態圖給一張 JPEG（長邊 1280）；
兩邊都抓不到時什麼都不給、記一行 log、說得出是不是太大；解碼不在主流程上跑。
抓外人寫的網址（`utils.safe_fetch`，讀圖、轉發、活動封面、連結預檢共用）：每一跳都比對名單、轉址全部共用一個時限、
主機寫成內部 IP 的不連；只看開頭的可以只讀前一段；連線不帶識別字串（不送程式庫預設的、也不假裝是瀏覽器）；
要像瀏覽器的（轉發抓圖、讀網頁、查證網頁）只有 `browser_headers` 一份，只挑桌機的識別字串、產生器只建一次，沒裝 fake_useragent 也給得出識別字串。
下載來的檔案縮圖時只用限定的格式開。
讀 Discord 的嵌入（連結預覽共用）：嵌入上的圖縮圖有網址就拿縮圖、沒有才拿大圖；X 貼文照嵌入的網址認；整則文字有 `||`
就算有暴雷記號。
一輪收哪些圖（插話、/askai、乾爹串共用）：張數、動圖、總幀數三個上限，動圖還有名額時每張照動圖抓、名額用完標了會動的
不收；照順序收、收滿就停；抓不到的記在那個出處（太大另外標）、不佔額度，給了上限的抓不到幾張就停手（之後收得下的
也記成沒抓到，動圖名額用完的不算）；已經在手上的
一張算一張；要的話標成暴雷的附件不給；沒有要抓的不開連線、
開了一定關；抓圖函式在叫的時候才找（測試換得到）。圖片清單照送出去的幀編號；那則貼的比附上的多要講；哪幾則有圖卻沒附
只認貼的圖。
貼成網址的圖（Discord 把貼上的網址直接顯示成那張圖：嵌入種類 image、gifv）算這則貼的圖：群友貼的、整則沒有暴雷記號、
不是 X 貼文、嵌入上拿得到一張圖、Discord 標的格式模型看得懂（沒標的照收），每一條都要成立；不比對訊息文字；附件在前、
網址圖在後；不收暴雷時檔名 `SPOILER_` 開頭的網址圖也不收（但照樣算貼了圖）；跟預覽同一則時只收一次、算貼的圖。
同一張貼成網址的圖（網址拿掉 Discord 簽章參數後相同）連貼幾則，一輪只抓一次（抓不到也不再抓），沒去抓的那幾則不算
額度、不算沒抓到（抓不到的次數用完之後才再貼的也一樣），收到了的話也不列成沒附；不同網址各自抓（只拿掉簽章參數，
其他參數不同的是不同網址）。GIF 面板的圖（gifv）算成貼的圖時當動圖要（縮圖會動卻沒標），
動圖名額用完時整張不收、算沒附；縮圖標成 jpeg、png 的（imgur）照旗標，動圖名額用完照樣收一幀；預覽照旗標，不補。
收圖表（`gather_pictures`）：表上的出處與組照順序收、None 跳過；組照種類把訊息包成出處（貼的圖照收不收暴雷、預覽照個數與
跳不跳過 X，預覽那組沒給這兩個在建表時就出錯）、包好的出處保留自己的 role 與線索；同一則同一種圖只收一次（分兩次收也算），
空的出處不記、不進 sources，也不擋後面收暴雷的那組；收滿就停：組裡之後的不再包、後面的函式不叫、往回讀的不再要下一則而且
當場關掉；組的函式看得到前面收了什麼（清單、async 函式、async generator 都收）；抓不到幾張的上限跨組照算、但不擋後面的
函式；一次最多開一個連線、出錯也關。剛貼的（`own_run`）碰到別人或比時限早就停、bot 替他轉的連結不切斷（沒附上原訊息的照
bot 算）；這幾個人貼的（`posts_by`）照原貼者認；id 整數字串都比得上。

執行：
    cd src && python -m unittest test.test_vision_image -v
"""

import asyncio
import base64
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess import chat_line, vision_image  # noqa: E402
from llm.preprocess.vision_image import (  # noqa: E402
    MAX_FETCH_BYTES,
    RemoteImage,
    extract_key_frames,
    fetch_for_vision,
    fit_for_vision,
    is_universal_image,
    proxy_variant,
    remote_image,
    select_key_frames,
    to_png_first_frame,
)
from services.llm_service import _convert_messages_for_openai, _downgrade_images
from utils import media_probe, safe_fetch  # noqa: E402
from utils.safe_fetch import InternalAddressError, public_addresses, public_only_session  # noqa: E402

try:
    from PIL import Image, ImageDraw
    HAS_PIL = True
except Exception:
    HAS_PIL = False


def _gif(colours, size=(64, 64)):
    """每幀一個純色（或 None＝白底畫個方塊）的動畫 gif。"""
    ims = []
    for c in colours:
        im = Image.new("RGB", size, "white")
        if c is not None:
            ImageDraw.Draw(im).rectangle([8, 8, size[0] - 8, size[1] - 8], fill=c)
        ims.append(im)
    buf = BytesIO()
    ims[0].save(buf, format="GIF", save_all=True, append_images=ims[1:], duration=100, loop=0)
    return buf.getvalue()


def _png(colour=(220, 30, 30)):
    buf = BytesIO()
    Image.new("RGB", (64, 64), colour).save(buf, format="PNG")
    return buf.getvalue()


@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class KeyFrameTests(unittest.TestCase):
    """動圖拆幀。"""

    def test_static_image_returns_itself(self):
        data = _png()
        self.assertEqual(extract_key_frames(data, 4), [data])

    def test_changing_frames_are_kept_as_png(self):
        # 每幀顏色都不同 → 應該拆出多張，且每張都是 PNG
        data = _gif([(220, 20, 20), (20, 220, 20), (20, 20, 220), (220, 220, 20)])
        frames = extract_key_frames(data, 4)
        self.assertGreater(len(frames), 1)
        for f in frames:
            self.assertTrue(is_universal_image(f))

    def test_near_identical_frames_collapse(self):
        # 12 幀幾乎一樣 → 不該拆成 12 張（這正是等距抽樣會浪費額度的情況）
        frames = extract_key_frames(_gif([(200, 200, 200)] * 12), 9)
        self.assertLessEqual(len(frames), 2)

    def test_respects_max_frames(self):
        data = _gif([(i * 25, 255 - i * 25, 128) for i in range(10)])
        self.assertLessEqual(len(extract_key_frames(data, 3)), 3 + 1)  # +1：末幀補課

    def test_max_frames_one_returns_original(self):
        data = _gif([(220, 20, 20), (20, 220, 20)])
        self.assertEqual(extract_key_frames(data, 1), [data])

    def test_broken_bytes_return_original(self):
        junk = b"GIF89a-not-really-a-gif"
        self.assertEqual(extract_key_frames(junk, 4), [junk])


class PerImageMessageTests(unittest.TestCase):
    """多張圖必須拆成多則訊息。

    實測後端解析「單一 message 內多個 image_url」時每隔一張丟一張（prompt_tokens 只認
    ⌈n/2⌉ 張：2 張＝1 張、3 張＝2 張、6 張＝3 張）；一圖一則就完全線性。
    這是中間層的解析 bug，不是模型限制——同一個模型在多則訊息下讀得出連續幀的變化。
    """

    def test_each_image_gets_its_own_message(self):
        out = _convert_messages_for_openai(
            [{"role": "user", "content": "看這個", "images": ["A", "B", "C"]}]
        )
        image_msgs = [m for m in out if m["content"][0]["type"] == "image_url"]
        self.assertEqual(len(image_msgs), 3)
        for m in image_msgs:
            self.assertEqual(len(m["content"]), 1)   # 一則只放一張，不可合併

    def test_text_follows_the_images(self):
        out = _convert_messages_for_openai(
            [{"role": "user", "content": "看這個", "images": ["A"]}]
        )
        self.assertEqual([m["content"][0]["type"] for m in out], ["image_url", "text"])
        self.assertEqual(out[-1]["content"][0]["text"], "看這個")

    def test_message_without_images_is_untouched(self):
        msg = {"role": "user", "content": "純文字"}
        self.assertEqual(_convert_messages_for_openai([msg]), [msg])

    def test_images_without_text_produce_only_image_messages(self):
        out = _convert_messages_for_openai([{"role": "user", "content": "", "images": ["A", "B"]}])
        self.assertEqual(len(out), 2)
        self.assertTrue(all(m["content"][0]["type"] == "image_url" for m in out))


class UniversalDetectionTests(unittest.TestCase):
    """用 magic bytes 判格式，不看副檔名——到那一層副檔名已經沒了。"""

    def test_empty_is_not_universal(self):
        self.assertFalse(is_universal_image(b""))

    def test_gif_is_not_universal(self):
        self.assertFalse(is_universal_image(b"GIF89a" + b"\x00" * 10))

    @unittest.skipUnless(HAS_PIL, "需要 Pillow")
    def test_png_is_universal(self):
        self.assertTrue(is_universal_image(_png()))


class DowngradeTests(unittest.TestCase):
    """降級備援：只有「真的有非 jpeg/png 的圖」才回退，其餘回 None（呼叫端就不重試）。"""

    def test_no_images_returns_none(self):
        self.assertIsNone(_downgrade_images([{"role": "user", "content": "沒圖"}]))

    @unittest.skipUnless(HAS_PIL, "需要 Pillow")
    def test_png_only_returns_none(self):
        b64 = base64.b64encode(_png()).decode()
        self.assertIsNone(_downgrade_images([{"role": "user", "images": [b64]}]))

    @unittest.skipUnless(HAS_PIL, "需要 Pillow")
    def test_gif_is_downgraded_without_mutating_input(self):
        msgs = [{"role": "user", "content": "看圖",
                 "images": [base64.b64encode(_gif([(220, 20, 20)])).decode()]}]
        out = _downgrade_images(msgs)
        self.assertIsNotNone(out)
        self.assertTrue(is_universal_image(base64.b64decode(out[0]["images"][0])))
        self.assertEqual(out[0]["content"], "看圖")
        self.assertFalse(is_universal_image(base64.b64decode(msgs[0]["images"][0])))

    def test_unconvertible_bytes_are_left_alone(self):
        junk = b"GIF89a-not-really-a-gif"
        self.assertEqual(to_png_first_frame(junk), junk)
        self.assertIsNone(
            _downgrade_images([{"role": "user", "images": [base64.b64encode(junk).decode()]}])
        )




@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class FitForVisionTests(unittest.TestCase):
    """給 vision 模型前縮圖：長邊不超過上限、一律 JPEG，打不開回 None。"""

    def test_large_image_is_downscaled_to_jpeg(self):
        buf = BytesIO()
        Image.new("RGB", (4100, 2000), (10, 200, 10)).save(buf, format="PNG")
        out = fit_for_vision(buf.getvalue(), max_side=1280)
        with Image.open(BytesIO(out)) as im:
            self.assertEqual(im.format, "JPEG")
            self.assertEqual(max(im.size), 1280)

    def test_small_image_keeps_its_size(self):
        with Image.open(BytesIO(fit_for_vision(_png(), max_side=1280))) as im:
            self.assertEqual(im.size, (64, 64))

    def test_garbage_returns_none(self):
        self.assertIsNone(fit_for_vision(b"not an image"))
        self.assertIsNone(fit_for_vision(b""))

    def test_formats_limit_which_parsers_open_the_file(self):
        """下載來的檔案只用 DOWNLOAD_FORMATS 的解析器開：BMP 這類格式給了限制就打不開。"""
        buf = BytesIO()
        Image.new("RGB", (64, 64), (10, 200, 10)).save(buf, format="BMP")
        self.assertIsNotNone(fit_for_vision(buf.getvalue()))
        self.assertIsNone(fit_for_vision(buf.getvalue(), formats=vision_image.DOWNLOAD_FORMATS))
        self.assertIsNotNone(fit_for_vision(_png(), formats=vision_image.DOWNLOAD_FORMATS))


@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class SelectKeyFramesTests(unittest.TestCase):
    """挑幀規則吃一串 PIL 幀（影片解出來的畫格走這裡），跟動圖拆幀是同一套。"""

    def test_same_choice_as_gif(self):
        # 每幀都不同：第一幀一定收、隔兩幀才收下一張、末幀補課 → [0, 2, 3]，跟同樣內容的 GIF 拆幀一致
        colours = [(220, 20, 20), (20, 220, 20), (20, 20, 220), (220, 220, 20)]
        frames = [Image.new("RGB", (64, 64), c) for c in colours]
        _, indices = select_key_frames(iter(frames), 4)
        self.assertEqual(indices, [0, 2, 3])
        self.assertEqual(len(extract_key_frames(_gif(colours), 4)), len(indices))

    def test_identical_last_frame_is_not_added_again(self):
        # 影片只有一個關鍵畫格時，解出來的每一格都一樣：末幀補課不能再補一張一樣的
        frames = [Image.new("RGB", (64, 64), (40, 40, 40)) for _ in range(5)]
        _, indices = select_key_frames(iter(frames), 4)
        self.assertEqual(indices, [0])

    def test_single_slot_keeps_only_the_first_frame(self):
        frames = [Image.new("RGB", (64, 64), c) for c in [(220, 20, 20), (20, 220, 20), (20, 20, 220)]]
        kept, indices = select_key_frames(iter(frames), 1)
        self.assertEqual(indices, [0])
        self.assertEqual(select_key_frames(iter(frames), 0), ([], []))

    def test_stops_reading_when_full(self):
        consumed = []

        def frames():
            for n in range(40):
                consumed.append(n)
                yield Image.new("RGB", (64, 64), ((n * 60) % 256, (n * 110) % 256, (n * 170) % 256))
        kept, _ = select_key_frames(frames(), 3)
        self.assertEqual(len(kept), 3)
        self.assertLess(len(consumed), 40, "名額滿了就不再往下解")


#: 灰階差很多的顏色（紅綠的灰階幾乎一樣，挑幀分不出來）
GREYS = ("black", "white", "0x606060", "0xb0b0b0")


def _make_clip(path, colours=GREYS, *, gop=1000, size="320x240"):
    """每個顏色一秒的短片；`gop` 很大＝整支只有開頭一個關鍵畫格（推特 GIF 轉成的片就是這樣）。"""
    parts = "".join(f"color=c={c}:s={size}:d=1,format=yuv420p[v{n}];" for n, c in enumerate(colours))
    joined = "".join(f"[v{n}]" for n in range(len(colours)))
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"{parts}{joined}concat=n={len(colours)}:v=1:a=0",
                    "-g", str(gop), "-sc_threshold", "0", "-y", str(path)], check=True)


def _shades(frames):
    return [Image.open(BytesIO(frame)).convert("L").getpixel((5, 5)) for frame in frames]


@unittest.skipUnless(shutil.which("ffmpeg") and HAS_PIL, "需要 ffmpeg 與 Pillow")
class VideoKeyFrameTests(unittest.TestCase):
    """影片挑幀（真的跑 ffmpeg）。"""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="vision_clip_test_")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.clip = self.folder / "clip.mp4"
        _make_clip(self.clip)

    def test_the_long_side_stays_within_the_limit(self):
        for size, expected in (("360x1280", (144, 512)), ("1280x360", (512, 144)), ("200x100", (200, 100))):
            with self.subTest(size):
                clip = self.folder / f"{size}.mp4"
                _make_clip(clip, size=size)
                frames = asyncio.run(vision_image.video_key_frames(clip, 4, max_side=512))
                self.assertEqual({expected}, {Image.open(BytesIO(frame)).size for frame in frames})

    def test_only_keyframes_gives_one_frame_of_a_single_keyframe_clip(self):
        self.assertEqual(1, len(asyncio.run(vision_image.video_key_frames(self.clip, 4))))

    def test_every_frame_shows_the_motion_up_to_the_end(self):
        shades = _shades(asyncio.run(vision_image.video_key_frames(self.clip, 4, keyframes_only=False)))
        self.assertTrue(3 <= len(shades) <= 4, shades)
        self.assertTrue(any(abs(v - 0xb0) < 25 for v in shades), f"最後一段要看得到：{shades}")
        self.assertEqual(len(shades), len({v // 20 for v in shades}), f"同一張不能送兩次：{shades}")

    def test_a_concat_file_posing_as_mp4_is_not_followed_when_the_format_is_given(self):
        """concat 檔寫著同資料夾的另一支片：照內容猜格式的話 ffmpeg 會去讀那支（先確認會），指定 mp4 就只是一個壞檔。"""
        fake = self.folder / "fake.mp4"
        fake.write_text("ffconcat version 1.0\nfile clip.mp4\nduration 4\n")
        self.assertTrue(asyncio.run(vision_image.video_key_frames(fake, 4)), "沒指定格式時會被帶去讀別的檔")
        self.assertEqual([], asyncio.run(vision_image.video_key_frames(fake, 4, input_format="mp4")))


class VideoInputFormatTests(unittest.TestCase):
    """指定了格式，ffprobe 與 ffmpeg 都照它讀（`-f` 放在輸入檔前面）；沒指定照舊不加。"""

    def _commands(self, **kwargs):
        probes, commands = [], []

        async def duration(path, **probe_kwargs):
            probes.append(probe_kwargs.get("input_format"))
            return 3.0

        async def tool(cmd, **_kwargs):
            commands.append(list(cmd))
            return media_probe.ToolResult(1, b"", b"")

        with mock.patch.object(vision_image, "probe_duration", duration), \
                mock.patch.object(vision_image, "run_media_tool", tool):
            asyncio.run(vision_image.video_key_frames("clip.mp4", 4, **kwargs))
        return probes, commands[0]

    def test_the_given_format_goes_to_both_tools(self):
        probes, cmd = self._commands(input_format="mp4")
        self.assertEqual(["mp4"], probes)
        at = cmd.index("-f")
        self.assertEqual("mp4", cmd[at + 1])
        self.assertLess(at, cmd.index("-i"), "-f 要放在輸入檔前面才管得到它")

    def test_no_format_is_forced_by_default(self):
        probes, cmd = self._commands()
        self.assertEqual([None], probes)
        self.assertNotIn("-f", cmd)


def _cancelled_while_making_the_folder(make_work):
    """`make_work()` 回要跑的 coroutine；它建暫存資料夾的那一刻就請求取消、之後的 ffmpeg 永遠不回。回建過的資料夾。"""
    made = []
    real = tempfile.mkdtemp

    async def main():
        task = None
        loop = asyncio.get_running_loop()

        def mkdtemp(*args, **kwargs):
            made.append(Path(real(*args, **kwargs)))
            loop.call_soon_threadsafe(task.cancel)
            return str(made[-1])

        async def duration(*_args, **_kwargs):
            return 3.0

        async def never(*_args, **_kwargs):
            await asyncio.Event().wait()

        with mock.patch.object(tempfile, "mkdtemp", mkdtemp), \
                mock.patch.object(vision_image, "probe_duration", duration), \
                mock.patch.object(vision_image, "run_media_tool", never):
            task = asyncio.ensure_future(make_work())
            try:
                await task
            except asyncio.CancelledError:
                pass

    asyncio.run(main())
    return made


class FrameTempFolderTests(unittest.TestCase):
    def test_cancelling_right_when_the_folder_is_made_leaves_nothing(self):
        made = _cancelled_while_making_the_folder(lambda: vision_image.video_key_frames("clip.mp4", 4))
        self.assertEqual(1, len(made))
        self.assertFalse(made[0].exists(), "取消了也要刪暫存資料夾")


# ── 抓網路上的圖：先代理的縮小版、不行才抓原檔 ──

PROXY = "https://media.discordapp.net/attachments/1/2/a.gif?ex=1&is=2&hm=3&"
ORIGINAL = "https://cdn.discordapp.com/attachments/1/2/a.gif?ex=1&is=2&hm=3&"


def _image(**changes):
    fields = dict(proxy_url=PROXY, url=ORIGINAL, width=None, height=None, animated=False)
    fields.update(changes)
    return RemoteImage(**fields)


def _params(url):
    return dict(parse_qsl(urlsplit(url).query))


class ProxyVariantTests(unittest.TestCase):
    """向代理要的縮小版網址。"""

    def test_animated_asks_for_moving_webp_512_on_the_long_side(self):
        url = proxy_variant(_image(width=1024, height=760, animated=True))
        p = _params(url)
        self.assertEqual((p["format"], p["animated"], p["width"], p["height"]), ("webp", "true", "512", "380"))
        self.assertTrue(url.startswith(PROXY), "簽章參數要原樣留著，代理才認")

    def test_static_asks_for_1280_on_the_long_side_and_keeps_its_format(self):
        p = _params(proxy_variant(_image(width=2160, height=2880)))
        self.assertEqual((p["width"], p["height"]), ("960", "1280"))
        self.assertNotIn("format", p)

    def test_small_pictures_are_not_enlarged(self):
        p = _params(proxy_variant(_image(width=300, height=200, animated=True)))
        self.assertEqual((p["width"], p["height"]), ("300", "200"))

    def test_unknown_size_never_asks_for_a_size(self):
        # 寬高比例不對代理會把圖拉變形；不知道原圖寬高就只要格式，靜態圖連格式都不用要
        p = _params(proxy_variant(_image(animated=True)))
        self.assertNotIn("width", p)
        self.assertNotIn("height", p)
        self.assertEqual(p["format"], "webp")
        self.assertEqual(proxy_variant(_image()), PROXY)

    def test_no_proxy_no_variant(self):
        self.assertIsNone(proxy_variant(_image(proxy_url=None)))


class RemoteImageTests(unittest.TestCase):
    """附件與預覽縮圖都照屬性讀成同一種東西。"""

    def test_attachment_or_preview_media_is_read_by_attribute(self):
        media = SimpleNamespace(proxy_url="p", url="u", width=570, height=570, flags=SimpleNamespace(animated=True))
        self.assertEqual(remote_image(media), RemoteImage("p", "u", 570, 570, True))

    def test_gifs_count_as_animated_even_without_the_flag(self):
        self.assertTrue(remote_image(SimpleNamespace(proxy_url="p", url="https://cdn/a.GIF?ex=1")).animated)
        self.assertTrue(remote_image(SimpleNamespace(proxy_url="p", url="u", filename="a.gif")).animated)
        self.assertTrue(remote_image(SimpleNamespace(proxy_url="p", url="u", content_type="image/gif")).animated)
        self.assertFalse(remote_image(SimpleNamespace(proxy_url="p", url="https://cdn/a.jpg", flags=None)).animated)

    def test_nothing_to_fetch_is_none(self):
        self.assertIsNone(remote_image(SimpleNamespace(proxy_url=None, url=None)))
        self.assertIsNone(remote_image(None))

    def test_a_tweet_gif_conversion_link_is_its_moving_mp4(self):
        media = SimpleNamespace(url=CONVERT, proxy_url=CONVERT_PROXY, width=476, height=480, content_type="image/avif",
                                flags=SimpleNamespace(animated=False))
        self.assertEqual(RemoteImage(CONVERT_PROXY, CONVERT, 476, 480, True, video=MP4), remote_image(media))
        other = remote_image(SimpleNamespace(url="https://a.example/cat.avif", proxy_url=None, content_type="image/avif"))
        self.assertEqual((None, False), (other.video, other.animated), "其他 avif 照舊")


#: 推特 GIF 的 mp4 與 vxtwitter 把它轉成 avif 的網址（群友從推文複製出來貼的那種）
MP4 = "https://video.twimg.com/tweet_video/HYDt6_EXUAEBwby.mp4"
CONVERT = f"https://gifconvert.vxtwitter.com/convert.avif?url={MP4}"
CONVERT_PROXY = ("https://images-ext-1.discordapp.net/external/abc/https/gifconvert.vxtwitter.com/convert.avif"
                 "%3Furl%3Dhttps%3A%2F%2Fvideo.twimg.com%2Ftweet_video%2FHYDt6_EXUAEBwby.mp4")


class TweetGifLinkTests(unittest.TestCase):
    """推特 GIF 的轉檔網址：認得的只有固定主機、`url=` 指著推特 GIF 的 mp4 那種；抓的時候每一跳也照同一個形狀檢查。"""

    def test_conversion_links_point_at_their_mp4(self):
        encoded = ("https://gifconvert.vxtwitter.com/convert.avif?url="
                   "https%3A%2F%2Fvideo.twimg.com%2Ftweet_video%2FHYDt6_EXUAEBwby.mp4")
        for url in (CONVERT, encoded, CONVERT.replace("gifconvert", "GIFCONVERT"),
                    CONVERT.replace("vxtwitter.com/", "vxtwitter.com:443/"),
                    f"https://gifconvert.vxtwitter.com/convert.avif?w=1&url={MP4}"):
            with self.subTest(url):
                self.assertEqual(MP4, vision_image.tweet_gif_video(url))

    def test_anything_else_is_not_taken(self):
        convert = "https://gifconvert.vxtwitter.com/convert.avif?url="
        cases = {
            "別的轉檔主機": f"https://gif.fxtwitter.com/convert.avif?url={MP4}",
            "像轉檔主機的別人": f"https://gifconvert.vxtwitter.com.evil.example/convert.avif?url={MP4}",
            "url= 指到別的網域": convert + "https://evil.example/tweet_video/a.mp4",
            "url= 指到像推特的別人": convert + "https://video.twimg.com.evil.example/tweet_video/a.mp4",
            "url= 再轉一次": convert + f"https://evil.example/r?to={MP4}",
            "一般推特影片": convert + "https://video.twimg.com/ext_tw_video/1/pu/vid/avc1/1280x720/a.mp4",
            "推特影片的另一種": convert + "https://video.twimg.com/amplify_video/1/vid/avc1/720x720/a.mp4",
            "往上一層": convert + "https://video.twimg.com/tweet_video/../ext_tw_video/a.mp4",
            "更深一層": convert + "https://video.twimg.com/tweet_video/x/a.mp4",
            "轉檔網址是 http": CONVERT.replace("https://gifconvert", "http://gifconvert"),
            "mp4 是 http": convert + "http://video.twimg.com/tweet_video/a.mp4",
            "轉檔網址帶帳密": CONVERT.replace("https://", "https://u:p@", 1),
            "轉檔網址帶空的帳密": CONVERT.replace("https://", "https://@", 1),
            "mp4 帶帳密": convert + "https://u@video.twimg.com/tweet_video/a.mp4",
            "轉檔網址走別的埠": CONVERT.replace("vxtwitter.com/", "vxtwitter.com:8443/"),
            "轉檔網址的埠壞掉": CONVERT.replace("vxtwitter.com/", "vxtwitter.com:abc/"),
            "mp4 走別的埠": convert + "https://video.twimg.com:8443/tweet_video/a.mp4",
            "沒有 url=": "https://gifconvert.vxtwitter.com/convert.avif",
            "別的參數名": f"https://gifconvert.vxtwitter.com/convert.avif?URL={MP4}",
            "兩個 url=": f"{CONVERT}&url={MP4}",
            "不是 mp4": convert + "https://video.twimg.com/tweet_video/a.webm",
            "mp4 後面還有": convert + "https://video.twimg.com/tweet_video/a.mp4.exe",
            "mp4 帶參數": convert + "https://video.twimg.com/tweet_video/a.mp4?tag=1",
            "全形字": convert + "https://ｖideo.twimg.com/tweet_video/a.mp4",
            "反斜線": convert + "https://video.twimg.com\\@evil.example/tweet_video/a.mp4",
        }
        for name, url in cases.items():
            with self.subTest(name):
                self.assertIsNone(vision_image.tweet_gif_video(url), url)
        for url in (None, "", 3):
            self.assertIsNone(vision_image.tweet_gif_video(url))

    def test_only_tweet_gif_mp4s_may_be_fetched(self):
        self.assertTrue(vision_image.is_tweet_gif_mp4(MP4))
        for url in ("https://evil.example/tweet_video/a.mp4", "https://video.twimg.com/ext_tw_video/1/a.mp4",
                    "http://video.twimg.com/tweet_video/a.mp4", "https://video.twimg.com/tweet_video/a.mp4?x=1",
                    "https://VIDEO.twimg.com/tweet_video/a.mp4", None):
            self.assertFalse(vision_image.is_tweet_gif_mp4(url), url)


class EmbedReadingTests(unittest.TestCase):
    """讀 Discord 嵌入的三個判斷：連結預覽照這幾個認，認法只有一份。"""

    def test_the_thumbnail_comes_first_and_the_large_image_only_without_it(self):
        thumb = SimpleNamespace(url="https://a/t.jpg", proxy_url=None)
        proxied = SimpleNamespace(url=None, proxy_url="https://media/t.jpg")
        large = SimpleNamespace(url="https://a/big.jpg", proxy_url="https://media/big.jpg")
        empty = SimpleNamespace(url=None, proxy_url=None)
        self.assertIs(vision_image.embed_media(SimpleNamespace(thumbnail=thumb, image=large)), thumb)
        self.assertIs(vision_image.embed_media(SimpleNamespace(thumbnail=proxied, image=large)), proxied)
        self.assertIs(vision_image.embed_media(SimpleNamespace(thumbnail=empty, image=large)), large)
        self.assertIs(vision_image.embed_media(SimpleNamespace(thumbnail=None, image=large)), large)
        self.assertIsNone(vision_image.embed_media(SimpleNamespace(thumbnail=empty, image=empty)))
        self.assertIsNone(vision_image.embed_media(SimpleNamespace()))

    def test_x_posts_are_known_by_the_embed_url(self):
        for url in ("https://x.com/a/status/2", "https://fixupx.com/a/status/2", "https://twitter.com/a/status/2"):
            self.assertTrue(vision_image.is_tweet_embed(SimpleNamespace(url=url)), url)
        for url in ("https://youtu.be/x", "https://x.com/a", None):
            self.assertFalse(vision_image.is_tweet_embed(SimpleNamespace(url=url)), url)
        self.assertFalse(vision_image.is_tweet_embed(SimpleNamespace()))

    def test_spoiler_marks_anywhere_in_the_text(self):
        self.assertTrue(vision_image.has_spoiler_marks(SimpleNamespace(content="看 ||https://youtu.be/x||")))
        self.assertFalse(vision_image.has_spoiler_marks(SimpleNamespace(content="a | b https://youtu.be/x")))
        self.assertFalse(vision_image.has_spoiler_marks(SimpleNamespace(content=None)))
        self.assertFalse(vision_image.has_spoiler_marks(SimpleNamespace()))


class DownloadImageTest(unittest.TestCase):
    """抓外人寫的網址（`utils.safe_fetch.fetch`；讀圖、轉發、活動封面、連結預檢都走這支）：轉址每一跳都比對名單、
    名單外的一次都不連；邊讀邊算大小；失敗分種類。"""

    def test_image_comes_back_and_redirects_are_never_left_to_aiohttp(self):
        site = _Site({A: _Page(body=b"img")})
        with mock.patch.object(safe_fetch, "_monotonic", lambda: 100.0):
            got = _download(site, A)
        self.assertEqual((got.data, got.kind, got.status, got.final_url), (b"img", "", 200, A))
        allow_redirects, timeout = site.options
        self.assertFalse(allow_redirects)
        self.assertEqual((timeout.total, timeout.sock_connect, timeout.sock_read), (20, 5, None))

    def test_redirects_share_one_time_limit(self):
        """每一跳只給剩下的時間：一跳用掉 15 秒，第二跳只剩 5 秒，第三跳之前時間就到了、不再連。"""
        clock = [100.0]
        C = "https://truth.bahamut.com.tw/s01/c.JPG"
        site = _Site({A: _Page(302, location=B), B: _Page(302, location=C), C: _Page(body=b"img")})
        timeouts = []
        original_get = site.get

        def slow_get(url, **kwargs):
            timeouts.append(kwargs["timeout"])
            clock[0] += 15
            return original_get(url, **kwargs)

        site.get = slow_get
        with mock.patch.object(safe_fetch, "_monotonic", lambda: clock[0]):
            got = _download(site, A)
        self.assertEqual((got.data, got.kind, got.reason), (None, "retry", "下載超過時限"))
        self.assertEqual(site.asked, [A, B])
        self.assertEqual([(t.total, t.sock_connect) for t in timeouts], [(20, 5), (5, 5)])

    def test_redirect_inside_the_list_is_followed_relative_or_not(self):
        site = _Site({A: _Page(302, location="/s01/b.JPG"), B: _Page(body=b"img", content_type="Image/PNG")})
        got = _download(site, A)
        self.assertEqual((got.data, got.final_url, got.content_type), (b"img", B, "image/png"))
        self.assertEqual(site.asked, [A, B])

    def test_redirect_out_of_the_list_is_never_connected(self):
        for target in ("http://pgvector:5432/", "//evil.example/x.png", "https://127.0.0.1/x.png",
                       "https://truth.bahamut.com.tw@evil.example/x.png", "file:///etc/passwd"):
            with self.subTest(target=target):
                site = _Site({A: _Page(302, location=target)})
                got = _download(site, A)
                self.assertEqual((got.data, got.kind), (None, "refused"))
                self.assertEqual(site.asked, [A])                  # 名單外的那一跳一次都沒連

    def test_start_outside_the_list_is_never_connected(self):
        site = _Site({})
        self.assertEqual(_download(site, "http://pgvector:5432/").kind, "refused")
        self.assertEqual(site.asked, [])

    def test_too_many_redirects_and_redirect_without_target_are_refused(self):
        chain = {f"https://i.imgur.com/{n}.png": _Page(301, location=f"https://i.imgur.com/{n + 1}.png") for n in range(10)}
        site = _Site(chain)
        got = _download(site, "https://i.imgur.com/0.png", max_redirects=3)
        self.assertEqual((got.kind, got.reason), ("refused", "轉址太多次"))
        self.assertEqual(len(site.asked), 4)
        self.assertEqual(_download(_Site({A: _Page(302)}), A).kind, "refused")

    def test_status_codes_split_into_gone_and_retry(self):
        for status, kind in ((404, "gone"), (410, "gone"), (403, "gone"), (400, "gone"), (451, "gone"),
                             (429, "retry"), (408, "retry"), (425, "retry"), (500, "retry"), (503, "retry")):
            with self.subTest(status=status):
                got = _download(_Site({A: _Page(status)}), A)
                self.assertEqual((got.data, got.kind, got.reason), (None, kind, f"HTTP {status}"))

    def test_network_errors_and_empty_bodies_are_retry(self):
        import aiohttp

        for error in (aiohttp.ClientConnectionError("斷了"), aiohttp.ClientPayloadError("沒讀完"), TimeoutError()):
            with self.subTest(error=type(error).__name__):
                self.assertEqual(_download(_Site({A: _Page(error=error)}), A).kind, "retry")
        self.assertEqual(_download(_Site({A: _Page(body=b"")}), A).kind, "retry")

    def test_size_is_counted_while_reading(self):
        page = _Page(body=b"x" * 50_000)                            # 對方沒先講大小
        got = _download(_Site({A: page}), A, max_bytes=1000)
        self.assertEqual(got.kind, "too_big")
        self.assertLess(page.content.read_bytes, 1000 + 2 * page.content.chunk)   # 超過就停，不讀完
        declared = _Page(body=b"x" * 5000, content_length=5000)
        self.assertEqual(_download(_Site({A: declared}), A).kind, "too_big")
        self.assertEqual(declared.content.read_bytes, 0)            # 先講了太大就一個位元組都不讀

    def test_session_does_not_decompress_keep_cookies_use_proxies_or_send_a_user_agent(self):
        import aiohttp

        async def check():
            session = public_only_session()
            try:
                self.assertFalse(session.auto_decompress)              # gzip 炸彈不在記憶體裡展開
                self.assertIsInstance(session.cookie_jar, aiohttp.DummyCookieJar)
                self.assertFalse(session.trust_env)
                self.assertEqual(session.headers.get("Accept-Encoding"), "identity")
                self.assertNotIn("User-Agent", session.headers)         # 不帶識別字串：imgur 擋程式庫預設的（429）
                self.assertIn("User-Agent", session.skip_auto_headers) # aiohttp 也不自己補上預設的
            finally:
                await session.close()

        asyncio.run(check())

    def test_browser_headers_look_like_a_browser_even_without_the_optional_package(self):
        headers = safe_fetch.browser_headers()
        self.assertTrue(headers["User-Agent"].startswith("Mozilla/5.0"))
        self.assertEqual(headers["Accept"], safe_fetch.IMAGE_ACCEPT)
        self.assertEqual(safe_fetch.browser_headers(accept=safe_fetch.PAGE_ACCEPT)["Accept"], safe_fetch.PAGE_ACCEPT)
        safe_fetch._user_agents.cache_clear()
        self.addCleanup(safe_fetch._user_agents.cache_clear)
        with mock.patch.dict(sys.modules, {"fake_useragent": None}):     # 沒裝：import 會丟 ImportError
            self.assertIn(safe_fetch.browser_headers()["User-Agent"], safe_fetch._BROWSER_AGENTS)

    def test_browser_agents_are_desktop_ones_from_a_generator_built_once(self):
        # 手機版的網頁內容不同：讀網頁工具與夜間核對各挑各的，平台不同就對不上同一頁；產生器每次建會重讀資料檔
        safe_fetch._user_agents.cache_clear()
        self.addCleanup(safe_fetch._user_agents.cache_clear)
        built = []

        class FakeUserAgent:
            def __init__(self, **kwargs):
                built.append(kwargs)
                self.random = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Desktop"
        with mock.patch.dict(sys.modules, {"fake_useragent": SimpleNamespace(UserAgent=FakeUserAgent)}):
            agents = {safe_fetch.browser_headers()["User-Agent"] for _ in range(3)}
        self.assertEqual({"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Desktop"}, agents)
        self.assertEqual([{"platforms": ["desktop"]}], built, "只建一次、只挑桌機的")

    def test_relays_and_event_covers_use_the_one_set_of_browser_headers(self):
        from services.events import event_scheduler
        from services.relay.base_monitor import BaseContentMonitor

        with mock.patch("services.relay.base_monitor.browser_headers", return_value={"User-Agent": "same"}):
            self.assertEqual(BaseContentMonitor._build_request_headers(None), {"User-Agent": "same"})
        self.assertFalse(hasattr(event_scheduler, "_COVER_HEADERS"), "活動封面不另抄一份標頭")

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False

        fetch = mock.AsyncMock(return_value=safe_fetch.Fetched(b"png", content_type="image/png"))
        with mock.patch.object(event_scheduler, "public_only_session", _Session), \
                mock.patch.object(event_scheduler, "fetch", fetch):
            self.assertEqual(asyncio.run(event_scheduler._download_image_bytes("https://e.example/c.png")), b"png")
        self.assertTrue(fetch.await_args.kwargs["headers"]["User-Agent"].startswith("Mozilla/5.0"))

    def test_name_resolving_inside_is_refused(self):
        """真的解析 localhost（不連外網）：解析到內部網路的主機要被擋下、算成不去，不是晚點再試。"""
        async def run():
            session = public_only_session()
            try:
                return await safe_fetch.fetch(session, "http://localhost:9/x.png", allowed=lambda url: True,
                                              max_bytes=1000, timeout=5, connect_timeout=2)
            finally:
                await session.close()

        got = asyncio.run(run())
        self.assertEqual((got.data, got.kind), (None, "refused"))


    def test_truncate_keeps_the_start_and_stops_reading(self):
        """只看網頁開頭標籤的（PTT 找 og:image、連結預檢）：超過上限留前一段、其餘不讀，宣告太大也照讀前一段。"""
        page = _Page(body=b"<head>" + b"x" * 50_000)
        got = _download(_Site({A: page}), A, max_bytes=1000, truncate=True)
        self.assertEqual((got.data, got.kind), (b"<head>" + b"x" * 994, ""))
        self.assertLess(page.content.read_bytes, 1000 + 2 * page.content.chunk)
        declared = _Page(body=b"y" * 5000, content_length=5000)
        self.assertEqual(_download(_Site({A: declared}), A, max_bytes=1000, truncate=True).data, b"y" * 1000)

    def test_headers_and_read_timeout_are_passed_on_every_hop(self):
        site = _Site({A: _Page(302, location=B), B: _Page(body=b"img")})
        sent = []
        original_get = site.get

        def get(url, **kwargs):
            sent.append((kwargs["headers"], kwargs["timeout"].sock_read))
            return original_get(url, **kwargs)

        site.get = get
        _download(site, A, headers={"User-Agent": "ua"}, read_timeout=30)
        self.assertEqual(sent, [({"User-Agent": "ua"}, 30)] * 2)

    def test_default_check_takes_only_plain_public_web_addresses(self):
        for url in ("https://i.imgur.com/a.png", "http://example.com/a", "https://example.com:443/a", "https://8.8.8.8/a",
                    "HTTPS://Example.COM/a", "https://例え.jp/a", "http://[2606:4700:4700::1111]/a"):
            with self.subTest(url=url):
                self.assertTrue(safe_fetch.public_url(url))
        for url in ("ftp://example.com/a", "file:///etc/passwd", "https://user:pw@example.com/a", "https://example.com:8080/a",
                    "http://example.com:443/a", "https://127.0.0.1/a", "http://10.0.0.5/a", "http://[::1]/a",
                    "http://169.254.169.254/latest", "https://example.com:99999/a", "//example.com/a", "https:///a",
                    # aiohttp 連的是正規化之後的主機：這些照原字串看是「主機名稱」，正規化後是內部 IP
                    "http://１２７.０.０.１/", "http://①②⑦.0.0.1/", "http://127。0。0。1/", "http://１７２.１８.０.５/",
                    # IPv6 裡包著內部 IPv4
                    "http://[::ffff:127.0.0.1]/", "http://[64:ff9b::a00:5]/", "http://[2002:c0a8:302::]/",
                    "http://[bad/", None):
            with self.subTest(url=url):
                self.assertFalse(safe_fetch.public_url(url))

    def test_malformed_redirect_target_is_refused_not_raised(self):
        """轉址目標的網址壞掉（`[` 沒關、全形斜線）：算不去，不往外丟例外——呼叫端一次轉發一整篇，一張圖不能拖垮整篇。"""
        for location in ("http://[bad/", "http://exa／mple.com/x.png", "http://１２７.０.０.１/x.png"):
            with self.subTest(location=location):
                site = _Site({A: _Page(302, location=location)})
                got = asyncio.run(safe_fetch.fetch(site, A, max_bytes=1000, timeout=5))
                self.assertEqual((got.data, got.kind), (None, "refused"))
                self.assertEqual(site.asked, [A])

    def test_invalid_url_from_the_library_is_refused_not_retried(self):
        import aiohttp

        got = _download(_Site({A: _Page(error=aiohttp.InvalidURL(A))}), A)
        self.assertEqual((got.data, got.kind), (None, "refused"))

    def test_a_check_that_chokes_on_the_url_counts_as_refused(self):
        def choke(url):
            raise ValueError("壞網址")

        site = _Site({A: _Page(body=b"img")})
        self.assertEqual(asyncio.run(safe_fetch.fetch(site, A, allowed=choke, max_bytes=1000, timeout=5)).kind, "refused")
        self.assertEqual(site.asked, [])

    def test_internal_address_check_looks_inside_ipv6(self):
        found = [{"host": "::ffff:10.0.0.5"}, {"host": "64:ff9b::7f00:1"}, {"host": "2002:7f00:1::"}, {"host": "::ffff:8.8.8.8"}]
        self.assertEqual([item["host"] for item in public_addresses(found, "x")], ["::ffff:8.8.8.8"])

    def test_ip_literal_inside_is_refused_without_connecting(self):
        """主機寫成 IP 時連線不經 DNS、`public_only_session` 擋不到，所以預設的檢查先擋。"""
        site = _Site({})
        got = asyncio.run(safe_fetch.fetch(site, "http://192.168.3.2/x.png", max_bytes=1000, timeout=5))
        self.assertEqual((got.data, got.kind), (None, "refused"))
        self.assertEqual(site.asked, [])


class PublicAddressesTest(unittest.TestCase):
    def test_only_public_addresses_are_kept(self):
        found = [{"host": "10.0.0.5"}, {"host": "8.8.8.8"}, {"host": "2606:4700:4700::1111"}, {"host": "192.168.3.2"}]
        self.assertEqual([item["host"] for item in public_addresses(found, "x")], ["8.8.8.8", "2606:4700:4700::1111"])

    def test_nothing_public_is_an_error(self):
        inside = ["127.0.0.1", "10.1.2.3", "172.18.0.6", "192.168.56.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
                  "::1", "fc00::1", "fe80::1%eth0", "::ffff:127.0.0.1", "不是位址"]
        with self.assertRaises(InternalAddressError):
            public_addresses([{"host": host} for host in inside], "x")


class _Session:
    """代理的網址回 `proxy` 那一頁、其他回 `original`；記下問過哪些網址。"""

    def __init__(self, proxy=None, original=None):
        self.pages = {"proxy": proxy or _Resp(404), "original": original or _Resp(404)}
        self.asked = []

    def get(self, url, *, allow_redirects=True, timeout=None, headers=None):
        self.asked.append(url)
        return self.pages["proxy" if url.startswith("https://media.") else "original"]


def _fetch(session, image, **kwargs):
    return asyncio.run(fetch_for_vision(session, image, **kwargs))


class _Stream:
    def __init__(self, body, chunk=64):
        self.body, self.chunk, self.read_bytes = body, chunk, 0

    async def iter_chunked(self, n):
        for start in range(0, len(self.body), self.chunk):
            piece = self.body[start:start + self.chunk]
            self.read_bytes += len(piece)
            yield piece


class _Page:
    """`safe_fetch.fetch` 看到的一個回應：狀態、轉址目標、格式、宣告的大小、分段讀的內容。"""

    def __init__(self, status=200, body=b"", location=None, content_length=None, error=None, content_type=None):
        self.status, self.content_length, self.error = status, content_length, error
        self.headers = {"Location": location} if location else {}
        if content_type:
            self.headers["Content-Type"] = content_type
        self.content = _Stream(body)

    async def __aenter__(self):
        if self.error is not None:
            raise self.error
        return self

    async def __aexit__(self, *exc):
        return False


class _Site:
    """照網址回 `_Page`（沒列的回 404）；記下連過哪些網址、有沒有關掉自動轉址、時限怎麼設。"""

    def __init__(self, pages):
        self.pages, self.asked = pages, []

    def get(self, url, *, allow_redirects=True, timeout=None, headers=None):
        self.asked.append(url)
        self.options = (allow_redirects, timeout)
        return self.pages.get(url) or _Page(404)


A, B = "https://truth.bahamut.com.tw/s01/a.JPG", "https://truth.bahamut.com.tw/s01/b.JPG"


def _allowed(url):
    return urlsplit(url).hostname in ("truth.bahamut.com.tw", "i.imgur.com")


def _download(site, url, **kwargs):
    options = dict(allowed=_allowed, max_bytes=1000, timeout=20, connect_timeout=5)
    options.update(kwargs)
    return asyncio.run(safe_fetch.fetch(site, url, **options))


#: 讀圖那邊的假回應和這裡是同一種（`fetch_for_vision` 也走 `safe_fetch.fetch`）
_Resp = _Page


def _decoded(b64):
    return Image.open(BytesIO(base64.b64decode(b64)))


def _png_of(size):
    buf = BytesIO()
    Image.new("RGB", size, (30, 120, 200)).save(buf, format="PNG")
    return buf.getvalue()


@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class FetchForVisionTests(unittest.TestCase):
    def test_the_proxy_comes_first_and_the_original_is_left_alone(self):
        session = _Session(proxy=_Resp(body=_png()), original=_Resp(body=_png()))
        got = _fetch(session, _image(width=64, height=64))
        self.assertEqual(len(got.frames), 1)
        self.assertEqual(len(session.asked), 1)
        self.assertTrue(session.asked[0].startswith(PROXY))

    def test_falls_back_to_the_original_when_the_proxy_does_not_work(self):
        cases = {
            "404": _Resp(404),
            "逾時": _Resp(error=asyncio.TimeoutError()),
            "下載下來太大": _Resp(body=b"x" * (MAX_FETCH_BYTES + 1)),
            "宣告的大小太大": _Resp(content_length=MAX_FETCH_BYTES + 1, body=_png()),
            "解不開": _Resp(body=b"not an image"),
        }
        for name, proxy in cases.items():
            with self.subTest(name):
                session = _Session(proxy=proxy, original=_Resp(body=_png()))
                got = _fetch(session, _image())
                self.assertEqual(len(got.frames), 1)
                self.assertEqual(session.asked[-1], ORIGINAL)

    def test_the_limit_is_10mb_for_both(self):
        self.assertEqual(MAX_FETCH_BYTES, 10 * 1024 * 1024)
        got = _fetch(_Session(proxy=_Resp(content_length=6 * 1024 * 1024, body=_png())), _image())
        self.assertEqual(len(got.frames), 1, "原本 5 MB 的上限會擋掉這張")

    def test_nothing_when_both_fail_with_a_log_line_and_whether_it_was_too_big(self):
        session = _Session(proxy=_Resp(404), original=_Resp(content_length=11 * 1024 * 1024))
        with self.assertLogs(vision_image.logger, "INFO") as logs:
            got = _fetch(session, _image())
        self.assertEqual(got.frames, [])
        self.assertTrue(got.too_big)
        self.assertIn("404", "\n".join(logs.output))
        got = _fetch(_Session(proxy=_Resp(404), original=_Resp(500)), _image())
        self.assertEqual((got.frames, got.too_big), ([], False))

    def test_animated_becomes_up_to_four_png_frames_512_on_the_long_side(self):
        colours = [(220, 20, 20), (20, 220, 20), (20, 20, 220), (220, 220, 20), (20, 220, 220), (220, 20, 220)]
        session = _Session(proxy=_Resp(body=_gif(colours, size=(800, 600))))
        got = _fetch(session, _image(animated=True))
        self.assertTrue(2 <= len(got.frames) <= 4, len(got.frames))
        for frame in got.frames:
            with _decoded(frame) as im:
                self.assertEqual((im.format, im.size), ("PNG", (512, 384)))
        self.assertLessEqual(len(_fetch(session, _image(animated=True), max_frames=2).frames), 2)

    def test_static_becomes_one_jpeg_1280_on_the_long_side(self):
        got = _fetch(_Session(proxy=_Resp(body=_png_of((2000, 3000)))), _image())
        self.assertEqual(len(got.frames), 1)
        with _decoded(got.frames[0]) as im:
            self.assertEqual((im.format, im.size), ("JPEG", (853, 1280)))

    def test_decoding_runs_off_the_event_loop(self):
        threads = []
        real = vision_image.vision_frames

        def spy(*args, **kwargs):
            threads.append(threading.current_thread() is threading.main_thread())
            return real(*args, **kwargs)

        with mock.patch.object(vision_image, "vision_frames", spy):
            got = _fetch(_Session(proxy=_Resp(body=_png())), _image())
        self.assertEqual(len(got.frames), 1)
        self.assertEqual(threads, [False], "拆幀、轉檔要丟到執行緒，不卡音樂與 Discord 連線")


def _clip_image():
    return RemoteImage(CONVERT_PROXY, CONVERT, 476, 480, True, video=MP4)


@unittest.skipUnless(HAS_PIL, "需要 Pillow")
class TweetGifFetchTests(unittest.TestCase):
    """推特 GIF 的轉檔網址只抓那支 mp4，交給影片挑幀；拆幀換成假的（記下收到的片、參數、暫存在哪）。"""

    def setUp(self):
        self.calls = []
        self.frames = [_png_of((600, 900)), _png_of((600, 900)), _png_of((600, 900))]
        self.error = None

        async def key_frames(path, max_frames, **kwargs):
            self.calls.append((Path(path).read_bytes(), max_frames, kwargs, Path(path).parent))
            if self.error is not None:
                raise self.error
            return list(self.frames)[:max_frames]

        patcher = mock.patch.object(vision_image, "video_key_frames", key_frames)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_the_mp4_is_fetched_and_its_frames_come_back_as_a_moving_picture(self):
        site = _Site({MP4: _Page(body=b"MP4")})
        got = _fetch(site, _clip_image())
        self.assertEqual([MP4], site.asked, "代理與轉檔網址都不抓")
        self.assertEqual([base64.b64encode(frame).decode("ascii") for frame in self.frames], got.frames)
        data, max_frames, kwargs, folder = self.calls[0]
        self.assertEqual((b"MP4", 4), (data, max_frames))
        self.assertEqual({"max_side": 512, "keyframes_only": False, "input_format": "mp4"},
                         {key: kwargs[key] for key in ("max_side", "keyframes_only", "input_format")},
                         "照動圖的規格、每一格都解、照 mp4 讀")
        self.assertFalse(folder.exists(), "暫存的片拆完就刪")
        self.assertEqual(2, len(_fetch(_Site({MP4: _Page(body=b"MP4")}), _clip_image(), max_frames=2).frames))

    def test_nothing_comes_back_when_it_cannot_be_fetched_or_split(self):
        cases = {
            "宣告的大小太大": ({MP4: _Page(content_length=MAX_FETCH_BYTES + 1, body=b"MP4")}, None, [], True),
            "下載下來太大": ({MP4: _Page(body=b"x" * (MAX_FETCH_BYTES + 1))}, None, [], True),
            "403": ({MP4: _Page(403)}, None, [], False),
            "轉址到別處": ({MP4: _Page(302, location="https://evil.example/a.mp4")}, None, [], False),
            "拆不出幀": ({MP4: _Page(body=b"MP4")}, None, None, False),
            "ffmpeg 叫不起來": ({MP4: _Page(body=b"MP4")}, FileNotFoundError("ffmpeg"), None, False),
            "拆的時候出了別的錯": ({MP4: _Page(body=b"MP4")}, RuntimeError("壞掉"), None, False),
        }
        for name, (pages, error, frames, too_big) in cases.items():
            with self.subTest(name):
                self.calls.clear()
                self.error = error
                self.frames = frames if frames is not None else []
                site = _Site(pages)
                with self.assertLogs(vision_image.logger, "INFO") as logs:
                    got = _fetch(site, _clip_image())
                self.assertEqual(([], too_big), (got.frames, got.too_big))
                self.assertEqual([MP4], site.asked)
                self.assertIn("推特 GIF 影片", "\n".join(logs.output))
                if frames == []:
                    self.assertEqual([], self.calls, "沒抓到就不拆")
                else:
                    self.assertFalse(self.calls[0][3].exists(), "拆壞了也要刪暫存的片")

    def test_a_redirect_to_another_tweet_gif_mp4_is_followed(self):
        other = "https://video.twimg.com/tweet_video/OTHER.mp4"
        site = _Site({MP4: _Page(302, location=other), other: _Page(body=b"MP4")})
        self.assertEqual(3, len(_fetch(site, _clip_image()).frames))
        self.assertEqual([MP4, other], site.asked)

    def test_cancelling_right_when_the_folder_is_made_leaves_nothing(self):
        made = _cancelled_while_making_the_folder(lambda: vision_image._clip_frames(b"MP4", 4, timeout=20))
        self.assertEqual(1, len(made))
        self.assertFalse(made[0].exists(), "取消了也要刪暫存的片")


@unittest.skipUnless(shutil.which("ffmpeg") and HAS_PIL, "需要 ffmpeg 與 Pillow")
class TweetGifClipTests(unittest.TestCase):
    """真的用 ffmpeg 拆：只有一個關鍵畫格的片（推特 GIF 就是這樣）也拆得出好幾幀、看得到最後一段，直的片長邊也是 512。"""

    def test_a_single_keyframe_clip_becomes_several_moving_frames(self):
        with tempfile.TemporaryDirectory(prefix="vision_clip_test_") as folder:
            clip = Path(folder) / "clip.mp4"
            _make_clip(clip, size="360x1280")
            data = clip.read_bytes()
        got = _fetch(_Site({MP4: _Page(body=data)}), _clip_image())
        shades = [_decoded(frame).convert("L").getpixel((5, 5)) for frame in got.frames]
        self.assertTrue(3 <= len(shades) <= 4, shades)
        self.assertTrue(any(abs(v - 0xb0) < 25 for v in shades), f"最後一段要看得到：{shades}")
        for frame in got.frames:
            with _decoded(frame) as im:
                self.assertEqual((im.format, im.size), ("PNG", (144, 512)))


def _pic_msg(mid, *names):
    """貼了這幾個附件的訊息（網址記著是哪一則的第幾張）。"""
    return SimpleNamespace(id=mid, attachments=[
        SimpleNamespace(filename=name, url=f"att://{mid}/{index}", proxy_url=None) for index, name in enumerate(names)])


class PictureBudgetTests(unittest.TestCase):
    def test_animated_pictures_take_up_to_four_frames_while_there_is_room(self):
        budget = vision_image.PictureBudget(pictures=3, animated=1, frames=9)
        gif = RemoteImage(None, "u.gif", animated=True)
        self.assertEqual(4, budget.frames_for(gif))
        budget.take(["1", "2", "3", "4"])
        self.assertEqual(0, budget.frames_for(gif), "動圖的名額用完，標了會動的不收")
        self.assertEqual(1, budget.frames_for(RemoteImage(None, "u.png")), "沒標的照靜態圖收一幀")

    def test_full_when_pictures_or_frames_run_out(self):
        budget = vision_image.PictureBudget(pictures=1, animated=1, frames=9)
        budget.take(["1"])
        self.assertTrue(budget.full)
        budget = vision_image.PictureBudget(pictures=3, animated=1, frames=2)
        self.assertEqual(2, budget.frames_for(RemoteImage(None, "u.png")), "幀數只剩兩張時動圖最多拆兩幀")
        budget.take(["1", "2"])
        self.assertTrue(budget.full)


class _FakeFetching(unittest.TestCase):
    """抓圖與連線都換成假的：`frames` 是網址 → 抓到的幀（沒列的抓不到）、`too_big` 是抓不到的原因是太大的網址；
    `fetched` 記抓過哪些網址、幾幀，`sessions` 記開過的連線。"""

    def setUp(self):
        self.fetched = []
        self.sessions = []
        self.frames = {}
        self.too_big = set()

        class Session:
            closed = False

            async def close(session):
                session.closed = True

        def open_session():
            self.sessions.append(Session())
            return self.sessions[-1]

        for name, fake in (("public_only_session", open_session), ("fetch_for_vision", self._fetch)):
            patcher = mock.patch.object(vision_image, name, fake)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _fetch(self, session, image, *, max_frames=4, **kwargs):
        self.fetched.append((image.url, max_frames))
        return vision_image.VisionFetch(list(self.frames.get(image.url, []))[:max_frames],
                                        too_big=image.url in self.too_big)


class CollectPicturesTests(_FakeFetching):
    def collect(self, budget, sources):
        """出處直接放在收圖表上收 → 收到的圖。"""
        got = vision_image.Gathered(budget)
        asyncio.run(vision_image.gather_pictures(got, sources))
        return got.pictures

    def test_sources_are_taken_in_order_and_misses_are_counted_on_their_source(self):
        first = vision_image.PictureSource("甲", "own", vision_image.ATTACHED,
                                           remote=[RemoteImage(None, "a"), RemoteImage(None, "gone")])
        second = vision_image.PictureSource("乙", "other", vision_image.ATTACHED, remote=[RemoteImage(None, "big")],
                                            clue="線索")
        self.frames = {"a": ["A"]}
        self.too_big = {"big"}
        got = self.collect(vision_image.PictureBudget(3, 1, 9), [first, second])
        self.assertEqual([(["A"], "甲", "own", "attached", "")], [(p.frames, p.source, p.role, p.kind, p.clue) for p in got])
        self.assertEqual((1, False), (first.missed, first.too_big))
        self.assertEqual((1, True), (second.missed, second.too_big), "太大的另外標，/askai 照它回發問的人")
        self.assertEqual(1, len(self.sessions))
        self.assertTrue(self.sessions[0].closed, "收完就關連線")

    def test_pictures_in_hand_count_one_each_and_collecting_stops_when_full(self):
        self.frames = {"a": ["A1", "A2", "A3", "A4"], "b": ["B"]}
        sources = [vision_image.PictureSource("甲", "own", vision_image.ATTACHED, remote=[RemoteImage(None, "a")]),
                   vision_image.PictureSource("甲", "own", vision_image.EMBEDDED, ready=["X", "Y", "Z"]),
                   vision_image.PictureSource("乙", "other", vision_image.ATTACHED, remote=[RemoteImage(None, "b")])]
        got = self.collect(vision_image.PictureBudget(3, 1, 9), sources)
        self.assertEqual([["A1", "A2", "A3", "A4"], ["X"], ["Y"]], [p.frames for p in got])
        self.assertEqual(["A1", "A2", "A3", "A4", "X", "Y"], vision_image.picture_frames(got))
        self.assertEqual([("a", 4)], self.fetched, "滿了之後的不抓")
        self.assertEqual(0, sources[2].missed, "沒抓的不算沒抓到")

    def test_fetching_stops_after_the_allowed_misses(self):
        """抓不到的到了 `misses` 就不再抓（一張抓不到最久要等兩個網址的逾時）；之後收得下的算沒抓到（呼叫端要跟模型講
        那則有圖沒看到），動圖名額用完的照舊不算；已經在手上的照收。"""
        self.frames = {"ok": ["OK"], "late": ["L"]}
        first = vision_image.PictureSource("甲", "own", vision_image.ATTACHED,
                                           remote=[RemoteImage(None, "gone1"), RemoteImage(None, "ok"),
                                                   RemoteImage(None, "gone2")])
        later = vision_image.PictureSource("乙", "other", vision_image.ATTACHED, remote=[RemoteImage(None, "late")])
        moving = vision_image.PictureSource("丙", "other", vision_image.ATTACHED,
                                            remote=[RemoteImage(None, "m.gif", animated=True)])
        ready = vision_image.PictureSource(None, "question", vision_image.EMBEDDED, ready=["X"])
        got = self.collect(vision_image.PictureBudget(3, 0, 9, misses=2), [first, later, moving, ready])
        self.assertEqual(["gone1", "ok", "gone2"], [url for url, _frames in self.fetched])
        self.assertEqual([["OK"], ["X"]], [p.frames for p in got])
        self.assertEqual((2, 1, 0), (first.missed, later.missed, moving.missed))
        unlimited = vision_image.PictureBudget(3, 0, 9)
        for _ in range(5):
            unlimited.missed()
        self.assertFalse(unlimited.gave_up, "沒給上限就照舊一直抓")

    def test_no_connection_is_opened_when_there_is_nothing_to_fetch(self):
        got = self.collect(vision_image.PictureBudget(3, 1, 9),
                           [vision_image.PictureSource(None, "question", vision_image.EMBEDDED, ready=["X"])])
        self.assertEqual(1, len(got))
        self.assertEqual([], self.sessions)

    def test_the_fetch_is_looked_up_when_collecting(self):
        """叫的是這個模組當下的 `fetch_for_vision`：收圖之前才換掉的也換得到，測試不會漏抓真的網路。"""
        async def other(session, image, *, max_frames=4, **kwargs):
            return vision_image.VisionFetch(["B"])

        with mock.patch.object(vision_image, "fetch_for_vision", other):
            got = self.collect(vision_image.PictureBudget(3, 1, 9),
                               [vision_image.PictureSource("甲", "own", vision_image.ATTACHED,
                                                           remote=[RemoteImage(None, "a")])])
        self.assertEqual([["B"]], [p.frames for p in got])


_T0 = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def _post(mid, *names, by=1, minute=0, content="", embeds=(), bot=False):
    """`by` 在 `_T0` 之後第 `minute` 分鐘貼的訊息，附件同 `_pic_msg`（網址 `att://則/第幾張`）。"""
    msg = _pic_msg(mid, *names)
    msg.author = SimpleNamespace(id=by, bot=bot)
    msg.created_at = _T0 + timedelta(minutes=minute)
    msg.content = content
    msg.embeds = list(embeds)
    msg.reference = None
    return msg


def _embed(thumb, url=None):
    """連結預覽：縮圖網址是 `thumb`；`url` 給 X 的網址就是 X 的預覽。"""
    return SimpleNamespace(url=url, title=None, description=None, image=None,
                           thumbnail=SimpleNamespace(url=thumb, proxy_url=None))


GIF_URL = "https://cdn.discordapp.com/attachments/1/2/cat.gif"
GIF_THUMB = "https://media.discordapp.net/attachments/1/2/cat.gif?ex=1&is=2&hm=3&"


def _linked(thumb=GIF_THUMB, *, kind="image", url=GIF_URL, content_type="image/gif", animated=True):
    """貼成網址的圖：Discord 把貼上的網址（`url`）直接顯示成那張圖的嵌入，縮圖網址是 `thumb`。"""
    return SimpleNamespace(type=kind, url=url, title=None, description=None, image=None,
                           thumbnail=SimpleNamespace(url=thumb, proxy_url=None, width=None, height=None,
                                                     content_type=content_type,
                                                     flags=SimpleNamespace(animated=animated)))


class PictureTableTests(_FakeFetching):
    """收圖表（`gather_pictures`）與挑哪幾則（`own_run`、`posts_by`）。"""

    def gather(self, table, budget=None):
        got = vision_image.Gathered(budget or vision_image.PictureBudget(9, 0, 20))
        asyncio.run(vision_image.gather_pictures(got, table))
        return got

    def _all_found(self, *mids):
        self.frames = {f"att://{mid}/0": [f"P{mid}"] for mid in mids}

    def test_sources_and_groups_are_taken_in_table_order(self):
        self._all_found(1, 2)
        self.frames["opt"] = ["O"]
        table = [vision_image.PictureSource(None, "option", vision_image.ATTACHED, remote=[RemoteImage(None, "opt")]),
                 None,
                 vision_image.PictureGroup("group", [_post(1, "a.png"), _post(2, "b.png")]),
                 vision_image.PictureSource(_post(3), "embedded", vision_image.EMBEDDED, ready=["E"])]
        got = self.gather(table)
        self.assertEqual([("option", "O"), ("group", "P1"), ("group", "P2"), ("embedded", "E")],
                         [(p.role, p.frames[0]) for p in got.pictures])
        self.assertEqual(["option", "group", "group", "embedded"], [s.role for s in got.sources])

    def test_an_attached_group_takes_spoilers_only_if_asked_and_empty_sources_are_not_kept(self):
        self.frames = {"att://1/0": ["S1"], "att://2/0": ["B"], "att://2/1": ["C"]}
        spoiler_only, mixed, no_picture = _post(1, "SPOILER_a.png"), _post(2, "b.png", "SPOILER_c.png"), _post(3, "a.txt")
        got = self.gather([vision_image.PictureGroup("public", [spoiler_only, mixed, no_picture], spoilers=False),
                           vision_image.PictureSource(_post(4), "direct", vision_image.ATTACHED)])
        self.assertEqual(["B"], vision_image.picture_frames(got.pictures), "回答公開的那組不收標成暴雷的")
        self.assertEqual([2], [s.message.id for s in got.sources], "沒圖的、圖都被濾掉的、表上空的出處都不進 sources")
        got = self.gather([vision_image.PictureGroup("any", [spoiler_only, mixed])])
        self.assertEqual(["S1", "B", "C"], vision_image.picture_frames(got.pictures))

    def test_a_preview_group_follows_its_limit_and_tweet_choice(self):
        self.frames = {"t1": ["T1"], "t2": ["T2"], "t3": ["T3"]}
        linked = _post(1, content="看這個",
                       embeds=[_embed("t1", url="https://x.com/a/status/1"), _embed("t2"), _embed("t3")])

        def previews(**options):
            got = self.gather([vision_image.PictureGroup("preview", [linked], kind=vision_image.PREVIEW, **options)])
            self.assertEqual({vision_image.PREVIEW}, {p.kind for p in got.pictures})
            return vision_image.picture_frames(got.pictures)

        self.assertEqual(["T1", "T2"], previews(previews=2, skip_tweets=False))
        self.assertEqual(["T2", "T3"], previews(previews=2, skip_tweets=True))
        self.assertEqual(["T2"], previews(previews=1, skip_tweets=True))
        spoiled = _post(2, content="||雷||", embeds=[_embed("t2")])
        got = self.gather([vision_image.PictureGroup("preview", [spoiled], kind=vision_image.PREVIEW, previews=2,
                                                     skip_tweets=False)])
        self.assertEqual(([], []), (got.pictures, got.sources), "有暴雷的那則不給預覽")
        for options in ({"skip_tweets": False}, {"previews": 2}):
            with self.subTest(options), self.assertRaises(ValueError):
                vision_image.PictureGroup("preview", [], kind=vision_image.PREVIEW, **options)
        with self.assertRaises(ValueError):
            vision_image.PictureGroup("embedded", [], kind=vision_image.EMBEDDED)

    def test_the_same_message_and_kind_is_taken_once(self):
        self.frames = {"att://1/0": ["A1"], "t1": ["T1"], "att://2/0": ["S2"], "x": ["X"]}
        both = _post(1, "a.png", content="https://example.com", embeds=[_embed("t1")])
        spoiler_only = _post(2, "SPOILER_b.png")
        got = self.gather([vision_image.PictureGroup("first", [both]),
                           vision_image.PictureGroup("again", [both]),
                           vision_image.PictureGroup("preview", [both], kind=vision_image.PREVIEW, previews=1,
                                                     skip_tweets=True),
                           vision_image.PictureGroup("public", [spoiler_only], spoilers=False),
                           vision_image.PictureGroup("any", [spoiler_only])])
        taken = [("first", "attached", 1), ("preview", "preview", 1), ("any", "attached", 2)]
        self.assertEqual(taken, [(p.role, p.kind, p.source.id) for p in got.pictures],
                         "貼圖與預覽各收一次；被不收暴雷的那組濾成空的，後面收暴雷的那組照樣收得到")
        self.assertEqual(["first", "preview", "any"], [s.role for s in got.sources])
        asyncio.run(vision_image.gather_pictures(got, [vision_image.attached_source(both, "later"),
                                                       vision_image.PictureGroup("later", [spoiler_only])]))
        self.assertEqual(taken, [(p.role, p.kind, p.source.id) for p in got.pictures], "同一份分兩次收照樣跳過")
        self.assertEqual(3, len(got.sources))
        got = self.gather([vision_image.PictureSource("甲", "a", vision_image.ATTACHED, remote=[RemoteImage(None, "x")]),
                           vision_image.PictureSource("甲", "b", vision_image.ATTACHED, remote=[RemoteImage(None, "x")])])
        self.assertEqual(["a", "b"], [p.role for p in got.pictures], "沒有 id 的不記")

    def test_a_full_budget_stops_the_table(self):
        self._all_found(1, 2, 3, 5)
        calls = []

        def later(got):
            calls.append(got)
            return [_post(5, "e.png")]

        # 直接放的出處夾在兩組中間：放在表尾的話，前面那組一看收滿就結束整張表，碰不到它
        got = self.gather([vision_image.PictureGroup("first", [_post(1, "a.png"), _post(2, "b.png")]),
                           vision_image.attached_source(_post(9, "z.png"), "after"),
                           vision_image.PictureGroup("later", later)],
                          budget=vision_image.PictureBudget(1, 0, 9))
        self.assertEqual(["P1"], vision_image.picture_frames(got.pictures))
        self.assertEqual([1], [s.message.id for s in got.sources],
                         "組裡收滿之後的那幾則不再包，表上後面直接放的出處也不處理")
        self.assertEqual([], calls, "收滿了後面那組的函式不叫")

        read, closed = [], []

        async def chain(_got):
            try:
                for mid in (1, 2, 3):
                    read.append(mid)
                    yield _post(mid, "a.png")
            finally:
                closed.append(mid)

        async def run():
            got = vision_image.Gathered(vision_image.PictureBudget(2, 0, 9))
            await vision_image.gather_pictures(got, [vision_image.PictureGroup("chain", chain)])
            return got, list(closed)

        got, closed_when_done = asyncio.run(run())
        self.assertEqual(["P1", "P2"], vision_image.picture_frames(got.pictures))
        self.assertEqual([1, 2], read, "收滿就不再往回讀下一則")
        self.assertEqual([2], closed_when_done, "收完當下就關掉，不等垃圾回收")

    def test_a_group_function_sees_what_was_gathered(self):
        self._all_found(1, 2, 3)

        def pick(got):
            seen.append(got)
            return [_post(3, "c.png")] if any(s.role == "own" for s in got.sources) else [_post(2, "b.png")]

        async def pick_later(got):
            return pick(got)

        async def stream(got):
            for message in pick(got):
                yield message

        for shape in (pick, pick_later, stream):
            for own, expected in ((_post(1, "a.png"), [1, 3]), (_post(1, "a.txt"), [2])):
                with self.subTest(shape=shape.__name__, expected=expected):
                    seen = []
                    got = self.gather([vision_image.PictureGroup("own", [own]),
                                       vision_image.PictureGroup("then", shape)])
                    self.assertEqual(1, len(seen))
                    self.assertIs(got, seen[0])
                    self.assertEqual(expected, [p.source.id for p in got.pictures])

    def test_sources_given_in_a_group_keep_their_role_and_clue(self):
        self._all_found(1, 2)
        got = self.gather([vision_image.PictureGroup("chain", [
            vision_image.attached_source(_post(1, "a.png"), "seen", clue="你那句就是看了這張講的"), _post(2, "b.png")])])
        self.assertEqual([("seen", "你那句就是看了這張講的"), ("chain", "")], [(p.role, p.clue) for p in got.pictures])

    def test_misses_and_too_big_stay_on_the_sources_and_the_miss_limit_spans_groups(self):
        self.frames = {"att://3/0": ["P3"]}
        self.too_big = {"att://2/0"}
        calls = []

        def later(got):
            calls.append(got)
            return []

        got = self.gather([vision_image.PictureGroup("a", [_post(1, "a.png")]),
                           vision_image.PictureGroup("b", [_post(2, "b.png"), _post(3, "c.png")]),
                           vision_image.PictureGroup("c", later)], budget=vision_image.PictureBudget(3, 0, 9, misses=2))
        self.assertEqual(["att://1/0", "att://2/0"], [url for url, _frames in self.fetched],
                         "抓不到兩張之後，下一組的也不抓")
        self.assertEqual([(1, 1, False), (2, 1, True), (3, 1, False)],
                         [(s.message.id, s.missed, s.too_big) for s in got.sources], "沒去抓的那張也算沒抓到、不算太大")
        self.assertEqual([], got.pictures)
        self.assertEqual(1, len(calls), "收滿只看張數與幀數：抓不到的次數用完，後面的組照叫")

    def test_one_connection_at_most_and_it_is_closed(self):
        self._all_found(1, 2, 3, 5)
        got = self.gather([vision_image.PictureGroup("a", [_post(1, "a.png")]),
                           vision_image.attached_source(_post(2, "b.png"), "b"),
                           vision_image.PictureGroup("c", lambda _got: [_post(3, "c.png")])])
        self.assertEqual(3, len(got.pictures))
        self.assertEqual(1, len(self.sessions))
        self.assertTrue(self.sessions[0].closed)
        self.gather([vision_image.PictureSource(None, "question", vision_image.EMBEDDED, ready=["X"]),
                     vision_image.PictureGroup("a", [_post(4, "a.txt")])])
        self.assertEqual(1, len(self.sessions), "沒有要抓的不開連線")

        async def broken(_got):
            raise RuntimeError("讀不到 Discord")

        with self.assertRaises(RuntimeError):
            self.gather([vision_image.PictureGroup("a", [_post(5, "e.png")]), vision_image.PictureGroup("b", broken)])
        self.assertEqual(2, len(self.sessions))
        self.assertTrue(self.sessions[1].closed, "出錯照樣往外丟、連線照樣關")

    def test_own_run_stops_at_someone_else_or_too_old(self):
        first, other, older, newer = _post(1, by=1, minute=1), _post(2, by=2, minute=2), \
            _post(3, by=1, minute=3), _post(5, by=1, minute=5)
        repost = _post(4, by=99, bot=True, minute=4, content="https://fixupx.com/a/status/1")
        repost.reference = SimpleNamespace(message_id=3, resolved=older)
        newest_first = [newer, repost, older, other, first]
        self.assertEqual([5, 4, 3], [m.id for m in vision_image.own_run(newest_first, 1, since=_T0)],
                         "bot 替他轉的連結不切斷；碰到別人就停")
        self.assertEqual([5, 4, 3], [m.id for m in vision_image.own_run(newest_first, "1", since=_T0)], "id 照字串比")
        self.assertEqual([5, 4], [m.id for m in vision_image.own_run(newest_first, 1,
                                                                     since=_T0 + timedelta(minutes=3, seconds=30))],
                         "比時限早的就停")
        self.assertEqual([], vision_image.own_run(newest_first, 2, since=_T0), "最新那則不是他的就沒有")
        repost.reference.resolved = None
        self.assertEqual([5], [m.id for m in vision_image.own_run(newest_first, 1, since=_T0)],
                         "沒附上原訊息的轉貼照 bot 算")

    def test_posts_by_keeps_those_people_in_order(self):
        first, other, older, newer = _post(1, by=1, minute=1), _post(2, by=2, minute=2), \
            _post(3, by=3, minute=3), _post(5, by=1, minute=5)
        repost = _post(4, by=99, bot=True, minute=4, content="https://fixupx.com/a/status/1")
        repost.reference = SimpleNamespace(message_id=3, resolved=older)
        newest_first = [newer, repost, older, other, first]
        self.assertEqual([5, 1], [m.id for m in vision_image.posts_by(newest_first, [1])])
        self.assertEqual([4, 3, 2], [m.id for m in vision_image.posts_by(newest_first, ["3", 2])],
                         "轉貼算原貼者的；id 照字串比")
        self.assertEqual([5, 4, 3, 2], [m.id for m in vision_image.posts_by(newest_first, [1, 2, 3],
                                                                             since=_T0 + timedelta(minutes=2))])

    def test_attached_source(self):
        msg = _post(1, "a.png", "SPOILER_b.png")
        source = vision_image.attached_source(msg, "seen", clue="線索")
        self.assertEqual((msg, "seen", vision_image.ATTACHED, ["att://1/0", "att://1/1"], "線索"),
                         (source.message, source.role, source.kind, [i.url for i in source.remote], source.clue))
        self.assertEqual(["att://1/0"], [i.url for i in vision_image.attached_source(msg, "r", spoilers=False).remote])


class PictureNotesTests(unittest.TestCase):
    def test_attachments_that_are_pictures(self):
        msg = _pic_msg(1, "a.PNG", "b.pdf", "c.gif")
        msg.attachments.append(SimpleNamespace(filename="d.jpg", url=None, proxy_url=None))
        self.assertEqual(["a.PNG", "c.gif", "d.jpg"], [a.filename for a in vision_image.vision_attachments(msg)])
        self.assertEqual(["att://1/0", "att://1/2"], [i.url for i in vision_image.attached_images(msg)],
                         "沒有網址的抓不了")
        self.assertEqual([], vision_image.vision_attachments(SimpleNamespace()))

    def test_spoiler_pictures_can_be_left_out(self):
        msg = _pic_msg(1, "a.png", "SPOILER_b.png", "c.png")
        msg.attachments[2].flags = SimpleNamespace(spoiler=True)
        self.assertEqual(["att://1/0", "att://1/1", "att://1/2"], [i.url for i in vision_image.attached_images(msg)])
        self.assertEqual(["att://1/0"], [i.url for i in vision_image.attached_images(msg, spoilers=False)],
                         "檔名開頭或附件旗標標成暴雷的都不給")

    def test_the_list_numbers_pictures_by_the_frames_sent(self):
        pics = [vision_image.Picture(["1"], None, "r", "attached"), vision_image.Picture(["1", "2", "3", "4"], None, "r",
                                                                                         "attached"),
                vision_image.Picture(["1"], None, "r", "embedded")]
        lines = vision_image.picture_list(pics, lambda position, pic: f"位置{position}")
        self.assertEqual(["這次附了 6 張圖，照順序：", "・第 1 張：位置0", "・第 2～5 張：位置1", "・第 6 張：位置2"], lines)
        self.assertEqual([], vision_image.picture_list([], lambda position, pic: ""))

    def test_a_message_with_more_pictures_than_were_sent_says_so_on_its_last_one(self):
        msg = _pic_msg(1, "a.png", "b.png", "c.png")
        pics = [vision_image.Picture(["A"], msg, "r", "attached"), vision_image.Picture(["B"], msg, "r", "attached"),
                vision_image.Picture(["P"], msg, "r", "preview")]
        self.assertEqual("", vision_image.partly_attached(pics, 0), "不是那則最後一張附上的")
        self.assertEqual("那則貼了 3 張，這次只附 2 張", vision_image.partly_attached(pics, 1))
        self.assertEqual("", vision_image.partly_attached(pics, 2), "預覽的圖不算")
        whole = [vision_image.Picture(["A"], _pic_msg(2, "a.png"), "r", "attached"),
                 vision_image.Picture(["Q"], None, "question", "embedded")]
        self.assertEqual(["", ""], [vision_image.partly_attached(whole, i) for i in range(2)])

    def test_unseen_are_the_messages_with_pictures_none_attached(self):
        seen, unseen, plain = _pic_msg(1, "a.png"), _pic_msg(2, "b.png"), _pic_msg(3, "c.txt")
        pics = [vision_image.Picture(["A"], seen, "r", "attached"), vision_image.Picture(["U"], unseen, "r", "preview"),
                vision_image.Picture(["Q"], None, "question", "embedded")]
        self.assertEqual(["#2"], vision_image.unseen_pictures([("#1", seen), ("#2", unseen), ("#3", plain)], pics),
                         "附的是那則的預覽不算看過它貼的圖")

    def test_missed_note(self):
        self.assertEqual(["", "（這張圖沒抓到）", "（有 2 張圖沒抓到）"],
                         [vision_image.missed_note(n) for n in (0, 1, 2)])


class LinkedPictureTests(_FakeFetching):
    """貼成網址的圖算這則貼的圖：跟附件一起數、一起收，連結預覽讓出來。"""

    def test_picture_embeds_count_and_other_kinds_do_not(self):
        for kind in ("image", "gifv"):
            msg = _post(1, content=GIF_URL, embeds=[_linked(kind=kind)])
            self.assertEqual(1, len(vision_image.posted_pictures(msg)), kind)
            self.assertEqual([GIF_THUMB], [i.url for i in vision_image.attached_images(msg)], kind)
        for kind in ("video", "rich", "article", "link", None):
            embed = _linked(kind=kind)
            if kind is None:
                del embed.type          # 測試的連結預覽沒有種類
            msg = _post(1, content=GIF_URL, embeds=[embed])
            self.assertEqual(([], []), (vision_image.posted_pictures(msg), vision_image.attached_images(msg)), kind)

    def test_each_condition_alone_keeps_a_picture_embed_out(self):
        """其他條件都成立時，只要一條不成立就不算：bot 貼的、整則有暴雷記號、X 貼文的嵌入、嵌入上沒有圖、格式模型看不懂。"""
        def pasted(**changes):
            msg = _post(1, content=changes.pop("content", GIF_URL), bot=changes.pop("bot", False),
                        embeds=[_linked(**changes)])
            return msg

        self.assertEqual(1, len(vision_image.posted_pictures(pasted())), "條件都成立的那則算")
        no_picture = pasted()
        no_picture.embeds[0].thumbnail = SimpleNamespace(url=None, proxy_url=None)
        cases = {"bot 貼的": pasted(bot=True), "暴雷": pasted(content=f"||{GIF_URL}||"),
                 "X 貼文": pasted(url="https://x.com/a/status/1"), "嵌入上沒有圖": no_picture,
                 "格式看不懂": pasted(content_type="image/avif")}
        for name, msg in cases.items():
            with self.subTest(name):
                self.assertFalse(vision_image.is_linked_picture(msg, msg.embeds[0]))
                self.assertEqual(([], []), (vision_image.posted_pictures(msg), vision_image.attached_images(msg)))

    def test_without_a_format_from_discord_it_still_counts(self):
        """GIF 面板（gifv）的縮圖 Discord 沒標格式：照收。標了 jpeg、png、webp 的也收。"""
        for content_type in (None, "image/jpeg", "image/png", "image/webp", "IMAGE/GIF"):
            msg = _post(1, content="https://klipy.com/gifs/cat", embeds=[_linked(
                "https://images-ext-1.discordapp.net/x/cat.webp", kind="gifv", url="https://klipy.com/gifs/cat",
                content_type=content_type, animated=False)])
            self.assertEqual(1, len(vision_image.posted_pictures(msg)), content_type)

    def test_the_text_is_not_compared_with_the_embed(self):
        """Discord 會改寫網址（中文路徑百分比編碼）：不拿訊息文字比對嵌入的網址。"""
        msg = _post(1, content="https://na.cx/貓咪.gif", embeds=[_linked(url="https://na.cx/%E8%B2%93%E5%92%AA.gif")])
        self.assertEqual(1, len(vision_image.posted_pictures(msg)))

    def test_attachments_first_then_pictures_pasted_as_links(self):
        msg = _post(1, "a.png", "b.gif", content=GIF_URL, embeds=[_linked()])
        posted = vision_image.posted_pictures(msg)
        self.assertEqual([msg.attachments[0], msg.attachments[1], msg.embeds[0]], posted)
        self.assertEqual(["att://1/0", "att://1/1", GIF_THUMB], [i.url for i in vision_image.attached_images(msg)])
        self.assertEqual(["a.png", "b.gif"], [a.filename for a in vision_image.vision_attachments(msg)],
                         "只看附件的那一份照舊")

    def test_spoiler_named_links_are_left_out_only_when_spoilers_are(self):
        """檔名 `SPOILER_` 開頭的附件網址被貼成文字：不收暴雷時不收，照樣算貼了圖；一般的網址圖照收。"""
        hidden = _linked("https://media.discordapp.net/attachments/1/2/SPOILER_end.png?ex=1",
                         url="https://cdn.discordapp.com/attachments/1/2/SPOILER_end.png", content_type="image/png",
                         animated=False)
        msg = _post(1, "SPOILER_a.png", content=GIF_URL, embeds=[_linked(), hidden])
        self.assertEqual(3, len(vision_image.posted_pictures(msg)))
        self.assertEqual(["att://1/0", GIF_THUMB, hidden.thumbnail.url],
                         [i.url for i in vision_image.attached_images(msg)])
        self.assertEqual([GIF_THUMB], [i.url for i in vision_image.attached_images(msg, spoilers=False)])

    def test_a_pasted_picture_is_taken_once_as_a_posted_picture(self):
        """同一則的貼的圖與預覽：預覽就是那張圖本身的讓出來，收成貼的圖、只抓一次。"""
        # 拆出一幀的 GIF（幾乎不動）：不佔動圖的名額，預覽那邊沒讓出來的話會再抓一次
        self.frames = {GIF_THUMB: ["G"], "https://i.example/page.jpg": ["PAGE"]}
        msg = _post(1, content=f"{GIF_URL} https://example.com/page",
                    embeds=[_linked(), _embed("https://i.example/page.jpg")])
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [
            vision_image.attached_source(msg, "own"),
            vision_image.PictureGroup("preview", [msg], kind=vision_image.PREVIEW, previews=2, skip_tweets=True)]))
        self.assertEqual([GIF_THUMB, "https://i.example/page.jpg"], [url for url, _frames in self.fetched])
        self.assertEqual([("own", "attached", ["G"]), ("preview", "preview", ["PAGE"])],
                         [(p.role, p.kind, p.frames) for p in got.pictures])

    def test_how_many_a_message_posted_counts_pasted_pictures(self):
        self.frames = {"att://1/0": ["A"], GIF_THUMB: ["G"]}
        msg = _post(1, "a.png", content=GIF_URL, embeds=[_linked()])
        got = vision_image.Gathered(vision_image.PictureBudget(1, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.attached_source(msg, "own")]))
        self.assertEqual("那則貼了 2 張，這次只附 1 張", vision_image.partly_attached(got.pictures, 0))

    def _pasted_again(self, mid, url, thumb):
        return _post(mid, content=url, minute=mid, embeds=[_linked(thumb, url=url, content_type="image/png",
                                                                   animated=False)])

    def test_the_same_pasted_picture_is_fetched_once_a_round(self):
        """同一個網址連貼三則（一則帶簽章參數、一則主機大寫）：抓一次，另外兩則不算額度、不列成沒附；不同的網址各自抓。
        縮圖網址每則都不同（Discord 每次重新簽名），照貼的網址認。"""
        url = "https://cdn.discordapp.com/attachments/1/2/cat.png"
        posts = [self._pasted_again(1, f"{url}?ex=69&is=68&hm=ab", "t1"), self._pasted_again(2, url, "t2"),
                 self._pasted_again(3, "https://CDN.discordapp.com/attachments/1/2/cat.png", "t3"),
                 self._pasted_again(4, "https://cdn.discordapp.com/attachments/1/2/dog.png", "t4")]
        self.frames = {f"t{n}": [f"P{n}"] for n in range(1, 5)}
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", posts)]))
        self.assertEqual(["t1", "t4"], [url for url, _frames in self.fetched])
        self.assertEqual([["P1"], ["P4"]], [p.frames for p in got.pictures])
        self.assertEqual([0, 0, 0, 0], [s.missed for s in got.sources])
        labelled = [(f"#{m.id}", m) for m in posts]
        self.assertEqual([], vision_image.unseen_pictures(labelled, got.pictures), "看過同一張的那幾則不算沒附")
        no_url = _pic_msg(9, "x.png")
        no_url.attachments[0].url = None
        self.assertEqual(["#9"], vision_image.unseen_pictures([("#9", no_url)], got.pictures),
                         "貼了圖卻沒有網址抓的那則照舊算沒附")

    def test_the_same_pasted_picture_that_failed_is_not_tried_again(self):
        url = "https://cdn.discordapp.com/attachments/1/2/cat.png"
        posts = [self._pasted_again(1, url, "t1"), self._pasted_again(2, url, "t2")]
        self.frames = {"t2": ["P2"]}
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", posts)]))
        self.assertEqual(["t1"], [url for url, _frames in self.fetched], "第二次多半也抓不到，不再等一次逾時")
        self.assertEqual([1, 0], [s.missed for s in got.sources])
        self.assertEqual(["#1", "#2"], vision_image.unseen_pictures([("#1", posts[0]), ("#2", posts[1])], got.pictures),
                         "沒抓到的同一張不算看過：兩則都算沒附（沒抓到的那則呼叫端另外講）")

    def test_links_that_differ_in_other_parameters_are_different_pictures(self):
        """只拿掉 Discord 的簽章參數：其他參數不同（`?id=1`、`?id=2`）是兩張圖，各自抓、各自收。"""
        posts = [self._pasted_again(1, "https://img.example/show.php?id=1&ex=1", "t1"),
                 self._pasted_again(2, "https://img.example/show.php?id=2&ex=2", "t2")]
        self.frames = {"t1": ["P1"], "t2": ["P2"]}
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", posts)]))
        self.assertEqual(["t1", "t2"], [url for url, _frames in self.fetched])
        self.assertEqual([], vision_image.unseen_pictures([(f"#{m.id}", m) for m in posts], got.pictures))

    def test_a_picture_taken_earlier_is_no_miss_after_misses_run_out(self):
        """先收到一張、接著兩張抓不到（抓不到的次數用完）、最後又貼同一張：那則不算沒抓到（她看過那張），只有抓不到的
        那兩則算。"""
        url = "https://cdn.discordapp.com/attachments/1/2/cat.png"
        posts = [self._pasted_again(1, url, "t1"),
                 self._pasted_again(2, "https://a.example/gone1.png", "t2"),
                 self._pasted_again(3, "https://a.example/gone2.png", "t3"),
                 self._pasted_again(4, url, "t4")]
        self.frames = {"t1": ["P1"]}
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9, misses=2))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", posts)]))
        self.assertEqual(["t1", "t2", "t3"], [url for url, _frames in self.fetched])
        self.assertEqual([0, 1, 1, 0], [s.missed for s in got.sources])
        self.assertEqual(["#2", "#3"], vision_image.unseen_pictures([(f"#{m.id}", m) for m in posts], got.pictures))

    def test_gif_picker_pictures_are_taken_as_moving_ones(self):
        """GIF 面板的圖（gifv）縮圖會動卻沒標、副檔名是 .webp：算成貼的圖時當動圖要；縮圖標成 jpeg、png 的 gifv（imgur）
        與 image 種類照旗標。預覽不補：bot 轉貼上的 gifv 照舊照旗標。"""
        klipy = _linked("https://images-ext-1.discordapp.net/x/cat.webp", kind="gifv", url="https://klipy.com/gifs/cat",
                        content_type=None, animated=False)
        still = _linked("https://media.discordapp.net/attachments/1/2/shot.png?ex=1",
                        url="https://cdn.discordapp.com/attachments/1/2/shot.png", content_type="image/png",
                        animated=False)
        msg = _post(1, content="https://klipy.com/gifs/cat https://cdn.discordapp.com/attachments/1/2/shot.png",
                    embeds=[klipy, still])
        self.assertEqual([True, False], [i.animated for i in vision_image.attached_images(msg)])
        for content_type, moving in ((None, True), ("image/webp", True), ("image/gif", True), ("image/jpeg", False),
                                     ("image/png", False)):
            gifv = _linked("https://images-ext-1.discordapp.net/x/cat.jpg", kind="gifv", url="https://i.imgur.com/cat.gif",
                           content_type=content_type, animated=False)
            self.assertEqual([moving], [i.animated for i in vision_image.attached_images(
                _post(1, content="https://i.imgur.com/cat.gif", embeds=[gifv]))], f"縮圖標成 {content_type}")
            image = _linked("https://images-ext-1.discordapp.net/x/cat.webp", url="https://a.example/cat.webp",
                            content_type=content_type, animated=False)
            self.assertEqual([content_type == "image/gif"], [i.animated for i in vision_image.attached_images(
                _post(1, content="https://a.example/cat.webp", embeds=[image]))], f"image 種類照旗標：{content_type}")
        reposted = _linked("https://images-ext-1.discordapp.net/x/v.webp", kind="gifv",
                           url="https://www.vxbilibili.com/video/BV1", content_type=None, animated=False)
        repost = _post(2, content="https://www.vxbilibili.com/video/BV1", bot=True, embeds=[reposted])
        self.assertEqual([False], [i.animated for i in chat_line.preview_images(repost, limit=2)])

    def test_a_second_gif_picker_picture_is_left_out_once_the_moving_slot_is_used(self):
        """動圖名額用完：GIF 面板的圖整張不收、不抓，那則算沒附（跟附件的動圖同一條規則）。"""
        self.frames = {"att://1/0": ["A1", "A2"], "https://images-ext-1.discordapp.net/x/cat.webp": ["K1", "K2"]}
        moving = _post(1, "a.gif")
        klipy = _post(2, content="https://klipy.com/gifs/cat", embeds=[_linked(
            "https://images-ext-1.discordapp.net/x/cat.webp", kind="gifv", url="https://klipy.com/gifs/cat",
            content_type=None, animated=False)])
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", [moving, klipy])]))
        self.assertEqual([("att://1/0", 4)], self.fetched)
        self.assertEqual(["#2"], vision_image.unseen_pictures([("#1", moving), ("#2", klipy)], got.pictures))

    def test_a_gif_picker_picture_with_a_still_thumbnail_is_taken_after_the_moving_slot_is_used(self):
        """imgur 的 .gif 也是 gifv，但縮圖是標成 jpeg 的靜態圖：照旗標當靜態圖，動圖名額用完照樣收一幀、不算沒附。"""
        thumb = "https://images-ext-1.discordapp.net/x/cat.jpg"
        self.frames = {"att://1/0": ["A1", "A2"], thumb: ["I1"]}
        moving = _post(1, "a.gif")
        imgur = _post(2, content="https://i.imgur.com/cat.gif", embeds=[_linked(
            thumb, kind="gifv", url="https://i.imgur.com/cat.gif", content_type="image/jpeg", animated=False)])
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", [moving, imgur])]))
        self.assertEqual([("att://1/0", 4), (thumb, 1)], self.fetched)
        self.assertEqual([], vision_image.unseen_pictures([("#1", moving), ("#2", imgur)], got.pictures))

    def _tweet_gif(self, mid, *, bot=False, kind="image"):
        """貼了推特 GIF 轉檔網址的那則：Discord 顯示成一張會動的 avif（縮圖網址就是貼的網址）。"""
        return _post(mid, content=CONVERT, bot=bot, embeds=[_linked(CONVERT, kind=kind, url=CONVERT,
                                                                       content_type="image/avif", animated=True)])

    def test_a_tweet_gif_conversion_link_is_a_moving_posted_picture(self):
        msg = self._tweet_gif(1)
        self.assertEqual(1, len(vision_image.posted_pictures(msg)))
        self.assertEqual("(圖)", chat_line.image_marker(msg))
        self.assertEqual([(MP4, True)], [(i.video, i.animated) for i in vision_image.attached_images(msg)])
        self.frames = {CONVERT: ["T1", "T2", "T3"]}
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.attached_source(msg, "own")]))
        self.assertEqual([(CONVERT, 4)], self.fetched)
        self.assertEqual([("own", "attached", ["T1", "T2", "T3"])], [(p.role, p.kind, p.frames) for p in got.pictures])
        self.assertEqual([], chat_line.preview_images(msg, limit=2), "貼的圖讓出來，不再當預覽抓一次")
        other = _post(2, content=CONVERT.replace("tweet_video", "ext_tw_video"), embeds=[_linked(
            CONVERT.replace("tweet_video", "ext_tw_video"), url=CONVERT, content_type="image/avif")])
        self.assertEqual(([], ""), (vision_image.posted_pictures(other), chat_line.image_marker(other)),
                         "其他 avif 照舊不算")

    def test_a_tweet_gif_is_left_out_once_the_moving_slot_is_used(self):
        self.frames = {"att://1/0": ["A1", "A2"], CONVERT: ["T1", "T2", "T3"]}
        moving, clip = _post(1, "a.gif"), self._tweet_gif(2)
        got = vision_image.Gathered(vision_image.PictureBudget(3, 1, 9))
        asyncio.run(vision_image.gather_pictures(got, [vision_image.PictureGroup("r", [moving, clip])]))
        self.assertEqual([("att://1/0", 4)], self.fetched)
        self.assertEqual(["#2"], vision_image.unseen_pictures([("#1", moving), ("#2", clip)], got.pictures))

    def test_a_tweet_gif_on_the_bots_repost_stays_a_preview(self):
        repost = self._tweet_gif(1, bot=True, kind="rich")
        repost.content = "https://vxtwitter.com/a/status/1"
        self.assertEqual([], vision_image.posted_pictures(repost))
        self.assertEqual([(MP4, True)], [(i.video, i.animated) for i in chat_line.preview_images(repost, limit=2,
                                                                                                skip_tweets=False)])

    def test_a_message_with_only_a_pasted_picture_is_unseen_when_not_taken(self):
        pasted, plain = _post(1, content=GIF_URL, embeds=[_linked()]), _post(2, content="笑死")
        self.assertEqual(["#1"], vision_image.unseen_pictures([("#1", pasted), ("#2", plain)], []))


if __name__ == "__main__":
    unittest.main()
