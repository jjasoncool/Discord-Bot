"""LLM 服務：所有對話請求（/askai、插話、日記、審核、萃取、讀圖）送到模型後端的單一入口，含錯誤翻譯、用量紀錄與換模型。

架構定位：服務層（services），依賴技術層 `llm.client`（`LlmHttpClient`、GPU 閘門、各家 admin）、`llm.prompt`、`sys_settings`、
  `utils`；不 import discord。上層：介面層的指令與面板（/askai、狀態面板的探測）、功能層（插話、日記、印象審核、人格萃取、
  Telegram 過濾）、Hermes 轉送。下層：OpenAI 相容的 /v1/chat/completions（不用 openai SDK）、後端的管理 API（經 admin）。
  切後端只改 `.env` 的 `LLM_BASE_URL` 與 `llm_runtime_config.json` 的 `backend`。

介面：
- `LLMService.generate_reply(...)`：組 prompt bundle、呼叫模型（可帶工具輪）、錯誤轉成 ⚠️ 字串與 `error_kind`。
- `LLMService.chat_raw(...)`／`chat_with_tools(...)`：自組 messages 的一問一答／工具呼叫版，錯誤往外丟。
- `LLMService.probe(...)`／`probe_backend(model)`：拿閘門真的算一次，看後端活不活。`probe_as_is(model, messages=)`：
  對不走一般確認載入的模型（讀字模型）送一次請求，不推載入選項、不自癒。`probe_reply(model, messages=, max_tokens=,
  reasoning_effort=)`：照一般請求的思考設定送一題，看這顆收不收這組設定、寫不寫得出字（插話的重測）。
- `LLMService.ensure_model_loaded(model)`／`release_model(model)`／`model_loaded(model)`／`replaced_backends()`：載入選項、卸載、狀態。
  `loaded_models()`（後端載著哪些，名稱 → pid、pinned…；查名字用 `find_loaded`）、`backend_trouble(window)`（後端最近壞過沒）、
  `pin_model(model)`（釘選）、`resolve_embed_model()`。
- `LLMService.load_ocr_model(verify_messages=, require=, ...)` → `OcrLoadResult`：把讀字模型載回來（拿閘門、照設定檔
  `ocr_load_options`、讀一張小圖確認、釘選），只給每分鐘的檢查用；失敗不重試。
- `model_swap_in_progress()`：bot 正拿著顯示卡換入審核模型、載入或換模型（/askai 排隊提示用）。
- `LLMService.held_backend(owner, gate_seconds=)` → `BackendSession`：拿著閘門的後端會話（`inventory`、`load`、`unload`、`pin`、
  `verify`、`reply`、`options_for`、`options_match`、`write_config`、`remaining`）；常駐與換角色只經它。
  `backend_inventory(available=)`：閘門外唯讀的後端現況；`pin_model(model, pinned=)`：閘門外補釘、解釘。
  `options_match(載著的, 要的)`／`options_fingerprint(選項, 存著的)`：載入選項是不是同一套、量佔用時的指紋。
- `ModelSwapError`：換模型沒做成、請求沒送出。`ModelRetired`（它的子類）：排隊時選的模型被設定檔換下來了、不能轉給別顆。
- `LLMService.gate_model(name)`：拿到閘門之後、送出之前決定實際送哪顆（主模型那幾欄換下來的轉給新主模型；
  其他換下來的、換入清單裡的丟 `ModelRetired`）。
- `log_llm_usage(trace, model, completion)`：每個請求一行用量紀錄。
- `collect_reasoning()`：一段期間裡模型回應的思考內容（插話的紀錄檔用）。
- `ClaudeCall`：交給 Hermes 的一題算誰的、思考深淺、輸出上限；花費、新跨過的門檻、網搜來源、查了什麼收回這裡。
- `claude_input_tokens(system, messages, tools=)`：預扣用的輸入估計（轉送端點用；圖一張照上限算，其餘照
  UTF-8 位元組 ÷ `CLAUDE_BYTES_PER_TOKEN`）。
- `LLMService.prompt_bundle(prompt, system, tool_instructions=, has_tools=, **context)`：組一題的 prompt bundle（`generate_reply`
  用它，交給 Hermes 的對話也用同一份）；`PROMPT_FIELDS`：`generate_reply` 的參數裡屬於 prompt 的那幾個。`check_claude_request(system_texts, model)`：送 Claude 前的檢查（總開關、
  只給本地的守則）；`claude_failure_result(kind, detail, log, messages)`：Claude 沒答的結果。
- `hermes_job_input(bundle)` → （instructions, input）：一題交給 Hermes 時送什麼；`hermes_reply_result(status, output, failure,
  refusal, bundle)`：Hermes 做完的樣子換成 `GenerateReplyResult`（沒答時是 `claude_` 開頭的種類，`local_reason` 照用；算不算
  回答照 `services.hermes_jobs.answered`）。
- `ClaudeUnavailable`：Claude 這次沒送出或沒答（`kind` 以 `claude_` 開頭），`generate_reply` 回同名的 `error_kind`
  （細節在 `error_detail`：額度是哪個上限、API 錯誤的種類），呼叫端照它決定要不要改用本地模型。
- `note_claude_outcome(error_kind=)`：轉送端點打 Claude 的結果記進狀態；`claude_unreachable()`：最近一次是失敗、
  而且就在十分鐘內（交辦研究看這個決定收不收單）；`claude_ready_kind()`：現在不能送的種類（總開關關著），能送回 None
  （送出前的檢查與交辦研究、夜間共用）。
- `claude_status()`：狀態面板讀的現況（哪幾個工作區有金鑰、上次成功與上次 API 錯誤；不打網路）。

規則：
- 對話請求一律拿 GPU 閘門（`stream_exclusive`）才送，確認載入（推載入選項）也在閘門裡；閘門不可重入，拿著閘門時不可再叫
  `chat_raw`／`generate_reply`。
- 拿著閘門改模型（載入、卸載、釘選、寫設定檔的模型欄位）只經 `held_backend`：整段有總時限（`ModelResidencySettings`：
  前進的步驟用到 `forward_deadline`、收拾用到 `deadline`），遠低於別的行程等鎖檔 15 分鐘就硬闖的上限。
- 拿到閘門才決定送哪顆（`gate_model`）：送請求的名字在排隊前就選好了（呼叫端先解析、整批先解析好的長工作），換模型那幾分鐘
  排進來的請求帶著舊名字，照送會讓後端把舊模型載回來（新的沒釘就被擠掉、兩顆大模型同時在、或放不下清空全部）。拿著閘門送請求的
  地方都經它（守衛擋）；思考強度也照實際送的那顆換級數（`_chat_completion_checked` 在閘門裡才建請求的 extra_body）。
- 設定檔 `backends.<後端>.swap_in_models` 的模型不常駐：它的請求排進換入隊伍，由一個背景 task 拿著閘門卸主模型、載入它、
  依序送完（同一段時間排隊的共用一次換入，一輪最多 `ModelSwapSettings.batch_limit` 個）、卸掉、載回主模型。換不進來時請求丟
  `ModelSwapError`（`generate_reply` 回 `error_kind="model_swap"`），暫停換入 `ModelSwapSettings.pause_seconds`、通知群主，呼叫端自己決定要不要改用主模型。
- 後端之間的差異（思考設定的寫法、載入、自癒）交給 `llm.client.backend_admin` 與各家 admin；這裡只看能力（admin 有沒有那個方法），
  不認得後端名字。
- 讀字模型不在請求路徑上載入（不進 `model_load_options`）：只有 `load_ocr_model` 載它，呼叫端（讀圖核心每分鐘的檢查）
  負責什麼時候載（開關、不在多久、後端最近壞過沒、維護時段），這裡負責怎麼載（閘門、等別的載入做完、該在的模型在、只送一次）。
- Claude（`is_claude_model`）一律經 Hermes 打（`commands.llm_commands.LLMCommands.tool_reply` 開成對話工作），這裡不送：
  模型是 Claude 的請求在送出前丟 `ClaudeUnavailable(kind="claude_unavailable", detail="not_via_hermes")`，不會被送到本地
  後端。交給 Hermes 前一定過 `check_claude_request`；預扣、結算、上游的錯在轉送端點（`services.llm_proxy.ClaudeRelay`）。

例外與決策：
- 換模型而不是讓後端自己擠：後端同時只能載兩顆對話模型、顯示卡也放不下第三顆，讓它照最久沒用的規則擠會擠掉讀字模型，
  放不下時載入失敗還會清空全部模型。換掉主模型那格空間最大；代價是一輪要幾十秒、其他對話請求排隊，主模型換了行程、
  提示詞快取變空（實測數字記在交接檔讀圖區塊 askai-image-read 換模型那段）。
- 換入的那一輪在背景 task 裡做：呼叫端（一份表單）被取消時，卸到一半的主模型照樣載回。
- 拿著閘門的載入、卸載一律經 `_admin_load`／`_admin_unload`（`_run_to_end`）：被取消時等執行緒裡的那一步做完才放閘門；
  用 `asyncio.to_thread` 的話取消會馬上往外走，閘門放掉時後端還在載。
"""
from __future__ import annotations

import asyncio
import base64
import copy
import hashlib
import inspect
import json
import logging
import shlex
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, Awaitable, Callable, Iterable, Iterator, List, Optional

from dataclasses import dataclass, field
from pathlib import Path

from llm.client.gpu_gate import GpuBusy, current_owner, gpu_exclusive, stream_exclusive, wait_at_most
from llm.client.backend_admin import admin_for, chat_style_for, snapshot_probes
from llm.client.embedding_client import make_safe_llm_embedding
from llm.client.anthropic_client import image_data_url
from llm.client.tool_calls import ToolRunner, assistant_message, call_name_and_arguments, has_tool_call_text, tool_message
from llm.preprocess.vision_image import is_universal_image, to_png_first_frame
from llm.prompt.prompt_builder import build_prompt_bundle, local_guardrails_text
from llm.client.http_client import (
    BackendInventory,
    LlmAPIError,
    LlmConnectionError,
    LlmHttpClient,
    LlmTimeoutError,
    LoadedModel,
    backend_looks_broken,
    backend_message,
)

from sys_settings import switches
from sys_settings.llm_settings import (
    ClaudeSettings,
    ConfigWrite,
    LLMRuntimeConfig,
    LLMServiceSettings,
    ModelResidencySettings,
    ModelSwapSettings,
    fit_reasoning_effort,
    is_claude_model,
    load_context_safety_rules,
    load_llm_runtime_config,
    model_key,
    replaced_model,
    update_llm_runtime_config,
)
from services.claude_usage import Charge, Notice
from utils.safe_write import JsonChange
from utils import owner_alerts
from utils.background_tasks import spawn

logger = logging.getLogger(__name__)
anomaly_logger = logging.getLogger("llm_anomaly")

LLM_SERVICE_SETTINGS = LLMServiceSettings()

#: 探測等 GPU 閘門的時限：探測的時限再多這幾秒（別的工作佔著時回報「忙」，不乾等）
_PROBE_GATE_GRACE = 30.0

#: 設定檔 extra_body 裡有不會送出的欄位（思考設定改由頂層決定、這家收不到的）的警告記過了沒：(後端, 欄位)，同一組一個行程只記一次
_stale_think_keys_warned: set[tuple[str, tuple[str, ...]]] = set()
#: 要的思考強度那顆模型不收（換了級數或沒帶）的警告記過了沒：(模型, 要的強度, 那顆收哪些)，同一組一個行程只記一次；
#: 熱讀換了那顆收的，換成的結果可能不同，所以收哪些也算在鍵裡
_effort_changes_warned: set[tuple[str, str, Optional[tuple[str, ...]]]] = set()

#: 換模型（設定檔 `swap_in_models`）時閘門持有者名稱的開頭：/askai 排隊時看到它，就告訴使用者在等什麼
SWAP_OWNER_PREFIX = "swap:"
#: 拿著閘門載入、卸載、換角色（模型常駐、主控台）時閘門持有者名稱的開頭；排隊提示一樣認得
MODELS_OWNER_PREFIX = "models:"
#: 拿著閘門改模型的時限；測試換成自己的一份
_RESIDENCY = ModelResidencySettings()
#: 換模型的細項（一輪上限、出事暫停多久、卸載與載入的時限）；測試換成自己的一份
_SWAP = ModelSwapSettings()

#: `collect_reasoning` 期間每次模型回應的思考內容收在這裡；沒在收時是 None
_REASONING_SINK: ContextVar[Optional[list[str]]] = ContextVar("reasoning_sink", default=None)


@contextmanager
def collect_reasoning() -> Iterator[list[str]]:
    """這段期間（同一個 task 裡）每次模型回應的思考內容依序收進回傳的 list；工具輪每一輪各一段。

    後端每次都回思考內容，平常不記：插話要查「為什麼回錯人」時沒有它只能猜，所以插話的紀錄檔要它。"""
    sink: list[str] = []
    token = _REASONING_SINK.set(sink)
    try:
        yield sink
    finally:
        _REASONING_SINK.reset(token)



@dataclass
class ClaudeCall:
    """交給 Hermes 的一題算誰的、怎麼送：`effort` 思考深淺（乾爹串 low、/askai 高階 medium）、`max_tokens` 輸出上限
    （思考也算在裡面，至少留 16K）。`notices` 收結算時新跨過的提醒門檻、`spent_usd` 收這題花了多少、`sources`
    收用到的 Claude 網搜來源、`lookups` 收在 search-mcp 查了什麼（/askai 收夜間資料庫的候選用；不進回應紀錄）。"""

    charge: Charge
    effort: str = "medium"
    max_tokens: int = 16000
    notices: list[Notice] = field(default_factory=list)
    spent_usd: float = 0.0
    sources: list[str] = field(default_factory=list)
    lookups: list[dict[str, str]] = field(default_factory=list)


class ClaudeUnavailable(LlmAPIError):
    """Claude 這次沒送出或沒答：`kind` 是 `claude_off`（總開關關著）、`claude_quota`（上限不夠）、`claude_ledger`
    （帳寫不進去）、`claude_guardrail`（系統提示詞混進只給本地模型的守則）、`claude_unavailable`（沒送成，`detail` 是
    原因：API 錯誤的種類、Hermes 的狀態，或 `not_via_hermes`＝想在 bot 裡直接送）、`claude_refusal`（Claude 擋下這題，
    `detail` 是類別）。"""


#: Claude 這次沒答時給看回答的人的話（呼叫端會改用本地模型的就不會出現在群裡）
CLAUDE_REPLIES = {
    "claude_refusal": "⚠️ 這題被 Claude 的安全規則擋下了，換個問法試試。",
    "claude_quota": "⚠️ 這期的 Claude 額度用完了。",
}
_CLAUDE_REPLY_DEFAULT = "⚠️ Claude 暫時用不了，請稍後再試。"
#: 估輸入 token：UTF-8 幾個位元組算一個 token（中文一個字三個位元組、大約一個 token；英文會估多，預扣寧可多）；
#: 一張圖照最大的算
CLAUDE_BYTES_PER_TOKEN = 3
_CLAUDE_IMAGE_TOKENS = 4800

#: 上次成功、上次 API 錯誤（種類、時間）：狀態面板讀
_claude_last: dict[str, Any] = {}


def note_claude_outcome(error_kind: Optional[str] = None, *, alert: bool = False) -> None:
    """轉送給 Hermes 的端點打 Claude 的結果記進狀態：成功記時間，失敗記種類與時間（狀態面板、交辦研究
    「線上模型連不上就不收單」都讀這份）。"""
    if error_kind is None:
        _claude_last["ok_at"] = time.time()
    else:
        _claude_last.update(error_kind=error_kind, error_at=time.time(), alert=alert)


