"""給 Hermes 用的模型端點：掛在通知伺服器上的 `/v1/models` 與 `/v1/chat/completions`，
驗金鑰、擋模型名、排 GPU 閘門之後把請求原樣轉給 Lemonade；另有 Claude 轉送端點（`ClaudeRelay`）：Hermes 打 Claude
一律經這裡，金鑰、記帳、預算都在 bot。

架構定位：服務層（`services`），不 import discord。上層：`services.notify_server`（把路由掛到它的 aiohttp app）；
插話、/askai（`claude_web_fallback`）。下層：`services.llm_service`（模型名稱、推 ctx）、`llm.client.http_client`（原樣送出）、
`llm.client.gpu_gate`（閘門）、`llm.retrievers.intel`（請 search-mcp 打 Claude 網搜）、`llm.retrievers.web.tools`（網搜請求的樣子）。

介面：
- `LlmProxy(settings, llm=, client=, gate=)`：`add_routes(app)` 掛兩條路由；`handle_models`、`handle_chat` 是 aiohttp 處理函式。
- `allowed_models()`：目前放行的模型名稱（bot 正在用的那個）。
- `ClaudeRelay(settings, jobs=, ledger=, ...)`：`add_routes(app)` 掛 `/{sponsor|nightly}/v1/messages` 與 `/{…}/v1/models`
  （Anthropic 格式；Hermes 兩個 provider 各用一個網址，網址決定算哪個工作區）。
- `RelayJob`／`RelayJobs`／`RELAY_JOBS`：進行中的 Hermes 工作（工作編號 → 算誰的、放行哪顆模型、預算、已花多少）。
  bot 送工作給 Hermes 前登記、結束後拿掉；轉送端點只放行登記過的。
- `prepare_relay_body(body)`／`relay_betas(raw, binding=)`：轉送前一定做的刪改。
- `WebSearchRelay(settings, secret, tickets=, ...)`：`add_routes(app)` 掛 `/websearch/v1/messages`，search-mcp 打 Claude
  網搜的轉送（開關、每天次數、算誰的見類別說明）；`web_query(body)`、`web_search_body(query, stream=)`：收什麼、送什麼。
- `claude_web_fallback(charge)`：bot 自己的網搜在 SearXNG 壞掉時的備援，請 search-mcp 打 Claude 網搜、花費記在 `charge`；
  `WEB_TICKETS`：這種請求登記的號碼牌 → 算誰的。

規則：
- 只認 `Authorization: Bearer <HERMES_API_KEY>`；通知端點的 `X-Notify-Secret` 在這裡無效，反過來也一樣。
- 模型名不是 bot 正在用的那個一律 400：Lemonade 一次只載得下一顆大模型，放行別的名字等於讓它再載一顆。
- 整段回應（含串流）都拿著 GPU 閘門，和插話、/askai 排同一個隊；串流每寫出一塊就續租，租約到期代表卡住、放鎖。
- 不重試、不改請求內容（溫度、思考開關都照對方給的）；只補 `max_tokens` 上限與串流的 `stream_options.include_usage`。
- 每次請求記一行 `llm_usage`（功能名 hermes），和 bot 自己的請求同一個檔。
- Claude 轉送端點：只認 `x-api-key: <HERMES_RELAY_KEY>`（Hermes 映像裡的 anthropic 套件 0.x 送的是這個；2.x 改送
  `Authorization: Bearer`，Hermes 升級後要重新核對）；工作編號在 `relay_job_header`
  （Hermes 的 `session_affinity_header`），沒有或不認得就拒絕並通知群主，不扣任何人的額度；模型只放行那件工作選的。
  每次都做一樣的刪改：拿掉取樣參數（新模型收到就 400）、快速模式與指定地區（加價）、Anthropic 代連 MCP 與程式執行容器、
  官方換手重試、伺服器端工具（網搜、抓網頁、跑程式：會繞過每天 10 次與名字檢查；Hermes 也認不得那些回應區塊）；強制
  叫工具改成 auto（新模型收到就 400）；思考是 adaptive（或沒寫）就補「對不上的思考區塊丟掉、不要 400」（新帳號改過
  歷史會被拒，Hermes 壓縮後一定會改到）。不拿 GPU 閘門。
- 每件工作記最近一次沒送成的原因（`RelayJob.failure`：沒金鑰、總開關關著、額度、帳寫不進去、上游的錯、連不上，種類跟
  `generate_reply` 回的 `claude_` 開頭那套一樣）與被 Claude 擋下的類別（`RelayJob.refusal`）；之後收到一次完整的回應就照
  那次的更新。Hermes 遇到錯誤會自己收尾成一般的回答，送工作的那邊要看這兩個才知道該怎麼告訴發問者。
- 輸出上限：Hermes 每次都要 128K（沒有設定能改），轉送前夾到那件工作的 `max_output_tokens`；那件工作剩下的預算付不起
  這個上限時，再夾到付得起的量（至少 `_MIN_OUTPUT_TOKENS`，連這都付不起才 402），收尾那一輪才寫得出報告。夾小的代價是
  回答被截斷時 Hermes 會自己續寫。
- 記帳：送出前用本文大小估輸入、加上這次輸出上限的輸出費用（`claude_usage.estimate_usd`），照工作區預扣
  （`ClaudeLedger`），一次呼叫就不會超出預算與額度；超過任何一個上限都回 402
  `billing_error`、`x-should-retry: false`（回 429 Hermes 會一直重送）；回來後照 `message_start` 的輸入、快取與最後一個
  `message_delta` 的輸出結算。結算丟到背景：對方中途斷線時處理函式會被取消，已經收到的用量照樣記。上游回錯（4xx、5xx）
  撤銷預扣；送出了卻一點用量都沒收到（對方中途斷線、被叫停）時照輸入的估計結算：輸入可能已經算錢了，輸出還沒開始，
  不保留輸出那一半。用量帳寫不進去就拒絕、通知群主。上游回的錯照 `anthropic_client.classify_status` 分類：工作區或組織
  的上限、預付額度、月上限、金鑰這類帳號那邊的錯通知群主（`_ACCOUNT_ERRORS`）；整個組織用不了的、或乾爹工作區自己的，
  再記進 Claude 狀態（交辦研究照它停收單）。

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
import math
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Mapping, Optional

import aiohttp
from aiohttp import web

from llm.client.anthropic_client import classify_status
from llm.client.http_client import LlmAPIError, LlmHttpClient, is_unreachable
from llm.client.gpu_gate import GpuBusy, gpu_exclusive, imagegen_busy, wait_at_most
from llm.client.backend_admin import admin_for
from llm.retrievers.intel.client import ask_web_fallback
from llm.retrievers.web.searxng import WebRetrievalOutcome
from llm.retrievers.web.tools import (
    CLAUDE_WEB_DAILY_LIMIT, CLAUDE_WEB_MAX_TOKENS, CLAUDE_WEB_MODEL, CLAUDE_WEB_SYSTEM, CLAUDE_WEB_TOOL, WEB_FALLBACK_EXHAUSTED,
)
from services.claude_usage import (
    NIGHTLY, SPONSOR, WEB_SEARCH_USD, Charge, ClaudeLedger, LedgerError, Notice, QuotaExceeded, Reservation, UsagePart,
    estimate_usd, get_ledger, part_from_usage,
)
from services.llm_service import LLM_SERVICE_SETTINGS, LLMService, log_llm_usage, note_claude_outcome
from sys_settings import switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import LLM_RUNTIME_CONFIG_PATH, ClaudeModelPrice, ClaudeSettings, load_llm_runtime_config
from sys_settings.notify_settings import WEB_TICKET_HEADER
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
    #: 最近一次請求沒送成的原因（`generate_reply` 同一套 `claude_` 開頭的種類, 細節）；之後有一次成功就清掉。
    #: Hermes 遇到錯誤會自己收尾成一般的回答，送工作的那邊要看這個才知道是額度用完、暫停中還是連不上
    failure: Optional[tuple[str, Optional[str]]] = None
    #: 最近一次回應被 Claude 擋下時的類別（沒有類別記 `refusal`）；之後的回應沒被擋就清掉
    refusal: Optional[str] = None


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
        #: 回應裡網搜結果的網址（只有 Claude 網搜備援那條會有：Hermes 那條轉送前就拿掉了伺服器端工具）
        self.urls: list[str] = []
        #: 收到最後的用量了沒（串流的 `message_delta`、非串流的整份）；沒收到時 `usage` 只有開頭的輸入
        self.finished = False
        #: 這次回應怎麼結束的、被擋下時的類別
        self.stop_reason: Optional[str] = None
        self.refusal_category: Optional[str] = None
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
        for block in message.get("content") if isinstance(message.get("content"), list) else []:
            self._feed_block(block)
        self._feed_stop(message)

    def _feed_stop(self, data: Mapping[str, Any]) -> None:
        if isinstance(data.get("stop_reason"), str):
            self.stop_reason = data["stop_reason"]
            details = data.get("stop_details")
            category = details.get("category") if isinstance(details, Mapping) else None
            self.refusal_category = category if isinstance(category, str) else None

    def _feed_block(self, block: Any) -> None:
        if not isinstance(block, Mapping) or block.get("type") != "web_search_tool_result":
            return
        for item in block.get("content") if isinstance(block.get("content"), list) else []:
            url = item.get("url") if isinstance(item, Mapping) and item.get("type") == "web_search_result" else None
            if isinstance(url, str) and url and url not in self.urls:
                self.urls.append(url)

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
                    self.finished = True
                    if isinstance(data.get("delta"), Mapping):
                        self._feed_stop(data["delta"])
                elif data.get("type") == "content_block_start":
                    self._feed_block(data.get("content_block"))   # 網搜結果整塊在開頭這一則裡

    def parts(self):
        return [part_from_usage(self.model, self.usage)]


#: 上游回這幾種錯代表帳號那邊要人處理（工作區或組織的花費上限、預付額度、月上限、金鑰或權限）：通知群主
_ACCOUNT_ERRORS = frozenset({"workspace_limit", "org_limit", "credit", "spend_limit", "auth"})
#: 其中整個組織都用不了的（不分工作區）
_ORG_ERRORS = frozenset({"org_limit", "credit", "spend_limit"})


def _note_upstream_error(status: int, data: bytes, workspace: str) -> str:
    """上游回錯時：帳號那邊的錯（`_ACCOUNT_ERRORS`）通知群主，整個組織用不了的、或乾爹工作區自己的上限與金鑰，再記進
    Claude 狀態（交辦研究照它停收單：研究記在乾爹工作區，夜間工作區的金鑰壞了不該擋研究）；其他 5xx 照舊只記狀態碼；
    其他 4xx 多半是這一個請求的問題，只留 log。"""
    error: Any = {}
    try:
        parsed = json.loads(data)
        error = parsed.get("error") if isinstance(parsed, dict) else {}
    except ValueError:
        pass
    error = error if isinstance(error, dict) else {}
    details = error.get("details") if isinstance(error.get("details"), dict) else {}
    kind = classify_status(status, str(error.get("message") or ""), details.get("error_code")).kind
    if kind in _ACCOUNT_ERRORS:
        if kind in _ORG_ERRORS or workspace == SPONSOR:
            note_claude_outcome(kind, alert=True)
        owner_alerts.emit("claude_api", kind, f"Claude API 回錯（{kind}，HTTP {status}），經轉送的請求沒送成："
                                              f"{str(error.get('message') or '')[:200]}")
    elif status >= 500:
        note_claude_outcome(f"relay_{status}")
    return kind


def _failed(job: Optional[RelayJob], kind: str, detail: Optional[str], response: web.Response) -> web.Response:
    """回錯之前把原因記在那件工作上（認得是哪件時）。"""
    if job is not None:
        job.failure = (kind, detail)
    return response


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
        job_id = request.headers.get(self.settings.relay_job_header, "")
        job = self.jobs.get(job_id)
        known = job if job is not None and job.charge.workspace == workspace else None
        api_key = self._workspace_key(workspace)
        if not api_key:
            return _failed(known, "claude_unavailable", "no_key",
                           _anthropic_error(403, "permission_error", f"{workspace} 工作區沒有設 Claude 金鑰", retry=False))
        if switches.current().claude_mode != "on":
            # 總開關關著：所有送 Claude 的請求都擋（排著、跑著的 Hermes 工作也一樣停下）
            return _failed(known, "claude_off", None, _anthropic_error(403, "permission_error", "線上模型暫停中", retry=False))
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
            return _failed(job, "claude_unavailable", "bad_request",
                           _anthropic_error(413, "request_too_large", "請求本文太大", retry=False))
        except ValueError:
            return _failed(job, "claude_unavailable", "bad_request",
                           _anthropic_error(400, "invalid_request_error", "請求本文不是 JSON", retry=False))
        if not isinstance(body, dict) or not isinstance(body.get("messages"), list):
            return _failed(job, "claude_unavailable", "bad_request",
                           _anthropic_error(400, "invalid_request_error", "缺少 messages", retry=False))
        if body.get("model") != job.model:
            return _failed(job, "claude_unavailable", "bad_request", _anthropic_error(
                400, "invalid_request_error", f"這件工作只放行 {job.model}，收到 {body.get('model')!r}", retry=False))
        price = self._prices().get(job.model)
        if price is None:
            return _failed(job, "claude_unavailable", "bad_request",
                           _anthropic_error(400, "invalid_request_error", f"價目表沒有 {job.model}", retry=False))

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
            return _failed(job, "claude_unavailable", "job_budget",
                           _quota_error(f"這件工作的預算 {job.budget_usd:.2f} 美元用完了"))
        body["max_tokens"] = min(asked, affordable)
        estimate = estimate_usd(job.model, {job.model: price}, input_tokens=input_tokens, max_tokens=body["max_tokens"])
        job.last_estimate_usd = estimate
        try:
            reservation = await self.ledger.areserve(job.charge, estimate)
        except QuotaExceeded as exc:
            return _failed(job, "claude_quota", exc.scope,
                           _quota_error(f"{exc.scope} 的額度不夠（剩 {exc.remaining:.2f} 美元）"))
        except LedgerError as exc:
            logger.error("Claude 轉送：用量帳寫不進去，拒絕 job=%s：%s", job_id, exc)
            owner_alerts.emit("claude_ledger", "relay", f"Claude 用量帳寫不進去，Hermes 的請求先拒絕：{exc}")
            return _failed(job, "claude_ledger", None, _quota_error("用量帳寫不進去，先不送"))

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
                       job_id: str, reservation: Reservation, input_tokens: int, *, meter: Optional[_Meter] = None,
                       feature: str = "hermes-claude", unfinished: Optional[list[UsagePart]] = None,
                       job_outcome: bool = True) -> web.StreamResponse:
        """送到上游、回應原樣交回，用量記在 `job`。`meter` 給了就用它讀用量（呼叫端之後要看回應內容時），
        沒給照 `job.model` 新建；`feature` 是 `llm_usage` 那行的功能名；`unfinished`：串流中途斷掉、沒收到最後的用量時
        改照這份結算（不給就照已經收到的那部分）。上游回錯時照錯誤種類判斷要不要通知群主（`_note_upstream_error`）。
        `job_outcome`：這次的結果（沒送成的原因、被擋下）記不記在那件工作上；Claude 網搜備援不記，它失敗不代表那件工作
        打不到 Claude。"""
        job.settling += 1      # 轉送中也算：工作結束時要等它送完、結算寫完，花費才準
        meter = meter or _Meter(job.model)
        outcome = "keep"   # keep＝沒收到用量（照輸入估計結算）、release＝撤銷（上游沒收）、settle＝照用量結算
        url = self.settings.relay_upstream.rstrip("/") + "/v1/messages"
        try:
            async with self._session() as session, session.post(url, json=body, headers=headers) as upstream:
                passed = self._passed_headers(upstream)
                if upstream.status >= 400:
                    outcome = "release"
                    data = await upstream.read()
                    logger.warning("Claude 轉送：上游回 %s job=%s：%s", upstream.status, job_id, data[:300])
                    kind = _note_upstream_error(upstream.status, data, job.charge.workspace)
                    if job_outcome:
                        job.failure = ("claude_unavailable", kind)
                    return web.Response(status=upstream.status, body=data, headers=passed)
                note_claude_outcome()
                if not body.get("stream"):
                    data = await upstream.read()
                    try:
                        meter.feed_message(json.loads(data))
                        meter.finished = True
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
            if job_outcome:
                job.failure = ("claude_unavailable", "connection")
            logger.warning("Claude 轉送：連不上上游 job=%s：%s", job_id, exc)
            return _anthropic_error(502, "api_error", f"連不上 Claude：{type(exc).__name__}", retry=True)
        finally:
            if job_outcome and meter.finished:
                # 收到完整的回應：先前沒送成的原因清掉，被擋下照這次的
                job.failure = None
                job.refusal = (meter.refusal_category or "refusal") if meter.stop_reason == "refusal" else None
            # 處理函式被取消（對方斷線）時也要記帳：丟到背景做
            if outcome == "settle" and unfinished is not None and not meter.finished:
                logger.warning("Claude 轉送：串流中途斷掉、沒收到最後的用量，照保守的估計結算 job=%s", job_id)
                spawn(self._settle(job, job_id, reservation, unfinished, feature=feature), name="Claude 轉送結算（中途斷掉）")
            elif outcome == "settle":
                spawn(self._settle(job, job_id, reservation, meter.parts(), meter.transformations, feature=feature),
                      name="Claude 轉送結算")
            elif outcome == "release":
                spawn(self._release(job, reservation), name="Claude 轉送撤銷預扣")
            else:
                logger.warning("Claude 轉送：沒收到用量，照輸入的估計結算 job=%s", job_id)
                spawn(self._settle(job, job_id, reservation, [UsagePart(meter.model, input_tokens=input_tokens)],
                                   feature=feature), name="Claude 轉送結算（只算輸入）")

    async def _release(self, job: RelayJob, reservation: Reservation) -> None:
        try:
            await self.ledger.arelease(reservation)
        finally:
            job.settling -= 1

    async def _settle(self, job: RelayJob, job_id: str, reservation: Reservation, parts: list[UsagePart],
                      transformations: int = 0, *, feature: str = "hermes-claude") -> None:
        try:
            try:
                settled = await self.ledger.asettle(reservation, parts)
            except LedgerError as exc:
                logger.error("Claude 轉送：結算寫不進去 job=%s：%s", job_id, exc)
                owner_alerts.emit("claude_ledger", "relay", f"Claude 用量帳結算寫不進去（Hermes 那件工作的花費沒記到）：{exc}")
                return
            job.spent_usd += settled.cost_usd
            job.notices.extend(settled.notices)
            logger.info("llm_usage feature=%s job=%s model=%s usd=%.4f transformations=%d",
                        feature, job_id, parts[-1].model if parts else job.model, settled.cost_usd, transformations)
        finally:
            job.settling -= 1      # 花費與門檻記好了才算寫完


# ── Claude 網搜備援的轉送端點 ──

#: bot 自己的網搜請 search-mcp 代打 Claude 網搜時登記的號碼牌 → 算誰的（`claude_web_fallback`）
WEB_TICKETS = RelayJobs()
#: 預扣時另外加上的輸入估計（token）：搜到的網頁會整段算成輸入，只看請求本文會估太少
_WEB_RESULT_TOKENS = 20_000
#: 網搜轉送收的請求本文上限（位元組）：裡面只有一句查詢字
_WEB_MAX_BODY_BYTES = 64 * 1024
#: 查詢字最多幾個字
_WEB_QUERY_CHARS = 500


def web_query(body: Any) -> Optional[str]:
    """網搜轉送收到的請求裡的查詢字。只收 Claude 網搜備援的樣子：指定的模型、只帶一個網搜工具、只有一則 user 文字；
    其他都回 None。"""
    if not isinstance(body, dict) or body.get("model") != CLAUDE_WEB_MODEL:
        return None
    tools = body.get("tools")
    if not (isinstance(tools, list) and len(tools) == 1 and isinstance(tools[0], dict)
            and str(tools[0].get("type") or "").startswith("web_search_")):
        return None
    messages = body.get("messages")
    if not (isinstance(messages, list) and len(messages) == 1 and isinstance(messages[0], dict)
            and messages[0].get("role") == "user"):
        return None
    content = messages[0].get("content")
    if isinstance(content, str):
        text = content
    elif isinstance(content, list) and content and all(isinstance(b, dict) and b.get("type") == "text" for b in content):
        text = "".join(str(b.get("text") or "") for b in content)
    else:
        return None
    text = text.strip()
    return text if 0 < len(text) <= _WEB_QUERY_CHARS else None


def web_search_body(query: str, *, stream: bool) -> dict[str, Any]:
    """網搜轉送實際送出的請求：模型、工具、system、輸出上限、思考都照這裡的，對方給的只取查詢字與要不要串流。"""
    body: dict[str, Any] = {
        "model": CLAUDE_WEB_MODEL, "max_tokens": CLAUDE_WEB_MAX_TOKENS,
        "system": [{"type": "text", "text": CLAUDE_WEB_SYSTEM}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": query}]}],
        "tools": [dict(CLAUDE_WEB_TOOL)], "thinking": {"type": "adaptive"}, "output_config": {"effort": "low"},
    }
    if stream:
        body["stream"] = True
    return body


class WebSearchRelay(ClaudeRelay):
    """Claude 網搜備援的轉送端點 `/websearch/v1/messages`（Anthropic 格式）：search-mcp 用 anthropic 套件打這裡，
    bot 檢查開關與每天次數、換上工作區的金鑰、重新組請求、預扣與結算（送出與結算沿用 `ClaudeRelay`）。

    - 只認通知伺服器的共用密鑰（compose 給 search-mcp 的也是這把；新版 anthropic 套件放在 `Authorization: Bearer`、
      舊版放 `x-api-key`，兩種都收）；Hermes 的轉送金鑰、`X-Notify-Secret` 標頭在這裡無效。
    - 開關：`claude_web_fallback_mode` 是 off 回 403；record 只記一行查詢字、回 403（總開關關著也照記，接線對不對
      看得到）；on 時總開關 `claude_mode` 不是 on 也回 403。
    - 每天 `CLAUDE_WEB_DAILY_LIMIT` 次（全功能共用，從用量帳讀；還在預扣中的每筆先算一次，同時打進來的不會一起超過）：
      用完回 402，訊息是給模型轉告的 `WEB_FALLBACK_EXHAUSTED`；用到最後一次時通知群主。串流中途斷掉、沒收到最後的
      用量時照估計的輸入加一次搜尋結算（搜尋多半已經做了）。
    - 算誰的：請求帶號碼牌（`WEB_TICKET_HEADER`，bot 自己的網搜登記的，`claude_web_fallback`）就記那張牌；沒帶時
      正好一件 Hermes 工作在跑就記那件（那件的預算用完就 402；花費、新跨過的門檻、搜到的網址算進那件，交報告時附上
      來源），分不出是哪件就記夜間工作區。號碼牌不對（偽造、已經收回）回 403，不扣任何人的額度。"""

    def __init__(self, settings: HermesSettings, secret: str, *, tickets: RelayJobs = WEB_TICKETS,
                 jobs: RelayJobs = RELAY_JOBS, ledger: Optional[ClaudeLedger] = None,
                 claude_settings: Optional[ClaudeSettings] = None,
                 prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _real_prices) -> None:
        super().__init__(settings, jobs=jobs, ledger=ledger, claude_settings=claude_settings, prices=prices)
        self.secret = secret
        self.tickets = tickets

    def add_routes(self, app: web.Application) -> None:
        app.router.add_post("/websearch/v1/messages", self.handle_messages)

    def _authorized(self, request: web.Request) -> bool:
        """新版 anthropic 套件把金鑰放在 `Authorization: Bearer`，舊版放 `x-api-key`：兩種都收，比的都是共用密鑰。"""
        bearer = request.headers.get("Authorization", "")
        presented = request.headers.get("x-api-key") or (bearer[len(_BEARER):] if bearer.startswith(_BEARER) else "")
        token = presented.encode("utf-8", "surrogateescape")
        return bool(self.secret) and hmac.compare_digest(token, self.secret.encode("utf-8"))

    def _payer(self, request: web.Request):
        """這次算誰的：回（記帳用的名字, 花費算進哪件, 預扣的 Charge），不能記帳時回錯誤回應。"""
        ticket = request.headers.get(WEB_TICKET_HEADER, "")
        if ticket:
            job = self.tickets.get(ticket)
            if job is None:
                logger.warning("Claude 網搜轉送：號碼牌不對或已經收回 remote=%s", request.remote)
                return _anthropic_error(403, "permission_error", "號碼牌不對或已經收回", retry=False)
            return f"web-{job.charge.ref or job.charge.feature}", job, job.charge
        found = self.jobs.only()
        if found is not None:
            job_id, job = found
            if job.spent_usd >= job.budget_usd:
                logger.info("Claude 網搜轉送：工作 %s 的預算用完了，不查", job_id)
                return _quota_error(f"這件工作的預算 {job.budget_usd:.2f} 美元用完了")
            return job_id, job, Charge(job.charge.workspace, "web_fallback", user_id=job.charge.user_id, ref=job_id)
        charge = Charge(NIGHTLY, "web_fallback", ref="hermes")
        return "web-hermes", RelayJob(charge, CLAUDE_WEB_MODEL, math.inf, CLAUDE_WEB_MAX_TOKENS), charge

    async def handle_messages(self, request: web.Request) -> web.StreamResponse:
        if not self._authorized(request):
            logger.warning("Claude 網搜轉送：金鑰不符 remote=%s", request.remote)
            return _anthropic_error(401, "authentication_error", "金鑰不符", retry=False)
        current = switches.current()
        if current.claude_web_fallback_mode == "off":
            return _anthropic_error(403, "permission_error", "Claude 網搜備援沒開", retry=False)
        try:
            body = json.loads(await request.clone(client_max_size=_WEB_MAX_BODY_BYTES).read())
        except web.HTTPRequestEntityTooLarge:
            return _anthropic_error(413, "request_too_large", "請求本文太大", retry=False)
        except ValueError:
            return _anthropic_error(400, "invalid_request_error", "請求本文不是 JSON", retry=False)
        query = web_query(body)
        if query is None:
            return _anthropic_error(400, "invalid_request_error",
                                    "這裡只收 Claude 網搜備援：指定的模型、一個網搜工具、一句查詢字", retry=False)
        if current.claude_web_fallback_mode == "record":
            logger.info("Claude 網搜備援（只記錄、沒有搜）query=%r", query[:80])
            return _anthropic_error(403, "permission_error", "Claude 網搜備援只記錄、沒有搜", retry=False)
        if current.claude_mode != "on":
            return _anthropic_error(403, "permission_error", "線上模型暫停中", retry=False)
        payer = self._payer(request)
        if isinstance(payer, web.Response):
            return payer
        job_id, job, charge = payer
        api_key = self._workspace_key(charge.workspace)
        if not api_key:
            return _anthropic_error(403, "permission_error", f"{charge.workspace} 工作區沒有設 Claude 金鑰", retry=False)
        price = self._prices().get(CLAUDE_WEB_MODEL)
        if price is None:
            return _anthropic_error(400, "invalid_request_error", f"價目表沒有 {CLAUDE_WEB_MODEL}", retry=False)
        try:
            used = await self.ledger.aweb_searches_today()
        except LedgerError as exc:
            logger.warning("Claude 網搜轉送：讀不到今天用了幾次，不查：%s", exc)
            return _anthropic_error(503, "api_error", "讀不到今天的網搜次數", retry=False)
        if used >= CLAUDE_WEB_DAILY_LIMIT:
            return _anthropic_error(402, "billing_error", WEB_FALLBACK_EXHAUSTED, retry=False)

        out = web_search_body(query, stream=body.get("stream") is True)
        input_tokens = len(json.dumps(out, ensure_ascii=False).encode("utf-8")) // _BYTES_PER_TOKEN + _WEB_RESULT_TOKENS
        estimate = estimate_usd(CLAUDE_WEB_MODEL, {CLAUDE_WEB_MODEL: price}, input_tokens=input_tokens,
                                max_tokens=CLAUDE_WEB_MAX_TOKENS) + WEB_SEARCH_USD
        try:
            reservation = await self.ledger.areserve(charge, estimate)
        except QuotaExceeded as exc:
            return _quota_error(f"{exc.scope} 的額度不夠（剩 {exc.remaining:.2f} 美元）")
        except LedgerError as exc:
            logger.error("Claude 網搜轉送：用量帳寫不進去，拒絕：%s", exc)
            owner_alerts.emit("claude_ledger", "web_search", f"Claude 用量帳寫不進去，網搜備援先拒絕：{exc}")
            return _quota_error("用量帳寫不進去，先不送")
        headers = {"x-api-key": api_key, "content-type": "application/json",
                   "anthropic-version": request.headers.get("anthropic-version") or _DEFAULT_API_VERSION}
        meter = _Meter(CLAUDE_WEB_MODEL)
        # 串流中途斷掉時搜尋多半已經做了、也算錢了：照估計的輸入加一次搜尋結算，每天的次數才不會少算
        unfinished = [UsagePart(CLAUDE_WEB_MODEL, input_tokens=input_tokens, web_searches=1)]
        response = await self._forward(request, out, headers, job, job_id, reservation, input_tokens, meter=meter,
                                       feature="web_fallback", unfinished=unfinished, job_outcome=False)
        if meter.seen:
            searches = part_from_usage(meter.model, meter.usage).web_searches
            job.sources.extend(url for url in meter.urls if url not in job.sources)
            if searches and used + searches >= CLAUDE_WEB_DAILY_LIMIT:
                owner_alerts.emit("claude_web_fallback", "daily",
                                  f"今天第 {used + searches} 次 Claude 網搜備援（每天最多 {CLAUDE_WEB_DAILY_LIMIT} 次），"
                                  "之後今天都不再用；SearXNG 可能壞了")
            logger.info("Claude 網搜備援 job=%s 網頁=%d 今天第 %d 次", job_id, len(meter.urls), used + searches)
        return response


def claude_web_fallback(charge: Charge, *, ask: Optional[Callable[..., Awaitable[Optional[WebRetrievalOutcome]]]] = None
                        ) -> Callable[[str, str], Awaitable[Optional[WebRetrievalOutcome]]]:
    """bot 自己的網搜（插話、/askai、乾爹串）在 SearXNG 壞掉時的備援（給 `WebSearchTools(fallback=)`、
    `with_fallback`）：請 search-mcp 打 Claude 網搜，花費記在 `charge`。每次登記一張號碼牌（`WEB_TICKETS`），經 MCP
    交給 search-mcp，它放進轉送請求的標頭、轉送端點照牌記帳；回來就收回。開關 `claude_web_fallback_mode` 是 off 時
    直接回 None（不繞一圈）；record 照樣請 search-mcp，轉送端點記一行，接線對不對在開之前就看得到。
    不用、沒查成回 None（照原本的錯誤處理）。`ask` 給測試換掉 MCP 那一段。"""
    async def fallback(query: str, kind: str) -> Optional[WebRetrievalOutcome]:
        if switches.current().claude_web_fallback_mode == "off":
            return None
        ticket = secrets.token_urlsafe(24)
        WEB_TICKETS.register(ticket, RelayJob(charge, CLAUDE_WEB_MODEL, math.inf, CLAUDE_WEB_MAX_TOKENS))
        try:
            return await (ask or ask_web_fallback)(query, kind, ticket)
        finally:
            WEB_TICKETS.unregister(ticket)
    return fallback
