"""把一張圖變成文字：有讀字模型就讓它讀原尺寸的圖塊；沒有就由主模型自己看圖。

架構定位：服務層（`llm.retrievers.images`），依賴 `LLMService`、`llm.preprocess.image_slices`／`vision_image`、
  `utils.owner_alerts`／`hot_files`／`chinese_text`；不 import discord、不碰資料庫。
  上層：一篇文章的圖（`document_images`）。下層：`LLMService.chat_raw`（它自己排顯示卡閘門）。

介面：
- `ImageReader(llm, settings)`。
- `await reader.available_ocr()`：現在能用的讀字模型名稱；沒設定、沒載入、剛出過錯都回 None。`resume_ocr()`：取消出錯後的停用。
  `ocr_paused()`：讀字模型是不是剛出錯、停用中（同一題讀到一半停用時，上層照沒有讀字模型處理）。
- `await reader.read(data, ocr_model=, trace=)` → `ImageReading`（文字、用什麼讀的、狀態、細節）。狀態 `unreadable`
  （`NOT_IMAGE` 不是圖、`BROKEN` 圖檔不完整）是下載到的東西有問題，呼叫端當成這次沒抓到，不要存成讀過。
- `await reader.organize(raw, data, trace=)`：主模型對照縮圖把讀出來的字分段；做不到回 None（「看原圖分段」用）。
- `read_method(engine, model)`：一次讀圖的「讀法」標籤（引擎、模型、`READ_VERSION`），存放用它判斷存好的字要不要重讀。
- `ALERT_KIND`：讀字模型不能用時通知群主用的種類。

規則：
- 呼叫端不要拿著顯示卡閘門叫這裡：每次叫模型由 `chat_raw` 自己排隊，拿著再叫會卡死。
- 讀字模型只查「是不是已經載入」，不叫後端去載入它；請求出錯也不讓後端重開它（`self_heal=False`）。
- 讀字模型出錯一次就停用一段時間（`ocr_retry_seconds`），這段時間都由主模型讀，不重試；呼叫端交進來的
  `ocr_model` 在停用期間也不用（同一篇文章讀到一半出錯，後面幾張直接由主模型讀）。整個後端連不上
  （`is_disconnected`）不算讀字模型壞了：不停用、不通知，照原錯誤往外丟（主模型一樣連不上）。
- 主模型也出錯（後端連不上、逾時）照樣往外丟，由上層決定停手還是記在這張圖上。
- 一張圖最多讀 `image_max_seconds` 秒：時間到了停在那一塊，讀到的照回、標「只讀了前面一部分」。

例外與決策：
- 讀字模型讀完就回，預設不再請主模型對照縮圖分段（設定 `organize`）：讀字模型只照位置吐字、不分區塊，分段能補上
  「這一塊是誰的」；但那一步要再佔一次主模型，整張圖花的時間就和主模型自己讀差不多，同一批問題答對的題數幾乎沒有多。
  拿這段字去回答的模型本來就會讀它，圖上有寫出各區塊的順序時它自己對得起來。
- 不讓 bot 自己載入讀字模型：這版後端載入失敗會把所有模型都卸掉，由群主在後端的介面載入比較安全。自癒的重開
  （先卸載再載入）也是載入，所以讀字模型的請求不自癒：壞了就停用、改由主模型讀、通知群主。
- 讀字模型一塊寫到長度上限、而這張圖只有一塊：改分成上下兩塊（倍率不變）重讀一次。它的上下文不長，影像本身就佔掉大半。
- 一個畫面大小的圖給讀字模型時放大再分格（`image_slices`），給主模型自己看時不放大：主模型讀一格要好幾十秒，
  放大後格數變成好幾倍，一張圖就要好幾分鐘。
- 有開分段時，主模型整理失敗就回讀字模型的原文（沒分段也比沒有好）；整理用的縮圖做不出來時也一樣。
- 讀完把混進來的簡體與日文字形換回繁體（`utils.chinese_text.traditional_glyphs`，只換 Big5 裡沒有的字）：讀字模型
  讀繁體圖也常寫出「装」「撃」。照官網公告校正名稱不在這裡做：名單會隨新角色、新武器一直變，存起來的是校正前的字，
  每次拿出來給模型時才校正（`document_images`）。
- 切圖、提示詞、輸出整理的做法改了，就把 `READ_VERSION` 加一：存好的字會在下次讀到那篇時照新做法重讀，不必手動清資料庫。
- 只讀字，不描述圖在畫什麼：讀字模型只會讀字；主模型的兩份提示詞也都要求只寫圖上有的字。圖夠大、讀出來的字卻很少
  （地圖、立繪）時在細節裡標 `mostly_graphic`，讓上一層告訴模型答案可能在圖形裡。
- 動圖不讀：反應用的動圖沒有要讀的字。
- 讀字模型會把圈號寫成排版語法（`$ \\textcircled{1} $`），回字前換回「①」：攻略的手法步驟都用圈號編號。
- 放大分格後常有整格沒有字：讀字模型這時會回一個空的程式碼框或一句英文「這張圖沒有文字」（一批 247 塊裡 12 塊），
  這兩種都當成沒有字，不交給主模型。
"""
from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import time
from dataclasses import dataclass, field, replace
from functools import partial
from typing import Any, Callable, Optional

