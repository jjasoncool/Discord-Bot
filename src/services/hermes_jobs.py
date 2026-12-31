"""交給 Hermes 的工作（乾爹對話、高階問答、交辦研究、夜間工作）：開一件 run、等它做完、拿報告、收尾。

架構定位：服務層（`services`）。依賴 `services.llm_proxy`（`RELAY_JOBS`：登記工作，Hermes 經轉送呼叫線上模型時才認得
  是哪件、照它的預算擋；`input_mark`：題目的指紋）、`services.claude_usage`（`Charge`、`Notice`）、
  `sys_settings.hermes_settings`（Hermes 的網址、金鑰、provider 名稱、等多久）、
  `utils.pg_store`（工作表的連線、建表、例外；表在分區 `cloud_llm`）、
  `llm.prompt.prompt_builder` 與 `utils.safe_write`（Hermes 的身分檔）、aiohttp。不 import discord：排隊、報價、報告怎麼貼、門檻怎麼轉告由呼叫端（交辦研究、
  夜間工作）做。

介面：
- `trial_model(provider, model, price)`：用乾爹對話的路徑試答一次，傳回這次的結算金額。候選價不寫入正式價目表。
- `JobSpec(job_id, charge, model, budget_usd, max_seconds, input, instructions=, max_output_tokens=, wrap_up_at=, wrap_up_text=,
  profile=, model_options=, poll_seconds=)`：一件工作；`charge.ref` 用工作編號，工作編號由呼叫端產生、每件唯一
  （建議 `job-<uuid4>`）。`input` 是文字或訊息清單（帶圖時；最後一則要是 user、圖片要是 `data:` 網址，不是就丟
  ValueError、什麼都不送）；
  `wrap_up_at=None` 不請它收尾；`model_options` 原樣交給這次 run；`tools`、`tool_names`、`allowed_tools`、`log_queries`
  （對話工作的 bot 工具；放行的工具是授權表給這件的，三種工作都帶）原樣登記到轉送端點，兩個 profile 都照授權表擋；
  走預設 profile 的（交辦研究、夜間）在它還開著 Hermes 的工具搜尋時只記、不擋（`RelayJob.tool_check`）。
- `JobResult`：做完的樣子（`answered`：`output` 能不能當回答，規則在 `answered(status, output, failure, refusal)`，
  交給 Hermes 的對話換回答也用它）。`status` 是 Hermes 的 `completed`／`failed`／`cancelled`，或 bot 自己判的 `timeout`
  （超過時間叫停）、`lost`（問不到狀態、Hermes 重開後回 unknown）、`start_failed`（沒開成）。只有 `completed` 的
  `output` 是報告；其他狀態的 `output` 可能是空字串、半句話或 Hermes 的英文中斷訊息，不能當報告。另有 `spent_usd`、
  `notices`（新跨過的額度門檻）、`sources`（用到的 Claude 網搜來源，交報告時要附上）、`cost_complete`（結算有沒有
  全部寫完；False 時花費可能少算，以用量帳為準）、`failure`／`refusal`（轉送端點記的最近一次沒送成的原因、被擋下的
  類別：Hermes 遇到錯誤會自己收尾成一般的回答，要看這兩個才知道該怎麼講）、`tool_calls`（bot 工具端點替它執行過的）。
- `HermesJobs(settings=, jobs=, session_factory=, sleep=, clock=, slots=)`：`slots` 給了就限同時幾件（對話用
  `HermesSettings.chat_slots`；交辦研究與夜間只有一個工作者，不給）。
  - `run(spec, on_started=, on_queued=)`：題目先過 `defuse_references`（呼叫端那份不動）→（有限件數時先等位子，沒位子
    先叫一次 `on_queued()`）→ 登記 → 開 run（開成時叫 `on_started(run_id)`，給呼叫端存進工作表、收回排隊中的提示；
    排過隊的等 `on_queued` 送完才叫）→ 等到結束
    （會被叫停的時刻記在轉送端點那件的 `ends_at`；快到上限先請它收尾、到頂叫停）→ 等結算寫完 → 讀報告 → 刪 session → 取消登記，回 `JobResult`。
  - `steer(job_id, text)`：做到一半補一句話（Hermes 做完手上這批工具才看到）；`stop(job_id)`：叫停。回有沒有收下。
  - `cleanup(job_id, run_id=, profile=)`：盡力叫停、等它停下再刪 session（bot 重啟後把跑到一半的工作收掉用；run id 由
    呼叫端存的那份給）。
  - `purge_chat_sessions()`：bot 重啟後清掉對話 profile 裡上次留下的 `chat-<uuid>` session（還在跑的等一下再刪一次），
    回刪了幾個。
  - `probe_chat(required=)`：用對話 profile 的金鑰列一次 Hermes 的模型（不花錢，狀態面板「Claude API」的重測用）；
    `required` 時金鑰沒設算不通。
- `HermesJobStore(db=)`：交辦研究與夜間工作共用的 `cloud_llm.hermes_jobs` 表（種類、算誰的、哪一串、狀態、題目、上限、花費、
  run id）：`add`、`get`、`update(job_id, expect=, **欄位)`（給了 `expect` 就只在狀態是其中之一時才改，回有沒有改到：
  確認、取消、工作者搶同一件時只有一個成功）、`next_queued()`（交辦研究排在夜間前面、先來先跑）、`with_status(status)`、
  `with_statuses(statuses)`（幾種狀態一句查完）、
  `queued_before(job_id)`、`ids_since(kind, since)`（這段時間開過的工作編號，照它讀用量帳）、`expire_quotes(before, now)`（過期沒確認的報價取消、清題目）、`cancel_for_thread(thread_id, now)`
  （串刪掉時：還沒開始的取消、清題目，回還在跑的）；同步的，呼叫端丟執行緒。`HermesJob`：一列。`HermesStoreError`：資料庫錯誤。
- `soul_text()`：Hermes 預設 profile 的身分檔內容；`write_soul(path)`：內容有變才寫，回有沒有寫。
- `affinity_keys(job_id, profile=)`：Hermes 打轉送時 `session_affinity_header` 會帶的兩種值。
- `defuse_references(input)`：題目裡會被 Hermes 當成引用展開的 `@` 後面補一個空白，回新的一份（文字，或訊息清單裡
  每則的文字與每個文字段；圖片原樣）；補過的再補不變。`run` 送出的就是這一份。
- `check_job_id(job_id)`：工作編號能不能當 Hermes 的 session id（不行丟 ValueError）。
- `unspent_promises(store, ledger, kinds=, quoted_after=, exclude=)`：答應給這幾種工作、還沒花掉的錢（照乾爹分）；交辦研究算
  能接多少、夜間算今晚能花多少都扣它，兩邊從同一個這期總額拿錢。
- `interrupt_running(store, runner, kind=, spent=, now=)`：bot 啟動時把上次跑到一半的這一種工作標中斷、記花費、收掉 Hermes
  那邊；交辦研究與夜間的重啟收尾都用它。
- `run_recorded(store, runner, spec, usage=, now=, reraise=, label=, log=)` → `RecordedRun`（結果、花費、用量帳那筆）：
  工作表上已經標成跑中的一件交給 `runner.run`、記 run id、照用量帳記花費、比對還是跑中才改成做完或失敗；出錯時收掉
  Hermes 那邊、標失敗，`reraise` 決定要不要再往外丟。交辦研究與夜間的單件收尾都用它。

規則：
- session id 用工作編號：Hermes 主回合打轉送時那個標頭帶的是 `"gwk_" + sha256("api_server|agent:<profile>:api_server:dm:<session id>|")`
  的前 24 碼（預設那份的 profile 段是 `main`），子代理帶 session id 本身；兩個都登記成同一件工作，轉送端點照它直接認，
  這是平常走的那條路。這是 Hermes 0.22.5 的內部算法（`agent/prompt_cache_scope.py`、`gateway/session.py`），換版本可能
  就變，所以每件工作登記時另外帶題目的指紋（`llm_proxy.input_mark`，照送給 Hermes 的那份算：只有字數與雜湊，題目不留在
  轉送端點）：
  標頭的值對不上時，轉送端點照請求的第一則訊息認出是哪件、照常記帳，提醒群主一次（之後把這裡的算法對回新版就好）。
  讀不出文字的題目（只有圖）沒有指紋，那件只能靠標頭認。
- 題目裡的 `@`：照 Hermes 0.22.5 的原始碼（`agent/context_references.py`），API 送來的題目裡 `@file:路徑`、
  `@folder:`、`@git:`、`@url:網址`、`@diff`、`@staged` 這類寫法會被當成引用展開（讀它自己資料夾裡的檔案接在題目後面、
  把網址交給外面的服務去抓），沒有設定關得掉；題目裡有群友的聊天內容，誰打一句就會觸發。所以 `run` 一開始就把題目
  換成 `defuse_references` 補過空白的那一份（`@` 後面隔一個空白 Hermes 就不認），登記的指紋與送出的本文都用它，
  轉送端點照內容認工作時兩邊才是同一段字。`instructions` 與請它收尾的話 Hermes 不展開，不動。補哪些 `@` 不照 Hermes
  的種類清單（它加新種類時不必跟著改）：前面不是英數、底線、斜線，後面緊接英文字母的都補；`@` 後面是中文的名字、
  電子郵件、`…/@名字` 的網址不動。補一般的空白，不用看不見的字元或全形的 `＠`：模型照抄進工具參數時 bot 還認得出
  名字；看不見的字元哪天被 Hermes 濾掉，這道防護就無聲無息地沒了。
  訊息清單裡的圖片只收 `data:` 網址、裡面不能有引用的寫法（不是就丟 ValueError）：Hermes 存不下來的圖片網址
  （遠端的、格式它不收的）會被它原樣寫成一行提示接在題目的文字後面，再一起拿去展開；圖片段補不了空白，只能不收。
- profile：`JobSpec.profile` 給了就走那個 profile（`/p/<名稱>` 底下、用它自己的金鑰，目前只認 `chat_profile`）；同一件工作
  的開 run、問狀態、steer、叫停、刪 session 都走同一個 profile，走錯會 404，刪 session 會以為刪掉了。
- 開 run 依價目表確認供應商，照乾爹或夜間工作區選對應的 provider（只送模型名稱
  Hermes 會用全域預設的 provider）。滿了（429）、正在收尾（503 帶 Retry-After）照 Retry-After 再試幾次：這兩種是 Hermes
  還沒收下就回的，重送不會開出第二件；其他錯誤就是沒開成。
- 不帶 `Idempotency-Key`：帶了 Hermes 會把報告全文留在 runs_idempotency.db 24 小時（每日備份也會收進去），和「報告不存」
  矛盾。所以送出後斷線、逾時不重送（分不出 Hermes 收下了沒，重送可能開出第二件），直接算沒開成、盡力刪掉那個 session
  （題目不留在 Hermes）；Hermes 那邊如果其實開起來了，bot 已經取消登記，它打轉送會被拒、不扣錢，那件很快就失敗
  （題目跟另一件進行中的工作一模一樣時例外：轉送端點照內容會認成那一件）。
  連都沒連上（請求沒送出去）照樣隔 2 秒再試幾次。
- 前提：Hermes 給 api_server 的工具組不含 delegation。開了的話子代理在背景跑，run 先回 completed、報告只有一行狀態。
- 等結束用輪詢（`GET /v1/runs/{id}`），不用事件流：沒人接的事件流 5 分鐘就被收掉，長工作輪詢最穩。
- 時間或花費（加上一次請求的估計）到 `wrap_up_at`（幾成）先 steer 一次請它收尾（被叫停的 run 不回報告，要它自己寫完才有）；時間到頂叫停、
  再等它真的停（最多 `job_stop_grace_seconds`）；花費到頂由轉送端點擋（每件預算）。問狀態連續失敗
  `job_max_poll_errors` 次就放棄（也叫停一次）；Hermes 重開後回 unknown 就照它要的回一次 resolve-unknown、放棄。
- 結束後等這件工作的轉送都送完、結算寫完（`RelayJob.settling` 歸零，最多 `job_settle_wait_seconds`）；讀完報告才刪
  session（刪了就讀不到）；刪 session 失敗只記警告。
- 不管怎麼結束都取消登記：之後 Hermes 再打轉送會被拒、不扣錢（題目跟另一件進行中的工作一模一樣時例外：轉送端點
  照內容會認成那一件）。被取消（bot 關機）時盡力叫停、刪 session 再往外丟。
- 同一個工作編號同時只能跑一件（還登記著就丟 ValueError）。
- 身分檔：預設 profile 的工作（交辦研究、夜間）開 run 前先把 `HermesSettings.soul_path` 對齊人設，Hermes 每件工作開新
  session 時才讀，所以改了人設檔下一件就生效。內容是乾爹串同一份身分與守則，不接只給本地模型的守則，模型補丁只放每顆
  Claude 都接得上的（每件的模型不同）；場合規則各件自己在 instructions 帶。只在開工作時寫：功能沒開之前不動 Hermes 原本的
  身分檔。寫不成（沒掛目錄、權限）只記一行，工作照開。對話的 profile 不寫（它的身分另外定）。
- 對話工作（乾爹串、/askai 高階）不記在工作表：每則一件、做完就刪 session，存了只是多一次資料庫寫入。代價是 bot
  當掉或重啟時跑到一半的那幾件（題目、串裡的對話與圖）留在 Hermes，所以啟動時用 `purge_chat_sessions` 照 session id
  的樣子清掉。
- 表只存中繼資料與題目；題目只在跑完前留著（做完、失敗、中斷都清掉），報告不存。表在第一次用到時才建；之後加欄位要另寫
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS`。
"""
from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import re
import time
import uuid
from pathlib import Path
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Awaitable, Callable, Iterable, Optional, Union

