"""Claude 的用量帳與額度：每次呼叫 Claude 記一列、照實際跑的模型計價；送出前先預扣，每人、乾爹池、夜間三個上限都在這裡查。

架構定位：服務層（`services`）。依賴 `sys_settings.llm_settings`（價格、上限）、`sys_settings.time_settings`、
  `utils.runtime_file`（結算日）、`utils.pg_store`（帳的連線、建表、例外；表在分區 `cloud_llm`）；不 import discord，也不 import anthropic：Claude 客戶端把回應的用量整理成 `UsagePart`
  交進來。上層：叫 Claude 的地方（乾爹串、/askai 高階、轉送給 Hermes 的端點）、乾爹面板與主控台（讀已用多少）。

介面：
- `UsagePart`：一段用量（模型、各種 token、網搜次數）。官方換手（Claude 擋下、改由另一顆接手）時一次呼叫有好幾段。
- `part_from_usage(model, usage)`：API 回應裡的 `usage`（dict）→ `UsagePart`：快取寫入有分 5 分鐘、1 小時就照分的，
  沒分就全算 5 分鐘；網搜次數讀 `server_tool_use.web_search_requests`。轉送端點與 Claude 客戶端共用。
- `parts_from_usage(model, usage)`：同上，但官方換手時照 `usage.iterations` 每一段實際跑的模型拆開（`message`、
  `fallback_message`；其他種類的不算），網搜次數算在最後一段；沒有 `iterations` 就是一段。
- `cost_usd(parts, prices)`：照每段實際跑的模型計價；價目表沒有那顆模型丟 `UnknownModelPrice`。
- `estimate_usd(model, prices, input_tokens=, max_tokens=)`：送出前預扣的估計：輸入全部照沒有快取算，輸出照上限算。
- `Charge(workspace, feature, user_id=, ref=)`：這筆算誰的。`workspace` 是 `SPONSOR`（乾爹）或 `NIGHTLY`（夜間）。
- `billing_period(now, billing_day)`：這一期的起點（結算日 00:00，本機時區）與下一期的起點。
- `ClaudeLedger`：
  - `reserve(charge, estimate)` → `Reservation`：預扣；哪個上限不夠就丟 `QuotaExceeded`（哪一個、上限、已用多少）。
  - `settle(reservation, parts)` → `Settled`：照實際用量結算；回這筆花了多少、這次新跨過的提醒門檻（每期每個對象只回一次）。
  - `release(reservation)`：沒送出去（送出前就失敗）撤銷預扣。
  - `spent(workspace, user_id=)`：本期已用多少（含還沒結算的預扣）；`period()`：本期起訖。
  - `web_searches_today()`：今天（本機時區）Claude 網搜用了幾次（網搜備援還沒結算的每筆先算一次）；重啟後補回每天的計數用。
  - `summary(top=)` → `Summary`：本期起訖、兩個工作區已用、各功能花費、花最多的幾位乾爹、今天的網搜次數（主控台）。
  - `usage_by_refs(refs, *, workspace=SPONSOR)` → `RefUsage`：那個工作區裡這幾個 `ref`（乾爹串的 id、Hermes 的工作編號）
    各花了多少美元與 token（不分期）；`spent_by_refs(refs)`：乾爹工作區的美元那一欄（過往對話列每串花費、研究結算用）。
  - `last_used`：最近一次結算或總覽算到的各對象（`pool`、`nightly`、`user:<id>`）→（已用, 上限），狀態面板不必查資料庫。
  - `areserve`、`asettle`、`arelease`、`aspent`、`aweb_searches_today`、`asummary`、`aspent_by_refs`、`ausage_by_refs`：同上，丟到這裡自己的單一執行緒跑。
    `asettle` 另外把乾爹池、夜間新跨過的門檻通知群主（狀態面板「Claude 預算」那一項）；個人的門檻交回呼叫端轉告那位乾爹。
- `personal_notices(notices, user_id)`、`notice_line(notice)`：挑出某位乾爹自己的門檻、給他看的一句話。
- `get_ledger()`：bot 共用的那一本帳。
- `billing_day()`／`set_billing_day(day)`：結算日（1～31）讀寫。
- `LedgerError`：帳寫不進去、讀不出來（`UnknownModelPrice` 也是一種）。

規則：
- 先預扣再送：一個請求花多少要結束才知道，好幾串同時進行時會一起超過上限。預扣與檢查在同一個交易裡、拿同一個工作區的
  advisory lock，兩個請求不會同時看到「還夠」。上限照「已用＋還沒結算的預扣＋這次的估計」比。
- 結算照實際跑的模型（`UsagePart.model`），不照請求指定的那顆：官方換手後價格不同。
- 帳寫不進去（預扣或結算）丟 `LedgerError`，呼叫端不送或停用 Claude、通知群主：花了錢沒記到，額度就不準。
- 群主也是乾爹：記在自己名下、計入總池、上限一樣。
- 一期從結算日 00:00（本機時區）起算。結算日在 `settings/runtime/claude_billing.json` 的 `billing_day`（主控台設），
  沒設或寫錯當成每月 1 號；那個月沒有那一天（31 號遇到小月）就用那個月的最後一天。
- 表在第一次用到時才建（每個行程一次）；只新增與更新，不刪。乾爹的 Discord id 在表裡存整數，程式這邊（`Charge.user_id`）是字串。之後加欄位要另寫 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`。
- 資料庫的工作丟到這裡自己的單一執行緒：預設的執行緒池只有幾條，被向量查詢、載入模型佔著時，預扣會排在後面。

例外與決策：
- 預扣的列在結算前就算進已用：bot 在送出後、結算前被重啟，那筆照估計留著（錢可能已經花了），寧可少用一點。
- 不存對話內容：只記誰、哪個功能、哪一串或哪件工作、模型、token、美元。
- 每次網搜 0.01 美元（官方每千次 10 美元），算進那一筆。
"""
from __future__ import annotations

