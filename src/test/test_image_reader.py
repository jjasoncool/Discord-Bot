"""一張圖變成文字（`llm.retrievers.images.reader`）。模型、群主通知、提示詞檔都換成假的，不碰後端。

守的底線：
  - 動圖、太小的圖、太大的圖、不是圖的東西都不叫任何模型；動圖、太小、太大是圖本身如此（skipped），
    網頁、亂碼、沒下載完的是這次抓到的東西有問題（unreadable），上層據此決定要不要再試
  - 有讀字模型時只叫它、不叫主模型（分段預設關）；每一塊各讀一次、照順序接起來；圖上沒字回 empty
  - 讀字模型寫到長度上限、或整張圖放不進它的上下文：改成上下兩塊重讀，不把半截的字當結果
  - 讀字模型出錯（含等回應逾時、行程卡死）：這張改由主模型讀、通知群主，接下來一段時間不再用讀字模型，時間到了才再試；
    整個後端連不上不算讀字模型壞了：不停用、不通知，照原錯誤往外丟
  - 沒有讀字模型：主模型自己讀，最多看設定的塊數；主模型什麼都沒寫算沒字；主模型出錯就往外丟
  - 讀字模型只查「有沒有載入」：沒載入、查不到狀態都回 None，不叫後端去載入；只在第一次發現不在時私訊群主，
    之後只留著警報，載回來時再說一聲；它的請求出錯也不讓後端重開它
  - 讀字模型回 4xx、寫到長度上限卻一個字都沒有（結尾帶截斷註記，或後端直接丟 kind=length）：是這張圖的問題
    （丟 ImageReadError），不停用、不通知
  - 「通知過了」跟著警報走：警報被解除後再發現不在，重新登記、私訊一次；警報不在了，載回來時不說「載回來了」
  - 重測查不到載入狀態、等不到閘門算「沒測到」（untested），不是壞了
  - 讀字模型讀到一半出錯：前面讀到的塊照回、標成沒讀完，不請主模型從頭重讀；一塊都沒讀到、這張的時間也到了就不再讀
  - 讀字請求被退回（讀字模型剛從設定檔換下來，種類 model_swap）：不算讀字模型出錯（不停用、不私訊），這張由主模型讀
  - 一張圖有自己的時間上限：時間到了停在那一塊，讀到的照回、標成只讀了前面一部分與沒讀完（上層下次整張重讀）
  - 有一塊寫到長度上限（讀字模型分兩塊後仍是、主模型自己讀時）要標出來
  - 重測：health 列著才真的讀一張小圖（不重試、不自癒）；沒設定、沒載入、查不到狀態都不送；成功才取消停用
  - 太大、太小的記下當時的上限與尺寸（門檻放寬後上層照這個重讀）
  - 夠大的圖卻只讀到幾個字，標成主要不是文字；名稱不在這裡校正
  - 讀字模型寫成排版語法的圈號換回圈號；混進來的簡體與日文字形換回繁體，繁體用語不動
  - 讀字模型在空白格子回的空程式碼框、英文「沒有文字」的句子都當成沒有字
  - 開了分段：主模型拿到讀字結果與縮圖；主模型失敗就回讀字模型的原文
  - 一個畫面大小的圖給讀字模型時放大、分格，每格的輸出長度照放大後的大小算；主模型自己看時不放大、整張給
  - 只有一塊的圖（放大後）寫不完時，分兩塊重讀也照原本的倍率
  - 每分鐘的檢查（`watch_ocr`）：讀字模型不見了記下時刻、私訊群主一次，回來說一聲；查不到後端狀態不私訊不載；
    開關 `ocr_autoload_mode` 關著時只看不載、不釘
  - 自己載回的守門：不在滿幾分鐘、不在維護時段、後端最近沒壞過、主模型與向量模型都在，哪一條沒過都不載
  - 載回成功：取消停用、一行通知（說有沒有釘住）；失敗只試一次、停到群主按重測，私訊帶原因，別顆跟著不見時寫明
    可能清空了全部模型；等不到閘門、進閘門後守門沒過不算失敗，下一分鐘再試
  - 開關開著時看到它在但沒釘就釘；同一個行程釘失敗不每分鐘再試，換了行程或按了重測才再試
  - 設定檔：讀字模型的載入參數每一筆都要明寫 merge_args false 與放哪張卡、不帶後端自己管的旗標、不寫模型名稱與存不存、
    不能同時換入（`ocr_model` 清空或換了，那筆照留、照樣要過檢查）；讀字模型放進 model_load_options 的錯誤指向新欄位

執行：
    cd src && python -m unittest test.test_image_reader -v
"""
import base64
import math
import os
import sys
import unittest
from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

from PIL import Image, ImageDraw  # noqa: E402

import llm.retrievers.images.reader as reader_module  # noqa: E402
from llm.client.http_client import LlmAPIError, LlmConnectionError, LlmTimeoutError  # noqa: E402
from llm.preprocess.image_slices import SliceRules, decode, plan_slices  # noqa: E402
from llm.retrievers.images.reader import ALERT_KIND, BROKEN, NO_TEXT, NOT_IMAGE, ImageReader  # noqa: E402
from services.llm_service import TRUNCATED_NOTE, OcrLoadResult  # noqa: E402
from sys_settings.llm_settings import AskAIImageReadSettings  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402
from utils.chinese_text import opencc_converter  # noqa: E402

OCR_MODEL = "讀字模型"
MAIN_MODEL = "主模型"
EMBED_MODEL = "向量模型"
#: 每分鐘的檢查給的「現在」：不在維護時段（測試不能跟著跑測試的時刻變）
NOON = datetime(2026, 11, 30, 12, 0, tzinfo=APP_TZ)


