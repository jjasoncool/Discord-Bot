"""切圖給讀字模型的規則（`llm.preprocess.image_slices`）。

守的底線：
  - 一個畫面大小的圖放大再給：放大後還放得下就整張，放不下就分格；格子蓋滿整張圖、每格放大後不超過上限
  - 分格的刀落在欄與欄、行與行之間沒有字的地方；躲不開字的刀標成不乾淨、兩邊多帶重疊
  - 不放大（倍率 1）時一個畫面大小的圖整張給、不切也不縮；橫的高解析度畫面只縮不切
  - 長圖的刀只落在整列沒有字的空白帶；一列上只有一個小標籤也算有字
  - 找不到空白帶才硬切，硬切的兩塊要重疊、而且標成不乾淨
  - 塊數有上限，超過的標成沒讀完
  - 透明底的圖鋪白；解不出來的分清楚：網頁與亂碼是不是圖、沒下載完是不完整、動圖、像素太多（只看檔頭就擋，
    解完照實際尺寸再比一次，Pillow 自己判定的超大圖也接住，不往外丟）
  - 只用 JPEG、PNG、GIF、WebP 的解析器開，其他格式算不是圖；解的時候丟任何例外都算圖檔壞了，不往外丟

執行：
    cd src && python -m unittest test.test_image_slices -v
"""
import os
import struct
import sys
import unittest
import zlib
from io import BytesIO
from unittest import mock

import numpy as np
from PIL import Image

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess import image_slices  # noqa: E402
from llm.preprocess.image_slices import Decoded, SliceRules, decode, plan_halves, plan_slices, render  # noqa: E402

RULES = SliceRules()
#: 不放大：一個畫面大小的圖照舊整張給
FLAT = SliceRules(screen_scale=1.0)


def _canvas(width: int, height: int) -> np.ndarray:
    return np.full((height, width), 235, dtype=np.uint8)


def _write(canvas: np.ndarray, top: int, bottom: int, left: int = 40, right: int | None = None) -> None:
    """在 [top, bottom) 這幾列畫一排「字」：每 6 個像素一道深色筆畫。"""
    right = canvas.shape[1] - 40 if right is None else right
    for x in range(left, right, 6):
        canvas[top:bottom, x:x + 3] = 30


def _glyph_lines(canvas: np.ndarray, top: int, bottom: int, left: int, right: int) -> None:
    """在 [top, bottom) × [left, right) 畫一行一行的「字」：字 10×10、字距與行距都只有 2 像素（刀擠不進去），
    橫直兩個方向都有筆畫邊緣。"""
    for y in range(top, bottom - 10 + 1, 12):
        for x in range(left, right - 10 + 1, 12):
            canvas[y:y + 10, x:x + 10] = 30
            canvas[y + 3:y + 7, x + 3:x + 7] = 235        # 中間挖空，像有筆畫的字


def _image(canvas: np.ndarray) -> Image.Image:
    return Image.fromarray(canvas, mode="L").convert("RGB")


def _text_rows(canvas: np.ndarray) -> np.ndarray:
    """哪些列有字（深色像素）。"""
    return (canvas < 100).any(axis=1)


class WholeImageTest(unittest.TestCase):
    def test_one_screen_goes_whole_and_unscaled_without_upscaling(self):
        canvas = _canvas(1920, 1080)
        _write(canvas, 20, 1060)              # 整個畫面都是字，沒有任何空白帶
        plan = plan_slices(_image(canvas), FLAT)
        self.assertEqual([(p.top, p.bottom, p.scale, p.box(1920)) for p in plan.pieces], [(0, 1080, 1.0, (0, 0, 1920, 1080))])
        self.assertEqual(plan.hard_cuts, 0)

    def test_portrait_within_the_limit_goes_whole_without_upscaling(self):
        canvas = _canvas(1080, 1920)          # 手機直式截圖
        _write(canvas, 20, 1900)
        plan = plan_slices(_image(canvas), FLAT)
        self.assertEqual(len(plan.pieces), 1)
        self.assertEqual(plan.pieces[0].scale, 1.0)

    def test_wide_high_resolution_screen_is_scaled_not_cut(self):
        canvas = _canvas(2560, 1440)
        _write(canvas, 20, 1420)
        plan = plan_slices(_image(canvas), RULES)
        self.assertEqual(len(plan.pieces), 1)
        piece = plan.pieces[0]
        self.assertLess(piece.scale, 1.0)
        scaled = (2560 * piece.scale) * (1440 * piece.scale)
        self.assertLessEqual(scaled, RULES.whole_max_pixels * 1.01)


