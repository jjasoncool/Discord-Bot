"""LLM 系統級設定模型與載入工具。"""

from __future__ import annotations

import json
import logging
import os
import shlex
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Literal, Optional, Sequence, Tuple
from urllib.parse import quote_plus

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from sys_settings.paths import LOGS_DIR, SYS_SETTINGS_DIR, prompt_file
from utils.safe_write import JsonChange, NotWrittenError, edit_json_text, update_text

logger = logging.getLogger(__name__)

#: 思考強度可以填的值（模型模板的 reasoning_effort），由強到弱。每顆模型只收其中幾個、收到不認得的會讓整個請求失敗，
#: 所以送出前照設定檔的 `reasoning_efforts`（那顆模型收哪些）換成它收的那一級（`fit_reasoning_effort`）；
#: 設定檔頂層與插話開關共用這一份
ReasoningEffort = Literal["xhigh", "high", "medium", "low"]
#: 由強到弱的順序：要的那一級模型不收時，往下找它收的第一個
REASONING_EFFORT_ORDER: tuple[str, ...] = ("xhigh", "high", "medium", "low")


#: 夜間資料庫交給線上模型（經 Hermes）的思考強度：跟本地模板的 `ReasoningEffort` 分開，那邊放寬不會帶到這裡；
#: 只列用過的值，要加別的先核對那顆線上模型收不收
ClaudeReasoningEffort = Literal["medium", "low"]


def fit_reasoning_effort(wanted: str | None, accepted: Sequence[str] | None) -> str | None:
    """要的思考強度換成這顆模型收的：收就照用；不收就照 `REASONING_EFFORT_ORDER` 往下找它收的第一個。
    回 None＝不帶強度（用模型模板的預設）：沒有要求、模型沒登記（`accepted` 是 None）、要的值不在順序表上、
    或往下已經沒有它收的。只往下不往上：強度調低是為了少想一點，換成更強的會想更久。"""
    if not wanted or accepted is None or wanted not in REASONING_EFFORT_ORDER:
        return None
    start = REASONING_EFFORT_ORDER.index(wanted)
    return next((level for level in REASONING_EFFORT_ORDER[start:] if level in accepted), None)

#: 可熱更新的模型設定檔（哪個後端、哪些模型、Claude 的清單與價格）
LLM_RUNTIME_CONFIG_PATH = str(SYS_SETTINGS_DIR / "llm_runtime_config.json")


def model_key(name: str | None) -> str:
    """比對本地模型名稱用的鍵：去掉前後空白與自己登記的模型前面的 `user.`。設定檔裡審核模型、換入清單寫的是帶 `user.` 的
    名稱，後端的 health 與模型清單回的不帶，不經這裡就比不到；設定檔的驗證、後端的狀態、主控台比名稱都用這一份。"""
    return (name or "").strip().removeprefix("user.").strip()


class LLMServiceSettings(BaseSettings):
    """LLM 服務層設定（可由 env/dotenv 覆寫；後端不限）。"""

    llm_base_url: str = Field(
        default="http://192.168.56.1:11434",
        validation_alias="LLM_BASE_URL",
    )
    llm_model: str = Field(
        default="gemma4:26b",
        validation_alias="LLM_MODEL",
    )
    llm_timeout: int = Field(
        default=300,
        validation_alias="LLM_TIMEOUT",
    )
    #: 拿著 GPU 閘門算 embedding（聊天記憶寫入、情報搜尋算向量）時，單次請求、排隊等 embedding 名額、
    #: 載入模型各最多等幾秒，而且不重試（`make_safe_llm_embedding(holding_gpu_gate=True)`）。正常一批不到幾秒；
    #: 等滿 llm_timeout 再重試等於整段佔著顯示卡，插話與 /askai 全卡（2026-10-09 Lemonade 卡住時卡了一個多小時）
    gated_embed_timeout: int = Field(
        default=60,
        validation_alias="GATED_EMBED_TIMEOUT",
    )
    pgvector_host: str = Field(
        default="pgvector",
        validation_alias="PGVECTOR_HOST",
    )
    pgvector_port: int = Field(
        default=5432,
        validation_alias="PGVECTOR_PORT",
    )
    pgvector_db: str = Field(
        default="discord_data",
        validation_alias="PGVECTOR_DB",
    )
    pgvector_user: str = Field(
        validation_alias="PGVECTOR_USER",
    )
    pgvector_password: str = Field(
        validation_alias="PGVECTOR_PASSWORD",
    )
    #: 連 pgvector 最多等幾秒（只管建立連線，不管查詢跑多久）
    pgvector_connect_timeout_seconds: int = 5
    llm_context_safety_rules_path: str = Field(
        default=prompt_file("llm_context_safety_rules.json"),
    )
    # 可熱更新模型設定：直接修改此 JSON 檔即可生效（無須重啟容器）
    llm_runtime_model_path: str = Field(
        default=LLM_RUNTIME_CONFIG_PATH,
    )

    default_temperature: float = 0.85
    default_top_p: float = 0.9
    #: 請求帶思考預算時，預算用完、後端強制收尾前插在思考最後的一句。寫中文：主模型思考多用英文，被切時常還沒在思考裡
    #: 打好中文稿，最後一句是英文的話回答容易跟著夾英文字。拿不定時要它選最保守的：插話重播量過，叫它「寫出要送出的
    #: 內容」時被切的輪次多半硬開口，改成這句才拉回一些（插話最保守的是 [PASS]）
    reasoning_budget_message: str = (
        "\n\n時間到了，不再想了：照目前想到的下決定，用規定的格式寫出結果；還拿不定的，就選規定裡最保守的那個。\n")

    context_open_tag: str = "<context_json>"
    context_close_tag: str = "</context_json>"
    latest_open_tag: str = "<latest_user_message>"
    latest_close_tag: str = "</latest_user_message>"

    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
        env_file=".env",
        env_file_encoding="utf-8",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """允許 init > env > dotenv > file secrets 的覆寫順序。"""
        return (init_settings, env_settings, dotenv_settings, file_secret_settings)

    def pgvector_connect(self):
        """開一條 pgvector 連線（psycopg2）。

        **憑證的擁有者負責提供連線方式**——原本專案有六處各自
        `psycopg2.connect(host=..., port=..., dbname=..., user=..., password=...)`，
        五個參數一字不差地抄了六遍。改連線池、加 timeout、換驅動時要記得改六個地方，
        而漏掉的那個不會報錯、只會行為不一致。

        連線有等待上限：資料庫卡住而不是拒絕連線時（主機沒回應、連線數滿了在排隊），沒有上限的話呼叫的那條執行緒
        會一直掛著，池子裡的執行緒被這樣佔滿，別的功能跟著排隊。

        延後 import psycopg2：讓沒裝驅動的環境（單元測試）也能匯入本設定模組。
        """
        import psycopg2

        return psycopg2.connect(
            host=self.pgvector_host,
            port=self.pgvector_port,
            dbname=self.pgvector_db,
            user=self.pgvector_user,
            password=self.pgvector_password,
            connect_timeout=self.pgvector_connect_timeout_seconds,
        )

    @contextmanager
    def pgvector_cursor(self, *, commit: bool = False):
        """借一個 pgvector cursor，用完自動關連線。

        `commit=True` 時把整段包進交易（psycopg2 的 `with conn` 語意：正常結束就
        commit、拋例外就 rollback）。**憑證的擁有者一併提供存取方式**——不然每個
        呼叫端都要自己寫「開連線 → try → finally close」，`ai_interactions_store` 和
        `llm.persona.agent.store` 就各自抄了好幾份。
        """
        conn = self.pgvector_connect()
        try:
            if commit:
                with conn, conn.cursor() as cur:
                    yield cur
            else:
                with conn.cursor() as cur:
                    yield cur
        finally:
            conn.close()

    def pgvector_vector_store(self, *, table_name: str, embed_dim: int, hybrid_search: bool = True):
        """建 LlamaIndex 的 PGVectorStore；聊天、成員資料、檢索三個向量庫都從這裡拿。

        借出連線前先確認它還活著（`pool_pre_ping`）：資料庫會把閒置太久的連線關掉，池子不知道，
        下一個拿到那條連線的操作必定失敗；成員偏好寫入曾因此在「先刪舊的、再寫新的」中間失敗而丟資料。
        延後 import llama_index：讓沒裝它的環境也能匯入本設定模組。
        """
        from llama_index.vector_stores.postgres import PGVectorStore

        return PGVectorStore.from_params(
            database=self.pgvector_db,
            host=self.pgvector_host,
            password=self.pgvector_password,
            port=self.pgvector_port,
            user=self.pgvector_user,
            table_name=table_name,
            embed_dim=embed_dim,
            hybrid_search=hybrid_search,
            create_engine_kwargs={"pool_pre_ping": True},
        )

    def build_pgvector_database_url(self) -> str:
        """由 PGVECTOR_* 參數在程式內組裝 asyncpg 連線字串。"""
        encoded_user = quote_plus(self.pgvector_user)
        encoded_password = quote_plus(self.pgvector_password)
        return (
            f"postgresql+asyncpg://{encoded_user}:{encoded_password}"
            f"@{self.pgvector_host}:{self.pgvector_port}/{self.pgvector_db}"
        )


@contextmanager
def pg_savepoint(cur, name: str = "item"):
    """在交易裡開一個保存點包住一段寫入：這段失敗就只撤回這一段，交易回到可用狀態，可以接著寫下一段。

    PostgreSQL 的交易裡一句在伺服器端出錯，之後每一句都會被拒（current transaction is aborted），連 commit 都只會回滾；
    逐筆寫一批、想略過壞的那筆，就要每筆一個保存點。例外照樣往外丟：略過、記 log 還是整批放棄由呼叫端決定
    （連線斷了的話撤回那句也會失敗，丟出來的就是連線錯誤）。失敗後也 RELEASE，不然每壞一筆就多疊一層子交易。
    SAVEPOINT／RELEASE 之後 `cur.rowcount` 會變成 -1，要用筆數就在區段裡、資料語句之後馬上讀。
    交易本身（開、commit、rollback）照舊由呼叫端或 `pgvector_cursor(commit=True)` 管。
    """
    if not name.isidentifier():
        raise ValueError(f"保存點名稱只能是識別字：{name!r}")
    cur.execute(f"SAVEPOINT {name}")
    done = False
    try:
        yield
        done = True
    finally:
        if not done:
            cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
        cur.execute(f"RELEASE SAVEPOINT {name}")


class LLMContextSafetyRules(BaseModel):
    """LLM 對於不可信上下文的安全規則。"""

    system_safety_prompt: str
    untrusted_context_intro: str
    image_instruction_prompt: str
    impression_moderation_system_prompt: str
    impression_moderation_user_prompt_template: str
    impression_moderation_schema_hint: dict[str, str]


class BackendProfile(BaseModel):
    """單一後端的設定 profile。

    `extra_body`：只有這家後端認得、每個對話請求都帶的欄位，原樣併進 request body
      （例：Lemonade 的 `cache_prompt`、Ollama 的 `keep_alive`）。思考開關與強度不寫這裡，
      寫在頂層的 `think`／`reasoning_effort`，由 `llm.client.backend_admin.chat_style_for` 翻成這家的寫法；
      這裡寫了不會送出、記一筆警告；這家收不到的欄位（例：Ollama 的 `options`）也一樣。

    `model_load_options`：server admin API 用的 per-model 載入參數
      （目前只 Lemonade 有用，bot 啟動或第一次呼叫某 model 時 push 到
      `/api/v1/load`，避免每次調 ctx_size 都要去 Lemonade UI 手動設）。
      key 是 model id，value 是 Lemonade `recipe_options` dict（如
      `{"ctx_size": 12288}`）。Ollama / vLLM 在這個欄位就空著（Ollama 的 OpenAI 相容端點收不到上下文長度，
      要在 Modelfile 設；vLLM 是 server 啟動參數）。不可放讀字模型（設定檔驗證擋）：寫了每個對它的請求都會先推一次載入、
      還存進後端的設定；讀字模型的載入參數寫在 `ocr_load_options`。

    `swap_in_models`：不常駐、要用時才換進來的模型（例：印象審核的小模型）。後端同時能載的對話模型格子
      都被主模型與讀字模型佔著、顯示卡也放不下第三顆時，這幾顆的請求由 `LLMService` 拿著顯示卡閘門
      卸掉主模型、載入它、送完、卸掉、載回主模型（同一段時間排隊的請求共用一次換入）。只有能載入與卸載的
      後端做得到，其他後端照一般請求送。不可放主模型、讀字模型（讀字模型要常駐，換入用完就卸掉）。

    `ocr_load_options`：讀字模型的載入參數，key 是那顆模型的名稱、value 是 Lemonade 的載入參數。有這一筆就表示「這顆要這樣載」，
      不管它現在是不是讀字模型（主控台清空讀字模型、換讀字模型時留著）：bot 自己載它（模型常駐、主控台）一律照這一份、
      不存進後端的設定；請求路徑不看它。這版後端載入失敗會把全部模型卸掉，所以設定檔驗證擋寫錯的（見 `_ocr_load_options_are_safe`）。

    `resident_models`：群主勾的常駐模型（名稱照後端清單的 id）：bot 載著、釘選，不見了滿兩分鐘自己載回（`services.model_residency`）。
      主控台「模型」勾選與取消會改這一欄（只改這一欄的那幾行），群主手改也照樣生效。跟換入清單不能重疊（設定檔驗證擋：
      換入用完就卸掉、兩分鐘後常駐又載回來）。放在後端的 profile 裡：常駐是那家後端的能力，名稱也是那家的。
    """

    extra_body: dict[str, Any] = Field(default_factory=dict)
    model_load_options: dict[str, dict[str, Any]] = Field(default_factory=dict)
    swap_in_models: list[str] = Field(default_factory=list)
    resident_models: list[str] = Field(default_factory=list)
    ocr_load_options: dict[str, dict[str, Any]] = Field(default_factory=dict)


#: Lemonade 啟動 llama-server 時自己帶的旗標：`llamacpp_args` 再寫一次就重複，多半起不來（載入失敗會清空全部模型）
LEMONADE_MANAGED_FLAGS = frozenset({
    "-m", "--model", "-c", "--ctx-size", "-dev", "--device", "--port", "--host", "--jinja", "--metrics",
    "-lv", "--log-verbosity", "--mmproj", "--embedding", "--embeddings", "--reranking", "--rerank",
})
#: 載入參數裡不能寫的 key：模型名稱、存不存、釘不釘由 bot 決定（寫在參數裡會蓋掉 bot 給的）
_OCR_LOAD_RESERVED_KEYS = ("model_name", "save_options", "pinned")


class ClaudeModelPrice(BaseModel):
    """每百萬 token 的美元價格。短、長快取沿用原欄位名，OpenAI 依序對應 30 分鐘與 12 小時。"""

    model_config = ConfigDict(allow_inf_nan=False)
    input: float = Field(gt=0)
    output: float = Field(gt=0)
    cache_read: float = Field(ge=0)
    cache_write_5m: float = Field(ge=0)
    cache_write_1h: float = Field(ge=0)
    image_input: float | None = Field(default=None, gt=0)

    @model_serializer(mode="wrap")
    def _serialize_price(self, serialize) -> dict[str, Any]:
        """沒有圖片單價的模型維持原來的報價和設定檔格式。"""
        data = serialize(self)
        if self.image_input is None:
            data.pop("image_input", None)
        return data