def picture(width: int, height: int, *, text_blocks: int = 0) -> bytes:
    """白底的圖；`text_blocks` 個橫帶畫上密密的直條當成字，帶與帶之間留白。"""
    image = Image.new("RGB", (width, height), "white")
    if text_blocks:
        draw = ImageDraw.Draw(image)
        pitch = height // text_blocks
        for block in range(text_blocks):
            top = block * pitch + pitch // 4
            for x in range(40, width - 40, 6):
                draw.rectangle((x, top, x + 2, top + pitch // 2), fill="black")
    out = BytesIO()
    image.save(out, format="PNG")
    return out.getvalue()


def animated() -> bytes:
    frames = [Image.new("RGB", (400, 400), color) for color in ("white", "black")]
    out = BytesIO()
    frames[0].save(out, format="GIF", save_all=True, append_images=frames[1:], duration=100)
    return out.getvalue()


class FakeLLM:
    """記下每次叫了哪顆模型、帶了什麼；回答照 `reply(model, 第幾次叫這顆模型)` 給，給例外就丟出去。"""

    def __init__(self, reply=None, *, ocr_model=OCR_MODEL, loaded=True, probe=None):
        self.calls: list[dict] = []
        self.loaded_checks: list[str] = []
        self.probes: list[dict] = []
        self._reply = reply or (lambda model, nth: "")
        self._ocr_model = ocr_model
        self.loaded = loaded
        self._probe = probe

    async def probe_as_is(self, model, *, messages, timeout=None):
        self.probes.append({"model": model, "messages": messages, "timeout": timeout})
        return self._probe

    def resolve_ocr_model(self):
        return self._ocr_model

    def resolve_request_model(self):
        return MAIN_MODEL

    async def model_loaded(self, model):
        self.loaded_checks.append(model)
        return self.loaded

    def resolve_embed_model(self):
        return EMBED_MODEL

    #: 每分鐘的檢查看到的後端：`snapshot` 是載著的模型（None＝查不到），`trouble` 是後端最近壞過的原因
    snapshot = None
    trouble = None
    load_result = None
    pin_error = None

    async def loaded_models(self):
        return self.snapshot

    async def backend_trouble(self, window_seconds):
        self.trouble_windows = getattr(self, "trouble_windows", []) + [window_seconds]
        return self.trouble

    async def pin_model(self, model):
        self.pins = getattr(self, "pins", []) + [model]
        if self.pin_error is not None:
            raise self.pin_error

    async def load_ocr_model(self, **kwargs):
        self.loads = getattr(self, "loads", []) + [kwargs]
        return self.load_result

    async def chat_raw(self, *, model, messages, **kwargs):
        nth = sum(1 for call in self.calls if call["model"] == model)
        self.calls.append(dict(kwargs, model=model, messages=messages))
        result = self._reply(model, nth)
        if isinstance(result, BaseException):
            raise result
        return result

    def models_called(self) -> list[str]:
        return [call["model"] for call in self.calls]


class Alerts:
    """記下送了什麼，也照真的 owner_alerts 記著哪幾把警報還在（emit 登記、resolve 與 inform 解除）。"""

    def __init__(self):
        self.emitted: list[tuple] = []
        self.resolved: list[tuple] = []
        self.informed: list[tuple] = []
        self.texts: list[str] = []
        self.live: set[tuple] = set()

    def emit(self, kind, key, text, *, severity="error"):
        self.emitted.append((kind, key, severity))
        self.texts.append(text)
        self.live.add((kind, key))
        return True

    def resolve(self, kind, key):
        self.resolved.append((kind, key))
        self.live.discard((kind, key))

    def inform(self, kind, key, text):
        self.informed.append((kind, key))
        self.texts.append(text)
        self.live.discard((kind, key))

    def active(self, kind=None):
        return [SimpleNamespace(kind=k, key=key) for k, key in self.live if kind is None or k == kind]

    def is_active(self, kind, key):
        return (kind, key) in self.live


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class ReaderTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.alerts = Alerts()
        self.clock = Clock()
        prompts = {}
        # 這幾組測讀圖的流程本身：一個畫面大小的圖照原尺寸整張給（放大分格在 ScreenUpscaleTest 測）
        self.settings = AskAIImageReadSettings().model_copy(update={"screen_scale": 1.0})
        prompts[self.settings.organize_prompt_path] = "照版面分段：\n{ocr}"
        prompts[self.settings.self_read_prompt_path] = "把圖上的字寫出來"
        self.modes = SimpleNamespace(ocr_autoload_mode="off")
        for patcher in (
            mock.patch.object(reader_module, "owner_alerts", self.alerts),
            mock.patch.object(reader_module.hot_files, "read_text", lambda path, label=None: prompts[path]),
            mock.patch.object(reader_module.switches, "current", lambda: self.modes),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def reader(self, llm, **overrides) -> ImageReader:
        settings = self.settings.model_copy(update=overrides) if overrides else self.settings
        return ImageReader(llm, settings, clock=self.clock)


class SkippedImagesTest(ReaderTestBase):
    async def test_animated_tiny_and_huge_images_are_skipped_without_a_model(self):
        llm = FakeLLM()
        reader = self.reader(llm, max_image_pixels=2_000_000)
        for data, why in ((animated(), "動圖"), (picture(150, 800), "太小"), (picture(300, 300), "太小"),
                          (picture(2000, 1200), "太大")):
            reading = await reader.read(data, ocr_model=OCR_MODEL, trace="t")
            self.assertEqual((reading.status, reading.engine, reading.text), ("skipped", "none", ""), why)
            self.assertEqual(reading.detail["reason"], why)
            if why == "太大":
                self.assertEqual(reading.detail["limit"], 2_000_000)           # 上限放寬後上層照這個重讀
            if why == "太小":
                self.assertEqual(len(reading.detail["size"]), 2)
        self.assertEqual(llm.calls, [])

    async def test_pages_garbage_and_cut_off_files_are_unreadable_without_a_model(self):
        llm = FakeLLM()
        reader = self.reader(llm)
        whole = picture(800, 600)
        for data, why in ((b"<html>404</html>", NOT_IMAGE), (b"\x00" * 64, NOT_IMAGE), (whole[: len(whole) // 3], BROKEN)):
            reading = await reader.read(data, ocr_model=OCR_MODEL, trace="t")
            self.assertEqual((reading.status, reading.engine, reading.detail["reason"]), ("unreadable", "none", why), why)
        self.assertEqual(llm.calls, [])


class OcrPathTest(ReaderTestBase):
    async def test_single_screen_image_is_read_once_by_the_ocr_model_only(self):
        llm = FakeLLM(lambda model, nth: "武器：安魂")
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.text, reading.engine, reading.model, reading.status), ("武器：安魂", "ocr", OCR_MODEL, "ok"))
        self.assertEqual(llm.models_called(), [OCR_MODEL])                 # 分段預設關：主模型一次都沒被叫
        call = llm.calls[0]
        image_part, text_part = call["messages"][0]["content"]
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(text_part["text"], self.settings.ocr_prompt)
        self.assertTrue(call["allow_empty"])                               # 一塊圖上沒字是正常結果，不能當成後端異常
        s = self.settings
        self.assertEqual(call["max_tokens"], s.ocr_context_tokens - math.ceil(800 * 600 / s.ocr_pixels_per_token) - 64)

    async def test_tall_image_is_read_piece_by_piece_and_joined_in_order(self):
        data = picture(1000, 6000, text_blocks=12)
        pieces = len(plan_slices(decode(data, max_pixels=10**9).image, SliceRules(screen_scale=1.0)).pieces)
        self.assertGreater(pieces, 2)
        llm = FakeLLM(lambda model, nth: "" if nth == 1 else f"第{nth + 1}塊")
        reading = await self.reader(llm).read(data, ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called(), [OCR_MODEL] * pieces)
        self.assertEqual(reading.text, "\n\n".join(f"第{n + 1}塊" for n in range(pieces) if n != 1))   # 沒字的那塊不留空段
        self.assertEqual(reading.detail["pieces"], pieces)
        self.assertNotIn("not_all_read", reading.detail)

    async def test_one_image_stops_at_its_own_time_limit(self):
        """每一塊都寫很久的圖：一張圖的時間到了就停在那一塊，讀到的照回、標成只讀了前面一部分。"""
        data = picture(1000, 6000, text_blocks=12)
        clock = self.clock

        def slow(model, nth):
            clock.now += 100
            return f"第{nth + 1}塊"

        llm = FakeLLM(slow)
        reading = await self.reader(llm, image_max_seconds=240).read(data, ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called(), [OCR_MODEL] * 3)            # 0、100、200 秒各開始一塊，300 秒就停
        self.assertEqual(reading.text, "第1塊\n\n第2塊\n\n第3塊")
        self.assertTrue(reading.detail["not_all_read"])
        self.assertTrue(reading.detail["out_of_time"])
        self.assertTrue(reading.detail["incomplete"])                    # 上層下次有讀字模型時整張重讀

    async def test_image_without_text_is_empty(self):
        reading = await self.reader(FakeLLM()).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.status, reading.text, reading.engine), ("empty", "", "ocr"))

    async def test_output_cut_at_the_length_limit_is_reread_as_two_halves(self):
        replies = ["寫到一半\n" + TRUNCATED_NOTE, "上半", "下半"]
        llm = FakeLLM(lambda model, nth: replies[nth])
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "上半\n\n下半")
        self.assertEqual(len(llm.calls), 3)
        self.assertTrue(reading.detail["split_again"])
        self.assertEqual(reading.detail["pieces"], 2)
        self.assertNotIn("cut_short", reading.detail)

    async def test_still_cut_short_after_splitting_is_reported(self):
        llm = FakeLLM(lambda model, nth: "還是寫不完\n" + TRUNCATED_NOTE)
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertTrue(reading.detail["cut_short"])
        self.assertNotIn(TRUNCATED_NOTE, reading.text)

    async def test_length_limit_with_nothing_written_is_this_images_problem(self):
        """後端在寫到上限、一個字都沒寫出來時丟 kind=length（不是回截斷註記）：照「寫到上限沒字」處理，
        分兩塊重讀、還是沒字就算這張的問題；不停用讀字模型、不通知、不交給主模型。"""
        llm = FakeLLM(lambda model, nth: LlmAPIError("回答超過長度上限且沒有內容", kind="length"))
        reader = self.reader(llm)
        with self.assertRaises(reader_module.ImageReadError):
            await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called(), [OCR_MODEL] * 3)            # 整張一次，分兩塊各一次
        self.assertFalse(reader.ocr_paused())
        self.assertEqual(self.alerts.emitted, [])

    async def test_length_limit_on_one_half_keeps_the_other(self):
        replies = [LlmAPIError("超過上限", kind="length"), "上半", LlmAPIError("超過上限", kind="length")]
        llm = FakeLLM(lambda model, nth: replies[nth])
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.text, reading.engine), ("上半", "ocr"))
        self.assertTrue(reading.detail["cut_short"])

    async def test_cut_short_without_any_text_is_this_images_problem(self):
        """寫到長度上限卻一個字都沒有：不是「圖上沒字」，也不是讀字模型壞了；記在這張圖上、之後再讀。"""
        llm = FakeLLM(lambda model, nth: TRUNCATED_NOTE)
        reader = self.reader(llm)
        with self.assertRaises(reader_module.ImageReadError):
            await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertFalse(reader.ocr_paused())
        self.assertEqual(self.alerts.emitted, [])
        self.assertNotIn(MAIN_MODEL, llm.models_called())

    async def test_image_too_big_for_the_ocr_context_goes_straight_to_two_halves(self):
        """整張圖佔掉大半上下文、留不到最少的輸出長度：不白讀一次，直接分兩塊。"""
        llm = FakeLLM(lambda model, nth: f"第{nth + 1}塊")
        reading = await self.reader(llm, ocr_context_tokens=3600).read(picture(1900, 1200), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(len(llm.calls), 2)
        self.assertEqual(reading.text, "第1塊\n\n第2塊")

    @unittest.skipUnless(opencc_converter("s2t.json") is not None, "容器裡沒有 opencc")
    async def test_simplified_glyphs_are_restored_and_names_left_for_later(self):
        """簡體字形在這裡換回繁體；名稱校正不在這裡做（存起來的是校正前的字，拿出來時才校正）。"""
        llm = FakeLLM(lambda model, nth: "装備：無常凶鷲；共鳴回路")
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "裝備：無常凶鷲；共鳴回路")
        self.assertNotIn("name_fixes", reading.detail)

    async def test_empty_code_fences_and_no_text_sentences_count_as_no_text(self):
        data = picture(1000, 6000, text_blocks=12)
        replies = ["```markdown\n\n```", "The image provided does not contain any text content.", "```markdown\n武器：安魂\n```"]
        llm = FakeLLM(lambda model, nth: replies[nth] if nth < len(replies) else "")
        reading = await self.reader(llm).read(data, ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "武器：安魂")

    async def test_circled_numbers_written_as_markup_come_back_as_circled_numbers(self):
        llm = FakeLLM(lambda model, nth: "$ \\textcircled{1} $莉莉起手；$\\textcircled{12}$收尾；$ \\textcircled{99} $照舊")
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "①莉莉起手；⑫收尾；$ \\textcircled{99} $照舊")

    async def test_large_image_with_a_few_characters_is_marked_mostly_graphic(self):
        llm = FakeLLM(lambda model, nth: "Lv. 64")
        large = await self.reader(llm).read(picture(1200, 1000), ocr_model=OCR_MODEL, trace="t")
        small = await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertTrue(large.detail.get("mostly_graphic"))
        self.assertNotIn("mostly_graphic", small.detail)


