"""Claude 做檔：把模型整理好的內容（Markdown）交給 Claude，用程式執行加官方技能做成 Word、PDF、簡報或 Excel 檔，做好交給功能層貼出去。

架構定位：服務層（`services`），不 import discord。依賴 `services.claude_usage`（預扣、結算、計價）、`services.llm_proxy`
  （上游錯誤的分類與通知，跟轉送端點同一份）、`services.llm_service`（輸入估計、Claude 狀態）、`sys_settings.llm_settings`
  （`claude.documents`、價目、金鑰）、`sys_settings.hermes_settings`（上游網址、等下一塊資料的上限：跟轉送端點打同一個上游）、
  `sys_settings.switches`、`sys_settings.paths`、`utils.hot_files`、`utils.pg_store`、`utils.owner_alerts`、`utils.background_tasks`、
  `llm.client.tool_calls`（解析工具參數）、aiohttp。上層：建做檔工具的指令層（`commands.llm_commands`：乾爹串與
  /askai 高階）、交檔的地方（乾爹串的 `llm.sponsor.thread_chat`、/askai 高階的 `commands.askai_documents`：交檔的介面、
  交檔那則與回答小字的字）、登記交檔的地方（乾爹串在 `commands.sponsor_commands`、/askai 高階在 `commands.llm_commands`）、
  重啟收尾（`commands.sponsor_commands`）、工具宣告（`discord_bot`）、bot 的工具端點（`services.hermes_tools`：工具名）、
  狀態面板（`commands.admin_status`：各功能正在做幾張、/askai 高階給不給做檔工具、重測查設定與表）；之後交辦研究也用
  同一份（`feature="research"`）。
  下層：Anthropic 的 Messages API（串流）與 Files API。

介面：
- `DOCUMENT_TOOL`、`DOCUMENT_TOOL_NAME`：給模型叫的工具宣告與名字；`DOCUMENT_FEATURE`：用量帳的功能代號；`ALERT_KIND`：
  群主警報的種類（`doc_setup`、`doc_ledger`、`doc_store` 三把）。
- `FORMATS`、`FORMAT_LABELS`：能做的格式與給人看的叫法；`REASONS`：沒做成的原因代碼 → 給乾爹看的話。
- `document_settings()`：`llm_runtime_config.json` 的 `claude.documents`（熱讀）。
- `document_offer(feature, allowed, cfg=, switch=)` → `DocumentOffer`：這個功能給不給做檔工具、開放哪幾種格式，不給時
  是擋在哪一道（授權表、開關、設定、格式）；建工具的指令層與狀態面板共用。
- `document_body(fmt, markdown, rules=, cfg=, max_tokens=)`：做一種格式第一次送出的請求本文。
- `first_step_usd`、`affordable_output`、`request_floor_usd`：送出前照剩的錢估第一步、夾輸出上限、開單最少要多少（跟串流
  中的守門同一套算法）；`capped_part`：估計的用量縮到不超過能花的。
- `DocumentOrders`（`get_document_orders()` 是 bot 共用的那一份）：
  - `open(feature=, charge=, thread_id=, formats=, title=, markdown=, reply_targets=, authorize=, keep_usd=, lock=, origin=)` →
    `DocOrder`，沒開成回給模型的一句話（跟錢有關的是 `MoneyRefusal`）。`thread_id` 是交檔的頻道或串，`lock` 是
    一次一張的鍵（沒給照交檔的串），`origin` 原樣放在單上給交檔處（/askai 是那次互動；不寫表）。
  - `setup_problems(cfg, formats=)`：設定缺了什麼（開單前與狀態面板的重測用；沒給格式查每個功能開放的）。
  - `set_desk(feature, desk)`：登記那個功能交檔的地方（`DocumentDesk`）。
  - `holding(lock)`：佔著這把鍵、還沒交完的那張；`active(thread_id)`：這串的鍵佔著的那張；`busy(feature)`：那個功能
    正在做的張數。
  - `cancel_order(order)`：停下一張單（關上游、照已收的用量結算、刪檔、不交檔；已經交給交檔處的不打斷、等它收完），
    回這次是不是停在交檔之前；
    `cancel_thread(thread_id)`：串被刪了，停下這串的單；`cancel_round(round)`：那一輪取消了，停下這一輪的單，回停在交檔之前
    的那幾張。
  - `recover()`：啟動時收上次沒做完、沒交的單；`sweep()`：刪結束一小時還留在 Anthropic 的檔，順便 `recover`。
- `DocumentRound`：一輪對話開的做檔單與那一輪的回覆對象、鍵、`origin`；`finish(answer_ids)` 放行交檔，
  /askai 可改用 `finish(on_complete=...)` 讓交檔處在單一成品齊備時連同回答一起貼出；`add(order)`
  加進開成的單（結束了就馬上放行，取消了回 False）。`private_money`：跟錢有關的開單拒絕只給本人；`note_private(text)`
  記只給本人的一句、`take_private_notes()` 功能層拿走要送的、`on_private_note`：拿走之後或結束之後才來的交給它。
- `MoneyRefusal`：開單時跟錢有關的拒絕（`str`，額度不夠、剩的不夠做一份）。
- `DocumentTools`：給模型叫的那一組工具（`llm.client.tool_calls.ToolRunner`），開單就回；`keep_usd` 與這一輪的鍵、
  `origin` 交給 `open`。
- `DocumentDesk`（功能層實作）、`Delivery`、`DocFile`：交檔的介面與內容。
- `delivery_lines(delivery, too_big_tail=, withhold=)`：交檔那則的本文（做好了哪些、沒做成與太大的原因）；
  `withheld_lines(delivery, withhold)`：本文因 `withhold` 沒寫的原因；`MONEY_REASONS`：跟錢有關的原因。
- `document_note(order)`：開單那一輪的回答後面那行小字（哪幾種檔另外貼、大約幾分鐘）。
- `DocumentStore`：表 `cloud_llm.documents`（每張單一列）；`DocumentStoreError`。
- `StreamedMessage`、`file_ids_in`、`render_hit`、`interrupted_usage`：讀串流、找檔案編號、擋把圖讀回來、中斷時估用量。
- `ClaudeFiles`：Files API 的讀資訊、下載、刪除。

規則：
- 開單就整張預扣一筆（`ClaudeLedger.reserve_up_to`：選的格式上限合計，但不超過乾爹與這期總額剩的、再扣掉替這一輪
  接著要送的請求留的 `keep_usd`），做完照實際用量結算一次（每種格式、每次續跑的用量加總）；沒有用量就撤銷。剩的不夠
  `min_start_usd` 或第一次請求要的（`request_floor_usd`）就不開單。花費記在 `Charge(SPONSOR, DOCUMENT_FEATURE,
  user_id=乾爹, ref=那一串或那一題)`，「我的過往對話」照 ref 讀得到。對話那件工作（Hermes 轉送端點的 `RelayJob`）的錢、失敗、
  拒絕一概不碰。結算一定不超過預扣：中斷的請求照偏高的估計記，但最多記到那次能花的。
- 同一把鍵一次一張（乾爹串一串、/askai 一人；沒給鍵＝一串一張）；每個功能同時最多 `claude.documents.slots` 張在做
  （各算各的，等交檔的不算）。開單和每次付費前重查本題權限與開關，預扣後改價、換模型或改製檔設定就停止。
- 一種格式一個請求鏈、只帶那種技能；每次送出前照剩的錢夾輸出上限（先扣第一步與替之後幾步留的），夾到比
  `min_output_tokens` 小就不送。串流中照偏高的估計守錢（超過這次能花的就關連線）、守步數、在把圖讀回來的工具呼叫跑之前
  關連線；`pause_turn` 帶同一個容器續跑。交出檔之後模型又開始改、改到一半停下來的，照樣交那份、講可能沒做完。
- 交檔（出了意外的錯、只講沒做成的那次也一樣）等開單那一輪的回答貼完（`DocumentRound.finish`，最多 `hold_max_seconds`），
  交給那個功能登記的 `DocumentDesk`；下載前先問上傳上限，太大的不下載。交完不論成敗都刪 Anthropic 上這張單的每個檔
  （404 算已經刪了）。
- 一輪結束之後才開成的單馬上放行；一輪取消了（`cancel_round`），已開的照已收的用量結算、不交檔，之後才開成的撤掉
  （撤銷預扣、記取消），取消之後不再開單。
- 表不存內容與標題（`reasons` 只有代碼）；內容與標題只在記憶體，交完就丟。log 只記單號、格式、字數與花費。
- bot 停機時正在做的單不收尾（出了錯、還在等回答的也是；出了錯、已經交給交檔處的照樣收完）：表上留著 making，重啟後
  `recover` 照預扣額結算（已經結過的照結過的記）、刪檔、在交檔處講一聲。`recover` 只收別的行程留下的單（這個行程開過的
  不收）。回覆對象在放行交檔時就寫進表：檔還在做時重啟，那句照樣回覆在回答底下。
- 群主警報（種類 `claude_relay`，狀態面板「Claude 轉送與做檔」）：設定、帳、表恢復正常的下一張單自己解除。
- 回答公開的功能（/askai 高階）開 `DocumentRound(private_money=True)`：開單時跟錢有關的拒絕（`MoneyRefusal`，跟交檔那則的
  `MONEY_REASONS` 同一條線）不交給模型，模型只拿到「這次做不了、原因已另外告訴他」，原句進 `private_notes`，由功能層
  只給本人；功能層拿走之後、這一輪結束（含取消）之後才來的交給 `on_private_note`。開不開由交檔的功能層決定，這裡不照
  功能判斷。

例外與決策：
- bot 直接打 Anthropic，不經 Hermes 的轉送端點：轉送前的整理會刪掉容器與伺服器端工具，做檔的錢也要跟對話那件分開算。
- 預扣不用估計：伺服器那邊一次請求會自己跑好幾步，每步重讀整段內容，送出前估不準（實測估 0.7、實際 2.45 美元）；所以
  照格式的上限整筆預扣，串流中再照偏高的估計擋。上限只防失控，乾爹的個人額度照常擋。
- 不讓它把頁面轉成圖自己看：它用這種方式看不到圖，讀回來的是整段 base64，之後每步都重讀，一次就多花約 2 美元。規則檔
  叫它不要，它還是要讀時在那一步跑之前關連線。轉檔本身（轉 PDF、拼圖）不擋：交件常跟轉檔寫在同一個指令裡。
- 同一種格式交了好幾個檔時照建立時間留最後一個，其他一起刪：實測交過兩份同名的檔，先建的那份是做到一半的。
- 意外的錯只在兩處接（`_run` 一張單、`DocumentTools.execute` 一次工具呼叫）：預扣不能一直掛著、檔不能一直留在 Anthropic。
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import posixpath
import re
import time
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Collection, Mapping, Optional, Protocol, Sequence, Union

import aiohttp

from llm.client.tool_calls import ToolArgumentError, parse_arguments
from services.claude_usage import (
    FEATURE_CLAUDE_DOCUMENT,
    SPONSOR,
    Charge,
    ClaudeLedger,
    LedgerError,
    Notice,
    QuotaExceeded,
    Reservation,
    UsagePart,
    UnknownModelPrice,
    cost_usd,
    get_ledger,
    part_from_usage,
)
from services.llm_proxy import note_upstream_error
from services.llm_service import claude_input_tokens, note_claude_outcome
from sys_settings import switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import (
    LLM_RUNTIME_CONFIG_PATH,
    ClaudeDocuments,
    ClaudeModelPrice,
    ClaudeSettings,
    load_llm_runtime_config,
)
from sys_settings.paths import prompt_file
from sys_settings.pgvector_settings import CLOUD_LLM, qualified
from sys_settings.time_settings import APP_TZ
from sys_settings.tool_access import DOCUMENT_TOOL_NAME as DOCUMENT_TOOL_NAME
from utils import hot_files, office_document, owner_alerts
from utils.background_tasks import spawn
from utils.output_intent import IMAGE_FORMATS
from utils.pg_store import PgStore, db_errors
from utils.safe_fetch import read_capped

logger = logging.getLogger(__name__)

#: 用量帳的功能代號（主控台標「Claude 做檔」）
DOCUMENT_FEATURE = FEATURE_CLAUDE_DOCUMENT
Authorize = Callable[[], Awaitable[bool]]
FORMAT_LABELS = {"docx": "Word", "pdf": "PDF", "pptx": "簡報", "xlsx": "Excel"}
FORMATS = tuple(FORMAT_LABELS)
#: 做檔那次請求的 system（熱讀）
RULES_PATH = prompt_file("claude_document_rules.txt")
#: 容器裡的檔名固定用英數：標題是模型寫的，不放進指令與路徑
CONTAINER_NAMES = {fmt: f"document.{fmt}" for fmt in FORMATS}
#: 給模型叫的工具（OpenAI 格式；Hermes 那邊經 bot 的工具端點列出）
DOCUMENT_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": DOCUMENT_TOOL_NAME,
        "description": ("只在本人這一題明確要求附件時使用，依這次授權的格式提交一份完整內容。"
                        "檔做好會另外貼出來，不要重複呼叫或自行編造下載連結。"),
        "parameters": {
            "type": "object",
            "properties": {
                "content_markdown": {"type": "string",
                                     "description": "完整的內容，Markdown（標題、段落、清單、表格）。檔案裡就是這些字，不會另外補。"},
                "title": {"type": "string", "description": "檔名用的短標題（20 字內），不含副檔名。"},
                "formats": {"type": "array", "items": {"type": "string", "enum": [*FORMATS, *IMAGE_FORMATS]},
                            "description": "只填本題允許、本人指定的一種格式。"},
            },
            "required": ["content_markdown"],
        },
    },
}
#: 沒做成的原因代碼（寫進表）→ 給乾爹看的話（交檔時才組）
REASONS = {
    "usd_cap": "超過這份的上限",
    "low_budget": "剩的額度不夠做完這份",
    "step_cap": "步驟太多，停下來了",
    "render_guard": "沒照規則做（想把頁面轉成圖檢查），先停下來了",
    "timeout": "做太久",
    "too_long": "內容太長，一次寫不完",
    "upstream": "Claude 回錯，晚點再試",
    "connection": "連不上 Claude，晚點再試",
    "refused": "Claude 不肯做這份內容",
    "paused": "線上模型暫停中",
    "revoked": "無法確認原有的製檔權限或設定，已停止製作",
    "setup": "做檔服務沒設定好，晚點再試",
    "no_file": "沒交出檔案",
    "download": "檔案拿不下來",
    "error": "做檔服務出錯了，晚點再試",
}
#: 每個功能自己的開關（`switches.Switches` 的欄位）：關著就不開單
_FEATURE_SWITCHES = {"sponsor_chat": "sponsor_chat_mode", "askai_premium": "askai_premium_mode",
                     "research": "sponsor_research_mode"}
#: 狀態：開單中（還沒寫表）→ 做檔中 → 做好了、等交檔 → 交了／沒交成；刪串取消；bot 重啟時做到一半
OPENING, MAKING, READY = "opening", "making", "ready"
DELIVERED, UNDELIVERED, CANCELLED, INTERRUPTED = "delivered", "undelivered", "cancelled", "interrupted"
#: 群主警報的種類（跟轉送端點的 Claude 警報放一起；狀態面板「Claude 轉送與做檔」那一項）
ALERT_KIND = "claude_relay"
#: Files API 的檔案編號：不是這個樣子就不送（編號會接進網址）
_FILE_ID = re.compile(r"^[A-Za-z0-9_-]{1,200}$")
#: 有交出檔時不算沒做完的原因：想轉圖檢查（檔已經交了）、挑檔與下載的原因（重啟後重挑時已經不準）
_DONE_ANYWAY = ("render_guard", "no_file", "download")
#: 剩不到這麼多秒就不開新的一次請求：時限就是剩下的秒數，太短必定中途被切斷，輸入的錢白付
_MIN_REQUEST_SECONDS = 15.0
#: 結束超過這麼久還留在 Anthropic 的檔，每小時清理時再刪一次
_LEFTOVER_AFTER = timedelta(hours=1)
#: 檔名不能用的字（Windows 與路徑）
_BAD_NAME_CHARS = re.compile(r'[\\/:*?"<>|]')
_TITLE_MAX = 40


def document_settings() -> ClaudeDocuments:
    """`llm_runtime_config.json` 的 `claude.documents`（熱讀；檔案讀不到時丟 RuntimeError）。"""
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.documents


def _real_prices() -> Mapping[str, ClaudeModelPrice]:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models


def _read_rules() -> str:
    return hot_files.read_text(RULES_PATH, label="Claude 做檔規則")


def format_labels(formats: Sequence[str]) -> str:
    """給人看的格式名，用「、」接（例：Word、簡報）。"""
    return "、".join(FORMAT_LABELS.get(fmt, fmt) for fmt in formats)


def _switches_closed(feature: str, switch: switches.Switches) -> str:
    """關著的那一把開關的名字（依序看 `claude_mode`、`claude_document_mode`、那個功能自己的），都開著回空字串；沒登記
    開關的功能算關著。開單與 `document_offer` 共用。"""
    own = _FEATURE_SWITCHES.get(feature)
    for name in ("claude_mode", "claude_document_mode", own):
        if name is None:
            return f"{feature} 的開關"
        if getattr(switch, name, "off") != "on":
            return name
    return ""


@dataclass(frozen=True)
class DocumentOffer:
    """這個功能給不給做檔工具：`formats` 是開放的格式（不給時是空的）；`closed` 是擋下的那一道（給群主看的話，
    空字串＝給）。"""

    formats: tuple[str, ...]
    closed: str


def document_offer(feature: str, allowed: Collection[str], *, cfg: Optional[ClaudeDocuments],
                   switch: switches.Switches) -> DocumentOffer:
    """這個功能現在給不給做檔工具、開放哪幾種格式。純函式：授權表給的工具（`allowed`）、設定（讀不到給 None）、開關
    都由呼叫端讀好交進來。依序看授權表、開關、設定讀不讀得到、開放的格式（要在 `formats` 有上限才算）。建工具的指令層
    與狀態面板都照它，兩邊講的一定一樣。"""
    if DOCUMENT_TOOL_NAME not in allowed:
        return DocumentOffer((), "授權表沒給")
    closed = _switches_closed(feature, switch)
    if closed:
        return DocumentOffer((), f"{closed} 關著")
    if cfg is None:
        return DocumentOffer((), "設定檔讀不到")
    formats = tuple(dict.fromkeys(fmt for fmt in cfg.open_formats(feature) if fmt in cfg.formats))
    if not formats:
        return DocumentOffer((), "沒有開放的格式")
    return DocumentOffer(formats, "")


def skill_ref(fmt: str) -> dict[str, str]:
    """官方技能的 skill_id 就是格式名；版本跟著最新。"""
    return {"type": "anthropic", "skill_id": fmt, "version": "latest"}


def document_body(fmt: str, markdown: str, *, rules: str, cfg: ClaudeDocuments, max_tokens: int) -> dict[str, Any]:
    """做一種格式第一次送出的請求。只帶那種格式的技能（多帶用不到的會拖慢）；不帶思考、網搜、MCP、官方換手、取樣參數。
    不經轉送端點的整理（`prepare_relay_body` 會刪掉容器與伺服器端工具）。"""
    if fmt == "xlsx":
        rules += "\n\n【Excel】\n" + office_document.SPREADSHEET_RULES
    task = (f"請把 <content> 裡的內容做成{FORMAT_LABELS[fmt]}（.{fmt}），檔名 {CONTAINER_NAMES[fmt]}。照規則做，只交這一個檔。"
            f"\n\n<content>\n{markdown}\n</content>")
    body: dict[str, Any] = {
        "model": cfg.model,
        "max_tokens": max_tokens,
        "system": [{"type": "text", "text": rules}],
        "messages": [{"role": "user", "content": [{"type": "text", "text": task}]}],
        "tools": [{"type": cfg.tool_version, "name": "code_execution"}],
        "container": {"skills": [skill_ref(fmt)]},
        "stream": True,
    }
    if cfg.cache:
        body["cache_control"] = {"type": "ephemeral"}
    effort = cfg.formats[fmt].effort
    if effort:
        body["output_config"] = {"effort": effort}
    return body


def safe_title(title: str, today: date) -> str:
    """檔名用的標題：拿掉路徑與 Windows 不能用的字、控制字元、前後的點與空白，最多 40 字；空的用「文件-月日」。"""
    text = _BAD_NAME_CHARS.sub("", str(title or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C")
    text = text.strip(" .")[:_TITLE_MAX].strip(" .")
    return text or f"文件-{today:%m%d}"


# ── 串流接回完整的回應 ──

class StreamedMessage:
    """把 Messages API 的串流事件接回一則回應：`message_start` 的外殼與開頭用量、每個區塊的開頭與增量、`message_delta`
    的結束原因、容器與累計用量。伺服器工具的結果整塊在區塊開頭那一則裡；工具參數是好幾段 JSON，區塊結束時才接起來讀。

    提早停的三種上限，碰到就設 `aborted`、之後的事件都不讀，呼叫端照它關連線：
    - `max_steps`：最多讓伺服器開始幾個工具呼叫（`server_tool_use` 區塊）；再多一個開始時設 `"step_cap"`，那個區塊不收（它沒跑）。
    - `render_guard`：每個 `server_tool_use` 區塊收齊參數時照 `render_hit` 比對，要把圖讀進來就設 `"render_guard"`（比對到的記在
      `render_reason`），它的結果不讀。
    - `cost_so_far`＋`usd_left`：每收完一個區塊估一次到目前為止的花費（記在 `estimate_usd`），超過 `usd_left` 設 `"usd_cap"`。"""

    def __init__(self, max_steps: Optional[int] = None, *,
                 cost_so_far: Optional[Callable[["StreamedMessage"], float]] = None,
                 usd_left: Optional[float] = None, render_guard: bool = False) -> None:
        self.message: dict[str, Any] = {}
        self.blocks: dict[int, dict[str, Any]] = {}
        self._json: dict[int, list[str]] = {}
        self.usage: dict[str, Any] = {}
        #: `message_start` 帶的用量（只算到伺服器跑的第一步）：拿不到最後的用量時照它估
        self.start_usage: dict[str, Any] = {}
        self.max_steps = max_steps
        self._cost_so_far = cost_so_far
        self.usd_left = usd_left
        self.render_guard = render_guard
        self.render_reason: Optional[str] = None
        #: 開始過幾個工具呼叫（含碰到上限的那一個）
        self.server_tools = 0
        #: 最近一次估的到目前為止的花費（美元）
        self.estimate_usd: Optional[float] = None
        #: 碰到哪個上限提早停：`step_cap`、`render_guard`、`usd_cap`；沒碰到是 None
        self.aborted: Optional[str] = None
        self.stop_reason: Optional[str] = None
        self.stop_details: Any = None
        self.container: Any = None
        #: 收到 `message_delta`（最後的用量）、收到 `message_stop`（整則結束）
        self.final_usage = False
        self.finished = False
        self.error: Any = None
        self.problems: list[str] = []
        self._buffer = b""

    def feed(self, chunk: bytes) -> None:
        # 接進緩衝之後才換行尾：一個 \r\n 剛好被切在兩塊之間時，分開換會認不出事件分界
        self._buffer = (self._buffer + chunk).replace(b"\r\n", b"\n")
        while b"\n\n" in self._buffer and not self.aborted:
            event, self._buffer = self._buffer.split(b"\n\n", 1)
            data = b"\n".join(line[5:].strip() for line in event.split(b"\n") if line.startswith(b"data:"))
            if not data:
                continue
            try:
                parsed = json.loads(data)
            except ValueError:
                self.problems.append(f"讀不懂的事件（{len(data)} bytes）")
                continue
            if isinstance(parsed, dict):
                self._event(parsed)

    def _event(self, data: Mapping[str, Any]) -> None:
        kind = data.get("type")
        if kind == "message_start" and isinstance(data.get("message"), Mapping):
            self.message = dict(data["message"])
            if isinstance(self.message.get("usage"), Mapping):
                self.start_usage = dict(self.message["usage"])
                self.usage.update(self.message["usage"])
            if self.message.get("container"):
                self.container = self.message["container"]
        elif kind == "content_block_start" and isinstance(data.get("index"), int):
            block = data.get("content_block")
            if isinstance(block, Mapping) and block.get("type") == "server_tool_use":
                self.server_tools += 1
                if self.max_steps is not None and self.server_tools > self.max_steps:
                    self.aborted = "step_cap"
                    return
            self.blocks[data["index"]] = dict(block) if isinstance(block, Mapping) else {}
        elif kind == "content_block_delta" and isinstance(data.get("index"), int):
            delta = data.get("delta")
            self._delta(data["index"], delta if isinstance(delta, Mapping) else {})
        elif kind == "content_block_stop" and isinstance(data.get("index"), int):
            self._close(data["index"])
            block = self.blocks.get(data["index"]) or {}
            if self.render_guard and block.get("type") == "server_tool_use":
                self.render_reason = render_hit(block)
                if self.render_reason:
                    self.aborted = "render_guard"
                    return
            if self._cost_so_far is not None and self.usd_left is not None and self.start_usage:
                self.estimate_usd = self._cost_so_far(self)
                if self.estimate_usd > self.usd_left:
                    self.aborted = "usd_cap"
        elif kind == "message_delta":
            delta = data.get("delta") if isinstance(data.get("delta"), Mapping) else {}
            if delta.get("stop_reason"):
                self.stop_reason = str(delta["stop_reason"])
            if delta.get("stop_details") is not None:
                self.stop_details = delta["stop_details"]
            if delta.get("container"):
                self.container = delta["container"]
            if isinstance(data.get("usage"), Mapping):
                self.usage.update(data["usage"])
                self.final_usage = True
        elif kind == "message_stop":
            self.finished = True
        elif kind == "error":
            self.error = data.get("error", data)
        elif kind != "ping":
            self.problems.append(f"不認得的事件 {kind!r}")

    def _delta(self, index: int, delta: Mapping[str, Any]) -> None:
        block = self.blocks.setdefault(index, {})
        kind = delta.get("type")
        if kind == "text_delta":
            block["text"] = str(block.get("text") or "") + str(delta.get("text") or "")
        elif kind == "thinking_delta":
            block["thinking"] = str(block.get("thinking") or "") + str(delta.get("thinking") or "")
        elif kind == "signature_delta":
            block["signature"] = str(block.get("signature") or "") + str(delta.get("signature") or "")
        elif kind == "input_json_delta":
            self._json.setdefault(index, []).append(str(delta.get("partial_json") or ""))
        elif kind == "citations_delta":
            block["citations"] = list(block.get("citations") or []) + [delta.get("citation")]
        else:
            self.problems.append(f"不認得的增量 {kind!r}（區塊 {index}）")

    def _close(self, index: int) -> None:
        parts = self._json.pop(index, None)
        if parts is None:
            return
        text = "".join(parts)
        try:
            self.blocks.setdefault(index, {})["input"] = json.loads(text) if text else {}
        except ValueError:
            self.problems.append(f"區塊 {index} 的工具參數讀不懂（{len(text)} 字）")

    def content(self) -> list[dict[str, Any]]:
        return [self.blocks[index] for index in sorted(self.blocks)]

    def container_id(self) -> Optional[str]:
        if isinstance(self.container, Mapping) and isinstance(self.container.get("id"), str):
            return self.container["id"]
        return self.container if isinstance(self.container, str) else None


def file_ids_in(content: list[Mapping[str, Any]]) -> list[str]:
    """回應裡工具結果帶的檔案編號（程式執行把 $OUTPUT_DIR 裡的檔交出來時，每個檔一個 `file_id`）。整棵走一遍而不是只看
    官方寫的那一層：結構有變也不會漏掉，漏掉就刪不到。"""
    found: list[str] = []

    def walk(value: Any) -> None:
        if isinstance(value, Mapping):
            file_id = value.get("file_id")
            if isinstance(file_id, str) and file_id not in found:
                found.append(file_id)
            for item in value.values():
                walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    for block in content:
        if str(block.get("type") or "").endswith("_tool_result"):
            walk(block.get("content"))
    return found


def tool_calls_in(content: list[Mapping[str, Any]]) -> dict[str, int]:
    """這次回應裡伺服器跑了哪些工具、各幾次。"""
    return dict(Counter(str(block.get("name") or "") for block in content if block.get("type") == "server_tool_use"))


def final_text(content: list[Mapping[str, Any]]) -> str:
    return "".join(str(block.get("text") or "") for block in content if block.get("type") == "text").strip()


#: 擋下「把圖讀進模型」的工具呼叫：text_editor 看這些副檔名的檔，或 bash 指令的同一段裡同時有印出檔案內容的指令和這些
#: 副檔名（不分大小寫、子字串比對）
IMAGE_READ_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".pdf")
IMAGE_DUMP_WORDS = ("base64", "xxd", "od ", "cat ")
#: 「同一段」照換行、;、&&、||、| 切：整個指令一起比會把 `cat > build.py <<'EOF'` 寫腳本、另一行轉出 .pdf 的組檔步驟也擋掉
_SHELL_SEGMENT = re.compile(r"\n|;|&&|\|\||\|")


def render_hit(block: Mapping[str, Any]) -> Optional[str]:
    """這個工具呼叫要把圖讀進模型時，回比對到的是什麼（`view <路徑>`，或 bash 那一段指令）；不是就回 None。"""
    args = block.get("input") if isinstance(block.get("input"), Mapping) else {}
    name = str(block.get("name") or "")
    if name == "text_editor_code_execution" and args.get("command") == "view":
        path = str(args.get("path") or "")
        if path.lower().endswith(IMAGE_READ_SUFFIXES):
            return f"view {path}"
    if name == "bash_code_execution":
        for segment in _SHELL_SEGMENT.split(str(args.get("command") or "").lower()):
            if any(word in segment for word in IMAGE_DUMP_WORDS) and any(s in segment for s in IMAGE_READ_SUFFIXES):
                return f"bash {segment.strip()[:120]}"
    return None


def interrupted_usage(stream: StreamedMessage, body: Mapping[str, Any], model: str) -> tuple[UsagePart, dict[str, Any]]:
    """沒收到最後的用量時，這次請求的偏高估計與算法的數字。
    - 伺服器跑了幾步：開始過的工具呼叫數，或收到的工具結果數加一（每個結果之後模型再跑一步），取大的。
    - 第一步照 `message_start` 那份（請求本文加上伺服器的提示詞）算；之後每一步重讀同一段：第一步寫進或讀自快取的那部分
      照快取讀，沒進快取的照輸入（Anthropic 就是這樣計費）。
    - 串回來的區塊在之後每一步都被重讀：開快取時第一次照快取寫、其餘照快取讀，關快取時每次照輸入；每個字元算一個 token
      （看圖的結果是整段 base64，計費約一個字元一個 token）。
    - 輸出照這次的上限 `max_tokens`：思考不串回來（只有簽章），看得到的字估不出輸出。"""
    start = part_from_usage(model, stream.start_usage)
    blocks = stream.content()
    results = [i for i, block in enumerate(blocks) if str(block.get("type") or "").endswith("_tool_result")]
    steps = max(1, stream.server_tools, len(results) + 1)
    cache = "cache_control" in body
    written = reread = uncached = 0
    for index, block in enumerate(blocks):
        # 第 j 個工具結果之後模型再跑一步，那一步重讀它之前（含它）的全部內容
        reads = sum(1 for position in results if position >= index)
        if not reads:
            continue
        chars = len(json.dumps(block, ensure_ascii=False))
        if cache:
            written += chars
            reread += chars * (reads - 1)
        else:
            uncached += chars * reads
    output = max(int(body["max_tokens"]), start.output_tokens)
    cached_prefix = start.cache_read_tokens + start.cache_write_5m_tokens + start.cache_write_1h_tokens
    part = UsagePart(model, input_tokens=start.input_tokens * steps + uncached,
                     cache_read_tokens=start.cache_read_tokens + cached_prefix * (steps - 1) + reread,
                     cache_write_5m_tokens=start.cache_write_5m_tokens + written,
                     cache_write_1h_tokens=start.cache_write_1h_tokens, output_tokens=output)
    basis = {"steps": steps, "tool_results": len(results), "streamed_chars_written": written,
             "streamed_chars_reread": reread, "streamed_chars_uncached": uncached, "output_tokens_assumed": output}
    return part, basis


def first_step_usd(tokens_in: int, cfg: ClaudeDocuments, price: ClaudeModelPrice) -> float:
    """送出前估第一步的輸入要多少錢：本文的估計加上伺服器替程式執行與技能加的提示詞（`server_prompt_tokens`），開快取照
    快取寫、沒開照輸入算。串流中的守門照 `message_start` 的實際用量算第一步，這裡要估得不比它少，不然夾過的輸出上限
    一開始就碰到守門。"""
    rate = price.cache_write_5m if cfg.cache else price.input
    return (tokens_in + cfg.server_prompt_tokens) * rate / 1_000_000


def affordable_output(left: float, tokens_in: int, cfg: ClaudeDocuments, price: ClaudeModelPrice) -> Optional[int]:
    """`left` 美元付得起的輸出上限：扣掉第一步的輸入（`first_step_usd`）與替之後幾步留的（`later_steps_usd`）再換成輸出
    token。跟守門同一套算法：照這個上限送出，守門要等之後幾步重讀的內容超過留的那筆才會碰到。輸出不收錢回 None（不夾）。"""
    if price.output <= 0:
        return None
    room = left - first_step_usd(tokens_in, cfg, price) - cfg.later_steps_usd
    return math.floor(room / price.output * 1_000_000)


def request_floor_usd(tokens_in: int, cfg: ClaudeDocuments, price: ClaudeModelPrice) -> float:
    """一次請求最少要多少錢才送得出去：第一步、替之後幾步留的、`min_output_tokens` 的輸出（`affordable_output` 反過來算）。"""
    return (first_step_usd(tokens_in, cfg, price) + cfg.later_steps_usd
            + cfg.min_output_tokens * price.output / 1_000_000)


def capped_part(part: UsagePart, usd: float, prices: Mapping[str, ClaudeModelPrice]) -> UsagePart:
    """把一段估計的用量照比例縮到不超過 `usd`（每一欄往下取整數）。中斷的請求照偏高的估計記帳，但守門只讓它花到
    這次能花的：超過的那段是估計本身偏高，記進帳就會超過預扣。"""
    cost = cost_usd([part], prices)
    if cost <= usd:
        return part
    ratio = max(0.0, usd) / cost
    return replace(part, **{name: math.floor(getattr(part, name) * ratio)
                            for name in ("input_tokens", "cache_read_tokens", "cache_write_5m_tokens",
                                         "cache_write_1h_tokens", "output_tokens", "web_searches")})


def _inline_images_as_blocks(value: Any) -> Any:
    """工具結果裡標了圖片格式、卻不是 `{"type": "image"}` 的區塊換成一個圖區塊，`claude_input_tokens` 才會照一張圖算、
    不把裡面的 base64 照位元組當文字。"""
    if isinstance(value, Mapping):
        if value.get("type") == "image":
            return value
        if (value.get("file_type") == "image" or str(value.get("media_type") or "").startswith("image/")
                or str(value.get("mime_type") or "").startswith("image/")):
            return {"type": "image"}
        return {key: _inline_images_as_blocks(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_inline_images_as_blocks(item) for item in value]
    return value


def input_tokens(body: Mapping[str, Any]) -> int:
    """請求本文的輸入估計（圖照上限算）。"""
    return claude_input_tokens(body.get("system"), _inline_images_as_blocks(body.get("messages")), body.get("tools"))


async def _read_capped(resp: aiohttp.ClientResponse, cap: int = 1024 * 1024) -> bytes:
    """讀整份回應、最多 `cap` 位元組（`content.read(n)` 只回緩衝裡現有的，可能只拿到一半）。"""
    return await read_capped(resp, cap, truncate=True) or b""


def _error_text(data: bytes) -> str:
    try:
        parsed = json.loads(data)
    except ValueError:
        return data[:300].decode("utf-8", "replace")
    error = parsed.get("error") if isinstance(parsed, dict) else None
    return str(error.get("message") if isinstance(error, dict) else parsed)[:300]


# ── Files API ──

class FileFetchError(Exception):
    """Files API 回錯（狀態碼與錯誤訊息在訊息裡）。"""


class FileTooBig(Exception):
    """檔案比上限大，沒下載完。"""

    def __init__(self, size: int, limit: int) -> None:
        super().__init__(f"檔案 {size} bytes，超過上限 {limit}")
        self.size, self.limit = size, limit


#: 讀資訊、下載會遇到的錯（呼叫端接這幾種；其他的是程式錯，往外丟）
FILE_ERRORS = (aiohttp.ClientError, asyncio.TimeoutError, ValueError, FileFetchError, FileTooBig)


class ClaudeFiles:
    """Anthropic 的 Files API：讀檔案資訊、下載、刪除。金鑰、版本、上游、連線跟做檔的請求同一份。"""

    def __init__(self, session: aiohttp.ClientSession, *, upstream: str, headers: Mapping[str, str]) -> None:
        self._session = session
        self._upstream = upstream.rstrip("/")
        self._headers = dict(headers)

    def _url(self, file_id: str, suffix: str = "") -> str:
        if not _FILE_ID.match(file_id or ""):
            raise ValueError("檔案編號的格式不對，不送")
        return f"{self._upstream}/v1/files/{file_id}{suffix}"

    async def metadata(self, file_id: str) -> dict[str, Any]:
        timeout = aiohttp.ClientTimeout(total=60, sock_connect=15, sock_read=30)
        async with self._session.get(self._url(file_id), headers=self._headers, timeout=timeout) as resp:
            data = await _read_capped(resp)
            if resp.status != 200:
                raise FileFetchError(f"HTTP {resp.status}：{_error_text(data)}")
        meta = json.loads(data)
        if not isinstance(meta, dict):
            raise ValueError("檔案資訊不是 JSON 物件")
        return meta

    async def download(self, file_id: str, max_bytes: int) -> bytes:
        """邊讀邊算大小，超過 `max_bytes` 丟 `FileTooBig`（不用整份讀進記憶體才知道太大）。"""
        timeout = aiohttp.ClientTimeout(total=300, sock_connect=15, sock_read=60)
        chunks: list[bytes] = []
        size = 0
        async with self._session.get(self._url(file_id, "/content"), headers=self._headers, timeout=timeout) as resp:
            if resp.status != 200:
                raise FileFetchError(f"HTTP {resp.status}：{_error_text(await _read_capped(resp))}")
            async for chunk in resp.content.iter_chunked(64 * 1024):
                size += len(chunk)
                if size > max_bytes:
                    raise FileTooBig(size, max_bytes)
                chunks.append(chunk)
        return b"".join(chunks)

    async def delete(self, file_id: str) -> bool:
        """刪掉 Anthropic 那份：2xx 或 404（已經不在）算刪掉；其他狀態碼回 False、記警告。連線的錯往外丟。"""
        timeout = aiohttp.ClientTimeout(total=60, sock_connect=15, sock_read=30)
        async with self._session.delete(self._url(file_id), headers=self._headers, timeout=timeout) as resp:
            data = await _read_capped(resp)
            if resp.status < 300 or resp.status == 404:
                return True
        logger.warning("Claude 做檔：刪不掉 Anthropic 上的檔 %s（HTTP %d：%s）", file_id, resp.status, _error_text(data))
        return False


# ── 做檔單、交檔的介面 ──

@dataclass
class DocFile:
    """要貼出去的一個檔：格式（`docx`、`pdf`、`pptx`、`xlsx`、原稿是 `md`）、給乾爹看的檔名、內容。"""

    fmt: str
    name: str
    data: bytes = field(repr=False)


PostCompleted = Callable[[DocFile], Awaitable[Any]]


@dataclass
class Delivery:
    """交給 `DocumentDesk` 的東西。

    `files`：做好的檔（照單上格式的順序）；`failed`：格式 → 給乾爹看的沒做成原因；`too_big`：格式 →（大小, 上限）位元組；
    `draft`：原稿 .md（bot 重啟後沒有）；`cost_usd`：這份花了多少；`notices`：這張單結算新跨過的門檻（還沒挑本人）；
    `interrupted`：bot 重啟、做到一半；`reserved_cost`：花費是照預扣額記的（沒有實際用量）；`unfinished`：有交出檔、但
    停下來時模型還在改的格式 → 停下來的原因（給乾爹看的話；交的是做到一半的那份）。"""

    files: list[DocFile]
    failed: dict[str, str]
    too_big: dict[str, tuple[int, int]]
    draft: Optional[DocFile]
    cost_usd: float
    notices: list[Notice]
    interrupted: bool = False
    reserved_cost: bool = False
    unfinished: dict[str, str] = field(default_factory=dict)


@dataclass
class DocOrder:
    """一張做檔單。`title`、`markdown` 只在記憶體（不寫表），交完就丟；重啟後收尾的單兩個都是空的。"""

    order_id: str
    #: 哪個功能開的（`sponsor_chat`、`askai_premium`；之後 `research`）：交檔照它找 `DocumentDesk`
    feature: str
    charge: Charge
    #: 交檔的頻道或串（乾爹串是那一串，/askai 是下指令的頻道）
    thread_id: Optional[int]
    formats: tuple[str, ...]
    #: 交檔那則回覆誰：開單時是那一輪的回覆對象，回答貼好後接上回答那幾則（照順序試）
    reply_targets: list[int] = field(default_factory=list)
    #: 一次一張的鍵：同一把鍵還有沒交完的單就不開新的。跟交檔的地方分開：一人一次一張的功能（/askai）換個頻道問
    #: 也是同一把。只在記憶體、不寫表（重啟收尾的單不佔鍵）
    lock: str = ""
    #: 交檔處要的東西（/askai 放那次互動）：服務不看、不寫表，重啟收尾的單是 None
    origin: Any = field(default=None, repr=False)
    title: str = field(default="", repr=False)
    markdown: Optional[str] = field(default=None, repr=False)
    status: str = OPENING
    reservation: Optional[Reservation] = None
    parts: list[UsagePart] = field(default_factory=list)
    #: 到目前為止的花費（每次請求照價目表算；結算後換成帳上的數字）
    spent_usd: float = 0.0
    spent_by_format: dict[str, float] = field(default_factory=dict)
    file_ids: list[str] = field(default_factory=list)
    #: 沒做成的格式 → 原因代碼（`REASONS`）
    reasons: dict[str, str] = field(default_factory=dict)
    #: 有交出檔、但停下來時還在改的格式 → 停下來的原因代碼（挑檔時從 `reasons` 搬過來）
    unfinished: dict[str, str] = field(default_factory=dict)
    #: 每種格式最近一次交出檔之後，模型有沒有再開始工具呼叫（還在改）；沒交出過檔的格式不在裡面
    worked_after_file: dict[str, bool] = field(default_factory=dict)
    notices: list[Notice] = field(default_factory=list)
    settled: bool = False
    #: 表上有這一列了（開單時寫進去）
    recorded: bool = False
    #: 交給 `DocumentDesk` 過了（成不成都算）：意外的錯之後不再另外講一次
    desk_called: bool = False
    handed_over: asyncio.Event = field(default_factory=asyncio.Event, repr=False)
    task: Optional[asyncio.Task] = field(default=None, repr=False)
    #: 背景那件已經跑進接取消的那段：之後才取消得到收尾。還沒跑第一步的 task 被取消，連 finally 都不會跑
    started: bool = False
    #: 串被刪了或那一輪取消了：停下來、不交檔
    cancelled_by_owner: bool = False
    #: 開單時的規則與設定，每次付費前比對。權限檢查只留在記憶體，重啟收尾不再叫模型。
    rules: str = field(default="", repr=False)
    config: Optional[ClaudeDocuments] = field(default=None, repr=False)
    authorize: Optional[Authorize] = field(default=None, repr=False)
    #: 回答要跟成品一起送時才有。重啟不還原，交檔處改通知本人。
    on_complete: Optional[PostCompleted] = field(default=None, repr=False)

    async def post_completed(self, delivery: Delivery) -> Any:
        """交檔處只在單一成品完整、仍可交付時貼出回答。先取走回呼，避免送出途中重複交件。"""
        post, self.on_complete = self.on_complete, None
        if (post is None or not self.handed_over.is_set() or self.cancelled_by_owner
                or delivery.failed or delivery.too_big or delivery.interrupted or delivery.unfinished
                or len(delivery.files) != 1):
            return None
        file = delivery.files[0]
        if self.formats != (file.fmt,) or not file.data:
            return None
        return await post(file)

    def stop_codes(self) -> dict[str, str]:
        """寫表的原因代碼：沒做成的與交了做到一半的（重啟後照它分得出是哪一種）。"""
        return {**self.reasons, **self.unfinished}

    def hand_over(self, extra_targets: Sequence[int] = ()) -> None:
        """開單那一輪的回答貼完了（或這一輪結束了）：回答那幾則接在回覆對象最後，放行交檔。只認第一次。"""
        if self.handed_over.is_set():
            return
        for target in extra_targets:
            if target not in self.reply_targets:
                self.reply_targets.append(int(target))
        self.handed_over.set()


class DocumentDesk(Protocol):
    """功能層實作的交檔的地方（乾爹串是 `llm.sponsor.thread_chat.ThreadDocumentDesk`，/askai 高階是
    `commands.askai_documents.AskaiDocumentDesk`）。"""

    async def upload_limit(self, order: DocOrder) -> Optional[int]:
        """單檔上限（位元組）；找不到交檔的地方（串或頻道不在了）回 None。"""
        ...

    async def deliver(self, order: DocOrder, delivery: Delivery) -> bool:
        """貼出去了沒。"""
        ...


# ── 交檔那則與回答小字的字（各功能的交檔處共用） ──

#: 跟錢有關的沒做成原因（`Delivery` 帶的是給人看的話）：公開的交檔那則不寫，只給本人看
MONEY_REASONS = frozenset({REASONS["usd_cap"], REASONS["low_budget"]})
_MB = 1024 * 1024


def delivery_lines(delivery: Delivery, *, too_big_tail: str = "", withhold: Collection[str] = ()) -> list[str]:
    """交檔那則的本文，各一行：做好了哪些、交了但可能沒做完的、沒做成的原因、太大的（大小、上限，`too_big_tail` 接在
    最後：各功能叫人重做的說法不同）。原因在 `withhold` 裡的只寫沒做成、可能沒做完，不寫原因（拿掉的見 `withheld_lines`）。
    什麼都沒有時是「這份沒有交出檔案」；bot 重新啟動、做到一半的回空的。花費、門檻、中斷的那句由交檔處自己加：
    誰看得到不一樣。"""
    lines: list[str] = []
    if delivery.files:
        lines.append("做好了：" + "、".join(doc.name for doc in delivery.files))
    for fmt, reason in delivery.unfinished.items():
        why = "" if reason in withhold else f"（{reason}）"
        lines.append(f"{format_labels([fmt])} 可能沒做完{why}，先附上做到的版本")
    for fmt, reason in delivery.failed.items():
        why = "" if reason in withhold else f"：{reason}"
        lines.append(f"{format_labels([fmt])} 沒做成{why}")
    for fmt, (size, limit) in delivery.too_big.items():
        lines.append(f"{format_labels([fmt])} 太大（{size / _MB:.1f} MB，這裡上限 {limit / _MB:.1f} MB）{too_big_tail}")
    if not lines and not delivery.interrupted:
        lines.append("這份沒有交出檔案")
    return lines


def withheld_lines(delivery: Delivery, withhold: Collection[str]) -> list[str]:
    """`delivery_lines` 因 `withhold` 沒寫出來的原因，各一行（給只有本人看得到的那則）。"""
    lines = [f"{format_labels([fmt])} 可能沒做完：{reason}"
             for fmt, reason in delivery.unfinished.items() if reason in withhold]
    lines += [f"{format_labels([fmt])} 沒做成：{reason}" for fmt, reason in delivery.failed.items() if reason in withhold]
    return lines


def document_note(order: DocOrder) -> str:
    """開單那一輪的回答後面那行小字：哪幾種檔另外貼、大約幾分鐘（照開單時的設定）。"""
    cfg = order.config or document_settings()
    minutes = sum(cfg.formats[fmt].eta_minutes for fmt in order.formats if fmt in cfg.formats)
    return f"{format_labels(order.formats)} 另外貼在下面（大約 {max(minutes, 1)} 分鐘）"


# ── 表 ──

class DocumentStoreError(RuntimeError):
    """做檔單的表讀寫不了。"""


_DOCS = qualified(CLOUD_LLM, "documents")
_DDL = f"""
CREATE TABLE IF NOT EXISTS {_DOCS} (
  order_id       TEXT PRIMARY KEY,
  feature        TEXT NOT NULL,
  user_id        BIGINT,
  ref            TEXT,
  thread_id      BIGINT,
  reply_targets  BIGINT[] NOT NULL DEFAULT '{{}}',
  formats        TEXT[] NOT NULL,
  status         TEXT NOT NULL,
  reasons        JSONB NOT NULL DEFAULT '{{}}'::jsonb,
  reservation_id BIGINT,
  file_ids       TEXT[] NOT NULL DEFAULT '{{}}',
  spent_usd      NUMERIC(12, 6) NOT NULL DEFAULT 0,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS documents_open_idx ON {_DOCS} (status) WHERE status IN ('{MAKING}', '{READY}');
CREATE INDEX IF NOT EXISTS documents_leftover_idx ON {_DOCS} (finished_at) WHERE file_ids <> '{{}}';
"""
_COLUMNS = ("order_id", "feature", "user_id", "ref", "thread_id", "reply_targets", "formats", "status", "reasons",
            "reservation_id", "file_ids", "spent_usd", "created_at", "finished_at")
#: 開單時寫的欄位：沒有內容、沒有標題
_ADD_COLUMNS = ("order_id", "feature", "user_id", "ref", "thread_id", "reply_targets", "formats", "status",
                "reservation_id")
_SQL_ADD = (f"INSERT INTO {_DOCS} ({', '.join(_ADD_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_ADD_COLUMNS))})")
_SQL_SELECT = f"SELECT {', '.join(_COLUMNS)} FROM {_DOCS}"
_SQL_GET = _SQL_SELECT + " WHERE order_id = %s"
_SQL_UNFINISHED = _SQL_SELECT + f" WHERE status IN ('{MAKING}', '{READY}') ORDER BY created_at"
_SQL_LEFTOVERS = _SQL_SELECT + " WHERE file_ids <> '{}' AND finished_at < %s ORDER BY finished_at"
#: 之後能改的欄位
_UPDATABLE = frozenset({"status", "reasons", "spent_usd", "file_ids", "reply_targets"})


@dataclass(frozen=True)
class DocRow:
    """表上的一列（一張單）。"""

    order_id: str
    feature: str
    user_id: Optional[str]
    ref: Optional[str]
    thread_id: Optional[int]
    reply_targets: list[int]
    formats: tuple[str, ...]
    status: str
    reasons: dict[str, str]
    reservation_id: Optional[int]
    file_ids: list[str]
    spent_usd: float
    created_at: Optional[datetime]
    finished_at: Optional[datetime]


_store_errors = db_errors(DocumentStoreError)


class DocumentStore(PgStore):
    """表 `cloud_llm.documents`：每張做檔單一列，給重啟收尾與清殘檔用。不存內容與標題。同步的，呼叫端丟執行緒。

    `thread_id` 欄是交檔的頻道或串（乾爹串是那一串，/askai 是下指令的頻道），重啟收尾照它找交檔的地方；一次一張的鍵
    不在表上。"""

    DDL = _DDL
    SCHEMA = CLOUD_LLM

    @staticmethod
    def _row(row: Sequence[Any]) -> DocRow:
        values = dict(zip(_COLUMNS, row))
        reasons = values["reasons"]
        if isinstance(reasons, str):
            reasons = json.loads(reasons)
        return DocRow(order_id=str(values["order_id"]), feature=str(values["feature"]),
                      user_id=str(values["user_id"]) if values["user_id"] is not None else None,
                      ref=values["ref"], thread_id=int(values["thread_id"]) if values["thread_id"] is not None else None,
                      reply_targets=[int(t) for t in values["reply_targets"] or []],
                      formats=tuple(values["formats"] or ()), status=str(values["status"]),
                      reasons={str(k): str(v) for k, v in (reasons or {}).items()},
                      reservation_id=int(values["reservation_id"]) if values["reservation_id"] is not None else None,
                      file_ids=[str(f) for f in values["file_ids"] or []], spent_usd=float(values["spent_usd"] or 0),
                      created_at=values["created_at"], finished_at=values["finished_at"])

    @_store_errors
    def add(self, order: DocOrder) -> None:
        self._ensure_tables()
        user_id = int(order.charge.user_id) if order.charge.user_id not in (None, "") else None
        reservation_id = order.reservation.id if order.reservation is not None else None
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD, (order.order_id, order.feature, user_id, order.charge.ref, order.thread_id,
                                   [int(t) for t in order.reply_targets], list(order.formats), order.status,
                                   reservation_id))

    @_store_errors
    def update(self, order_id: str, *, finished: bool = False, **fields: Any) -> None:
        """改 `_UPDATABLE` 裡的欄位；`finished` 同時記結束的時刻。"""
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"documents 不能改這些欄位：{sorted(unknown)}")
        assignments, params = [], []
        for column in sorted(fields):
            if column == "reasons":
                assignments.append("reasons = %s::jsonb")
                params.append(json.dumps(fields[column], ensure_ascii=False))
            else:
                assignments.append(f"{column} = %s")
                params.append(list(fields[column]) if isinstance(fields[column], (list, tuple)) else fields[column])
        if finished:
            assignments.append("finished_at = now()")
        if not assignments:
            return
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(f"UPDATE {_DOCS} SET {', '.join(assignments)} WHERE order_id = %s", (*params, order_id))

    @_store_errors
    def get(self, order_id: str) -> Optional[DocRow]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_GET, (order_id,))
            row = cur.fetchone()
        return self._row(row) if row else None

    @_store_errors
    def unfinished(self) -> list[DocRow]:
        """還在做（making）或做好還沒交（ready）的單。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_UNFINISHED)
            return [self._row(row) for row in cur.fetchall()]

    @_store_errors
    def leftovers(self, before: datetime) -> list[DocRow]:
        """`before` 之前就結束、Anthropic 上還有檔沒刪掉的單。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_LEFTOVERS, (before,))
            return [self._row(row) for row in cur.fetchall()]


# ── 開單、做檔、交檔 ──

#: 開單時的回話（給模型看，模型轉告乾爹）
_PAUSED = "做不了：做檔暫停中"
_DENIED = "做不了：無法確認本題的製檔權限"
_BUSY_THREAD = "做不了：正在做另一份，做好再請她做"
_BUSY_SLOTS = "做不了：現在做檔的人多，等一下再請她做"
_NOT_READY = "做不了：做檔服務沒設定好，晚點再試"
_LEDGER_DOWN = "做不了：帳記不進去，晚點再試"
_STORE_DOWN = "做不了：記錄寫不進去，晚點再試"
#: 開單途中或開成時，交檔的串被刪了、那一輪取消了（只有模型看得到：乾爹串那時串已經不在了）
_CANCELLED = "做不了：這一輪取消了"
#: 跟錢有關的拒絕只給本人時，模型拿到的那句（不寫額度：它會照原因講給整個頻道聽）
_MONEY_ELSEWHERE = "做不了：這次做不了，原因已另外告訴他"


class MoneyRefusal(str):
    """開單時跟錢有關的拒絕（額度不夠、剩的不夠做一份）：照樣是給模型的那句話，另外分得出是錢的原因。"""


def _thread_lock(thread_id: Optional[int]) -> str:
    """開單沒給鍵時的鍵：交檔的那一串一次一張。"""
    return f"thread:{thread_id}"


class DocumentOrders:
    """bot 這邊所有的做檔單（一個行程一份）：開單、在背景做、交檔、刪檔、重啟收尾。"""

    def __init__(self, *, store: Optional[DocumentStore] = None, ledger: Optional[ClaudeLedger] = None,
                 session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
                 settings: Callable[[], ClaudeDocuments] = document_settings,
                 prices: Callable[[], Mapping[str, ClaudeModelPrice]] = _real_prices,
                 rules: Callable[[], str] = _read_rules,
                 switch: Callable[[], switches.Switches] = switches.current,
                 hermes_settings: Optional[HermesSettings] = None,
                 claude_settings: Optional[ClaudeSettings] = None,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        #: store、ledger、session_factory 測試換成假的；settings、prices、rules、switch 每次用到都叫（熱讀）；clock、sleep
        #: 是期限與等交檔用的時間（測試換成假時鐘）；now 是牆上的時間（清殘檔、檔名的日期）
        self._store = store
        self._ledger = ledger
        self._session_factory = session_factory
        self.settings = settings
        self._prices = prices
        self._rules = rules
        self._switch = switch
        self._hermes = hermes_settings
        self._claude = claude_settings
        self._clock = clock
        self._sleep = sleep
        self._now = now
        self._orders: dict[str, DocOrder] = {}
        #: 這個行程開過的每張單：重啟收尾只收別的行程留下的（自己的單交完才從 `_orders` 拿掉，讀表的快照可能比最後那次
        #: 寫表早）
        self._mine: set[str] = set()
        self._desks: dict[str, DocumentDesk] = {}
        #: 這個行程收完、最後那次寫表沒寫進去的單 → 要寫的欄位：重啟收尾照表做，不補寫會被當成做到一半、再講一次
        self._unrecorded: dict[str, dict[str, Any]] = {}
        #: 重啟收尾一次只跑一個（啟動時那次與每小時清理撞在一起時，同一張單會交兩次）
        self._recovering = asyncio.Lock()

    # 正式的資源第一次用到才建：測試不會碰到正式的表、帳與金鑰
    @property
    def store(self) -> DocumentStore:
        if self._store is None:
            self._store = DocumentStore()
        return self._store

    @property
    def ledger(self) -> ClaudeLedger:
        return self._ledger or get_ledger()

    @property
    def hermes(self) -> HermesSettings:
        if self._hermes is None:
            self._hermes = HermesSettings()
        return self._hermes

    def _api_key(self) -> str:
        if self._claude is None:
            self._claude = ClaudeSettings()
        return self._claude.sponsor_api_key

    def _session(self) -> aiohttp.ClientSession:
        if self._session_factory is not None:
            return self._session_factory()
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=15, sock_read=self.hermes.relay_read_timeout_seconds)
        return aiohttp.ClientSession(timeout=timeout)

    def _headers(self, cfg: ClaudeDocuments) -> dict[str, str]:
        headers = {"x-api-key": self._api_key(), "anthropic-version": cfg.api_version}
        if cfg.betas:
            headers["anthropic-beta"] = ",".join(cfg.betas)
        return headers

    def _files(self, session: aiohttp.ClientSession, cfg: ClaudeDocuments) -> ClaudeFiles:
        return ClaudeFiles(session, upstream=self.hermes.relay_upstream, headers=self._headers(cfg))

    # ── 登記 ──

    def set_desk(self, feature: str, desk: DocumentDesk) -> None:
        self._desks[feature] = desk

    def holding(self, lock: str) -> Optional[DocOrder]:
        """佔著這把鍵、還沒交完的那張（開單中、做檔中、等交檔）。"""
        return next((order for order in self._orders.values() if order.lock == lock), None)

    def active(self, thread_id: int) -> Optional[DocOrder]:
        """這串的鍵佔著的那張（開單沒給鍵的照交檔的串鎖，乾爹串就是這樣）。"""
        return self.holding(_thread_lock(thread_id))

    def busy(self, feature: str) -> int:
        """這個功能正在做的張數（開單中、做檔中；做好等交檔的不算）。"""
        return sum(1 for order in self._orders.values() if order.feature == feature and order.status in (OPENING, MAKING))

    def _forget(self, order: DocOrder) -> None:
        if self._orders.get(order.order_id) is order:
            del self._orders[order.order_id]

    # ── 開單 ──

    def setup_problems(self, cfg: ClaudeDocuments, formats: Sequence[str] = ()) -> list[str]:
        """做檔的設定缺了什麼（給群主看的句子，空的＝齊了）。`formats` 是這張單要的格式，沒給查每個功能開放的格式合起來
        （乾爹串、/askai 高階）。狀態面板重測「沒設定好」那一把也用它。"""
        formats = tuple(formats) or tuple(dict.fromkeys(fmt for feature in _FEATURE_SWITCHES
                                                        for fmt in cfg.open_formats(feature)))
        missing = []
        if any(fmt not in cfg.formats for fmt in formats):
            missing.append(f"格式 {list(formats)} 沒有上限設定")
        if cfg.model not in self._prices():
            missing.append(f"模型 {cfg.model} 不在 claude.models")
        if not self._api_key():
            missing.append("乾爹工作區沒有金鑰")
        if not self._rules():
            missing.append(f"規則檔是空的或讀不到（{RULES_PATH}）")
        return missing

    def _refusal(self, feature: str, lock: str, formats: Sequence[str], cfg: ClaudeDocuments) -> Optional[str]:
        """開單前同步就查得完的：開關、這把鍵、位子、設定。"""
        if _switches_closed(feature, self._switch()):
            return _PAUSED
        if self.holding(lock) is not None:
            return _BUSY_THREAD
        if self.busy(feature) >= cfg.slots:
            return _BUSY_SLOTS
        missing = self.setup_problems(cfg, formats)
        if missing:
            owner_alerts.emit(ALERT_KIND, "doc_setup", "Claude 做檔沒設定好，不開單：" + "；".join(missing))
            return _NOT_READY
        # 設定齊了：群主改好之後的第一張單把警報解除（不必等他按重測）
        owner_alerts.resolve(ALERT_KIND, "doc_setup")
        return None

    async def open(self, *, feature: str, charge: Charge, thread_id: int, formats: Sequence[str], title: str,
                   markdown: str, reply_targets: Sequence[int], authorize: Authorize, keep_usd: float = 0.0,
                   lock: Optional[str] = None, origin: Any = None) -> Union[DocOrder, str]:
        """開一張單：成了回 `DocOrder`（已經在背景做），沒開成回給模型的一句話。開成之後不再 await：被取消時不會留下
        開了一半的單。`thread_id` 是交檔的頻道或串；`lock` 是一次一張的鍵，沒給照交檔的串鎖（一串一張）。
        `keep_usd`：預扣時替同一輪接著要送的請求留的錢（開單那一輪的回答也記在同一位乾爹身上）。`origin`：原樣放在單上
        給交檔處用（/askai 是那次互動），不寫表。"""
        if (charge.workspace != SPONSOR or charge.provider != "claude" or charge.feature != DOCUMENT_FEATURE
                or not charge.user_id or not await authorize()):
            return _DENIED
        cfg = self.settings().model_copy(deep=True)
        formats = tuple(dict.fromkeys(formats))
        if not formats:
            return f"做不了：只能做 {format_labels(FORMATS)}"
        lock = lock or _thread_lock(thread_id)
        refusal = self._refusal(feature, lock, formats, cfg)
        if refusal is not None:
            return refusal
        if any(fmt not in cfg.open_formats(feature) for fmt in formats):
            return _DENIED
        order = DocOrder(order_id=f"doc-{uuid.uuid4()}", feature=feature, charge=charge, thread_id=thread_id,
                         formats=formats, reply_targets=[int(t) for t in reply_targets], lock=lock, origin=origin,
                         title=title or "", markdown=markdown, rules=self._rules(), config=cfg, authorize=authorize)
        # 先佔這把鍵與位子：預扣要等資料庫，同一把鍵同時叫兩次時第二張在這裡就被擋下
        self._orders[order.order_id] = order
        self._mine.add(order.order_id)
        opening = asyncio.ensure_future(self._open_steps(order, cfg, keep_usd))
        try:
            refusal = await asyncio.shield(opening)
        except asyncio.CancelledError:
            # 預扣與寫表已經交給資料庫的執行緒，取消攔不住：讓它做完，再把開好的單收回來
            spawn(self._undo_open(opening, order), name="Claude 做檔撤單")
            raise
        finally:
            if opening.done() and not opening.cancelled() and opening.exception() is not None:
                # 開單那幾步出了意外的錯（往外丟給工具的邊界）：預扣可能已經記了，撤掉，這把鍵也不再佔著
                spawn(self._undo_open(opening, order), name="Claude 做檔撤單")
        if refusal is not None:
            self._forget(order)
            return refusal
        if order.cancelled_by_owner:
            spawn(self._undo_open(opening, order), name="Claude 做檔撤單")
            return _CANCELLED
        order.task = spawn(self._run(order), name="Claude 做檔")
        logger.info("Claude 做檔開單 %s（%s）：%s，%d 字，預扣 $%.2f", order.order_id, feature, ",".join(formats),
                    len(markdown), order.reservation.estimate_usd if order.reservation else 0.0)
        return order

    def _minimum(self, order: DocOrder, cfg: ClaudeDocuments, price: ClaudeModelPrice) -> float:
        """開單最少要剩多少：`min_start_usd`，或第一種格式第一次請求送得出去要的（`request_floor_usd`），取大的。"""
        fmt = order.formats[0]
        body = document_body(fmt, order.markdown or "", rules=order.rules, cfg=cfg, max_tokens=cfg.formats[fmt].max_tokens)
        return max(cfg.min_start_usd, request_floor_usd(input_tokens(body), cfg, price))

    async def _open_steps(self, order: DocOrder, cfg: ClaudeDocuments, keep_usd: float = 0.0) -> Optional[str]:
        """預扣、寫表；成了回 None，沒成回給模型的話（已經撤銷預扣）。"""
        wanted = sum(cfg.formats[fmt].cap_usd for fmt in order.formats)
        price = self._prices().get(cfg.model)
        if price is None:
            return _NOT_READY
        prices = {cfg.model: price.model_copy()}
        minimum = self._minimum(order, cfg, price)
        try:
            reserved = await self.ledger.areserve_up_to(order.charge, wanted, minimum, keep_usd)
            order.reservation = replace(reserved, claude_document_price=prices)
        except QuotaExceeded as exc:
            logger.info("Claude 做檔不開單：%s（最少 $%.2f、留 $%.2f）", exc.describe(), minimum, keep_usd)
            if keep_usd > 0:
                return MoneyRefusal(f"做不了：額度不夠（剩 ${exc.remaining:.2f}；做一份最少要 ${minimum:.2f}，"
                                    f"還要留 ${keep_usd:.2f} 給這次的回答）")
            return MoneyRefusal(f"做不了：額度不夠（剩 ${exc.remaining:.2f}），做一份最少要 ${minimum:.2f}")
        except LedgerError as exc:
            logger.warning("Claude 做檔預扣失敗：%s", exc)
            owner_alerts.emit(ALERT_KIND, "doc_ledger", f"Claude 做檔記不進用量帳，沒有開單：{exc}")
            return _LEDGER_DOWN
        owner_alerts.resolve(ALERT_KIND, "doc_ledger")
        # 表上的狀態直接寫做檔中：寫進去之後就照它收尾（bot 這時候重啟，重啟後照預扣額結算）
        order.status = MAKING
        try:
            await asyncio.to_thread(self.store.add, order)
        except DocumentStoreError as exc:
            order.status = OPENING
            logger.warning("Claude 做檔寫不進表：%s", exc)
            owner_alerts.emit(ALERT_KIND, "doc_store", f"Claude 做檔的表寫不進去，沒有開單：{exc}")
            await self._release(order)
            return _STORE_DOWN
        owner_alerts.resolve(ALERT_KIND, "doc_store")
        order.recorded = True
        return None

    async def _undo_open(self, opening: asyncio.Future, order: DocOrder) -> None:
        """開單途中被取消、出了意外的錯，或串剛好被刪：等開單那幾步做完，預扣記了就撤銷、表上有就記取消。"""
        await asyncio.wait({opening})
        self._forget(order)
        await self._release(order)
        if order.recorded:
            order.status = CANCELLED
            if not await self._write(order, status=CANCELLED, finished=True):
                # 表上還是做檔中：這個行程之後再補寫，不然下一次重啟收尾會照預扣額結算一張撤掉的單
                self._unrecorded[order.order_id] = dict(status=CANCELLED)

    async def _release(self, order: DocOrder) -> None:
        """撤銷這張單的預扣（沒預扣或已經結過就不做）。撤銷交給資料庫的執行緒之後就不怕取消：被取消也等它做完再往外丟，
        不然排在執行緒後面的那次會跟著被取消、預扣一直掛著。"""
        if order.reservation is None or order.settled:
            return
        order.settled = True
        job = asyncio.ensure_future(self.ledger.arelease(order.reservation))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            await asyncio.wait({job})
            self._note_release(order, job)
            raise
        except LedgerError:
            pass
        self._note_release(order, job)

    @staticmethod
    def _note_release(order: DocOrder, job: asyncio.Future) -> None:
        if job.cancelled():
            return
        exc = job.exception()
        if isinstance(exc, LedgerError):
            logger.warning("Claude 做檔撤銷不了預扣 %s：%s", order.order_id, exc)
        elif exc is not None:
            logger.error("Claude 做檔撤銷預扣 %s 出錯：%s", order.order_id, type(exc).__name__)

    async def _write(self, order: DocOrder, *, finished: bool = False, **fields: Any) -> bool:
        """寫表；寫不進去只記一行、回 False（中途的更新少一次，頂多晚一點刪檔）。"""
        try:
            await asyncio.to_thread(self.store.update, order.order_id, finished=finished, **fields)
        except DocumentStoreError as exc:
            logger.warning("Claude 做檔寫不進表 %s：%s", order.order_id, exc)
            return False
        return True

    # ── 做檔（背景） ──

    async def _run(self, order: DocOrder) -> None:
        cfg = order.config or self.settings()
        saver = spawn(self._save_targets(order), name="Claude 做檔記回覆對象")
        try:
            async with self._session() as session:
                files = self._files(session, cfg)
                try:
                    # 設旗標與看取消之間不能有 await：在這之前被要求取消的單 task 沒被取消（見 `cancel_order`），在這裡收
                    order.started = True
                    if order.cancelled_by_owner:
                        await self._close_out(files, order, CANCELLED)
                        logger.info("Claude 做檔 %s：還沒開始做就取消了", order.order_id)
                        return
                    status = await self._produce(session, files, order, cfg)
                except asyncio.CancelledError:
                    if not order.cancelled_by_owner:
                        raise   # 停機：不收尾，表上留著 making，重啟後照預扣額結算、在交檔的地方講一聲
                    await self._close_out(files, order, CANCELLED)
                    logger.info("Claude 做檔 %s：取消了（串被刪了或那一輪取消了），花了 $%.4f", order.order_id,
                                order.spent_usd)
                    raise
                except Exception as exc:   # 邊界：一張做檔單；意外的錯也要結算、刪檔、跟乾爹講一聲
                    logger.exception("Claude 做檔 %s 出錯：%s", order.order_id, type(exc).__name__)
                    status = UNDELIVERED
                    shutdown = False
                    try:
                        await self._settle(order)
                        if not order.desk_called:
                            order.reasons = {fmt: "error" for fmt in order.formats}
                            # 跟交檔同一條規矩：先講的話，那句會貼在回答前面，或那時還沒有回答可以掛
                            await self._hold(order, cfg)
                            await self._deliver_failure(order)
                    except asyncio.CancelledError:
                        if order.cancelled_by_owner:
                            status = CANCELLED
                            logger.info("Claude 做檔 %s：出錯後取消了（串被刪了或那一輪取消了），花了 $%.4f",
                                        order.order_id, order.spent_usd)
                        else:
                            # 停機：還沒交給交檔處的（多半在等回答）收尾會記成收完、重啟後就沒人講這份了，表上留著 making
                            # 給重啟後收尾；已經交給交檔處的照樣收完，不然重啟後在同一個地方再講一次中斷
                            shutdown = not order.desk_called
                        raise
                    finally:
                        if not shutdown:
                            await self._close_out(files, order, status)
                else:
                    await self._close_out(files, order, status)
        finally:
            saver.cancel()
            self._forget(order)

    async def _save_targets(self, order: DocOrder) -> None:
        """放行交檔（開單那一輪的回答貼好）就把回覆對象寫進表一次，寫不進去只記一行。檔還在做時 bot 重啟，表上只有開單時
        的回覆對象，重啟後收尾那句回覆不到回答底下（開單時還沒有回覆對象的，只能不帶回覆貼）。單收完時由 `_run` 取消。"""
        await order.handed_over.wait()
        await self._write(order, reply_targets=order.reply_targets)

    async def _produce(self, session: aiohttp.ClientSession, files: ClaudeFiles, order: DocOrder,
                       cfg: ClaudeDocuments) -> str:
        """做每種格式、結算、挑檔、等那一輪的回答貼完、交檔；回最後的狀態（交了／沒交成）。刪檔與寫表在 `_close_out`。"""
        for fmt in order.formats:
            await self._make_format(session, order, fmt, cfg)
            if order.reasons.get(fmt) == "revoked":
                order.reasons = {name: "revoked" for name in order.formats}
                order.markdown = None  # 乾爹串平常會在沒有成品時附原稿，授權失效也不能交原稿。
                break
        await self._settle(order)
        chosen = await self._pick(files, order)
        order.status = READY
        await self._write(order, status=READY, reasons=order.stop_codes(), spent_usd=order.spent_usd)
        await self._hold(order, cfg)
        await self._write(order, reply_targets=order.reply_targets)
        delivered = await self._deliver(files, order, chosen)
        return DELIVERED if delivered else UNDELIVERED

    async def _can_send(self, order: DocOrder, cfg: ClaudeDocuments, price: ClaudeModelPrice) -> bool:
        """預扣與每次續作之間都可能失去資格。先等入口查完身分，再核對此刻的製檔設定。"""
        try:
            return (order.authorize is not None and await order.authorize()
                    and not _switches_closed(order.feature, self._switch())
                    and self.settings() == cfg and self._prices().get(cfg.model) == price
                    and bool(self._api_key()) and self._rules() == order.rules)
        except Exception as exc:  # 邊界：查不到資格就停，已發送的部分仍須結算。
            logger.warning("Claude 做檔 %s 無法重查授權：%s", order.order_id, type(exc).__name__)
            return False

    async def _make_format(self, session: aiohttp.ClientSession, order: DocOrder, fmt: str,
                           cfg: ClaudeDocuments) -> None:
        """做一種格式：第一次送出，遇到 pause_turn 就把回應原樣接在後面、帶同一個容器再送，直到結束或碰到上限。沒做完
        的原因記在 `order.reasons[fmt]`；用量收進 `order.parts`（整張單最後結算一次）。"""
        spec = cfg.formats[fmt]
        deadline = self._clock() + spec.max_seconds
        body = document_body(fmt, order.markdown or "", rules=order.rules, cfg=cfg, max_tokens=spec.max_tokens)
        skills = body["container"]["skills"]
        steps = 0
        prices = (order.reservation.claude_document_price if order.reservation else None) or {}
        price = prices.get(cfg.model)
        for _ in range(cfg.max_requests):
            if price is None or not await self._can_send(order, cfg, price):
                order.reasons[fmt] = "revoked"
                return
            if steps >= cfg.max_steps:
                order.reasons[fmt] = "step_cap"
                return
            seconds_left = deadline - self._clock()
            if seconds_left < _MIN_REQUEST_SECONDS:
                order.reasons[fmt] = "timeout"
                return
            reserved = order.reservation.estimate_usd if order.reservation else 0.0
            cap_left = spec.cap_usd - order.spent_by_format.get(fmt, 0.0)
            reserve_left = reserved - order.spent_usd
            left = min(cap_left, reserve_left)
            # 錢不夠時講清楚是哪一種：這份的上限，還是乾爹剩的額度（預扣照剩的扣、比上限合計少）
            wanted = sum(cfg.formats[f].cap_usd for f in order.formats if f in cfg.formats)
            money = "low_budget" if reserved < wanted and reserve_left < cap_left else "usd_cap"
            tokens_in = input_tokens(body)
            affordable = affordable_output(left, tokens_in, cfg, price)
            max_tokens = spec.max_tokens if affordable is None else min(spec.max_tokens, affordable)
            if max_tokens < cfg.min_output_tokens:
                order.reasons[fmt] = money
                return
            body["max_tokens"] = max_tokens
            stream, reason = await self._send(
                session, order, fmt, body, cfg=cfg, prices=prices, seconds_left=seconds_left,
                steps_left=cfg.max_steps - steps, usd_left=left, tokens_in=tokens_in)
            steps += stream.server_tools
            if reason is not None:
                order.reasons[fmt] = money if reason == "usd_cap" else reason
                return
            if stream.stop_reason == "max_tokens":
                # 輸出上限照剩的錢夾過時寫不完是錢的事，不是內容太長
                order.reasons[fmt] = money if max_tokens < spec.max_tokens else "too_long"
                return
            if stream.stop_reason == "refusal":
                order.reasons[fmt] = "refused"
                return
            if stream.stop_reason != "pause_turn":
                return
            container_id = stream.container_id()
            if not container_id:
                order.reasons[fmt] = "upstream"
                return
            # 原樣接回去、不加「繼續」：伺服器看到結尾的工具呼叫就會接著跑；帶同一個容器，前面做到一半的檔才還在
            body["messages"].append({"role": "assistant", "content": stream.content()})
            body["container"] = {"id": container_id, "skills": skills}
        order.reasons[fmt] = "step_cap"

    async def _send(self, session: aiohttp.ClientSession, order: DocOrder, fmt: str, body: dict[str, Any], *,
                    cfg: ClaudeDocuments, prices: Mapping[str, ClaudeModelPrice], seconds_left: float,
                    steps_left: int, usd_left: float, tokens_in: int) -> tuple[StreamedMessage, Optional[str]]:
        """送一次請求、讀完串流；回接回來的回應與沒做完的原因（正常結束是 None）。這次的用量（有的話）收進 `order.parts`，
        新出現的檔案編號立刻寫表：被取消、出錯也一樣，不然錢沒記到、檔刪不到。"""
        model = str(body["model"])

        def cost_so_far(partial: StreamedMessage) -> float:
            # 跟中斷時的結算同一套估法：照請求的模型算（價目表上一定有）
            return cost_usd([interrupted_usage(partial, body, model)[0]], prices)

        stream = StreamedMessage(steps_left, cost_so_far=cost_so_far, usd_left=usd_left, render_guard=True)
        url = self.hermes.relay_upstream.rstrip("/") + "/v1/messages"
        timeout = aiohttp.ClientTimeout(total=seconds_left, sock_connect=15,
                                        sock_read=self.hermes.relay_read_timeout_seconds)
        headers = {**self._headers(cfg), "content-type": "application/json"}
        reached = False
        broken = False
        reason: Optional[str] = None
        try:
            async with session.post(url, json=body, headers=headers, timeout=timeout) as resp:
                if resp.status >= 400:
                    data = await _read_capped(resp)
                    kind = note_upstream_error(resp.status, data, SPONSOR, via="Claude 做檔的請求")
                    logger.warning("Claude 做檔 %s（%s）上游回錯：HTTP %d %s：%s", order.order_id, fmt, resp.status, kind,
                                   _error_text(data))
                    if kind == "credit":
                        await self.ledger.anote_credit_out()
                    return stream, "upstream"
                reached = True
                async for chunk in resp.content.iter_any():
                    stream.feed(chunk)
                    if stream.aborted:
                        break
                if stream.aborted:
                    # 不讀完就關：再讀下去伺服器那邊會把這一步跑完、接著跑下一步
                    resp.close()
            note_claude_outcome()
        except asyncio.TimeoutError:
            broken, reason = True, "timeout"
        except aiohttp.ClientError as exc:
            broken, reason = True, "connection"
            logger.warning("Claude 做檔 %s（%s）連線斷了：%s", order.order_id, fmt, type(exc).__name__)
        finally:
            self._collect(order, fmt, stream, body, model, prices, reached=reached, broken=broken, tokens_in=tokens_in,
                          usd_left=usd_left)
            self._track_work(order, fmt, stream)
            new_ids = [fid for fid in file_ids_in(stream.content()) if fid not in order.file_ids]
            if new_ids:
                order.file_ids.extend(new_ids)
                await self._write(order, file_ids=order.file_ids)
        if reason is None and stream.aborted:
            reason = stream.aborted
            logger.warning("Claude 做檔 %s（%s）提早停：%s%s", order.order_id, fmt, stream.aborted,
                           f"（{stream.render_reason}）" if stream.render_reason else "")
        elif reason is None and stream.error is not None:
            reason = "upstream"
            logger.warning("Claude 做檔 %s（%s）串流裡回錯：%s", order.order_id, fmt, str(stream.error)[:200])
        elif reason is None and not stream.finished:
            reason = "connection"
        if stream.problems:
            logger.info("Claude 做檔 %s（%s）串流裡有讀不懂的：%s", order.order_id, fmt, stream.problems[:5])
        logger.info("Claude 做檔 %s（%s）一次請求：%s，工具 %s，檔 %d 個", order.order_id, fmt,
                    stream.stop_reason or reason, tool_calls_in(stream.content()), len(file_ids_in(stream.content())))
        return stream, reason

    def _collect(self, order: DocOrder, fmt: str, stream: StreamedMessage, body: Mapping[str, Any], model: str,
                 prices: Mapping[str, ClaudeModelPrice], *,
                 reached: bool, broken: bool, tokens_in: int, usd_left: float) -> None:
        """這次請求的用量收進單上：有最後的用量照它；只有開頭的用量（被守門關掉、中途斷線）照偏高的估計；送到了、回應也
        結束了卻一點用量都沒有，照輸入的估計；沒送到（HTTP 錯誤、連不上）或斷線前什麼都沒收到不算。估計的最多記到這次
        能花的 `usd_left`（`capped_part`）：守門在估計剛超過它時就關了連線，整張單的結算才不會超過預扣。"""
        answered = str(stream.message.get("model") or "")
        priced = answered if answered in prices else model
        if stream.usage and stream.final_usage and not stream.aborted:
            part: Optional[UsagePart] = part_from_usage(priced, stream.usage)
        elif stream.start_usage:
            part = capped_part(interrupted_usage(stream, body, model)[0], usd_left, prices)
        elif reached and not broken:
            part = capped_part(UsagePart(model, input_tokens=tokens_in), usd_left, prices)
        else:
            part = None
        if part is None:
            return
        order.parts.append(part)
        try:
            cost = cost_usd([part], prices)
        except UnknownModelPrice:
            cost = 0.0
        order.spent_usd = round(order.spent_usd + cost, 6)
        order.spent_by_format[fmt] = round(order.spent_by_format.get(fmt, 0.0) + cost, 6)

    @staticmethod
    def _track_work(order: DocOrder, fmt: str, stream: StreamedMessage) -> None:
        """記下這種格式交出檔之後模型有沒有再開始工具呼叫（還在改）：停下來時交的那份可能是改到一半的舊版。只寫說明字的
        不算（它在收尾）。被步數上限擋下的那個工具呼叫沒收進回應，但它已經開始動手了。"""
        for block in stream.content():
            if file_ids_in([block]):
                order.worked_after_file[fmt] = False
            elif block.get("type") == "server_tool_use" and fmt in order.worked_after_file:
                order.worked_after_file[fmt] = True
        if stream.aborted == "step_cap" and fmt in order.worked_after_file:
            order.worked_after_file[fmt] = True

    async def _settle(self, order: DocOrder) -> None:
        """整張單結算一次：有用量照實際，沒有就撤銷預扣。帳寫不進去通知群主，花費照價目表自己算給乾爹看。
        結算交給資料庫的執行緒之後就不怕取消（刪串的取消剛好撞上）：等它真的結束、照結果記下再往外丟。不等的話，已經
        結成的那筆收尾時會再結一次（帳說那筆不在了，群主收到假警報）；排在執行緒後面還沒跑的那次會跟著被取消。"""
        if order.settled or order.reservation is None:
            order.settled = True
            return
        if not order.parts:
            await self._release(order)
            order.spent_usd = 0.0
            return
        job = asyncio.ensure_future(self.ledger.asettle(order.reservation, list(order.parts)))
        try:
            await asyncio.shield(job)
        except asyncio.CancelledError:
            await asyncio.wait({job})
            self._note_settled(order, job)
            raise
        except LedgerError:
            pass
        self._note_settled(order, job)

    def _note_settled(self, order: DocOrder, job: asyncio.Future) -> None:
        """結算做完了（成或不成）：記下帳上的花費與門檻；帳寫不進去通知群主。不是帳的錯（程式錯）不算結過，收尾時再結。"""
        exc = None if job.cancelled() else job.exception()
        if job.cancelled() or (exc is not None and not isinstance(exc, LedgerError)):
            logger.error("Claude 做檔 %s 結算出錯：%s", order.order_id,
                         "取消" if job.cancelled() else type(exc).__name__)
            return
        if exc is None:
            settled = job.result()
            order.spent_usd = settled.cost_usd
            order.notices = list(settled.notices)
            owner_alerts.resolve(ALERT_KIND, "doc_ledger")
        else:
            logger.warning("Claude 做檔 %s 結算不了：%s", order.order_id, exc)
            owner_alerts.emit(ALERT_KIND, "doc_ledger",
                              f"Claude 做檔結算不了，這份的花費（約 ${order.spent_usd:.2f}）沒記到用量帳：{exc}")
        order.settled = True
        logger.info("Claude 做檔 %s 結算：$%.4f（%d 次請求）", order.order_id, order.spent_usd, len(order.parts))

    async def _pick(self, files: ClaudeFiles, order: DocOrder) -> dict[str, tuple[str, dict[str, Any]]]:
        """照檔案資訊挑檔：副檔名要是單上的格式，每種格式照建立時間留最後一個（其他照樣會刪）。回格式 →（編號, 資訊）；
        沒檔又沒原因的記 `no_file`。有檔的格式拿掉沒做成的原因；但停下來時模型還在改（交出檔之後又開始工具呼叫，
        `worked_after_file`）的，原因搬到 `unfinished`，交檔時講這份可能沒做完。想把頁面轉成圖檢查的那次（`render_guard`）
        檔已經交了，算做完；重啟後收的單不知道有沒有在改，表上留著原因的照沒做完講（做完的那時候就拿掉了）。"""
        chosen: dict[str, tuple[str, dict[str, Any]]] = {}
        if "revoked" in order.reasons.values():
            return chosen  # 中途已經存好的檔只做清理，重啟補交也一樣。
        for file_id in order.file_ids:
            try:
                meta = await files.metadata(file_id)
            except FILE_ERRORS as exc:
                logger.warning("Claude 做檔 %s：讀不到檔案 %s 的資訊：%s", order.order_id, file_id, type(exc).__name__)
                continue
            name = posixpath.basename(str(meta.get("filename") or ""))
            fmt = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if fmt not in order.formats:
                continue
            best = chosen.get(fmt)
            if best is None or _created(meta) >= _created(best[1]):
                chosen[fmt] = (file_id, meta)
        for fmt in order.formats:
            if fmt not in chosen:
                order.reasons.setdefault(fmt, "no_file")
                continue
            code = order.reasons.pop(fmt, None) or order.unfinished.pop(fmt, None)
            if code not in (None, *_DONE_ANYWAY) and order.worked_after_file.get(fmt, True):
                order.unfinished[fmt] = code
        return chosen

    async def _hold(self, order: DocOrder, cfg: ClaudeDocuments) -> None:
        """等開單那一輪的回答貼完（交檔要回覆在回答後面），最多 `hold_max_seconds`，過了照樣交。"""
        if order.handed_over.is_set():
            return
        waiter = asyncio.ensure_future(order.handed_over.wait())
        sleeper = asyncio.ensure_future(self._sleep(cfg.hold_max_seconds))
        try:
            await asyncio.wait({waiter, sleeper}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            waiter.cancel()
            sleeper.cancel()
        if not order.handed_over.is_set():
            logger.warning("Claude 做檔 %s：等開單那一輪的回答等了 %g 秒還沒貼完，照樣交檔", order.order_id,
                           cfg.hold_max_seconds)

    async def _deliver(self, files: ClaudeFiles, order: DocOrder,
                       chosen: Mapping[str, tuple[str, Mapping[str, Any]]]) -> bool:
        """下載挑中的檔、交給那個功能的 `DocumentDesk`；回貼出去了沒。下載前先問上傳上限，太大的不下載。"""
        desk = self._desks.get(order.feature)
        if desk is None:
            logger.warning("Claude 做檔 %s：功能 %s 沒有交檔的地方，不交", order.order_id, order.feature)
            return False
        limit = await desk.upload_limit(order)
        if limit is None:
            logger.info("Claude 做檔 %s：交檔的地方不在了，不交", order.order_id)
            return False
        name = safe_title(order.title, self._now().astimezone(APP_TZ).date())
        docs: list[DocFile] = []
        failed = {fmt: REASONS.get(code, code) for fmt, code in order.reasons.items()}
        too_big: dict[str, tuple[int, int]] = {}
        for fmt in order.formats:
            if fmt not in chosen:
                continue
            file_id, meta = chosen[fmt]
            size = meta.get("size_bytes")
            if meta.get("downloadable") is False:
                failed[fmt] = REASONS["download"]
                continue
            if isinstance(size, int) and not isinstance(size, bool) and size > limit:
                too_big[fmt] = (size, limit)
                continue
            try:
                data = await files.download(file_id, limit)
            except FileTooBig as exc:
                too_big[fmt] = (exc.size, limit)
                continue
            except FILE_ERRORS as exc:
                logger.warning("Claude 做檔 %s：下載 %s 失敗：%s", order.order_id, file_id, type(exc).__name__)
                failed[fmt] = REASONS["download"]
                continue
            if fmt == "xlsx" and not await asyncio.to_thread(office_document.valid, data, fmt):
                failed[fmt] = "Excel 未通過檢查，請使用有資料的靜態工作表，不含公式、巨集或外部連結"
                continue
            docs.append(DocFile(fmt, f"{name}.{fmt}", data))
        draft = DocFile("md", f"{name}.md", order.markdown.encode("utf-8")) if order.markdown is not None else None
        made = {doc.fmt for doc in docs}
        unfinished = {fmt: REASONS.get(code, code) for fmt, code in order.unfinished.items() if fmt in made}
        delivery = Delivery(files=docs, failed=failed, too_big=too_big, draft=draft, cost_usd=order.spent_usd,
                            notices=list(order.notices), unfinished=unfinished)
        order.desk_called = True
        delivered = await desk.deliver(order, delivery)
        logger.info("Claude 做檔 %s 交檔：%s，檔 %d 個，沒做成 %s，太大 %s，花 $%.4f", order.order_id,
                    "貼出去了" if delivered else "沒貼成", len(docs), sorted(failed), sorted(too_big), order.spent_usd)
        return delivered

    async def _deliver_failure(self, order: DocOrder) -> None:
        """意外的錯：跟乾爹講這份沒做成、花了多少，附原稿（原稿只在記憶體，這時候不給就沒了）。"""
        desk = self._desks.get(order.feature)
        if desk is None:
            return
        name = safe_title(order.title, self._now().astimezone(APP_TZ).date())
        draft = DocFile("md", f"{name}.md", order.markdown.encode("utf-8")) if order.markdown is not None else None
        failed = {fmt: REASONS["error"] for fmt in order.formats}
        order.desk_called = True
        await desk.deliver(order, Delivery(files=[], failed=failed, too_big={}, draft=draft, cost_usd=order.spent_usd,
                                           notices=list(order.notices)))

    async def _close_out(self, files: ClaudeFiles, order: DocOrder, status: str) -> None:
        """收尾：還沒結算就結算（或撤銷）、刪掉這張單在 Anthropic 上的每個檔、寫表、丟掉內容。不論交成沒有都走這裡。"""
        await self._settle(order)
        order.file_ids = await self._delete_files(files, order.file_ids, order.order_id)
        order.status = status
        order.markdown = None
        order.authorize = None
        order.title = ""
        final = dict(status=status, reasons=order.stop_codes(), spent_usd=order.spent_usd, file_ids=list(order.file_ids))
        if not await self._write(order, finished=True, **final):
            self._unrecorded[order.order_id] = final

    async def _delete_files(self, files: ClaudeFiles, file_ids: Sequence[str], order_id: str) -> list[str]:
        """刪掉每個編號；回刪不掉的（留在表上，清殘檔時再刪）。格式不對的編號不送刪除、直接拿掉：再試也送不出去。"""
        remaining = []
        for file_id in file_ids:
            if not _FILE_ID.match(file_id or ""):
                logger.warning("Claude 做檔 %s：檔案編號的格式不對，沒送刪除", order_id)
                continue
            try:
                if not await files.delete(file_id):
                    remaining.append(file_id)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning("Claude 做檔 %s：刪 %s 時連線出錯：%s", order_id, file_id, type(exc).__name__)
                remaining.append(file_id)
        return remaining

    # ── 刪串、重啟收尾、清殘檔 ──

    async def cancel_order(self, order: DocOrder) -> bool:
        """停下一張單：關上游、照已收的用量結算（沒有就撤銷）、刪檔、不交檔、記取消；等它收完。已經交給交檔的地方的不打斷，
        等它交完、收完。回這次是不是把它停在交檔之前（叫的時候還沒收完、收完時還沒交給交檔的地方）：已經交過、自己收完的
        回 False，呼叫端不必再講一次花費。"""
        already = order.cancelled_by_owner
        order.cancelled_by_owner = True
        task = order.task
        if task is None or task.done():
            return False   # 還在開單：開完看到取消就自己撤；或已經收完
        # 還沒開始跑的不取消：直接取消，協程一行都不跑、收尾全部跳過（預扣掛著、表上留做檔中）；它開始跑時會看到旗標。
        # 已經交給交檔的地方的也不取消：打斷收尾的話表上留著做好了、檔案編號還在，重啟後會再交一次
        if order.started and not already and not order.desk_called:
            task.cancel()   # 再取消一次會打斷正在收尾的那次
        await asyncio.wait({task})
        return not order.desk_called

    async def cancel_thread(self, thread_id: int) -> None:
        """串被刪了：這串的單照 `cancel_order` 停下來。"""
        order = self.active(thread_id)
        if order is not None:
            await self.cancel_order(order)

    async def cancel_round(self, round: DocumentRound) -> list[DocOrder]:
        """那一輪取消了（沒有回答可以掛）：這一輪的單照 `cancel_order` 一起停下來，之後才開成的單由工具撤掉、不再開單。
        回這次停在交檔之前的那幾張：已經交過、自己收完的交檔處不必再講一次花費。"""
        round.cancelled = round.closed = True
        orders = list(round.orders)
        stopped = await asyncio.gather(*(self.cancel_order(order) for order in orders))
        return [order for order, was_stopped in zip(orders, stopped) if was_stopped]

    async def recover(self) -> None:
        """啟動時（伺服器資料到了之後）收上次沒做完、沒交的單：做到一半的照預扣額結算、刪檔、在交檔的地方講一聲；做好還沒
        交的照表上的檔案編號挑檔、下載、交、刪。表讀不到只記一行，下一次清殘檔時再試。"""
        async with self._recovering:
            await self._retry_unrecorded()
            try:
                rows = await asyncio.to_thread(self.store.unfinished)
            except DocumentStoreError as exc:
                logger.warning("Claude 做檔：讀不到表，重啟收尾等下一次：%s", exc)
                return
            # 這個行程開的單由它自己收尾（最後那次寫表沒寫進去的在 `_unrecorded` 補寫）；讀表的快照可能比它最後那次寫表早，
            # 照 `_orders` 篩會把剛收完、剛拿掉的單當成重啟留下的再收一次
            rows = [row for row in rows if row.order_id not in self._mine]
            if not rows:
                return
            cfg = self.settings()
            async with self._session() as session:
                files = self._files(session, cfg)
                for row in rows:
                    if row.status == READY:
                        await self._recover_ready(files, row)
                    else:
                        await self._recover_making(files, row)

    async def _retry_unrecorded(self) -> None:
        """這個行程收完、最後那次寫表沒寫進去的單，再寫一次。"""
        for order_id, final in list(self._unrecorded.items()):
            try:
                await asyncio.to_thread(self.store.update, order_id, finished=True, **final)
            except DocumentStoreError as exc:
                logger.warning("Claude 做檔 %s：收完的狀態還是寫不進表：%s", order_id, exc)
                continue
            del self._unrecorded[order_id]

    def _order_from_row(self, row: DocRow) -> DocOrder:
        charge = Charge(SPONSOR, DOCUMENT_FEATURE, user_id=row.user_id, ref=row.ref)
        order = DocOrder(order_id=row.order_id, feature=row.feature, charge=charge, thread_id=row.thread_id,
                         formats=row.formats, reply_targets=list(row.reply_targets), status=row.status,
                         spent_usd=row.spent_usd, file_ids=list(row.file_ids), reasons=dict(row.reasons), settled=True)
        order.handed_over.set()
        return order

    async def _recover_making(self, files: ClaudeFiles, row: DocRow) -> None:
        order = self._order_from_row(row)
        reserved_cost = False
        if row.reservation_id is not None:
            try:
                result = await self.ledger.asettle_reserved(row.reservation_id)
            except LedgerError as exc:
                logger.warning("Claude 做檔 %s：重啟收尾結算不了，下一次再試：%s", row.order_id, exc)
                return
            if result is not None:
                settled, reserved_cost = result
                order.spent_usd = settled.cost_usd
                order.notices = list(settled.notices)
            else:
                order.spent_usd = 0.0
        order.file_ids = await self._delete_files(files, order.file_ids, order.order_id)
        try:
            await asyncio.to_thread(self.store.update, order.order_id, finished=True, status=INTERRUPTED,
                                    spent_usd=order.spent_usd, file_ids=order.file_ids)
        except DocumentStoreError as exc:
            # 沒記成中斷就先不講：下一次收尾會再結一次（已經結過只回那筆的花費）再講，不會講兩次
            logger.warning("Claude 做檔 %s：重啟收尾寫不進表，下一次再試：%s", row.order_id, exc)
            return
        logger.info("Claude 做檔 %s：bot 重新啟動時做到一半，%s記 $%.4f", row.order_id,
                    "照預扣額" if reserved_cost else "", order.spent_usd)
        desk = self._desks.get(row.feature)
        if desk is None:
            logger.warning("Claude 做檔 %s：功能 %s 沒有交檔的地方，中斷的事沒講", row.order_id, row.feature)
            return
        await desk.deliver(order, Delivery(files=[], failed={}, too_big={}, draft=None, cost_usd=order.spent_usd,
                                           notices=order.notices, interrupted=True, reserved_cost=reserved_cost))

    async def _recover_ready(self, files: ClaudeFiles, row: DocRow) -> None:
        order = self._order_from_row(row)
        order.status = READY
        chosen = await self._pick(files, order)
        delivered = await self._deliver(files, order, chosen)
        order.file_ids = await self._delete_files(files, order.file_ids, order.order_id)
        await self._write(order, status=DELIVERED if delivered else UNDELIVERED, reasons=order.stop_codes(),
                          file_ids=order.file_ids, finished=True)

    async def sweep(self) -> None:
        """每小時：結束超過一小時、Anthropic 上還有檔的單再刪一次（刪掉的從欄位拿掉）；然後 `recover` 不在記憶體裡的單。"""
        try:
            rows = await asyncio.to_thread(self.store.leftovers, self._now() - _LEFTOVER_AFTER)
        except DocumentStoreError as exc:
            logger.warning("Claude 做檔：讀不到表，清殘檔等下一次：%s", exc)
            rows = []
        if rows:
            cfg = self.settings()
            async with self._session() as session:
                files = self._files(session, cfg)
                for row in rows:
                    remaining = await self._delete_files(files, row.file_ids, row.order_id)
                    if remaining != row.file_ids:
                        try:
                            await asyncio.to_thread(self.store.update, row.order_id, file_ids=remaining)
                        except DocumentStoreError as exc:
                            logger.warning("Claude 做檔 %s：清殘檔寫不進表：%s", row.order_id, exc)
        await self.recover()


def _created(meta: Mapping[str, Any]) -> datetime:
    """檔案資訊的建立時間；讀不懂當成最早。"""
    try:
        created = datetime.fromisoformat(str(meta.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return datetime.min.replace(tzinfo=timezone.utc)
    return created if created.tzinfo is not None else created.replace(tzinfo=timezone.utc)


_shared: Optional[DocumentOrders] = None


def get_document_orders() -> DocumentOrders:
    """bot 共用的那一份（第一次用到才建）。"""
    global _shared
    if _shared is None:
        _shared = DocumentOrders()
    return _shared


# ── 給模型叫的工具 ──

@dataclass
class DocumentRound:
    """一輪對話開的做檔單：開單時的回覆對象（乾爹串是讀串時決定好的；/askai 是空的，回答貼出去才接上）、開了哪幾張、
    這一輪結束或取消了沒。

    工具呼叫可能在這一輪結束或取消之後才開成單：Hermes 叫工具的那次在 bot 的工具端點跑，對話工作到時限被叫停、使用者按
    取消都不會中斷它。所以結束之後才加進來的單馬上放行（不然要等 `hold_max_seconds`），取消之後才開成的由工具撤掉。"""

    thread_id: int
    reply_targets: list[int]
    orders: list[DocOrder] = field(default_factory=list)
    #: 結束了（`finish`）或取消了（`DocumentOrders.cancel_round`）
    closed: bool = False
    #: 取消了：已開的單停下來，之後才開成的撤掉、不再開單
    cancelled: bool = False
    #: 結束時貼出的回答那幾則：之後才開成的單也接上
    answer_ids: list[int] = field(default_factory=list)
    #: 這一輪開單用的一次一張的鍵（交給 `DocumentOrders.open`）；None＝照交檔的串
    lock: Optional[str] = None
    #: 交給每張單的 `origin`（交檔處要的東西，/askai 是那次互動）
    origin: Any = field(default=None, repr=False)
    #: 跟錢有關的開單拒絕只給本人（回答公開的功能開，交檔的功能層決定）：模型只拿到做不了，原句進 `private_notes`
    private_money: bool = False
    #: 只給本人的那幾句：功能層跟這一輪的回答一起送（`take_private_notes`）
    private_notes: list[str] = field(default_factory=list)
    #: 功能層拿走過 `private_notes` 了
    notes_taken: bool = False
    #: 拿走之後、這一輪結束（含取消）之後才來的那句交給它（功能層送；同步）
    on_private_note: Optional[Callable[[str], Any]] = field(default=None, repr=False)
    #: 交給這一輪的第一張單，包含結束後才開成的單。
    _on_complete: Optional[PostCompleted] = field(default=None, init=False, repr=False)

    def note_private(self, text: str) -> None:
        """只給本人的一句：功能層還沒拿走、這一輪也還沒結束的放進 `private_notes`；不然交給 `on_private_note`：清單已經
        送出去、或沒有人會再送了。沒給就只記一行。"""
        if not (self.notes_taken or self.closed):
            self.private_notes.append(text)
        elif self.on_private_note is not None:
            self.on_private_note(text)
        else:
            logger.info("Claude 做檔：一輪結束之後才來的、只給本人的那句沒有地方送")

    def take_private_notes(self) -> list[str]:
        """功能層要送只給本人的那則時拿走目前的幾句；之後才來的改交 `on_private_note`。"""
        self.notes_taken = True
        notes, self.private_notes = self.private_notes, []
        return notes

    def finish(self, answer_ids: Sequence[int] = (), *, on_complete: Optional[PostCompleted] = None) -> None:
        """放行交檔，接上已貼好的回答或把連同答案貼成品的回呼交給第一張單。
        只認第一次（取消過的也不再放行）。同步的，可以在 finally 裡叫。"""
        if self.closed:
            return
        self.closed = True
        self.answer_ids = list(answer_ids)
        self._on_complete = on_complete
        for order in self.orders:
            self._hand_over(order)

    def _hand_over(self, order: DocOrder) -> None:
        if self._on_complete is not None:
            order.on_complete, self._on_complete = self._on_complete, None
        order.hand_over(self.answer_ids)

    def add(self, order: DocOrder) -> bool:
        """開成的單加進這一輪；這一輪已經結束的馬上放行。已經取消的回 False、不加進來：呼叫端把單撤掉。"""
        if self.cancelled:
            return False
        self.orders.append(order)
        if self.closed:
            self._hand_over(order)
        return True


_TEXT_SPLIT = re.compile(r"[\s,，、;；]+")


def _requested_formats(value: Any) -> Optional[list[str]]:
    """模型給的 `formats`：清單或一個字串（逗號、頓號分隔也收），轉小寫、去重；空的＝Word。有不認得的回 None。"""
    if value is None:
        items: list[Any] = []
    elif isinstance(value, str):
        items = [part for part in _TEXT_SPLIT.split(value) if part]
    elif isinstance(value, list):
        items = value
    else:
        return None
    formats: list[str] = []
    for item in items:
        if not isinstance(item, str):
            return None
        fmt = item.strip().lower().lstrip(".")
        if not fmt:
            continue
        if fmt not in FORMATS:
            return None
        if fmt not in formats:
            formats.append(fmt)
    return formats or ["docx"]


class DocumentTools:
    """一輪對話給模型叫的做檔工具（`llm.client.tool_calls.ToolRunner`）：開單就回，檔在背景做、做好另外貼。"""

    def __init__(self, orders: DocumentOrders, *, feature: str, charge: Charge, round: DocumentRound,
                 formats: Sequence[str], instructions: str, authorize: Authorize, keep_usd: float = 0.0) -> None:
        self.orders = orders
        self.feature = feature
        self.charge = charge
        self.round = round
        self.authorize = authorize
        #: 預扣時替這一輪接著要送的請求留的錢（工具回了之後模型還要寫回答，記在同一位乾爹身上）
        self.keep_usd = keep_usd
        #: 這一組開放的格式
        self.formats = tuple(formats)
        #: 怎麼用這個工具（接在系統提示詞後面）
        self.instructions = instructions

    @property
    def tools(self) -> list[dict[str, Any]]:
        return [DOCUMENT_TOOL]

    async def execute(self, name: str, arguments: Any) -> str:
        """開一張單；回給模型的一律是一般文字，失敗也回一句、不往外丟。"""
        try:
            return await self._execute(name, arguments)
        except Exception as exc:   # 邊界：一次工具呼叫；意外的錯轉成一句話回給模型，不中斷回答
            logger.warning("Claude 做檔工具出錯：%s: %s", type(exc).__name__, exc)
            return "做不了：做檔服務出錯了，晚點再試"

    async def _execute(self, name: str, arguments: Any) -> str:
        if name != DOCUMENT_TOOL_NAME:
            return f"沒有名為 {name} 的工具；可用的是：{DOCUMENT_TOOL_NAME}"
        try:
            args = parse_arguments(arguments)
        except ToolArgumentError as exc:
            return f"做不了：{exc}"
        content = args.get("content_markdown")
        if not isinstance(content, str) or not content.strip():
            return "做不了：content_markdown 是空的，把完整的內容寫進去再交"
        content = content.strip()
        cfg = self.orders.settings()
        if len(content) > cfg.max_markdown_chars:
            return f"做不了：內容太長（上限 {cfg.max_markdown_chars} 字），精簡一點再交"
        title = args.get("title")
        if not isinstance(title, str):
            title = ""
        formats = _requested_formats(args.get("formats"))
        if formats is None:
            return f"做不了：只能做 {format_labels(FORMATS)}"
        closed = [fmt for fmt in formats if fmt not in self.formats]
        if closed:
            return f"做不了：{format_labels(closed)}目前沒開放，現在可以做{format_labels(self.formats)}"
        if self.round.cancelled:
            return _CANCELLED
        result = await self.orders.open(feature=self.feature, charge=self.charge, thread_id=self.round.thread_id,
                                        formats=formats, title=title, markdown=content,
                                        reply_targets=self.round.reply_targets, keep_usd=self.keep_usd,
                                        lock=self.round.lock, origin=self.round.origin, authorize=self.authorize)
        if isinstance(result, str):
            logger.info("Claude 做檔沒開單（%s，%d 字）：%s", ",".join(formats), len(content), result)
            if isinstance(result, MoneyRefusal) and self.round.private_money:
                # 回答是公開的：剩多少錢只給本人，模型只知道這次做不了
                self.round.note_private(str(result))
                return _MONEY_ELSEWHERE
            return result
        if not self.round.add(result):
            # 開單途中這一輪取消了。背景那件比撤單先排進去、會先跑第一步：旗標先在這裡設好（開成之後沒有 await），
            # 它一開始就看到、不送請求就收；撤單那件只等它收完
            result.cancelled_by_owner = True
            spawn(self.orders.cancel_order(result), name="Claude 做檔撤單")
            logger.info("Claude 做檔 %s：開成時那一輪已經取消了，撤單", result.order_id)
            return _CANCELLED
        return (f"已開始做（{format_labels(formats)}）。做好會另外貼出來，不用再叫一次；回答只講一兩句，說檔案做好會另外附上，"
                f"不要把內容再貼一次。")