def _warn_unknown_fields(cls: type[BaseModel], data: Any, where: str) -> Any:
    """多寫或拼錯的欄位記一行警告、不採用，其他欄位照常生效（新版加的欄位舊版讀到也不會整份不採用）。"""
    if isinstance(data, dict):
        unknown = sorted(str(key) for key in data if key not in cls.model_fields)
        if unknown:
            logger.warning("llm_runtime_config.json 的 %s 有不認得的欄位，沒有採用（是不是拼錯）：%s", where, unknown)
    return data


class ClaudeBudget(BaseModel):
    """Claude 額度怎麼分（美元；一期＝結算日起的一個月）。每次用到都重讀（熱讀），改檔下一次用到就生效。

    一期的總額是一個池：`nightly_share_usd`、`sponsor_share_usd` 是起點、不是上限，`services.claude_usage` 每天照帳重算
    今天夜間能花多少、替乾爹留多少，這期沒花完的錢會自動往後挪，不會到期浪費。
    - `total_usd`：這期總額（訂閱附送的 API 額度）；任何一筆加上這期已用超過它就不送。
    - `sponsor_share_usd`：乾爹那份的起點，也是替乾爹留的錢（保留額）的上限；`nightly_share_usd`：夜間那份的起點
      （主控台顯示用，夜間實際能花多少照帳算；最後幾天放寬乾爹上限前，先替夜間留它平分到每一天 × 還能用幾天）。
    - `person_usd`：每位乾爹每期的上限（群主也算乾爹）；這期最後 `relax_last_days` 天放寬成「乾爹這期能用的（總額扣掉
      乾爹以外已用的、再扣替夜間留的後面幾天）÷ 這期用過的乾爹人數」（不會比 `person_usd` 少）：錢快到期了，留著也是浪費。
    - `reserve_floor_usd`、`reserve_factor`、`reserve_window_days`：保留額＝最近 `reserve_window_days` 天乾爹每天平均
      花的 × 這期剩幾天 × `reserve_factor`，最少 `reserve_floor_usd`（乾爹一陣子沒用也留一點；還能用的只剩今天時不套）。
    - `web_day_limit`、`web_night_limit`：Claude 網搜備援每天的基本次數：白天（夜間工作以外全部共用）與夜間工作各一份，
      錢多時往上加、不會比這個少。
    - `notice_ratios`：這期總額、每位乾爹的上限用到幾成提醒一次（由小到大，最大不超過 1）。

    多寫或拼錯的欄位不採用、記一行警告，其他欄位照常生效（新版加的欄位舊版讀到也不會整份不採用）；數字不合理（負的、
    每人上限或兩份起點比總額大、門檻不在 0～1）整份設定檔不採用、沿用上次讀到的。
    """

    model_config = ConfigDict(allow_inf_nan=False)

    total_usd: float = Field(200.0, ge=0)
    nightly_share_usd: float = Field(50.0, ge=0)
    sponsor_share_usd: float = Field(150.0, ge=0)
    person_usd: float = Field(10.0, ge=0)
    reserve_floor_usd: float = Field(20.0, ge=0)
    reserve_factor: float = Field(2.0, ge=0)
    reserve_window_days: int = Field(7, ge=1)
    relax_last_days: int = Field(7, ge=0)
    web_day_limit: int = Field(10, ge=0)
    web_night_limit: int = Field(40, ge=0)
    notice_ratios: tuple[float, ...] = (0.8, 1.0)

    @model_validator(mode="before")
    @classmethod
    def _note_unknown_fields(cls, data: Any) -> Any:
        return _warn_unknown_fields(cls, data, "claude.budget")

    @model_validator(mode="after")
    def _within_total(self) -> "ClaudeBudget":
        for name in ("person_usd", "sponsor_share_usd", "nightly_share_usd"):
            if getattr(self, name) > self.total_usd:
                raise ValueError(f"claude.budget.{name} 不可比 total_usd（{self.total_usd:g}）大")
        ratios = self.notice_ratios
        if any(not 0 < ratio <= 1 for ratio in ratios) or list(ratios) != sorted(set(ratios)):
            raise ValueError("claude.budget.notice_ratios 要是 0～1 之間、由小到大、不重複的數字")
        return self


#: Claude 做檔能做的格式（官方技能的名字就是格式名）
DocumentFormat = Literal["docx", "pdf", "pptx", "xlsx"]


class ClaudeDocumentFormat(BaseModel):
    """一種格式做一份的上限（`services.claude_documents`）。

    - `cap_usd`：這種格式一份最多花多少；開單時照選的格式加總預扣（只防失控，乾爹的個人額度照常擋）。
    - `max_seconds`：做一份最多幾秒（含續跑）。
    - `max_tokens`：每次請求的輸出上限（思考也算在裡面）；錢不夠時送出前再往下夾。
    - `effort`：思考強度（請求的 `output_config.effort`）；None＝不送，用模型預設。
    - `eta_minutes`：回答後面那行小字寫「大約幾分鐘」。
    """

    model_config = ConfigDict(allow_inf_nan=False)

    cap_usd: float = Field(gt=0)
    max_seconds: float = Field(300.0, gt=0)
    max_tokens: int = Field(40000, ge=1024)
    effort: str | None = Field(None, min_length=1)
    eta_minutes: int = Field(1, ge=1)

    @model_validator(mode="before")
    @classmethod
    def _note_unknown_fields(cls, data: Any) -> Any:
        return _warn_unknown_fields(cls, data, "claude.documents.formats")


def _default_document_formats() -> dict[str, ClaudeDocumentFormat]:
    return {"docx": ClaudeDocumentFormat(cap_usd=1.5), "pdf": ClaudeDocumentFormat(cap_usd=1.5),
            "pptx": ClaudeDocumentFormat(cap_usd=3.0, max_seconds=420.0, eta_minutes=2),
            "xlsx": ClaudeDocumentFormat(cap_usd=1.5)}


class ClaudeDocuments(BaseModel):
    """Claude 做檔（`services.claude_documents`）：bot 直接打 Anthropic，用程式執行加官方技能把交來的內容做成檔。
    每次用到都重讀（熱讀），改檔下一次開單就生效。

    - `model`：做檔固定用這一顆，不管對話選哪顆（要在 `claude.models` 上，不在就不開單、通知群主）。
    - `api_version`、`tool_version`、`betas`：請求的 `anthropic-version`、程式執行工具的版本、`anthropic-beta`（空的不帶）。
    - `cache`：請求頂層開自動快取（續跑時整段重送）。
    - `slots`：每個功能同時最多幾張在做（乾爹串、/askai 高階各算各的；等交檔的不算）。
    - `sponsor_chat`：乾爹串開放的格式（還要在 `formats` 裡有上限才算）；空的＝乾爹串不開做檔。
    - `askai_premium`：/askai 高階開放的格式（同上）；空的＝/askai 不開做檔（預設空的：/askai 做檔要在設定檔填上格式
      才開放）。
    - `formats`：每種格式的上限（`ClaudeDocumentFormat`）。
    - `min_start_usd`：乾爹或這期總額剩不到這麼多就不開單（第一次請求本身要的更多時照那個數，見下面兩項）。
    - `min_output_tokens`：錢只夠更小的輸出上限時不送：寫不完一份，送了也是白花。
    - `server_prompt_tokens`：伺服器替程式執行與技能加的提示詞大約幾個 token（請求本文裡看不到）；送出前估第一步的輸入
      要加上，估得比串流中的守門少，夾過的輸出上限一開始就會碰到守門。
    - `later_steps_usd`：每次請求替之後幾步留的錢：伺服器每跑一步都重讀前面的內容，守門照偏高的估計一步步加上去；送出前
      照剩的錢夾輸出上限時先扣掉這筆。開單時剩的錢要夠一次請求（第一步、這筆、`min_output_tokens` 的輸出），不夠就不開單。
    - `max_steps`：每種格式最多讓伺服器跑幾步工具；`max_requests`：每種格式最多送幾次（第一次加上續跑）。
    - `max_markdown_chars`：交來的內容最多幾字。`draft_max_chars` 保留相容舊設定，製作附件只用本輪文字。
    - `hold_max_seconds`：檔做好後等開單那一輪的回答貼完最多幾秒，過了照樣交。

    多寫或拼錯的欄位記一行警告、不採用；數字不合理（上限是 0 或負的）整份設定檔不採用、沿用上次讀到的。
    """

    model_config = ConfigDict(allow_inf_nan=False)

    model: str = Field("claude-sonnet-5-5", min_length=1)
    api_version: str = Field("2026-10-21", min_length=1)
    tool_version: str = Field("code_execution_20260521", min_length=1)
    betas: tuple[str, ...] = ()
    cache: bool = True
    slots: int = Field(2, ge=1)
    sponsor_chat: tuple[DocumentFormat, ...] = ("docx", "pdf", "pptx")
    askai_premium: tuple[DocumentFormat, ...] = ()
    formats: dict[DocumentFormat, ClaudeDocumentFormat] = Field(default_factory=_default_document_formats)
    min_start_usd: float = Field(0.2, gt=0)
    min_output_tokens: int = Field(4096, ge=1024)
    server_prompt_tokens: int = Field(5000, ge=0)
    later_steps_usd: float = Field(0.3, ge=0)
    max_steps: int = Field(12, ge=1)
    max_requests: int = Field(4, ge=1)
    max_markdown_chars: int = Field(60000, ge=1000)
    draft_max_chars: int = Field(30000, ge=1000)
    hold_max_seconds: float = Field(900.0, gt=0)

    @model_validator(mode="before")
    @classmethod
    def _note_unknown_fields(cls, data: Any) -> Any:
        return _warn_unknown_fields(cls, data, "claude.documents")

    def open_formats(self, feature: str) -> tuple[str, ...]:
        """那個功能開放的格式（乾爹串、/askai 高階各看自己那一欄；其他功能沒有，回空的）。還要在 `formats` 有上限才算數。"""
        if feature == "sponsor_chat":
            return tuple(self.sponsor_chat)
        if feature == "askai_premium":
            return tuple(self.askai_premium)
        return ()


class OnlineUpdatePolicy(BaseModel):
    """各家獨立。回復時保留新版的單價，讓已送出的工作仍能完成結算。"""

    model_config = ConfigDict(extra="forbid")
    strategy: Literal["smart", "auto", "manual"] = "smart"
    deferred: list[str] = Field(default_factory=list)
    previous: dict[str, str] = Field(default_factory=dict)
    reverted: list[str] = Field(default_factory=list)
    # 付費前就記下嘗試。中斷或失敗後只接受群主明確重試，避免每次重啟都花錢。
    attempts: dict[str, str] = Field(default_factory=dict)
    revision: int = Field(default=0, ge=0)


class ClaudeConfig(BaseModel):
    """線上模型（Claude API）的模型清單、價格與額度分配。

    `models`：API 的模型 id → 價格。「是不是 Claude」只照這裡完全比對（`is_claude_model`）：本地模型的名稱也可能
      帶 claude（蒸餾模型），照名稱片段認會把給 Claude 的補丁接到本地模型上，給本地的守則也會漏給 Claude。
      Claude 擋下時官方換手的模型（Sonnet 5.5 → Sonnet 5、Opus 5.5 → Opus 5）也要列，計價照實際跑的那一顆。
      Anthropic 改價時改這裡就生效。
    `budget`：額度怎麼分（`ClaudeBudget`）；沒寫照預設值。
    `documents`：Claude 做檔的設定（`ClaudeDocuments`）；沒寫照預設值。
    不認得的欄位照 pydantic 預設略過：還在跑的舊版 bot 讀到新版加的段落不會整份不採用。
    """

    models: dict[str, ClaudeModelPrice] = Field(default_factory=dict)
    budget: ClaudeBudget = Field(default_factory=ClaudeBudget)
    documents: ClaudeDocuments = Field(default_factory=ClaudeDocuments)


class OpenAIOutputs(BaseModel):
    """乾爹串與 /askai 高階共用的 GPT 附件設定。影像模型獨立於對話與網搜，格式清單為空就停用。"""

    model_config = ConfigDict(extra="forbid", frozen=True)
    formats: tuple[Literal["image"] | DocumentFormat, ...] = ("image", "docx", "pptx", "pdf", "xlsx")
    image_model: Literal["gpt-image-2.6-flare"] = "gpt-image-2.6-flare"
    # 改圖的原圖和文字輸入單價不同，換影像模型時須一起核對單價與預扣。
    image_price: ClaudeModelPrice = Field(default_factory=lambda: ClaudeModelPrice(
        input=5, image_input=8, output=30, cache_read=1.25, cache_write_5m=0, cache_write_1h=0))


class OpenAIConfig(BaseModel):
    """OpenAI 的總額和結算日獨立，預設不開放付費請求，需另開啟總開關。"""

    model_config = ConfigDict(extra="forbid")
    models: dict[str, ClaudeModelPrice] = Field(default_factory=dict)
    outputs: OpenAIOutputs = Field(default_factory=OpenAIOutputs)
    # 0 表示還沒確認贈額到期日，跨月不能再發一份。
    billing_day: int = Field(0, ge=0, le=31)
    budget: ClaudeBudget = Field(default_factory=lambda: ClaudeBudget(relax_last_days=0))


#: 設定檔裡「這件工作用哪顆本地模型」的欄位，照給人看的順序；名稱 → 角色、主控台換角色、換下來的模型都照這一份
MODEL_ROLE_FIELDS: tuple[str, ...] = (
    "model", "ambient_model", "personality_model", "ocr_model", "embed_model", "rerank_model", "moderation_model",
)
#: 每個角色欄位給人看的名字
MODEL_ROLE_LABELS: dict[str, str] = {
    "model": "主模型", "ambient_model": "插話", "personality_model": "人格萃取", "ocr_model": "讀字",
    "embed_model": "向量", "rerank_model": "重排", "moderation_model": "審核",
}


class ModelGenerationOptions(BaseModel):
    """單次對話的模型預設，不影響後端載入選項。"""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    temperature: float | None = Field(None, ge=0, strict=True)
    top_p: float | None = Field(None, ge=0, le=1, strict=True)
    reasoning_effort: ReasoningEffort | None = None