class OcrFailureTest(ReaderTestBase):
    async def test_a_4xx_is_this_images_problem_not_a_broken_ocr_model(self):
        llm = FakeLLM(lambda model, nth: LlmAPIError("HTTP 400", status=400, detail="image too large"))
        reader = self.reader(llm)
        with self.assertRaises(reader_module.ImageReadError):
            await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertFalse(reader.ocr_paused())                              # 不停用、不通知、不交給主模型重讀
        self.assertEqual(self.alerts.emitted, [])
        self.assertEqual(llm.models_called(), [OCR_MODEL])

    async def test_ocr_error_half_way_keeps_the_pieces_already_read(self):
        """讀字模型讀到第三塊才出錯：前兩塊照用、標成沒讀完（下次整張重讀），不請主模型從頭重讀。"""
        data = picture(1000, 6000, text_blocks=12)
        llm = FakeLLM(lambda model, nth: LlmAPIError("HTTP 500", status=500) if nth == 2 else f"第{nth + 1}塊")
        reader = self.reader(llm)
        reading = await reader.read(data, ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.text, reading.engine, reading.status), ("第1塊\n\n第2塊", "ocr", "ok"))
        self.assertTrue(reading.detail["incomplete"])
        self.assertTrue(reading.detail["not_all_read"])
        self.assertEqual(llm.models_called(), [OCR_MODEL] * 3)
        self.assertTrue(reader.ocr_paused())                               # 讀字模型照樣停用、通知
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")])

    async def test_ocr_error_on_the_first_piece_after_the_time_is_up_does_not_start_the_main_model(self):
        clock = self.clock

        def reply(model, nth):
            clock.now += 300
            return LlmTimeoutError("讀太久", waited_for_reply=True)

        llm = FakeLLM(reply)
        with self.assertRaises(reader_module.ImageReadError):
            await self.reader(llm, image_max_seconds=240).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called(), [OCR_MODEL])

    async def test_ocr_error_hands_this_image_to_the_main_model_and_pauses_the_ocr_model(self):
        def reply(model, nth):
            return LlmAPIError("HTTP 500", status=500, detail="boom") if model == OCR_MODEL else "主模型讀到的字"

        llm = FakeLLM(reply)
        reader = self.reader(llm)
        reading = await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.text, reading.engine, reading.model), ("主模型讀到的字", "vision", MAIN_MODEL))
        self.assertEqual(reading.detail["ocr_error"], "LlmAPIError")
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")])

        self.assertIsNone(await reader.available_ocr())                    # 剛出過錯：這段時間不用它，也不去問後端
        self.assertEqual(llm.loaded_checks, [])
        self.clock.now += self.settings.ocr_retry_seconds + 1
        self.assertEqual(await reader.available_ocr(), OCR_MODEL)          # 時間到了才再試

    async def test_during_the_pause_the_given_ocr_model_is_not_tried_again(self):
        """同一篇文章讀到一半讀字模型出錯：呼叫端手上的 ocr_model 還是舊的，後面幾張不再試它，直接由主模型讀。"""
        llm = FakeLLM(lambda model, nth: LlmAPIError("HTTP 500", status=500) if model == OCR_MODEL else "字")
        reader = self.reader(llm)
        await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called(), [OCR_MODEL, MAIN_MODEL])
        reading = await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called(), [OCR_MODEL, MAIN_MODEL, MAIN_MODEL])
        self.assertEqual(reading.engine, "vision")
        self.clock.now += self.settings.ocr_retry_seconds + 1
        await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(llm.models_called()[3], OCR_MODEL)                # 停用時間過了，再試讀字模型

    async def test_owner_retest_ends_the_pause_early(self):
        llm = FakeLLM(lambda model, nth: LlmAPIError("HTTP 500", status=500) if model == OCR_MODEL else "字")
        reader = self.reader(llm)
        await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertIsNone(await reader.available_ocr())
        self.assertTrue(reader.ocr_paused())
        reader.resume_ocr()
        self.assertFalse(reader.ocr_paused())
        self.assertEqual(await reader.available_ocr(), OCR_MODEL)

    async def test_ocr_requests_never_ask_the_backend_to_restart_the_model(self):
        """群主在後端載入的讀字模型：出錯也不讓後端重開它（重開＝卸載再載入，載入失敗會把其他模型一起卸掉）。"""
        llm = FakeLLM(lambda model, nth: "字")
        await self.reader(llm).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        await self.reader(llm).read(picture(800, 600), ocr_model=None, trace="t")
        self.assertEqual([(call["model"], call.get("self_heal", True)) for call in llm.calls],
                         [(OCR_MODEL, False), (MAIN_MODEL, True)])

    async def test_whole_backend_down_does_not_pause_the_ocr_model(self):
        """整個後端連不上不是讀字模型的問題：不停用、不通知群主，照原錯誤往外丟（主模型一樣連不上）。"""
        for error in (LlmConnectionError("連不上"), LlmTimeoutError("連線逾時")):
            with self.subTest(error=type(error).__name__):
                self.alerts.emitted.clear()
                llm = FakeLLM(lambda model, nth, error=error: error)
                reader = self.reader(llm)
                with self.assertRaises(type(error)):
                    await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
                self.assertEqual(llm.models_called(), [OCR_MODEL])
                self.assertFalse(reader.ocr_paused())
                self.assertEqual(self.alerts.emitted, [])

    async def test_a_retired_ocr_model_is_not_a_broken_one(self):
        """讀字模型剛從設定檔換下來（拿到閘門時發現、請求沒送出）：不暫停、不私訊，這張由主模型讀。"""
        from services.llm_service import ModelRetired

        def reply(model, nth):
            return ModelRetired(f"{OCR_MODEL} 已經換下來") if model == OCR_MODEL else "主模型讀到的字"

        llm = FakeLLM(reply)
        reader = self.reader(llm)
        reading = await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.text, reading.engine, reading.model), ("主模型讀到的字", "vision", MAIN_MODEL))
        self.assertTrue(reading.detail["ocr_retired"])
        self.assertFalse(reader.ocr_paused())
        self.assertEqual(self.alerts.emitted, [])

    async def test_ocr_model_timing_out_or_stuck_pauses_it(self):
        """等回應等到逾時、讀字模型的行程卡死：是讀字模型的問題，照樣停用、改由主模型讀。"""
        for error in (LlmTimeoutError("讀太久", waited_for_reply=True), LlmConnectionError("卡死", wedged=True)):
            with self.subTest(error=str(error)):
                llm = FakeLLM(lambda model, nth, error=error: error if model == OCR_MODEL else "主模型讀到的字")
                reader = self.reader(llm)
                reading = await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
                self.assertEqual((reading.engine, reading.text), ("vision", "主模型讀到的字"))
                self.assertTrue(reader.ocr_paused())