def claude_unreachable(window_seconds: float = 600) -> bool:
    """最近一次打 Claude 是失敗的，而且就在 `window_seconds` 內（之後有成功就不算）。"""
    error_at = _claude_last.get("error_at", 0)
    return error_at > _claude_last.get("ok_at", 0) and time.time() - error_at < window_seconds


def claude_status() -> dict[str, Any]:
    """狀態面板讀的現況：`keys`（哪幾個工作區有金鑰）、`ok_at`、`error_kind`、`error_at`、`alert`（那個錯要不要人處理）。"""
    settings = ClaudeSettings()
    keys = [ws for ws, key in (("sponsor", settings.sponsor_api_key), ("nightly", settings.nightly_api_key)) if key]
    return {"keys": keys, **_claude_last}


#: `generate_reply` 的參數裡組 prompt 用的那幾個（其餘是送請求用的：模型、思考、上限…）。交給 Hermes 的對話照它把
#: 同一組參數分成 prompt 與請求兩半；照 `build_prompt_bundle` 的參數算，那邊加了欄位這裡跟著有
PROMPT_FIELDS = frozenset({"prompt", "system"}) | frozenset(
    name for name in inspect.signature(build_prompt_bundle).parameters
    if name not in {"safety_rules", "latest_open_tag", "latest_close_tag", "user_query_text", "has_tools"})


def claude_failure_result(kind: str, detail: Any, prompt_record_log: str,
                          messages: list[dict[str, object]]) -> "GenerateReplyResult":
    """Claude 沒答的結果（`generate_reply` 與交給 Hermes 的對話共用）：回給使用者的話照種類，細節放 `error_detail`，
    呼叫端照它決定要不要改用本地模型。"""
    return GenerateReplyResult(reply=CLAUDE_REPLIES.get(kind, _CLAUDE_REPLY_DEFAULT), prompt_record_log=prompt_record_log,
                               messages_sent=messages, error_kind=kind, error_detail=str(detail) if detail else None)


def hermes_job_input(bundle: Any) -> tuple[str, Any]:
    """一題的 prompt bundle → 交給 Hermes 的（instructions, input）：系統提示詞整段當 instructions，user 那則當 input
    （跟本地模型收到的是同一份文字；`HermesJobs.run` 送出前另外在 Hermes 會當成引用的 `@` 後面補一個空白，`bundle`
    與回應紀錄留的是沒補的那一份）。有圖時 input 是一則 user 訊息、圖在文字前面，圖一律轉成 JPEG 或 PNG 的 data URL。"""
    system = next((str(m.get("content") or "") for m in bundle.messages if m.get("role") == "system"), "")
    user = next((m for m in reversed(bundle.messages) if m.get("role") == "user"), {})
    text = str(user.get("content") or "")
    images = [image for image in user.get("images") or [] if image]
    if not images:
        return system, text
    parts: list[dict[str, Any]] = [{"type": "image_url", "image_url": {"url": image_data_url(image)}} for image in images]
    parts.append({"type": "text", "text": text})
    return system, [{"role": "user", "content": parts}]


def hermes_reply_result(status: str, output: str, failure: Optional[tuple[str, Optional[str]]], refusal: Optional[str],
                        bundle: Any) -> "GenerateReplyResult":
    """交給 Hermes 的一題做完 → 和 `generate_reply` 一樣的結果，呼叫端照原本的方式送出或改用本地。
    Claude 擋下（轉送端點記的 `refusal`）→ `claude_refusal`；做完、有回答、轉送也沒記錯 → 回答；轉送記了沒送成的原因
    → 那個原因（額度、暫停中、連不上…，`local_reason` 照它講）；其他（沒開成、逾時、問不到、Hermes 自己失敗、空的）
    → `claude_unavailable`，細節是 `hermes_<狀態>`。Hermes 遇到錯誤會自己收尾成一般的回答，所以先看轉送記的。"""
    messages = list(bundle.messages)
    if refusal:
        return claude_failure_result("claude_refusal", "" if refusal == "refusal" else refusal, bundle.prompt_record_log,
                                     messages)
    from services.hermes_jobs import answered     # 用到才載：hermes_jobs 經轉送端點會載入這個模組
    if answered(status, output, failure, refusal):
        return GenerateReplyResult(reply=output, prompt_record_log=bundle.prompt_record_log, messages_sent=messages,
                                   error_kind=None)
    if failure is not None:
        return claude_failure_result(failure[0], failure[1], bundle.prompt_record_log, messages)
    detail = f"hermes_{status}" if status != "completed" else "hermes_empty"
    return claude_failure_result("claude_unavailable", detail, bundle.prompt_record_log, messages)


def check_claude_request(system_texts: Iterable[str], model: str) -> None:
    """交給 Hermes 之前一定要過的檢查：總開關開著，系統提示詞沒混進只給本地模型的守則（混進了通知群主）。
    不過丟 `ClaudeUnavailable`。"""
    _claude_ready()
    local = local_guardrails_text()
    if local and any(local in str(text or "") for text in system_texts):
        owner_alerts.emit("claude_guardrail", model, "送 Claude 的系統提示詞混進了只給本地模型的守則，已擋下沒送")
        raise ClaudeUnavailable("系統提示詞混進只給本地模型的守則", kind="claude_guardrail")


#: `claude_ready_kind` 的種類 → 丟 `ClaudeUnavailable` 時的說明
_NOT_READY = {"claude_off": "Claude 總開關關著"}


def claude_ready_kind() -> Optional[str]:
    """現在不能送 Claude 的原因種類：總開關關著 `claude_off`；能送回 None。
    不看最近連不連得上（`claude_unreachable`）：那份只有乾爹工作區會記，要不要看由呼叫端決定。"""
    if switches.current().claude_mode != "on":
        return "claude_off"
    return None


def _claude_ready() -> None:
    """總開關開著才送；不然丟 `ClaudeUnavailable`。"""
    kind = claude_ready_kind()
    if kind is not None:
        raise ClaudeUnavailable(_NOT_READY[kind], kind=kind)


def claude_input_tokens(system: Any, messages: Any, tools: Any = None) -> int:
    """預扣用的輸入估計（Hermes 的轉送端點用）：圖一張照上限算、不看圖的資料多長（本文裡是整段 base64，照位元組算會
    多估幾十倍）；其餘（文字、工具參數與結果、工具宣告）照 UTF-8 位元組數 ÷ `CLAUDE_BYTES_PER_TOKEN`。`system` 與每則的 `content` 是字串或區塊清單都收，工具結果裡的圖也算。"""
    images = 0

    def without_images(value: Any) -> Any:
        nonlocal images
        if isinstance(value, dict):
            if value.get("type") == "image":
                images += 1
                return None
            return {key: without_images(item) for key, item in value.items()}
        if isinstance(value, list):
            return [without_images(item) for item in value]
        return value

    rest = without_images({"system": system, "messages": messages, "tools": tools or []})
    return len(json.dumps(rest, ensure_ascii=False).encode("utf-8")) // CLAUDE_BYTES_PER_TOKEN + images * _CLAUDE_IMAGE_TOKENS


class ModelSwapError(LlmAPIError):
    """換模型沒做成（卸不掉主模型、要用的模型載不進來、換入暫停中、這一輪中斷）：請求根本沒送出，不是請求本身的問題，
    呼叫端可以改用主模型。`generate_reply` 把它轉成 `error_kind="model_swap"`。"""

    def __init__(self, message: str, *, detail: str = "") -> None:
        super().__init__(message, detail=detail, kind="model_swap")


class ModelRetired(ModelSwapError):
    """請求排隊時選的模型在拿到閘門前被設定檔換下來了，而且不能轉給別顆（讀字、向量、重排、審核換下來或清空的；
    換入清單裡的走到一般路徑）：沒送出。種類照舊是 `model_swap`，呼叫端已有的退回（審核改用主模型、讀圖由主模型看）照樣生效。"""


@dataclass
class _SwapJob:
    """換入隊伍裡的一個請求：`send` 在閘門裡、模型換進來之後才叫（不再拿閘門）；結果或例外交給 `future`。"""
    send: Callable[[], Awaitable[dict[str, Any]]]
    future: "asyncio.Future[dict[str, Any]]"


#: 每顆換入模型一條隊伍、正在跑的那個背景 task、上次換入失敗的時刻。模組層級：每份印象表單各建一個 LLMService，
#: 同時送出的審核要排同一條隊、共用一次換入
_SWAP_JOBS: dict[str, deque[_SwapJob]] = {}
_SWAP_ROUNDS: dict[str, asyncio.Task] = {}
_SWAP_FAILED_AT: dict[str, float] = {}
#: 這個行程有沒有清過上一個行程留下的換入模型（換到一半被重啟、或載入逾時後才載好的那顆）
_SWAP_LEFTOVERS_CHECKED = False
#: 看時間、睡覺經過這兩個名字：測試換成假時鐘
_swap_clock = time.monotonic
_swap_sleep = asyncio.sleep


def model_swap_in_progress() -> bool:
    """bot 正拿著顯示卡換入審核模型、載入或換模型：/askai 排隊時據此告訴使用者為什麼要等。"""
    owner = current_owner()
    return bool(owner and owner.startswith((SWAP_OWNER_PREFIX, MODELS_OWNER_PREFIX)))


def log_llm_usage(trace_label: str, model: str, completion: dict[str, Any]) -> None:
    """每個 LLM 請求記一行：哪個功能、prompt 多長、命中快取多少、重算多少、讀 prompt 花多久。

    為什麼要記：只有一個處理槽，功能之間會互相洗掉 prompt 快取，被洗掉就得整份重讀（每次多十幾秒）；
    沒有逐筆紀錄就看不出是誰洗掉誰（KV cache 管理，2026-10-08）。欄位取自 llama.cpp 回應的
    `timings`，其他後端沒有就退回 OpenAI 格式的 `usage`。只記數字，不記 prompt 內容。
    """
    usage = completion.get("usage") or {}
    timings = completion.get("timings") or {}
    cached = timings.get("cache_n", (usage.get("prompt_tokens_details") or {}).get("cached_tokens"))
    # trace 的前綴就是功能（ask-、amb-、diary-、tgfilter-、autofill-）
    feature = trace_label.split("-", 1)[0] if trace_label and trace_label != "-" else "-"
    draft = (f"{timings['draft_n_accepted']}/{timings['draft_n']}"
             if "draft_n" in timings and "draft_n_accepted" in timings else "-")
    logger.info(
        "llm_usage feature=%s trace=%s model=%s prompt=%s cached=%s computed=%s prompt_ms=%s"
        " output=%s tok_s=%s draft=%s",
        feature, trace_label, model, usage.get("prompt_tokens", "-"), "-" if cached is None else cached,
        timings.get("prompt_n", "-"), _round_or_dash(timings.get("prompt_ms")),
        usage.get("completion_tokens", timings.get("predicted_n", "-")),
        _round_or_dash(timings.get("predicted_per_second"), 1), draft,
    )


def _round_or_dash(value, digits: int = 0):
    return "-" if value is None else round(float(value), digits) if digits else int(round(float(value)))


def _convert_messages_for_openai(
    messages: list[dict[str, object]],
) -> list[dict[str, object]]:
    """把 Ollama 風格 messages 轉成 OpenAI vision schema。

    Ollama: ``{"role": "user", "content": "...", "images": ["base64..."]}``
    OpenAI: ``{"role": "user", "content": [{"type":"text"...},{"type":"image_url"...}]}``

    無 images 的訊息原封不動回傳；保留原 dict 其他鍵。
    Discord 上傳格式以 jpeg/png 為主，data URL prefix 用 jpeg 即可（model 端不嚴格驗證）。

    **多張圖一定要拆成多則訊息**，不能塞在同一則的 content 裡。實測後端解析
    「單一 message 內多個 image_url」時**每隔一張丟一張**（prompt_tokens 只認 ⌈n/2⌉ 張：
    送 2 張跟 1 張一樣、3 張等於 2 張、6 張等於 3 張），拆成一圖一則就完全線性、全部吃進去。
    這是中間層的解析 bug，不是模型能力限制——同一個模型在多則訊息下讀得出連續幀的變化。
    圖片排在文字之前，維持「先看圖、再讀問題」的順序。
    """
    converted: list[dict[str, object]] = []
    for msg in messages:
        images = msg.get("images")
        if not images:
            converted.append(msg)
            continue
        role = msg.get("role", "user")
        base = {k: v for k, v in msg.items() if k not in ("images", "content")}
        for image_b64 in images:
            converted.append({
                **base, "role": role,
                "content": [{
                    "type": "image_url",
                    "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"},
                }],
            })
        text = msg.get("content", "") or ""
        if text:
            converted.append({**base, "role": role,
                              "content": [{"type": "text", "text": text}]})
    return converted


def _downgrade_images(messages: list[dict[str, object]]) -> Optional[list[dict[str, object]]]:
    """把 messages 裡「非 jpeg/png」的圖退成 PNG 第一幀。

    回 None ＝ 沒有可退的圖（沒帶圖，或本來就全是 jpeg/png）→ 呼叫端不必重試，
    因為那代表失敗跟圖片格式無關。
    """
    changed = False
    out: list[dict[str, object]] = []
    for msg in messages:
        images = msg.get("images")
        if not isinstance(images, list) or not images:
            out.append(msg)
            continue
        converted: list[str] = []
        for b64 in images:
            try:
                raw = base64.b64decode(b64)
            except Exception:
                converted.append(b64)
                continue
            if is_universal_image(raw):
                converted.append(b64)
                continue
            png = to_png_first_frame(raw)
            if png == raw:          # 轉不動（沒 Pillow / 格式不認得）→ 維持原樣
                converted.append(b64)
            else:
                converted.append(base64.b64encode(png).decode("utf-8"))
                changed = True
        new_msg = dict(msg)
        new_msg["images"] = converted
        out.append(new_msg)
    return out if changed else None


@dataclass(frozen=True)
class ChatMessageResult:
    """`chat_with_tools` 的回傳：完整 assistant message 的重點欄位。

    `chat_raw` 只取 content 字串，tool-calling 需要看到 `tool_calls` 與
    `finish_reason` 才能驅動 agent loop，故另開一支並回傳結構化結果。

    tool-calling 時 `content` 正常就是空字串（模型把輸出放進 tool_calls），
    因此本型別**不把空 content 視為錯誤**——這正是與 `chat_raw` 的關鍵差異。
    """

    content: str
    tool_calls: list[dict[str, Any]]
    finish_reason: str
    usage: dict[str, Any]

    @property
    def wants_tool_call(self) -> bool:
        return bool(self.tool_calls)


#: 有給長度上限的回答撞到上限時，接在結尾的說明（給看回答的人）
TRUNCATED_NOTE = "（回答到長度上限被截斷）"
#: 關掉思考重答仍沒有答案時回給使用者的話：題目本身多半不長，是模型想不完，叫人「拆小」會誤導
THOUGHT_TOO_LONG_REPLY = "⚠️ 這題想太久，沒整理出答案。換個問法再問一次看看。"
#: 回答裡只有工具呼叫漏成的文字（`has_tool_call_text`）時回給使用者的話：查到一半、沒寫出答案
TOOL_TEXT_REPLY = "⚠️ 這題查到一半沒整理出答案，換個問法再問一次看看。"
#: 撞到長度上限時記進 anomaly log 的思考結尾長度：看得出卡在哪就夠，整段會撐爆 log
REASONING_TAIL_CHARS = 1500
#: 查滿輪數還想查時提醒模型的話（/askai 的語氣：要它回答）。插話另給自己那句（`generate_reply` 的 `tool_nudge`）：
#: 這句會把本該閉嘴的插話推向開口
TOOL_ROUNDS_NUDGE = "（不能再查了。請就上面已經查到的資料，直接回答原本的問題。）"