class LLMRuntimeConfig(BaseModel):
    """LLM 執行時可熱更新設定（後端不限）。

    切後端的單一控制點：搭配 `.env` 的 `LLM_BASE_URL` 兩邊一起改即可。
    頂層設共用思考開關與強度；`model_generation_options` 可覆蓋個別模型的生成預設。
    `backends` 內各 profile 的 `extra_body` 只放那家獨有的欄位。
    """

    backend: Literal["ollama", "lemonade", "vllm"] = "ollama"
    model: str
    embed_model: str
    #: 重新排序（rerank）用的模型；None＝沒有，情報搜尋就不重排
    rerank_model: str | None = None
    moderation_model: str | None = None
    #: 專門把圖上的字讀出來的模型（讀圖用）；None＝沒有，讀圖就由主模型自己看圖
    ocr_model: str | None = None
    personality_model: str | None = None
    # 背景插話/傾聽用的小模型（功能二）；None 代表沿用主 model
    ambient_model: str | None = None
    backends: dict[str, BackendProfile] = Field(default_factory=dict)
    #: 要不要思考；呼叫端可以每次指定（例：人格萃取的收集步驟關掉）
    think: bool = True
    #: 思考強度；None＝不送，用模型模板的預設。插話另有開關 ambient_reasoning_effort 可以只改插話
    reasoning_effort: ReasoningEffort | None = None
    #: 每顆本地模型的模板收哪些思考強度（key 是模型名稱）。送出前照它把要的強度換成那顆收的（不收就往下找，
    #: 見 `fit_reasoning_effort`）；沒列的模型一律不帶強度。換模型時照那顆的模板補一筆
    reasoning_efforts: dict[str, list[ReasoningEffort]] = Field(default_factory=dict)
    model_generation_options: dict[str, ModelGenerationOptions] = Field(default_factory=dict)
    #: 線上供應商各自的模型清單、價格和預算；跟本地後端無關，不是 `backend` 的一種
    claude: ClaudeConfig = Field(default_factory=ClaudeConfig)
    openai: OpenAIConfig = Field(default_factory=OpenAIConfig)
    online_updates: dict[Literal["claude", "openai"], OnlineUpdatePolicy] = Field(default_factory=dict)

    def update_policy(self, provider: str) -> OnlineUpdatePolicy:
        if provider not in ("claude", "openai"):
            raise ValueError("不認得的線上供應商")
        return self.online_updates.get(provider, OnlineUpdatePolicy())

    @model_validator(mode="after")
    def _one_generation_profile_per_model(self) -> "LLMRuntimeConfig":
        keys = [model_key(name) for name in self.model_generation_options]
        if "" in keys or len(keys) != len(set(keys)):
            raise ValueError("model_generation_options 的模型名稱不可空白或重複")
        return self

    def generation_options_for(self, name: str) -> ModelGenerationOptions | None:
        key = model_key(name)
        return next((options for listed, options in self.model_generation_options.items()
                     if model_key(listed) == key), None)

    def model_roles(self) -> dict[str, tuple[str, ...]]:
        """哪顆本地模型擔任哪些角色：名稱（`model_key`）→ 角色欄位（`MODEL_ROLE_FIELDS` 的順序）。人格萃取空著就是跟主模型，
        算主模型那顆的角色；插話空著是插話關著，不算角色。欄位清單只有這一份：設定檔的驗證、主控台、換下來的模型都照它。"""
        roles: dict[str, list[str]] = {}
        for field in MODEL_ROLE_FIELDS:
            name = getattr(self, field) or ""
            if field == "personality_model" and not name.strip():
                name = self.model
            key = model_key(name)
            if key:
                roles.setdefault(key, []).append(field)
        return {name: tuple(fields) for name, fields in roles.items()}

    def load_options_for(self, name: str | None) -> dict[str, Any] | None:
        """這顆要用哪份載入參數（目前後端那份 profile）：`ocr_load_options` 有它就用那一份（有這筆就表示這顆要這樣載，不管它現在
        是不是讀字模型）、其次 `model_load_options`；都沒有回 None（不帶參數、照後端存著的）。名稱照 `model_key` 比。
        載入、量佔用的指紋、比對載著的參數都照這一條。"""
        profile = self.backends.get(self.backend)
        key = model_key(name)
        if profile is None or not key:
            return None
        for table in (profile.ocr_load_options, profile.model_load_options):
            for listed, options in table.items():
                if model_key(listed) == key:
                    return dict(options)
        return None

    def loads_as_ocr(self, name: str | None) -> bool:
        """這顆照讀字模型的載法載（`ocr_load_options` 有它）：確認能算時讀一張小白圖。照載法、不照現在的 `ocr_model`：
        換讀字模型時設定檔要驗過才寫，驗的那一刻 `ocr_model` 還是舊的；清空讀字模型之後再勾它也一樣。"""
        profile = self.backends.get(self.backend)
        key = model_key(name)
        return bool(key) and profile is not None and key in {model_key(listed) for listed in profile.ocr_load_options}

    def resident_models(self) -> list[str]:
        """目前後端那份常駐清單（照設定檔寫的名字，經 `model_key` 去重、照原順序）。"""
        profile = self.backends.get(self.backend)
        seen: set[str] = set()
        names = []
        for name in (profile.resident_models if profile is not None else []):
            key = model_key(name)
            if key and key not in seen:
                seen.add(key)
                names.append(name.strip())
        return names

    @model_validator(mode="after")
    def _resident_models_are_not_swapped_in(self) -> "LLMRuntimeConfig":
        """常駐與換入互相矛盾（換入用完就卸掉、兩分鐘後常駐又載回來）：同一顆兩邊都有就整份不採用、沿用上次讀到的。"""
        for backend, profile in self.backends.items():
            swap = {model_key(name) for name in profile.swap_in_models}
            both = sorted(name for name in profile.resident_models if model_key(name) in swap)
            if both:
                raise ValueError(f"backends.{backend}.resident_models 不可放換入清單（swap_in_models）的模型：{both}")
        return self

    @model_validator(mode="after")
    def _one_set_of_load_options_per_model(self) -> "LLMRuntimeConfig":
        """同一顆在 `model_load_options` 與 `ocr_load_options` 都有參數：請求路徑推前者、常駐照後者載，兩份不同後端會一直重載。"""
        for backend, profile in self.backends.items():
            ocr = {model_key(name) for name in profile.ocr_load_options}
            both = sorted(name for name in profile.model_load_options if model_key(name) in ocr)
            if both:
                raise ValueError(f"backends.{backend} 的 model_load_options 與 ocr_load_options 不可都有同一顆：{both}")
        return self

    @model_validator(mode="after")
    def _claude_models_stay_out_of_local_fields(self) -> "LLMRuntimeConfig":
        """線上模型填進本地模型的欄位（主模型、插話、讀字…、載入選項、換入清單）就是寫錯：bot 會拿它去叫本地後端，
        Lemonade 載入失敗還會卸掉全部模型。整份不採用、沿用上次讀到的。"""
        claude = {model_key(name) for name in self.claude.models}
        openai = {model_key(name) for name in self.openai.models}
        if claude & openai or any(not key.startswith("gpt-") or key != key.strip() for key in self.openai.models):
            raise ValueError("線上模型的名稱必須能唯一指定供應商，OpenAI 只接受 GPT 的完整模型名稱")
        local = set(self.model_roles())
        for profile in self.backends.values():
            for names in (profile.model_load_options, profile.swap_in_models, profile.ocr_load_options,
                          profile.resident_models):
                local.update(model_key(name) for name in names)
        wrong = sorted((claude | openai).intersection(local))
        if wrong:
            provider = "OpenAI" if openai.intersection(wrong) else "Claude"
            raise ValueError(f"{provider} 的模型不可填進本地模型的欄位：{wrong}")
        return self

    @model_validator(mode="after")
    def _swap_in_models_are_extra(self) -> "LLMRuntimeConfig":
        """換入清單裡出現主模型（換出去又換進來）或讀字模型（它要常駐，換入用完會卸掉）就是寫錯：整份不採用、沿用上次讀到的。"""
        forbidden = {name.strip() for name in (self.model, self.ocr_model or "") if name and name.strip()}
        for backend, profile in self.backends.items():
            wrong = sorted(forbidden.intersection(name.strip() for name in profile.swap_in_models))
            if wrong:
                raise ValueError(f"backends.{backend}.swap_in_models 不可放主模型或讀字模型：{wrong}")
        return self

    @model_validator(mode="after")
    def _ocr_model_has_no_load_options(self) -> "LLMRuntimeConfig":
        """讀字模型寫進載入選項，每次對它的請求都會先推一次載入（還存進後端的設定）；這版後端載入失敗會把所有模型
        都卸掉，所以讀字模型不在請求路徑上載入：由模型常駐照 `ocr_load_options` 載。寫了就整份不採用、沿用上次讀到的。"""
        ocr = (self.ocr_model or "").strip()
        if not ocr:
            return self
        for backend, profile in self.backends.items():
            if ocr in {name.strip() for name in profile.model_load_options}:
                raise ValueError(f"backends.{backend}.model_load_options 不可放讀字模型 {ocr}："
                                 f"它的載入參數寫在 backends.{backend}.ocr_load_options")
        return self

    @model_validator(mode="after")
    def _ocr_load_options_are_safe(self) -> "LLMRuntimeConfig":
        """讀字模型的載入參數寫錯，bot 自己載入時就會失敗，這版後端載入失敗會把全部模型卸掉：每一筆都要明寫 `merge_args: false`
        （沒寫的話後端會照模型檔自己加參數，讀字模型會被加上它跑不起來的那一項）與 `llamacpp_device`（放哪張卡）；`llamacpp_args`
        不能帶後端自己管的旗標（`LEMONADE_MANAGED_FLAGS`）；模型名稱、存不存、釘不釘由 bot 決定、不能寫。寫錯就整份不採用、沿用上次讀到的。
        不要求那一顆就是現在的 `ocr_model`：主控台取消讀字模型會清空 `ocr_model`，參數照留（下次換回來照它載）。"""
        for backend, profile in self.backends.items():
            where = f"backends.{backend}.ocr_load_options"
            for name, options in profile.ocr_load_options.items():
                if options.get("merge_args") is not False:
                    raise ValueError(f'{where}.{name} 要明寫 "merge_args": false：沒寫的話後端會照模型檔自己加參數')
                device = options.get("llamacpp_device")
                if not isinstance(device, str) or not device.strip():
                    raise ValueError(f"{where}.{name} 要明寫 llamacpp_device（放哪張卡）")
                reserved = [key for key in _OCR_LOAD_RESERVED_KEYS if key in options]
                if reserved:
                    raise ValueError(f"{where}.{name} 不能寫 {reserved}：由 bot 決定")
                args = options.get("llamacpp_args", "")
                if not isinstance(args, str):
                    raise ValueError(f"{where}.{name}.llamacpp_args 要是一串文字")
                try:
                    tokens = shlex.split(args)
                except ValueError as exc:
                    raise ValueError(f"{where}.{name}.llamacpp_args 讀不懂（{exc}）") from exc
                managed = sorted({token.split("=", 1)[0] for token in tokens} & LEMONADE_MANAGED_FLAGS)
                if managed:
                    raise ValueError(f"{where}.{name}.llamacpp_args 不能帶後端自己管的旗標 {managed}")
        return self


class AskAICommandSettings(BaseSettings):
    """/askai 指令相關設定（集中常數來源，不使用 env 覆寫）。"""

    max_context_messages: int = 100
    max_context_to_send: int = 50
    min_recent_context: int = 25
    max_relevant_context: int = 25
    #: 一題回答最多產出幾個 token（含思考）。沒上限時一題寫不停會拿著顯示卡寫到逾時；太小時常想到一半就被切、改成
    #: 關掉思考重答，重答容易答錯（推理題的思考常寫到 4,000 個 token 以上，結論早就想好、後面還在確認）。乾爹串由本地
    #: 模型回答時也用這個值
    answer_max_tokens: int = 8192
    #: /askai 與乾爹串由本地模型回答時，一次模型請求最多等幾秒（拿到 GPU 閘門後才起算；工具輪的每一次、關掉思考的重答
    #: 各自算）。全域的逾時寫不完上面的上限：以較慢的每秒 25 個 token 寫滿約 330 秒，再加上重讀提示詞（關掉思考重答時
    #: 快取接不上，兩萬個 token 約 25～50 秒）；留一點餘裕，仍遠低於別的行程等 GPU 鎖檔硬闖的上限
    answer_timeout_seconds: int = 420
    #: 發問者自己最近這麼多小時內問過的 /askai（在抓到的頻道歷史裡的）照時間全帶進 bot 自己那段，不靠關鍵字挑：
    #: 他接著問「你第一題怎麼說」時，照這句的字挑不到那題，她會說沒有那題。三小時約是一段連著問的長度
    own_exchange_hours: float = 3.0
    #: 上面那些問答合計最多幾個字，超過時從最舊的那題起不帶（不帶的照一般的挑法還有機會進來）。一題問答多半幾百到
    #: 一兩千字，約放得下十題；這段在 user 段、快取接不上，每多一千字每題約多重讀一秒
    own_exchange_max_chars: int = 8000
    #: 相關訊息的重排（開關 askai_rerank_mode）：融合名次前幾則送 reranker 連問題一起讀、重新打分
    rerank_candidates: int = 30
    #: 重排前最多等 GPU 幾秒（插話正在長回答時等不到就照融合名次）；拿到閘門後的租約秒數：reranker 是同步呼叫、途中
    #: 續不了租，租約要蓋過它單次 60 秒的逾時加上第一次冷載入（最多 180 秒），到期只會取消重排本身、照融合名次
    rerank_gpu_wait_seconds: float = 10.0
    rerank_lease_seconds: float = 240.0
    #: reranker 分數低於這個值的不進 prompt；None＝不設門檻。實測分數非常兩極（答得到的 0.95 以上、不相干的 0.0001
    #: 以下），0.1 只擋明顯不相干的；分布記在 askai_response_history 的 retrieval_debug.reranked，要調看那裡
    rerank_min_score: float | None = 0.1
    #: 一題最多給模型看幾張圖（附圖選項、問題裡的貼文與表情、聊天紀錄裡的，照這個順序收；動圖拆成幾幀仍算一張）
    image_max_pictures: int = 3
    #: 其中動圖最多幾張（那一張照樣拆成幾幀，其餘的動圖不收）
    image_max_animated: int = 1
    #: 所有圖加起來最多送幾幀：幀多了回得慢，交給 Hermes 時每幀都要預扣
    image_max_count: int = 9
    #: 聊天紀錄裡一則訊息最多看幾個連結預覽的圖（排在貼的圖後面，跟它們共用同一份額度）
    link_preview_max_previews: int = 2
    #: 抓不到幾張圖就不再抓：聊天紀錄的候選多，一張抓不到最久要等兩個網址各自逾時，圖床卡住時會拖住整題
    image_max_misses: int = 2
    #: 發問者「剛貼的」圖：提問前這麼久以內、中間沒別人講話的才算（先貼圖、再用 /askai 問這是什麼）
    just_posted_max_age_seconds: float = 3600.0

    discord_context_begin: str = "<context:discord_chat_begin>"
    discord_context_end: str = "</context:discord_chat_end>"
    rag_context_begin: str = "<context:rag_begin>"
    rag_context_end: str = "</context:rag_end>"

    default_system_prompt: str = (
        "你是 Discord 群組中的一位群友，請用自然口吻聊天。"
        "回覆時只能使用繁體中文，避免使用英文或簡體中文。"
    )

    prompt_file_path: str = prompt_file("askai_system_prompt.txt")
    identity_file_path: str = prompt_file("persona_identity.txt")
    guardrails_file_path: str = prompt_file("persona_guardrails.txt")
    examples_file_path: str = prompt_file("persona_examples.txt")
    prompt_log_path: str = str(LOGS_DIR / "askai_prompt.txt")
    # askai_prompt：以時間輪替，並只保留固定份數
    prompt_log_when: str = "midnight"
    prompt_log_interval: int = 1
    prompt_log_backup_count: int = 3
    # debug 另存一份，避免混入真正送給 Ollama 的文字
    prompt_debug_log_path: str = str(LOGS_DIR / "askai_prompt_debug.txt")
    prompt_debug_log_max_bytes: int = 5 * 1024 * 1024
    prompt_debug_log_backup_count: int = 5

    # json line (多行格式)
    response_log_path: str = str(LOGS_DIR / "askai_response_history.jsonl")
    # response history：容量輪替
    response_log_max_bytes: int = 20 * 1024 * 1024
    response_log_backup_count: int = 10

    askai_cooldown_count: int = 1
    askai_cooldown_seconds: float = 180.0

    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class _WorkspaceKeys(BaseSettings):
    """外部供應商的金鑰只由 bot 使用，設定物件寫進例外訊息時也不能顯示。"""

    sponsor_api_key: str = Field("", repr=False)
    nightly_api_key: str = Field("", repr=False)

    def workspace_key(self, workspace: str) -> str:
        return {"sponsor": self.sponsor_api_key, "nightly": self.nightly_api_key}.get(workspace, "")