import aiohttp

from llm.prompt.prompt_builder import persona_system, shared_model_notes
from services.claude_usage import FEATURE_MODEL_TRIAL, SPONSOR, Charge, Notice
from services.llm_proxy import RELAY_JOBS, RelayJob, RelayJobs, input_mark
from sys_settings import sponsor_settings, switches
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import (
    LLM_RUNTIME_CONFIG_PATH, AskAICommandSettings, ClaudeModelPrice, is_openai_model, load_llm_runtime_config,
)
from sys_settings.pgvector_settings import CLOUD_LLM, qualified
from utils.pg_store import PgStore, db_errors
from utils.runtime_file import default_backup_dir
from utils.safe_write import replace_text

logger = logging.getLogger(__name__)

#: Hermes 說這件做完了（成功、失敗、被叫停）的狀態
TERMINAL = frozenset({"completed", "failed", "cancelled", "interrupted"})
TRIAL_MAX_USD = 0.10
_TRIAL_MAX_TOKENS = 256
#: 工作編號（＝Hermes 的 session id）：英數小寫與連字號；不能有斜線、`..`、冒號，不能用 `cron_` 開頭（Hermes 會縮寫它）
_JOB_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
#: 開 run 遇到 429／503 最多再試幾次
_START_ATTEMPTS = 4
#: Hermes 讀身分檔的字數上限：超過會把中間砍掉（換成一行說明）。模型的 context 長度它知道時會放寬，不知道就是這個數
SOUL_MAX_CHARS = 20_000
#: 刪 session 遇到「還有回合在跑」或 5xx 最多再試幾次
_DELETE_ATTEMPTS = 3
#: 對話工作的 session id（`chat-<uuid4>`）：重啟後只清這種，對話 profile 裡別的 session 不動
_CHAT_SESSION = re.compile(r"^chat-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
#: 列 session 一頁幾個、最多翻幾頁（平常做完就刪，留下的只有當掉那幾件）
_PURGE_PAGE_SIZE = 200
_PURGE_PAGES = 5
#: 叫停之後多久問一次停了沒（秒）
_CLEANUP_POLL_SECONDS = 0.5
#: 開始的通知最多等排隊中的通知幾秒（Discord 限流時送得慢；等不到就照樣通知開始）
_NOTICE_WAIT_SECONDS = 10.0
#: 題目裡會被 Hermes 當成引用的 `@`：前面不是英數、底線、斜線，後面緊接英文字母。不照 Hermes 的種類清單寫
_REFERENCE_AT = re.compile(r"(?<![A-Za-z0-9_/])@(?=[A-Za-z])")
#: 請它收尾的預設的話
WRAP_UP_TEXT = "快到時間或預算上限了：不要再查新的資料，用目前查到的整理成報告交出來。"

OnStarted = Callable[[str], Any]


class HermesError(RuntimeError):
    """Hermes 回錯：HTTP 狀態碼與它的錯誤碼。"""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(f"Hermes 回 {status}（{code}）{message}".strip())
        self.status, self.code = status, code


@dataclass(frozen=True)
class JobSpec:
    job_id: str
    charge: Charge
    model: str
    budget_usd: float
    max_seconds: float
    #: 題目：一段文字，或 Hermes 收的訊息清單（帶圖時用；最後一則要是 user）
    input: Union[str, list[dict[str, Any]]]
    instructions: Optional[str] = None
    #: 每次叫 Claude 的輸出上限（token）；None＝`HermesSettings.job_max_output_tokens`
    max_output_tokens: Optional[int] = None
    #: 時間或花費到上限的幾成時請它收尾（一次）；None＝不請它收尾（對話一則一件，收尾的那句是寫給研究的）
    wrap_up_at: Optional[float] = 0.8
    wrap_up_text: str = WRAP_UP_TEXT
    #: 走哪個 Hermes profile；None＝預設那份（交辦研究、夜間）
    profile: Optional[str] = None
    #: 這次 run 的模型選項（例：思考深淺 `{"reasoning_effort": "low"}`），原樣交給 Hermes
    model_options: Optional[dict[str, Any]] = None
    #: 多久問一次狀態（秒）；None＝`HermesSettings.job_poll_seconds`（對話要回得快，問得勤一點）
    poll_seconds: Optional[float] = None
    #: 對話工作：bot 工具端點替這件執行的工具（聊天搜尋、讀圖）與它們的名字、工具的參數要不要記進 log；放行哪些工具
    #: （Hermes 叫 Claude 時帶的工具名，`tool_access.wire_names` 換好的授權表）三種工作都給，沒給＝轉送端點不檢查。
    #: 原樣登記到轉送端點（`RelayJob` 的同名欄位）
    tools: Optional[Any] = None
    tool_names: frozenset = frozenset()
    allowed_tools: Optional[frozenset] = None
    log_queries: bool = True
    #: 新版驗收專用。只交給 bot 自己的轉送工作，Hermes 和其他工作都看不到候選單價。
    trial_price: Optional[ClaudeModelPrice] = None
    # 只在 bot 行程保留，排隊或工具輪結束時重新查本題授權。
    authorize: Optional[Callable[[], Awaitable[bool]]] = field(default=None, repr=False)
    # 不允許 Hermes 為這一輪代判自行重送。下一輪的預算要扣掉本輪預估，而非只扣實付。
    single_request: bool = False
    # 確認 Hermes 已接回製檔工具，查詢規劃階段仍不授予它。
    requires_document_tool: bool = False


@dataclass
class JobResult:
    job_id: str
    status: str
    output: str = ""
    spent_usd: float = 0.0
    notices: list[Notice] = field(default_factory=list)
    sources: list[str] = field(default_factory=list)
    run_id: Optional[str] = None
    error: Optional[str] = None
    cost_complete: bool = True
    #: 轉送端點記的最近一次沒送成的原因（`claude_` 開頭的種類, 細節）與被 Claude 擋下的類別（`RelayJob` 的同名欄位）
    failure: Optional[tuple[str, Optional[str]]] = None
    refusal: Optional[str] = None
    #: bot 工具端點替這件執行過的工具呼叫（回應紀錄用）
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    #: 對話工作在 search-mcp 查了什麼（轉送端點從 Claude 的回應記的 `RelayJob.lookups`）
    lookups: list[dict[str, str]] = field(default_factory=list)
    estimate_usd: float = 0.0

    @property
    def answered(self) -> bool:
        """`output` 能不能當回答（規則見 `answered`）。"""
        return answered(self.status, self.output, self.failure, self.refusal)


def answered(status: str, output: str, failure: Optional[tuple[str, Optional[str]]], refusal: Optional[str]) -> bool:
    """Hermes 做完的一件能不能當回答：做完、有字、轉送端點沒記沒送成的原因、也沒被 Claude 擋下。Hermes 遇到錯誤會自己
    收尾成一般的回答（英文的中斷訊息、半句話），只看狀態與有沒有字會把那段當成回答。"""
    return status == "completed" and bool((output or "").strip()) and failure is None and refusal is None


def check_job_id(job_id: str) -> str:
    if not _JOB_ID.fullmatch(job_id or ""):
        raise ValueError(f"工作編號只能是英數小寫與連字號（1～64 字）：{job_id!r}")
    return job_id


async def _notify_queued(on_queued: Callable[[], Any]) -> None:
    """叫一次排隊中的通知；失敗只記一行（通知沒送成不影響這件工作）。"""
    try:
        notice = on_queued()
        if inspect.isawaitable(notice):
            await notice
    except Exception as exc:  # 邊界：排隊中的通知沒送成不影響這件
        logger.warning("Hermes 工作排隊中的通知沒送成：%s: %s", type(exc).__name__, exc)


def _after_notice(on_started: Optional[OnStarted], notice: Optional[asyncio.Future]) -> Optional[OnStarted]:
    """開始的通知等排隊中的通知送完才叫（最多 `_NOTICE_WAIT_SECONDS`）：排隊中的是背景送的，Discord 慢的時候可能比
    開始還晚送到，呼叫端收回「排隊中」時就收不到那則。沒排隊、沒有開始的通知就照原樣。"""
    if on_started is None or notice is None:
        return on_started

    async def started(run_id: str) -> None:
        if not notice.done():
            await asyncio.wait({notice}, timeout=_NOTICE_WAIT_SECONDS)
        result = on_started(run_id)
        if inspect.isawaitable(result):
            await result

    return started


def _check_input(value: Any) -> None:
    """題目是文字，或最後一則是 user 的訊息清單（不是的話 Hermes 會把它當成接著寫，不先送出去）。清單裡圖片段的網址
    只收 `data:` 開頭、裡面沒有引用寫法的：Hermes 收不下的圖片網址會被它原樣寫進要展開的那段文字。"""
    if isinstance(value, str):
        return
    if not (isinstance(value, list) and value and isinstance(value[-1], dict) and value[-1].get("role") == "user"):
        raise ValueError("工作的題目要是文字，或最後一則是 user 的訊息清單")
    for message in value:
        content = message.get("content") if isinstance(message, dict) else None
        for part in content if isinstance(content, list) else ():
            if isinstance(part, dict) and part.get("type") == "image_url":
                image = part.get("image_url")
                url = image.get("url") if isinstance(image, dict) else None
                if not (isinstance(url, str) and url.startswith("data:")) or _REFERENCE_AT.search(url):
                    raise ValueError("工作題目裡的圖片要是 data: 網址，而且裡面不能有 @ 引用的寫法")


def _defused_text(text: str) -> str:
    return _REFERENCE_AT.sub("@ ", text)


def _defused_part(part: Any) -> Any:
    """訊息內容裡的一段：文字段換成補過的新的一段，圖片與其他的原樣。"""
    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
        return {**part, "text": _defused_text(part["text"])}
    return part


def defuse_references(value: Any) -> Any:
    """題目裡會被 Hermes 當成引用展開的 `@` 後面補一個空白，回新的一份，原本那份不動。文字就是那段文字；訊息清單是每則
    的文字內容與內容裡每個文字段，圖片與其他東西原樣放進新的清單。補過的再補一次不變。"""
    if isinstance(value, str):
        return _defused_text(value)
    if not isinstance(value, list):
        return value
    messages = []
    for message in value:
        content = message.get("content") if isinstance(message, dict) else None
        if isinstance(content, str):
            message = {**message, "content": _defused_text(content)}
        elif isinstance(content, list):
            message = {**message, "content": [_defused_part(part) for part in content]}
        messages.append(message)
    return messages


def affinity_keys(job_id: str, profile: Optional[str] = None) -> tuple[str, str]:
    """（子代理帶的值, 主回合帶的值）。具名的 profile 用 `agent:<profile>` 這一段，預設那份是 `agent:main`。"""
    route = f"agent:{profile or 'main'}:api_server:dm:{check_job_id(job_id)}"
    digest = hashlib.sha256(f"api_server|{route}|".encode("utf-8")).hexdigest()[:24]
    return job_id, f"gwk_{digest}"


def _retry_after(headers: Any, default: float = 1.0) -> float:
    try:
        return max(0.5, float(headers.get("Retry-After", default)))
    except (TypeError, ValueError):
        return default


def soul_text() -> str:
    """Hermes 預設 profile 的身分檔內容：跟乾爹串同一份身分與守則（不接只給本地模型的守則），加上每顆 Claude 都接得上
    的模型補丁（同一份檔給每件工作用，各件的模型不同）。場合規則不放：交辦研究與夜間各在每件工作的 instructions 帶自己的。
    人設檔都讀不到時回空字串。"""
    askai = AskAICommandSettings()
    persona = persona_system(identity=askai.identity_file_path, guardrails=askai.guardrails_file_path,
                             model=None, local_layer=False)
    if not persona:
        return ""
    try:
        config = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH)
        models = list(config.claude.models)
        if getattr(config, "openai", None):
            models.extend(config.openai.models)
    except RuntimeError:
        models = []
    notes = shared_model_notes(models)
    return f"{persona}\n\n{notes}" if notes else persona


