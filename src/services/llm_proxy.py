"""給 Hermes 用的模型端點：掛在通知伺服器上的 `/v1/models` 與 `/v1/chat/completions`，
驗金鑰、擋模型名、排 GPU 閘門之後把請求原樣轉給 Lemonade；另有 Claude 轉送端點（`ClaudeRelay`）：Hermes 打 Claude
一律經這裡，金鑰、記帳、預算都在 bot。

架構定位：服務層（`services`），不 import discord。上層：`services.notify_server`（把路由掛到它的 aiohttp app）。
下層：`services.llm_service`（模型名稱、推 ctx）、`llm.client.http_client`（原樣送出）、`llm.client.gpu_gate`（閘門）。

介面：
- `LlmProxy(settings, llm=, client=, gate=)`：`add_routes(app)` 掛兩條路由；`handle_models`、`handle_chat` 是 aiohttp 處理函式。
- `allowed_models()`：目前放行的模型名稱（bot 正在用的那個）。
- `ClaudeRelay(settings, jobs=, ledger=, ...)`：`add_routes(app)` 掛 `/{sponsor|nightly}/v1/messages` 與 `/{…}/v1/models`
  （Anthropic 格式；Hermes 兩個 provider 各用一個網址，網址決定算哪個工作區）。
- `RelayJob`／`RelayJobs`／`RELAY_JOBS`：進行中的 Hermes 工作（工作編號 → 算誰的、放行哪顆模型、預算、已花多少）。
  bot 送工作給 Hermes 前登記、結束後拿掉；轉送端點只放行登記過的。
- `prepare_relay_body(body)`／`relay_betas(raw, binding=)`：轉送前一定做的刪改。

規則：
- 只認 `Authorization: Bearer <HERMES_API_KEY>`；通知端點的 `X-Notify-Secret` 在這裡無效，反過來也一樣。
- 模型名不是 bot 正在用的那個一律 400：Lemonade 一次只載得下一顆大模型，放行別的名字等於讓它再載一顆。
- 整段回應（含串流）都拿著 GPU 閘門，和插話、/askai 排同一個隊；串流每寫出一塊就續租，租約到期代表卡住、放鎖。
- 不重試、不改請求內容（溫度、思考開關都照對方給的）；只補 `max_tokens` 上限與串流的 `stream_options.include_usage`。
- 每次請求記一行 `llm_usage`（功能名 hermes），和 bot 自己的請求同一個檔。
- Claude 轉送端點：只認 `x-api-key: <HERMES_RELAY_KEY>`（Anthropic 套件送的是這個）；工作編號在 `relay_job_header`
  （Hermes 的 `session_affinity_header`），沒有或不認得就拒絕並通知群主，不扣任何人的額度；模型只放行那件工作選的。
  每次都做一樣的刪改：拿掉取樣參數（新模型收到就 400）、快速模式與指定地區（加價）、Anthropic 代連 MCP 與程式執行容器、
  官方換手重試、伺服器端工具（網搜、抓網頁、跑程式：會繞過每天 10 次與名字檢查；Hermes 也認不得那些回應區塊）；強制
  叫工具改成 auto（新模型收到就 400）；思考是 adaptive（或沒寫）就補「對不上的思考區塊丟掉、不要 400」（新帳號改過
  歷史會被拒，Hermes 壓縮後一定會改到）。不拿 GPU 閘門。
- 輸出上限：Hermes 每次都要 128K（沒有設定能改），轉送前夾到那件工作的 `max_output_tokens`；那件工作剩下的預算付不起
  這個上限時，再夾到付得起的量（至少 `_MIN_OUTPUT_TOKENS`，連這都付不起才 402），收尾那一輪才寫得出報告。夾小的代價是
  回答被截斷時 Hermes 會自己續寫。
- 記帳：送出前用本文大小估輸入、加上這次輸出上限的輸出費用（`claude_usage.estimate_usd`），照工作區預扣
  （`ClaudeLedger`），一次呼叫就不會超出預算與額度；超過任何一個上限都回 402
  `billing_error`、`x-should-retry: false`（回 429 Hermes 會一直重送）；回來後照 `message_start` 的輸入、快取與最後一個
  `message_delta` 的輸出結算。結算丟到背景：對方中途斷線時處理函式會被取消，已經收到的用量照樣記。上游回錯（4xx、5xx）
  撤銷預扣；送出了卻一點用量都沒收到（對方中途斷線、被叫停）時照輸入的估計結算：輸入可能已經算錢了，輸出還沒開始，
  不保留輸出那一半。用量帳寫不進去就拒絕、通知群主。

例外與決策：
- 等閘門最多 `proxy_max_wait_seconds`，超過回 503＋Retry-After：Hermes 自己會退避重試，在外面等比在 bot 裡排一長串好。
- 正在產圖（`imagegen_busy`）直接回 503：那是數十分鐘的獨佔，不值得排。
- 放在 bot 行程而不是另開容器：讓位（`stream_busy`）在同一行程才看得到，`llm_usage` 也在同一個檔。
- bot 之後呼叫 Hermes 時**不能拿著 GPU 閘門**：Hermes 會回頭打這裡要同一把鎖，行程內的鎖沒有等待上限，會互等到逾時。
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Optional

import aiohttp
from aiohttp import web

from llm.client.http_client import LlmAPIError, LlmHttpClient, is_unreachable
from llm.client.gpu_gate import GpuBusy, gpu_exclusive, imagegen_busy, wait_at_most
from llm.client.backend_admin import admin_for
from services.claude_usage import (
    SPONSOR, Charge, ClaudeLedger, LedgerError, Notice, QuotaExceeded, Reservation, UsagePart, estimate_usd, get_ledger,
    part_from_usage,
)
from services.llm_service import LLM_SERVICE_SETTINGS, LLMService, log_llm_usage, note_claude_outcome
from sys_settings import switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import LLM_RUNTIME_CONFIG_PATH, ClaudeModelPrice, ClaudeSettings, load_llm_runtime_config
from utils import owner_alerts
from utils.background_tasks import spawn

logger = logging.getLogger(__name__)

_BEARER = "Bearer "
_SSE_DATA = "data: "


def _error(status: int, message: str, *, code: str, retry_after: int | None = None) -> web.Response:
    """OpenAI 風格的錯誤本文：客戶端照 `error.code` 與狀態碼決定要不要重試。"""
    headers = {"Retry-After": str(retry_after)} if retry_after is not None else None
    kind = "invalid_request_error" if status < 500 else "server_error"
    return web.json_response({"error": {"message": message, "type": kind, "code": code}}, status=status, headers=headers)


def _upstream_error_body(exc: LlmAPIError) -> dict[str, Any]:
    """後端回的非 2xx：本文是 JSON 就原樣交回去（客戶端看得懂 OpenAI 格式的錯），不是就包一層。"""
    try:
        parsed = json.loads(exc.detail)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    return {"error": {"message": exc.detail or str(exc), "type": "server_error", "code": "upstream_error"}}


class LlmProxy:
    def __init__(
        self,
        settings: HermesSettings,
        *,
        llm: LLMService | None = None,
        client: LlmHttpClient | None = None,
        gate: Callable[..., Any] = gpu_exclusive,
    ) -> None:
        self.settings = settings
        self._llm = llm or LLMService()
        self._timeout = float(LLM_SERVICE_SETTINGS.llm_timeout)
        if client is None:
            try:
                backend = load_llm_runtime_config(LLM_SERVICE_SETTINGS.llm_runtime_model_path).backend
            except RuntimeError:   # 缺檔或壞檔：當作沒有管理 API 的後端，照樣能轉送
                backend = None
            base_url = LLM_SERVICE_SETTINGS.llm_base_url
            client = LlmHttpClient(base_url=base_url, timeout=self._timeout, admin=admin_for(backend, base_url))
        self._client = client
        self._gate = gate

    def add_routes(self, app: web.Application) -> None:
        app.router.add_get("/v1/models", self.handle_models)
        app.router.add_post("/v1/chat/completions", self.handle_chat)

    def allowed_models(self) -> set[str]:
        return {self._llm.resolve_request_model()}

    def _authorized(self, request: web.Request) -> bool:
        header = request.headers.get("Authorization", "")
        if not header.startswith(_BEARER):
            return False
        # 用 bytes 比：str 版的 compare_digest 只收 ASCII，標頭帶非 ASCII 會變 TypeError、沒驗證的請求就打出 500
        token = header[len(_BEARER):].encode("utf-8", "surrogateescape")
        return hmac.compare_digest(token, self.settings.api_key.encode("utf-8"))

    async def handle_models(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _error(401, "金鑰不符", code="unauthorized")
        data = [{"id": name, "object": "model", "owned_by": "local"} for name in sorted(self.allowed_models())]
        return web.json_response({"object": "list", "data": data})

    async def handle_chat(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            logger.warning("拒絕模型請求：金鑰不符 remote=%s", request.remote)
            return _error(401, "金鑰不符", code="unauthorized")
        try:
            # 本文上限只放大這個端點（長 context 的對話會超過 aiohttp 預設的 1 MiB），/notify 維持預設
            body = await request.clone(client_max_size=self.settings.proxy_max_body_bytes).json()
        except web.HTTPRequestEntityTooLarge:
            return _error(413, "請求本文太大", code="body_too_large")
        except Exception:  # 邊界：對外的一次請求，本文壞掉只回 400
            return _error(400, "請求本文不是 JSON", code="invalid_json")
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return _error(400, "缺少 messages", code="invalid_request")

        model = str(body.get("model") or "")
        allowed = self.allowed_models()
        if model not in allowed:
            return _error(400, f"模型 {model!r} 不在白名單，只放行 {sorted(allowed)}", code="model_not_found")

        cap = self.settings.proxy_max_tokens
        # llama.cpp 以 n_predict 優先蓋掉 max_tokens、OpenAI 的 max_completion_tokens 也等價：三個一起夾、只留 max_tokens，
        # 不然帶 n_predict:-1 就能繞過上限寫到 ctx 填滿（租約每塊都續、擋不住）
        requested = [body.pop(key, None) for key in ("max_tokens", "n_predict", "max_completion_tokens")]
        valid = [v for v in requested if isinstance(v, int) and not isinstance(v, bool) and v > 0]
        body["max_tokens"] = min(min(valid), cap) if valid else cap
        stream = bool(body.get("stream"))
        if stream:
            options = dict(body.get("stream_options") or {})
            options["include_usage"] = True
            body["stream_options"] = options

        if imagegen_busy():
            return _error(503, "正在產圖，顯示卡被占用", code="gpu_busy", retry_after=self.settings.proxy_retry_after_seconds)

        trace = f"hermes-{int(time.time() * 1000)}"
        lease_seconds = self._timeout + self.settings.proxy_lease_extra_seconds
        try:
            async with contextlib.AsyncExitStack() as stack:
                try:
                    lease = await stack.enter_async_context(
                        wait_at_most(self._gate("hermes", lease_seconds=lease_seconds), self.settings.proxy_max_wait_seconds))
                except GpuBusy:
                    logger.warning("模型請求等 GPU 閘門超過 %.0f 秒，回 503 trace=%s", self.settings.proxy_max_wait_seconds, trace)
                    return _error(503, "顯示卡忙碌，請稍後重試", code="gpu_busy",
                                  retry_after=self.settings.proxy_retry_after_seconds)
                await self._llm.ensure_model_loaded(model)
                if lease is not None:
                    lease.renew()   # 冷載入可能吃掉大半租約；載入完成是可觀測的進展
                if stream:
                    return await self._stream(request, body, model, trace, lease)
                completion = await self._client.chat_completion_raw(body, timeout=self._timeout)
                log_llm_usage(trace, model, completion)
                return web.json_response(completion)
        except LlmAPIError as exc:
            if exc.status in (401, 403):
                # 原樣透傳 401 對方會以為是自己給 bot 的金鑰錯；這是後端在拒絕 bot，換成 502 並標明
                logger.warning("模型後端拒絕驗證 HTTP %s trace=%s", exc.status, trace)
                return _error(502, f"模型後端拒絕驗證（HTTP {exc.status}）", code="upstream_auth")
            # 後端回非 2xx：狀態碼與本文原樣交回去，對方才知道是請求的問題還是後端的問題
            return web.json_response(_upstream_error_body(exc), status=exc.status or 502)
        except Exception as exc:  # 邊界：對外的一次請求，連不上、逾時在這裡轉成狀態碼
            if is_unreachable(exc):
                logger.warning("模型請求轉發失敗（後端連不上或逾時）trace=%s: %s", trace, exc)
                return _error(503, f"模型後端連不上或逾時: {exc}", code="backend_unavailable",
                              retry_after=self.settings.proxy_retry_after_seconds)
            logger.exception("模型請求轉發失敗 trace=%s", trace)
            return _error(500, f"轉發失敗: {exc}", code="proxy_error")

    async def _stream(self, request: web.Request, body: dict[str, Any], model: str, trace: str, lease: Any) -> web.StreamResponse:
        """把後端的 SSE 一行一行原樣寫給對方；進入串流前後端已回 2xx（非 2xx 在 `chat_completion_stream` 就丟出去）。

        送出 200 之後出錯只能在串流裡講：寫一個 `data: {"error": …}` 再結束。對方斷線就直接收工（閘門照放）。
        """
        async with self._client.chat_completion_stream(body, timeout=self._timeout) as upstream:
            response = web.StreamResponse(status=200, headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
            await response.prepare(request)
            usage_chunk: dict[str, Any] = {}
            last_blank = True   # SSE 的 event 以空行結束；錯誤塊要寫在新的 event 裡，不能黏在前一個 data 行後面
            try:
                async for line in upstream.aiter_lines():
                    await response.write((line + "\n").encode("utf-8"))
                    last_blank = line == ""
                    if lease is not None:
                        lease.renew()
                    if line.startswith(_SSE_DATA) and ('"usage"' in line or '"timings"' in line):
                        try:
                            chunk = json.loads(line[len(_SSE_DATA):])
                        except ValueError:
                            continue
                        if isinstance(chunk, dict):
                            for key in ("usage", "timings"):
                                if chunk.get(key):
                                    usage_chunk[key] = chunk[key]
            except (ConnectionResetError, ConnectionError):
                logger.info("模型請求的對方中途斷線 trace=%s", trace)
                return response
            except Exception as exc:  # 邊界：200 已經送出，只能在串流裡回報
                logger.warning("模型請求串流中斷 trace=%s: %s", trace, exc)
                with contextlib.suppress(ConnectionResetError, ConnectionError):
                    payload = {"error": {"message": str(exc), "type": "server_error", "code": "stream_failed"}}
                    prefix = "" if last_blank else "\n"
                    await response.write((prefix + _SSE_DATA + json.dumps(payload, ensure_ascii=False) + "\n\n").encode("utf-8"))
            with contextlib.suppress(ConnectionResetError, ConnectionError):
                await response.write_eof()
        log_llm_usage(trace, model, usage_chunk)
        return response


# ── Claude 轉送端點：Hermes 經這裡打 Claude（Anthropic 格式），金鑰、記帳、預算都在 bot ──

#: 一定拿掉的欄位（見模組說明的規則）
_DROP_FIELDS = ("temperature", "top_p", "top_k", "speed", "inference_geo", "mcp_servers", "container", "fallbacks")
#: 不轉的 beta：快速模式（兩倍價）、官方換手重試（Hermes 認不得回應裡的 fallback 區塊）
_DROP_BETA_PREFIXES = ("fast-mode", "server-side-fallback")
#: 「對不上的思考區塊丟掉、不要 400」要的 beta
THINKING_BINDING_BETA = "thinking-binding-controls-2026-08-01"
#: 回給 Hermes 的上游回應標頭：Anthropic 套件照這些決定要不要重試、怎麼退避
_PASS_HEADERS = ("request-id", "retry-after", "x-should-retry", "content-type")
_PASS_HEADER_PREFIXES = ("anthropic-ratelimit-",)
#: 沒帶 anthropic-version 時用的版本
_DEFAULT_API_VERSION = "2023-06-01"
#: 預算快用完時，這次呼叫的輸出上限最少夾到多少（再少寫不出一段像樣的回答，不如直接 402 讓那件收尾）
_MIN_OUTPUT_TOKENS = 1024
#: 估輸入 token：本文幾個位元組算一個 token（中文一個字三個位元組、大約一個 token；英文會估多，預扣寧可多）
_BYTES_PER_TOKEN = 3


@dataclass
class RelayJob:
    """一件交給 Hermes 的工作：算誰的、只放行哪顆模型、最多花多少；`spent_usd` 是到目前為止結算過的，
    `notices` 是結算時新跨過的提醒門檻（交給送工作的那邊轉告乾爹），`sources` 是這件工作用到的 Claude 網搜來源
    （交報告時要附上），`settling` 是還在轉送中或結算還沒寫完的請求數（交報告前等它歸零，花費才準）。"""

    charge: Charge
    model: str
    budget_usd: float
    #: 這件工作每次叫 Claude 的輸出上限（token）：轉送時夾到這個數、預扣時照這個數算輸出費用
    max_output_tokens: int
    spent_usd: float = 0.0
    notices: list[Notice] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    settling: int = 0
    #: 最近一次請求的預扣估計：收尾要提早一次請求的量（下一次多半差不多大），不然收尾那一輪會被預算擋下
    last_estimate_usd: float = 0.0
    warned_missing_thinking: bool = False


#: 剛結束的工作記多久（秒）：這段期間 Hermes 還打進來（被叫停的工作收尾中）只記 log，不當成設定錯誤通知群主
_RECENT_SECONDS = 3600


class RelayJobs:
    """進行中的 Hermes 工作：工作編號 → `RelayJob`；另外記別名（Hermes 打轉送時標頭帶的其他值）→ 工作編號，
    與剛結束的工作的編號與別名（`recently_finished`）。"""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._jobs: dict[str, RelayJob] = {}
        self._aliases: dict[str, str] = {}
        self._recent: dict[str, float] = {}
        self._clock = clock

    def register(self, job_id: str, job: RelayJob, aliases=()) -> None:
        self._jobs[job_id] = job
        for alias in aliases:
            if alias != job_id:
                self._aliases[alias] = job_id

    def unregister(self, job_id: str) -> Optional[RelayJob]:
        now = self._clock()
        self._recent = {key: at for key, at in self._recent.items() if now - at < _RECENT_SECONDS}
        for alias in [a for a, target in self._aliases.items() if target == job_id]:
            del self._aliases[alias]
            self._recent[alias] = now
        job = self._jobs.pop(job_id, None)
        if job is not None:
            self._recent[job_id] = now
        return job

    def recently_finished(self, key: str) -> bool:
        """這個編號或別名的工作是不是一小時內才結束（不是設定錯誤）。"""
        at = self._recent.get(key)
        return at is not None and self._clock() - at < _RECENT_SECONDS

    def get(self, key: str) -> Optional[RelayJob]:
        """標頭帶的值 → 工作：工作編號或別名都認得。"""
        return self._jobs.get(self._aliases.get(key, key))

    def only(self) -> Optional[tuple[str, RelayJob]]:
        """正好一件工作在跑就回（工作編號, 工作）；沒有或不只一件回 None（分不出是哪件叫的）。"""
        return next(iter(self._jobs.items())) if len(self._jobs) == 1 else None


#: bot 共用的那一份
RELAY_JOBS = RelayJobs()


def _anthropic_error(status: int, kind: str, message: str, *, retry: Optional[bool] = None,
                     extra: Optional[dict[str, Any]] = None) -> web.Response:
    """Anthropic 格式的錯誤：Anthropic 套件照 `error.type` 與狀態碼分類，`x-should-retry` 決定要不要重試。"""
    headers = {"x-should-retry": "true" if retry else "false"} if retry is not None else None
    return web.json_response({"type": "error", "error": {"type": kind, "message": message, **(extra or {})}},
                             status=status, headers=headers)


def _quota_error(message: str) -> web.Response:
    """額度不夠：402 `billing_error`，Hermes 歸成付款問題、不重試（回 429 它會一直退避重送）。"""
    return _anthropic_error(402, "billing_error", message, retry=False, extra={"code": "terminal_quota_exhausted"})


def _kept_tool(tool: Any) -> bool:
    """自己的工具（沒寫 type 或 custom）照轉；伺服器端工具（網搜、抓網頁、跑程式…）拿掉。"""
    return isinstance(tool, dict) and tool.get("type") in (None, "custom")


def prepare_relay_body(body: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """轉送前一定做的刪改，回（改好的本文, 拿掉或改了什麼）。每次都做一樣的事：依情況切換會讓快取與思考區塊的綁定失效。"""
    out = dict(body)
    changed = [key for key in _DROP_FIELDS if key in out]
    for key in changed:
        out.pop(key)
    tools = out.get("tools")
    if isinstance(tools, list):
        changed += [f"tool:{tool.get('type') if isinstance(tool, dict) else '?'}" for tool in tools if not _kept_tool(tool)]
        kept = [tool for tool in tools if _kept_tool(tool)]
        if kept:
            out["tools"] = kept
        else:
            out.pop("tools")
            out.pop("tool_choice", None)
    choice = out.get("tool_choice")
    if isinstance(choice, dict) and choice.get("type") in ("any", "tool"):
        changed.append(f"tool_choice:{choice['type']}")
        auto: dict[str, Any] = {"type": "auto"}
        if "disable_parallel_tool_use" in choice:
            auto["disable_parallel_tool_use"] = choice["disable_parallel_tool_use"]
        out["tool_choice"] = auto
    thinking = out.get("thinking", {"type": "adaptive"})
    if isinstance(thinking, dict) and thinking.get("type") == "adaptive":
        out["thinking"] = {**thinking, "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
    return out, changed


def relay_betas(raw: str, *, binding: bool) -> str:
    """要轉給上游的 beta 清單：拿掉快速模式與官方換手重試；補了思考區塊綁定的就加它的 beta。"""
    betas = [beta.strip() for beta in (raw or "").split(",")
             if beta.strip() and not beta.strip().startswith(_DROP_BETA_PREFIXES)]
    if binding and THINKING_BINDING_BETA not in betas:
        betas.append(THINKING_BINDING_BETA)
    return ",".join(betas)


def _missing_thinking(messages: Any) -> bool:
    """有叫工具的 assistant 那則卻沒有思考區塊：Hermes 把轉送端點當成第三方、把思考剝掉了（主機名稱那招失效）。"""
    for message in messages if isinstance(messages, list) else []:
        content = message.get("content") if isinstance(message, dict) and message.get("role") == "assistant" else None
        if not isinstance(content, list):
            continue
        kinds = {block.get("type") for block in content if isinstance(block, dict)}
        if "tool_use" in kinds and not kinds & {"thinking", "redacted_thinking"}:
            return True
    return False


class _Meter:
    """從上游回應讀用量：串流讀 `message_start` 的輸入與快取、`message_delta` 的累計輸出；非串流讀整份的 `usage`。"""

    def __init__(self, model: str) -> None:
        self.model = model
        self.usage: dict[str, Any] = {}
        self.transformations = 0
        self._buffer = b""

    @property
    def seen(self) -> bool:
        return bool(self.usage)

    def feed_message(self, message: Mapping[str, Any]) -> None:
        if isinstance(message.get("model"), str):
            self.model = message["model"]
        if isinstance(message.get("usage"), Mapping):
            self.usage.update(message["usage"])
        if isinstance(message.get("input_transformations"), list):
            self.transformations += len(message["input_transformations"])

    def feed_sse(self, chunk: bytes) -> None:
        self._buffer += chunk.replace(b"\r\n", b"\n")
        while b"\n\n" in self._buffer:
            event, self._buffer = self._buffer.split(b"\n\n", 1)
            for line in event.split(b"\n"):
                if not line.startswith(b"data:"):
                    continue
                try:
                    data = json.loads(line[5:].strip())
                except ValueError:
                    continue
                if not isinstance(data, dict):
                    continue
                if data.get("type") == "message_start" and isinstance(data.get("message"), Mapping):
                    self.feed_message(data["message"])
                elif data.get("type") == "message_delta" and isinstance(data.get("usage"), Mapping):
                    self.usage.update(data["usage"])

    def parts(self):
        return [part_from_usage(self.model, self.usage)]


def _real_prices() -> Mapping[str, ClaudeModelPrice]:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models


class ClaudeRelay:
    def __init__(self, settings: HermesSettings, *, jobs: RelayJobs = RELAY_JOBS, ledger: Optional[ClaudeLedger] = None,
                 claude_settings: Optional[ClaudeSettings] = None,
                 prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _real_prices) -> None:
        self.settings = settings
        self.jobs = jobs
        self._ledger = ledger
        self.claude_settings = claude_settings or ClaudeSettings()
        self._prices = prices

    @property
    def ledger(self) -> ClaudeLedger:
        return self._ledger or get_ledger()

    def add_routes(self, app: web.Application) -> None:
        app.router.add_post("/{workspace:sponsor|nightly}/v1/messages", self.handle_messages)
        app.router.add_get("/{workspace:sponsor|nightly}/v1/models", self.handle_models)

    def _authorized(self, request: web.Request) -> bool:
        token = request.headers.get("x-api-key", "").encode("utf-8", "surrogateescape")
        return bool(self.settings.relay_key) and hmac.compare_digest(token, self.settings.relay_key.encode("utf-8"))

    def _workspace_key(self, workspace: str) -> str:
        return self.claude_settings.sponsor_api_key if workspace == SPONSOR else self.claude_settings.nightly_api_key

    async def handle_models(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return _anthropic_error(401, "authentication_error", "金鑰不符", retry=False)
        names = sorted(self._prices())
        data = [{"type": "model", "id": name, "display_name": name} for name in names]
        return web.json_response({"data": data, "has_more": False, "first_id": names[0] if names else None,
                                  "last_id": names[-1] if names else None})

    async def handle_messages(self, request: web.Request) -> web.StreamResponse:
        workspace = request.match_info["workspace"]
        if not self._authorized(request):
            logger.warning("Claude 轉送：金鑰不符 remote=%s", request.remote)
            return _anthropic_error(401, "authentication_error", "金鑰不符", retry=False)
        api_key = self._workspace_key(workspace)
        if not api_key:
            return _anthropic_error(403, "permission_error", f"{workspace} 工作區沒有設 Claude 金鑰", retry=False)
        if switches.current().claude_mode != "on":
            # 總開關關著：所有送 Claude 的請求都擋（排著、跑著的 Hermes 工作也一樣停下）
            return _anthropic_error(403, "permission_error", "線上模型暫停中", retry=False)
        job_id = request.headers.get(self.settings.relay_job_header, "")
        job = self.jobs.get(job_id)
        if job is None and self.jobs.recently_finished(job_id):
            logger.info("Claude 轉送：工作已經結束，拒絕收尾中的請求 job=%r", job_id[:60])
            return _anthropic_error(403, "permission_error", "這件工作已經結束", retry=False)
        if job is None or job.charge.workspace != workspace:
            logger.warning("Claude 轉送：認不得的工作 workspace=%s job=%r", workspace, job_id[:60])
            owner_alerts.emit("claude_relay", "unattributed",
                              "Hermes 打 Claude 沒帶認得的工作編號，已拒絕、沒有扣額度；看 Hermes 的 session_affinity_header 設定",
                              severity="warning")
            return _anthropic_error(403, "permission_error", "沒有對應的工作", retry=False)
        try:
            raw = await request.clone(client_max_size=self.settings.proxy_max_body_bytes).read()
            body = json.loads(raw)
        except web.HTTPRequestEntityTooLarge:
            return _anthropic_error(413, "request_too_large", "請求本文太大", retry=False)
        except ValueError:
            return _anthropic_error(400, "invalid_request_error", "請求本文不是 JSON", retry=False)
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return _anthropic_error(400, "invalid_request_error", "缺少 messages", retry=False)
        if body.get("model") != job.model:
            return _anthropic_error(400, "invalid_request_error",
                                    f"這件工作只放行 {job.model}，收到 {body.get('model')!r}", retry=False)
        price = self._prices().get(job.model)
        if price is None:
            return _anthropic_error(400, "invalid_request_error", f"價目表沒有 {job.model}", retry=False)

        body, changed = prepare_relay_body(body)
        if changed:
            logger.info("Claude 轉送：拿掉或改了 %s job=%s", "、".join(changed), job_id)
        if not job.warned_missing_thinking and _missing_thinking(body.get("messages")):
            job.warned_missing_thinking = True
            logger.warning("Claude 轉送：有叫工具的那則沒有思考區塊，Hermes 可能把轉送端點當成第三方了 job=%s", job_id)
            owner_alerts.emit("claude_relay", "thinking_stripped",
                              "Hermes 送來的歷史少了思考區塊（升級 Hermes 後主機名稱那招可能失效），研究會比較貴、比較慢",
                              severity="warning")

        input_tokens = len(raw) // _BYTES_PER_TOKEN
        asked = body.get("max_tokens")
        if isinstance(asked, bool) or not isinstance(asked, int) or not 0 < asked <= job.max_output_tokens:
            asked = job.max_output_tokens
        left = job.budget_usd - job.spent_usd - estimate_usd(job.model, {job.model: price}, input_tokens=input_tokens, max_tokens=0)
        affordable = int(left * 1_000_000 / price.output) if price.output > 0 else asked
        if affordable < min(asked, _MIN_OUTPUT_TOKENS):
            return _quota_error(f"這件工作的預算 {job.budget_usd:.2f} 美元用完了")
        body["max_tokens"] = min(asked, affordable)
        estimate = estimate_usd(job.model, {job.model: price}, input_tokens=input_tokens, max_tokens=body["max_tokens"])
        job.last_estimate_usd = estimate
        try:
            reservation = await self.ledger.areserve(job.charge, estimate)
        except QuotaExceeded as exc:
            return _quota_error(f"{exc.scope} 的額度不夠（剩 {exc.remaining:.2f} 美元）")
        except LedgerError as exc:
            logger.error("Claude 轉送：用量帳寫不進去，拒絕 job=%s：%s", job_id, exc)
            owner_alerts.emit("claude_ledger", "relay", f"Claude 用量帳寫不進去，Hermes 的請求先拒絕：{exc}")
            return _quota_error("用量帳寫不進去，先不送")

        thinking = body.get("thinking")
        binding = isinstance(thinking, dict) and "block_binding" in thinking
        headers = {"x-api-key": api_key, "content-type": "application/json",
                   "anthropic-version": request.headers.get("anthropic-version") or _DEFAULT_API_VERSION}
        betas = relay_betas(request.headers.get("anthropic-beta", ""), binding=binding)
        if betas:
            headers["anthropic-beta"] = betas
        return await self._forward(request, body, headers, job, job_id, reservation, input_tokens)

    def _session(self) -> aiohttp.ClientSession:
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=self.settings.relay_read_timeout_seconds)
        return aiohttp.ClientSession(timeout=timeout)

    @staticmethod
    def _passed_headers(upstream: aiohttp.ClientResponse) -> dict[str, str]:
        return {name: value for name, value in upstream.headers.items()
                if name.lower() in _PASS_HEADERS or name.lower().startswith(_PASS_HEADER_PREFIXES)}

    async def _forward(self, request: web.Request, body: dict[str, Any], headers: dict[str, str], job: RelayJob,
                       job_id: str, reservation: Reservation, input_tokens: int) -> web.StreamResponse:
        job.settling += 1      # 轉送中也算：工作結束時要等它送完、結算寫完，花費才準
        meter = _Meter(job.model)
        outcome = "keep"   # keep＝沒收到用量（照輸入估計結算）、release＝撤銷（上游沒收）、settle＝照用量結算
        url = self.settings.relay_upstream.rstrip("/") + "/v1/messages"
        try:
            async with self._session() as session, session.post(url, json=body, headers=headers) as upstream:
                passed = self._passed_headers(upstream)
                if upstream.status >= 400:
                    outcome = "release"
                    data = await upstream.read()
                    logger.warning("Claude 轉送：上游回 %s job=%s：%s", upstream.status, job_id, data[:300])
                    if upstream.status >= 500:
                        note_claude_outcome(f"relay_{upstream.status}")
                    return web.Response(status=upstream.status, body=data, headers=passed)
                note_claude_outcome()
                if not body.get("stream"):
                    data = await upstream.read()
                    try:
                        meter.feed_message(json.loads(data))
                    except ValueError:
                        pass
                    outcome = "settle" if meter.seen else "keep"
                    return web.Response(status=upstream.status, body=data, headers=passed)
                response = web.StreamResponse(status=upstream.status, headers=passed)
                await response.prepare(request)
                async for chunk in upstream.content.iter_any():
                    meter.feed_sse(chunk)
                    if meter.seen:
                        outcome = "settle"
                    await response.write(chunk)
                await response.write_eof()
                return response
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if meter.seen:
                logger.warning("Claude 轉送：串流中斷，照已經收到的用量記帳 job=%s：%s", job_id, exc)
                return web.Response(status=502)
            outcome = "release"
            note_claude_outcome("relay_connection")
            logger.warning("Claude 轉送：連不上上游 job=%s：%s", job_id, exc)
            return _anthropic_error(502, "api_error", f"連不上 Claude：{type(exc).__name__}", retry=True)
        finally:
            # 處理函式被取消（對方斷線）時也要記帳：丟到背景做
            if outcome == "settle":
                spawn(self._settle(job, job_id, reservation, meter.parts(), meter.transformations), name="Claude 轉送結算")
            elif outcome == "release":
                spawn(self._release(job, reservation), name="Claude 轉送撤銷預扣")
            else:
                logger.warning("Claude 轉送：沒收到用量，照輸入的估計結算 job=%s", job_id)
                spawn(self._settle(job, job_id, reservation, [UsagePart(job.model, input_tokens=input_tokens)]),
                      name="Claude 轉送結算（只算輸入）")

    async def _release(self, job: RelayJob, reservation: Reservation) -> None:
        try:
            await self.ledger.arelease(reservation)
        finally:
            job.settling -= 1

    async def _settle(self, job: RelayJob, job_id: str, reservation: Reservation, parts: list[UsagePart],
                      transformations: int = 0) -> None:
        try:
            try:
                settled = await self.ledger.asettle(reservation, parts)
            except LedgerError as exc:
                logger.error("Claude 轉送：結算寫不進去 job=%s：%s", job_id, exc)
                owner_alerts.emit("claude_ledger", "relay", f"Claude 用量帳結算寫不進去（Hermes 那件工作的花費沒記到）：{exc}")
                return
            job.spent_usd += settled.cost_usd
            job.notices.extend(settled.notices)
            logger.info("llm_usage feature=hermes-claude job=%s model=%s usd=%.4f transformations=%d",
                        job_id, job.model, settled.cost_usd, transformations)
        finally:
            job.settling -= 1      # 花費與門檻記好了才算寫完