class OpenAISettings(_WorkspaceKeys):
    """乾爹和夜間各自使用對應 OpenAI 專案的金鑰。"""

    model_config = SettingsConfigDict(env_prefix="OPENAI_", extra="ignore", frozen=True)


class ClaudeSettings(_WorkspaceKeys):
    """線上模型（Claude API）的兩把金鑰；模型清單、價格與額度分配在 llm_runtime_config.json 的 `claude`（熱讀）。

    兩把金鑰各屬 Anthropic 後台的一個工作區（後台的工作區上限只當防失控），環境變數 `CLAUDE_SPONSOR_API_KEY`、
    `CLAUDE_NIGHTLY_API_KEY`；留空＝那條線不用 Claude。額度（這期總額、每人上限、夜間每天能花多少）是 bot 自己的帳，
    數字在 `claude.budget`：改了不必重啟。其他 `CLAUDE_` 開頭的環境變數不再有作用。
    """

    model_config = SettingsConfigDict(env_prefix="CLAUDE_", extra="ignore", frozen=True)


class AskAIWebSettings(BaseSettings):
    """/askai 網路搜尋整合設定（關鍵項可由 env/dotenv 覆寫）。開關在 settings/switches.json 的 `askai_web_search_mode`
    （10-09 由這裡的 `enabled`／`ASKAI_WEB_ENABLED` 搬過去；當時 .env 與 compose 都沒設）。"""

    searxng_url: str = Field(
        default="http://searxng:8080/search",
        validation_alias="SEARXNG_URL",
    )
    # 明確指定 engines 會繞過 SearXNG 的 disabled 設定，死掉的引擎要在這裡拿掉才有效。
    # 一般搜尋的全文引擎只留 yahoo：穩定度測試裡每次都查得到、都對題，實際的一般搜尋也幾乎都是它回的。
    # duckduckgo 不放：被問到的查詢約三成沒回應，被要求真人驗證之後又有很多次因為暫避直接跳過它，留著只是多等、
    # 多撞一次驗證；要它的結果時由瀏覽器備援開它的結果頁（`llm.retrievers.web.browser_search`，SearXNG 查不到才用）。
    # bing 對題只七成、常回 0 筆，回垃圾時 SearXNG 不算錯誤、會直接混進結果（出過成人內容）；
    # yandex 查得到但也回過成人網站。
    # wikipedia 只在整串查詢字剛好是條目名稱時回那個條目的開頭一段（排在結果最前面），多個詞、沒有條目的詞都不回東西，
    # 不會混進一堆無關結果；它不是全文搜尋，SearXNG 算不算壞了只看 yahoo。要 config/searxng/settings.yml 填了聯絡網址
    # 才載得進來。新聞、天氣、匯率的引擎不加（新聞結果太少時換這組補查，那時會一起問到它）
    default_engines: str = "yahoo,wikipedia"
    # 新聞有兩路可以查（怎麼查、怎麼合併見 search._search_news）：新聞引擎（`news_engines`，不限時間）與限最近一段
    # 時間的一般引擎（`news_recent_engines`）；哪個是空字串就不查那一路，兩個都設才同時查、合起來照日期新到舊排。
    # 現在不問新聞引擎、只走一般引擎那一路：duckduckgo news 約七成的查詢沒有結果，bing news 不給日期、常解析失敗，
    # reuters 回 401，沒有一個值得每次多等一趟。一般引擎限最近一個月，Yahoo 的日期從摘要開頭讀。
    # 兩個不能都空：至少要設一路，不然這份設定建不起來（`_news_needs_an_engine`）
    news_engines: str = ""
    news_recent_engines: str = "yahoo"
    news_recent_time_range: str = "month"
    # 工具模式的天氣、匯率類型用 SearXNG 內建的專用引擎，答案在回應的 answers（不用註冊、不用授權碼）。
    # openmeteo 在 SearXNG 官方預設是 disabled，但明確指定 engines 一樣會跑（10-09 實測）；它只認英文地名
    weather_engines: str = "openmeteo"
    currency_engines: str = "currency"
    # bot 這邊一次請求最多等幾秒。SearXNG 一次查詢等 min(這次各引擎 timeout 的最大值, max_request_timeout)：
    # 一般引擎 3 秒（官方預設的 request_timeout）、天氣 4 秒（config/searxng/settings.yml 給 openmeteo 的），上限 4 秒。
    # 這裡要比上限多一點：剛好相等時，同一次查詢混進慢引擎，連已經回來的結果都一起丟掉
    timeout_seconds: float = 5.0
    top_k: int = 5
    # 引擎回報被擋（真人驗證、限流、拒絕存取）後，這段時間先不問它。SearXNG 對有些引擎的真人驗證不會自己停用
    # （duckduckgo 的停用秒數寫死 0），每次都重打、每次都 0 筆；不問它也比較有機會讓封鎖自己解除（10-09 實測）。
    # 能問的全文引擎只剩一個時不會略過它（略過就沒得查了，見 searxng._usable_engines），這段時間只是記著、給狀態面板看
    blocked_engine_cooldown_seconds: float = 1800.0
    # 同一個查詢（同字串、同路由）這段時間內直接用上次的結果：少打引擎，降低被擋的機會
    cache_seconds: float = 300.0
    # SearXNG 這次壞了而且看起來是一時的（逾時、連不上、引擎只是慢）時，等幾秒再重查一次。要比 SearXNG 暫停逾時引擎的
    # 秒數（search.ban_time_on_fail，官方預設 5 秒，config/searxng/settings.yml 沒改它）長：太早重查，那個引擎還在暫停，
    # 一定又是沒回應
    retry_delay_seconds: float = 6.0
    # 成人內容過濾：0 不過濾、1 一般、2 嚴格（SearXNG 的 safesearch 參數；官方預設 0）
    safesearch: int = 1
    # 主搜結果太少就走 general fallback。門檻不設 0：news 引擎常「只吐 1 筆」，
    # 那種結果答不了問題卻又擋掉救援，會安靜降級。
    fallback_min_results: int = 3
    language: str = "zh-TW"
    #: 工具模式（模型自己決定要不要查）時，怎麼用 web_search 的規則；只在有這個工具時接在系統提示詞後面
    rules_path: str = prompt_file("askai_web_rules.txt")
    #: /askai 送出網的查詢字裡有群友名字或識別碼時：record＝照查、記一行 log 與回應紀錄（先看一陣子會擋掉哪些題）；
    #: block＝不上網查。問到跟群友暱稱同名的角色時，block 會讓那題查不到網路
    name_check: Literal["record", "block"] = "record"

    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
        env_file=".env",
        env_file_encoding="utf-8",
    )

    @model_validator(mode="after")
    def _news_needs_an_engine(self) -> "AskAIWebSettings":
        """新聞至少要設一路的引擎，兩個都空（或只有空白）就建不出來：那樣新聞的主搜沒有東西可問，查詢的結果分不出
        是「查過了、沒有」還是根本沒查；空的引擎名單送出去，SearXNG 還會改用它預設的整組引擎。"""
        if not self.news_engines.strip() and not self.news_recent_engines.strip():
            raise ValueError(
                "新聞至少要設一路的引擎：news_recent_engines（限最近一段時間的一般引擎，預設 yahoo）或 news_engines"
                "（新聞引擎）不能兩個都是空的")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """允許 init > env > dotenv > file secrets 的覆寫順序。"""
        return (init_settings, env_settings, dotenv_settings, file_secret_settings)


