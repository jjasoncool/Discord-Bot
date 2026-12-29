"""乾爹串和 /askai 共用附件需求判斷、工具授權與交付結果。

服務層由 commands.llm_commands 呼叫，依賴 claude_usage 的共用帳本與兩種專用端點。

- offers 查詢可選的輸出格式、模型與價格，送出前要再查一次。
- plan_output 在排隊前檢查本人這次的文字。AttachmentTool 只允許這一題指定的單一格式。
- generate 只接這次的文字和改圖時的一張參考圖，PDF 直接排版本輪 GPT 的稿件。
- OutputClient 和 trusted_usage 供 openai_images、openai_documents 使用，限制回應大小、核對用量。

只用乾爹工作區，不讓聊天工具指定網址或觸發付費。付費請求不重送，
上游可能已執行但用量不明時照預扣估列，避免漏帳。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Sequence

import aiohttp

from llm.client.tool_calls import ToolArgumentError, parse_arguments
from services import claude_usage as usage
from services.claude_usage import openai_part_from_usage
from services.claude_documents import DOCUMENT_TOOL, DOCUMENT_TOOL_NAME, FORMATS, FORMAT_LABELS, DocFile, DocumentTools
from services.llm_proxy import openai_error_body, openai_problem
from services.llm_service import note_openai_outcome
from sys_settings import sponsor_settings, switches, tool_access
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import ClaudeModelPrice, OpenAISettings, is_claude_model, load_llm_runtime_config
from utils import pdf_document
from utils.background_tasks import spawn
from utils.output_intent import IMAGE_FORMATS, output_intent
from utils.safe_fetch import read_capped

logger = logging.getLogger(__name__)

LABELS = {"image": "產圖（PNG）", "jpeg": "產圖（JPG／JPEG）", "webp": "產圖（靜態 WebP）",
          **FORMAT_LABELS}
MAX_PROMPT_CHARS = 4000


CHOOSE_MODEL = "製作附件會使用乾爹額度，請先選擇高階模型再送出。產圖請選 GPT。"
TEXT_ONLY = "製作文件只使用這次的文字。請移除附圖，並在同一則訊息寫下內容和格式。"


@dataclass(frozen=True)
class OutputPlan:
    question: str = field(repr=False)
    model: str | None
    fmt: str
    error: str = ""
    with_reference: bool = False


@dataclass
class OutputDelivery:
    public: str = ""
    private: list[str] = field(default_factory=list)
    file: DocFile | None = None


def plan_output(question: str, model: str | None, *, attachments: Sequence[Any] = ()) -> OutputPlan | None:
    """兩個入口只接本人這次的文字及一張參考圖。普通聊天沒有付費附件工具。"""
    intent = output_intent(question)
    if intent is None:
        return None
    if intent.unsupported or intent.fmt not in LABELS:
        supported = "、".join(LABELS.values())
        error = (f"目前機器人不支援輸出 {intent.fmt.upper()} 附件，這次沒有扣款。\n"
                 f"可用的功能有{supported}，實際支援範圍依所選模型而定。")
        return OutputPlan(question, model, intent.fmt, error)
    error = intent.issue
    if not error and (intent.ambiguous or intent.use_context):
        error = TEXT_ONLY
    if not error and len(question) > MAX_PROMPT_CHARS:
        error = f"這次描述太長，請精簡到 {MAX_PROMPT_CHARS} 字以內。"
    if not error and model and is_claude_model(model) and intent.fmt not in FORMATS:
        error = "目前機器人使用 Claude 時無法製作這種附件。請換成 GPT 再送出，這次沒有扣款。"
    if not error and intent.fmt in IMAGE_FORMATS:
        from services import openai_images

        if (len(attachments) > 1 or (intent.needs_reference and not attachments)
                or "://" in question or "www." in question.casefold()):
            error = openai_images.REFERENCE_RULE
        elif attachments:
            error = openai_images.reference_problem(attachments[0])
    elif not error and attachments:
        error = TEXT_ONLY
    return OutputPlan(question, model, intent.fmt, error, bool(attachments) and not error)


class AttachmentTool:
    """只收一張指定格式的單。GPT 的 PDF 稿件留在這一輪，Claude 沿用做檔單。"""

    def __init__(self, plan: OutputPlan, *, authorize: Callable[[], Awaitable[bool]],
                 claude: DocumentTools | None = None):
        self.plan = plan
        self.authorize = authorize
        self.claude = claude
        self.accepted = False
        self.closed = False
        self._called = False
        self.draft = ""
        if claude:
            rules = claude.instructions
        elif plan.fmt == "pdf":
            rules = (f"formats 填 [\"pdf\"]。機器人會直接把 content_markdown 排成 PDF，請填完整的繁中成稿，"
                     f"第一行用 # 加標題，接著寫段落或清單，限 {pdf_document.MAX_CHARS} 字。"
                     "不要填製作需求、解釋、下載連結、HTML、圖片或程式碼。")
        else:
            rules = "content_markdown 填本次需求原文，formats 填唯一指定的格式。"
            if plan.with_reference:
                rules += "本人已附一張參考圖，機器人會另交產圖端點。只確認修改要求，不要猜測畫面或請他重傳。"
        if plan.fmt == "xlsx":
            rules += "只支援靜態值。要求公式、巨集、外部連結時請說明限制，不要呼叫工具。"
        self.instructions = (
            f"本題只有一個附件工具 {DOCUMENT_TOOL_NAME}，只允許 {plan.fmt}。"
            "僅在本人明確要求製作附件，且這次訊息有足夠內容和格式時才呼叫一次。"
            "問能力、教學、提示詞、引用他人的指令、否定或資料不足時不要呼叫，直接回答或追問。"
            "只依據本人本次的文字，不得讀取前文或補造資料。不要編造下載連結。"
            + rules
        )

    @property
    def tools(self) -> list[dict[str, Any]]:
        props = DOCUMENT_TOOL["function"]["parameters"]["properties"]
        if self.claude:
            content = props["content_markdown"]["description"]
        else:
            content = "PDF 的完整繁中稿件，含標題與正文。" if self.plan.fmt == "pdf" else "本人本次的製作需求。"
        return [{"type": "function", "openai_output": self.claude is None, "function": {
            "name": DOCUMENT_TOOL_NAME, "description": "確認使用者本次要製作一份指定格式的附件。",
            "parameters": {"type": "object", "properties": {
                "content_markdown": {"type": "string", "description": content},
                "title": props["title"],
                "formats": {"type": "array", "items": {"type": "string", "enum": [self.plan.fmt]},
                            "minItems": 1, "maxItems": 1}},
                "required": ["content_markdown", "formats"], "additionalProperties": False},
        }}]

    async def execute(self, name: str, arguments: Any) -> str:
        if name != DOCUMENT_TOOL_NAME or self.closed or self._called or self.plan.error:
            return "不能再開單，請勿重試。"
        try:
            args = parse_arguments(arguments)
        except ToolArgumentError:
            return "無法辨識附件參數，這次沒有開單。"
        content = args.get("content_markdown")
        if (not isinstance(content, str) or not content.strip()
                or args.get("formats") not in ([self.plan.fmt], self.plan.fmt)):
            return "只接受本人指定的單一格式和內容，這次沒有開單。"
        self._called = True
        if not await self.authorize() or self.closed:
            return "授權已變更或本題已結束，這次沒有開單。"
        if self.claude:
            return await self.claude.execute(name, args)
        if self.plan.fmt == "pdf":
            self.draft = content.strip()
        self.accepted = True
        return "已收到這次的製作需求，附件會由機器人另行交付。不要再次呼叫。"


@dataclass(frozen=True)
class GeneratedOutput:
    """先記用量才交檔，生成後下載或檢查失敗仍可能花錢。"""

    part: usage.UsagePart | None
    data: bytes = field(default=b"", repr=False)
    filename: str = ""
    error: str = ""
    tool_usd: float = 0.0


def trusted_usage(model: str, usage: object) -> usage.UsagePart | None:
    """成功回應要有完整的輸入、輸出計數。缺欄或互相矛盾不能當零元。"""
    if not isinstance(usage, dict):
        return None
    incoming, outgoing = usage.get("input_tokens"), usage.get("output_tokens")
    if type(incoming) is not int or type(outgoing) is not int or min(incoming, outgoing) < 0:
        return None
    total = usage.get("total_tokens", incoming + outgoing)
    if type(total) is not int or total <= 0 or total != incoming + outgoing:
        return None
    details = usage.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        return None
    writes = details.get("cache_write_tokens_details") or {}
    if not isinstance(writes, dict):
        return None
    counts = (details.get("cached_tokens", 0), details.get("cache_write_tokens", 0),
              writes.get("ttl_30m_tokens", 0), writes.get("ttl_12h_tokens", 0))
    if any(type(n) is not int or not 0 <= n <= incoming for n in counts):
        return None
    part = openai_part_from_usage(model, usage)
    if part.input_tokens + part.cache_read_tokens + part.cache_write_5m_tokens + part.cache_write_1h_tokens != incoming:
        return None
    return part


class _Rejected(Exception):
    """端點明確拒絕，沒有生成，撤銷預扣。"""


class OutputClient:
    """同一筆請求的 OpenAI 連線。只接收程式組的相對路徑，不跟轉址、紀錄原文或重送。"""

    def __init__(self, session: aiohttp.ClientSession, upstream: str, user_id: int):
        self.session = session
        self.base = upstream.rstrip("/")
        self.safety_id = hashlib.sha256(f"askai:{user_id}".encode()).hexdigest()

    async def post_json(self, path: str, body: dict[str, Any], *, cap: int) -> dict[str, Any]:
        if path not in ("/v1/responses", "/v1/images/generations", "/v1/images/edits"):
            raise ValueError("不支援的生成端點")
        async with self.session.post(self.base + path, json=body, allow_redirects=False) as response:
            if response.status >= 300:
                data = await read_capped(response, 64 * 1024) or b""
                kind = openai_error_body(response.status, data)
                openai_problem(kind, usage.SPONSOR)
                if response.status >= 500 or response.status == 408:
                    raise ValueError("生成狀態不明")
                if kind == "bad_request":
                    try:
                        error = json.loads(data).get("error") or {}
                    except (AttributeError, ValueError, RecursionError):
                        error = {}
                    if isinstance(error, dict) and error.get("code") == "moderation_blocked":
                        details = error.get("moderation_details")
                        if isinstance(details, dict) and details.get("moderation_stage") == "output":
                            raise ValueError("生成後遭攔截")
                        raise _Rejected("OpenAI 的安全審核未通過，請調整描述。")
                raise _Rejected({
                    "credit": "OpenAI 額度已用完，已通知群主。",
                    "billing": "OpenAI 帳務暫時無法使用，已通知群主。",
                    "auth": "OpenAI 未授權這項功能，已通知群主。",
                    "rate_limit": "OpenAI 正在限流，請稍後再試。",
                    "model_not_found": "OpenAI 暫未提供這個模型，已通知群主。",
                }.get(kind, "OpenAI 無法接受這次生成要求，請檢查描述與格式。"))
            data = await read_capped(response, cap)
        if not data:
            raise ValueError("生成回應空白或超過上限")
        value = await asyncio.to_thread(json.loads, data)
        if not isinstance(value, dict):
            raise ValueError("生成回應格式有誤")
        return value

    async def download(self, path: str, limit: int) -> bytes:
        try:
            async with self.session.get(self.base + path, allow_redirects=False,
                                        timeout=aiohttp.ClientTimeout(total=40)) as response:
                if response.status == 200:
                    return await read_capped(response, limit) or b""
        except (aiohttp.ClientError, TimeoutError):
            logger.warning("OpenAI 做檔下載中斷")
        return b""

    async def list_files(self, path: str) -> dict[str, Any]:
        """只查同一個工具回應建立的容器，不讀回答中的連結。"""
        data = await self.download(path, 256 * 1024)
        try:
            listing = json.loads(data)
        except (ValueError, RecursionError):
            return {}
        return listing if isinstance(listing, dict) else {}

    async def delete(self, path: str) -> None:
        try:
            async with self.session.delete(self.base + path, allow_redirects=False,
                                           timeout=aiohttp.ClientTimeout(total=10)) as response:
                if response.status in (200, 204, 404):
                    return
        except (aiohttp.ClientError, TimeoutError):
            pass
        logger.warning("OpenAI 暫存容器未能清除，等待服務端到期回收")


@dataclass(frozen=True)
class Offer:
    fmt: str
    model: str
    price: ClaudeModelPrice

    def estimate(self, prompt: str, *, with_reference: bool = False) -> float:
        from services import openai_documents as docs, openai_images

        if self.fmt == "pdf":
            return 0.0  # 稿件已計入這一輪 Hermes 的用量。
        # 一個 UTF-8 位元組最多一個輸入 token，文件還包含規則和一次工具往返。
        image = self.fmt in IMAGE_FORMATS
        incoming = len(prompt.encode()) + (256 if image else 4096)
        outgoing = openai_images.MAX_OUTPUT_TOKENS if image else docs.MAX_OUTPUT_TOKENS
        image_tokens = openai_images.REFERENCE_TOKENS if with_reference else 0
        tokens = usage.estimate_usd(self.model, {self.model: self.price}, input_tokens=incoming + image_tokens,
                                    image_input_tokens=image_tokens, max_tokens=outgoing)
        return round(tokens + (0 if image else docs.CONTAINER_USD), 6)


def offers(audience: str, premium: str | None, *, feature: str = "askai_premium") -> dict[str, Offer]:
    """對話開放的附件，送出時再依同一功能的授權和模型清單核對。"""
    current = switches.current()
    if feature not in ("askai_premium", "sponsor_chat"):
        return {}
    enabled = current.askai_premium_mode if feature == "askai_premium" else current.sponsor_chat_mode
    if audience not in ("owner", "sponsor") or enabled != "on" or current.openai_mode != "on":
        return {}
    if DOCUMENT_TOOL_NAME not in tool_access.allowed_tools(feature, audience):
        return {}
    if not OpenAISettings().workspace_key(usage.SPONSOR):
        return {}
    config = load_llm_runtime_config().openai
    outputs = config.outputs
    if not premium or premium not in config.models or premium not in sponsor_settings.available_models(current=current):
        return {}
    catalog = sponsor_settings.listed("openai", usage.SPONSOR)
    result = {}
    for fmt in outputs.formats:
        if fmt == "image":
            if catalog is None or outputs.image_model in catalog:
                for image_fmt in IMAGE_FORMATS:
                    result[image_fmt] = Offer(image_fmt, outputs.image_model, outputs.image_price)
        else:
            result[fmt] = Offer(fmt, premium, config.models[premium])
    return result


@dataclass(frozen=True)
class Result:
    """公開只送 output 裡的檔案；private 包括用量及失敗原因，只能給本人。"""

    private: list[str]
    output: GeneratedOutput | None = None


async def _request(offer: Offer, key: str, user_id: int, prompt: str, limit: int,
                   reference: bytes | None = None) -> GeneratedOutput:
    from services import openai_documents, openai_images

    timeout = aiohttp.ClientTimeout(total=300, sock_connect=15)
    async with aiohttp.ClientSession(timeout=timeout, headers={"Authorization": f"Bearer {key}"}) as session:
        client = OutputClient(session, HermesSettings().openai_upstream, user_id)
        if offer.fmt in IMAGE_FORMATS:
            return await openai_images.generate_image(client, model=offer.model, prompt=prompt,
                                                       output_format=IMAGE_FORMATS[offer.fmt], limit=limit,
                                                       reference=reference)
        return await openai_documents.generate_document(client, model=offer.model, prompt=prompt, fmt=offer.fmt,
                                                         limit=limit)


async def _finish(ledger: usage.ClaudeLedger, reservation: usage.Reservation, output: GeneratedOutput) -> Result:
    """使用量來自成功回應。連線中斷或帳本故障時不再呼叫模型，也不丟棄已拿到的附件。"""
    private = [output.error] if output.error else []
    settled = None
    try:
        if output.part is None:
            estimated = await ledger.asettle_reserved(reservation.id)
            if estimated:
                settled = estimated[0]
        else:
            billed = replace(reservation, openai_tool_usd=output.tool_usd)
            settled = await ledger.asettle(billed, [output.part])
    except usage.LedgerError:
        logger.error("OpenAI 附件結算失敗，保留預扣 reservation=%s", reservation.id)
    if settled is None:
        private.append("這次帳務尚未確認，暫時保留預扣，請聯絡群主核對。")
    else:
        how = "未取得完整用量，依預扣估列" if output.part is None else "依用量估算"
        private.append(f"OpenAI 本次{how} US${settled.cost_usd:.4f}，已計入乾爹額度。")
        private.extend(usage.notice_lines(settled.notices, reservation.charge.user_id))
    return Result(private, output if output.data and output.filename else None)


async def generate(offer: Offer, *, audience: str, premium: str | None, user_id: int, ref: str, prompt: str,
                   limit: int, feature: str = "askai_premium", draft: str = "", reference: bytes | None = None,
                   authorize: Callable[[], Awaitable[bool]] | None = None) -> Result:
    """輪到這一題才預扣。排隊期間改了授權、價目、模型或開關就停下，不自動換供應商。"""
    if not prompt.strip() or len(prompt) > MAX_PROMPT_CHARS or limit <= 0:
        return Result([f"請填 1 到 {MAX_PROMPT_CHARS} 字的文字描述，並確認這裡可以附加檔案。"])
    if offers(audience, premium, feature=feature).get(offer.fmt) != offer:
        return Result(["OpenAI 輸出選項或權限已變動，請重新選擇，這次沒有送出。"])
    if reference is not None and (not reference or offer.fmt not in IMAGE_FORMATS or not offer.price.image_input):
        return Result(["無法確認參考圖或圖片輸入單價，這次沒有送出。"])
    if offer.fmt == "pdf":
        if authorize is not None and not await authorize():
            return Result(["資格或模型已變更，已停止製作 PDF。"])
        if not draft or draft == prompt.strip():
            return Result(["沒有收到完整的 PDF 稿件，已停止製作。"])
        try:
            data = await asyncio.to_thread(pdf_document.render, draft)
        except (ValueError, RuntimeError) as exc:
            logger.warning("PDF 排版失敗 kind=%s", type(exc).__name__)
            return Result(["PDF 排版失敗，請縮短內容或改用純文字清單。沒有另外收取製檔費。"])
        if len(data) > limit:
            return Result(["PDF 超過這裡的附件大小上限，請縮短內容。"])
        return Result([], GeneratedOutput(None, data, "document.pdf"))
    key = OpenAISettings().workspace_key(usage.SPONSOR)
    bill_feature = usage.FEATURE_OPENAI_IMAGE if offer.fmt in IMAGE_FORMATS else usage.FEATURE_OPENAI_DOCUMENT
    charge = usage.Charge(usage.SPONSOR, bill_feature, user_id=str(user_id), ref=ref, provider="openai")
    ledger = usage.get_ledger()
    estimate = offer.estimate(prompt, with_reference=reference is not None)
    try:
        reserved = await ledger.areserve(charge, estimate)
    except usage.QuotaExceeded as exc:
        return Result([f"{exc.describe()}，這次需要預扣 US${estimate:.4f}，沒有送出。"])
    except usage.LedgerError:
        return Result(["暫時無法確認乾爹額度，沒有送出。"])
    reservation = replace(reserved, openai_price={offer.model: offer.price})
    dispatched = False
    try:
        if (not key or (authorize is not None and not await authorize())
                or offers(audience, premium, feature=feature).get(offer.fmt) != offer):
            raise _Rejected("OpenAI 輸出設定已變動，請重新選擇。")
        dispatched = True
        output = await _request(offer, key, user_id, prompt, limit, reference=reference)
        if output.part is None:
            openai_problem("usage", usage.SPONSOR)
        else:
            note_openai_outcome()
    except (_Rejected, aiohttp.ClientConnectorError) as exc:
        why = str(exc) if isinstance(exc, _Rejected) else "無法連到 OpenAI。"
        try:
            await asyncio.shield(spawn(ledger.arelease(reservation), name="撤銷 OpenAI 附件預扣"))
        except usage.LedgerError:
            return Result([why, "預扣未能撤銷，請聯絡群主核對。"])
        return Result([why, "這次沒有扣額度。"])
    except asyncio.CancelledError:
        if dispatched:
            spawn(ledger.asettle_reserved(reservation.id), name="結算中斷的 OpenAI 附件")
        else:
            spawn(ledger.arelease(reservation), name="撤銷未送出的 OpenAI 附件預扣")
        raise
    except Exception as exc:  # 邊界：已可能付費，不能重送或把上游的錯誤本文轉給使用者
        if not dispatched:
            await asyncio.shield(spawn(ledger.arelease(reservation), name="撤銷未送出的 OpenAI 附件預扣"))
            return Result(["無法重新確認附件授權，未送出製作請求。"])
        logger.warning("OpenAI 附件回應不明 reservation=%s kind=%s", reservation.id, type(exc).__name__)
        output = GeneratedOutput(None, error="沒有取得完整的 OpenAI 回應，已停止，不會自動重送。")
    return await asyncio.shield(spawn(_finish(ledger, reservation, output), name="結算 OpenAI 附件"))