import asyncio
import calendar
import functools
import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable, Iterable, Mapping, Optional, TypeVar

from sys_settings.llm_settings import (
    LLM_RUNTIME_CONFIG_PATH,
    ClaudeModelPrice,
    ClaudeSettings,
    load_llm_runtime_config,
)
from sys_settings.paths import runtime_path
from sys_settings.pgvector_settings import CLOUD_LLM, qualified
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts, runtime_file
from utils.pg_store import PgStore, db_errors

T = TypeVar("T")

#: 工作區：乾爹專屬功能、夜間工作（各對應 Anthropic 後台的一個工作區與一把金鑰）
SPONSOR = "sponsor"
NIGHTLY = "nightly"
#: 每次網搜的價格（官方每千次 10 美元）
WEB_SEARCH_USD = 0.01
#: 結算日（主控台設）：{"billing_day": 1～31}
BILLING_PATH = runtime_path("claude_billing.json")

_USAGE = qualified(CLOUD_LLM, "claude_usage")
_NOTICES = qualified(CLOUD_LLM, "claude_quota_notices")
#: 同一個工作區的預扣排隊用的 advisory lock 鍵（不帶分區：表搬家也不變）
_LOCK_KEY = "claude_usage:{workspace}"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {_USAGE} (
  id                    BIGSERIAL PRIMARY KEY,
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
  workspace             TEXT NOT NULL,
  feature               TEXT NOT NULL,
  user_id               BIGINT,
  ref                   TEXT,
  status                TEXT NOT NULL,
  model                 TEXT NOT NULL DEFAULT '',
  input_tokens          INTEGER NOT NULL DEFAULT 0,
  cache_read_tokens     INTEGER NOT NULL DEFAULT 0,
  cache_write_5m_tokens INTEGER NOT NULL DEFAULT 0,
  cache_write_1h_tokens INTEGER NOT NULL DEFAULT 0,
  output_tokens         INTEGER NOT NULL DEFAULT 0,
  web_searches          INTEGER NOT NULL DEFAULT 0,
  estimate_usd          NUMERIC(12, 6) NOT NULL DEFAULT 0,
  cost_usd              NUMERIC(12, 6) NOT NULL,
  parts                 JSONB NOT NULL DEFAULT '[]'::jsonb,
  settled_at            TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS claude_usage_workspace_time_idx ON {_USAGE} (workspace, created_at);
CREATE INDEX IF NOT EXISTS claude_usage_user_time_idx ON {_USAGE} (user_id, created_at) WHERE user_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS {_NOTICES} (
  period_start DATE NOT NULL,
  scope        TEXT NOT NULL,
  level        NUMERIC(4, 2) NOT NULL,
  noticed_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  PRIMARY KEY (period_start, scope, level)
);
"""

#: 狀態：預扣（還沒結算，照估計算進已用）、結算（照實際）、撤銷（沒送出，不算）
RESERVED, SETTLED, RELEASED = "reserved", "settled", "released"

_SQL_LOCK = "SELECT pg_advisory_xact_lock(hashtext(%s))"
_SQL_SUM = (f"SELECT COALESCE(SUM(cost_usd), 0) FROM {_USAGE}"
            f" WHERE workspace = %s AND status <> '{RELEASED}' AND created_at >= %s AND created_at < %s")
_SQL_SUM_USER = _SQL_SUM + " AND user_id = %s"
_SQL_RESERVE = (f"INSERT INTO {_USAGE} (workspace, feature, user_id, ref, status, estimate_usd, cost_usd)"
                f" VALUES (%s, %s, %s, %s, '{RESERVED}', %s, %s) RETURNING id")
_SQL_SETTLE = (f"UPDATE {_USAGE} SET status = '{SETTLED}', model = %s, input_tokens = %s, cache_read_tokens = %s,"
               " cache_write_5m_tokens = %s, cache_write_1h_tokens = %s, output_tokens = %s, web_searches = %s,"
               f" cost_usd = %s, parts = %s::jsonb, settled_at = now() WHERE id = %s AND status = '{RESERVED}' RETURNING id")
_SQL_RELEASE = (f"UPDATE {_USAGE} SET status = '{RELEASED}', cost_usd = 0, settled_at = now()"
                f" WHERE id = %s AND status = '{RESERVED}' RETURNING id")
_SQL_NOTICE = (f"INSERT INTO {_NOTICES} (period_start, scope, level) VALUES (%s, %s, %s)"
               " ON CONFLICT DO NOTHING RETURNING level")
#: 今天的 Claude 網搜次數：結算過的照實際；網搜備援還在預扣中（送出了、還沒結算）的每筆先算一次，同時打進來的幾個
#: 請求才不會都讀到同一個數字、一起超過每天的上限
_SQL_WEB_TODAY = (f"SELECT COALESCE(SUM(CASE WHEN status = '{SETTLED}' THEN web_searches"
                  f" WHEN status = '{RESERVED}' AND feature = 'web_fallback' THEN 1 ELSE 0 END), 0)"
                  f" FROM {_USAGE} WHERE created_at >= %s")
_SQL_BY_FEATURE = (f"SELECT workspace, feature, COALESCE(SUM(cost_usd), 0) FROM {_USAGE}"
                   f" WHERE status <> '{RELEASED}' AND created_at >= %s AND created_at < %s"
                   " GROUP BY workspace, feature ORDER BY 3 DESC")
#: 這幾個 ref 各花了多少與 token：輸入含讀快取與寫快取（讀快取另列，看有沒有吃到快取）；預扣中的照估計算進美元
_SQL_BY_REFS = (f"SELECT ref, COALESCE(SUM(cost_usd), 0),"
                " COALESCE(SUM(input_tokens + cache_read_tokens + cache_write_5m_tokens + cache_write_1h_tokens), 0),"
                f" COALESCE(SUM(cache_read_tokens), 0), COALESCE(SUM(output_tokens), 0) FROM {_USAGE}"
                f" WHERE workspace = %s AND status <> '{RELEASED}' AND ref = ANY(%s) GROUP BY ref")
_SQL_TOP_USERS = (f"SELECT user_id, SUM(cost_usd) FROM {_USAGE}"
                  f" WHERE workspace = '{SPONSOR}' AND user_id IS NOT NULL AND status <> '{RELEASED}'"
                  " AND created_at >= %s AND created_at < %s GROUP BY user_id ORDER BY 2 DESC LIMIT %s")

#: 帳的資料庫工作都在這條執行緒上跑（見規則）
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="claude-ledger")


@dataclass(frozen=True)
class RefUsage:
    """一個 ref（乾爹串、一件 Hermes 工作）花了多少：美元（預扣中的照估計）、輸入 token（含讀快取與寫快取）、其中讀快取的、
    輸出 token。"""

    usd: float
    input_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0


class LedgerError(RuntimeError):
    """帳寫不進去、讀不出來：連不上資料庫、SQL 出錯、要結算的那筆預扣不在了、價目表沒有那顆模型。"""


class UnknownModelPrice(LedgerError):
    """價目表（llm_runtime_config.json 的 claude.models）沒有這顆模型，算不出花了多少。"""


class QuotaExceeded(Exception):
    """這次的估計加上已用會超過某個上限：`scope` 是 `user`（個人）、`pool`（乾爹池）或 `nightly`（夜間）。"""

    def __init__(self, scope: str, limit: float, used: float, estimate: float) -> None:
        super().__init__(f"{scope} 的上限 {limit:.2f} 美元不夠：已用 {used:.4f}、這次估計 {estimate:.4f}")
        self.scope, self.limit, self.used, self.estimate = scope, limit, used, estimate

    @property
    def remaining(self) -> float:
        return max(0.0, self.limit - self.used)


@dataclass(frozen=True)
class UsagePart:
    """一段用量：哪顆模型跑的、各種 token、網搜幾次。快取寫入分 5 分鐘與 1 小時兩種價格。"""

    model: str
    input_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_5m_tokens: int = 0
    cache_write_1h_tokens: int = 0
    output_tokens: int = 0
    web_searches: int = 0


@dataclass(frozen=True)
class Charge:
    """這筆算誰的：工作區、功能（`sponsor_chat`、`askai_premium`、`research`、`nightly`、`web_fallback`…）、
    乾爹的 Discord id（夜間工作沒有）、哪一串或哪件工作。"""

    workspace: str
    feature: str
    user_id: Optional[str] = None
    ref: Optional[str] = None

    def __post_init__(self) -> None:
        if self.workspace not in (SPONSOR, NIGHTLY):
            raise ValueError(f"不認得的工作區 {self.workspace!r}")
        if self.user_id not in (None, "") and not str(self.user_id).isdigit():
            raise ValueError(f"乾爹的 Discord id 要是數字：{self.user_id!r}")


def _db_user(user_id: Optional[str]) -> Optional[int]:
    return int(user_id) if user_id not in (None, "") else None


@dataclass(frozen=True)
class Reservation:
    id: int
    charge: Charge
    estimate_usd: float
    period_start: datetime
    period_end: datetime


@dataclass(frozen=True)
class Notice:
    """新跨過的提醒門檻：哪個對象（`user:<id>`、`pool`、`nightly`）、幾成、已用多少、上限多少。"""

    scope: str
    ratio: float
    used: float
    limit: float


@dataclass(frozen=True)
class Settled:
    cost_usd: float
    notices: list[Notice] = field(default_factory=list)


@dataclass(frozen=True)
class Summary:
    """本期的總覽（含還沒結算的預扣）：各工作區已用、各功能（工作區, 功能, 美元，多的在前）、花最多的乾爹（id, 美元）。"""

    period_start: datetime
    period_end: datetime
    workspace_usd: dict[str, float]
    by_feature: list[tuple[str, str, float]]
    top_users: list[tuple[str, float]]
    web_searches_today: int


def part_from_usage(model: str, usage: Mapping[str, Any]) -> UsagePart:
    """API 回應的 `usage` → 一段用量。缺的欄位當 0（串流中斷時只拿得到一部分）。"""
    def count(value: Any) -> int:
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), Mapping) else {}
    if "ephemeral_5m_input_tokens" in split or "ephemeral_1h_input_tokens" in split:
        write_5m, write_1h = count(split.get("ephemeral_5m_input_tokens")), count(split.get("ephemeral_1h_input_tokens"))
    else:
        write_5m, write_1h = count(usage.get("cache_creation_input_tokens")), 0
    server = usage.get("server_tool_use") if isinstance(usage.get("server_tool_use"), Mapping) else {}
    return UsagePart(model=model, input_tokens=count(usage.get("input_tokens")),
                     cache_read_tokens=count(usage.get("cache_read_input_tokens")),
                     cache_write_5m_tokens=write_5m, cache_write_1h_tokens=write_1h,
                     output_tokens=count(usage.get("output_tokens")), web_searches=count(server.get("web_search_requests")))


#: `usage.iterations` 裡算錢的那幾種：模型本身那一段、官方換手後接手的那一段
_PRICED_ITERATIONS = ("message", "fallback_message")


def parts_from_usage(model: str, usage: Mapping[str, Any]) -> list[UsagePart]:
    """一次呼叫的用量 → 每段實際跑的模型各一段（官方換手時不只一段）。"""
    iterations = usage.get("iterations")
    entries = [entry for entry in iterations if isinstance(entry, Mapping) and entry.get("type") in _PRICED_ITERATIONS] \
        if isinstance(iterations, list) else []
    if not entries:
        return [part_from_usage(model, usage)]
    parts = [part_from_usage(str(entry.get("model") or model), entry) for entry in entries]
    searches = part_from_usage(model, usage).web_searches
    if searches:
        last = parts[-1]
        parts[-1] = UsagePart(last.model, last.input_tokens, last.cache_read_tokens, last.cache_write_5m_tokens,
                              last.cache_write_1h_tokens, last.output_tokens, searches)
    return parts


def cost_usd(parts: Iterable[UsagePart], prices: Mapping[str, ClaudeModelPrice]) -> float:
    """照每段實際跑的模型計價（美元，取到小數第 6 位）。"""
    total = 0.0
    for part in parts:
        price = prices.get(part.model)
        if price is None:
            raise UnknownModelPrice(f"價目表沒有 {part.model}")
        total += (part.input_tokens * price.input + part.cache_read_tokens * price.cache_read
                  + part.cache_write_5m_tokens * price.cache_write_5m + part.cache_write_1h_tokens * price.cache_write_1h
                  + part.output_tokens * price.output) / 1_000_000 + part.web_searches * WEB_SEARCH_USD
    return round(total, 6)


def estimate_usd(model: str, prices: Mapping[str, ClaudeModelPrice], *, input_tokens: int, max_tokens: int) -> float:
    """送出前預扣的估計：輸入全部照沒有快取的價格算、輸出照上限算（只會估多，不會估少）。"""
    price = prices.get(model)
    if price is None:
        raise UnknownModelPrice(f"價目表沒有 {model}")
    return round((input_tokens * price.input + max_tokens * price.output) / 1_000_000, 6)


def billing_period(now: datetime, billing_day: int) -> tuple[datetime, datetime]:
    """`now` 所在那一期的起點與下一期的起點（都是結算日 00:00，跟 `now` 同一個時區）。"""
    def start_of(year: int, month: int) -> datetime:
        return datetime(year, month, min(billing_day, calendar.monthrange(year, month)[1]), tzinfo=now.tzinfo)

    def shift(year: int, month: int, by: int) -> tuple[int, int]:
        index = year * 12 + (month - 1) + by
        return index // 12, index % 12 + 1

    start = start_of(now.year, now.month)
    if now < start:
        start = start_of(*shift(now.year, now.month, -1))
    return start, start_of(*shift(start.year, start.month, 1))


#: 資料庫套件的例外換成 `LedgerError`（原本的留在 `__cause__`）
_db_errors = db_errors(LedgerError)


def billing_day() -> int:
    """結算日（每月幾號）；沒設或寫錯當成 1 號。"""
    day = runtime_file.load(BILLING_PATH).get("billing_day")
    return day if isinstance(day, int) and 1 <= day <= 31 else 1


def set_billing_day(day: int) -> None:
    """設結算日（1～31，對齊訂閱附送額度的帳單日）；超出範圍丟 ValueError。"""
    if not isinstance(day, int) or isinstance(day, bool) or not 1 <= day <= 31:
        raise ValueError("結算日要是 1 到 31")
    runtime_file.update(BILLING_PATH, billing_day=day)


def _real_prices() -> Mapping[str, ClaudeModelPrice]:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models


class ClaudeLedger(PgStore):
    DDL = _DDL
    SCHEMA = CLOUD_LLM

    def __init__(self, *, db: Any = None, settings: Optional[ClaudeSettings] = None,
                 prices: Optional[Callable[[], Mapping[str, ClaudeModelPrice]]] = None,
                 now: Optional[Callable[[], datetime]] = None) -> None:
        #: db：有 `pgvector_cursor(commit=)` 的物件（`LLMServiceSettings`）；測試換成假的
        super().__init__(db)
        self.settings = settings or ClaudeSettings()
        self._prices = prices or _real_prices
        self._now = now or (lambda: datetime.now(APP_TZ))
        self.last_used: dict[str, tuple[float, float]] = {}

    def period(self) -> tuple[datetime, datetime]:
        return billing_period(self._now(), billing_day())

    def _limits(self, charge: Charge) -> list[tuple[str, float, Optional[str]]]:
        """這筆要查的上限：（對象, 上限, 查哪個人；None＝整個工作區）。"""
        if charge.workspace == NIGHTLY:
            return [("nightly", self.settings.nightly_usd, None)]
        limits = [("pool", self.settings.sponsor_pool_usd, None)]
        if charge.user_id:
            limits.insert(0, (f"user:{charge.user_id}", self.settings.sponsor_person_usd, charge.user_id))
        return limits

    @staticmethod
    def _sum(cur, workspace: str, start: datetime, end: datetime, user_id: Optional[str]) -> float:
        if user_id is None:
            cur.execute(_SQL_SUM, (workspace, start, end))
        else:
            cur.execute(_SQL_SUM_USER, (workspace, start, end, _db_user(user_id)))
        return float(cur.fetchone()[0])

    @_db_errors
    def reserve(self, charge: Charge, estimate: float) -> Reservation:
        self._ensure_tables()
        start, end = self.period()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_LOCK, (_LOCK_KEY.format(workspace=charge.workspace),))
            for scope, limit, user_id in self._limits(charge):
                used = self._sum(cur, charge.workspace, start, end, user_id)
                if used + estimate > limit:
                    raise QuotaExceeded(scope.split(":", 1)[0], limit, used, estimate)
            cur.execute(_SQL_RESERVE, (charge.workspace, charge.feature, _db_user(charge.user_id), charge.ref, estimate,
                                       estimate))
            row_id = cur.fetchone()[0]
        return Reservation(id=int(row_id), charge=charge, estimate_usd=estimate, period_start=start, period_end=end)

    @_db_errors
    def settle(self, reservation: Reservation, parts: list[UsagePart]) -> Settled:
        if not parts:
            raise LedgerError("結算沒有用量")
        cost = cost_usd(parts, self._prices())
        totals = {name: sum(getattr(part, name) for part in parts)
                  for name in ("input_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
                               "output_tokens", "web_searches")}
        charge = reservation.charge
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_LOCK, (_LOCK_KEY.format(workspace=charge.workspace),))
            cur.execute(_SQL_SETTLE, (parts[-1].model, totals["input_tokens"], totals["cache_read_tokens"],
                                      totals["cache_write_5m_tokens"], totals["cache_write_1h_tokens"],
                                      totals["output_tokens"], totals["web_searches"], cost,
                                      json.dumps([asdict(part) for part in parts]), reservation.id))
            if cur.fetchone() is None:
                raise LedgerError(f"第 {reservation.id} 筆預扣不在了或已經結算")
            notices = []
            for scope, limit, user_id in self._limits(charge):
                used = self._sum(cur, charge.workspace, reservation.period_start, reservation.period_end, user_id)
                self.last_used[scope] = (used, limit)
                for ratio in self.settings.notice_ratios:
                    if used < ratio * limit:
                        continue
                    cur.execute(_SQL_NOTICE, (reservation.period_start.date(), scope, ratio))
                    if cur.fetchone() is not None:
                        notices.append(Notice(scope=scope, ratio=ratio, used=used, limit=limit))
        return Settled(cost_usd=cost, notices=notices)

    @_db_errors
    def release(self, reservation: Reservation) -> None:
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_RELEASE, (reservation.id,))

    @_db_errors
    def spent(self, workspace: str, user_id: Optional[str] = None) -> float:
        self._ensure_tables()
        start, end = self.period()
        with self._cursor() as cur:
            return self._sum(cur, workspace, start, end, user_id)

    @_db_errors
    def web_searches_today(self) -> int:
        self._ensure_tables()
        midnight = self._now().replace(hour=0, minute=0, second=0, microsecond=0)
        with self._cursor() as cur:
            cur.execute(_SQL_WEB_TODAY, (midnight,))
            return int(cur.fetchone()[0])

    @_db_errors
    def summary(self, top: int = 5) -> Summary:
        self._ensure_tables()
        start, end = self.period()
        midnight = self._now().replace(hour=0, minute=0, second=0, microsecond=0)
        with self._cursor() as cur:
            cur.execute(_SQL_BY_FEATURE, (start, end))
            by_feature = [(str(ws), str(feature), float(usd)) for ws, feature, usd in cur.fetchall()]
            cur.execute(_SQL_TOP_USERS, (start, end, top))
            top_users = [(str(uid), float(usd)) for uid, usd in cur.fetchall()]
            cur.execute(_SQL_WEB_TODAY, (midnight,))
            searches = int(cur.fetchone()[0])
        totals = {SPONSOR: 0.0, NIGHTLY: 0.0}
        for workspace, _feature, usd in by_feature:
            totals[workspace] = totals.get(workspace, 0.0) + usd
        self.last_used["pool"] = (totals[SPONSOR], self.settings.sponsor_pool_usd)
        self.last_used["nightly"] = (totals[NIGHTLY], self.settings.nightly_usd)
        return Summary(period_start=start, period_end=end, workspace_usd=totals, by_feature=by_feature,
                       top_users=top_users, web_searches_today=searches)

    @_db_errors
    def usage_by_refs(self, refs: Iterable[str], *, workspace: str = SPONSOR) -> dict[str, RefUsage]:
        if workspace not in (SPONSOR, NIGHTLY):
            raise ValueError(f"不認得的工作區：{workspace}")
        refs = [str(ref) for ref in refs]
        if not refs:
            return {}
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_BY_REFS, (workspace, refs))
            return {str(ref): RefUsage(usd=float(usd), input_tokens=int(tokens_in), cache_read_tokens=int(cached),
                                       output_tokens=int(tokens_out))
                    for ref, usd, tokens_in, cached, tokens_out in cur.fetchall()}

    def spent_by_refs(self, refs: Iterable[str]) -> dict[str, float]:
        return {ref: usage.usd for ref, usage in self.usage_by_refs(refs).items()}

    async def _run(self, fn: Callable[..., T], *args: Any) -> T:
        return await asyncio.get_running_loop().run_in_executor(_EXECUTOR, functools.partial(fn, *args))

    async def areserve(self, charge: Charge, estimate: float) -> Reservation:
        return await self._run(self.reserve, charge, estimate)

    async def asettle(self, reservation: Reservation, parts: list[UsagePart]) -> Settled:
        settled = await self._run(self.settle, reservation, parts)
        _alert_owner(settled.notices)
        return settled

    async def arelease(self, reservation: Reservation) -> None:
        await self._run(self.release, reservation)

    async def aspent_by_refs(self, refs: Iterable[str]) -> dict[str, float]:
        return await self._run(self.spent_by_refs, list(refs))

    async def ausage_by_refs(self, refs: Iterable[str], *, workspace: str = SPONSOR) -> dict[str, RefUsage]:
        return await self._run(functools.partial(self.usage_by_refs, workspace=workspace), list(refs))

    async def aspent(self, workspace: str, user_id: Optional[str] = None) -> float:
        return await self._run(self.spent, workspace, user_id)

    async def aweb_searches_today(self) -> int:
        return await self._run(self.web_searches_today)

    async def asummary(self, top: int = 5) -> Summary:
        return await self._run(self.summary, top)


_shared: Optional[ClaudeLedger] = None


_SCOPE_LABELS = {"pool": "乾爹總池", "nightly": "夜間工作區"}


def _alert_owner(notices: Iterable[Notice]) -> None:
    """乾爹池、夜間的門檻通知群主（每期每個門檻只會進來一次）：8 成是提醒、用完是警報。個人的不在這裡發。"""
    for notice in notices:
        label = _SCOPE_LABELS.get(notice.scope)
        if label is None:
            continue
        state = "用完了" if notice.ratio >= 1.0 else f"用到 {notice.ratio:.0%}"
        owner_alerts.emit("claude_budget", notice.scope, f"Claude {label}這期{state}（${notice.used:.2f}／${notice.limit:g}）",
                          severity="error" if notice.ratio >= 1.0 else "warning")


def personal_notices(notices: Iterable[Notice], user_id: Any) -> list[Notice]:
    """這位乾爹自己的門檻（`user:<id>`）。"""
    return [notice for notice in notices if notice.scope == f"user:{user_id}"]


def notice_line(notice: Notice) -> str:
    """給乾爹看的一句：個人額度用到幾成、用完了要等到什麼時候。"""
    if notice.ratio >= 1.0:
        return f"你這期的乾爹額度用完了（${notice.used:.2f}／${notice.limit:g}），下次結算日之後才能再用高階模型。"
    return f"你這期的乾爹額度已用到 {notice.ratio:.0%}（${notice.used:.2f}／${notice.limit:g}）。"


def get_ledger() -> ClaudeLedger:
    """bot 共用的那一本帳（第一次用到才建）。"""
    global _shared
    if _shared is None:
        _shared = ClaudeLedger()
    return _shared