from llm.client.http_client import LlmAPIError, LlmConnectionError, LlmTimeoutError, backend_message, is_disconnected
from llm.preprocess.image_slices import (
    Slice, SlicePlan, SliceRules, decode, plan_halves, plan_slices, render,
)
from llm.preprocess.vision_image import DOWNLOAD_FORMATS, fit_for_vision
from services.llm_service import TRUNCATED_NOTE, LLMService
from sys_settings.llm_settings import AskAIImageReadSettings
from utils import hot_files, owner_alerts
from utils.chinese_text import traditional_glyphs

logger = logging.getLogger(__name__)

ALERT_KIND = "image_read"
OCR, VISION, NONE = "ocr", "vision", "none"
#: 下載到的東西解不出圖（`unreadable` 的兩種原因）：不是圖（網頁、壞資料）、圖檔不完整（多半沒下載完）
NOT_IMAGE, BROKEN = "不是圖", "圖檔不完整"
_DECODE_PROBLEMS = {"animated": ("skipped", "動圖"), "too_big": ("skipped", "太大"),
                    "not_image": ("unreadable", NOT_IMAGE), "broken": ("unreadable", BROKEN)}
#: 讀法的版本：切圖、提示詞、輸出整理改了就加一，存好的字下次讀到那篇時會照新做法重讀
READ_VERSION = 1
#: 提示詞要模型在圖上沒字時回的那一句
NO_TEXT = "（圖上沒有文字）"
#: 聊天模板、提示詞本身佔的長度（估）
_PROMPT_OVERHEAD_TOKENS = 64
#: 主模型自己看圖的提示詞檔讀不到時用的
_DEFAULT_SELF_PROMPT = "請把圖上的文字照版面整理成純文字。只寫圖上有的字，看不清楚的用「□」代替，不要加說明。"

_MODEL_ERRORS = (LlmAPIError, LlmTimeoutError, LlmConnectionError)
#: 讀字模型在沒有字的格子上有時回一個空的程式碼框，或一句英文說圖上沒有字
_FENCE_LINE = re.compile(r"^\s*```[A-Za-z]*\s*$")
_NO_TEXT_SENTENCE = re.compile(r"^(the|this) image\b.*\b(no|not)\b.*\btext\b", re.IGNORECASE | re.DOTALL)
#: 讀字模型把圈號寫成排版語法
_CIRCLED_MARKUP = re.compile(r"\$\s*\\textcircled\{(\d{1,2})\}\s*\$")
_CIRCLED = "①②③④⑤⑥⑦⑧⑨⑩⑪⑫⑬⑭⑮⑯⑰⑱⑲⑳"


@dataclass(frozen=True)
class ImageReading:
    text: str
    #: `ocr`（讀字模型，有開分段時再經主模型整理）、`vision`（主模型自己看圖）、`none`（沒讀）
    engine: str
    model: str
    #: `ok` 有讀到字、`empty` 圖上沒有字、`skipped` 太小、太大或動圖（圖本身如此，不必再讀）、
    #: `unreadable` 下載到的東西解不出圖（可能只是這次沒抓好）
    status: str
    detail: dict[str, Any] = field(default_factory=dict)