def write_soul(path: str) -> bool:
    """內容有變才把身分檔換成 `soul_text()`（暫存檔換名；每天第一次改寫前備份到 `logs/runtime_backup`），回有沒有寫。
    人設讀不到就不動原檔。失敗往外丟。"""
    text = soul_text()
    if not text:
        logger.warning("人設檔讀不到，Hermes 的身分檔不更新")
        return False
    target = Path(path)
    if not target.parent.is_dir():
        raise FileNotFoundError(f"沒有 {target.parent}（compose 要把 Hermes 的設定目錄掛進 bot）")
    try:
        if target.read_text(encoding="utf-8", errors="replace").strip() == text.strip():
            return False
    except FileNotFoundError:
        pass
    if len(text) > SOUL_MAX_CHARS:
        logger.warning("Hermes 的身分檔 %d 字，超過 %d 字 Hermes 會把中間砍掉", len(text), SOUL_MAX_CHARS)
    replace_text(target, text, backup_dir=default_backup_dir())
    logger.info("Hermes 的身分檔已更新（%d 字）", len(text))
    return True


async def trial_model(provider: str, model: str, price: ClaudeModelPrice) -> float:
    """試答只算供應商總額。即使 Hermes 回 completed，也要有正確答案、完整用量與成功的結算。"""
    runner = HermesJobs()
    settings = runner.settings
    if not settings.chat_profile or not settings.chat_api_key or not settings.relay_key:
        raise RuntimeError("缺少 Hermes 對話或轉送設定")
    job_id = f"chat-{uuid.uuid4()}"
    code = uuid.uuid4().hex[:12]
    spec = JobSpec(
        job_id=job_id, charge=Charge(SPONSOR, FEATURE_MODEL_TRIAL, ref=job_id, provider=provider), model=model,
        input=f"請只回覆這組驗證碼，保留大小寫，不加其他文字或標點。\n{code}",
        instructions="這是模型連線測試，不使用工具。", profile=settings.chat_profile,
        model_options={"reasoning_effort": "low"}, max_output_tokens=_TRIAL_MAX_TOKENS,
        budget_usd=min(TRIAL_MAX_USD, settings.chat_budget_usd), max_seconds=min(60, settings.chat_max_seconds),
        poll_seconds=settings.chat_poll_seconds, wrap_up_at=None, allowed_tools=frozenset(), log_queries=False,
        trial_price=price.model_copy())
    result = await runner.run(spec)
    if not result.answered:
        reason = (result.failure[1] or result.failure[0]) if result.failure else result.refusal or result.status
        message = {
            "trial_request": "試答重送或題目不符", "trial_response": "回報的模型或用量不符",
            "trial_settlement": "試答的用量結算失敗", "job_budget": "預估費用超出試答預算",
            "start_failed": "無法建立 Hermes 對話", "timeout": "試答逾時",
        }.get(reason, f"試答未完成（{reason}）")
        raise RuntimeError(message)
    if not result.cost_complete or not 0 < result.spent_usd <= spec.budget_usd:
        raise RuntimeError("試答的用量結算未完成或超出預算")
    if result.output.strip() != code or result.tool_calls or result.lookups:
        raise RuntimeError("試答內容不符或呼叫了工具")
    return result.spent_usd