class MainModelPathTest(ReaderTestBase):
    async def test_without_an_ocr_model_the_main_model_reads_a_limited_number_of_pieces(self):
        data = picture(1000, 6000, text_blocks=12)
        llm = FakeLLM(lambda model, nth: "主模型讀到的字")
        reading = await self.reader(llm, vision_max_pieces=2).read(data, ocr_model=None, trace="t")
        self.assertEqual((reading.text, reading.engine, reading.model, reading.status), ("主模型讀到的字", "vision", MAIN_MODEL, "ok"))
        self.assertEqual(llm.models_called(), [MAIN_MODEL])
        message = llm.calls[0]["messages"][0]
        self.assertEqual(message["content"], "把圖上的字寫出來")
        self.assertEqual(len(message["images"]), 2)
        self.assertTrue(reading.detail["not_all_read"])                    # 沒讀完要講，不能讓上一層以為整張都讀了

    async def test_main_model_saying_there_is_no_text_is_empty(self):
        reading = await self.reader(FakeLLM(lambda model, nth: NO_TEXT)).read(picture(800, 600), ocr_model=None, trace="t")
        self.assertEqual((reading.status, reading.text), ("empty", ""))

    async def test_main_model_writing_nothing_is_empty_not_an_error(self):
        """主模型什麼都沒寫算圖上沒字：當成出錯的話，沒字的圖每次都要重讀。"""
        llm = FakeLLM(lambda model, nth: "")
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=None, trace="t")
        self.assertEqual((reading.status, reading.engine), ("empty", "vision"))
        self.assertTrue(llm.calls[0]["allow_empty"])

    async def test_main_model_cut_at_the_length_limit_is_reported(self):
        llm = FakeLLM(lambda model, nth: "前半段的字\n" + TRUNCATED_NOTE)
        reading = await self.reader(llm).read(picture(800, 600), ocr_model=None, trace="t")
        self.assertEqual(reading.text, "前半段的字")
        self.assertTrue(reading.detail["cut_short"])

    async def test_main_model_error_is_raised_to_the_caller(self):
        llm = FakeLLM(lambda model, nth: LlmTimeoutError("逾時"))
        with self.assertRaises(LlmTimeoutError):
            await self.reader(llm).read(picture(800, 600), ocr_model=None, trace="t")


