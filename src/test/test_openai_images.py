"""驗證 `services.openai_images.generate_image` 只交付一張指定格式的完整靜態圖。

守的底線
  - 指定一次產圖工具，保留安全審核，尺寸與品質要符合預扣估算。
  - 拒絕、產圖中斷或回傳多張圖時不交付，不重送請求。
  - 只讀本次附件或選圖流程核過的公開網址。壞檔、動畫及超過上限的圖不交付。
  - 即使無法交付也要保留主模型與圖片用量。缺任一段就交給共用帳本按預扣結算。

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
_MAIN = "gpt-test"
_MAIN_USAGE = {"input_tokens": 100, "output_tokens": 10, "total_tokens": 110}
_MAIN_PART = UsagePart(_MAIN, input_tokens=100, output_tokens=10)
_USAGE = {"input_tokens": 9, "output_tokens": 1449, "total_tokens": 1458,
          "input_tokens_details": {"text_tokens": 9, "image_tokens": 0}}
_PART = UsagePart(_MODEL, input_tokens=9, output_tokens=1449)


def _picture(size=(1024, 1024), fmt="PNG", **kwargs):
    buf = BytesIO()
    Image.new("RGB", size, "red").save(buf, format=fmt, **kwargs)
    return buf.getvalue()


def _entry(data):
    return {"type": "image_generation_call", "status": "completed",
            "result": base64.b64encode(data).decode("ascii"), "filename": "../../任意名稱.png"}


def _response(entries, *, usage=_USAGE, main_usage=_MAIN_USAGE, status="completed"):
    return {"status": status, "output": entries, "usage": main_usage, "tool_usage": {"image_gen": usage}}


class ImageGenerationTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.png = _picture()

    async def generate(self, entries, *, limit=8_000_000, usage=_USAGE, main_usage=_MAIN_USAGE,
                       status="completed", **kwargs):
        self.post = AsyncMock(return_value=_response(entries, usage=usage, main_usage=main_usage, status=status))
        client = SimpleNamespace(post_json=self.post, safety_id="anonymous")
        return await openai_images.generate_image(client, model=_MODEL, premium=_MAIN, prompt="畫一朵花",
                                                   limit=limit, **kwargs)

    async def test_single_image_matches_estimate_and_preserves_original_file(self):
        result = await self.generate([_entry(self.png)], limit=len(self.png))
        self.post.assert_awaited_once()
        path, body = self.post.await_args.args
        self.assertEqual("/v1/responses", path)
        self.assertEqual((_MAIN, "畫一朵花", "anonymous"), (body["model"], body["input"], body["safety_identifier"]))
        self.assertEqual([{"type": "image_generation", "action": "generate", "model": _MODEL,
                           "moderation": "auto", "size": "1024x1024", "quality": "medium",
                           "output_format": "png"}], body["tools"])
        self.assertEqual({"type": "image_generation"}, body["tool_choice"])
        self.assertEqual((1, openai_images.MAIN_OUTPUT_TOKENS), (body["max_tool_calls"], body["max_output_tokens"]))
        self.assertFalse(body["parallel_tool_calls"])
        self.assertFalse(body["store"])
        self.assertFalse(body["stream"])
        self.assertNotIn("previous_response_id", body)
        self.assertNotIn("conversation", body)
        self.assertLessEqual(self.post.await_args.kwargs["cap"], 12 * 1024 * 1024)
        self.assertGreaterEqual(openai_images.MAX_OUTPUT_TOKENS, _PART.output_tokens)
        self.assertEqual(_MAIN_PART, result.main_part)
        self.assertEqual((_PART, self.png, "askai.png", ""), (result.part, result.data, result.filename, result.error))

    async def test_only_public_edits_ask_for_and_return_the_identification_with_the_picture(self):
        text = "可辨識為藍鯨，保留了鯨尾並把背景換成海灘。"
        message = {"type": "message", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": text}]}
        usage = {**_USAGE, "input_tokens_details": {"text_tokens": 5, "image_tokens": 4}}
        for public, identify in ((True, True), (True, False), (False, True)):
            with self.subTest(public=public, identify=identify):
                result = await self.generate([_entry(self.png), message], reference=_picture(fmt="JPEG"),
                                             usage=usage, public_reply=public, identify=identify)
                self.post.assert_awaited_once()
                body = self.post.await_args.args[1]
                self.assertEqual(("edit", 1), (body["tools"][0]["action"], body["max_tool_calls"]))
                self.assertEqual(public and identify, "先辨識" in body["instructions"])
                self.assertEqual(not public, "不要另外回傳文字" in body["instructions"])
                self.assertEqual((text if public else "", self.png), (result.answer, result.data))
                self.assertEqual((_MAIN_PART, 4), (result.main_part, result.part.image_input_tokens))

    async def test_missing_caption_keeps_a_valid_image_but_a_bad_image_never_releases_a_caption(self):
        message = {"type": "message", "role": "assistant", "status": "completed",
                   "content": [{"type": "output_text", "text": "回覆"}]}
        for data, entries in ((self.png, [message, _entry(self.png)]), (b"", [_entry(b"bad"), message])):
            with self.subTest(valid=bool(data)):
                result = await self.generate(entries, public_reply=True)
                self.post.assert_awaited_once()
                self.assertEqual((data, "", _MAIN_PART, _PART),
                                 (result.data, result.answer, result.main_part, result.part))

    async def test_refusal_without_a_tool_call_charges_only_the_main_model(self):
        refusal = {"type": "message", "role": "assistant", "status": "completed",
                   "content": [{"type": "refusal", "refusal": "private"}]}
        result = await self.generate([refusal], usage=None)
        self.assertEqual((_MAIN_PART, None, b""), (result.part, result.main_part, result.data))
        self.assertIn("拒絕", result.error)
        self.assertNotIn("private", result.error)
        self.post.assert_awaited_once()
        unused = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
        result = await self.generate([refusal], usage=unused)
        self.assertEqual((_MAIN_PART, None, b""), (result.part, result.main_part, result.data))
        # 即使工具回應裡已有圖片，最後的拒絕仍要生效。
        result = await self.generate([_entry(self.png), refusal])
        self.assertEqual((_PART, _MAIN_PART, b""), (result.part, result.main_part, result.data))
        self.assertIn("拒絕", result.error)
        self.post.assert_awaited_once()

    async def test_incomplete_or_extra_tool_result_cannot_release_valid_bytes(self):
        image = _entry(self.png)
        for status, entries in (
            ("incomplete", [image]), ("completed", [dict(image, status="failed")]),
            ("completed", [dict(image, error={"code": "moderation_blocked"})]),
            ("completed", [image, {"type": "function_call"}]),
            ("completed", [image, {"type": "message", "role": "assistant", "status": "incomplete"}]),
        ):
            with self.subTest(status=status, types=[e["type"] for e in entries]):
                result = await self.generate(entries, status=status)
                self.assertEqual((_PART, _MAIN_PART, b""), (result.part, result.main_part, result.data))
                self.assertTrue(result.error)
                self.post.assert_awaited_once()

    async def test_bad_file_or_unexpected_response_retains_usage(self):
        animated = _picture(save_all=True, append_images=[Image.new("RGB", (1024, 1024), "blue")])
        crc = self.png.index(b"IDAT")
        crc += 4 + int.from_bytes(self.png[crc - 4:crc], "big")
        wrong_crc = self.png[:crc] + bytes([self.png[crc] ^ 1]) + self.png[crc + 1:]
        cases = {
            "空": [], "非物件": [None], "網址": [{"url": "https://example.invalid/image.png"}],
            "多張": [_entry(self.png), _entry(self.png)], "不合法編碼": [dict(_entry(self.png), result="!!!!")],
            "網頁": [_entry(b"<html>")], "截斷": [_entry(self.png[:-1])], "校驗失敗": [_entry(wrong_crc)],
            "尺寸錯誤": [_entry(_picture((512, 512)))], "格式錯誤": [_entry(_picture(fmt="JPEG"))],
            "動畫": [_entry(animated)],
        }
        for case, entries in cases.items():
            with self.subTest(case=case):
                result = await self.generate(entries)
                self.assertEqual((_PART, b"", ""), (result.part, result.data, result.filename))
                self.assertEqual(_MAIN_PART, result.main_part)
                self.assertTrue(result.error)
                self.post.assert_awaited_once()

    async def test_original_jpeg_and_static_webp_only(self):
        for fmt, ext in (("jpeg", "jpg"), ("webp", "webp")):
            with self.subTest(fmt=fmt):
                data = _picture(fmt=fmt.upper())
                result = await self.generate([_entry(data)], output_format=fmt, limit=len(data))
                self.post.assert_awaited_once()
                self.assertEqual(fmt, self.post.await_args.args[1]["tools"][0]["output_format"])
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
        with self.assertRaises(ValueError):
            await self.generate([], reference=b"")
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

    async def test_search_checks_every_address_and_deduplicates_originals(self):
        row = dict(url="https://site.example/page", image_url="https://media.example/1",
                   thumbnail_url="https://preview.example/2")
        duplicate = dict(row, image_url=row["image_url"] + "?utm_source=mirror")
        screen = AsyncMock(side_effect=lambda url: "群友名字" if "member" in url else None)
        for key in row:
            for blocked in ("https://127.0.0.1/a", "http://site.example/a", "https://site.example/member"):
                with self.subTest(key=key, blocked=blocked):
                    found = await openai_images.reference_candidates([dict(row, **{key: blocked}), row, duplicate], screen)
                    self.assertEqual([openai_images.Candidate(row["url"], row["image_url"], row["thumbnail_url"])], found)

    async def test_search_reloads_the_selected_original_and_rejects_bad_bytes(self):
        candidate = openai_images.Candidate("https://site.example/page", "https://img.example/full",
                                           "https://img.example/thumb")
        animated = _picture(fmt="WEBP", save_all=True, append_images=[Image.new("RGB", (1024, 1024), "blue")])
        images = [_picture((128, 128)), self.png, self.png[:-2], animated, b"html", None]
        with patch.object(openai_images, "fetch", side_effect=[SimpleNamespace(data=b) for b in images]) as fetch:
            preview = await openai_images.load_candidate(candidate, preview=True)
            prepared = await openai_images.load_candidate(candidate)
            self.assertEqual([candidate.thumbnail, candidate.image], [call.args[1] for call in fetch.await_args_list])
            self.assertIsNotNone(preview)
            self.assertEqual(openai_images._prepare_reference(self.png, "original.png"), prepared)
            self.assertNotEqual(preview, prepared)
            for _ in images[2:]:
                self.assertIsNone(await openai_images.load_candidate(candidate))
            for call in fetch.await_args_list:
                self.assertEqual(0, call.kwargs["max_redirects"])
                self.assertLessEqual(call.kwargs["max_bytes"], openai_images.MAX_FETCH_BYTES)
            fetch.reset_mock()
            self.assertEqual(prepared, await openai_images.load_reference(openai_images.SelectedReference(prepared, True)))
            fetch.assert_not_awaited()

    async def test_edit_uses_only_current_image_and_separates_text_and_image_cache(self):
        reference = _picture(fmt="JPEG")
        usage = {**_USAGE, "input_tokens_details": {"text_tokens": 5, "image_tokens": 4},
                 "cached_tokens": 5, "cached_tokens_details": {"cached_text_tokens": 2, "cached_image_tokens": 3}}
        result = await self.generate([_entry(self.png)], reference=reference, usage=usage)
        self.post.assert_awaited_once()
        body = self.post.await_args.args[1]
        self.assertEqual("edit", body["tools"][0]["action"])
        self.assertEqual([{"role": "user", "content": [
            {"type": "input_text", "text": "畫一朵花"},
            {"type": "input_image", "image_url": "data:image/jpeg;base64," + base64.b64encode(reference).decode()},
        ]}], body["input"])
        # 尚未設定快取圖片單價，不能將圖片一起套用文字快取折扣。
        self.assertEqual(UsagePart(_MODEL, input_tokens=7, image_input_tokens=4, cache_read_tokens=2,
                                   output_tokens=1449), result.part)
        self.assertEqual(_MAIN_PART, result.main_part)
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
                      {**_USAGE, "cached_tokens_details": {"cached_text_tokens": 10}},
                      {**_USAGE, "cached_tokens": True},
                      {**_USAGE, "input_tokens_details": {"cached_tokens": 1}},
                      {**_USAGE, "input_tokens_details": {"text_tokens": 7}}):
            with self.subTest(usage=usage):
                result = await self.generate([_entry(self.png)], usage=usage)
                self.assertIsNone(result.part)
                self.assertEqual(self.png, result.data)
        for main_usage in (None, {}, {**_MAIN_USAGE, "total_tokens": 1}):
            with self.subTest(main_usage=main_usage):
                result = await self.generate([_entry(self.png)], main_usage=main_usage)
                self.assertIsNone(result.part)
                self.assertEqual(self.png, result.data)
