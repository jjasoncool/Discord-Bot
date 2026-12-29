"""驗證 `services.openai_images.generate_image` 只交付一張指定格式的完整靜態圖。

守的底線
  - 一次請求限一張，保留安全審核，尺寸與品質要符合預扣估算。
  - 不採用外部網址或供應商給的檔名，壞檔與超過上限的圖不交付。
  - 檔案不能交付仍要回報可信用量，缺用量時留給共用帳本按預扣結算。

模擬 HTTP 回應，圖片在記憶體內用 Pillow 編碼與解碼。
"""
import base64
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from PIL import Image

import test  # noqa: F401
from services import openai_images
from services.claude_usage import UsagePart

_MODEL = "gpt-image-test"
_USAGE = {"input_tokens": 9, "output_tokens": 1449, "total_tokens": 1458,
          "input_tokens_details": {"text_tokens": 9, "image_tokens": 0}}
_PART = UsagePart(_MODEL, input_tokens=9, output_tokens=1449)


def _picture(size=(1024, 1024), fmt="PNG", **kwargs):
    buf = BytesIO()
    Image.new("RGB", size, "red").save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _entry(data):
    return {"b64_json": base64.b64encode(data).decode("ascii"), "filename": "../../任意名稱.png"}


class ImageGenerationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.png = _picture()

    async def generate(self, entries, *, limit=8_000_000, usage=_USAGE, **kwargs):
        self.post = AsyncMock(return_value={"data": entries, "usage": usage})
        client = SimpleNamespace(post_json=self.post, safety_id="anonymous")
        return await openai_images.generate_image(client, model=_MODEL, prompt="畫一朵花", limit=limit, **kwargs)

    async def test_single_image_matches_estimate_and_preserves_original_file(self):
        result = await self.generate([_entry(self.png)], limit=len(self.png))
        self.post.assert_awaited_once()
        path, body = self.post.await_args.args
        self.assertEqual("/v1/images/generations", path)
        self.assertEqual({"model": _MODEL, "prompt": "畫一朵花", "safety_identifier": "anonymous",
                          "moderation": "auto", "size": "1024x1024", "n": 1, "quality": "medium",
                          "output_format": "png"}, body)
        self.assertLessEqual(self.post.await_args.kwargs["cap"], 12 * 1024 * 1024)
        self.assertGreaterEqual(openai_images.MAX_OUTPUT_TOKENS, _PART.output_tokens)
        self.assertEqual((_PART, self.png, "askai.png", ""), (result.part, result.data, result.filename, result.error))

    async def test_bad_file_or_unexpected_response_retains_usage(self):
        animated = _picture(save_all=True, append_images=[Image.new("RGB", (1024, 1024), "blue")])
        crc = self.png.index(b"IDAT")
        crc += 4 + int.from_bytes(self.png[crc - 4:crc], "big")
        wrong_crc = self.png[:crc] + bytes([self.png[crc] ^ 1]) + self.png[crc + 1:]
        cases = {
            "空": [], "非物件": [None], "網址": [{"url": "https://example.invalid/image.png"}],
            "多張": [_entry(self.png), _entry(self.png)], "不合法編碼": [{"b64_json": "!" + _entry(self.png)["b64_json"]}],
            "網頁": [_entry(b"<html>")], "截斷": [_entry(self.png[:-1])], "校驗失敗": [_entry(wrong_crc)],
            "尺寸錯誤": [_entry(_picture((512, 512)))], "格式錯誤": [_entry(_picture(fmt="JPEG"))],
            "動畫": [_entry(animated)],
        }
        for case, entries in cases.items():
            with self.subTest(case=case):
                result = await self.generate(entries)
                self.assertEqual((_PART, b"", ""), (result.part, result.data, result.filename))
                self.assertTrue(result.error)
                self.post.assert_awaited_once()

    async def test_original_jpeg_and_static_webp_only(self):
        for fmt, ext in (("jpeg", "jpg"), ("webp", "webp")):
            with self.subTest(fmt=fmt):
                data = _picture(fmt=fmt.upper())
                result = await self.generate([_entry(data)], output_format=fmt, limit=len(data))
                self.post.assert_awaited_once()
                self.assertEqual(fmt, self.post.await_args.args[1]["output_format"])
                self.assertEqual((_PART, data, f"askai.{ext}", ""),
                                 (result.part, result.data, result.filename, result.error))
                for bad in (data[:-1], data + b"oops", self.png, _picture((512, 512), fmt.upper())):
                    rejected = await self.generate([_entry(bad)], output_format=fmt)
                    self.assertEqual((_PART, b"", ""), (rejected.part, rejected.data, rejected.filename))
                    self.assertIn(fmt.upper(), rejected.error.upper())
                large = await self.generate([_entry(data)], output_format=fmt, limit=len(data) - 1)
                self.assertFalse(large.data)
                self.assertIn("太大", large.error)
        animated = _picture(fmt="WEBP", save_all=True, append_images=[Image.new("RGB", (1024, 1024), "blue")])
        result = await self.generate([_entry(animated)], output_format="webp")
        self.assertEqual((_PART, b"", ""), (result.part, result.data, result.filename))
        self.assertIn("WebP", result.error)

    async def test_unapproved_format_never_sent(self):
        with self.assertRaises(ValueError):
            await self.generate([], output_format="svg")
        self.post.assert_not_awaited()

    async def test_static_reference_only_strips_metadata_and_caps_dimensions(self):
        from PIL import PngImagePlugin

        marker = PngImagePlugin.PngInfo()
        marker.add_text("Comment", "private-camera-tag")
        for fmt, kwargs in (("PNG", {"pnginfo": marker}), ("JPEG", {}), ("WEBP", {})):
            with self.subTest(fmt=fmt):
                source = _picture((2048, 1024), fmt, **kwargs)
                proposal = openai_images._prepare_reference(source, "星空." + fmt.lower())
                self.assertIsNotNone(proposal)
                self.assertNotIn(b"private-camera-tag", proposal)
                with Image.open(BytesIO(proposal)) as image:
                    self.assertEqual(("JPEG", (1024, 512)), (image.format, image.size))
        animated = _picture(fmt="WEBP", save_all=True, append_images=[Image.new("RGB", (1024, 1024), "blue")])
        for data, name in ((animated, "a.webp"), (self.png, "a.jpg"), (self.png[:-1], "a.png")):
            self.assertIsNone(openai_images._prepare_reference(data, name))
        self.assertIsNotNone(openai_images._prepare_reference(_picture(fmt="JPEG"), "山城.JpG"))
        with patch.object(openai_images, "fetch") as download:
            for url in ("https://example.com/attachments/a.png", "https://cdn.discordapp.com.fake/attachments/a.png"):
                self.assertIsNone(await openai_images.load_reference(SimpleNamespace(url=url, filename="pic.png")))
            download.assert_not_awaited()

    async def test_edit_requires_an_itemized_image_input_charge(self):
        for details in ({}, {"image_tokens": 0, "text_tokens": 9}, {"image_tokens": 2, "text_tokens": 9},
                        {"image_tokens": True, "text_tokens": 8}, {"image_tokens": 2, "text_tokens": -1}):
            with self.subTest(details=details):
                result = await self.generate([_entry(self.png)], reference=_picture(fmt="JPEG"),
                                             usage={**_USAGE, "input_tokens_details": details})
                self.assertIsNone(result.part)
                self.assertEqual(self.png, result.data)

    async def test_upload_limit_counts_decoded_bytes(self):
        for limit in (1, len(self.png) - 1):
            with self.subTest(limit=limit):
                result = await self.generate([_entry(self.png)], limit=limit)
                self.assertFalse(result.data)
                self.assertEqual(_PART, result.part)
                self.assertIn("太大", result.error)

    async def test_missing_or_mismatched_usage_is_not_charged_as_text_only(self):
        for usage in (None, {}, {"input_tokens": 9, "output_tokens": 0},
                      {**_USAGE, "input_tokens_details": {"text_tokens": 8, "image_tokens": 1}},
                      {**_USAGE, "input_tokens_details": {"text_tokens": 7}}):
            with self.subTest(usage=usage):
                result = await self.generate([_entry(self.png)], usage=usage)
                self.assertIsNone(result.part)
                self.assertEqual(self.png, result.data)