def sent_image_size(call: dict) -> tuple[int, int]:
    """這次呼叫送出的圖的大小（讀字模型的 OpenAI 格式，或主模型的 images 欄位）。"""
    message = call["messages"][0]
    if "images" in message:
        data = base64.b64decode(message["images"][0])
    else:
        data = base64.b64decode(message["content"][0]["image_url"]["url"].split(",", 1)[1])
    return Image.open(BytesIO(data)).size


class ScreenUpscaleTest(ReaderTestBase):
    def setUp(self):
        super().setUp()
        self.settings = AskAIImageReadSettings()                          # 預設：放大兩倍

    async def test_ocr_reads_an_upscaled_grid_with_budgets_from_the_scaled_size(self):
        data = picture(1600, 900)
        plan = plan_slices(decode(data, max_pixels=10**9).image, SliceRules(screen_scale=self.settings.screen_scale, tile_pixels=self.settings.tile_pixels))
        self.assertGreater(len(plan.pieces), 1)
        llm = FakeLLM(lambda model, nth: f"第{nth + 1}格")
        reading = await self.reader(llm).read(data, ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "\n\n".join(f"第{n + 1}格" for n in range(len(plan.pieces))))
        self.assertEqual(llm.models_called(), [OCR_MODEL] * len(plan.pieces))
        s = self.settings
        for call, piece in zip(llm.calls, plan.pieces):
            left, top, right, bottom = piece.box(1600)
            self.assertEqual(sent_image_size(call), (round((right - left) * 2), round((bottom - top) * 2)))
            self.assertEqual(call["max_tokens"],
                             s.ocr_context_tokens - math.ceil(piece.scaled_pixels(1600) / s.ocr_pixels_per_token) - 64)

    async def test_main_model_sees_the_screen_whole_and_unscaled(self):
        llm = FakeLLM(lambda model, nth: "主模型讀到的字")
        await self.reader(llm).read(picture(1600, 900), ocr_model=None, trace="t")
        self.assertEqual(llm.models_called(), [MAIN_MODEL])
        self.assertEqual(len(llm.calls[0]["messages"][0]["images"]), 1)
        self.assertEqual(sent_image_size(llm.calls[0]), (1600, 900))

    async def test_halves_of_a_single_upscaled_piece_stay_upscaled(self):
        replies = ["寫到一半\n" + TRUNCATED_NOTE, "上半", "下半"]
        llm = FakeLLM(lambda model, nth: replies[nth])
        reading = await self.reader(llm).read(picture(500, 400), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "上半\n\n下半")
        self.assertEqual(sent_image_size(llm.calls[0]), (1000, 800))
        self.assertEqual(sum(sent_image_size(call)[1] for call in llm.calls[1:]), 800)   # 兩塊加起來還是放大後的高


class AvailableOcrTest(ReaderTestBase):
    async def test_not_configured_means_none_without_asking_the_backend(self):
        llm = FakeLLM(ocr_model=None)
        self.assertIsNone(await self.reader(llm).available_ocr())
        self.assertEqual((llm.loaded_checks, self.alerts.emitted), ([], []))

    async def test_not_loaded_means_none_and_the_owner_is_told(self):
        llm = FakeLLM(loaded=False)
        self.assertIsNone(await self.reader(llm).available_ocr())
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")])
        self.assertEqual(llm.calls, [])                                    # 只查狀態，不送任何請求去把它載入

    async def test_owner_is_told_once_while_it_stays_unloaded_and_again_when_it_is_back(self):
        llm = FakeLLM(loaded=False)
        reader = self.reader(llm)
        for _ in range(3):
            self.assertIsNone(await reader.available_ocr())
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")])   # 卸著的期間只私訊第一次
        llm.loaded = True
        self.assertEqual(await reader.available_ocr(), OCR_MODEL)
        self.assertEqual(self.alerts.informed, [(ALERT_KIND, "ocr")])            # 載回來說一聲
        self.assertEqual(await reader.available_ocr(), OCR_MODEL)
        self.assertEqual(self.alerts.informed, [(ALERT_KIND, "ocr")])

    async def test_after_the_alert_is_cleared_a_missing_model_is_reported_again(self):
        """開關關掉時（或重測）解除了警報，之後再發現讀字模型不在：重新登記警報、私訊一次，不能一直是綠燈。"""
        llm = FakeLLM(loaded=False)
        reader = self.reader(llm)
        self.assertIsNone(await reader.available_ocr())
        self.alerts.resolve(ALERT_KIND, "ocr")                             # 群主把開關關掉，警報被解除
        self.assertIsNone(await reader.available_ocr())
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")] * 2)
        self.assertIn((ALERT_KIND, "ocr"), self.alerts.live)
        self.alerts.resolve(ALERT_KIND, "ocr")
        llm.loaded = True
        self.assertEqual(await reader.available_ocr(), OCR_MODEL)
        self.assertEqual(self.alerts.informed, [])                        # 警報已經不在了：不說「載回來了」

    async def test_still_loaded_check_before_each_image(self):
        llm = FakeLLM(loaded=True)
        reader = self.reader(llm)
        self.assertTrue(await reader.ocr_still_loaded(OCR_MODEL))
        llm.loaded = False
        self.assertFalse(await reader.ocr_still_loaded(OCR_MODEL))
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")])

    async def test_loaded_model_is_used_and_the_alert_cleared(self):
        self.assertEqual(await self.reader(FakeLLM(loaded=True)).available_ocr(), OCR_MODEL)
        self.assertEqual(self.alerts.resolved, [(ALERT_KIND, "ocr")])

    async def test_unknown_load_state_counts_as_not_there(self):
        """查不到有沒有載入也不用它：讀字請求送到沒載入的模型，後端會自己去載入它（載入失敗會清空全部模型）。"""
        llm = FakeLLM(loaded=None)
        self.assertIsNone(await self.reader(llm).available_ocr())
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")])
        self.assertEqual(llm.calls, [])