class HermesJobs:
    def __init__(self, settings: Optional[HermesSettings] = None, *, jobs: RelayJobs = RELAY_JOBS,
                 session_factory: Optional[Callable[[], aiohttp.ClientSession]] = None,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep, clock: Callable[[], float] = time.monotonic,
                 slots: Optional[int] = None):
        self.settings = settings or HermesSettings()
        #: 同時最多幾件在 Hermes（給了才限；先來先排）
        self._slots = asyncio.Semaphore(slots) if slots else None
        #: 還在背景送的排隊中通知（留著參照，送完自己拿掉）
        self._notices: set[asyncio.Future] = set()
        self.jobs = jobs
        self._session_factory = session_factory or (
            lambda: aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)))
        self._sleep, self._clock = sleep, clock
        #: 進行中的工作：工作編號 → （run id, profile）（steer、stop 用；同一件的每個請求都要走同一個 profile）
        self._runs: dict[str, tuple[str, Optional[str]]] = {}

    def _key(self, profile: Optional[str]) -> tuple[str, str]:
        """（這個 profile 的 API 金鑰, 沒設時要講的環境變數名）。只認預設那份與對話的 profile。"""
        if profile is None:
            return self.settings.api_key, "HERMES_API_KEY"
        if profile == self.settings.chat_profile:
            return self.settings.chat_api_key, "HERMES_CHAT_API_KEY"
        raise ValueError(f"不認得的 Hermes profile：{profile!r}")

    async def _request(self, method: str, path: str, *, profile: Optional[str] = None, json: Any = None,
                       headers: Optional[dict[str, str]] = None) -> tuple[int, dict[str, Any], Any]:
        """叫 Hermes 的 API；具名的 profile 走 `/p/<名稱>` 底下、用那個 profile 的金鑰（走錯會 404，而刪 session 把
        404 當成已經刪掉，題目就會留在 Hermes，所以同一件工作的每個請求都要帶同一個 profile）。"""
        url = self.settings.api_url.rstrip("/") + (f"/p/{profile}" if profile else "") + path
        sent = {"Authorization": f"Bearer {self._key(profile)[0]}", **(headers or {})}
        async with self._session_factory() as session:
            async with session.request(method, url, json=json, headers=sent) as response:
                try:
                    body = await response.json(content_type=None)
                except (ValueError, aiohttp.ContentTypeError, RecursionError):
                    # 巢狀太深的本文解到一半丟的是 RecursionError：一樣當成讀不懂的本文
                    body = {}
                return response.status, body if isinstance(body, dict) else {}, response.headers

    async def probe_chat(self, *, required: bool = False) -> tuple[bool, str]:
        """bot 用對話 profile 的金鑰列一次 Hermes 的模型（`GET /p/<對話 profile>/v1/models`，不花錢；狀態面板的重測用）。
        金鑰沒設標「沒設」；`required`（呼叫端說這條路一定要有）時沒設算不通。回（通不通, 一行說明）。"""
        if not self.settings.chat_api_key:
            return not required, "沒設 HERMES_CHAT_API_KEY"
        try:
            status, _, _ = await self._request("GET", "/v1/models", profile=self.settings.chat_profile)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            return False, f"連不上（{type(exc).__name__}）"
        return (True, "通") if status == 200 else (False, f"回 HTTP {status}")

    @staticmethod
    def _code(body: dict[str, Any]) -> str:
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        return str(error.get("code") or error.get("type") or "unknown")

    def _provider(self, spec: JobSpec) -> str:
        if spec.charge.provider == "openai":
            return (self.settings.job_provider_openai_sponsor if spec.charge.workspace == SPONSOR
                    else self.settings.job_provider_openai_nightly)
        return self.settings.job_provider_sponsor if spec.charge.workspace == SPONSOR else self.settings.job_provider_nightly

    async def run(self, spec: JobSpec, on_started: Optional[OnStarted] = None,
                  on_queued: Optional[Callable[[], Any]] = None) -> JobResult:
        """跑一件工作。有限件數（`slots`）時先拿一個位子：沒位子就先叫一次 `on_queued()`（呼叫端顯示排隊中）再等；
        位子拿到開 run 之前、放掉在刪完 session 之後（被取消時是收尾做完之後）：Hermes 要等 run 真的結束才空出位子。"""
        check_job_id(spec.job_id)
        _check_input(spec.input)
        if spec.trial_price is not None:
            provider = spec.charge.provider
            if (sponsor_settings.provider_for_series(spec.model) != provider
                    or spec.charge != Charge(SPONSOR, FEATURE_MODEL_TRIAL, ref=spec.job_id, provider=provider)
                    or not spec.profile or spec.profile != self.settings.chat_profile
                    or spec.allowed_tools != frozenset() or spec.tools is not None
                    or not 0 < spec.budget_usd <= TRIAL_MAX_USD
                    or not 0 < (spec.max_output_tokens or 0) <= _TRIAL_MAX_TOKENS):
                raise ValueError("試答的模型、工作區或限制不符")
            if getattr(switches.current(), f"{provider}_mode") != "on":
                raise RuntimeError("供應商已停用")
        elif is_openai_model(spec.model):
            spec = replace(spec, charge=replace(spec.charge, provider="openai"))
        elif spec.charge.provider != "claude":
            raise ValueError("線上模型與記帳來源不符")
        # 之後登記的指紋、送給 Hermes 的本文都用這一份：兩邊是同一段字，轉送端點才照內容認得到
        spec = replace(spec, input=defuse_references(spec.input))
        if self._slots is None:
            return await self._run(spec, on_started)
        notice = await self._take_slot(on_queued)
        try:
            return await self._run(spec, _after_notice(on_started, notice))
        finally:
            self._slots.release()

    async def _take_slot(self, on_queued: Optional[Callable[[], Any]]) -> Optional[asyncio.Future]:
        """排進位子的隊伍再通知排隊中：先排再通知，通知送得慢（Discord 限流）時才不會被後來的插隊，位子也不會等通知
        送完才用；通知失敗只記一行，這件照排。被取消時，已經拿到的位子放回去。回排隊中的通知（沒排隊回 None）。"""
        assert self._slots is not None
        if not self._slots.locked() or on_queued is None:
            await self._slots.acquire()
            return None
        waiter = asyncio.ensure_future(self._slots.acquire())
        notice = asyncio.ensure_future(_notify_queued(on_queued))
        self._notices.add(notice)
        notice.add_done_callback(self._notices.discard)
        try:
            # 通知送得慢（Discord 限流）時不等它：位子拿到就開跑，通知在背景送完
            await asyncio.wait({waiter, notice}, return_when=asyncio.FIRST_COMPLETED)
            await waiter
        except BaseException:  # 邊界：被取消時，已經拿到的位子放回去再往外丟
            if waiter.done() and not waiter.cancelled() and waiter.exception() is None:
                self._slots.release()
            else:
                waiter.cancel()
            raise
        return notice

    async def _run(self, spec: JobSpec, on_started: Optional[OnStarted]) -> JobResult:
        # 身分檔先寫：寫的時候會讓出執行權，夾在「查有沒有在跑」與登記中間的話，同一個編號就擋不住第二件
        if spec.profile is None and self.settings.soul_path and self.settings.api_key:
            await self._update_soul()
        if self.jobs.get(spec.job_id) is not None:
            raise ValueError(f"工作 {spec.job_id} 已經在跑")
        relay_job = RelayJob(charge=spec.charge, model=spec.model, budget_usd=spec.budget_usd,
                             max_output_tokens=spec.max_output_tokens or self.settings.job_max_output_tokens,
                             tools=spec.tools, tool_names=frozenset(spec.tool_names), allowed_tools=spec.allowed_tools,
                             log_queries=spec.log_queries, trial_price=spec.trial_price, authorize=spec.authorize,
                             single_request=spec.single_request, requires_document_tool=spec.requires_document_tool,
                             # 預設 profile（交辦研究、夜間）：MCP 工具照授權表在轉送前拿掉、內建工具只放行技能與待辦；
                             # 它還開著 Hermes 的工具搜尋時轉送端點擋不在前面，那件改成只記
                             tool_check="enforce" if spec.profile is not None else "enforce_default",
                             # 標頭的值對不上（Hermes 換了算法）時，轉送端點照題目的指紋認這件
                             input_mark=input_mark(spec.input))
        result = JobResult(job_id=spec.job_id, status="start_failed")
        key, key_name = self._key(spec.profile)
        if not key:
            result.error = f"沒設 {key_name}，叫不到 Hermes"
            return result
        self.jobs.register(spec.job_id, relay_job, aliases=affinity_keys(spec.job_id, spec.profile))
        try:
            try:
                run_id = await self._start(spec)
            except (HermesError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning("Hermes 工作 %s 沒開成：%s", spec.job_id, exc)
                result.error = str(exc) or type(exc).__name__
                if not isinstance(exc, (HermesError, aiohttp.ClientConnectorError)):
                    # 送出後才斷：Hermes 可能已經開了（session 就是工作編號），盡力刪掉，題目不留在那邊。開著的那件
                    # 打轉送會被拒、很快就失敗；刪的時候它還沒停會被擋，刪 session 自己會等一下再試
                    await self._delete_session(spec.job_id, spec.profile)
                return result
            result.run_id = run_id
            self._runs[spec.job_id] = (run_id, spec.profile)
            logger.info("Hermes 工作 %s 開始 run=%s", spec.job_id, run_id)
            if on_started is not None:
                started = on_started(run_id)
                if inspect.isawaitable(started):
                    await started
            result.status, body = await self._wait(spec, run_id, relay_job)
            result.output = str(body.get("output") or "")
            result.cost_complete = await self._settled(relay_job)
            await self._delete_session(spec.job_id, spec.profile)
            return result
        except BaseException:  # 邊界：開跑後不管怎麼中斷都先收尾（叫停、刪 session）再往外丟
            # bot 關機、呼叫端放棄、呼叫端的回呼出錯：Hermes 那邊盡力收掉，不讓它在沒人登記的情況下繼續打轉送、題目
            # 留在 Hermes。再被取消也等收尾做完（位子要等 Hermes 那件真的停了才放出來）；連收尾本身都被取消（關機時
            # 全部取消）才不等
            cleanup = asyncio.ensure_future(self.cleanup(spec.job_id, run_id=result.run_id, profile=spec.profile))
            while not cleanup.done():
                try:
                    await asyncio.shield(cleanup)
                except asyncio.CancelledError:
                    if cleanup.done():
                        break
            raise
        finally:
            self._runs.pop(spec.job_id, None)
            self.jobs.unregister(spec.job_id)
            result.spent_usd = relay_job.spent_usd
            if spec.single_request:
                result.estimate_usd = relay_job.last_estimate_usd
            result.notices = list(relay_job.notices)
            result.sources = list(relay_job.sources)
            result.failure, result.refusal = relay_job.failure, relay_job.refusal
            result.tool_calls = list(relay_job.tool_calls)
            result.lookups = list(relay_job.lookups)
            logger.info("Hermes 工作 %s 結束 status=%s usd=%.4f", spec.job_id, result.status, result.spent_usd)

    async def _update_soul(self) -> None:
        """開預設 profile 的工作前把身分檔對齊人設（Hermes 每件工作開新 session 時才讀）。寫不成只記一行、工作照開：
        研究規則在每件的 instructions，身分檔舊了只是語氣不同。"""
        try:
            await asyncio.to_thread(write_soul, self.settings.soul_path)
        except OSError as exc:
            logger.warning("Hermes 的身分檔沒寫成，這件照舊的開：%s", exc)

    async def _start(self, spec: JobSpec) -> str:
        body: dict[str, Any] = {"input": spec.input, "session_id": spec.job_id, "model": spec.model,
                                "provider": self._provider(spec)}
        if spec.instructions:
            body["instructions"] = spec.instructions
        if spec.model_options:
            body["model_options"] = dict(spec.model_options)
        last: Optional[Exception] = None
        for _attempt in range(_START_ATTEMPTS):
            try:
                status, data, headers = await self._request("POST", "/v1/runs", profile=spec.profile, json=body)
            except aiohttp.ClientConnectorError as exc:
                last = exc          # 連都沒連上：請求沒送出去，重送不會開出第二件
                await self._sleep(2.0)
                continue
            except (aiohttp.ClientError, asyncio.TimeoutError):
                raise               # 送出後才斷：分不出 Hermes 收下了沒，不重送，免得開出第二件
            if status == 202 and data.get("run_id"):
                return str(data["run_id"])
            code = self._code(data)
            if status == 429 or (status == 503 and code != "admission_queued"):
                last = HermesError(status, code)
                await self._sleep(_retry_after(headers))
                continue
            raise HermesError(status, code)
        raise last or HermesError(0, "unknown")

    async def _wait(self, spec: JobSpec, run_id: str, relay_job: RelayJob) -> tuple[str, dict[str, Any]]:
        started = self._clock()
        deadline = started + spec.max_seconds
        relay_job.ends_at = self.jobs.now() + spec.max_seconds     # 工具端點照轉送端點的鐘算
        stopped_at: Optional[float] = None
        wrapped = False
        errors = 0
        body: dict[str, Any] = {}
        while True:
            try:
                status_code, data, _ = await self._request("GET", f"/v1/runs/{run_id}", profile=spec.profile)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                status_code, data = 0, {}
                logger.debug("Hermes 工作 %s 問狀態失敗：%s", spec.job_id, exc)
            status = ""
            if status_code == 200:
                errors, body = 0, data
                status = str(data.get("status") or "")
                if status in TERMINAL:
                    return ("timeout" if stopped_at is not None else status), body
                if status == "unknown":
                    await self._resolve_unknown(spec.job_id, run_id, data, spec.profile)
                    return "lost", body
            else:
                errors += 1
                if errors >= self.settings.job_max_poll_errors:
                    logger.warning("Hermes 工作 %s 連續 %d 次問不到狀態，放棄", spec.job_id, errors)
                    await self.stop(spec.job_id)
                    return "lost", body
            now = self._clock()
            # 花費要算上下一次請求的量（約等於上一次的預扣估計）：寫報告那一輪也要過轉送端點的預算檢查
            near = spec.wrap_up_at is not None and (
                now - started >= spec.wrap_up_at * spec.max_seconds
                or relay_job.spent_usd + relay_job.last_estimate_usd >= spec.wrap_up_at * spec.budget_usd)
            if not wrapped and stopped_at is None and near and status == "running":
                wrapped = await self.steer(spec.job_id, spec.wrap_up_text)   # Hermes 只在 running 時收；沒收下下一輪再送
            if stopped_at is None and now >= deadline:
                logger.warning("Hermes 工作 %s 超過 %.0f 秒，叫停", spec.job_id, spec.max_seconds)
                await self.stop(spec.job_id)
                stopped_at = now
            elif stopped_at is not None and now - stopped_at >= self.settings.job_stop_grace_seconds:
                return "timeout", body
            await self._sleep(spec.poll_seconds or self.settings.job_poll_seconds)

    async def _resolve_unknown(self, job_id: str, run_id: str, data: dict[str, Any], profile: Optional[str] = None) -> None:
        """Hermes 重開後 run 變成 unknown（不會自己結束）：照它要的兩個欄位回一次，那個 session 才能再用。"""
        logger.warning("Hermes 工作 %s 的 run 變成 unknown（Hermes 重開過），放棄這件", job_id)
        payload = {key: data.get(key) for key in ("admission_id", "execution_generation")}
        try:
            status, reply, _ = await self._request("POST", f"/v1/runs/{run_id}/resolve-unknown", profile=profile,
                                                   json=payload)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Hermes 工作 %s 的 resolve-unknown 沒送到：%s", job_id, exc)
            return
        if status != 200:
            logger.warning("Hermes 工作 %s 的 resolve-unknown 被拒：HTTP %s（%s）", job_id, status, self._code(reply))

    async def _settled(self, job: RelayJob) -> bool:
        waited = 0.0
        while job.settling > 0 and waited < self.settings.job_settle_wait_seconds:
            await self._sleep(0.2)
            waited += 0.2
        if job.settling > 0:
            logger.warning("Hermes 工作還有 %d 筆轉送沒送完或結算沒寫完，花費可能少算（以用量帳為準）", job.settling)
            return False
        return True

    async def _delete_once(self, session_id: str, profile: Optional[str] = None) -> str:
        """刪一次 session：回 `deleted`（刪了，或本來就沒有）、`busy`（回合還在跑，或 Hermes 回 5xx：刪得太早也會，
        晚點可以再試）、`failed`（連不上或其他錯誤，記警告）。"""
        try:
            status, data, _ = await self._request("DELETE", f"/api/sessions/{session_id}", profile=profile)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Hermes 工作 %s 的 session 刪不掉：%s", session_id, exc)
            return "failed"
        if (status == 409 and self._code(data) == "session_active_turn") or status >= 500:
            return "busy"
        if status not in (200, 404):
            logger.warning("Hermes 工作 %s 的 session 刪不掉：HTTP %s（%s）", session_id, status, self._code(data))
            return "failed"
        return "deleted"

    async def _delete_session(self, session_id: str, profile: Optional[str] = None) -> None:
        for _attempt in range(_DELETE_ATTEMPTS):
            if await self._delete_once(session_id, profile) != "busy":
                return
            await self._sleep(2.0)    # 回合還在收尾（刪得太早也可能回 5xx）
        logger.warning("Hermes 工作 %s 的 session 試了 %d 次都沒刪成（回合還在跑或 Hermes 回錯），沒刪", session_id, _DELETE_ATTEMPTS)

    async def purge_chat_sessions(self) -> int:
        """bot 重啟後清掉對話 profile 裡上次留下的 session（工作編號 `chat-<uuid>` 的；這個行程正在跑的不動），回刪了幾個。
        沒設對話的金鑰不做；列不出來、刪不掉只記警告。"""
        profile = self.settings.chat_profile
        if not self.settings.chat_api_key:
            return 0
        try:
            leftover = await self._chat_session_ids(profile)
        except (HermesError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Hermes 對話 profile 的 session 列不出來，這次不清：%s", exc)
            return 0
        removed, busy = 0, []
        for session_id in leftover:
            outcome = await self._delete_once(session_id, profile)
            removed += outcome == "deleted"
            if outcome == "busy":
                busy.append(session_id)
        if busy:
            # 還在跑的刪不掉。Hermes 沒有照 session 叫停的 API，但轉送端點重啟後不認得那幾件、拒絕它們打 Claude，
            # 很快就會停：等一下再刪一次
            await self._sleep(self.settings.job_stop_grace_seconds)
            for session_id in busy:
                if self.jobs.get(session_id) is None and await self._delete_once(session_id, profile) == "deleted":
                    removed += 1
        if leftover:
            logger.info("清掉 Hermes 對話 profile 上次留下的 session：%d 個（找到 %d 個）", removed, len(leftover))
        return removed

    async def _chat_session_ids(self, profile: str) -> list[str]:
        """對話 profile 裡的 session，只留對話工作開的（`chat-<uuid>`）、而且不是這個行程正在跑的。"""
        found: list[str] = []
        for page in range(_PURGE_PAGES):
            status, data, _ = await self._request(
                "GET", f"/api/sessions?limit={_PURGE_PAGE_SIZE}&offset={page * _PURGE_PAGE_SIZE}", profile=profile)
            if status != 200:
                raise HermesError(status, self._code(data))
            rows = data.get("data") if isinstance(data.get("data"), list) else []
            found += [str(row.get("id") or "") for row in rows if isinstance(row, dict)]
            if not data.get("has_more") or not rows:
                break
        return [sid for sid in dict.fromkeys(found) if _CHAT_SESSION.fullmatch(sid) and self.jobs.get(sid) is None]

    async def _control(self, run_id: Optional[str], job_id: str, action: str, body: Optional[dict[str, Any]] = None,
                       profile: Optional[str] = None) -> bool:
        if run_id is None:
            return False
        try:
            status, data, _ = await self._request("POST", f"/v1/runs/{run_id}/{action}", profile=profile, json=body)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning("Hermes 工作 %s 的 %s 沒送到：%s", job_id, action, exc)
            return False
        if status != 200:
            logger.warning("Hermes 工作 %s 的 %s 被拒：HTTP %s（%s）", job_id, action, status, self._code(data))
            return False
        return True

    async def steer(self, job_id: str, text: str) -> bool:
        run_id, profile = self._runs.get(job_id, (None, None))
        return await self._control(run_id, job_id, "steer", {"input": text}, profile)

    async def stop(self, job_id: str) -> bool:
        run_id, profile = self._runs.get(job_id, (None, None))
        return await self._control(run_id, job_id, "stop", profile=profile)

    async def cleanup(self, job_id: str, run_id: Optional[str] = None, profile: Optional[str] = None) -> None:
        """盡力叫停、等它真的停下（最多 `job_stop_grace_seconds`）、再刪 session（回合還在跑時刪會被拒）；叫不到、
        刪不掉都只記警告。"""
        known_run, known_profile = self._runs.get(job_id, (None, None))
        run_id, profile = run_id or known_run, profile if profile is not None else known_profile
        check_job_id(job_id)
        if await self._control(run_id, job_id, "stop", profile=profile):
            started = self._clock()
            while self._clock() - started < self.settings.job_stop_grace_seconds:
                try:
                    status_code, data, _ = await self._request("GET", f"/v1/runs/{run_id}", profile=profile)
                except (aiohttp.ClientError, asyncio.TimeoutError):
                    status_code, data = 0, {}
                if status_code != 200 or str(data.get("status") or "") in TERMINAL:
                    break
                # 問得勤一點：關機時收尾只有幾秒，照平常的間隔等，常常還沒刪 session 就被取消
                await self._sleep(_CLEANUP_POLL_SECONDS)
        await self._delete_session(job_id, profile)


# ── 工作表 ────────────────────────────────────────────────────────────
_TABLE = qualified(CLOUD_LLM, "hermes_jobs")
_COLUMNS = ("job_id", "kind", "workspace", "user_id", "thread_id", "model", "status", "topic", "budget_usd", "max_seconds",
            "spent_usd", "run_id", "result", "created_at", "started_at", "finished_at")
_UPDATABLE = frozenset({"status", "topic", "budget_usd", "spent_usd", "run_id", "result", "started_at", "finished_at"})
_DDL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
  job_id      TEXT PRIMARY KEY,
  kind        TEXT NOT NULL,
  workspace   TEXT NOT NULL,
  user_id     BIGINT,
  thread_id   BIGINT,
  model       TEXT NOT NULL,
  status      TEXT NOT NULL,
  topic       TEXT,
  budget_usd  DOUBLE PRECISION NOT NULL,
  max_seconds INTEGER NOT NULL,
  spent_usd   DOUBLE PRECISION NOT NULL DEFAULT 0,
  run_id      TEXT,
  result      TEXT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  started_at  TIMESTAMPTZ,
  finished_at TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS hermes_jobs_status_idx ON {_TABLE} (status, created_at);
"""
_SQL_ADD = (f"INSERT INTO {_TABLE} ({', '.join(_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_COLUMNS))})")
_SQL_GET = f"SELECT {', '.join(_COLUMNS)} FROM {_TABLE} WHERE job_id = %s"
_SQL_WITH_STATUS = f"SELECT {', '.join(_COLUMNS)} FROM {_TABLE} WHERE status = %s ORDER BY created_at, job_id"
_SQL_WITH_STATUSES = f"SELECT {', '.join(_COLUMNS)} FROM {_TABLE} WHERE status = ANY(%s) ORDER BY created_at, job_id"
#: 下一件要跑的：交辦研究排在夜間前面，同種的先來先跑
_SQL_NEXT = (f"SELECT {', '.join(_COLUMNS)} FROM {_TABLE} WHERE status = 'queued'"
             " ORDER BY (kind <> 'research'), created_at, job_id LIMIT 1")
_SQL_EXPIRE = (f"UPDATE {_TABLE} SET status = 'cancelled', topic = NULL, finished_at = %s"
               " WHERE status = 'quoted' AND created_at < %s")
_SQL_CANCEL_THREAD = (f"UPDATE {_TABLE} SET status = 'cancelled', topic = NULL, finished_at = %s"
                      " WHERE thread_id = %s AND status IN ('quoted', 'queued')")
_SQL_RUNNING_THREAD = f"SELECT {', '.join(_COLUMNS)} FROM {_TABLE} WHERE thread_id = %s AND status = 'running'"
_SQL_IDS_SINCE = f"SELECT job_id FROM {_TABLE} WHERE kind = %s AND created_at >= %s ORDER BY created_at, job_id"
_SQL_BEFORE = (f"SELECT count(*) FROM {_TABLE} t, {_TABLE} me WHERE me.job_id = %s AND t.status = 'queued'"
               " AND t.job_id <> me.job_id AND ((t.kind = 'research') > (me.kind = 'research')"
               " OR ((t.kind = 'research') = (me.kind = 'research') AND (t.created_at, t.job_id) < (me.created_at, me.job_id)))")

class HermesStoreError(RuntimeError):
    """連不上資料庫、SQL 出錯。"""


@dataclass(frozen=True)
class HermesJob:
    job_id: str
    kind: str                     # research／nightly
    workspace: str
    user_id: Optional[str]
    thread_id: Optional[int]
    model: str
    status: str                   # quoted／queued／running／done／failed／interrupted／cancelled
    topic: Optional[str]
    budget_usd: float
    max_seconds: int
    spent_usd: float = 0.0
    run_id: Optional[str] = None
    result: Optional[str] = None
    created_at: Optional[Any] = None
    started_at: Optional[Any] = None
    finished_at: Optional[Any] = None


_store_errors = db_errors(HermesStoreError)


class HermesJobStore(PgStore):
    DDL = _DDL
    SCHEMA = CLOUD_LLM

    @staticmethod
    def _row(row) -> HermesJob:
        values = dict(zip(_COLUMNS, row))
        for key in ("budget_usd", "spent_usd"):
            values[key] = float(values[key] or 0.0)
        values["max_seconds"] = int(values["max_seconds"])
        values["thread_id"] = int(values["thread_id"]) if values["thread_id"] is not None else None
        # 表裡的 Discord id 一律存整數；程式這邊（Charge.user_id）照舊是字串
        values["user_id"] = str(values["user_id"]) if values["user_id"] is not None else None
        return HermesJob(**values)

    @staticmethod
    def _params(job: HermesJob) -> tuple:
        values = {column: getattr(job, column) for column in _COLUMNS}
        values["user_id"] = int(values["user_id"]) if values["user_id"] not in (None, "") else None
        return tuple(values[column] for column in _COLUMNS)

    @_store_errors
    def add(self, job: HermesJob) -> None:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD, self._params(job))

    @_store_errors
    def get(self, job_id: str) -> Optional[HermesJob]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_GET, (job_id,))
            row = cur.fetchone()
        return self._row(row) if row else None

    @_store_errors
    def update(self, job_id: str, expect: Optional[Any] = None, **fields: Any) -> bool:
        unknown = set(fields) - _UPDATABLE
        if unknown:
            raise ValueError(f"hermes_jobs 不能改這些欄位：{sorted(unknown)}")
        if not fields:
            return False
        self._ensure_tables()
        columns = sorted(fields)
        sql = f"UPDATE {_TABLE} SET {', '.join(f'{c} = %s' for c in columns)} WHERE job_id = %s"
        params: tuple = (*(fields[c] for c in columns), job_id)
        if expect is not None:
            sql += " AND status = ANY(%s)"
            params += ([expect] if isinstance(expect, str) else list(expect),)
        with self._cursor(commit=True) as cur:
            cur.execute(sql, params)
            return cur.rowcount > 0

    @_store_errors
    def expire_quotes(self, before: Any, now: Any) -> int:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_EXPIRE, (now, before))
            return cur.rowcount

    @_store_errors
    def cancel_for_thread(self, thread_id: int, now: Any) -> list[HermesJob]:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_CANCEL_THREAD, (now, int(thread_id)))
            cur.execute(_SQL_RUNNING_THREAD, (int(thread_id),))
            return [self._row(row) for row in cur.fetchall()]

    @_store_errors
    def next_queued(self) -> Optional[HermesJob]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_NEXT)
            row = cur.fetchone()
        return self._row(row) if row else None

    @_store_errors
    def with_status(self, status: str) -> list[HermesJob]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_WITH_STATUS, (status,))
            return [self._row(row) for row in cur.fetchall()]

    @_store_errors
    def with_statuses(self, statuses: Iterable[str]) -> list[HermesJob]:
        """這幾種狀態的工作，一句查完（同一份快照）：分幾次查的話，中間有一件往前換了狀態，會兩份清單各出現一次。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_WITH_STATUSES, (list(statuses),))
            return [self._row(row) for row in cur.fetchall()]

    @_store_errors
    def ids_since(self, kind: str, since: datetime) -> list[str]:
        """這段時間開過的這一種工作的編號（不管狀態）：照工作編號讀用量帳就是這段時間花了多少（預扣中、重啟中斷的也算）。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_IDS_SINCE, (kind, since))
            return [str(row[0]) for row in cur.fetchall()]

    @_store_errors
    def queued_before(self, job_id: str) -> int:
        """排在這件前面的還有幾件（交辦研究排在夜間前面）。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_BEFORE, (job_id,))
            return int(cur.fetchone()[0])


