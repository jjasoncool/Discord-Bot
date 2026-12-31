"""用 OpenAI Responses 的產圖工具製作一張 PNG、JPEG 或靜態 WebP。

服務層由 `openai_outputs` 呼叫，共用它的請求、記帳與檔案介面，解圖走 `image_slices`。
`reference_problem` 在下載前攔下格式不符或太大的檔案。
`reference_candidates` 篩選本題搜尋結果，`load_candidate` 只取已檢查的公開網址。
`load_reference` 只取當次上傳或本人已確認的圖片，傳給模型前移除中繼資料並縮圖。
`generate_image` 接受已核價的模型、提示與附件上限，回傳檔案或給使用者的錯誤。公開問答只取同一次產圖的說明。
主模型和圖片模型各按自己的用量交付帳本，任一缺漏就由上層按預扣估算。
規則是一次只產一張，尺寸和品質要和預扣的估算一致，不跟隨回應裡的下載網址。
HTTP 例外交給呼叫端處理。上游產完才發現檔案有問題時保留用量，避免重送多扣一次。
"""
from __future__ import annotations

import asyncio
import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from io import BytesIO

from PIL import Image

from llm.preprocess.image_slices import decode
from llm.preprocess.vision_image import MAX_FETCH_BYTES, fit_for_vision
from llm.retrievers.web.searxng import MAX_IMAGE_RESULTS, image_link, url_key
from services.claude_usage import UsagePart
from services.openai_outputs import GeneratedOutput, OutputClient, native_answer, native_request, trusted_usage
from utils.output_intent import IMAGE_FORMATS, reference_encoding
from utils.safe_fetch import browser_headers, fetch, public_only_session

INSTRUCTIONS = (
    "依本人本次的描述和隨附的參考圖製作一張靜態圖。只使用這次提供的素材，"
    "不要查網址或引用前文。有參考圖時，以圖中主體為準，保留未指定更改的辨識特徵和畫風。"
    "若要求更換服裝，保留人物臉型、髮型、髮色及角色特有的外觀，讓指定的新服裝清楚可見。"
    "性感造型僅限明確成年的角色，不得性化未成年人。"
    "直接呼叫一次產圖工具。"
)
MAIN_OUTPUT_TOKENS = 1024
# 主模型有輸出上限，產圖工具只能依尺寸與品質估算，預扣需保留餘裕。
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
    if part is None or not isinstance(usage, dict) or part.input_tokens != usage["input_tokens"]:
        return None
    # 圖片和文字單價不同，改圖時缺明細不能把圖片算成文字。
    details = usage.get("input_tokens_details") or {}
    images = details.get("image_tokens", 0)
    text = details.get("text_tokens", None if editing else part.input_tokens)
    if (type(images) is not int or type(text) is not int or images < 0 or text < 0
            or bool(images) != editing or images + text != part.input_tokens):
        return None
    # 圖工具把快取放在用量頂層。只扣有明細的文字快取，圖片沒有獨立快取牌價時保守照原價。
    cached = usage.get("cached_tokens_details")
    count = usage.get("cached_tokens")
    if count is not None and (type(count) is not int or not 0 <= count <= part.input_tokens):
        return None
    if cached is None:
        return replace(part, image_input_tokens=images)
    if not isinstance(cached, dict):
        return None
    read = cached.get("cached_text_tokens", 0)
    seen = cached.get("cached_image_tokens", 0)
    if (type(read) is not int or type(seen) is not int or not 0 <= read <= text or not 0 <= seen <= images
            or count is not None and count != read + seen):
        return None
    return replace(part, input_tokens=part.input_tokens - read, image_input_tokens=images, cache_read_tokens=read)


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


def _prepare_reference(data: bytes, filename: str | None) -> bytes | None:
    # 搜尋引擎的圖片連結常沒有副檔名。仍須驗完整檔尾、像素、單幀和實際格式。
    encoding = (reference_encoding(filename) if filename is not None else
                next((fmt for fmt in IMAGE_FORMATS.values() if _complete(data, fmt)), None))
    if not encoding or not _verified(data, encoding, reference=True):
        return None
    # 只傳縮圖的像素；原始檔名、EXIF 和 Discord 簽名網址都留在本機。
    return fit_for_vision(data, max_side=_SIDE, formats=(encoding.upper(),))


@dataclass(frozen=True)
class SelectedReference:
    """確認畫面與送出共用同一份已驗證的像素，避免原圖被換掉。"""

    data: bytes = field(repr=False)
    from_web: bool
    share_upload: bool = False

    @property
    def share(self) -> bool:
        """選中的網路圖片隨成品交付，私人上傳需本人另外同意。"""
        return self.from_web or self.share_upload


@dataclass(frozen=True)
class Candidate:
    source: str
    image: str
    thumbnail: str