class ScreenGridTest(unittest.TestCase):
    """一個畫面大小的圖放大兩倍，放不下就分格。"""

    def _panels(self):
        """1920×1080：左中右三欄字，欄與欄之間（約 560–600、1300–1340）沒有字；每欄的字分上下兩段，段間的空行各欄不同。"""
        canvas = _canvas(1920, 1080)
        for left, right, gap in ((40, 560, (500, 560)), (600, 1300, (580, 640)), (1340, 1880, (520, 600))):
            _glyph_lines(canvas, 30, gap[0], left, right)
            _glyph_lines(canvas, gap[1], 1050, left, right)
        return canvas

    def test_small_screen_is_upscaled_whole(self):
        canvas = _canvas(560, 520)
        _write(canvas, 20, 500)
        plan = plan_slices(_image(canvas), RULES)
        self.assertEqual(len(plan.pieces), 1)
        piece = plan.pieces[0]
        self.assertEqual((piece.box(560), piece.scale), ((0, 0, 560, 520), RULES.screen_scale))

    def test_grid_cuts_fall_between_columns_and_lines(self):
        canvas = self._panels()
        plan = plan_slices(_image(canvas), RULES)
        self.assertEqual(len(plan.pieces), 6)                         # 1920×1080 放大兩倍：三欄兩列
        self.assertEqual(plan.hard_cuts, 0)
        ink = canvas < 100
        for piece in plan.pieces:
            left, top, right, bottom = piece.box(1920)
            self.assertEqual(piece.scale, RULES.screen_scale)
            if right < 1920:
                self.assertFalse(ink[:, right - 1:right + 1].any(), f"直刀 {right} 切到字了")
            if bottom < 1080:
                self.assertFalse(ink[bottom - 1:bottom + 1, left:right].any(), f"{left}–{right} 那一欄的橫刀 {bottom} 切到字了")

    def test_cuts_sit_in_the_middle_of_the_gap(self):
        """欄間空隙 560–600：刀下在中間，不貼著任何一邊的字。"""
        plan = plan_slices(_image(self._panels()), RULES)
        first_cut = plan.pieces[0].box(1920)[2]
        self.assertTrue(570 <= first_cut <= 590, first_cut)

    def test_a_cut_running_along_a_horizontal_stroke_counts_as_cutting_it(self):
        """字全是長橫筆（像「一」）：直刀順著橫筆中間走，左右相鄰的像素一樣，只有筆畫上下緣的邊緣。
        這種位置不能當成空的；唯一真的空隙是 595–605 這條窄縫（比橫筆短得多），刀要下在那裡。"""
        canvas = _canvas(1920, 1080)
        for y in range(20, 1060, 8):
            for x in range(10, 1880, 86):
                canvas[y:y + 3, x:x + 80] = 30
        canvas[:, 595:605] = 235
        plan = plan_slices(_image(canvas), RULES)
        first_cut = plan.pieces[0].box(1920)[2]
        self.assertTrue(595 <= first_cut <= 605, first_cut)
        self.assertTrue(plan.pieces[0].clean_right)

    def test_grid_covers_the_image_and_each_piece_fits(self):
        canvas = self._panels()
        plan = plan_slices(_image(canvas), RULES)
        covered = np.zeros((1080, 1920), dtype=bool)
        for piece in plan.pieces:
            left, top, right, bottom = piece.box(1920)
            covered[top:bottom, left:right] = True
            self.assertLessEqual(piece.scaled_pixels(1920), RULES.whole_max_pixels)
        self.assertTrue(covered.all())

    def test_text_everywhere_means_dirty_cuts_with_overlap(self):
        canvas = _canvas(1920, 1080)
        canvas[(np.add.outer(np.arange(1080) // 3, np.arange(1920) // 3) % 2) == 0] = 30   # 整張密密的格紋，躲不開
        plan = plan_slices(_image(canvas), RULES)
        self.assertGreater(plan.hard_cuts, 0)
        first, second = plan.pieces[0], plan.pieces[1]               # 第一欄的上下兩格
        self.assertFalse(first.clean_bottom)
        self.assertFalse(first.clean_right)
        self.assertEqual(first.bottom - second.top, 2 * RULES.overlap_rows)

    def test_render_crops_the_tile_and_upscales(self):
        image = _image(self._panels())
        piece = plan_slices(image, RULES).pieces[3]
        left, top, right, bottom = piece.box(1920)
        out = Image.open(BytesIO(render(image, piece)))
        self.assertEqual(out.size, (round((right - left) * piece.scale), round((bottom - top) * piece.scale)))


class BlankBandTest(unittest.TestCase):
    def _tall(self):
        """1000×4000，五段字、段與段之間留 40 列空白。"""
        canvas = _canvas(1000, 4000)
        blocks = [(60, 760), (800, 1560), (1600, 2380), (2420, 3200), (3240, 3940)]
        for top, bottom in blocks:
            _write(canvas, top, bottom)
        return canvas, blocks

    def test_cuts_fall_only_where_no_row_has_text(self):
        canvas, _ = self._tall()
        plan = plan_slices(_image(canvas), RULES)
        text = _text_rows(canvas)
        self.assertGreater(len(plan.pieces), 1)
        for piece in plan.pieces[:-1]:
            self.assertFalse(text[piece.bottom], f"第 {piece.bottom} 列有字卻被切了")
            self.assertTrue(piece.clean_bottom)
        self.assertEqual(plan.hard_cuts, 0)

    def test_pieces_cover_the_image_without_gap_or_overlap(self):
        canvas, _ = self._tall()
        plan = plan_slices(_image(canvas), RULES)
        self.assertEqual(plan.pieces[0].top, 0)
        self.assertEqual(plan.pieces[-1].bottom, 4000)
        for upper, lower in zip(plan.pieces, plan.pieces[1:]):
            self.assertEqual(upper.bottom, lower.top)
        limit = RULES.slice_target_pixels // 1000
        self.assertTrue(all(p.bottom - p.top <= limit for p in plan.pieces))

    def test_a_small_label_alone_on_a_row_counts_as_text(self):
        """寬的那條空白帶中間躺著一個兩個字的小標籤：整列的筆畫總數很低，但那裡不能下刀。"""
        canvas = _canvas(1000, 2600)
        _write(canvas, 60, 900)
        _write(canvas, 1000, 1500)            # 900–1000 是寬空白帶，但裡面有小標籤
        _write(canvas, 940, 960, left=450, right=510)
        _write(canvas, 1540, 2540)            # 1500–1540 是乾淨的窄空白帶
        plan = plan_slices(_image(canvas), RULES)
        cut = plan.pieces[0].bottom
        self.assertFalse(940 <= cut < 960, "切到小標籤了")
        self.assertFalse(_text_rows(canvas)[cut])

    def test_no_blank_band_means_hard_cut_with_overlap(self):
        canvas = _canvas(1000, 3600)
        _write(canvas, 0, 3600)               # 從頭到尾都是字
        plan = plan_slices(_image(canvas), RULES)
        self.assertGreater(plan.hard_cuts, 0)
        upper, lower = plan.pieces[0], plan.pieces[1]
        self.assertFalse(upper.clean_bottom)
        self.assertFalse(lower.clean_top)
        self.assertEqual(upper.bottom - lower.top, 2 * RULES.overlap_rows)

    def test_piece_count_is_capped(self):
        canvas, _ = self._tall()
        rules = SliceRules(max_pieces=2)
        plan = plan_slices(_image(canvas), rules)
        self.assertEqual(len(plan.pieces), 2)
        self.assertTrue(plan.truncated)
        self.assertFalse(plan_slices(_image(canvas), RULES).truncated)


class HalvesTest(unittest.TestCase):
    def test_halves_keep_the_scale_of_the_piece_they_replace(self):
        canvas = _canvas(1000, 1200)
        _write(canvas, 0, 1200)
        plan = plan_halves(_image(canvas), RULES, scale=2.0)
        self.assertEqual([p.scale for p in plan.pieces], [2.0, 2.0])
        self.assertEqual(plan_halves(_image(canvas), RULES).pieces[0].scale, 1.0)

    def test_splits_at_the_blank_band_in_the_middle(self):
        canvas = _canvas(1920, 1200)
        _write(canvas, 20, 560)
        _write(canvas, 620, 1180)             # 560–620 是中段的空白帶
        plan = plan_halves(_image(canvas), RULES)
        self.assertEqual(len(plan.pieces), 2)
        self.assertTrue(560 <= plan.pieces[0].bottom < 620)
        self.assertEqual(plan.hard_cuts, 0)

    def test_no_band_in_the_middle_cuts_at_half_with_overlap(self):
        canvas = _canvas(1920, 1200)
        _write(canvas, 0, 1200)
        plan = plan_halves(_image(canvas), RULES)
        self.assertEqual(len(plan.pieces), 2)
        self.assertEqual(plan.hard_cuts, 1)
        self.assertEqual(plan.pieces[0].bottom - plan.pieces[1].top, 2 * RULES.overlap_rows)


class RenderAndOpenTest(unittest.TestCase):
    def test_render_crops_and_scales(self):
        canvas, _ = BlankBandTest()._tall()
        image = _image(canvas)
        plan = plan_slices(image, RULES)
        piece = plan.pieces[1]
        out = Image.open(BytesIO(render(image, piece)))
        self.assertEqual(out.format, "JPEG")
        self.assertEqual(out.size, (1000, piece.bottom - piece.top))
        wide = _image(_canvas(2560, 1440))
        scaled = Image.open(BytesIO(render(wide, plan_slices(wide, RULES).pieces[0])))
        self.assertLess(scaled.width, 2560)



def _png_header_only(width: int, height: int) -> bytes:
    """只有檔頭的 PNG：宣告的大小是假的，沒有任何像素資料（幾十個位元組就能宣稱幾億像素）。"""
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    end = b"IEND"
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(ihdr)) + b"IHDR" + ihdr
            + struct.pack(">I", zlib.crc32(b"IHDR" + ihdr) & 0xFFFFFFFF)
            + struct.pack(">I", 0) + end + struct.pack(">I", zlib.crc32(end) & 0xFFFFFFFF))


class DecodeTest(unittest.TestCase):
    """下載到的位元組 → 圖：解不出來的分清楚是哪一種（上層據此決定要不要再試）。"""

    def encoded(self, image, fmt="PNG", **kwargs) -> bytes:
        buf = BytesIO()
        image.save(buf, format=fmt, **kwargs)
        return buf.getvalue()

    def test_transparent_background_becomes_white(self):
        decoded = decode(self.encoded(Image.new("RGBA", (10, 10), (0, 0, 0, 0))), max_pixels=10_000)
        self.assertEqual((decoded.problem, decoded.image.mode), ("", "RGB"))
        self.assertEqual(decoded.image.getpixel((5, 5)), (255, 255, 255))

    def test_web_pages_and_garbage_are_not_images(self):
        for data in (b"<html>404</html>", b"<!DOCTYPE html><title>Just a moment...</title>", b"\x00" * 64):
            with self.subTest(data=data[:20]):
                self.assertEqual(decode(data, max_pixels=10_000), Decoded(None, "not_image"))

    def test_cut_off_download_is_broken_not_not_an_image(self):
        noise = Image.frombytes("RGB", (200, 200), bytes(range(256)) * 468 + bytes(range(192)))
        data = self.encoded(noise)
        self.assertEqual(decode(data[: len(data) // 2], max_pixels=10**6).problem, "broken")

    def test_animated_images_are_reported(self):
        frames = [Image.new("RGB", (40, 40), color) for color in ("white", "black")]
        data = self.encoded(frames[0], "GIF", save_all=True, append_images=frames[1:], duration=100)
        self.assertEqual(decode(data, max_pixels=10**6).problem, "animated")

    def test_too_many_pixels_are_refused_before_decoding(self):
        self.assertEqual(decode(self.encoded(Image.new("RGB", (100, 100))), max_pixels=5_000).problem, "too_big")
        self.assertEqual(decode(_png_header_only(40_000, 40_000), max_pixels=10**6).problem, "too_big")
        # 上限設很大時，Pillow 自己的超大圖判斷也要接住，不能往外丟
        self.assertEqual(decode(_png_header_only(40_000, 40_000), max_pixels=10**12).problem, "too_big")

    def test_only_the_web_image_formats_are_opened(self):
        """圖床只出這幾種：其他格式的解析器不對下載來的檔案開放（ICO 這類容器裡的圖不照宣告的尺寸）。"""
        picture = Image.new("RGB", (64, 64), (30, 120, 200))
        for fmt in ("JPEG", "PNG", "GIF", "WEBP"):
            with self.subTest(fmt=fmt):
                self.assertEqual(decode(self.encoded(picture, fmt), max_pixels=10**6).problem, "")
        for fmt in ("BMP", "TIFF", "ICO", "PPM"):
            with self.subTest(fmt=fmt):
                self.assertEqual(decode(self.encoded(picture, fmt), max_pixels=10**6), Decoded(None, "not_image"))

    def test_any_error_while_decoding_counts_as_broken(self):
        """解析器解壞時丟的例外種類不一（不支援的寫法、轉色出錯）：一律是圖檔壞了，不往外丟。"""
        data = self.encoded(Image.new("RGBA", (10, 10)))
        for error in (NotImplementedError("不支援"), struct.error("bad"), IndexError("x"), ValueError("palette")):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(image_slices, "flatten", side_effect=error):
                    self.assertEqual(decode(data, max_pixels=10**6), Decoded(None, "broken"))

    def test_size_after_decoding_is_checked_again(self):
        class Grows:
            """宣告的尺寸小、解開才知道實際很大（容器格式裡包著另一張圖的樣子）。"""
            width, height, is_animated = 10, 10, False

            def load(self):
                self.width, self.height = 5000, 5000

        with mock.patch.object(image_slices.Image, "open", lambda data, formats=None: Grows()):
            self.assertEqual(decode(b"x", max_pixels=10**6), Decoded(None, "too_big"))


if __name__ == "__main__":
    unittest.main()