async def unspent_promises(store: HermesJobStore, ledger: Any, *, kinds: Iterable[str],
                           quoted_after: Optional[datetime] = None, exclude: Optional[str] = None
                           ) -> dict[Optional[str], float]:
    """答應給 Hermes 工作、還沒花掉的錢，照乾爹分（夜間工作的鍵是 None）：報價（`quoted_after` 之後開的才算，沒給就不算）與
    排著的算整個預算，跑著的算預算減掉用量帳上那件已花的（照那件的工作區讀，預扣中的也算在已花裡）。交辦研究與夜間從同一個
    這期總額拿錢，算還剩多少時兩邊都要扣掉對方答應出去的。讀不到工作表丟 `HermesStoreError`、讀不到帳丟用量帳的 `LedgerError`。"""
    kinds = frozenset(kinds)
    jobs = await asyncio.to_thread(store.with_statuses, ("quoted", "queued", "running"))
    jobs = [job for job in jobs if job.kind in kinds and job.job_id != exclude
            and not (job.status == "quoted" and (quoted_after is None or job.created_at < quoted_after))]
    running = [job for job in jobs if job.status == "running"]
    spent: dict[str, float] = {}
    for workspace in sorted({job.workspace for job in running}):
        refs = [job.job_id for job in running if job.workspace == workspace]
        spent.update({ref: usage.usd for ref, usage in (await ledger.ausage_by_refs(refs, workspace=workspace)).items()})
    promised: dict[Optional[str], float] = {}
    for job in jobs:
        left = job.budget_usd - spent.get(job.job_id, 0.0) if job.status == "running" else job.budget_usd
        promised[job.user_id] = promised.get(job.user_id, 0.0) + max(0.0, left)
    return promised