async def reference_candidates(results: list[dict[str, str]],
                               screen: Callable[[str], Awaitable[str | None]]) -> list[Candidate]:
    """只收搜圖服務篩過的公開結果，呈現或下載前再檢查網址有沒有夾帶群友名字。"""
    found: dict[str, Candidate] = {}
    for row in results[:MAX_IMAGE_RESULTS]:
        source, image = row.get("url", ""), row.get("image_url", "")
        thumb = row.get("thumbnail_url") or image
        key = url_key(image)
        if key in found:
            continue
        for url in dict.fromkeys((source, image, thumb)):
            if not image_link(url) or await screen(url):
                break
        else:
            found[key] = Candidate(source, image, thumb)
    return list(found.values())


async def load_candidate(candidate: Candidate, *, preview: bool = False) -> bytes | None:
    """搜尋結果不跟轉址，不接受自行輸入的網址。縮圖只供選圖，確認時另取原圖。"""
    url = candidate.thumbnail if preview else candidate.image
    if not image_link(url):
        return None
    async with public_only_session() as session:
        result = await fetch(session, url, max_bytes=MAX_FETCH_BYTES, timeout=5 if preview else 10,
                             max_redirects=0, headers=browser_headers())
    if not result.data:
        return None
    return await asyncio.to_thread(_prepare_reference, result.data, None)


async def load_reference(attachment) -> bytes | None:
    """只讀這則訊息的 Discord 原附件或本人已確認的圖片。代理縮圖可能把動畫變成單幀。"""
    if isinstance(attachment, SelectedReference):
        return attachment.data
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


def _attachment(encoded: object, limit: int, part: UsagePart | None, encoding: str) -> GeneratedOutput:
    label = "靜態 WebP" if encoding == "webp" else encoding.upper()
    invalid = GeneratedOutput(part, error=f"OpenAI 沒有傳回可用的單張 {label} 圖片。")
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


async def generate_image(client: OutputClient, *, model: str, premium: str, prompt: str, limit: int,
                         output_format: str = "png", reference: bytes | None = None,
                         public_reply: bool = False, identify: bool = False) -> GeneratedOutput:
    if output_format not in IMAGE_FORMATS.values():
        raise ValueError("未開放的產圖格式")
    tool = {
        "type": "image_generation", "model": model, "action": "edit" if reference else "generate",
        "size": f"{_SIDE}x{_SIDE}", "quality": "medium", "output_format": output_format, "moderation": "auto",
    }
    instructions = INSTRUCTIONS
    if public_reply:
        if identify and reference:
            instructions += "改圖前先辨識指定的角色或物件，回答中說明辨識結果。無法確認時只描述看得見的特徵，不猜名稱。"
        instructions += ("產圖成功後用一至兩句繁體中文直接回答問題，說明畫面或修改重點。"
                         "文字將公開，請勿附上網址、提示詞、工具紀錄、模型費用或其他檔案。")
    else:
        instructions += "不要另外回傳文字、網址或檔案。"
    body = native_request(client, model=premium, instructions=instructions, prompt=prompt, tool=tool,
                          max_tokens=MAIN_OUTPUT_TOKENS, reference=reference)
    # JSON 封套和用量另留空間，讓稍微超過附件上限的圖仍有機會照實結算。
    reply = await client.post_json("/v1/responses", body, cap=_encoded_size(_MAX_BYTES) + 256 * 1024)
    main = trusted_usage(premium, reply.get("usage"))
    tools = reply.get("tool_usage")
    usage = tools.get("image_gen") if isinstance(tools, dict) else None
    part = _image_usage(model, usage, editing=reference is not None) if main else None
    output = reply.get("output")
    error = "OpenAI 未完成單張圖片，已停止，不會自動重送。"
    if not isinstance(output, list) or not all(isinstance(item, dict) for item in output):
        return GeneratedOutput(part, main_part=main, error=error)
    if (reply.get("status") != "completed" or reply.get("error")
            or any(item.get("type") not in ("message", "reasoning", "image_generation_call") for item in output)):
        return GeneratedOutput(part, main_part=main, error=error)
    calls = [item for item in output if item.get("type") == "image_generation_call"]
    messages = [item for item in output if item.get("type") == "message"]
    refused = False
    for message in messages:
        content = message.get("content")
        if (message.get("status") != "completed" or message.get("role") != "assistant"
                or not isinstance(content, list) or not all(isinstance(p, dict) for p in content)):
            return GeneratedOutput(part, main_part=main, error=error)
        if any(p.get("type") == "refusal" for p in content):
            refused = True
            error = "OpenAI 拒絕這次產圖要求，請調整描述。"
    # 已明確結束且只有文字或拒絕時，主模型仍可能產生費用。
    # 沒使用的工具也可能有一組全零統計。
    zero = isinstance(usage, dict) and all(type(usage.get(k)) is int and usage[k] == 0
                                         for k in ("input_tokens", "output_tokens", "total_tokens"))
    if not calls and messages and (usage is None or zero) and (tools is None or isinstance(tools, dict)):
        return GeneratedOutput(main, error=error)
    if refused or len(calls) != 1 or calls[0].get("status") != "completed" or calls[0].get("error"):
        return GeneratedOutput(part, main_part=main, error=error)
    image = await asyncio.to_thread(_attachment, calls[0].get("result"), min(limit, _MAX_BYTES), part, output_format)
    answer = native_answer(output, calls[0]) if public_reply and image.data else ""
    return replace(image, main_part=main, answer=answer)