@dataclass(frozen=True)
class GenerateReplyResult:
    """generate_reply 結果。失敗時 reply 是友善字串、error_kind 標記類型。

    支援前兩個欄位 tuple unpacking 以保持與舊 caller 相容（`reply, log = ...`）。
    """

    reply: str
    prompt_record_log: str
    messages_sent: list[dict[str, object]]
    error_kind: Optional[str] = None  # None=success / 'no_choices' / 'empty_content' / 'http_error' / 'timeout' / 'connection' / 'model_swap'（換模型沒做成、沒送出）/ 'length'（想太久沒答案）/ 'tool_text'（回答只是工具呼叫漏成的文字）/ 'unknown'
    #: 錯誤的細節：Claude 額度不夠時是哪個上限（`user` 那位乾爹、`pool` 這期總額、`nightly` 今天夜間工作的），API 失敗時是錯誤種類、拒答時是類別；
    #: `http_error` 是後端回的狀態碼（4xx 是這個請求本身不被收，再送一樣失敗）
    error_detail: Optional[str] = None

    def __iter__(self):
        yield self.reply
        yield self.prompt_record_log


# 對外保留別名：caller 與 generate_reply 已捕捉此名稱
LLMAPIError = LlmAPIError


#: 載讀字模型時閘門持有者的名稱
OCR_LOAD_OWNER = "ocr_load"
#: 管理 API 與探測會丟的例外：都當「這一步沒做成」
_ADMIN_ERRORS = (LlmAPIError, LlmTimeoutError, LlmConnectionError)


def find_loaded(snapshot: Optional[dict[str, dict[str, Any]]], model: Optional[str]) -> Optional[dict[str, Any]]:
    """`loaded_models()` 的結果裡這顆模型的那一筆（名稱前的 `user.` 有沒有寫都認）；不在、沒查到回 None。"""
    if not snapshot or not model:
        return None
    return snapshot.get(model_key(model))


def _entry_pid(entry: Optional[dict[str, Any]]) -> Optional[int]:
    pid = entry.get("pid") if isinstance(entry, dict) else None
    return pid if isinstance(pid, int) else None