class ProbeOcrTest(ReaderTestBase):
    async def test_nothing_is_sent_unless_health_lists_the_model(self):
        for loaded, word, untested in ((False, "沒有載入", False), (None, "這次沒測成", True)):
            with self.subTest(loaded=loaded):
                llm = FakeLLM(loaded=loaded)
                result = await self.reader(llm).probe_ocr()
                self.assertFalse(result.ok)
                self.assertIn(word, result.text)
                self.assertIs(result.untested, untested)                # 查不到狀態是沒測到，不是壞了
                self.assertEqual(llm.probes, [])
        result = await self.reader(FakeLLM(ocr_model=None)).probe_ocr()
        self.assertFalse(result.ok)
        self.assertIn("沒有設定", result.text)

    async def test_a_small_image_is_really_read_and_the_pause_lifted(self):
        from services.llm_service import ProbeResult
        llm = FakeLLM(lambda model, nth: LlmAPIError("HTTP 500", status=500) if model == OCR_MODEL else "字",
                      probe=ProbeResult(True, OCR_MODEL, 1.2))
        reader = self.reader(llm)
        await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertTrue(reader.ocr_paused())
        result = await reader.probe_ocr()
        self.assertTrue(result.ok, result.text)
        self.assertFalse(result.untested)
        self.assertFalse(reader.ocr_paused())
        probe = llm.probes[0]
        self.assertEqual((probe["model"], probe["timeout"]), (OCR_MODEL, self.settings.probe_timeout_seconds))
        image_part, text_part = probe["messages"][0]["content"]
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/jpeg;base64,"))

    async def test_probe_after_it_was_found_unloaded_says_it_is_back(self):
        from services.llm_service import ProbeResult
        llm = FakeLLM(loaded=False, probe=ProbeResult(True, OCR_MODEL, 1.0))
        reader = self.reader(llm)
        self.assertIsNone(await reader.available_ocr())
        llm.loaded = True
        self.assertTrue((await reader.probe_ocr()).ok)
        self.assertEqual(self.alerts.informed, [(ALERT_KIND, "ocr")])

    async def test_failed_or_busy_probe_keeps_the_pause(self):
        from services.llm_service import ProbeResult
        for result in (ProbeResult(False, OCR_MODEL, 3.0, "HTTP 500"), ProbeResult(False, OCR_MODEL, 30.0, "顯示卡忙", busy=True)):
            with self.subTest(busy=result.busy):
                llm = FakeLLM(lambda model, nth: LlmAPIError("HTTP 500", status=500) if model == OCR_MODEL else "字",
                              probe=result)
                reader = self.reader(llm)
                await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
                outcome = await reader.probe_ocr()
                self.assertFalse(outcome.ok)
                self.assertIs(outcome.untested, result.busy)            # 等不到閘門是沒測到；真的讀不了才是壞
                self.assertTrue(reader.ocr_paused())


def models(*names, pid=1, pinned=True):
    """後端載著這幾顆（health 的樣子：名稱 → pid、pinned）。"""
    return {name: {"pid": pid, "pinned": pinned, "type": "llm"} for name in names}