class AskAIIntelSettings(BaseSettings):
    """/askai 查遊戲情報（官網公告、官方 FB、PTT、巴哈）的細項參數；開關在 settings/switches.json 的
    `askai_intel_search_mode`。bot 當 MCP 客戶端連常駐的 search-mcp（`llm.retrievers.intel`）。

    只吃 class 預設值：`TOP_K` 這類通用環境變數名會誤蓋欄位（AskAIWebSettings 就有這個問題）。
    """

    #: search-mcp 的 MCP 端點（同一個 docker 網路用服務名稱連）
    mcp_url: str = "http://search-mcp:8765/mcp"
    #: 一次工具呼叫最多等幾秒。搜尋端冷啟動（Lemonade 把模型卸載後重新載入）實測 16.8 秒，
    #: 等顯示卡的額度另有 10 秒；逾時就把錯誤回給模型，讓它用手上的資料回答
    call_timeout_seconds: float = 40.0
    #: 最多查幾輪（每輪可同時呼叫好幾個工具）。每多一輪就多一次模型呼叫與搜尋（線上一次搜尋中位數約 12 秒）
    max_tool_rounds: int = 2
    #: 查滿 max_tool_rounds 之後，只讀全文（fetch）的輪還能再幾輪：模型常把兩輪都用在搜尋、第二次才搜到對題的
    #: 攻略，答案在那篇的圖上卻沒輪數讀（實測 14 題有 4 題錯在這裡，樣本記在交接檔讀圖區塊）；只放讀全文，不讓它一直換關鍵字重搜
    fetch_rounds_after_limit: int = 1
    #: 一次 search 最多給模型幾筆（工具結果也佔 context）
    search_limit: int = 6
    #: fetch 的全文最多給模型幾個字（PTT、巴哈的留言很長，而且是任何人都能寫的內容）。
    #: search-mcp 每頁的字數（SEARCH_SETTINGS.fetch_page_chars）不能超過這個值，否則每頁後段永遠讀不到
    fetch_max_chars: int = 6000
    #: 怎麼用情報工具的規則：只在真的有工具時接在系統提示詞後面（改檔即生效）
    rules_path: str = prompt_file("askai_intel_rules.txt")

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class AmbientChatSettings(BaseSettings):
    """功能二「AI 偶爾插話 / 閒聊」設定（集中常數來源，不使用 env 覆寫）。

    觸發哲學：硬性過濾（零成本）→ 冷卻/上限 → 機率（偶爾感 + 減壓閥）→ 背景生成。
    被 @ 或 reply 機器人時走 must-reply，覆蓋冷卻與機率。
    與 /askai 共用 Lemonade 單流；`/askai` 活躍窗口內背景插話暫停，避免換模型 ping-pong。
    """

    enabled: bool = True
    # 綁定頻道的 config.json key（由 channel_registry「AI 插話頻道」寫入）
    channel_config_key: str = "ambient_chat_channel_id"
    # 插話「行為」規則（簡短、允許沉默…）；人設身份另由 identity_path 疊上
    prompt_path: str = prompt_file("ambient_reply_prompt.txt")
    # 插話人設＝共用人格 + 共用守則 + 插話行為（模組化拼裝）。不載 askai 的「深聊風格」那層，
    # 所以 ambient 天生比較不端著，不必另維護一份精簡人格。
    use_shared_identity: bool = True
    identity_path: str = prompt_file("persona_identity.txt")
    guardrails_path: str = prompt_file("persona_guardrails.txt")
    # 風格對照範例（與 /askai 共用同一份 persona_examples.txt，人設共通不另維護）：
    # 教模型別跟著頻道互嗆口吻下場補刀、保持隔一層看戲的熟女調性。
    use_examples: bool = True
    examples_path: str = prompt_file("persona_examples.txt")

    # ── 風格召回（v2）：撈「被群裡按過讚、且與當下情境語意相近」的舊插話，當靈感注入（學味道別照抄）。
    #    走 ai_interactions.embedding（pgvector cosine）。保守起步：注入少、距離地板嚴；先 shadow 觀察。
    style_refs_enabled: bool = True       # True=注入進 prompt；False=純 shadow（只記 log、不影響回覆）
    style_refs_debug: bool = True         # 每次召回到什麼寫進 discord_bot.log（調參用，穩了再關）
    style_refs_top_k: int = 8             # pgvector 先撈幾條最近鄰
    style_refs_max_distance: float = 0.45 # cosine 距離地板（越小越像）；保守起步，看 debug 再放寬
    style_refs_inject_count: int = 2      # 過地板後最多注入幾條（在池子裡抽樣 → 每次不同、不跳針）
    style_refs_min_positive: int = 1      # 至少幾個正向反應才進召回池
    # ── 語氣參考句（開關 ambient_seed_lines_mode）：預設句庫＋學到的句子，每次抽幾句放 user 段。
    seed_lines_path: str = prompt_file("ambient_seed_lines.json")  # 手改即生效；learned_since 也寫在這份
    seed_lines_per_turn: int = 3          # 每次幾句
    seed_lines_learned_start_at: int = 30 # 學到幾句後開始放一句學到的（少於這個數，樣本太雜）
    seed_lines_learned_more_at: int = 100 # 學到幾句後只留一句預設，其餘都放學到的
    seed_lines_learned_max_chars: int = 40  # 太長的多半在講當時的事，換個場面用不上
    seed_lines_learned_ttl_seconds: float = 3600.0  # 學到的句子多久重查一次
    seed_lines_recent_size: int = 15      # 記最近用過幾句，下次先避開

    # 背景上下文：抓近期幾則當短期對話記憶（插話模型的 context 夠大，可帶完整脈絡）
    history_limit: int = 20
    # 觸發那則已經過了這麼多秒（排隊等著回的 @、上一輪生成時進來的那則），就再抓它之後的訊息接在聊天紀錄後面，
    # 最多幾則：不然她看不到自己上一輪剛說的話。比靜默期長一點，剛停下來的那則不必多打一次 API
    catchup_after_seconds: float = 20.0
    catchup_limit: int = 8
    # Phase B 認得人：召回在場成員 persona card（intro/impression/auto_personality）
    persona_top_k: int = 5
    persona_cache_seconds: float = 60.0  # per-channel persona 快取，避免 armed 期間每則打 pgvector
    # persona card 每行上限只當安全網（避免單張卡異常長），ctx 充足下設寬鬆即可
    persona_line_max_chars: int = 500
    persona_max_lines: int = 6

    # ── 實驗：chat 歷史 callback（預設關，灰度開關）。撈「這個頻道」過去語意相關的舊訊息，
    #    經 relevance×importance×recency 三因子 gate 後，當「模糊印象」折進 persona_context。
    #    詳見 ambient_reply._build_chat_callback_context。所有門檻/權重待實測調。
    callback_enabled: bool = True
    callback_top_k: int = 10                          # 最多注入幾條（上限／天花板）
    callback_min_results: int = 5                     # 至少湊幾條：地板內過閘的不足此數時，用「過品質閘但距離超
    #                                                  地板」的最近候選補滿（刻意放寬距離換數量；最終是否引用仍由
    #                                                  模型端「不貼切就忽略」把關）。設 0 = 回到純距離地板、不補。
    callback_candidate_pool: int = 25               # pgvector 先撈幾條再 gate（要 ≥ top_k，過濾/補滿後才有得挑）
    # 唯一相關性閘＝絕對 cosine 距離地板（越小越近）。importance/recency 只排序、不當門檻。
    # topic 模式（全作者）嚴；target 模式（撈本人原話、低風險）放寬。實值待開 callback_debug
    # 看真實距離分布再調：把地板設在「相關舊話」與「無關舊話」距離的中間。
    callback_max_distance: float = 0.50             # topic 模式地板（起點偏寬，先讓結果出來，再用 debug 收緊）
    callback_target_max_distance: float = 0.70      # target 模式地板（更寬，因撈本人原話低風險）
    callback_recency_half_life_hours: float = 336.0 # recency 半衰期（時）；336≈2 週
    callback_recency_gap_hours: float = 2.0         # 比此時數更舊才算「過去」（排除近窗）
    callback_min_chars: int = 8                     # 候選品質：太短不當回憶點
    # 回憶的向量查詢最多跑幾秒：超過就當這次沒有回憶。同頻道一次只跑一輪插話，這條卡住後面全部排隊
    callback_search_timeout_seconds: float = 15.0
    callback_w_relevance: float = 0.5               # 排序權重：relevance 最高（文不對題最糟）
    callback_w_importance: float = 0.35
    callback_w_recency: float = 0.15
    callback_line_max_chars: int = 120              # 注入行截斷（模糊印象不需長）
    callback_debug: bool = True                     # 調參用：把候選池/距離/三因子分/過哪關 log 進 discord_bot.log（調完關掉）

    # 觸發門檻：插不插由模型判斷，「偶爾」感由冷卻 + 每小時上限保證（不用機率）
    min_chars: int = 4               # 太短（貼圖式單字）不插
    max_chars: int = 300             # 太長（長篇貼文）不插
    # 冷卻＝防洗版的安全網，不再是節拍器（話多話少的主旋鈕改為 hook_threshold）。
    # 300→180：撤掉等鎖上限後節奏全由冷卻決定，300s 會把鉤子閘架空（冷卻期內連鉤子都不看）。
    # 物理下限約 120s——一次生成實測中位 120s、一小時最多 30 次，冷卻低於生成時間會讓隊列越排越長。
    cooldown_seconds: float = 180.0
    hourly_cap: int = 20             # 同頻道每小時自發插話上限（太低會整個小時靜默）
    # per-channel 序列處理：一輪 burst 內最多重評估幾次。3→1：第二輪要再等一次生成（~120s），
    # 講出來已跟現場脫節；靜默期上線後 burst 內的新訊息本來就會被合併進同一次評估。
    max_passes_per_burst: int = 1

    # ── 靜默期（不搶話）：訊息進來不馬上開跑，等對話停一下再擷取完整脈絡 ──
    # 慢節奏的判準是「距最後一則夠久」**且**「沒人正在打字」；typing 是加分訊號，收不到
    # （手機/貼圖/第三方 client）就退化成純時間 debounce。`Intents.default()` 已含 typing。
    quiet_seconds: float = 15.0            # 最後一則訊息後要靜默多久（總延遲已 ~120s，多等不痛）
    typing_grace_seconds: float = 12.0     # 多久沒收到 typing 事件才算「沒人在打」（client 約每 9s 重送）
    quiet_max_wait_seconds: float = 60.0   # 總等待上限：一直有人打字也不能無限等
    quiet_directed_seconds: float = 0.0    # 被 @/reply → 不等，立刻處理

    # ── 熱聊快速通道：慢節奏要「等人講完」，熱絡時「看前面的就可以講」──
    # 熱聊時永遠等不到靜默（一直有人在講、在打字），用同一套規則只會被 max_wait 硬拖，
    # 而那時對話又前進了一段。而且熱聊插話本來就不需要空檔——真人也是直接接話。
    # 判定為熱時：只等一個很短的間隔（避免切在某人連發的中間），並且**忽略 typing**。
    hot_min_messages: int = 5              # 最近幾則拿來判斷節奏
    hot_window_seconds: float = 120.0      # 這幾則落在此秒數內＝熱
    hot_quiet_seconds: float = 3.0         # 熱聊時只等這麼久就開跑

    # ── 接續：它剛講完、有人接話 → 視為半 directed，允許馬上接下去 ──
    # 沒有這個機制的話是「講完就跑」：除非被 @，否則不管別人怎麼回它都要等下一個冷卻週期。
    followup_enabled: bool = True
    # 180→45→90：45 秒實測太緊（51 分鐘內 5 次自發插話，接續一次都沒觸發）。真人看到回覆要
    # 讀、要決定回不回、還要打字；何況它講的是兩分鐘前的話題，對方未必立刻接得上。
    # 收斂靠的是下面那條「發話者必須是它剛才回的那個人」，不是靠把時間壓短。
    followup_window_seconds: float = 90.0
    # 2→1：一來一回就好，別纏著同一個人連講三輪。
    followup_max_chain: int = 1
    # 註：接續還有一道更關鍵的判準寫在 code 裡——**發話者必須是它剛才回的那個人**
    # （見 ambient_reply._is_followup_to_bot）。少了它，「它插完話、群裡繼續聊自己的」也會被
    # 當成有人在接它，實測 15 次插話裡 9 次是這樣來的。
    # 每一次模型呼叫最多等幾秒，超過就取消，避免一次生成卡死整個頻道的序列處理。
    # 拿到 GPU 閘門、確認載入之後才起算，排隊與載入不算；也不是整輪的上限：一輪可能呼叫好幾次（查完再生成、撞輸出上限
    # 重答），查詢工具花的時間也不算在裡面。思考開到最高時，帶圖的自發插話常要寫好幾千個 token，要讓它們大多寫得完
    pass_timeout_seconds: float = 300.0
    # 生成連續失敗幾輪就通知群主（逾時不算：那是太慢，另外看 llm_usage）。一兩次可能只是後端剛好在重載；
    # 連著失敗多半是設定對不上現在的模型，她會一直不開口而沒有人知道
    failure_alert_after: int = 3
    # 狀態面板「AI 插話」重測那一題最多寫幾秒（拿到顯示卡之後算，等顯示卡另有上限）：超過算太慢、這次沒測到，不算壞
    probe_timeout_seconds: float = 60.0
    # 被 @、被回覆、接續時的輸出上限（含思考）：想太久撞到就關掉思考再答一次，點名的人才一定收得到回覆。
    # 要比逾時內寫得完的量低，否則逾時先到、沒有重答的機會
    directed_max_tokens: int = 3000
    # 自發插話的輸出上限（含思考）：撞到就略過這輪、不關掉思考重答（沒人在等這句，重答只是多佔顯示卡），那次的思考照樣
    # 寫進紀錄檔，看得出是想很久還是在原地繞圈。要比成功的自發插話最多用到的量（約七千）高，又要在逾時之前先到：逾時了
    # 思考留不下來。讀提示詞也算在時限裡（整段重讀約半分鐘），每秒 30 個 token 時剩下的時間約寫得完八千二
    spontaneous_max_tokens: int = 8000
    # （已移除 judge_sampling_rate 純機率減壓閥：隨機丟棄評估會丟掉好時機、留下爛時機，
    #   完全被下面有判斷依據的鉤子閘取代。要降載請調 hook_threshold，不要再加機率閥。）

    # ── 鉤子閘：決定「值不值得花那 ~120s 去想」。不用 LLM，見 llm/ambient/ambient_hooks.py ──
    hook_enabled: bool = True
    # sigmoid 分數門檻；調高＝話少、調低＝話多（話多話少的**主旋鈕**）。
    # 對照現行權重的實際分數（單一鉤子命中）：
    #   什麼都沒命中 0.23｜聊完停頓 0.45｜獨白・對話正熱 0.50｜徵詢 0.52
    #   ｜懸空問句 0.73｜叫名字 0.79　　（可疊加，例如熱聊+停頓＝0.73）
    # 取 0.5 的意義：k-NN 中性時，獨白、對話正熱、徵詢、懸空問句、叫名字單獨命中就能開口，「聊完停頓」要再疊一個。
    # 獨白與對話正熱單獨命中剛好踩在門檻上：k-NN 低於整體接話率就過不了，高於就過。
    # 這個值維持 k-NN 固定扣分時的開口量；不調的話每天會多喚醒模型二、三十次。重算的數字記在交接檔的插話區塊。
    hook_threshold: float = 0.5
    hook_explore_rate: float = 0.15  # ε-greedy：無視分數強制放行的比例，專收「鉤子不看好」的樣本。
    # 探索的前提：頻道最近真的有人在。沒人聊天時探索既學不到東西（沒人在，標籤必然是
    # 「沒人接」），又會在死寂的頻道突然冒一句——實測那正是「沒人聊天也硬回」的來源。
    explore_min_messages: int = 5           # 近期至少要有這麼多則
    explore_activity_window_seconds: float = 900.0   # 且第 N 則新於此秒數（15 分鐘）
    hook_knn_enabled: bool = True    # k-NN 特徵：過去語意相近情境下插話被接的比率（一次 embedding）
    hook_knn_top_k: int = 20
    hook_knn_max_distance: float = 0.50
    hook_knn_base_days: int = 60          # k-NN 中性點：看最近幾天的整體接話率
    hook_knn_base_min_samples: int = 50   # 樣本少於這個數就用預設值
    hook_knn_default_base: float = 0.25   # 預設值：把用回覆功能接話算進去後的實測接話率
    hook_knn_base_ttl_seconds: float = 3600.0  # 整體接話率多久重查一次
    hook_debug: bool = True          # 把每次鉤子計分的細項寫進 discord_bot.log（調門檻用）

    # 與 /askai 的讓位：foreground 活躍此秒數內，背景插話暫停（防換模型 ping-pong）
    askai_grace_seconds: float = 90.0

    # 模型回此 sentinel（或空字串）代表「沒梗」→ 不發送
    silence_sentinel: str = "[PASS]"

    # ── 被點名罵（llm/ambient/ambient_insult.py；開關是 settings/switches.json 的 ambient_insult_mode）──
    insult_cold_days: int = 7            # 罵過它的人，幾天內不主動接他的話（期間再罵就從那天重算）
    insult_reaction_emoji: str = "sointeresting"   # 按的表情：本伺服器自訂表情的名稱（真有趣・反諷）；找不到用 🙄

    # ── 看圖（ambient 模型需具 vision）──
    image_max_pictures: int = 3          # 一輪最多給模型看幾張圖（動圖拆成幾幀仍算一張）：多一張就多一段算圖的時間，也更容易搞混
    image_max_animated: int = 1          # 其中動圖最多幾張（那一張照樣拆成幾幀，其餘的動圖不收）
    image_max_count: int = 9             # 實際送出去的張數（含動圖拆出來的幀）硬上限
    # 抓不到幾張就不再抓：外站的網址圖一張抓不到最久要等兩個網址各自逾時，圖床卡住時整輪會被拖好幾分鐘
    image_max_misses: int = 2
    # 單張圖的大小上限、縮到多大寫在 vision_image（MAX_FETCH_BYTES 等），插話與 /askai 共用
    # 連結預覽（最新那則、被回覆那則的 [預覽：…] 與預覽上的圖；見 _link_preview_context）
    # 最新那則或剛貼的訊息有連結卻還沒預覽時，讀聊天紀錄前最多等到最新那則貼出後幾秒（Discord 抓預覽要一兩秒）
    link_preview_wait_seconds: float = 3.0
    link_preview_max_previews: int = 2       # 一則訊息最多看幾個預覽的圖（跟群友貼的圖共用同一份額度）
    # 往前收圖：回覆鏈、發話者剛貼的、被 @ 的人貼的都只看觸發前這段時間內的（話題可能早就換了）
    reply_chain_image_max_age_seconds: float = 3600.0
    reply_chain_image_max_hops: int = 6      # 沿回覆鏈最多往回幾則（見 _reply_chain；觸發那則回的算第 1 則）
    # 被 @ 的人在聊天紀錄裡沒有圖時，往前找他的圖最多看到觸發那則之前第幾則：他常常是一陣子前貼的，中間已經聊了一大段
    tagged_history_limit: int = 50

    # ── Phase C 記憶寫入（preference_fact）──
    extractor_prompt_path: str = prompt_file("preference_extractor_prompt.txt")
    memory_min_confidence: float = 0.6   # 低於此不寫入（寧缺勿濫）
    trusted_promote_at: int = 2          # 不同批次提到達此次數 → tentative 升 trusted（才會被召回）
    memory_flush_threshold: int = 30     # 插話頻道訊息累積達此量觸發一次抽取批次
    memory_recall_top_k: int = 6         # 召回時最多帶幾筆 trusted 偏好
    memory_flush_interval_seconds: float = 180.0  # 背景排程多久檢查一次是否該 flush（閒置才真的跑）
    memory_buffer_max: int = 300         # 記憶緩衝上限，超過丟最舊

    # ── 招牌梗 signature_tag（持久印象層；corroboration + 慢衰減；與 preference_fact 平行）──
    tag_extractor_prompt_path: str = prompt_file("signature_tag_extractor_prompt.txt")
    tag_min_confidence: float = 0.7        # 比偏好嚴
    tag_promote_at_low: int = 3            # low（外號/口頭禪）升 trusted 門檻
    tag_promote_at_spicy: int = 5          # spicy（身材/調情）門檻更高；本人認領由守門階段保證，計數同樣每日去重
    tag_count_cap: int = 6                 # mention_count 上限（耐久靠半衰期、不靠刷 count）
    tag_recall_top_k: int = 4
    tag_halflife_low_days: float = 45.0
    tag_halflife_spicy_days: float = 20.0  # 敏感梗更快淡出
    tag_recall_floor: float = 0.75         # 召回時 effective 強度門檻
    tag_demote_floor: float = 0.4          # 低於此 → trusted 降 tentative
    tag_archive_floor: float = 0.15        # 低於此 → 封存（delete）
    tag_spicy_dark_launch: bool = True     # spicy 升級先寫庫、停 callback、只 log 人工抽看

    # ── debug 觀測（debug 完可關 debug_log）──
    debug_log: bool = True               # 把每次插話的完整 prompt 寫進檔案
    debug_prompt_log_path: str = str(LOGS_DIR / "ambient_prompt.txt")
    debug_log_max_bytes: int = 5 * 1024 * 1024
    debug_log_backup_count: int = 3

    model_config = SettingsConfigDict(
        extra="ignore",
        frozen=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class ModelSwapSettings(BaseSettings):
    """換模型（設定檔 `backends.<後端>.swap_in_models`，`LLMService` 拿著閘門卸主模型、載入、送完、載回）的細項。只吃 class 預設值，
    改了要重啟。實測數字記在交接檔讀圖區塊 askai-image-read 換模型那段。"""

    #: 一輪換進來最多連續送幾個請求，就先換回主模型、放閘門：排在後面的 /askai、插話不能一直等；剩下的下一輪再換
    batch_limit: int = 8
    #: 換入出事後暫停幾秒不再換：每次換都要載入，載入失敗可能讓後端清空全部模型，出事就停手、通知群主
    pause_seconds: float = 3600.0
    #: 卸載、載入各等多久（秒）：載入是冷啟動，留實測的好幾倍；等太短是 bot 先放棄、後端照樣在載，收尾更難收
    unload_timeout_seconds: float = 60.0
    load_timeout_seconds: float = 180.0

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    @classmethod
    def settings_customise_sources(cls, settings_cls: type[BaseSettings], init_settings: Any, env_settings: Any,
                                   dotenv_settings: Any, file_secret_settings: Any) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class ModelResidencySettings(BaseSettings):
    """拿著顯示卡閘門改模型（主控台的勾選、換角色，每分鐘的常駐檢查）的細項。只吃 class 預設值，改了要重啟。"""

    #: 拿到閘門之後整段最多多久（秒）：別的行程等鎖檔超過 15 分鐘就硬闖，硬闖時可能正好打在退回的中間
    gate_hold_max_seconds: float = 600.0
    #: 替收拾（卸新的、載回舊的與跟著不見的、驗舊的）留多久；前進的步驟只能用到「總時限－這段」
    restore_reserve_seconds: float = 240.0
    #: 送一次載入最多等多久（秒）；逾時不放閘門，每 `load_poll_seconds` 秒看一次它出現了沒，最多看到這段操作的期限
    load_timeout_seconds: float = 180.0
    load_poll_seconds: float = 5.0
    #: 卸載最多等多久（秒）
    unload_timeout_seconds: float = 60.0
    #: 載完確認能算，每一題最多等多久（秒）
    verify_timeout_seconds: float = 60.0
    #: 等閘門最多等多久（秒）：等不到這次不做（主控台回「顯示卡忙」、每分鐘的檢查略過這一輪）
    gate_seconds: float = 120.0
    #: 每分鐘的檢查多久一輪；勾著的不在滿多久才自己載回（躲換入審核模型、換主模型那幾十秒的不在）
    check_seconds: float = 60.0
    absent_seconds: float = 120.0
    #: 後端最近壞過（自癒）多久內不自己載；外面清空過（兩顆以上同時不見）多久內不自己載
    quiet_seconds: float = 1800.0
    wipe_quiet_seconds: float = 600.0
    #: 顯示卡放不放得下：它用到的每張卡除了它要的之外至少還要留多少（GiB）。預設不留：放哪幾顆是群主決定，bot 只擋放不下的
    #: （讀字模型載完那張卡只剩約 0.1 GiB，照樣正常）
    vram_margin_gb: float = 0.0
    #: 載完它用到的卡剩不到這麼多（GiB）算「快滿了」：不擋，只在確認畫面與結果標出來（可能溢到共用記憶體、變慢）；
    #: 主模型載著時再載別顆、估計會低於它，才量主模型載那顆前後的速度（見 `main_slowdown_ratio`）
    vram_tight_gb: float = 1.0
    #: 主模型的產生速度比載那顆之前掉超過這個比例（再量一次也一樣）才重載主模型；同一顆模型因為這條重載主模型，
    #: `main_reload_cooldown_seconds` 內最多一次
    main_slowdown_ratio: float = 0.15
    main_reload_cooldown_seconds: float = 3600.0
    #: 量到的佔用要差超過多少（GiB）才改寫
    footprint_min_change_gb: float = 0.1
    #: 換主模型的驗證每一題最多等多久（秒）；新的產生速度不到舊的這個比例就再量一次，還是不到就退回（多半是溢到共用記憶體）
    switch_verify_timeout_seconds: float = 60.0
    switch_speed_ratio: float = 0.5
    #: 量速度那題產生幾個 token
    speed_max_tokens: int = 128
    #: 換角色之後盯換下來的那顆多久、多久看一次（秒）：換之前就排好的請求帶著舊名字會把它叫回來
    retire_watch_seconds: float = 180.0
    retire_watch_poll_seconds: float = 10.0

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    @classmethod
    def settings_customise_sources(cls, settings_cls: type[BaseSettings], init_settings: Any, env_settings: Any,
                                   dotenv_settings: Any, file_secret_settings: Any) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class ImpressionModerationSettings(BaseSettings):
    """他人印象審核（`services.community.impression_moderation_service`）的細項。只吃 class 預設值，改了要重啟。"""

    #: 回答只有七個欄位的 JSON：給上限，模型寫不停時不會拿著顯示卡寫到逾時
    max_tokens: int = 400
    #: 一次審核請求等回應的上限（秒；排隊等閘門、換模型的時間不算）
    timeout_seconds: int = 90

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    @classmethod
    def settings_customise_sources(cls, settings_cls: type[BaseSettings], init_settings: Any, env_settings: Any,
                                   dotenv_settings: Any, file_secret_settings: Any) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class AskAIChatSearchSettings(BaseSettings):
    """/askai 的聊天紀錄搜尋工具（`llm.retrievers.chat_search`）的細項；開關在 settings/switches.json 的
    `askai_chat_search_mode`。只吃 class 預設值。"""

    #: 怎麼用這個工具的規則：只在真的有工具時接在系統提示詞後面（改檔即生效）
    rules_path: str = prompt_file("askai_chat_search_rules.txt")
    #: 字面模式最多列幾個人、每個人最多列幾個頻道、附幾則原文；原文從最近幾則命中裡挑（整張表照時間排很貴，只排命中的）
    phrase_speakers: int = 5
    phrase_channels: int = 3
    phrase_examples: int = 2
    phrase_scan_rows: int = 300
    #: 字面模式要找的話至少幾個字（空白不算）；不到就改照意思找。三個字以上走 trigram 索引（毫秒），兩個字以下要掃整張表
    #: （資料不在快取時十幾秒）。/askai 是有人專程問、等得起，而且「誰常說某兩個字」只有掃得出來，所以預設不擋；
    #: 插話等不起，建工具時給 `AmbientSearchSettings.chat_phrase_min_chars`
    phrase_min_chars: int = 1
    #: 語意模式回幾則例句、太短的不算（反應詞撐不起一個印象）
    topic_limit: int = 8
    topic_min_chars: int = 6
    #: 語意模式的統計（「最像的句子裡誰說了幾句」）最多看幾句、距離超過多少就不算像（每則訊息最近的鄰居約 0.2、前十名約 0.25～0.36）
    topic_tally_limit: int = 100
    topic_max_distance: float = 0.5
    #: 每則原文最多給模型幾個字（工具結果也佔 context）
    text_max_chars: int = 160
    #: 一次查詢在資料庫最多跑幾秒（字面模式兩個字以下是全表掃描；照意思找在資料離開快取時要讀上萬個頁面）；
    #: 逾時回錯誤給模型，別讓整個回答卡住
    statement_timeout_seconds: float = 20.0

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class AskAIImageReadSettings(BaseSettings):
    """/askai 讀文章裡的圖（`llm.retrievers.images`）的細項；開關在 settings/switches.json 的 `askai_image_read_mode`。
    只吃 class 預設值。門檻與上限的來源（實測的圖、驗證的樣本）記在交接檔的讀圖區塊。"""

    #: 讀圖工具的使用規則（改檔即生效）：檔裡每一段用【標題】開頭，只接這次真的有的那個工具的那一段
    rules_path: str = prompt_file("askai_image_read_rules.txt")
    #: 有讀字模型時，主模型對照縮圖整理版面用的提示詞；沒有讀字模型時，主模型自己看圖用的提示詞
    organize_prompt_path: str = prompt_file("image_read_organize.txt")
    self_read_prompt_path: str = prompt_file("image_read_self.txt")
    #: 有讀圖的工具（沒有讀字模型時的讀圖、看原圖分段）時：/askai 一般的工具輪多給幾輪（搜尋失敗重搜、多讀一篇），
    #: 另外只叫讀圖工具的輪再給幾輪、不佔一般的輪數（實測模型會把一般的輪數用光在搜尋與讀全文，讀圖那一步就沒輪到）
    extra_tool_rounds: int = 1
    image_tool_rounds: int = 1
    #: 有讀字模型時，給主模型「看原圖分段」的工具：讀出來的字分不清哪一塊是誰的時，請主模型對照縮圖把字分段
    #: （一張圖只做一次、存起來）。預設關：實測模型要求看的 7 次，只靠讀出來的字其實都答得對，好處還沒量到；
    #: 量到答對變多再打開。一次最多整理幾張
    view_original: bool = False
    view_max_images_per_call: int = 4

    #: 一題最多讀幾張沒讀過的圖、最多讀多久（同一題讀好幾篇、叫好幾次讀圖工具都共用這一份，秒數從開始讀第一張算；
    #: 時間到了不再開始讀新的一張）；沒讀完的下次讀那篇時接著讀（讀過的存起來，不再讀）。
    #: 攻略文首樓的圖 85% 在 12 張以內；/askai 一次只處理一題，讀太久會擋到排隊的人。不在背景讀、不設每天的上限
    max_images_per_call: int = 12
    max_seconds_per_call: float = 120.0
    #: 沒有讀字模型、改由主模型自己讀時一題最多讀幾張（主模型讀一張要幾十秒）
    vision_max_images_per_call: int = 2
    #: 一張圖最多讀多久：時間到了停在那一塊、讀到的照存，標成只讀了前面一部分。實測最長的官網長圖 12 塊 49 秒；
    #: 擋的是寫滿小字、每一塊都寫到長度上限的圖（沒有上限的話一張可以佔住顯示卡十幾分鐘）
    image_max_seconds: float = 240.0

    #: 下載一張圖的大小上限與時限：連線要在 `download_connect_timeout_seconds` 秒內建立（卡住的主機早點放棄），
    #: 整張不超過 `download_timeout_seconds` 秒；最多跟幾次轉址（每一跳都要在允許的圖床上）
    download_max_bytes: int = 15 * 1024 * 1024
    download_timeout_seconds: float = 20.0
    download_connect_timeout_seconds: float = 5.0
    max_redirects: int = 3
    #: 像素超過這麼多的圖不解（只讀檔頭就判斷）：很小的壓縮檔可以宣告幾億像素，解開會吃掉好幾 GB 記憶體。
    #: 量過最大的官網長圖約 1550 萬像素
    max_image_pixels: int = 50_000_000
    #: 抓不到的圖隔多久再試：暫時的（429、5xx、逾時、沒下載完、讀的時候出錯）從 `retry_first_seconds` 起每次加倍、
    #: 最多 `retry_max_seconds`，連續 `retry_stuck_after` 次以上就跟模型說這張一直抓不到、不用等（照樣照間隔再試：
    #: 一直回 429 的圖床，「晚點再問可能就有」永遠不會成真）；對方說沒有或不給（404、410、403、不是圖）第一次等
    #: `suspect_retry_seconds` 再確認一次，第二次起當成已經不在，`gone_recheck_seconds` 後才再看；重讀的結果比原本差
    #: （圖多半被換掉了）也等這麼久
    retry_first_seconds: float = 600.0
    retry_max_seconds: float = 86_400.0
    retry_stuck_after: int = 5
    suspect_retry_seconds: float = 3_600.0
    gone_recheck_seconds: float = 30 * 86_400.0
    #: 重讀變成沒字（或小圖、動圖）時，原本至少有這麼多字才保留原本的：少於這個多半是當初把沒字的圖亂讀出一兩個詞
    reread_keep_chars: int = 20
    #: 太小的圖不讀（表情、分隔線、圖示）：短邊不到這麼多像素，或總像素不到這麼多。這兩個門檻、`download_max_bytes`、
    #: `max_image_pixels` 改了，之前因此沒讀的圖下次讀到那篇時照新門檻重新判斷（存著當時的尺寸與上限）
    min_side: int = 200
    min_pixels: int = 120_000

    #: 切圖的規則（`llm.preprocess.image_slices.SliceRules`）
    whole_max_pixels: int = 2_400_000
    one_screen_ratio: float = 0.75
    slice_target_pixels: int = 1_500_000
    max_pieces: int = 12
    #: 一個畫面大小的圖放大幾倍給讀字模型（1＝原尺寸整張給）、放大後一格大約多大（超過就分格）。
    #: 小字的攻略圖原尺寸會把名稱讀成亂字；放大後讀的時間約變兩倍
    screen_scale: float = 2.0
    tile_pixels: int = 1_500_000
    #: 讀字模型的上下文長度與一個影像 token 涵蓋的像素數：一塊圖佔的長度＝像素數除以它，剩下的才是能輸出的長度。
    #: 要和後端載入這顆模型時的上下文一致，改了那邊這裡也要改
    ocr_context_tokens: int = 8192
    ocr_pixels_per_token: int = 784
    #: 讀字模型一塊最少要留多少輸出長度；留不到就把這一塊再分成兩塊
    ocr_min_output_tokens: int = 700
    ocr_prompt: str = "Text Recognition:"
    ocr_timeout_seconds: int = 90
    #: 讀字模型讀完後，要不要請主模型對照縮圖把字分段（哪些字屬於同一區）。預設不做：這一步要再佔一次主模型，
    #: 整張圖花的時間就和主模型自己讀差不多。讀字模型只照位置吐字，圖上沒寫出各區塊順序、常答錯「這是誰的」時再開
    organize: bool = False
    #: 主模型整理版面、或自己看圖時：輸出上限、時限、一次最多看幾塊
    organize_max_tokens: int = 2500
    organize_timeout_seconds: int = 180
    vision_max_pieces: int = 6
    #: 讀字模型壞掉之後多久內不再試（秒）；這段時間讀圖都由主模型自己看
    ocr_retry_seconds: float = 3600.0
    #: 群主按重測時讓讀字模型讀一張小圖：等顯示卡閘門與等回應各最多幾秒（等不到閘門算沒測到，不算壞）
    probe_timeout_seconds: float = 30.0

    #: 照官網公告校正名稱：幾個字到幾個字的詞才校正、補回的字在公告裡每百萬字出現不超過幾次才算罕見、
    #: 官網公告多久看一次有沒有變（秒）
    name_min_chars: int = 3
    name_max_chars: int = 8
    name_rare_per_million: float = 100.0
    names_refresh_seconds: float = 900.0
    #: 一張夠大的圖讀出來不到這麼多字，就標成「主要不是文字」（地圖、立繪）：答案可能在圖形裡，讓模型請人看原圖
    sparse_text_chars: int = 60
    sparse_min_pixels: int = 1_000_000
    #: 回給模型的圖片文字最多幾個字（工具結果也佔 context）
    text_max_chars: int = 6000

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class AmbientSearchSettings(BaseSettings):
    """插話上網查（`llm.ambient.ambient_search`）的細項；開關在 settings/switches.json 的 `ambient_search_mode`。
    只吃 class 預設值。"""

    #: 每天最多幾次有查的插話（成本在多出來的那一輪模型呼叫）；用完當天不再宣告工具
    daily_limit: int = 30
    #: 一次插話最多查幾輪；同一輪只執行第一個工具呼叫
    max_tool_rounds: int = 1
    #: 插話專用的查詢規則（接在插話 prompt 後面，只在有工具時給；改檔即生效）
    rules_path: str = prompt_file("ambient_search_rules.txt")
    #: 插話查聊天紀錄時，照字面找的話至少幾個字；不到就改照意思找（兩個字以下要掃整張表，插話等不起）
    chat_phrase_min_chars: int = 3
    #: 準備情報工具（連 search-mcp 列工具）最多等幾秒：它卡住時不該拖住每一次插話
    intel_prepare_seconds: float = 5.0

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class PersonaAgentSettings(BaseSettings):
    """人格擷取 agent 的排程設定。

    agent 的完整描述寫自己的表（`persona_agent_versions`），bot 讀不到；發布在 `publish_mode="on"`
    時才把挑過的精簡版寫進 `auto_personality`（見 `llm.persona.agent.publish`）。2026-10-13 起沒有
    production 萃取備援：agent 沒寫到的人維持最後一版描述。

    **只吃 class 預設值，不吃環境變數**（同 `AmbientChatSettings` /
    `DiaryReflectionSettings`）。少了下面那組 `model_config` 的話，欄位名會直接變成
    環境變數名——`ENABLED` 打得開這支排程、`MODE` 改得掉樣本模式，而這種通用名字誰都
    可能撞到；`mode` 又是 `Literal`，compose 隨便來一個 `MODE=production` 就會讓這個類
    建構失敗。開關留在 code 裡，git 也才看得出誰什麼時候開的。
    """

    #: 開啟後才會接上 `discord_bot` 04:00 排程的第 ④ 步（production 跑完才輪到它）。
    enabled: bool = True

    #: sample＝每晚只跑 `sample_size` 人（輪替，最久沒跑的優先）
    #: all   ＝跑所有符合門檻的人
    #: 先 sample 幾晚把剩餘的失敗模式抓出來，穩定後改 all——改設定不必改程式。
    mode: Literal["sample", "all"] = "sample"

    #: **26 是從「兩小時內幾乎不可能被 deadline 截斷」回推的**，不是憑感覺：
    #: 三晚實測平均 270／265／284 秒／人，26 人約 118 分；production 04:15 收工，
    #: agent 06:13 結束，離 07:00 還有 47 分緩衝。最壞情況（每人都跑滿最慢的 339 秒）
    #: 是 169 分，撞到 deadline 也只是把剩下的記 `unrun` 留到明晚，不會失控。
    #:
    #: **為什麼不是 6**：6 人時 68 人的池子要 11 晚才輪完一圈，一週下來會產出
    #: 42 個人的 v1、**零個 v2**——而 agent 的核心假設正是「累積式 diff 會不會越修
    #: 越準」，那一週完全驗不到。26 人輪一圈只要 2.6 晚，一週每人跑 2.7 次，
    #: 廣度（68 人全覆蓋）與深度（v2、v3）同時拿得到。
    #:
    #: 另一個好處是統計：6 個樣本時一個異常值就能歪掉當晚的幻覺率（8/31 那晚
    #: 假證據 5 個，數字直接翻三倍），26 個樣本才撐得起評比。
    #:
    #: 評比決定採用之後再往上調——那時關心的是覆蓋率，不再是版本演化。
    sample_size: int = 26

    #: 硬停時間（本地時；跨過就停手，沒跑到的人明晚優先）。
    #: 實測活躍使用者約 4.4 分／人，56 人約 3.4 小時 → 04:15 開始會跑到 07:40，
    #: 那時群裡開始有人聊天，agent 每步禮讓十分鐘再硬上反而最擾民。
    deadline_hour: int = 7

    #: 發布：把精簡版寫進 `auto_personality` 給插話／askai 讀（04:00 排程的第 ⑤ 步，見
    #: `llm.persona.agent.publish`）。off＝不做；dry_run＝只算、寫 log，不寫入——上線前先看
    #: 挑出來的東西對不對；on＝寫入。
    #: `enabled` 關掉時一律當 off（`publish.effective_publish_mode`）：沒有新版本可發布。
    publish_mode: Literal["off", "dry_run", "on"] = "on"

    #: 納入門檻。**刻意比 production 寬**（production 是 14 天 10 則）：
    #: 14 天 <10 則的人 production 直接跳過，而那正是 agent 唯一明確贏的族群
    #: （實測 7 天 1 則、90 天 91 則的案例，agent 自行擴大回溯後產出零幻覺的完整描述）。
    min_messages_days: int = 90
    min_messages: int = 5

    model_config = SettingsConfigDict(
        # siblings 用 extra="ignore" 是因為它們讀 `.env`——env_file 會把整份檔案的 key
        # 全餵進來，forbid 會被無關的 key 炸掉。這個類不讀 `.env`，所以維持 forbid：
        # 測試會用 `PersonaAgentSettings(mode="all")` 這種 kwargs 建構，打錯字要噴錯。
        extra="forbid",
        frozen=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


class DiaryReflectionSettings(BaseSettings):
    """AI 每日日記回顧（v1）：每天在專屬頻道用琇紫口吻寫一段當天感想。

    純表達、不改行為——只反映它對今天的感受，不影響它對任何人的插話態度。
    與 ambient 共用人格/守則 prompt；社交來源預設＝插話頻道（ambient_chat_channel_id）。
    """

    enabled: bool = True
    # 日記發布頻道（channel_registry「AI 日記頻道」寫入 config.json 的 key）
    diary_channel_config_key: str = "ai_diary_channel_id"
    # 回顧哪個頻道的互動（預設＝插話頻道，就是它的社交場）
    source_channel_config_key: str = "ambient_chat_channel_id"

    # 日記人設＝共用人格 + 共用守則 + 日記行為（與 ambient 同源，只換最後一層）
    use_shared_identity: bool = True
    identity_path: str = prompt_file("persona_identity.txt")
    guardrails_path: str = prompt_file("persona_guardrails.txt")
    prompt_path: str = prompt_file("diary_reflection_prompt.txt")

    # 排程（台北時區）：每天幾點寫日記
    schedule_hour: int = 0
    schedule_minute: int = 0

    # 回顧範圍：過去幾小時、最多取幾則、每則截斷長度
    lookback_hours: int = 24
    max_messages: int = 180
    max_chars_per_msg: int = 200
    # 把回顧視窗切成幾個等長時段平均取樣（避免只抓到深夜那段、早上中午被截掉）
    transcript_buckets: int = 6

    # 生成：model=None 用 ambient_model；think=None 用後端預設；日記長度上限（post 前安全截）
    model: str | None = None
    think: bool | None = None
    max_diary_chars: int = 1500

    # debug 觀測
    debug_log: bool = True
    debug_prompt_log_path: str = str(LOGS_DIR / "diary_prompt.txt")
    debug_log_max_bytes: int = 5 * 1024 * 1024
    debug_log_backup_count: int = 3

    model_config = SettingsConfigDict(extra="ignore", frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)



class EmojiAutofillSettings(BaseSettings):
    """看到沒描述的表情或貼圖時，背景讓模型看圖補字典（`llm.preprocess.emoji_autofill`）。

    補哪些：別的伺服器的表情與貼圖、本伺服器表情字典裡空白或只有類別字的行；使用者寫過的描述不動。
    每個只看一次（寫進字典就查得到），沒出現過的不處理。只吃 class 預設值，理由同 `PersonaAgentSettings`。
    """

    #: off＝不做；dry_run＝看圖、寫 log，不寫檔（改 prompt 後想先抽查時用）；on＝寫入字典
    #: 2026-10-02 使用者同意直接正式寫入（實測 10 個有 4 個偏，偏的由使用者看到再改，AI 不會再動）
    mode: Literal["off", "dry_run", "on"] = "on"

    #: 每天最多看幾張（含失敗與看不出來的）。近 30 天別的伺服器的表情 168 種，平均一天不到 6 種新的
    daily_limit: int = 30
    #: 看不出來、失敗、或試跑看過的，隔多久才再看同一個
    retry_hours: int = 24
    #: 04:00 維護（人格萃取、persona agent）在用模型，這段時間不跑；錯過的下次被看到再補
    quiet_start: str = "04:00"
    quiet_end: str = "07:30"

    #: 描述長度上限（字典檔頭的填寫指南寫 5～15 字）
    max_description_chars: int = 15
    #: 給模型看的訊息每則截斷長度
    max_context_chars: int = 200

    prompt_path: str = prompt_file("emoji_autofill_prompt.txt")
    #: 每天第一次改寫字典前備份到這裡，各保留 `backup_keep` 份
    backup_dir: str = str(LOGS_DIR / "dictionary_backup")
    backup_keep: int = 14

    #: 逾時就當這次失敗（下次被看到、過了 `retry_hours` 再試）。不另設 context 長度：
    #: 有的後端換 context 長度要重載模型，會拖慢插話
    timeout_seconds: int = 120

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)

class KnowledgeJobSettings(BaseSettings):
    """夜間資料庫早晚兩輪與本地補寫（`llm.ambient.ambient_knowledge`）的細項；開關在 settings/switches.json 的
    `knowledge_mode`（收集與查證）、`knowledge_local_draft_mode`（連不上線上模型時本地補寫草稿）。

    每天能花多少不在這裡：每輪開始前問用量帳今天夜間還能花多少（`BudgetToday.nightly_usd`：乾爹與夜間共用這期的總額，
    替乾爹留了、照剩幾天平均；插話與本地 /askai 記在夜間工作區的網搜備援只算進這期已用）。這裡的錢都是「從那個數裡怎麼分」。
    其餘是查證的門檻（幾個網站、幾個人、讀不到的頁改用搜尋摘要搜幾次）、查過沒寫的詞多久不再查、到期重查的天數（熱門的
    提早；專有名詞不照熱度，改看上次驗證之後有沒有人問過）、熱度怎麼算；白天帶條目的字數（`inject_*`）也在這裡：
    夜間寫的字要照它排，工作包開頭寫給模型的是同一個數。
    只吃 class 預設值，理由同 `PersonaAgentSettings`。
    """

    #: 夜間設定初值。每輪從所選供應商挑基本款，錢多到品質階梯最上一級才換 `larger_model`
    model: str = "claude-sonnet-5-5"
    larger_model: str = "claude-opus-5-5"

    #: 晚上一批交給 Hermes 幾個詞：一批一件工作，批越大每個詞分到的工具輪越少，越小則每批重送一次工作說明
    terms_per_batch: int = 8
    #: 剩的錢不到這個數就不開新的一批：一次呼叫的預扣（輸出上限的費用）約 0.16，再少連一輪查詢都做不完；照詞數分到的
    #: 比這少時也給這麼多（先查前面幾批，查不完的留到下一晚）
    min_batch_usd: float = 0.35
    #: 早上整理新聞那一件的預算（照今天能花的再夾一次）；晚上那輪會先替還沒跑的早上留這麼多
    morning_usd: float = 0.4
    #: 一晚最多查幾個詞；錢多時（品質階梯第 5 級）放寬到 `rich_terms_per_night`
    max_terms_per_night: int = 20
    rich_terms_per_night: int = 40
    #: 一批最多跑多久（秒），也不會超過時段的結束
    job_max_seconds: int = 900
    #: 思考強度：平常低，錢多時（第 4 級）調中
    reasoning_effort: ClaudeReasoningEffort = "low"
    rich_reasoning_effort: ClaudeReasoningEffort = "medium"

    #: 兩個時段（本機時區的 時, 分）。晚上避開 00:00 日記、02:30 週日自動重開機、03:00 補算向量；早上在 04:00～07:30
    #: 維護之後。被重啟打斷的那一輪，同一個時段裡再接一次
    evening_window: tuple[tuple[int, int], tuple[int, int]] = ((1, 0), (2, 20))
    morning_window: tuple[tuple[int, int], tuple[int, int]] = ((8, 0), (9, 30))
    #: 時段剩不到這麼多秒就不開新的一批（一批做不完會被叫停，錢白花）
    window_tail_seconds: int = 300

    #: 候選回看幾天；錢多時（第 6 級）回看 `rich_candidate_days`
    candidate_days: int = 14
    rich_candidate_days: int = 30
    #: 查過沒寫的詞多久內不再當候選（過了之後還要有新的出現紀錄才再查）：判定不用寫的（一般詞、大家都知道的、指某位群友、
    #: 政治）`skip_not_worth_days`；查不到、拿不準、想寫但佐證或內容沒過的 `skip_not_found_days`（之後可能查得到，間隔短一點）
    skip_not_worth_days: int = 90
    skip_not_found_days: int = 30
    #: 每個詞送幾則群友訊息當上下文（第 3 級放寬）；每則截到幾個字
    samples_per_term: int = 3
    rich_samples_per_term: int = 6
    excerpt_chars: int = 200
    #: 每個詞叫它最多查幾次（第 2 級放寬）：寫在工作說明裡，Hermes 那邊數不到
    searches_per_term: int = 2
    rich_searches_per_term: int = 4
    #: 核對時網頁佐證讀不到（被擋、要跑程式才看得到）：bot 自己重搜這個詞、拿同一頁的搜尋摘要核對，每個詞最多搜幾次
    #: （SearXNG、不花錢；搜尋之間照 `news_query_gap_seconds` 隔開）
    snippet_searches_per_term: int = 2
    #: 工作包附近幾天的事件（晚上對時間、早上併同一件事）
    evening_event_days: int = 7
    morning_event_days: int = 3

    #: 品質階梯：今天能花的 ÷ 候選數＝每個詞分到的錢（美元），到了門檻依序打開（一級比一級貴）。
    #: ① 讀網頁全文（search-mcp 的讀全文工具；只有搜尋摘要時引文常被截斷，佐證核對不過）
    ladder_read_page_usd: float = 0.05
    #: ② 每個詞多查幾次
    ladder_more_searches_usd: float = 0.07
    #: ③ 每個詞多送幾則群友訊息
    ladder_more_messages_usd: float = 0.09
    #: ④ 思考強度調中
    ladder_effort_usd: float = 0.12
    #: ⑤ 一晚多查幾個詞
    ladder_more_terms_usd: float = 0.15
    #: ⑥ 候選回看更久、到期的可信詞義重查
    ladder_more_candidates_usd: float = 0.2
    #: ⑦ 換大一級的模型（最貴，最後才開）
    ladder_larger_model_usd: float = 0.4

    #: 早上的新聞搜尋（SearXNG 的新聞類，只收科技、遊戲、動漫流行文化、重大事件；不放政治字眼）
    news_queries: tuple[str, ...] = ("科技新聞", "AI 人工智慧", "顯示卡", "手機遊戲", "遊戲 新作", "動漫 新番", "地震", "颱風")
    #: 夜間每次搜尋之間隔幾秒（早上的新聞搜尋、本地補寫、核對時重搜摘要）：連打會讓搜尋引擎把這台擋掉（擋了要冷卻半小時，
    #: 白天插話與 /askai 也查不到）
    news_query_gap_seconds: float = 30.0
    #: 每個來源（一條新聞搜尋、一個爬蟲）最多取幾則
    per_source_items: int = 15
    #: 早上每則的摘要截到幾個字
    news_summary_chars: int = 200

    #: 引文照「…」切段，每段至少這麼多字才拿來比對（太短的片段到處都找得到，不算證據）
    quote_min_chars: int = 8
    #: 升級門檻。公開名詞：通過引文核對的網頁要來自幾個不同的網站（群友自己貼的連結不算）
    web_min_sites: int = 2
    #: 群內用語：通過核對的群友訊息至少幾則、來自幾個人（只算主伺服器的訊息）
    group_min_messages: int = 2
    group_min_people: int = 2
    #: 時間對不上：群裡第一次出現在這幾天內，而有日期的網頁佐證全都早於這麼多天，就不升（多半是撞名的舊東西）
    fresh_first_seen_days: int = 7
    stale_page_days: int = 730

    #: 寫進資料庫的字：解釋、群裡的用法、別名各自的字數上限；群裡的用法跟工作包的訊息有連續這麼多字一樣就算照抄
    meaning_max_chars: int = 120
    usage_max_chars: int = 120
    alias_max_chars: int = 30
    max_aliases: int = 5
    copy_run_chars: int = 20
    #: 早上的事件：標題、摘要的字數上限
    title_max_chars: int = 40
    summary_max_chars: int = 160
    #: 白天帶進對話（插話、/askai、乾爹串的 <knowledge>）：一則訊息的條目合起來最多幾個字、每條最多幾個字。每條連開頭的
    #: 「詞（類別，日期）：」一起算，/askai 附的另一個意思也算進總數；照排好的順序一條條試，放不下的跳過、接著試後面的。
    #: 每條上限的兩倍不能超過總數（下面的驗證擋）：/askai 的主行與另一個意思一起帶或一起不帶，最多是兩條的字數，
    #: 排第一的（在問的那個詞）才一定放得下。兩個都是起始值，看每則記的那行 log 再調
    inject_budget_chars: int = 600
    inject_line_chars: int = 160

    #: 可信詞義過幾天要重查（照類別；沒列到的用 `default_ttl_days`）。專有名詞（角色、地名、作品名、常駐玩法）的意思
    #: 幾乎不會變，一年才重查
    ttl_days_by_category: dict[str, int] = {"news": 14, "event": 30, "version": 42, "tech": 90, "game": 90, "acg": 90,
                                            "meme": 180, "group": 180, "name": 365}
    default_ttl_days: int = 90
    #: 熱門的可信詞義提早重查：近 `heat_days` 天一般聊天裡講到的人數到 `hot_people`，到期天數取類別天數與
    #: `hot_ttl_days` 小的那個（突然熱起來的詞常是意思變了）。兩個都是起始值，看幾週熱度的分布再調。
    #: `proper_noun_categories` 的不照熱度提早：角色、作品熱起來多半是新卡池、新一季，意思沒變
    hot_people: int = 5
    hot_ttl_days: int = 14
    #: 專有名詞的類別：熱門不提早重查；改成群友在上次驗證（或重查）之後問過「X 是誰／是什麼」才提早（常是撞到別的作品
    #: 裡同名的東西），但離上次驗證至少 `asked_recheck_after_days` 天：熱門角色天天有人問，不設間隔就每晚重查
    proper_noun_categories: tuple[str, ...] = ("name",)
    asked_recheck_after_days: int = 7
    #: 一晚最多重查幾條到期的；重查沒過（查不到、拿不準、佐證沒過）的那條過幾天才再排（不然每晚都到期、每晚花錢）。
    #: 跟候選的 `skip_not_found_days` 分開：重查的是已經可信、白天在帶的條目，晚一點確認比候選急
    recheck_per_night: int = 5
    recheck_skipped_days: int = 7
    #: 熱度看近幾天的一般聊天（原始訊息表）；那一句的時間上限（秒），逾時只記警告、這一輪照算完
    heat_days: int = 14
    heat_timeout_seconds: float = 30.0

    #: 開寫入（knowledge_mode=on）前至少要照跑不寫做完幾晚，不到之前照樣只記不寫
    dry_run_nights_before_on: int = 3

    #: 本地補寫：當天幾點前做完（04:00 維護的最後一步，要在 07:30 維護時段結束前收掉）、一晚最多幾個詞、每個詞讀幾頁搜尋結果
    local_draft_deadline: tuple[int, int] = (7, 20)
    local_draft_max: int = 5
    #: 同題試跑累積幾組完整判定就停下等審閱。故障補寫仍照原條件運作。
    local_compare_target: int = 30
    local_draft_pages: int = 3
    #: 本地補寫每次叫模型最多等幾秒
    local_draft_timeout: int = 300

    model_config = SettingsConfigDict(extra="forbid", frozen=True)

    @model_validator(mode="after")
    def _first_entry_always_fits(self) -> "KnowledgeJobSettings":
        """白天帶條目的兩個字數對不上（每條上限不是正數、兩條就超過總數）就建不出來：改數字的人當場看到，不是等某一則的
        log 才發現在問的那個詞沒帶。"""
        if self.inject_line_chars <= 0 or 2 * self.inject_line_chars > self.inject_budget_chars:
            raise ValueError(
                "inject_line_chars 要大於 0，而且兩倍不能超過 inject_budget_chars"
                f"（現在 {self.inject_line_chars}／{self.inject_budget_chars}）：/askai 一個詞最多帶兩條，"
                "超過的話連在問的那個詞都放不下")
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: Any,
        env_settings: Any,
        dotenv_settings: Any,
        file_secret_settings: Any,
    ) -> Tuple[Any, ...]:
        """停用 env/dotenv，僅接受初始化參數與 class 預設值。"""
        return (init_settings,)