async def _run_to_end(func: Callable[..., Any], /, **kwargs: Any) -> Any:
    """在執行緒裡跑一個管理 API 的呼叫；呼叫端被取消時等它做完才讓取消往外走：呼叫端拿著閘門，一往外走閘門就放掉，
    執行緒裡的載入卻還在跑，下一個拿閘門的（換模型）就會在模型載到一半時動模型。"""
    task = asyncio.ensure_future(asyncio.to_thread(func, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait([task])
        if not task.cancelled():
            task.exception()   # 做完的結果不管成敗，標成已讀，免得事後記「沒人取用的例外」
        raise


def _arg_pairs(args: Any) -> set[tuple[str, Optional[str]]]:
    """`llamacpp_args` 拆成（旗標, 值）：後端載著的那份多了它自己合併進來的旗標，比對時只看這邊要的每一對在不在。"""
    try:
        tokens = shlex.split(str(args or ""))
    except ValueError:
        tokens = str(args or "").split()
    pairs: set[tuple[str, Optional[str]]] = set()
    index = 0
    while index < len(tokens):
        token = tokens[index]
        value = None
        if index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
            value = tokens[index + 1]
            index += 1
        pairs.add((token, value))
        index += 1
    return pairs


def options_match(loaded: Optional[dict[str, Any]], wanted: Optional[dict[str, Any]]) -> bool:
    """載著的那筆（health 的 `recipe_options`）跟這份選項是不是同一套。`wanted` 是 None 或空的算一樣（不帶參數就是照後端存著的，
    請求路徑也不會推）。後端比的是合併後的完整選項、載著的那份多了它自己加的旗標，這裡只看要的每一個鍵：`llamacpp_args`
    看要的每一對旗標都在、`llamacpp_device` 不分大小寫、其他鍵要相等；釘不釘不算選項。"""
    if not wanted:
        return True
    loaded = loaded or {}
    for key, value in wanted.items():
        if key == "pinned":
            continue
        if key == "llamacpp_args":
            if not _arg_pairs(value) <= _arg_pairs(loaded.get(key)):
                return False
        elif key == "llamacpp_device":
            if str(value).strip().lower() != str(loaded.get(key) or "").strip().lower():
                return False
        elif loaded.get(key) != value:
            return False
    return True


def options_fingerprint(options: Optional[dict[str, Any]], saved: Optional[dict[str, Any]] = None) -> str:
    """量佔用時那份載入選項的指紋：照鍵排序的 JSON 取 sha256 前 12 碼；不帶參數的（後端用存著的）取後端存著的那份。
    量的時候與比的時候都照這一條算，選項改了就知道量過的數字不能用了。"""
    chosen = options if options else (saved or {})
    text = json.dumps({k: v for k, v in chosen.items() if k != "pinned"}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


@dataclass(frozen=True)
class LoadSent:
    """`BackendSession.load` 一次的結果。`outcome`：`loaded`＝後端回成功；`appeared_late`＝請求逾時、之後在 health 看到它出現；
    `error`＝後端回錯；`timeout`＝逾時後等到期限都沒出現。不比對前後（有沒有清空到別顆由呼叫端比）。"""
    outcome: str
    seconds: float
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.outcome in ("loaded", "appeared_late")


class BackendSession:
    """拿著 GPU 閘門的後端會話（`LLMService.held_backend` 給）：載入、卸載、釘選、確認、寫設定檔都要經它，離開閘門之後再叫任何
    方法丟 `RuntimeError`。同步的管理 API 一律經 `_run_to_end`：被取消也等它做完才往外走，閘門不會在模型載到一半時放掉。

    `deadline`＝拿到閘門的時刻＋`gate_hold_max_seconds`；`forward_deadline`＝再扣掉替收拾留的時間：前進的步驟（載入與逾時後的
    等待、驗證）用到它為止，收拾用到 `deadline` 為止，每一步的時限取「自己的上限」與「到期剩下的」較小的。"""

    def __init__(self, llm: "LLMService", admin: Any, *, owner: str, started: float,
                 settings: ModelResidencySettings) -> None:
        self._llm = llm
        self._admin = admin
        self.owner = owner
        self.settings = settings
        self.started = started
        self.deadline = started + settings.gate_hold_max_seconds
        self.forward_deadline = self.deadline - settings.restore_reserve_seconds
        self._closed = False

    def _check(self) -> None:
        if self._closed:
            raise RuntimeError("顯示卡閘門已經放掉了，不能再動模型")

    def remaining(self, until: Optional[float] = None) -> float:
        """到 `until`（沒給就是 `deadline`）還有幾秒，不會是負的。"""
        return max(0.0, (self.deadline if until is None else until) - _swap_clock())

    def config(self) -> Optional[LLMRuntimeConfig]:
        return self._llm._load_runtime_config_cached()

    def options_for(self, model: str) -> Optional[dict[str, Any]]:
        """這顆要用哪份載入參數（照設定檔的 `load_options_for`）；都沒有回 None（不帶參數、照後端存著的）。"""
        cfg = self.config()
        return cfg.load_options_for(model) if cfg is not None else None

    def options_match(self, entry: Optional[LoadedModel], model: str) -> bool:
        return entry is not None and options_match(entry.options, self.options_for(model))

    async def inventory(self, *, available: bool = False) -> Optional[BackendInventory]:
        self._check()
        return await _run_to_end(self._admin.inventory, available=available)

    async def load(self, model: str, *, options: Optional[dict[str, Any]], until: float) -> LoadSent:
        """送一次載入（不存進後端的設定、不帶釘選）。請求逾時不放閘門，每 `load_poll_seconds` 秒讀 health 等它出現，
        最多等到 `until`（呼叫端給 `forward_deadline` 或收拾用的 `deadline`）。"""
        self._check()
        started = _swap_clock()
        timeout = min(self.settings.load_timeout_seconds, self.remaining(until))
        if timeout <= 0:
            return LoadSent("timeout", 0.0, "時間到了，沒有送")
        try:
            await self._llm._admin_load(model, options, timeout)
        except LlmTimeoutError:
            while _swap_clock() < until:
                await _swap_sleep(min(self.settings.load_poll_seconds, self.remaining(until)))
                inventory = await self.inventory()
                if inventory is not None and inventory.live(model) is not None:
                    return LoadSent("appeared_late", _swap_clock() - started,
                                    f"等了 {int(_swap_clock() - started)} 秒才載好")
            return LoadSent("timeout", _swap_clock() - started, f"送出載入 {int(_swap_clock() - started)} 秒還沒載好")
        except (LlmAPIError, LlmConnectionError) as exc:
            return LoadSent("error", _swap_clock() - started, (backend_message(exc) or str(exc) or type(exc).__name__)[:200])
        return LoadSent("loaded", _swap_clock() - started)

    async def unload(self, model: str) -> bool:
        """卸掉一顆；本來就不在回 False、不丟。"""
        self._check()
        timeout = max(1.0, min(self.settings.unload_timeout_seconds, self.remaining()))
        return await self._llm._admin_unload(model, timeout)

    async def pin(self, model: str, pinned: bool) -> None:
        self._check()
        await _run_to_end(self._admin.pin, model=model, pinned=pinned)

    async def _require_loaded(self, model: str) -> None:
        """送對話題之前先確認它載著、行程活著：送給沒載著的模型，後端會照它存的選項自己載進來。"""
        inventory = await self.inventory()
        if inventory is None or inventory.live(model) is None:
            raise LLMAPIError(f"{model} 沒有載著，不送", kind="not_loaded")

    async def verify(self, model: str, *, kind: str, messages: Optional[list[dict[str, object]]] = None,
                     timeout: float) -> None:
        """確認這顆能算（不自癒、不重試，失敗往外丟）：給了 `messages`（讀字模型的小圖）就送它；沒給照類型送最小請求。"""
        self._check()
        await self._require_loaded(model)
        limit = max(1.0, min(timeout, self.remaining()))
        if messages is not None or kind == "llm":
            await self._llm._probe_chat(model, messages=messages or [{"role": "user", "content": "ping"}], max_tokens=8,
                                        self_heal=False, runtime=self.config(), limit=limit)
            return
        await _run_to_end(self._admin.verify, model=model, kind=kind)

    async def reply(self, model: str, *, messages: list[dict[str, object]], think: Optional[bool],
                    reasoning_effort: Optional[str], max_tokens: int, timeout: float,
                    tools: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
        """對指定的那顆送一題、回整份回應（含 `timings`）：思考強度照它收的換，不推載入選項、不自癒、不重試。"""
        self._check()
        await self._require_loaded(model)
        limit = max(1.0, min(timeout, self.remaining()))
        return await self._llm._probe_chat(model, messages=messages, max_tokens=max_tokens, self_heal=False,
                                           runtime=self.config(), limit=limit, think=think,
                                           reasoning_effort=reasoning_effort, tools=tools)

    async def write_config(self, changes: list[JsonChange], *,
                           expect: Optional[Callable[[LLMRuntimeConfig], Optional[str]]] = None) -> ConfigWrite:
        """寫設定檔（bot 寫模型欄位只有這一條路：拿著閘門）；被取消也等它寫完才往外走。"""
        self._check()
        return await _run_to_end(update_llm_runtime_config, changes=list(changes),
                                 path=self._llm.settings.llm_runtime_model_path, expect=expect)


@dataclass(frozen=True)
class OcrLoadResult:
    """`LLMService.load_ocr_model` 一次的結果。`outcome`：
    `loaded`＝載入、讀了一張小圖（`pinned` 說有沒有釘住，沒釘住的原因在 `detail`）；`present`＝進閘門後發現已經在了；
    `busy`＝等不到閘門、後端一直在載別的（下次再試）；`blocked`＝沒設定、後端不能載、狀態查不到、該在的模型不在（沒送載入）；
    `failed`＝送了載入或驗證沒過（不重試）。`vanished`＝載入失敗後 health 裡不見的模型（送之前在、之後不在）。"""
    outcome: str
    model: str = ""
    detail: str = ""
    seconds: float = 0.0
    pid: Optional[int] = None
    pinned: bool = False
    vanished: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeResult:
    """`LLMService` 各種探測的結果：真的算了一次之後後端活不活、花了幾秒、失敗原因。
    `busy`＝這次根本沒測到（顯示卡被別的工作佔著；`probe_reply` 碰到用時才換進來的模型也是），不是後端壞了。
    `kind`＝失敗的種類，跟 `generate_reply` 的 `error_kind` 同一套（timeout、length、http_error、connection、
    empty_content…）：呼叫端拿來分「太慢」與「送不成」。"""
    ok: bool
    model: str
    seconds: float
    detail: str = ""
    busy: bool = False
    kind: str = ""


def _failure_kind(exc: BaseException) -> str:
    """探測失敗的種類，照 `generate_reply` 給 `error_kind` 的分法。"""
    if isinstance(exc, LlmTimeoutError):
        return "timeout"
    if isinstance(exc, LlmConnectionError):
        return "connection"
    if isinstance(exc, LlmAPIError):
        return "http_error" if exc.status is not None else (exc.kind or "unknown_format")
    return "unknown"


class LLMService:
    """LLM 服務封裝（透過自寫 LlmHttpClient 走 OpenAI dialect wire）。"""

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[int] = None,
    ) -> None:
        self.settings = LLM_SERVICE_SETTINGS
        self.base_url = base_url or self.settings.llm_base_url
        self.model_default = model or self.settings.llm_model
        self.timeout = timeout if timeout is not None else self.settings.llm_timeout
        self.context_safety_rules = load_context_safety_rules(self.settings.llm_context_safety_rules_path)
        # 自寫薄殼：chat / embedding / models 都走它，retry 由它內部處理；後端有管理 API（Lemonade）才掛 admin。
        # 後端是建構時讀的：換後端連 base_url（環境變數）都要換，本來就要重啟
        runtime = self._load_runtime_config_cached()
        self._client = LlmHttpClient(
            base_url=self.base_url,
            timeout=float(self.timeout),
            admin=admin_for(runtime.backend if runtime is not None else None, self.base_url),
        )

    def _load_runtime_config_cached(self) -> Optional[LLMRuntimeConfig]:
        """讀取 runtime config（檔案沒變不重讀，壞檔沿用上次；機制在 `load_llm_runtime_config` 走的 `utils.hot_files`）。
        缺檔、從沒讀成功過、或沒有模型名稱回 None：這裡的呼叫端都有退路（環境變數的模型名稱、預設後端）。"""
        try:
            runtime_config = load_llm_runtime_config(self.settings.llm_runtime_model_path)
        except RuntimeError:
            return None
        if not runtime_config.model.strip():
            return None
        return runtime_config

    def _resolve_runtime_model(self, override_model: Optional[str] = None) -> str:
        """解析本次請求模型：call override > runtime file > 預設。"""
        request_override = (override_model or "").strip()
        if request_override:
            return request_override

        runtime_config = self._load_runtime_config_cached()
        if runtime_config is not None:
            candidate = runtime_config.model.strip()
            if candidate:
                return candidate

        return self.model_default

    def resolve_request_model(self, override_model: Optional[str] = None) -> str:
        """對外提供本次請求最終模型名稱（供記錄/觀測使用）。"""
        return self._resolve_runtime_model(override_model)

    def resolve_ambient_model(self) -> Optional[str]:
        """背景插話/傾聽（功能二）用的小模型名稱；未設定回 None（呼叫端視為停用）。"""
        runtime_config = self._load_runtime_config_cached()
        if runtime_config is None:
            return None
        candidate = (runtime_config.ambient_model or "").strip()
        return candidate or None

    def resolve_ocr_model(self) -> Optional[str]:
        """專門讀圖上文字的模型名稱；沒設定回 None（讀圖就由主模型自己看）。"""
        runtime_config = self._load_runtime_config_cached()
        if runtime_config is None:
            return None
        candidate = (runtime_config.ocr_model or "").strip()
        return candidate or None

    def resolve_embed_model(self) -> Optional[str]:
        """向量模型的名稱；讀不到設定檔回 None。"""
        runtime_config = self._load_runtime_config_cached()
        if runtime_config is None:
            return None
        return (runtime_config.embed_model or "").strip() or None

    def resolve_request_think(self, override_think: Optional[bool] = None) -> bool:
        """這次請求要不要思考：呼叫端指定的優先，否則照設定檔頂層的 `think`（讀不到設定檔時 True）。
        各家怎麼寫由 `_build_chat_extra_body` 交給 `backend_admin.chat_style_for` 翻。"""
        if override_think is not None:
            return bool(override_think)
        runtime_config = self._load_runtime_config_cached()
        return runtime_config.think if runtime_config is not None else True

    async def _ensure_model_loaded(self, model: str) -> None:
        """確認後端已用 runtime config 指定的 options 載入此 model（目前只 Lemonade 有效）。

        Lemonade 預設 ctx_size 是 4096，對 personality（chat_log 13K+ token）會
        `Context size has been exceeded` 直接 5xx。在這裡 push `recipe_options.ctx_size`
        到 `/api/v1/load`，bot 變成 ctx_size 的單一控制點，不用每次去 Lemonade UI 改。

        Ollama 的上下文長度在 Modelfile 設（OpenAI 相容端點收不到），它的 admin 這一步不做事；vLLM 是 server 啟動參數、
        沒有 admin，直接略過。
        """
        runtime_config = self._load_runtime_config_cached()
        if runtime_config is None:
            return
        admin = self._client.admin
        if admin is None:   # 這家後端沒有管理 API（vLLM）
            return
        profile = runtime_config.backends.get(runtime_config.backend)
        if profile is None:
            return
        options = profile.model_load_options.get(model)
        if not options:
            return
        # 管理 API 是 sync HTTP，丟執行緒（載入要十幾到二十幾秒；快取命中時也包著保險）；呼叫端拿著閘門，被取消時等它做完
        try:
            await _run_to_end(admin.ensure_loaded, model=model, options=options)
        except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
            # 載入失敗不直接 raise：讓後續 chat_completion 嘗試打舊 ctx；如果真的撞 ctx
            # 由 chat_completion 那層 raise 才有完整 detail。這裡只 log。
            logger.warning(
                "Lemonade model load 失敗（model=%s options=%s）: %s",
                model, options, exc,
            )

    async def ensure_model_loaded(self, model: str) -> None:
        """轉發別人的請求（Hermes 的模型端點）前也要把 runtime config 的 ctx 推給 Lemonade，不然它用預設值載入。"""
        await self._ensure_model_loaded(model)

    async def release_model(self, model: str | None = None) -> bool:
        """把 LLM 從後端卸下，讓出 VRAM。回 True＝真的送出了卸載動作。

        **這是「意圖層」**：caller（產圖排程）只說「我要 GPU」，不必知道後端怎麼做；怎麼卸載是那家後端的 admin 的事
        （Lemonade 打 unload、Ollama 送 keep_alive=0），沒有 admin 的後端（vLLM：一行程一模型、沒有 swap 概念）做不到也不需要。
        與 `keep_alive` 的分工：`keep_alive`＝「閒置 N 分鐘後**可以**放」的軟提示，`release_model()`＝「現在馬上放」的硬動作。

        ⚠️ **呼叫端必須已經獨佔 GPU**（`gpu_exclusive(...)` 區段內）。否則卸載完會馬上被下一個請求自動載回來。
        admin 的卸載都走管理端點、不走對話路徑：對話路徑會再 acquire 一次閘門，呼叫端已經持有就死鎖。
        """
        target = model or self.resolve_request_model()
        runtime_config = self._load_runtime_config_cached()
        backend = runtime_config.backend if runtime_config is not None else None
        admin = self._client.admin
        if admin is None:
            logger.debug("release_model: backend=%s 不支援卸載，略過（model=%s）", backend, target)
            return False
        # 管理 API 是 sync HTTP，包 to_thread 避免阻塞 event loop
        await asyncio.to_thread(admin.unload, model=target)
        logger.info("release_model: 已卸載 backend=%s model=%s", backend, target)
        return True

    async def model_loaded(self, model: str) -> Optional[bool]:
        """這顆模型現在是不是已經載在後端、能接請求。True／False；後端說不出來（沒有這種管理 API、狀態查不到）回 None，
        怎麼看待由呼叫端決定。只查狀態、不會觸發載入：給「不想自己把模型叫起來」的呼叫端（讀圖的讀字模型）用。"""
        check = getattr(self._client.admin, "is_loaded", None)
        if check is None:
            return None
        return await asyncio.to_thread(check, model)

    async def loaded_models(self) -> Optional[dict[str, dict[str, Any]]]:
        """後端現在載著哪些模型：名稱（去掉 `user.`）→ 那一筆（pid、type、pinned…；查名字用 `find_loaded`）。後端說不出來
        （沒有這種管理 API、狀態查不到）回 None。只查狀態、不觸發載入；一次看好幾顆用。"""
        check = getattr(self._client.admin, "loaded_models", None)
        if check is None:
            return None
        return await asyncio.to_thread(check)

    async def backend_trouble(self, window_seconds: float) -> Optional[str]:
        """後端最近有沒有壞過（正在重開、自癒放棄中、這段時間有請求回報壞了）：有就回一句原因。後端的 admin 說不出來回 None。
        只看行程內的紀錄、不打網路（拿 admin 的鎖，丟執行緒）。"""
        check = getattr(self._client.admin, "recent_trouble", None)
        if check is None:
            return None
        return await asyncio.to_thread(check, window_seconds)

    async def pin_model(self, model: str, *, pinned: bool = True) -> None:
        """釘住（`pinned=False` 解除）一顆載著的模型（格子滿了不被擠掉；只設旗標、不載入、不拿閘門）。
        後端不能釘丟 `LlmAPIError(kind="unsupported")`。"""
        pin = getattr(self._client.admin, "pin", None)
        if pin is None:
            raise LLMAPIError("這個後端不能釘選模型", kind="unsupported")
        await asyncio.to_thread(pin, model=model, pinned=pinned)

    async def backend_inventory(self, *, available: bool = False) -> Optional[BackendInventory]:
        """後端現況（載著哪些、每類幾格、每張卡用了多少；`available=True` 連可以載入的清單）：閘門外、唯讀。
        後端沒有這種管理 API 時只回載著的清單、`residency_supported=False`；查不到回 None。"""
        admin = self._client.admin
        inventory = getattr(admin, "inventory", None)
        if inventory is None:
            loaded = await self.loaded_models()
            if loaded is None:
                return None
            entries = {name: LoadedModel(name, str(entry.get("type") or ""), _entry_pid(entry), entry.get("pinned") is True,
                                         True, True, {}, dict(entry)) for name, entry in loaded.items()}
            return BackendInventory(loaded=entries, gpus_supported=False, residency_supported=False)
        result = await asyncio.to_thread(inventory, available=available)
        if result is not None and any(getattr(admin, name, None) is None for name in ("load", "unload", "pin")):
            from dataclasses import replace
            result = replace(result, residency_supported=False)
        return result

    @asynccontextmanager
    async def held_backend(self, owner: str, *, gate_seconds: float,
                           settings: Optional[ModelResidencySettings] = None):
        """拿著 GPU 閘門的後端會話（`BackendSession`）：載入、卸載、換角色的步驟與退回在模型常駐那邊，這裡只給「拿著閘門才能叫」
        的原語。進入時等閘門最多 `gate_seconds`（等不到丟 `GpuBusy`）、等這個行程的載入與自癒做完（最多等到前進的期限）、
        先卸掉換入沒收乾淨的那顆；後端不能載入、卸載、釘選丟 `LlmAPIError(kind="unsupported")`。`owner` 以 `models:` 開頭。"""
        admin = self._client.admin
        if any(getattr(admin, name, None) is None for name in ("inventory", "load", "unload", "pin")):
            raise LLMAPIError("這個後端不能由 bot 載入、卸載、釘選模型", kind="unsupported")
        limits = settings or _RESIDENCY
        async with wait_at_most(gpu_exclusive(owner), gate_seconds):
            session = BackendSession(self, admin, owner=owner, started=_swap_clock(), settings=limits)
            try:
                if not await self._wait_backend_idle(until=session.forward_deadline):
                    raise GpuBusy("後端一直在載入或重開別的模型")
                runtime = self._load_runtime_config_cached()
                profile = runtime.backends.get(runtime.backend) if runtime is not None else None
                await self._clear_swap_leftovers(profile.swap_in_models if profile is not None else [])
                yield session
            finally:
                session._closed = True

    async def load_ocr_model(self, *, verify_messages: list[dict[str, object]], require: Iterable[str] = (),
                             gate_seconds: float, load_timeout: float, verify_timeout: float) -> OcrLoadResult:
        """把讀字模型載回來：拿顯示卡閘門（最多等 `gate_seconds`）、等這個行程的載入與自癒做完、卸掉換入沒收乾淨的那顆、
        再看一次它真的不在而 `require` 的模型都在，照設定檔 `ocr_load_options` 載入（不存進後端的設定）、送 `verify_messages`（呼叫端給的一張小圖）
        確認讀得了、釘選。只送一次、不重試；載入失敗時比對送之前與之後的 health，列出跟著不見的模型。
        只給每分鐘的檢查用：載入要等好幾秒、拿著閘門，不能放在請求路徑上。"""
        model = self.resolve_ocr_model()
        runtime = self._load_runtime_config_cached()
        profile = runtime.backends.get(runtime.backend) if runtime is not None else None
        options = dict(profile.ocr_load_options.get(model) or {}) if profile is not None and model else {}
        if not model:
            return OcrLoadResult("blocked", detail="沒有設定讀字模型（ocr_model）")
        if not options:
            return OcrLoadResult("blocked", model, "設定檔沒有它的載入參數（backends.<後端>.ocr_load_options）")
        admin = self._client.admin
        if any(getattr(admin, name, None) is None for name in ("load", "pin", "loaded_models")):
            return OcrLoadResult("blocked", model, "這個後端不能由 bot 載入、釘選模型")
        started = time.monotonic()
        try:
            async with wait_at_most(gpu_exclusive(OCR_LOAD_OWNER), gate_seconds):
                return await self._load_ocr_in_gate(model, options, list(require), verify_messages, runtime,
                                                    load_timeout=load_timeout, verify_timeout=verify_timeout,
                                                    started=started)
        except GpuBusy as exc:
            return OcrLoadResult("busy", model, f"顯示卡被別的工作佔著（{exc}）", time.monotonic() - started)

    async def _load_ocr_in_gate(self, model: str, options: dict[str, Any], require: list[str],
                                verify_messages: list[dict[str, object]], runtime: Optional[LLMRuntimeConfig], *,
                                load_timeout: float, verify_timeout: float, started: float) -> OcrLoadResult:
        """`load_ocr_model` 拿到閘門之後的部分。"""
        admin = self._client.admin

        def result(outcome: str, detail: str = "", **fields: Any) -> OcrLoadResult:
            return OcrLoadResult(outcome, model, detail, time.monotonic() - started, **fields)

        # 這個行程正在載入或重開別的模型（自癒、被取消後還在跑的確認載入）：等它做完，不在別顆載到一半時再送一個載入
        if not await self._wait_backend_idle():
            return result("busy", "後端一直在載入或重開別的模型")
        # 上一輪換入沒收乾淨的那顆還佔著一格的話，讀字模型載進來時後端會照最久沒用的規則擠掉別顆：先卸掉
        profile = runtime.backends.get(runtime.backend) if runtime is not None else None
        await self._clear_swap_leftovers(profile.swap_in_models if profile is not None else [])
        before = await self.loaded_models()
        if before is None:
            return result("blocked", "查不到後端載著哪些模型")
        entry = find_loaded(before, model)
        if entry is not None:
            return result("present", "已經在了", pid=_entry_pid(entry), pinned=entry.get("pinned") is True)
        missing = [name for name in require if name and find_loaded(before, name) is None]
        if missing:
            return result("blocked", f"{'、'.join(missing)} 不在")
        try:
            await _run_to_end(admin.load, model_name=model, recipe_options=options, timeout=load_timeout,
                              save_options=False)
        except _ADMIN_ERRORS as exc:
            after = await self.loaded_models()
            detail = f"載入失敗：{(backend_message(exc) or str(exc) or type(exc).__name__)[:200]}"
            if after is None:
                return result("failed", detail + "；之後查不到後端載著哪些模型")
            return result("failed", detail, vanished=tuple(sorted(name for name in before if name not in after)))
        try:
            await self._probe_chat(model, messages=verify_messages, max_tokens=8, self_heal=False, runtime=runtime,
                                   limit=verify_timeout)
        except _ADMIN_ERRORS as exc:
            return result("failed", f"載入了，但讀不了一張小圖：{(backend_message(exc) or str(exc) or type(exc).__name__)[:200]}")
        pinned, note = True, ""
        try:
            await _run_to_end(admin.pin, model=model)
        except _ADMIN_ERRORS as exc:
            pinned, note = False, f"釘選失敗：{(backend_message(exc) or str(exc) or type(exc).__name__)[:200]}"
        return result("loaded", note, pid=_entry_pid(find_loaded(await self.loaded_models(), model)), pinned=pinned)

    # ---------- 載入、卸載（拿著閘門的呼叫端用；被取消也等它做完才往外走） ----------

    async def _admin_load(self, model: str, options: Optional[dict[str, Any]], timeout: float) -> None:
        """叫後端的 admin 載入一顆（不存進後端的設定、不帶釘選）；呼叫端拿著閘門，被取消時等執行緒裡的載入做完才往外走，
        不然閘門放掉、下一個拿閘門的會在模型載到一半時動模型。"""
        await _run_to_end(self._client.admin.load, model_name=model, recipe_options=dict(options or {}),
                          timeout=timeout, save_options=False)

    async def _admin_unload(self, model: str, timeout: float) -> bool:
        """卸掉一顆；本來就不在（後端回 404：被擠掉了、或後端重啟過）回 False、不算錯。被取消時同樣等它做完。"""
        try:
            await _run_to_end(self._client.admin.unload, model=model, timeout=timeout)
        except LlmAPIError as exc:
            if exc.status != 404:
                raise
            return False
        return True

    # ---------- 拿到閘門才決定送哪顆 ----------

    def gate_model(self, name: str) -> str:
        """拿著閘門、送出之前叫：排隊時選的 `name` 被設定檔換下來了就照紀錄改送（主模型那幾欄換下來的轉給新主模型，記一行），
        不能轉的（讀字、向量、重排、審核換下來或清空的）丟 `ModelRetired`；換完的名字是換入清單裡的也丟（排隊時還不是換入用的，
        照一般路徑送會讓後端自己載它、擠掉主模型，閘門裡沒辦法改走換入）。設定檔從沒讀成過就照原名送。"""
        record = replaced_model(name, path=self.settings.llm_runtime_model_path)
        live = name
        if record is not None:
            if record.successor is None:
                raise ModelRetired(f"{name} 已經換下來，不是設定檔的模型了，這次沒送出",
                                   detail=f"原本是 {'、'.join(record.roles)}")
            live = record.successor
            logger.info("排隊時選的是換下來的 %s，改送 %s", name, live)
        if self._needs_swap(live):
            raise ModelRetired(f"{live} 現在是用時才換進來的模型，一般路徑不送它，這次沒送出")
        return live

    # ---------- 換模型：不常駐的模型用時才換進來 ----------

    def _needs_swap(self, model: str) -> bool:
        """這顆模型的請求要不要用換的送：設定檔 `swap_in_models` 有它，而且後端能載入、卸載、查狀態（只有 Lemonade）。
        其他後端照一般請求送（Ollama 自己會換模型、vLLM 一個行程一顆）。"""
        runtime_config = self._load_runtime_config_cached()
        if runtime_config is None:
            return False
        profile = runtime_config.backends.get(runtime_config.backend)
        if profile is None or model_key(model) not in {model_key(name) for name in profile.swap_in_models}:
            return False
        admin = self._client.admin
        return all(getattr(admin, name, None) is not None for name in ("load", "unload", "is_loaded"))

    async def _send_swapped(self, model: str, send: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        """把請求排進這顆模型的換入隊伍、等它送完。

        隊伍沒有在跑就開一輪（背景 task）：呼叫端被取消時，做到一半的換模型照樣做完、主模型照樣載回；還沒輪到的那個請求就不送。
        上次換入出事還在暫停期內就直接丟 `ModelSwapError`，不送也不載，由呼叫端改用主模型：不能改照一般路徑送這顆，
        後端會自己把它載進來、擠掉別顆。"""
        failed_at = _SWAP_FAILED_AT.get(model)
        if failed_at is not None and _swap_clock() - failed_at < _SWAP.pause_seconds:
            raise ModelSwapError(f"{model} 換入失敗後暫停中", detail="上次換不進來，暫停期內不再換")
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        _SWAP_JOBS.setdefault(model, deque()).append(_SwapJob(send, future))
        running = _SWAP_ROUNDS.get(model)
        if running is None or running.done():
            _SWAP_ROUNDS[model] = spawn(self._swap_rounds(model), name=f"換入模型 {model}")
        return await future

    async def _swap_rounds(self, model: str) -> None:
        """一輪一輪做到隊伍沒有人在等：每輪拿閘門（照到達順序排在其他工作後面）、換進來、最多送 `ModelSwapSettings.batch_limit` 個、
        換回去、放閘門。放閘門之後才開下一輪，排在這一輪後面的主模型請求先做。"""
        jobs = _SWAP_JOBS.setdefault(model, deque())
        try:
            while any(not job.future.done() for job in jobs):
                async with gpu_exclusive(SWAP_OWNER_PREFIX + model):
                    await self._swap_round(model, jobs)
        finally:
            # 這一輪自己出錯（程式錯、被取消）時，還在等的呼叫端不能永遠等下去
            self._fail_swap_jobs(jobs, ModelSwapError(f"{model} 換入中斷，這次沒送出"))

    async def _swap_round(self, model: str, jobs: deque[_SwapJob]) -> None:
        """拿著閘門的一輪：卸主模型 → 載入 `model` → 依序送隊伍裡的請求 → 卸 `model` → 載回主模型。

        兩顆都用設定檔的載入選項、不存進後端的設定（save_options=False）。卸主模型時 admin 會清掉它的載入快取，
        之後的請求在閘門裡再確認一次載入（選項相同時後端什麼都不做）。換不進來時這一輪排著的請求都丟 `ModelSwapError`（沒送出）、
        暫停換入 `ModelSwapSettings.pause_seconds`、通知群主，照樣把主模型載回。主模型換了行程，它的提示詞快取是空的：
        之後 /askai 與插話的第一次各要重讀整份提示詞。"""
        admin = self._client.admin
        runtime_config = self._load_runtime_config_cached()
        profile = runtime_config.backends.get(runtime_config.backend) if runtime_config is not None else None
        load_options = dict(profile.model_load_options) if profile is not None else {}
        main = self._resolve_runtime_model()
        started = _swap_clock()
        if replaced_model(model, path=self.settings.llm_runtime_model_path) is not None:
            # 這顆換入模型在排隊時被設定檔換掉了（主控台換了審核模型）：不換它進來，這一輪的請求交回呼叫端改用主模型
            logger.info("換入模型 %s 已經從設定檔換下來，這一輪 %d 個請求不換、交回呼叫端", model, len(jobs))
            self._fail_swap_jobs(jobs, ModelRetired(f"{model} 已經換下來，不是設定檔的審核模型了，這次沒送出"))
            return
        # 這個行程正在載入或重開模型（呼叫端被取消後還在跑的、自癒）：等它做完再動，不然會在模型載到一半時卸載入
        if not await self._wait_backend_idle():
            logger.warning("換入模型 model=%s：後端一直在載入或重開別的模型，這輪不換", model)
            self._fail_swap_jobs(jobs, ModelSwapError(f"換入 {model} 沒做成：後端正在載入或重開別的模型"))
            return
        await self._clear_swap_leftovers(profile.swap_in_models if profile is not None else [])
        # 主模型載著、或狀態查不到：卸掉，做完一定載回（還載著時再送一次載入，後端什麼都不做）
        main_out = await self.model_loaded(main) is not False
        # 讀字模型不在換入裡載：換入失敗時看它還在不在，不在了（後端清空全部模型）要告訴群主
        ocr = self.resolve_ocr_model()
        ocr_before = await self.model_loaded(ocr) if ocr else None
        load_sent = False
        sent = 0
        try:
            try:
                if main_out:
                    await self._unload_for_swap(main)
                # 先記「送過載入」再送：用戶端逾時、連線斷掉、被取消時，後端可能還在載、或已經載好，收尾都要卸
                load_sent = True
                await self._admin_load(model, load_options.get(model), _SWAP.load_timeout_seconds)
            except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                reason = (backend_message(exc) or str(exc))[:200]
                what = f"{model} 載不進來" if load_sent else f"卸不掉主模型 {main}"
                logger.error("換入模型失敗 model=%s（%s）：%s；暫停換入 %d 分鐘，這段時間呼叫端改用主模型",
                             model, what, exc, _SWAP.pause_seconds // 60)
                self._fail_swap_jobs(jobs, ModelSwapError(f"換入 {model} 沒做成：{what}", detail=reason))
                note = ""
                if ocr_before and await self.model_loaded(ocr) is False:
                    how = ("自動載入開著，守門過了會自己載回" if switches.current().ocr_autoload_mode == "on"
                           else "要你自己載回")
                    note = f"讀字模型 {ocr} 也不在了（後端可能清空了全部模型），{how}；"
                self._pause_swap(model, f"換審核用的模型時{what}（{reason}）；{note}")
            else:
                _SWAP_FAILED_AT.pop(model, None)
                sent = await self._send_swap_jobs(jobs)
        finally:
            # 做完、做壞、被取消都要收拾：先卸掉換進來的（不然載回主模型時後端照最久沒用的規則擠掉讀字模型），再載回主模型
            if load_sent:
                try:
                    await self._unload_for_swap(model)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    logger.error("換入模型用完卸不掉 model=%s：%s（照樣載回主模型）", model, exc)
                    self._pause_swap(model, f"審核用的模型 {model} 用完卸不掉（{(backend_message(exc) or str(exc))[:200]}）；")
            restored = await self._restore_after_swap(main, load_options.get(main)) if main_out else True
            if load_sent and await self.model_loaded(model):
                # 用戶端等不到回應、後端卻在後來才載好：再卸一次，不讓它一直佔著格子
                try:
                    await self._unload_for_swap(model)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    logger.error("換入模型晚到的那顆卸不掉 model=%s：%s", model, exc)
            logger.info("換入模型 model=%s：送了 %d 個，拿著閘門 %.1f 秒，主模型%s",
                        model, sent, _swap_clock() - started,
                        ("已載回" if restored else "沒載回") if main_out else "本來就沒載著、沒動")

    def _pause_swap(self, model: str, what: str) -> None:
        """換入出事：暫停換這顆 `ModelSwapSettings.pause_seconds`（每次換都要載入，載入失敗可能清空全部模型，出事就停手），私訊群主一行。"""
        _SWAP_FAILED_AT[model] = _swap_clock()
        self._swap_alert(model, f"{what}接下來 {int(_SWAP.pause_seconds // 60)} 分鐘審核改用主模型、不再換。", inform=True)

    async def _wait_backend_idle(self, *, until: Optional[float] = None) -> bool:
        """等這個行程對後端的載入、重開做完（最多等到 `until`，沒給就是一次載入的時限）；後端的 admin 說不出來就不等。
        回有沒有等到。"""
        busy = getattr(self._client.admin, "busy", None)
        if busy is None:
            return True
        deadline = _swap_clock() + _SWAP.load_timeout_seconds if until is None else until
        while busy():
            if _swap_clock() >= deadline:
                return False
            await _swap_sleep(1.0)
        return True

    async def _clear_swap_leftovers(self, names) -> None:
        """換入清單裡還載著的卸掉（拿著閘門時叫）：上一輪載入逾時後才載好的、換到一半 bot 被重啟留下的。
        不卸的話它一直佔一格，主模型載回來時後端照最久沒用的規則擠掉讀字模型。"""
        for name in names:
            if await self.model_loaded(name):
                logger.warning("換入模型還載著（上一輪沒收乾淨），先卸掉 model=%s", name)
                try:
                    await self._unload_for_swap(name)
                except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
                    logger.error("上一輪留下的換入模型卸不掉 model=%s：%s", name, exc)

    async def _clear_swap_leftovers_once(self) -> None:
        """這個行程第一次送對話請求時（拿著閘門）清一次上一個行程留下的換入模型；之後每一輪換入開頭也會清。"""
        global _SWAP_LEFTOVERS_CHECKED
        if _SWAP_LEFTOVERS_CHECKED:
            return
        _SWAP_LEFTOVERS_CHECKED = True
        runtime_config = self._load_runtime_config_cached()
        profile = runtime_config.backends.get(runtime_config.backend) if runtime_config is not None else None
        if profile is None or not profile.swap_in_models or getattr(self._client.admin, "unload", None) is None:
            return
        await self._clear_swap_leftovers(profile.swap_in_models)

    async def _send_swap_jobs(self, jobs: deque[_SwapJob]) -> int:
        """依序送隊伍裡的請求，最多 `ModelSwapSettings.batch_limit` 個（呼叫端已取消的跳過、不算）；回送了幾個。"""
        sent = 0
        while jobs and sent < _SWAP.batch_limit:
            job = jobs.popleft()
            if job.future.done():
                continue
            sent += 1
            try:
                result = await job.send()
            except Exception as exc:  # 邊界：一個請求的錯只交給它自己的呼叫端；這一輪還要送別人的、換回主模型
                if not job.future.done():
                    job.future.set_exception(exc)
            else:
                if not job.future.done():
                    job.future.set_result(result)
        return sent

    @staticmethod
    def _fail_swap_jobs(jobs: deque[_SwapJob], error: ModelSwapError) -> None:
        """隊伍裡還在等的請求都丟這個錯（沒送出），清空隊伍。"""
        while jobs:
            job = jobs.popleft()
            if not job.future.done():
                job.future.set_exception(error)

    async def _unload_for_swap(self, name: str) -> None:
        """換模型時卸掉這顆；本來就不在不算錯。"""
        await self._admin_unload(name, _SWAP.unload_timeout_seconds)

    async def _restore_after_swap(self, main: str, options: Optional[dict[str, Any]]) -> bool:
        """換模型做完（或做壞）後把主模型載回去；失敗不重試，通知群主（「重新偵測」會再載一次主模型）。"""
        try:
            await self._admin_load(main, options, _SWAP.load_timeout_seconds)
            return True
        except (LlmAPIError, LlmTimeoutError, LlmConnectionError) as exc:
            logger.error("換模型後主模型載不回來 model=%s：%s", main, exc)
            self._swap_alert(main, f"換模型（審核用）之後主模型 {main} 載不回來（{(backend_message(exc) or str(exc))[:200]}）。"
                                   "下一個請求會再試著載入；按「重新偵測」可以馬上測，測過才會轉綠。")
            return False

    def _swap_alert(self, key: str, text: str, *, inform: bool = False) -> None:
        """換模型出事交給群主：後端的 admin 有自己的通知種類才發（沒有就只記 log）。"""
        kind = getattr(self._client.admin, "alert_kind", None)
        if kind is None:
            return
        if inform:
            owner_alerts.inform(kind, SWAP_OWNER_PREFIX + key, text)
        else:
            owner_alerts.emit(kind, key, text)

    def replaced_backends(self) -> list[str]:
        """自癒放棄中的模型裡，行程已經換掉的（群主重啟了後端、手動重載）：介面層拿來自動重新偵測。
        後端的 admin 沒有這個能力（不會放棄、或沒有行程可比）回空。同步 HTTP，async 呼叫端包 to_thread。"""
        check = getattr(self._client.admin, "replaced_since_give_up", None)
        return check() if check is not None else []

    async def probe(self, *, embedding: bool, model: Optional[str] = None,
                    timeout: Optional[float] = None) -> ProbeResult:
        """真的算一次，看後端活不活：embedding 模型送一個短字串、聊天模型只要 1 個 token。拿 GPU 閘門、不重試、
        短逾時（預設 `gated_embed_timeout`），失敗不往外丟、回報原因。

        只看 `/api/v1/health` 不夠：顯示卡裝置掉了之後 health 照樣 ready，每次算都 5xx。後端壞掉的 5xx 會照一般路徑
        叫 admin 重開那顆模型（自癒紀錄由呼叫端先清）；探測不重試、重開完不會自動重送，所以這裡再探一次，還是壞就是真的壞。
        失敗原因帶後端自己講的那句話（`backend_message`）。

        時限只管等閘門（`limit`＋`_PROBE_GATE_GRACE`，等不到回 busy，不算壞）；拿到之後每個請求、重開的每一步各有自己的時限。
        不把整段包進 timeout：時間到會在重開做到一半時取消，閘門先放掉、執行緒裡的重開卻還在跑。
        """
        runtime = self._load_runtime_config_cached()
        limit = float(timeout if timeout is not None else self.settings.gated_embed_timeout)
        if model:
            target = model
        elif embedding and runtime is not None:
            target = runtime.embed_model
        else:
            target = self.resolve_request_model()

        async def attempt() -> None:
            # 兩次都在同一段閘門裡：中間放掉的話，重開期間排進來的工作會先上，再探可能等不到閘門，
            # 救回來了卻報「沒測到」
            async with wait_at_most(gpu_exclusive("probe"), limit + _PROBE_GATE_GRACE):
                live = self.gate_model(target)
                try:
                    await self._probe_once(live, embedding=embedding, runtime=runtime, limit=limit)
                except (LlmAPIError, LlmConnectionError) as exc:
                    # 後端壞掉的 5xx、卡死（拆信封認出來的，當連不上丟出）：薄迴圈叫過 admin 重開但不重送（探測沒有
                    # 重試額度），再探一次才知道有沒有救回來；有沒有真的重開（冷卻中、已放棄就不會）看 lemonade_admin 的 log。
                    # 整台連不上時再探也是馬上失敗
                    if not (backend_looks_broken(exc) or isinstance(exc, LlmConnectionError)):
                        raise
                    logger.info("探測 %s 碰到後端壞掉或卡死，再探一次：%s", live, backend_message(exc) or exc)
                    await self._probe_once(live, embedding=embedding, runtime=runtime, limit=limit)

        return await self._run_probe(target, attempt)

    async def probe_backend(self, model: str, *, timeout: Optional[float] = None) -> ProbeResult:
        """單獨驗一顆模型（重新偵測時，向量、聊天兩顆主模型以外的，例如 reranker）：拿 GPU 閘門，請後端的 admin 照那顆模型的
        類型送一個最小請求，不重開。admin 沒有這個能力回失敗（說明測不了）。"""
        check = getattr(self._client.admin, "check", None)
        limit = float(timeout if timeout is not None else self.settings.gated_embed_timeout)

        async def attempt() -> None:
            if check is None:
                raise LLMAPIError("這個後端沒辦法單獨測一顆模型", kind="unsupported")
            async with wait_at_most(gpu_exclusive("probe"), limit + _PROBE_GATE_GRACE):
                await asyncio.to_thread(check, self.gate_model(model))

        return await self._run_probe(model, attempt)

    async def probe_as_is(self, model: str, *, messages: list[dict[str, object]],
                          timeout: Optional[float] = None) -> ProbeResult:
        """對一顆不走一般確認載入的模型（讀字模型）真的送一次對話請求：拿 GPU 閘門（等有上限）、不重試、
        不自癒、不先推載入選項、最多寫幾個字。`probe` 不行：它先確認載入，壞了還照一般路徑叫後端重開那顆模型——重開就是
        卸載再載入，載入失敗會把其他模型一起卸掉。"""
        runtime = self._load_runtime_config_cached()
        limit = float(timeout if timeout is not None else self.settings.gated_embed_timeout)

        async def attempt() -> None:
            async with wait_at_most(gpu_exclusive("probe"), limit + _PROBE_GATE_GRACE):
                # 不經 _probe_once：那邊先推載入選項、壞了照一般路徑自癒
                await self._probe_chat(self.gate_model(model), messages=messages, max_tokens=8, self_heal=False,
                                       runtime=runtime, limit=limit)

        return await self._run_probe(model, attempt)

    async def probe_reply(self, model: str, *, messages: list[dict[str, object]], max_tokens: int,
                          reasoning_effort: Optional[str] = None, timeout: Optional[float] = None) -> ProbeResult:
        """照一般請求的思考設定（頂層 `think`、這次給的強度，照那顆收的換）送一題，看這顆模型收不收這組設定、寫不寫得出字。
        `probe` 關著思考送，測不到「這顆不收這個強度」這種壞法。

        拿 GPU 閘門（等有上限，等不到回 `busy`）、先確認載入、不重試、不自癒：重開模型是「模型後端」那一項的事，這裡壞了
        照實回報。沒寫出字算失敗（`kind` 是 `empty_content`；撞到長度上限是 `length`、逾時是 `timeout`，算不算壞由呼叫端決定）。
        用時才換進來的模型不測（換一次要先卸主模型），回 `busy`。"""
        if self._needs_swap(model):
            return ProbeResult(False, model, 0.0, f"{model} 是用時才換進來的模型，探測不換它進來（換一次要先卸主模型）",
                               busy=True)
        runtime = self._load_runtime_config_cached()
        limit = float(timeout if timeout is not None else self.settings.gated_embed_timeout)

        async def attempt() -> None:
            async with wait_at_most(gpu_exclusive("probe"), limit + _PROBE_GATE_GRACE):
                live = self.gate_model(model)
                await self._ensure_model_loaded(live)
                completion = await self._probe_chat(live, messages=messages, max_tokens=max_tokens, self_heal=False,
                                                    runtime=runtime, limit=limit, think=None,
                                                    reasoning_effort=reasoning_effort)
            choice = completion["choices"][0]
            if not (choice.get("message") or {}).get("content"):
                if choice.get("finish_reason") == "length":
                    raise LLMAPIError("回答超過長度上限，沒有產出內容", kind="length")
                raise LLMAPIError("回應沒有內容", kind="empty_content")

        return await self._run_probe(model, attempt)

    @staticmethod
    async def _run_probe(target: str, attempt) -> ProbeResult:
        started = time.monotonic()
        try:
            await attempt()
        except GpuBusy as exc:
            return ProbeResult(False, target, time.monotonic() - started, f"顯示卡被別的工作佔著，這次沒測到（{exc}）",
                               busy=True)
        except Exception as exc:  # 邊界：探測就是要把任何失敗變成回報，不往外丟
            said = backend_message(exc)
            reason = f"{type(exc).__name__}: {exc}" + (f"：{said}" if said else "")
            return ProbeResult(False, target, time.monotonic() - started, reason[:300], kind=_failure_kind(exc))
        return ProbeResult(True, target, time.monotonic() - started, "")

    async def _probe_once(self, target: str, *, embedding: bool, runtime: Optional[LLMRuntimeConfig], limit: float) -> None:
        """真的算一次（呼叫端拿著 GPU 閘門）。"""
        if embedding:
            if runtime is None:
                raise LLMAPIError("沒有 runtime 設定，不知道 embedding 模型", kind="config")
            embed = make_safe_llm_embedding(settings=self.settings, runtime_config=runtime, holding_gpu_gate=True)
            try:
                vector = await asyncio.to_thread(embed.get_text_embedding, "ping")
            finally:
                embed.close()    # 用完就丟，不留連線池
            if not vector:
                raise LLMAPIError("embedding 回空向量", kind="empty")
            return
        await self._ensure_model_loaded(target)
        await self._probe_chat(target, messages=[{"role": "user", "content": "ping"}], max_tokens=1, self_heal=True,
                               runtime=runtime, limit=limit)

    async def _probe_chat(self, target: str, *, messages: list[dict[str, object]], max_tokens: int, self_heal: bool,
                          runtime: Optional[LLMRuntimeConfig], limit: float, think: Optional[bool] = False,
                          reasoning_effort: Optional[str] = None,
                          tools: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
        """送一次最小的對話請求（呼叫端拿著 GPU 閘門），回整份回應；沒有 choices 就丟。不推載入選項：要不要先確認載入由呼叫端決定
        （讀字模型不能推）。`self_heal=False`：後端壞了也不重開那顆模型。預設關著思考；`think=None` 照一般請求的頂層設定。
        不重試、短逾時：探測要的是「現在答不答得出來」，不是等它慢慢好。admin 自己建一個，關的時候才不會關到正式 client 的"""
        backend = runtime.backend if runtime is not None else None
        client = LlmHttpClient(base_url=self.base_url, timeout=limit, max_retries=0,
                               admin=admin_for(backend, self.base_url, heal_load_timeout=limit))
        try:
            extra_body = self._build_chat_extra_body(model=target, think=think, repeat_penalty=None, num_ctx=None,
                                                     keep_alive=None, reasoning_effort=reasoning_effort)
            extra_body["max_tokens"] = max_tokens
            if tools:
                extra_body["tools"] = tools
            completion = await client.chat_completion(
                model=target, messages=_convert_messages_for_openai(messages), temperature=0.0, timeout=limit,
                extra_body=extra_body, self_heal=self_heal,
            )
        finally:
            client.close()
            await client.aclose()
            closer = getattr(client.admin, "close", None)
            if closer is not None:
                closer()
        if not completion.get("choices"):
            raise LLMAPIError("回應沒有 choices", kind="no_choices")
        return completion

    def _build_chat_extra_body(
        self,
        *,
        model: str,
        think: Optional[bool],
        repeat_penalty: Optional[float],
        num_ctx: Optional[int],
        keep_alive: Optional[str],
        reasoning_effort: Optional[str] = None,
    ) -> dict[str, Any]:
        """組這次對話請求的 extra_body：設定檔裡這家後端的 `extra_body`（那家獨有的欄位）打底，思考開關、強度與每次請求的
        閒置卸載、上下文長度、重複懲罰交給 `backend_admin.chat_style_for` 翻成那家的寫法；那家收不到的記一行 debug。

        思考開關沒指定照頂層 `think`；強度沒指定照頂層 `reasoning_effort`（也沒設就不送，用模型模板的預設），
        再照 `model` 這顆收的換（`_effort_for`）。設定檔是共用的快取物件，先複製再改。
        """
        runtime_config = self._load_runtime_config_cached()
        backend = runtime_config.backend if runtime_config is not None else None
        profile = runtime_config.backends.get(backend) if runtime_config is not None and backend else None
        extra_body: dict[str, Any] = copy.deepcopy(profile.extra_body) if profile is not None else {}
        style = chat_style_for(backend)

        stale = tuple(style.dropped(extra_body))
        if stale and (str(backend), stale) not in _stale_think_keys_warned:
            _stale_think_keys_warned.add((str(backend), stale))
            logger.warning("llm_runtime_config.json 的 backends.%s.extra_body 寫了 %s，不會送出：思考開關與強度改在頂層的 "
                           "think／reasoning_effort 設，其他是這家後端收不到的欄位", backend, "、".join(stale))

        if reasoning_effort is None and runtime_config is not None:
            reasoning_effort = runtime_config.reasoning_effort
        thinking = self.resolve_request_think(think)
        reasoning_effort = self._effort_for(model, reasoning_effort, thinking=thinking, runtime_config=runtime_config)
        ignored = style.apply(extra_body, think=thinking, reasoning_effort=reasoning_effort,
                              keep_alive=keep_alive, repeat_penalty=repeat_penalty, num_ctx=num_ctx)
        if ignored:
            logger.debug("chat_raw: backend=%s 收不到這些參數，不送：%s", backend, ignored)
        return extra_body

    @staticmethod
    def _effort_for(model: str, wanted: Optional[str], *, thinking: bool,
                    runtime_config: Optional[LLMRuntimeConfig]) -> Optional[str]:
        """這次請求實際帶的思考強度：照這顆模型收的換（`fit_reasoning_effort`）；不思考、沒要求、模型沒登記都不帶。

        不帶的理由：模板收到不認得的強度、或關著思考卻帶了強度，整個請求回 5xx，一個字都不回。換了級數或該帶沒帶記一行
        警告（同一種情況一個行程一次）；不思考時不帶是正常的，不記。"""
        if not wanted or not thinking:
            return None
        accepted = runtime_config.reasoning_efforts.get(model) if runtime_config is not None else None
        fitted = fit_reasoning_effort(wanted, accepted)
        seen = (model, wanted, None if accepted is None else tuple(accepted))
        if fitted != wanted and seen not in _effort_changes_warned:
            _effort_changes_warned.add(seen)
            if accepted is None:
                logger.warning("思考強度 %s 沒帶：模型 %s 不在 llm_runtime_config.json 的 reasoning_efforts 裡"
                               "（那顆的模板收哪些就填哪些）；這顆的請求先用模板的預設", wanted, model)
            elif fitted is None:
                logger.warning("思考強度 %s 沒帶：模型 %s 只收 %s，往下沒有它收的；用模板的預設", wanted, model, list(accepted))
            else:
                logger.warning("思考強度 %s 換成 %s：模型 %s 只收 %s", wanted, fitted, model, list(accepted))
        return fitted

    async def chat_raw(
        self,
        *,
        model: str,
        messages: list[dict[str, object]],
        think: Optional[bool] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        repeat_penalty: Optional[float] = None,
        num_ctx: Optional[int] = None,
        timeout: Optional[int] = None,
        keep_alive: Optional[str] = None,
        trace_id: Optional[str] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        allow_empty: bool = False,
        self_heal: bool = True,
    ) -> str:
        """底層 /v1/chat/completions：caller 自組 messages，回傳 assistant content。

        `max_tokens`：這次回答最多產出幾個 token（含思考），沒給就不限。/askai 給一個上限，
        一題寫不停時不會拿著顯示卡寫到逾時。
        `allow_empty`：什麼都沒寫算正常結果，回空字串、不記異常（讀圖時一塊圖上沒有字就是這樣）。
        `self_heal=False`：後端壞了也不重開這顆模型（群主自己在後端載入的讀字模型；重試照舊）。

        與 `generate_reply` 的分工：
        - `chat_raw` 只負責 HTTP、payload 組裝與錯誤分類（raise 例外）
        - `generate_reply` 負責 /askai 的 prompt bundle、context 注入與錯誤字串化

        使用時機：
        - /askai 流程透過 `generate_reply`（包好 bundle 後內部呼叫 `chat_raw`）
        - 已有自組 messages 的 caller（如 personality_extractor）直接呼叫此方法

        參數 `timeout`：None → 沿用 `self.timeout`（settings.llm_timeout，預設 300s）。
        長任務（如人格萃取）傳較大值覆蓋。

        思考開關與強度、閒置卸載這些參數由 `_build_chat_extra_body` 翻成那家後端的寫法；那家獨有的欄位寫在
        `runtime_config.backends[backend].extra_body`，切後端時不需動 code。

        暫時性錯誤（連線層 / 5xx / rate limit）由 LlmHttpClient 內部指數退避重試。
        HTTP 4xx 與回應 content 為空不重試。

        Raises:
            LLMAPIError: HTTP 非 2xx 或回應 content 為空（已重試用盡）
            LlmTimeoutError / LlmConnectionError: 連線失敗（已重試用盡）
        """
        effective_temperature = (
            temperature if temperature is not None
            else self.settings.default_temperature
        )
        effective_top_p = top_p if top_p is not None else self.settings.default_top_p
        effective_timeout = timeout if timeout is not None else self.timeout

        def extra_body_for(live: str) -> dict[str, Any]:
            # 照實際送的那顆換思考強度：拿到閘門才知道（排隊時選的模型可能被換下來、改送新的主模型）
            body = self._build_chat_extra_body(
                model=live,
                think=think,
                repeat_penalty=repeat_penalty,
                num_ctx=num_ctx,
                keep_alive=keep_alive,
                reasoning_effort=reasoning_effort,
            )
            if max_tokens is not None:
                body["max_tokens"] = max_tokens
            return body

        trace_label = trace_id or "-"
        choice, completion = await self._chat_completion_checked(
            model=model,
            messages=messages,
            temperature=effective_temperature,
            top_p=effective_top_p,
            timeout=effective_timeout,
            extra_body_for=extra_body_for,
            trace_label=trace_label,
            self_heal=self_heal,
        )

        message = choice.get("message") or {}
        content = message.get("content")
        truncated = choice.get("finish_reason") == "length"
        if content:
            if truncated and max_tokens is not None:
                # 呼叫端自己給了上限（/askai），撞到就讓看的人知道結尾不是寫完的；沒給上限的呼叫端拿到的內容不動
                return content.rstrip() + "\n" + TRUNCATED_NOTE
            return content
        if truncated:
            raise LLMAPIError("回答超過長度上限，沒有產出內容", kind="length",
                              detail=str({"trace": trace_label, "usage": completion.get("usage")}))
        if allow_empty:
            return ""

        # 空 content：完整 raw response 寫進 anomaly log（不污染主 log）
        anomaly_logger.error(
            "empty_content trace=%s model=%s finish_reason=%s usage=%s raw=%s",
            trace_label,
            model,
            choice.get("finish_reason"),
            completion.get("usage"),
            completion,
        )
        await self._snapshot_backend_state(trace_label, model, "empty_content")
        raise LLMAPIError(
            "回應格式異常: 空 content",
            kind="empty_content",
            detail=str({
                "trace": trace_label,
                "finish_reason": choice.get("finish_reason"),
                "usage": completion.get("usage"),
                "see": "logs/llm_anomaly.log",
            }),
        )

    async def _chat_completion_checked(
        self,
        *,
        model: str,
        messages: list[dict[str, object]],
        temperature: float,
        top_p: float,
        timeout: int,
        extra_body_for: Callable[[str], dict[str, Any]],
        trace_label: str,
        self_heal: bool = True,
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """送出 chat completion 並做共用的失敗判讀，回傳 `(choice, completion)`。

        `extra_body_for(實際送的模型)` 建這次請求的 extra_body：拿到閘門之後才知道送哪顆（`gate_model`），思考強度照那顆換。

        `chat_raw`（取 content 字串）與 `chat_with_tools`（取完整 message）共用這段：
        模型載入、vision 訊息轉換、串流互斥閘、連線層例外的 anomaly log 與後端狀態
        快照、以及 `no_choices` 判讀。**空 content 的判讀不在這裡**——那對 chat_raw
        是錯誤，對 tool-calling 卻是正常結果，交由各自的呼叫端決定。
        """
        if is_claude_model(model):
            # Claude 一律經 Hermes 打（金鑰、記帳都在轉送端點）：這裡送就會把 Claude 的模型名稱送到本地後端
            raise ClaudeUnavailable("Claude 只經 Hermes 送，bot 不直接打", kind="claude_unavailable",
                                    detail="not_via_hermes")
        # 把 Ollama 風格 images=[base64...] 轉成 OpenAI vision content array
        openai_messages = _convert_messages_for_openai(messages)

        async def send(target: str, extra_body: dict[str, Any], heal: bool) -> dict[str, Any]:
            return await self._client.chat_completion(
                model=target,
                messages=openai_messages,
                temperature=temperature,
                top_p=top_p,
                timeout=float(timeout),
                extra_body=extra_body,
                self_heal=heal,
            )

        live = model
        extra_body: dict[str, Any] = {}
        try:
            if self._needs_swap(model):
                # 換進來的模型出錯時不在這一輪裡重開它：多一次載入，壞了就交給呼叫端改用主模型
                extra_body = extra_body_for(model)
                completion = await self._send_swapped(model, lambda: send(model, extra_body, False))
            else:
                # 對稱 gate：stream 期間擋背景 embedding flush，避免 lemonade
                # 把進行中的連線 reset（gpu_gate.py 有詳細說明）。
                # 確認載入（推 ctx_size 這類選項）也在閘門裡：閘門外推載入，會在別人換模型、或別的模型正在算的時候把模型
                # 載進來，擠掉格子，顯示卡放不下時後端還會清空全部模型
                async with stream_exclusive():
                    live = self.gate_model(model)
                    extra_body = extra_body_for(live)
                    await self._clear_swap_leftovers_once()
                    await self._ensure_model_loaded(live)
                    completion = await send(live, extra_body, self_heal)
        except (LlmTimeoutError, LlmConnectionError) as exc:
            # 連線層失敗：補一行 anomaly 並抓 Lemonade 狀態快照後 re-raise
            kind = "timeout" if isinstance(exc, LlmTimeoutError) else "connection"
            anomaly_logger.error(
                "%s trace=%s model=%s err=%s", kind, trace_label, model, exc,
            )
            await self._snapshot_backend_state(trace_label, model, kind)
            raise

        choices = completion.get("choices") or []
        if not choices:
            # 後端 200 OK 但結構不完整（例如模型 safety filter 直接拒絕生成）
            anomaly_logger.error(
                "no_choices trace=%s model=%s usage=%s raw=%s",
                trace_label,
                model,
                completion.get("usage"),
                completion,
            )
            await self._snapshot_backend_state(trace_label, model, "no_choices")
            raise LLMAPIError(
                "回應格式異常: 無 choices",
                kind="no_choices",
                detail=str({
                    "trace": trace_label,
                    "usage": completion.get("usage"),
                    "see": "logs/llm_anomaly.log",
                }),
            )

        log_llm_usage(trace_label, live, completion)
        sink = _REASONING_SINK.get()
        if sink is not None:
            thought = (choices[0].get("message") or {}).get("reasoning_content") or ""
            if thought:
                sink.append(thought)
        if choices[0].get("finish_reason") == "length":
            logger.warning("LLM 回答撞到長度上限被截斷 trace=%s model=%s max_tokens=%s usage=%s",
                           trace_label, model, extra_body.get("max_tokens"), completion.get("usage"))
            reasoning = (choices[0].get("message") or {}).get("reasoning_content") or ""
            if reasoning:
                # 撞到上限多半是思考停不下來；思考內容其他地方都不記，留最後一段才看得出卡在哪
                anomaly_logger.warning("length trace=%s model=%s reasoning_chars=%d reasoning_tail=%s",
                                       trace_label, model, len(reasoning), reasoning[-REASONING_TAIL_CHARS:])
        return choices[0], completion

    async def chat_with_tools(
        self,
        *,
        model: str,
        messages: list[dict[str, object]],
        tools: Optional[list[dict[str, Any]]] = None,
        response_format: Optional[dict[str, Any]] = None,
        think: Optional[bool] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        num_ctx: Optional[int] = None,
        timeout: Optional[int] = None,
        keep_alive: Optional[str] = None,
        trace_id: Optional[str] = None,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
    ) -> ChatMessageResult:
        """tool-calling 版的底層呼叫：回傳完整 assistant message 而非 content 字串。

        與 `chat_raw` 的分工：
        - `chat_raw`：一問一答、只要文字。空 content 視為錯誤。
        - `chat_with_tools`：agent loop 用。要看得到 `tool_calls` 與 `finish_reason`，
          且**空 content 是正常的**（模型把輸出放進 tool_calls 時 content 就是空字串）。

        `tools` / `response_format` 依 OpenAI dialect 直接併進 request body top-level。
        本後端（Lemonade + llama.cpp）已實測支援 `tool_calls` 往返與
        `response_format.json_schema` strict 模式。

        `think` 走與 `chat_raw` 相同的轉接（`_build_chat_extra_body`），讓 agent 能在收集步驟關閉思考、
        產出最終結果時再打開。

        兩者共用模型載入、串流互斥閘與重試——**agent 因此自動遵守「一次只做一件事」**，
        不會與 /askai、插話 搶 GPU。

        Raises: 與 `chat_raw` 相同（LLMAPIError / LlmTimeoutError / LlmConnectionError），
        另外在 content 與 tool_calls 同時為空時拋 `empty_content`。
        """
        effective_temperature = (
            temperature if temperature is not None
            else self.settings.default_temperature
        )
        effective_top_p = top_p if top_p is not None else self.settings.default_top_p
        effective_timeout = timeout if timeout is not None else self.timeout

        def extra_body_for(live: str) -> dict[str, Any]:
            body = self._build_chat_extra_body(
                model=live,
                think=think,
                repeat_penalty=None,
                num_ctx=num_ctx,
                keep_alive=keep_alive,
                reasoning_effort=reasoning_effort,
            )
            if tools:
                body["tools"] = tools
            if response_format:
                body["response_format"] = response_format
            if max_tokens is not None:
                body["max_tokens"] = max_tokens
            return body

        trace_label = trace_id or "-"
        choice, completion = await self._chat_completion_checked(
            model=model,
            messages=messages,
            temperature=effective_temperature,
            top_p=effective_top_p,
            timeout=effective_timeout,
            extra_body_for=extra_body_for,
            trace_label=trace_label,
        )

        message = choice.get("message") or {}
        tool_calls = message.get("tool_calls") or []
        content = message.get("content") or ""

        if not content and not tool_calls:
            if choice.get("finish_reason") == "length":
                # 思考把長度上限用完、還沒寫到回答或工具呼叫：和 chat_raw 一樣回 length，呼叫端才分得出
                # 「想太久」和「後端給了空回應」——前者用同樣的設定重跑只會一樣用完
                raise LLMAPIError("回答超過長度上限，沒有產出內容", kind="length",
                                  detail=str({"trace": trace_label, "usage": completion.get("usage")}))
            # 兩者皆空才算異常（單獨空 content 在 tool-calling 是正常的）
            anomaly_logger.error(
                "empty_content trace=%s model=%s finish_reason=%s usage=%s raw=%s",
                trace_label,
                model,
                choice.get("finish_reason"),
                completion.get("usage"),
                completion,
            )
            await self._snapshot_backend_state(trace_label, model, "empty_content")
            raise LLMAPIError(
                "回應格式異常: 空 content 且無 tool_calls",
                kind="empty_content",
                detail=str({
                    "trace": trace_label,
                    "finish_reason": choice.get("finish_reason"),
                    "usage": completion.get("usage"),
                    "see": "logs/llm_anomaly.log",
                }),
            )

        return ChatMessageResult(
            content=content,
            tool_calls=list(tool_calls),
            finish_reason=str(choice.get("finish_reason") or ""),
            usage=completion.get("usage") or {},
        )

    async def _snapshot_backend_state(
        self,
        trace_label: str,
        model: str,
        error_kind: str,
    ) -> None:
        """失敗時抓 LLM backend 狀態快照寫進 anomaly log，協助事後定位。

        依 ``runtime.backend`` 從 ``backend_admin.snapshot_probes`` 查當前 backend 該打哪些
        read-only admin / 觀測端點，並行 GET 後寫一行 log。
        未在 registry 的 backend 直接跳過（不打沒意義的 endpoint）。
        每個 endpoint timeout 預設 2s（``admin_get`` 預設值）；gather 並行所以總時間 ≈ 最慢者。
        內部全部 try/except 吞錯：故障路徑的次要診斷絕不能蓋掉原本的 raise。
        """
        try:
            runtime = self._load_runtime_config_cached()
            backend = runtime.backend if runtime else None
            probes = snapshot_probes(backend)
            if not probes:
                return
            results = await asyncio.gather(
                *(self._client.admin_get(path) for _, path in probes)
            )
            snapshot = {label: data for (label, _), data in zip(probes, results)}
            anomaly_logger.error(
                "snapshot trace=%s kind=%s backend=%s model_requested=%s probes=%s",
                trace_label, error_kind, backend, model, snapshot,
            )
        except Exception as exc:
            anomaly_logger.warning(
                "snapshot failed trace=%s kind=%s err=%s",
                trace_label, error_kind, exc,
            )

    async def _answer_with_tools(
        self,
        messages: list[dict[str, object]],
        runner: ToolRunner,
        *,
        progress: list[dict[str, object]],
        transcript: list[str],
        model: str,
        think: Optional[bool],
        temperature: Optional[float],
        top_p: Optional[float],
        num_ctx: Optional[int],
        timeout: Optional[int],
        keep_alive: Optional[str],
        trace_id: Optional[str],
        max_tool_rounds: int,
        max_tokens: Optional[int] = None,
        reasoning_effort: Optional[str] = None,
        nudge: Optional[str] = None,
        plain_fallback: bool = True,
        separate_tools: frozenset[str] = frozenset(),
        separate_rounds: int = 0,
        after_limit_tools: frozenset[str] = frozenset(),
        after_limit_rounds: int = 0,
    ) -> str:
        """讓模型自己決定要不要先用工具查，再回答。回傳回答；送出的 messages 與工具呼叫紀錄**邊做邊寫進**
        `progress`／`transcript`（呼叫端給的空 list）——中途失敗時，錯誤紀錄才看得到已經查了什麼。

        `separate_tools`／`separate_rounds`：只叫這幾個工具的那一輪另外算，最多 `separate_rounds` 輪、不佔
        `max_tool_rounds`（/askai 的讀圖：模型常把一般的輪數用在多搜一次、多讀一篇，讀圖那一步就沒輪到）。
        `after_limit_tools`／`after_limit_rounds`：一般輪數用完之後，只叫這幾個工具的輪還可以再 `after_limit_rounds` 輪
        （/askai 的讀全文：兩輪都用在搜尋、第二次才搜到那篇時，還讀得到它的全文；還想再搜就照樣提醒不能再查）。
        和另算的輪不同：沒用完一般輪數之前，叫這幾個工具照常佔一般輪數。

        `nudge`：查滿輪數還想查時提醒模型的話，沒給就用 /askai 那句。`plain_fallback=False`：不走「改用不帶工具的
        呼叫」這條退路——第一次呼叫失敗照實往外丟、提醒後還要工具就回空字串（插話把空字串當沒話講；它每次
        插話只該查一次，退路會讓本該閉嘴的那次多跑一整輪、整段重讀）。

        - **每一輪的設定都一樣**：照 /askai 原本的思考設定、帶同一份工具清單。模型直接回答，或先叫工具
          （最多 `max_tool_rounds` 輪）；不查的問題就是一次呼叫，和沒有工具時一樣
        - 為什麼不先用一輪「不開思考、限長度」的短呼叫決定查不查（2026-10-11 拿掉）：思考開關是模板參數，
          模板可能把它寫進 prompt 的最前面，一切換整份提示詞快取就接不上（線上每題多重讀 15～48 秒）；
          而開著思考的模型決定要查之前只寫幾十到兩百多個 token，省不到什麼。工具清單同理：宣告排在 prompt
          前段，帶不帶會讓後面整段快取失效，所以每一輪都帶
        - 工具在兩次模型呼叫之間執行，**不拿著 GPU 鎖**：搜尋端算向量、重排也要排同一把鎖
        - 查滿輪數還想查（就算順手寫了一句「讓我再查一下」也一樣）：提醒一次「不能再查了」；還是只給工具呼叫，
          就改用不帶工具的一般呼叫，保證有文字
        - 第一次呼叫就被後端拒絕（例如不支援工具）或什麼都沒產出：改用不帶工具的一般呼叫——原本的 /askai
          在這種情況下答得出來，不能因為多了查情報反而答不出來。模型回過話之後才失敗，就照實往外丟
        - 例外：思考把長度上限用完（`length`）照實往外丟，不改用不帶工具的呼叫——思考設定和上限都一樣，
          重跑只會再用完一次（實測兩次各寫滿 4,096 token、白佔顯示卡 4 分鐘）；怎麼補救交給 `generate_reply`
        """
        progress[:] = list(messages)
        messages = progress
        rounds = 0              # 一共查了幾輪（紀錄的輪次編號）
        general_rounds = 0      # 佔 max_tool_rounds 的那幾輪
        separate_left = separate_rounds
        after_limit_left = after_limit_rounds
        answered_once = False
        nudged = False
        common = dict(model=model, temperature=temperature, top_p=top_p, num_ctx=num_ctx, timeout=timeout,
                      keep_alive=keep_alive, trace_id=trace_id, max_tokens=max_tokens,
                      reasoning_effort=reasoning_effort)
        while True:
            try:
                result = await self.chat_with_tools(messages=messages, tools=runner.tools, think=think, **common)
            except LLMAPIError as exc:
                # 換模型沒做成（model_swap）是請求根本沒送出、跟工具無關，不再對同一顆換入模型送一次；
                # Claude 的模型在這裡送不出去（`ClaudeUnavailable`），不帶工具也一樣
                if (answered_once or exc.kind in ("length", "model_swap") or not plain_fallback
                        or isinstance(exc, ClaudeUnavailable)):
                    raise
                logger.warning("工具輪 trace=%s 帶工具的第一次呼叫失敗（%s），這次不查、照原本的方式回答",
                               trace_id or "-", exc)
                return await self.chat_raw(messages=messages, think=think, **common)
            answered_once = True
            names = [call_name_and_arguments(call)[0] for call in result.tool_calls]
            own_round = bool(names) and separate_left > 0 and all(name in separate_tools for name in names)
            after_limit = (bool(names) and not own_round and general_rounds >= max_tool_rounds and after_limit_left > 0
                           and all(name in after_limit_tools for name in names))
            if result.tool_calls and (own_round or after_limit or general_rounds < max_tool_rounds):
                if own_round:
                    separate_left -= 1
                elif after_limit:
                    after_limit_left -= 1
                else:
                    general_rounds += 1
                rounds += 1
                messages.append(assistant_message(result.content, result.tool_calls))
                for call in result.tool_calls:
                    name, arguments = call_name_and_arguments(call)
                    payload = await runner.execute(name, arguments)
                    messages.append(tool_message(call, payload))
                    transcript.append(f"[第 {rounds} 輪] {name} {str(arguments)[:200]} → {payload[:300]}")
                logger.info("工具輪 trace=%s 第 %d 輪：%s", trace_id or "-", rounds,
                            "、".join(call_name_and_arguments(c)[0] for c in result.tool_calls))
                continue
            if result.content.strip() and not result.tool_calls:
                if result.finish_reason == "length" and max_tokens is not None:
                    # 和不帶工具的 chat_raw 一樣：撞到呼叫端給的上限，要讓看的人（與呼叫端）知道結尾不是寫完的
                    return result.content.rstrip() + "\n" + TRUNCATED_NOTE
                return result.content
            if not nudged:
                nudged = True
                messages.append({"role": "user", "content": nudge or TOOL_ROUNDS_NUDGE})
                continue
            if not plain_fallback:
                logger.info("工具輪 trace=%s 查滿 %d 輪仍只給工具呼叫，呼叫端不要不帶工具的回答：當作沒話講",
                            trace_id or "-", rounds)
                return ""
            logger.warning("工具輪 trace=%s 查滿 %d 輪仍只給工具呼叫，改用不帶工具的呼叫取得回答", trace_id or "-", rounds)
            return await self.chat_raw(messages=messages, think=think, **common)

    def prompt_bundle(self, prompt: str, system: Optional[str] = None, *, tool_instructions: str = "",
                      has_tools: bool = False, **context: Any):
        """組這一題要送的 prompt bundle（`generate_reply` 與交給 Hermes 的對話共用）：有工具時把工具的使用規則
        （`tool_instructions`）接在系統提示詞後面，其餘（`context`：聊天紀錄、人物卡、圖…）原樣交給 `build_prompt_bundle`。"""
        if tool_instructions:
            system = f"{system}\n\n{tool_instructions}" if system else tool_instructions
        return build_prompt_bundle(
            safety_rules=self.context_safety_rules,
            latest_open_tag=self.settings.latest_open_tag,
            latest_close_tag=self.settings.latest_close_tag,
            has_tools=has_tools,
            system=system,
            user_query_text=prompt,
            **context,
        )

    async def generate_reply(
        self,
        prompt: str,
        system: Optional[str] = None,
        chat_context: Optional[List[str]] = None,
        bot_history: Optional[List[str]] = None,
        persona_context: Optional[List[str]] = None,
        recalled_context: Optional[List[str]] = None,
        style_refs: Optional[List[str]] = None,
        style_refs_note: Optional[str] = None,
        situation_signals: Optional[List[str]] = None,
        target_profiles: Optional[List[str]] = None,
        web_context: Optional[List[str]] = None,
        deleted_messages: Optional[List[str]] = None,
        knowledge_context: Optional[List[str]] = None,
        images: Optional[List[str]] = None,
        image_note: Optional[str] = None,
        model: Optional[str] = None,
        think: Optional[bool] = None,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        repeat_penalty: Optional[float] = None,
        num_ctx: Optional[int] = None,
        timeout: Optional[int] = None,
        asker_profile: Optional[str] = None,
        asker_display_name: Optional[str] = None,
        bot_display_name: Optional[str] = None,
        replied_to_from: Optional[str] = None,
        replied_to_text: Optional[str] = None,
        reply_to_note: Optional[str] = None,
        keep_alive: Optional[str] = None,
        trace_id: Optional[str] = None,
        tool_runner: Optional[ToolRunner] = None,
        max_tool_rounds: int = 2,
        separate_tools: frozenset[str] = frozenset(),
        separate_rounds: int = 0,
        after_limit_tools: frozenset[str] = frozenset(),
        after_limit_rounds: int = 0,
        max_tokens: Optional[int] = None,
        tool_nudge: Optional[str] = None,
        tools_plain_fallback: bool = True,
        today: Optional[str] = None,
        reasoning_effort: Optional[str] = None,
    ) -> "GenerateReplyResult":
        """組 prompt bundle → 呼叫模型 → 回 GenerateReplyResult；/askai、插話、日記、印象審核都走這裡。

        將後端各類例外翻譯成使用者友善的 ⚠️ 訊息，caller 收到字串即可。
        前兩個欄位仍可 tuple unpacking（`reply, log = await generate_reply(...)`）以保持與舊 caller 相容。

        `keep_alive` 轉交給 `chat_raw`；不同 caller（/askai / moderation）可獨立設值。
        `trace_id` 串接 caller 與 anomaly log，失敗時可由 ERROR log 一鍵追到 raw response。

        `tool_runner` 給了（而且有工具）就讓模型自己決定要不要先查（/askai 的情報與網路搜尋、插話的查詢），
        見 `_answer_with_tools`；沒給就跟原本一樣一問一答。錯誤訊息、圖片退成 PNG 重試兩種路徑共用。
        有工具時才把這組工具的使用規則（`tool_runner.instructions`）接在系統提示詞後面：沒工具時提示詞跟原本完全一樣。
        `tool_nudge`、`tools_plain_fallback`：查滿輪數時提醒模型的話、要不要「改用不帶工具的呼叫」這條退路
        （/askai 用預設；插話換成自己的提醒、關掉退路）。
        `separate_tools`／`separate_rounds`：只叫這幾個工具的輪另外算、不佔 `max_tool_rounds`（/askai 的讀圖工具）。
        `after_limit_tools`／`after_limit_rounds`：一般輪數用完後，只叫這幾個工具還能再幾輪（/askai 的讀全文）。
        `today`：放在 user 段最前面的日期（插話傳；它的聊天行只有時:分，模型判斷不了查到的東西新不新）。
        `deleted_messages`：這個頻道最近群友自己刪掉的訊息與前後文（被點名的插話、/askai 傳），放 user 段的
        <deleted_messages>。
        `knowledge_context`：夜間資料庫的可信條目（訊息本文碰到的詞、/askai 的時間軸），放 user 段的 <knowledge>。
        `image_note`：有附圖時 <image_instruction> 裡寫的話（插話、/askai、乾爹串都傳圖片清單：每張圖是誰、在哪一則貼的）；
        沒給才用共用的那句。
        `reply_to_note`：<reply_to> 下面那句說明（插話自發時傳中性的說法，見 `build_prompt_bundle`）。

        呼叫端給了 `max_tokens`、而模型開著思考卻想到上限還沒寫出答案（或答案才開了頭就被切，結尾有
        `TRUNCATED_NOTE`）：關掉思考、不帶工具，用已經查到的資料（工具輪的 messages）再答一次——同樣的設定
        重跑只會再想完一次。仍沒有答案才回「想太久」；重答仍被切就照截斷的回答。沒給上限的呼叫端不會走到這裡。
        """
        use_tools = tool_runner is not None and bool(tool_runner.tools)
        bundle = self.prompt_bundle(
            prompt,
            system,
            tool_instructions=getattr(tool_runner, "instructions", "") if use_tools else "",
            has_tools=use_tools,
            chat_context=chat_context,
            bot_history=bot_history,
            persona_context=persona_context,
            recalled_context=recalled_context,
            style_refs=style_refs,
            style_refs_note=style_refs_note,
            situation_signals=situation_signals,
            target_profiles=target_profiles,
            web_context=web_context,
            deleted_messages=deleted_messages,
            knowledge_context=knowledge_context,
            images=images,
            image_note=image_note,
            asker_profile=asker_profile,
            asker_display_name=asker_display_name,
            bot_display_name=bot_display_name,
            replied_to_from=replied_to_from,
            replied_to_text=replied_to_text,
            reply_to_note=reply_to_note,
            today=today,
        )

        target_model = self._resolve_runtime_model(model)
        target_think = self.resolve_request_think(think)
        trace_label = trace_id or "-"
        sent_messages = bundle.messages
        # 工具輪邊做邊寫進來：失敗時錯誤紀錄也看得到已經查了什麼、模型實際收到哪些
        progress: list[dict[str, object]] = []
        transcript_so_far: list[str] = []

        async def answer(messages: list[dict[str, object]]) -> tuple[str, list[dict[str, object]], list[str]]:
            if use_tools:
                transcript_so_far.clear()
                text = await self._answer_with_tools(
                    messages, tool_runner, progress=progress, transcript=transcript_so_far, model=target_model,
                    think=target_think, temperature=temperature, top_p=top_p, num_ctx=num_ctx, timeout=timeout,
                    keep_alive=keep_alive, trace_id=trace_id, max_tool_rounds=max_tool_rounds,
                    max_tokens=max_tokens, nudge=tool_nudge, plain_fallback=tools_plain_fallback,
                    reasoning_effort=reasoning_effort, separate_tools=separate_tools, separate_rounds=separate_rounds,
                    after_limit_tools=after_limit_tools, after_limit_rounds=after_limit_rounds,
                )
                return text, list(progress), list(transcript_so_far)
            text = await self.chat_raw(
                model=target_model,
                messages=messages,
                think=target_think,
                temperature=temperature,
                top_p=top_p,
                repeat_penalty=repeat_penalty,
                num_ctx=num_ctx,
                timeout=timeout,
                keep_alive=keep_alive,
                max_tokens=max_tokens,
                trace_id=trace_id,
                reasoning_effort=reasoning_effort,
            )
            return text, list(messages), []

        def record_log(transcript: list[str]) -> str:
            # askai_prompt.txt 記「真正送給模型的內容」：查過情報時，工具呼叫與結果也是模型看到的一部分
            if not transcript:
                return bundle.prompt_record_log
            return bundle.prompt_record_log + "\n<tool_rounds>\n" + "\n".join(transcript) + "\n</tool_rounds>"

        async def without_thinking(retry_messages: list[dict[str, object]]) -> str:
            # 想太久的補救：關掉思考、不帶工具，用已經查到的資料再答一次（同樣的設定重跑只會再想完一次）。
            # 前面有工具輪時先講明不能再查：不講的話模型照著前面的工具輪接著寫「再讀一篇」，呼叫就漏成文字
            if any(message.get("role") == "tool" for message in retry_messages):
                retry_messages = [*retry_messages, {"role": "user", "content": tool_nudge or TOOL_ROUNDS_NUDGE}]
            return await self.chat_raw(
                model=target_model, messages=retry_messages, think=False, temperature=temperature,
                top_p=top_p, repeat_penalty=repeat_penalty, num_ctx=num_ctx, timeout=timeout,
                keep_alive=keep_alive, max_tokens=max_tokens, trace_id=trace_id,
            )

        def finished(reply: str, messages: list[dict[str, object]], transcript: list[str]) -> GenerateReplyResult:
            # 工具輪之後的回答（含關掉思考重答、不帶工具的退路）偶爾只是一段工具呼叫的文字：不能當回答送出
            if use_tools and has_tool_call_text(reply):
                logger.warning("LLM 回答夾著工具呼叫的原文 trace=%s，不當回答", trace_label)
                return GenerateReplyResult(reply=TOOL_TEXT_REPLY, prompt_record_log=record_log(transcript),
                                           messages_sent=messages, error_kind="tool_text")
            return GenerateReplyResult(reply=reply, prompt_record_log=record_log(transcript), messages_sent=messages,
                                       error_kind=None)

        try:
            reply, final_messages, transcript = await answer(sent_messages)
            if reply.endswith(TRUNCATED_NOTE) and target_think and max_tokens is not None:
                # 想到快用完上限才開始寫、答案被切到一半：和「什麼都沒寫出來」用同一個補救
                logger.warning("LLM 回答被長度上限切斷 trace=%s：關掉思考再答一次", trace_label)
                retry_messages = list(progress) or list(sent_messages)
                try:
                    reply = await without_thinking(retry_messages)
                    final_messages = retry_messages
                except (LLMAPIError, LlmTimeoutError, LlmConnectionError) as retry_exc:
                    logger.warning("LLM 關掉思考重答仍失敗 trace=%s：%s，照截斷的回答", trace_label, retry_exc)
            return finished(reply, final_messages, transcript)
        except LLMAPIError as exc:
            if isinstance(exc, ClaudeUnavailable):
                # Claude 的模型在 bot 裡不送（一律經 Hermes）、不走任何退路；要不要改用本地模型由呼叫端照 error_kind 決定
                logger.warning("Claude 沒答 trace=%s kind=%s detail=%s", trace_label, exc.kind, exc.detail)
                return claude_failure_result(exc.kind, exc.detail, record_log(transcript_so_far),
                                             list(progress) or list(bundle.messages))
            # 帶了非 jpeg/png 的圖而請求失敗 → 可能是後端解不了那個格式（gif/webp 支援度看模型）。
            # 退成 PNG 第一幀重試一次。刻意不預先轉檔：那會把「讀得懂 gif 的模型」一起打死。
            # 想太久（length）跟圖的格式無關，退成 PNG 只會再想完一次
            # 換模型沒做成（model_swap）是請求根本沒送出，也跟圖無關
            downgraded = _downgrade_images(sent_messages) if exc.kind not in ("length", "model_swap") else None
            if downgraded is not None:
                logger.warning(
                    "LLM 帶圖請求失敗 trace=%s status=%s → 把圖退成 PNG 重試一次",
                    trace_label, exc.status,
                )
                try:
                    reply, final_messages, transcript = await answer(downgraded)
                    return finished(reply, final_messages, transcript)
                except Exception as retry_exc:
                    logger.warning("退成 PNG 後仍失敗 trace=%s：%s", trace_label, retry_exc)
            if exc.kind == "model_swap":
                logger.warning("LLM 換模型沒做成、請求沒送出 trace=%s：%s %s", trace_label, exc, exc.detail)
                return GenerateReplyResult(
                    reply="⚠️ 暫時換不到這個模型，請稍後再試。",
                    prompt_record_log=record_log(transcript_so_far),
                    messages_sent=list(progress) or list(bundle.messages),
                    error_kind="model_swap",
                )
            if exc.status is not None:
                logger.error("LLM 回應失敗 trace=%s status=%s detail=%s", trace_label, exc.status, exc.detail)
                return GenerateReplyResult(
                    reply="⚠️ LLM 回應失敗，請稍後再試。",
                    prompt_record_log=record_log(transcript_so_far),
                    messages_sent=list(progress) or list(bundle.messages),
                    error_kind="http_error",
                    error_detail=str(exc.status),
                )
            if exc.kind == "length":
                logger.warning("LLM 回答超過長度上限且沒有內容 trace=%s detail=%s", trace_label, exc.detail)
                retry_messages = list(progress) or list(sent_messages)
                if target_think and max_tokens is not None:
                    try:
                        reply = await without_thinking(retry_messages)
                        logger.info("LLM 關掉思考重答 trace=%s：有回答", trace_label)
                        return finished(reply, retry_messages, transcript_so_far)
                    except (LLMAPIError, LlmTimeoutError, LlmConnectionError) as retry_exc:
                        logger.warning("LLM 關掉思考重答仍失敗 trace=%s：%s", trace_label, retry_exc)
                return GenerateReplyResult(
                    reply=THOUGHT_TOO_LONG_REPLY,
                    prompt_record_log=record_log(transcript_so_far),
                    messages_sent=retry_messages,
                    error_kind="length",
                )
            # raise 端帶 kind，未帶時退回 unknown_format（理論上不會走到，留個安全網）
            kind = exc.kind or "unknown_format"
            logger.error("LLM 回應格式異常 trace=%s kind=%s detail=%s", trace_label, kind, exc.detail)
            return GenerateReplyResult(
                reply="⚠️ LLM 回應格式異常，請稍後再試。",
                prompt_record_log=record_log(transcript_so_far),
                messages_sent=list(progress) or list(bundle.messages),
                error_kind=kind,
            )
        except LlmTimeoutError as exc:
            logger.error("LLM 連線逾時 trace=%s: %s", trace_label, exc)
            return GenerateReplyResult(
                reply="⚠️ 無法連線到 LLM 服務。",
                prompt_record_log=record_log(transcript_so_far),
                messages_sent=list(progress) or list(bundle.messages),
                error_kind="timeout",
            )
        except LlmConnectionError as exc:
            logger.error("LLM 連線失敗 trace=%s: %s", trace_label, exc)
            return GenerateReplyResult(
                reply="⚠️ 無法連線到 LLM 服務。",
                prompt_record_log=record_log(transcript_so_far),
                messages_sent=list(progress) or list(bundle.messages),
                error_kind="connection",
            )
        except Exception as exc:
            # 加上型別名避免空字串例外時診斷困難
            logger.error(
                "LLM 呼叫發生未預期錯誤 trace=%s: %s: %s",
                trace_label, type(exc).__name__, exc, exc_info=True,
            )
            return GenerateReplyResult(
                reply="⚠️ LLM 發生未預期錯誤。",
                prompt_record_log=record_log(transcript_so_far),
                messages_sent=list(progress) or list(bundle.messages),
                error_kind="unknown",
            )