async def interrupt_running(store: HermesJobStore, runner: Any, *, kind: str,
                            spent: Callable[[HermesJob], Awaitable[float]], now: datetime) -> list[tuple[HermesJob, float]]:
    """bot 啟動時收掉上次跑到一半的這一種工作：工作表還標著跑中的改成中斷（比對還是跑中才改）、花費記成 `spent(job)`
    （呼叫端照用量帳讀，讀不到用工作表上記的）、題目清掉，再請 Hermes 那邊叫停、刪 session（`runner.cleanup`）。
    一件收不掉只記一筆，不影響其他件。回收掉的那幾件與各自的花費（貼回串、記 log 由呼叫端做）；讀不到工作表丟
    `HermesStoreError`。"""
    done: list[tuple[HermesJob, float]] = []
    for job in await asyncio.to_thread(store.with_status, "running"):
        if job.kind != kind:
            continue
        try:
            usd = await spent(job)
            await asyncio.to_thread(store.update, job.job_id, expect="running", status="interrupted", topic=None,
                                    spent_usd=usd, result="interrupted", finished_at=now)
            await runner.cleanup(job.job_id, run_id=job.run_id)
        except Exception:  # 邊界：一件收不掉不影響其他件，也不擋工作者與排程啟動
            logger.exception("Hermes 工作：重啟時 %s 收不掉", job.job_id)
            continue
        done.append((job, usd))
    return done