def load_context_safety_rules(path: str | Path) -> LLMContextSafetyRules:
    """讀取並驗證 safety rules JSON（嚴格模式：缺檔或缺值直接拋錯）。"""
    safety_path = Path(path)

    if not safety_path.exists():
        raise FileNotFoundError(f"找不到 context safety rules 檔案: {safety_path}")

    try:
        content = safety_path.read_text(encoding="utf-8").strip()
        if not content:
            raise ValueError(f"context safety rules 檔案為空: {safety_path}")

        raw_data = json.loads(content)
        if not isinstance(raw_data, dict):
            raise ValueError(f"context safety rules 內容必須為 JSON object: {safety_path}")

        return LLMContextSafetyRules.model_validate(raw_data)
    except Exception as exc:
        logger.error("載入 context safety rules 失敗（嚴格模式）: %s", exc)
        raise RuntimeError(f"無法載入 context safety rules: {safety_path}") from exc


def _parse_llm_runtime_config(raw: str) -> LLMRuntimeConfig:
    content = raw.strip()
    if not content:
        raise ValueError("LLM runtime config 檔案為空")
    raw_data = json.loads(content)
    if not isinstance(raw_data, dict):
        raise ValueError("LLM runtime config 內容必須為 JSON object")
    return LLMRuntimeConfig.model_validate(raw_data)