class WatchOcrTest(ReaderTestBase):
    """每分鐘的檢查：看得到讀字模型不見、開關開著時守門都過才自己載回。"""

    def llm(self, snapshot=None, **kwargs) -> FakeLLM:
        llm = FakeLLM(**kwargs)
        llm.snapshot = snapshot
        return llm

    async def minutes(self, reader, n=1, *, now=NOON):
        for _ in range(n):
            await reader.watch_ocr(now=now)
            self.clock.now += 60

    async def test_missing_model_is_noticed_once_and_its_return_announced(self):
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=5))
        reader = self.reader(llm)
        await self.minutes(reader)
        self.assertEqual((reader.ocr_watch().state, reader.ocr_watch().pid), ("present", 5))
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL)
        with self.assertLogs(reader_module.logger, "WARNING") as logs:
            await self.minutes(reader, 10)
        self.assertEqual(self.alerts.emitted, [(ALERT_KIND, "ocr", "warning")], "不見的期間只私訊第一次")
        self.assertIn("ocr_autoload_mode", self.alerts.texts[0], "開關關著：告訴群主可以打開讓 bot 自己載回")
        watch = reader.ocr_watch()
        self.assertEqual(watch.state, "absent")
        self.assertIsNotNone(watch.missing_since)
        self.assertTrue(any("不在了" in line and "5" in line for line in logs.output), "記下不見的時刻與上次的行程")
        self.assertFalse(hasattr(llm, "loads"), "開關關著不載")
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=9)
        with self.assertLogs(reader_module.logger, "WARNING") as logs:
            await self.minutes(reader)
        self.assertEqual(self.alerts.informed, [(ALERT_KIND, "ocr")], "回來了說一聲")
        self.assertTrue(any("回來了" in line and "9" in line for line in logs.output))
        self.assertEqual((reader.ocr_watch().state, reader.ocr_watch().pid, reader.ocr_watch().missing_since),
                         ("present", 9, None))

    async def test_a_replaced_process_is_logged(self):
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=5))
        reader = self.reader(llm)
        await self.minutes(reader)
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=6)
        with self.assertLogs(reader_module.logger, "WARNING") as logs:
            await self.minutes(reader)
        self.assertTrue(any("行程換了" in line and "5" in line and "6" in line for line in logs.output))

    async def test_unknown_backend_state_neither_alerts_nor_loads(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(None)
        reader = self.reader(llm)
        await self.minutes(reader, 10)
        self.assertEqual((self.alerts.emitted, reader.ocr_watch().state), ([], "unknown"))
        self.assertFalse(hasattr(llm, "loads"))

    async def test_not_configured_does_nothing(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL), ocr_model=None)
        reader = self.reader(llm)
        await self.minutes(reader, 10)
        self.assertEqual((self.alerts.emitted, reader.ocr_watch().checked_at), ([], None))
        self.assertFalse(hasattr(llm, "loads"))

    async def test_switched_off_it_never_loads_or_pins(self):
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pinned=False))
        reader = self.reader(llm)
        await self.minutes(reader)
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL)
        await self.minutes(reader, 60)
        self.assertFalse(hasattr(llm, "pins") or hasattr(llm, "loads"))

    async def test_waits_until_it_has_been_missing_long_enough(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL))
        llm.load_result = OcrLoadResult("loaded", OCR_MODEL, seconds=2.0, pid=7, pinned=True)
        reader = self.reader(llm)
        await self.minutes(reader, 5)                               # 第 0～4 分鐘：還不滿 5 分鐘
        self.assertFalse(hasattr(llm, "loads"))
        self.assertIn("滿 5 分鐘", reader.ocr_watch().waiting)
        self.assertIn("bot 會自己載回", self.alerts.texts[0], "開關開著：私訊說 bot 會自己載回")
        await self.minutes(reader)                                  # 第 5 分鐘
        [load] = llm.loads
        self.assertEqual(load["require"], [MAIN_MODEL, EMBED_MODEL])
        s = self.settings
        self.assertEqual((load["gate_seconds"], load["load_timeout"], load["verify_timeout"]),
                         (s.ocr_autoload_gate_seconds, s.ocr_autoload_load_timeout_seconds, s.probe_timeout_seconds))
        image_part, text_part = load["verify_messages"][0]["content"]
        self.assertTrue(image_part["image_url"]["url"].startswith("data:image/jpeg;base64,"), "載回後讀一張小圖確認")
        self.assertEqual(text_part["text"], s.ocr_prompt)

    async def test_loaded_back_lifts_the_pause_and_tells_the_owner(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL), reply=lambda model, nth: LlmAPIError("HTTP 500", status=500)
                       if model == OCR_MODEL else "字")
        llm.load_result = OcrLoadResult("loaded", OCR_MODEL, seconds=2.0, pid=7, pinned=True)
        reader = self.reader(llm)
        await reader.read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertTrue(reader.ocr_paused())
        await self.minutes(reader, 6)
        self.assertEqual(len(llm.loads), 1)
        self.assertFalse(reader.ocr_paused(), "載回來的是新行程：取消出錯後的停用")
        self.assertIn((ALERT_KIND, "ocr"), self.alerts.informed)
        self.assertIn("已釘選", self.alerts.texts[-1])
        watch = reader.ocr_watch()
        self.assertEqual((watch.state, watch.pid, watch.pinned, watch.stopped), ("present", 7, True, ""))
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=7)
        informed = len(self.alerts.informed)
        await self.minutes(reader, 3)
        self.assertEqual(len(self.alerts.informed), informed, "載回之後不再說一次載回來了")
        self.assertEqual(len(llm.loads), 1)

    async def test_pin_failure_after_loading_is_told(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL))
        llm.load_result = OcrLoadResult("loaded", OCR_MODEL, "釘選失敗：HTTP 400", seconds=2.0, pid=7, pinned=False)
        reader = self.reader(llm)
        await self.minutes(reader, 6)
        self.assertIn("沒釘住", self.alerts.texts[-1])
        self.assertEqual(reader.ocr_watch().stopped, "", "釘不住不算載入失敗")

    async def test_failure_stops_until_the_owner_retests_and_says_the_backend_may_be_wiped(self):
        from services.llm_service import ProbeResult
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL), loaded=False, probe=ProbeResult(True, OCR_MODEL, 1.0))
        llm.load_result = OcrLoadResult("failed", OCR_MODEL, "載入失敗：llama-server failed to start", seconds=3.0,
                                        vanished=(EMBED_MODEL, MAIN_MODEL))
        reader = self.reader(llm)
        with self.assertLogs(reader_module.logger, "ERROR"):
            await self.minutes(reader, 6)
        self.assertEqual(len(llm.loads), 1)
        self.assertEqual(self.alerts.emitted[-1], (ALERT_KIND, "ocr", "error"), "失敗要人處理：紅燈、私訊")
        self.assertIn("llama-server failed to start", self.alerts.texts[-1])
        self.assertIn("可能清空了全部模型", self.alerts.texts[-1])
        self.assertIn("llama-server", reader.ocr_watch().stopped)
        await self.minutes(reader, 120)
        self.assertEqual(len(llm.loads), 1, "失敗一次就停：不重試")
        result = await reader.probe_ocr()                           # 群主按重測
        self.assertFalse(result.ok)
        self.assertIn("已解除自動載入的停用", result.text)
        self.assertEqual(reader.ocr_watch().stopped, "")
        await self.minutes(reader)
        self.assertEqual(len(llm.loads), 2, "按了重測，下一分鐘照常再試")

    async def test_failure_without_other_models_gone_does_not_claim_a_wipe(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL))
        llm.load_result = OcrLoadResult("failed", OCR_MODEL, "載入了，但讀不了一張小圖：HTTP 500", seconds=3.0)
        reader = self.reader(llm)
        with self.assertLogs(reader_module.logger, "ERROR"):
            await self.minutes(reader, 6)
        self.assertNotIn("清空", self.alerts.texts[-1])
        self.assertIn("讀不了一張小圖", self.alerts.texts[-1])

    async def test_busy_or_blocked_is_tried_again_next_minute(self):
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL))
        reader = self.reader(llm)
        for outcome in ("busy", "blocked"):
            llm.load_result = OcrLoadResult(outcome, OCR_MODEL, "顯示卡被別的工作佔著")
            await self.minutes(reader, 6 if outcome == "busy" else 1)
            self.assertEqual(reader.ocr_watch().stopped, "", f"{outcome} 不算失敗")
            self.assertEqual(reader.ocr_watch().waiting, "顯示卡被別的工作佔著")
        self.assertEqual(len(llm.loads), 2)
        self.assertEqual([e[2] for e in self.alerts.emitted], ["warning"], "沒載成也沒失敗：不另外私訊")

    async def test_each_gate_holds_it_back(self):
        self.modes.ocr_autoload_mode = "on"
        cases = (
            ("維護時段", {"now": datetime(2026, 11, 30, 5, 0, tzinfo=APP_TZ)}),
            ("後端最近壞過", {"trouble": "3 分鐘前有請求回報後端壞了"}),
            (MAIN_MODEL, {"snapshot": models(EMBED_MODEL)}),
            (EMBED_MODEL, {"snapshot": models(MAIN_MODEL)}),
        )
        for word, case in cases:
            with self.subTest(word=word):
                llm = self.llm(case.get("snapshot", models(MAIN_MODEL, EMBED_MODEL)))
                llm.trouble = case.get("trouble")
                llm.load_result = OcrLoadResult("loaded", OCR_MODEL, pid=1, pinned=True)
                reader = self.reader(llm)
                await self.minutes(reader, 60, now=case.get("now", NOON))
                self.assertFalse(hasattr(llm, "loads"), word)
                self.assertIn(word, reader.ocr_watch().waiting)
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL))
        llm.load_result = OcrLoadResult("loaded", OCR_MODEL, pid=1, pinned=True)
        reader = self.reader(llm)
        await self.minutes(reader, 6)
        self.assertEqual(llm.trouble_windows[-1], self.settings.ocr_autoload_quiet_seconds)
        self.assertEqual(len(llm.loads), 1, "守門都過才載")

    async def test_present_but_unpinned_is_pinned_once_per_process(self):
        from services.llm_service import ProbeResult
        self.modes.ocr_autoload_mode = "on"
        llm = self.llm(models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=7, pinned=False), probe=ProbeResult(True, OCR_MODEL, 1.0))
        reader = self.reader(llm)
        await self.minutes(reader)
        self.assertEqual(llm.pins, [OCR_MODEL])
        self.assertTrue(reader.ocr_watch().pinned)
        llm.pin_error = LlmAPIError("HTTP 400", status=400)
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=8, pinned=False)
        with self.assertLogs(reader_module.logger, "WARNING"):
            await self.minutes(reader, 3)
        self.assertEqual(llm.pins, [OCR_MODEL] * 2, "同一個行程釘失敗不每分鐘再試")
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=9, pinned=False)
        with self.assertLogs(reader_module.logger, "WARNING"):
            await self.minutes(reader)
        self.assertEqual(len(llm.pins), 3, "換了行程再試")
        await reader.probe_ocr()
        with self.assertLogs(reader_module.logger, "WARNING"):
            await self.minutes(reader)
        self.assertEqual(len(llm.pins), 4, "按了重測再試")
        llm.pin_error = None
        llm.snapshot = models(MAIN_MODEL, EMBED_MODEL, OCR_MODEL, pid=9, pinned=True)
        await self.minutes(reader, 3)
        self.assertEqual(len(llm.pins), 4, "釘著的不再釘")