@dataclass(frozen=True)
class RecordedRun:
    """`run_recorded` 跑完的一件：Hermes 交回的結果（跑的時候出錯是 None）、記進工作表的花費、用量帳上那筆（讀不到是 None）。"""

    result: Optional[JobResult]
    spent_usd: float
    usage: Any = None

    @property
    def outcome(self) -> str:
        """工作表 `result` 欄記的：Hermes 的狀態，跑的時候出錯是 `error`。"""
        return self.result.status if self.result is not None else "error"


async def run_recorded(store: HermesJobStore, runner: Any, spec: JobSpec, *,
                       usage: Callable[[str], Awaitable[Any]], now: Callable[[], datetime], reraise: bool,
                       label: str, log: logging.Logger = logger) -> RecordedRun:
    """跑一件工作表上已經標成跑中的工作，結果記回工作表：開成時記 run id（重啟收尾用）、跑完照用量帳讀花費、比對還是跑中才
    改成做完或失敗、清題目。`usage(job_id)` 回用量帳上那件的一筆（有 `usd`；讀不到回 None）；花費照 Hermes 那件記到的，
    結算沒寫完時以用量帳為準。

    只有 `runner.run` 那一步出錯算這件失敗：收掉 Hermes 那邊、照用量帳記花費、標失敗，`reraise` 時再往外丟，不然記一筆
    ERROR、回結果是 None 的那份。報告怎麼組、貼不貼由呼叫端在這之後做：組報告出錯不會讓一件已經做完的工作被收掉、標成失敗。
    工作表寫不進去只記警告（那一列留在跑中，下次重啟標成中斷）。log 寫在呼叫端給的 `log`，開頭是 `label`。"""
    run_ids: list[str] = []

    async def save_run_id(value: str) -> None:
        run_ids.append(value)
        try:
            await asyncio.to_thread(store.update, spec.job_id, run_id=value)
        except HermesStoreError as exc:   # 只有重啟時收掉 Hermes 那邊要用；記不進去不影響這一件
            log.warning("%s：%s 的 run id 記不進工作表：%s", label, spec.job_id, exc)

    async def finish(run: RecordedRun) -> RecordedRun:
        status = "done" if run.result is not None and run.result.answered else "failed"
        try:
            await asyncio.to_thread(store.update, spec.job_id, expect="running", status=status, topic=None,
                                    spent_usd=run.spent_usd, result=run.outcome, finished_at=now())
        except HermesStoreError as exc:   # 這一列留在跑中，下次重啟會標成中斷
            log.warning("%s：%s 的結果寫不進工作表：%s", label, spec.job_id, exc)
        return run

    try:
        result = await runner.run(spec, on_started=save_run_id)
    except asyncio.CancelledError:
        raise
    except Exception:  # 邊界：開跑後出錯都要收掉 Hermes 那邊、記下花費，不讓這件卡在跑中、額度一直被預留；不往外丟只給一次跑一件的工作者：那件記成失敗、接著跑下一件
        if not reraise:
            log.exception("%s：%s 跑的時候出錯", label, spec.job_id)
        await runner.cleanup(spec.job_id, run_id=run_ids[0] if run_ids else None)
        record = await usage(spec.job_id)
        run = await finish(RecordedRun(None, record.usd if record is not None else 0.0, record))
        if reraise:
            raise
        return run
    record = await usage(spec.job_id)
    spent = result.spent_usd if result.cost_complete or record is None else record.usd
    return await finish(RecordedRun(result, spent, record))