def online_provider(model: str | None, *, path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> str | None:
    """只接受價目表上的完整名稱，避免把本地蒸餾模型當成線上請求。"""
    name = (model or "").strip()
    if not name:
        return None
    try:
        config = load_llm_runtime_config(path)
    except RuntimeError:
        return None
    if name in config.claude.models:
        return "claude"
    if name in config.openai.models:
        return "openai"
    return None


def is_claude_model(model: str | None, *, path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> bool:
    return online_provider(model, path=path) == "claude"


def is_openai_model(model: str | None, *, path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> bool:
    return online_provider(model, path=path) == "openai"


def is_online_model(model: str | None, *, path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> bool:
    return online_provider(model, path=path) is not None


# ---------- 寫設定檔：只改這次的鍵、保留排版、驗證、換名前比對 ----------

#: 測試行程設成 True（`test/__init__.py`）：漏了替身的測試要寫正式的設定檔時直接丟錯
_BLOCK_REAL_WRITES = False


class RuntimeConfigNotWritten(NotWrittenError):
    """設定檔確定沒寫（原檔不動）。"""


class RuntimeConfigUnreadable(RuntimeConfigNotWritten):
    """設定檔現在讀不懂（手改存了壞的 JSON、驗證不過）：先修好再改。"""


class RuntimeConfigConflict(RuntimeConfigNotWritten):
    """畫面顯示之後、按下去之前設定檔被改了，這次要改的已經對不上（例：主模型已經不是原本那顆）。"""


class RuntimeConfigInvalid(RuntimeConfigNotWritten):
    """照這次的改法改完，設定檔的驗證不過（訊息是驗證器那句）。"""


@dataclass(frozen=True)
class ConfigWrite:
    """寫了設定檔（`written` 是 False＝要改的跟現在一樣，不用寫）。`overwritten`＝換名之後馬上被別人改過，請群主看一下。"""
    before: LLMRuntimeConfig
    after: LLMRuntimeConfig
    written: bool
    overwritten: bool = False


def config_backup_dir() -> str:
    """設定檔改寫前的每日備份放哪：環境變數 `LLM_CONFIG_BACKUP_DIR` 有設就用（測試行程指到暫存目錄），否則 `/logs` 底下。
    `LOGS_DIR` 不跟 `APP_ROOT` 走，測試不換的話會在正式的備份資料夾寫出當天的假備份，群主那天第一次改就不會再備份。"""
    return os.environ.get("LLM_CONFIG_BACKUP_DIR") or str(LOGS_DIR / "llm_runtime_config_backup")


def validation_reason(exc: BaseException) -> str:
    """驗證器那一句（pydantic 的錯誤去掉前綴）；JSON 壞掉回解析錯誤本身。"""
    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            first = errors()[0]
        except (IndexError, TypeError):
            return str(exc)
        where = ".".join(str(part) for part in first.get("loc", ()))
        message = str(first.get("msg", "")).removeprefix("Value error, ")
        return f"{where}：{message}" if where else message
    return str(exc)


def preview_llm_runtime_config(changes: Sequence[JsonChange], *, path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> Optional[str]:
    """照這次的改法在記憶體裡改一次、跑一次驗證（不寫檔）：回驗證器那一句（讀不到、讀不懂、改完不過），過了回 None。
    主控台的確認畫面不另寫一份設定檔規則，直接把驗證器的話顯示出來。"""
    try:
        text = Path(path).read_text(encoding="utf-8")
        _parse_llm_runtime_config(edit_json_text(text, changes))
    except (OSError, ValueError) as exc:
        return validation_reason(exc)
    return None


def update_llm_runtime_config(changes: Sequence[JsonChange], *, path: str | Path = LLM_RUNTIME_CONFIG_PATH,
                              expect: Optional[Callable[[LLMRuntimeConfig], Optional[str]]] = None,
                              backup_dir: str | Path | None = None) -> ConfigWrite:
    """改設定檔的這幾個鍵：讀最新內容 → 讀得懂才改 → `expect(改之前)` 回原因就不改（比的是意思：例「主模型已經不是 A 了」；
    別人剛改了不相干的鍵不算）→ 原文只改這幾個鍵 → 驗證 → 換名（換名前再比一次全文、被改了照最新的重算）→ 熱讀拿到新的。

    結果只有兩種：丟 `RuntimeConfigNotWritten`（或 `NotWrittenError`）＝確定沒寫；回 `ConfigWrite`＝寫了（或不用寫）。
    同步函式（讀寫檔），async 呼叫端丟執行緒；bot 只在拿著顯示卡閘門時叫。"""
    if _BLOCK_REAL_WRITES and Path(path).resolve() == Path(LLM_RUNTIME_CONFIG_PATH).resolve():
        raise RuntimeError("測試行程不能寫正式的 LLM runtime 設定檔：請給暫存的 path")
    parsed: dict[str, LLMRuntimeConfig] = {}

    def transform(old: str) -> str:
        try:
            before = _parse_llm_runtime_config(old)
        except ValueError as exc:
            raise RuntimeConfigUnreadable(f"設定檔現在讀不懂：{validation_reason(exc)}；先修好再改") from exc
        if expect is not None:
            reason = expect(before)
            if reason:
                raise RuntimeConfigConflict(reason)
        try:
            new = edit_json_text(old, changes)
        except ValueError as exc:
            raise RuntimeConfigNotWritten(f"設定檔改不了：{exc}") from exc
        try:
            after = _parse_llm_runtime_config(new)
        except ValueError as exc:
            raise RuntimeConfigInvalid(validation_reason(exc)) from exc
        parsed["before"], parsed["after"] = before, after
        return new

    rewrite = update_text(path, transform, backup_dir=backup_dir or config_backup_dir())
    try:
        load_llm_runtime_config(path)   # 熱讀拿到新的內容（update_text 已丟掉快取）
    except RuntimeError:
        logger.warning("設定檔寫完讀不回來：%s", path)
    return ConfigWrite(parsed["before"], parsed["after"], rewrite.written, rewrite.overwritten)


# ---------- 換下來的模型：設定檔換了角色時記下舊名，拿到顯示卡閘門的請求照它改送或不送 ----------

#: 主模型那幾個欄位用的都是一般的對話模型：從這幾欄換下來的，請求轉給新的主模型
_MAIN_FIELDS = ("model", "ambient_model", "personality_model")
#: 看時間經過這個名字（只記下「幾點換下來的」，不設期限）
_replace_clock = time.time


@dataclass(frozen=True)
class Replaced:
    """一顆從設定檔換下來的模型。`successor`＝請求改送哪一顆（照著鏈往下找到的）；None＝墓碑：讀字、向量、重排、審核
    換下來或清空的，請求不送（照一般路徑送，後端會照它存的選項自己把它載進來）。`roles`＝它換下來之前擔任的角色。"""
    name: str
    successor: Optional[str]
    roles: tuple[str, ...]
    at: float


_REPLACED_LOCK = threading.Lock()
#: 路徑 → 那個檔上一份成功解析的內容
_LAST_CONFIG: dict[str, LLMRuntimeConfig] = {}
#: 路徑 → 名稱（model_key）→ 那一筆紀錄
_REPLACED: dict[str, dict[str, Replaced]] = {}


def _path_key(path: str | Path) -> str:
    return str(Path(path).resolve())


def _kept_names(cfg: LLMRuntimeConfig) -> set[str]:
    """這一份設定檔還留著的模型：角色、目前後端的換入清單（與常駐清單）。"""
    kept = set(cfg.model_roles())
    profile = cfg.backends.get(cfg.backend)
    if profile is not None:
        kept.update(model_key(name) for name in profile.swap_in_models)
        kept.update(model_key(name) for name in profile.resident_models)
    return kept


def _note_replacements(path: str | Path, cfg: LLMRuntimeConfig) -> LLMRuntimeConfig:
    """設定檔內容換了而且解析成功時，跟這個路徑上一份比：上一份是角色、這一份已經不留著的記一筆；這一份留著的刪掉紀錄。"""
    key = _path_key(path)
    with _REPLACED_LOCK:
        previous = _LAST_CONFIG.get(key)
        _LAST_CONFIG[key] = cfg
        table = _REPLACED.setdefault(key, {})
        kept = _kept_names(cfg)
        for name in [name for name in table if name in kept]:
            del table[name]
        if previous is None:
            return cfg
        successor = cfg.model.strip() or None   # 送出時照設定檔寫的名字（自己登記的模型要帶 user.）
        for name, roles in previous.model_roles().items():
            if name in kept:
                continue
            main = any(role in _MAIN_FIELDS for role in roles)
            table[name] = Replaced(name, successor if main else None, roles, _replace_clock())
            logger.info("設定檔換下了模型 %s（原本是 %s）：%s", name, "、".join(MODEL_ROLE_LABELS[r] for r in roles),
                        f"排隊中的請求改送 {successor}" if main else "排隊中的請求不送、由呼叫端退回")
    return cfg


def replaced_model(name: str | None, *, path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> Optional[Replaced]:
    """這顆模型是不是從設定檔換下來的：是就回那筆紀錄（`successor` 是照著鏈找到的最後一顆；鏈上繞圈或接到墓碑就是墓碑）。
    查之前先熱讀一次設定檔，這次的變化才比得到。不設期限：會一直帶舊名的只有排隊中的請求與整批先解析好名稱的長工作，
    兩者都該送新的；行程重啟就清空（排隊的請求也沒了）。"""
    try:
        load_llm_runtime_config(path)
    except RuntimeError:
        pass
    key = model_key(name)
    with _REPLACED_LOCK:
        table = dict(_REPLACED.get(_path_key(path), {}))
    first = table.get(key)
    if first is None:
        return None
    successor, seen = first.successor, {key}
    while successor is not None and model_key(successor) in table:
        if model_key(successor) in seen:
            successor = None
            break
        seen.add(model_key(successor))
        successor = table[model_key(successor)].successor
    return Replaced(first.name, successor, first.roles, first.at)


def _reset_replacements() -> None:
    """清掉換下來的紀錄與上一份設定（測試 setUp 用）。"""
    with _REPLACED_LOCK:
        _LAST_CONFIG.clear()
        _REPLACED.clear()


def load_llm_runtime_config(path: str | Path = LLM_RUNTIME_CONFIG_PATH) -> LLMRuntimeConfig:
    """讀取 LLM 執行時設定（哪個後端、哪個模型、embedding 模型）。

    走 `utils.hot_files` 的機制：檔案修改時間沒變就回上次解析的結果，改檔即生效；改壞了沿用上次的好內容（hot_files
    會記錯誤）。十幾個地方每次用到都呼叫這裡，所以不能每次都重讀重驗。缺檔、或從來沒有成功讀過一次（例如一開始就是壞的）
    就拋錯：這些設定沒有合理的預設值。回傳的物件是共用的，呼叫端不要改它。

    內容換了而且解析成功時跟上一份比，記下換下來的模型（`replaced_model`）：一個行程裡誰讀這個檔都經過這裡，主控台、
    群主手改、另外的腳本改的都比得到。
    """
    from utils.hot_files import read_parsed

    runtime_config = read_parsed(path, parse=lambda raw: _note_replacements(path, _parse_llm_runtime_config(raw)),
                                 label="LLM runtime config")
    if runtime_config is None:
        raise RuntimeError(f"無法載入 LLM runtime config: {path}")   # 缺檔，或從沒成功讀過一次
    return runtime_config