class OrganizeTest(ReaderTestBase):
    async def test_organize_gives_the_main_model_the_ocr_text_and_a_small_image(self):
        llm = FakeLLM(lambda model, nth: "讀字模型的原文" if model == OCR_MODEL else "分段後的字")
        reading = await self.reader(llm, organize=True).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual((reading.text, reading.engine), ("分段後的字", "ocr"))
        self.assertEqual(llm.models_called(), [OCR_MODEL, MAIN_MODEL])
        message = llm.calls[1]["messages"][0]
        self.assertEqual(message["content"], "照版面分段：\n讀字模型的原文")
        self.assertEqual(len(message["images"]), 1)

    async def test_organize_failure_falls_back_to_the_ocr_text(self):
        def reply(model, nth):
            return "讀字模型的原文" if model == OCR_MODEL else LlmTimeoutError("逾時")

        reading = await self.reader(FakeLLM(reply), organize=True).read(picture(800, 600), ocr_model=OCR_MODEL, trace="t")
        self.assertEqual(reading.text, "讀字模型的原文")
        self.assertIs(reading.detail["organized"], False)
        self.assertEqual(self.alerts.emitted, [])                          # 主模型整理失敗不算讀字模型壞了



class OcrProbeMessagesTest(unittest.TestCase):
    def test_a_tiny_white_picture_with_the_ocr_prompt_without_building_a_reader(self):
        settings = AskAIImageReadSettings()
        [message] = reader_module.ocr_probe_messages(settings)
        image, text = message["content"]
        self.assertTrue(image["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        self.assertEqual(settings.ocr_prompt, text["text"])


class OcrModelConfigTest(unittest.TestCase):
    """讀字模型寫進載入選項，bot 每次對它的請求都會先推一次載入（等於 bot 自己叫後端載入它）：設定檔驗證擋下。"""

    def config(self, options):
        from sys_settings.llm_settings import BackendProfile, LLMRuntimeConfig
        return LLMRuntimeConfig(backend="lemonade", model="main", embed_model="emb", ocr_model=" ocr ",
                                backends={"lemonade": BackendProfile(model_load_options=options)})

    def test_ocr_model_in_load_options_is_rejected(self):
        from pydantic import ValidationError
        with self.assertRaises(ValidationError) as caught:
            self.config({"main": {"ctx_size": 65536}, "ocr": {"ctx_size": 4096}})
        self.assertIn("ocr_load_options", caught.exception.errors()[0]["msg"], "錯誤訊息指向讀字模型自己的載入參數")
        self.assertEqual(self.config({"main": {"ctx_size": 65536}}).ocr_model.strip(), "ocr")

    def test_ocr_load_options_rules(self):
        """讀字模型的載入參數寫錯，bot 自己載入時就會失敗，這版後端載入失敗會清空全部模型：寫錯就整份不採用。"""
        from pydantic import ValidationError
        from sys_settings.llm_settings import BackendProfile, LLMRuntimeConfig
        good = {"ctx_size": 8192, "llamacpp_args": "--spec-type none --parallel 1", "llamacpp_device": "vulkan1",
                "merge_args": False}

        def config(options, *, ocr_model=" ocr ", swap=()):
            return LLMRuntimeConfig(backend="lemonade", model="main", embed_model="emb", ocr_model=ocr_model,
                                    backends={"lemonade": BackendProfile(ocr_load_options=options, swap_in_models=list(swap))})

        self.assertEqual(config({"ocr": good}).backends["lemonade"].ocr_load_options["ocr"]["llamacpp_device"], "vulkan1")
        # 主控台取消讀字模型會清空 ocr_model、參數照留；換讀字模型時舊的那筆也留著：每一筆照樣要過安全檢查
        self.assertEqual(config({"ocr": good}, ocr_model=None).ocr_model, None)
        self.assertIn("other", config({"ocr": good, "other": good}).backends["lemonade"].ocr_load_options)
        bad = {
            "沒寫 merge_args": dict(options={"ocr": {k: v for k, v in good.items() if k != "merge_args"}}),
            "merge_args 是 true": dict(options={"ocr": dict(good, merge_args=True)}),
            "沒寫放哪張卡": dict(options={"ocr": {k: v for k, v in good.items() if k != "llamacpp_device"}}),
            "後端自己管的旗標": dict(options={"ocr": dict(good, llamacpp_args="--parallel 1 --ctx-size 4096")}),
            "旗標寫成等號": dict(options={"ocr": dict(good, llamacpp_args="--device=vulkan0")}),
            "寫了存不存": dict(options={"ocr": dict(good, save_options=True)}),
            "寫了模型名稱": dict(options={"ocr": dict(good, model_name="other")}),
            "引號不成對": dict(options={"ocr": dict(good, llamacpp_args="--chat-template-kwargs '{")}),
            "同時換入": dict(options={"ocr": good}, swap=("ocr",)),
            "不是讀字模型的那筆也寫錯": dict(options={"ocr": good, "other": dict(good, merge_args=True)}),
        }
        for label, case in bad.items():
            with self.subTest(label), self.assertRaises(ValidationError):
                config(case["options"], ocr_model=case.get("ocr_model", " ocr "), swap=case.get("swap", ()))

    def test_resolve_ocr_model_trims_and_blank_means_none(self):
        from services.llm_service import LLMService
        svc = LLMService.__new__(LLMService)
        for value, expected in ((" ocr ", "ocr"), ("  ", None), (None, None)):
            with self.subTest(value=value):
                svc._load_runtime_config_cached = lambda value=value: SimpleNamespace(ocr_model=value)
                self.assertEqual(svc.resolve_ocr_model(), expected)
        svc._load_runtime_config_cached = lambda: None
        self.assertIsNone(svc.resolve_ocr_model())

    def test_model_loaded_only_asks_the_admin_and_says_unknown_without_one(self):
        import asyncio
        from services.llm_service import LLMService
        svc = LLMService.__new__(LLMService)
        asked = []
        svc._client = SimpleNamespace(admin=SimpleNamespace(is_loaded=lambda model: asked.append(model) or True))
        self.assertTrue(asyncio.run(svc.model_loaded("ocr")))
        self.assertEqual(asked, ["ocr"])
        svc._client = SimpleNamespace(admin=None)                           # 這家後端說不出來：不知道，不是沒載入
        self.assertIsNone(asyncio.run(svc.model_loaded("ocr")))

    def test_the_shipped_config_passes(self):
        from sys_settings.llm_settings import LLMRuntimeConfig
        import json
        path = os.path.join(SRC_DIR, "sys_settings", "llm_runtime_config.json")
        with open(path, encoding="utf-8") as handle:
            LLMRuntimeConfig.model_validate(json.load(handle))

if __name__ == "__main__":
    unittest.main()
