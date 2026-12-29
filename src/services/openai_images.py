"""用 OpenAI Images API 把文字描述畫成一張 PNG、JPEG 或靜態 WebP。

服務層由 `openai_outputs` 呼叫，共用它的請求、記帳與檔案介面，解圖走 `image_slices`。
介面 `generate_image` 接受已核價的模型、提示與附件上限，回傳檔案或給使用者的錯誤。
`MAX_OUTPUT_TOKENS` 供預扣估算，確切用量由回應提供。
規則是一次只產一張，尺寸和品質要和預扣的估算一致，不跟隨回應裡的下載網址。
HTTP 例外交給呼叫端處理。上游產完才發現檔案有問題時保留用量，避免重送多扣一次。
"""
from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from io import BytesIO

from PIL import Image

from llm.preprocess.image_slices import decode
from llm.preprocess.vision_image import MAX_FETCH_BYTES, fit_for_vision
from services.claude_usage import UsagePart
from services.openai_outputs import GeneratedOutput, OutputClient, trusted_usage
from utils.output_intent import IMAGE_FORMATS, reference_encoding
from utils.safe_fetch import fetch, public_only_session

# 產圖端點不能指定 token 上限。依官方計算器對這個尺寸與品質的估值留餘裕，避免用光額度。
MAX_OUTPUT_TOKENS = 2048
# 一張參考圖縮到長邊 1024。預扣留餘裕，結算照 API 回報的圖片輸入 token。
REFERENCE_TOKENS = 4096
_SIDE = 1024
_REFERENCE_PIXELS = 16_000_000
REFERENCE_RULE = "請在同一則訊息附上一張 PNG、JPG 或靜態 WebP，並說明要怎麼改圖。不使用前文或網址。"
# 即使頻道允許大檔，也不需要替一張方圖緩衝整個頻道的上傳額度。
_MAX_BYTES = 8 * 1024 * 1024
_PNG_END = b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
_TOO_LARGE = "產出的圖片太大，無法在這裡上傳。"


def _encoded_size(size: int) -> int:
    return 4 * ((size + 2) // 3)


def _image_usage(model: str, usage: object, *, editing: bool) -> UsagePart | None:
    part = trusted_usage(model, usage)
    if part is None or not isinstance(usage, dict):
        return None
    # 圖片和文字單價不同，改圖時缺明細不能把圖片算成文字。
    details = usage.get("input_tokens_details") or {}
    images = details.get("image_tokens", 0)
    text = details.get("text_tokens", None if editing else part.input_tokens)
    if (type(images) is not int or type(text) is not int or images < 0 or text < 0
            or bool(images) != editing or images + text != part.input_tokens):
        return None
    return replace(part, image_input_tokens=images)


def _complete(data: bytes, encoding: str) -> bool:
    """解得出像素還可能少了結尾或夾帶尾檔，先依格式檢查完整性。"""
    if encoding == "png":
        return data.endswith(_PNG_END)
    if encoding == "jpeg":
        return data.endswith(b"\xff\xd9")
    return (encoding == "webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP"
            and int.from_bytes(data[4:8], "little") + 8 == len(data))


def _verified(data: bytes, encoding: str, *, reference: bool) -> bool:
    if not _complete(data, encoding):
        return False
    image = decode(data, max_pixels=_REFERENCE_PIXELS if reference else _SIDE * _SIDE).image
    if image is None or (not reference and image.size != (_SIDE, _SIDE)):
        return False
    try:
        with Image.open(BytesIO(data), formats=(encoding.upper(),)) as original:
            original.verify()
    except (OSError, SyntaxError, ValueError):
        return False
    return True


def reference_problem(attachment) -> str:
    if not reference_encoding(getattr(attachment, "filename", None) or ""):
        return REFERENCE_RULE
    if (getattr(attachment, "size", 0) or 0) > MAX_FETCH_BYTES:
        return f"參考圖請縮小到 {MAX_FETCH_BYTES // (1024 * 1024)} MB 以內。"
    return ""


def _prepare_reference(data: bytes, filename: str) -> bytes | None:
    encoding = reference_encoding(filename)
    if not encoding or not _verified(data, encoding, reference=True):
        return None
    # 只傳縮圖的像素；原始檔名、EXIF 和 Discord 簽名網址都留在本機。
    return fit_for_vision(data, max_side=_SIDE, formats=(encoding.upper(),))


async def load_reference(attachment) -> bytes | None:
    """只讀這則訊息的 Discord 原附件。代理縮圖可能把動畫變成單幀。"""
    if reference_problem(attachment):
        return None
    url = str(getattr(attachment, "url", ""))
    if not url.startswith(("https://cdn.discordapp.com/attachments/",
                           "https://cdn.discordapp.com/ephemeral-attachments/")):
        return None
    async with public_only_session() as session:
        result = await fetch(session, url, allowed=lambda target: target == url, max_redirects=0,
                             max_bytes=MAX_FETCH_BYTES, timeout=20)
    if not result.data:
        return None
    return await asyncio.to_thread(_prepare_reference, result.data, attachment.filename)


def _attachment(entries: object, limit: int, part: UsagePart | None, encoding: str) -> GeneratedOutput:
    label = "靜態 WebP" if encoding == "webp" else encoding.upper()
    invalid = GeneratedOutput(part, error=f"OpenAI 沒有傳回可用的單張 {label} 圖片。")
    if not isinstance(entries, list) or len(entries) != 1 or not isinstance(entries[0], dict):
        return invalid
    encoded = entries[0].get("b64_json")
    if not isinstance(encoded, str) or not encoded:
        return invalid
    if len(encoded) > _encoded_size(limit):
        return GeneratedOutput(part, error=_TOO_LARGE)
    try:
        data = base64.b64decode(encoded, validate=True)
    except ValueError:
        return invalid
    if len(data) > limit:
        return GeneratedOutput(part, error=_TOO_LARGE)
    if not _verified(data, encoding, reference=False):
        return invalid
    if part and not part.output_tokens:
        part = None  # 已有成品，輸出為零的紀錄不能用來結算。
    extension = "jpg" if encoding == "jpeg" else encoding
    return GeneratedOutput(part, data=data, filename=f"askai.{extension}")


async def generate_image(client: OutputClient, *, model: str, prompt: str, limit: int,
                         output_format: str = "png", reference: bytes | None = None) -> GeneratedOutput:
    if output_format not in IMAGE_FORMATS.values():
        raise ValueError("未開放的產圖格式")
    body: dict[str, object] = {
        "model": model, "prompt": prompt, "n": 1, "size": f"{_SIDE}x{_SIDE}", "quality": "medium",
        "output_format": output_format, "moderation": "auto", "safety_identifier": client.safety_id,
    }
    path = "/v1/images/generations"
    if reference is not None:
        if not reference:
            raise ValueError("空白參考圖")
        path = "/v1/images/edits"
        body["store"] = False
        body["images"] = [{"image_url": "data:image/jpeg;base64," + base64.b64encode(reference).decode("ascii")}]
    # JSON 封套和用量另留空間，讓稍微超過附件上限的圖仍有機會照實結算。
    reply = await client.post_json(path, body, cap=_encoded_size(_MAX_BYTES) + 64 * 1024)
    part = _image_usage(model, reply.get("usage"), editing=reference is not None)
    return await asyncio.to_thread(_attachment, reply.get("data"), min(limit, _MAX_BYTES), part, output_format)