def read_method(engine: str, model: str) -> str:
    """一次讀圖的讀法標籤：引擎、模型、讀法版本。兩筆標籤一樣，代表用同一種方法讀的。"""
    return f"{engine}:{model}:v{READ_VERSION}"


class _OcrFailed(Exception):
    """讀字模型那一步出錯（和主模型整理出錯分開：後者不算讀字模型壞了）。"""


class ImageReader:
    def __init__(self, llm: LLMService, settings: Optional[AskAIImageReadSettings] = None, *,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._llm = llm
        self.settings = settings or AskAIImageReadSettings()
        self._clock = clock
        #: 讀字模型出過錯，這個時刻之前不再用它
        self._ocr_down_until = 0.0

    # ---------- 讀字模型能不能用 ----------

    async def available_ocr(self) -> Optional[str]:
        model = self._llm.resolve_ocr_model()
        if not model or self._clock() < self._ocr_down_until:
            return None
        loaded = await self._llm.model_loaded(model)
        if loaded is False:
            if owner_alerts.emit(ALERT_KIND, "ocr", f"讀字模型 {model} 沒有載入，讀圖改由主模型自己看（比較慢、小字比較容易錯）。"
                                 "要用它的話請在後端的介面把它載入。", severity="warning"):
                logger.warning("讀字模型 %s 沒有載入，讀圖改由主模型自己看", model)
            return None
        if loaded:
            owner_alerts.resolve(ALERT_KIND, "ocr")
        return model    # 後端說不出來（沒有這種查詢、狀態查不到）就照設定用，出錯再停用

    def resume_ocr(self) -> None:
        """群主重測確認讀字模型好了：不等停用的時間到，下一張就用回它。"""
        self._ocr_down_until = 0.0

    def ocr_paused(self) -> bool:
        """讀字模型剛出過錯、還在停用中。"""
        return self._clock() < self._ocr_down_until

    def _ocr_failed(self, model: str, exc: BaseException) -> None:
        wait = self.settings.ocr_retry_seconds
        self._ocr_down_until = self._clock() + wait
        reason = backend_message(exc) or type(exc).__name__
        logger.warning("讀字模型 %s 出錯（%s），%d 分鐘內讀圖改由主模型自己看", model, reason, wait // 60)
        owner_alerts.emit(ALERT_KIND, "ocr", f"讀字模型 {model} 出錯（{reason}），接下來 {int(wait // 60)} 分鐘讀圖改由主模型自己看。",
                          severity="warning")

    # ---------- 讀一張圖 ----------

    async def read(self, data: bytes, *, ocr_model: Optional[str], trace: str) -> ImageReading:
        s = self.settings
        deadline = self._clock() + s.image_max_seconds
        decoded = await asyncio.to_thread(partial(decode, max_pixels=s.max_image_pixels), data)
        if decoded.image is None:
            status, reason = _DECODE_PROBLEMS[decoded.problem]
            detail: dict[str, Any] = {"reason": reason}
            if decoded.problem == "too_big":
                detail["limit"] = s.max_image_pixels      # 上限放寬之後，上層照這個判斷要不要重讀
            return ImageReading("", NONE, "", status, detail)
        image = decoded.image
        width, height = image.size
        if min(width, height) < s.min_side or width * height < s.min_pixels:
            return ImageReading("", NONE, "", "skipped", {"reason": "太小", "size": [width, height]})
        rules = SliceRules(whole_max_pixels=s.whole_max_pixels, one_screen_ratio=s.one_screen_ratio,
                           slice_target_pixels=s.slice_target_pixels, max_pieces=s.max_pieces,
                           screen_scale=s.screen_scale, tile_pixels=s.tile_pixels)
        detail = {"size": [width, height]}

        text: Optional[str] = None
        engine, model = VISION, self._llm.resolve_request_model()
        # 呼叫端在讀之前問過 available_ocr，但同一篇的前一張可能剛讓讀字模型出錯：停用期間不再試，免得每張都等到逾時
        if ocr_model and not self.ocr_paused():
            try:
                text = await self._read_with_ocr(image, rules, data, ocr_model, trace, detail, deadline)
                engine, model = OCR, ocr_model
            except _OcrFailed as failed:
                self._ocr_failed(ocr_model, failed.__cause__ or failed)
                detail["ocr_error"] = type(failed.__cause__ or failed).__name__
        if text is None:
            text = await self._read_with_vision(image, replace(rules, screen_scale=1.0), model, trace, detail)

        text = traditional_glyphs(_clean(text))
        if not text:
            return ImageReading("", engine, model, "empty", detail)
        if len(text) < s.sparse_text_chars and width * height >= s.sparse_min_pixels:
            detail["mostly_graphic"] = True
        return ImageReading(text, engine, model, "ok", detail)

    # ---------- 讀字模型（可再由主模型分段） ----------

    async def _read_with_ocr(self, image, rules: SliceRules, data: bytes, ocr_model: str, trace: str,
                             detail: dict[str, Any], deadline: float) -> str:
        plan = await asyncio.to_thread(plan_slices, image, rules)
        _note_plan(plan, detail)
        texts, cut_short, out_of_time = await self._ocr_pieces(image, plan.pieces, ocr_model, trace, deadline)
        if cut_short and len(plan.pieces) == 1 and self._clock() < deadline:
            halves = await asyncio.to_thread(partial(plan_halves, scale=plan.pieces[0].scale), image, rules)
            texts, cut_short, out_of_time = await self._ocr_pieces(image, halves.pieces, ocr_model, trace, deadline)
            detail.update(pieces=len(halves.pieces), hard_cuts=halves.hard_cuts, split_again=True)
        if cut_short:
            detail["ocr_cut_short"] = True
        if out_of_time:
            detail.update(not_all_read=True, out_of_time=True)
        raw = "\n\n".join(part.strip() for part in texts if part.strip())
        if not raw:
            return ""
        if not self.settings.organize:
            detail["organized"] = False
            return raw
        return await self._organize(raw, data, trace, detail)

    async def _ocr_pieces(self, image, pieces: tuple[Slice, ...], ocr_model: str, trace: str,
                          deadline: float) -> tuple[list[str], bool, bool]:
        """每一塊各讀一次 →（每塊的文字, 有沒有哪一塊寫到長度上限, 是不是時間到了沒讀完）。
        第一塊一定讀；之後每一塊開始前看這張圖的時間（`deadline`）到了沒。"""
        s = self.settings
        texts: list[str] = []
        cut_short = False
        for index, piece in enumerate(pieces):
            if index and self._clock() >= deadline:
                return texts, cut_short, True
            jpeg = await asyncio.to_thread(render, image, piece)
            budget = s.ocr_context_tokens - math.ceil(piece.scaled_pixels(image.width) / s.ocr_pixels_per_token) \
                - _PROMPT_OVERHEAD_TOKENS
            if budget < s.ocr_min_output_tokens and len(pieces) == 1:
                return [], True, False          # 整張給放不下：直接改分兩塊，不白讀一次
            content = [
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode("ascii")}},
                {"type": "text", "text": s.ocr_prompt},
            ]
            try:
                reply = await self._llm.chat_raw(
                    model=ocr_model, messages=[{"role": "user", "content": content}], think=False, temperature=0.0,
                    max_tokens=max(256, budget), timeout=s.ocr_timeout_seconds, trace_id=f"{trace}-ocr{index}",
                    allow_empty=True, self_heal=False,
                )
            except _MODEL_ERRORS as exc:
                if is_disconnected(exc):
                    raise           # 整個後端連不上：不是讀字模型的問題，不停用它；主模型一樣連不上，交給上層停手
                raise _OcrFailed(str(exc)) from exc
            if reply.endswith(TRUNCATED_NOTE):
                cut_short = True
                reply = reply[: -len(TRUNCATED_NOTE)]
            texts.append(_tidy_piece(reply))
        return texts, cut_short, False

    async def _organize(self, raw: str, data: bytes, trace: str, detail: dict[str, Any]) -> str:
        """設定 `organize` 開著時，每張讀完都請主模型分段；做不到就回原文。"""
        organized = await self.organize(raw, data, trace=trace)
        if organized is None:
            detail["organized"] = False
            return raw
        return organized

    async def organize(self, raw: str, data: bytes, *, trace: str) -> Optional[str]:
        """主模型對照縮圖把讀字模型讀出來的字分段（哪些字屬於同一區、這一區是誰的）。
        提示詞檔讀不到、縮圖做不出來、主模型出錯都回 None：呼叫端照用原文，沒分段也比沒有好。"""
        s = self.settings
        template = hot_files.read_text(s.organize_prompt_path, label="讀圖整理的提示詞")
        small = await asyncio.to_thread(partial(fit_for_vision, formats=DOWNLOAD_FORMATS), data)
        if "{ocr}" not in template or not small:
            return None
        try:
            reply = await self._llm.chat_raw(
                model=self._llm.resolve_request_model(),
                messages=[{"role": "user", "content": template.replace("{ocr}", raw),
                           "images": [base64.b64encode(small).decode("ascii")]}],
                think=False, temperature=0.0, max_tokens=s.organize_max_tokens, timeout=s.organize_timeout_seconds,
                trace_id=f"{trace}-org",
            )
        except _MODEL_ERRORS as exc:
            logger.warning("讀圖：主模型分段失敗（%s），照用讀字模型的原文", backend_message(exc) or type(exc).__name__)
            return None
        reply = traditional_glyphs(_clean(reply))
        return reply or None

    # ---------- 主模型自己看圖 ----------

    async def _read_with_vision(self, image, rules: SliceRules, model: str, trace: str, detail: dict[str, Any]) -> str:
        """主模型自己看圖：不放大（照 `rules`，呼叫端給 `screen_scale=1`），最多看 `vision_max_pieces` 塊。
        什麼都沒寫算圖上沒有字（和讀字模型一樣），不當成出錯：當成出錯的話，沒字的圖每次都要重讀。"""
        s = self.settings
        plan = await asyncio.to_thread(plan_slices, image, rules)
        _note_plan(plan, detail)
        pieces = plan.pieces[: s.vision_max_pieces]
        if len(pieces) < len(plan.pieces):
            detail["not_all_read"] = True
        images = [base64.b64encode(await asyncio.to_thread(render, image, piece)).decode("ascii") for piece in pieces]
        prompt = hot_files.read_text(s.self_read_prompt_path, label="主模型看圖的提示詞").strip() or _DEFAULT_SELF_PROMPT
        return await self._llm.chat_raw(
            model=model, messages=[{"role": "user", "content": prompt, "images": images}], think=False, temperature=0.0,
            max_tokens=s.organize_max_tokens, timeout=s.organize_timeout_seconds, trace_id=f"{trace}-vis",
            allow_empty=True,
        )


def _tidy_piece(reply: str) -> str:
    """讀字模型一塊的輸出：拿掉程式碼框那幾行；只有一句英文說沒有字的，當成沒有字。"""
    text = "\n".join(line for line in reply.splitlines() if not _FENCE_LINE.match(line)).strip()
    return "" if _NO_TEXT_SENTENCE.match(text) else text


def _note_plan(plan: SlicePlan, detail: dict[str, Any]) -> None:
    """把這次怎麼切記進細節（讀字模型失敗改由主模型讀時，以後者為準）。"""
    detail.update(pieces=len(plan.pieces), hard_cuts=plan.hard_cuts)
    if plan.truncated:
        detail["not_all_read"] = True


def _clean(text: str) -> str:
    """去掉長度上限的註記與「圖上沒有文字」那一句，圈號的排版語法換回圈號。"""
    text = (text or "").strip()
    if text.endswith(TRUNCATED_NOTE):
        text = text[: -len(TRUNCATED_NOTE)].rstrip()
    if text.replace(NO_TEXT, "").strip() == "":
        return ""
    return _CIRCLED_MARKUP.sub(_circled, text)


def _circled(match: re.Match[str]) -> str:
    number = int(match.group(1))
    return _CIRCLED[number - 1] if 1 <= number <= len(_CIRCLED) else match.group(0)
