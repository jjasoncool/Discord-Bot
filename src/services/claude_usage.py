"""Claude 的用量帳與額度：每次呼叫 Claude 記一列、照實際跑的模型計價；送出前先預扣，這期總額、每位乾爹的上限、
今天夜間工作能花多少都在這裡算、在這裡查。

架構定位：服務層（`services`）。依賴 `sys_settings.llm_settings`（價格、額度分配 `claude.budget`，每次用到都重讀）、
  `sys_settings.time_settings`、`utils.runtime_file`（結算日）、`utils.pg_store`（帳的連線、建表、例外；表在分區
  `cloud_llm`）、`utils.owner_alerts`；不 import discord，也不 import anthropic：Claude 客戶端把回應的用量整理成
  `UsagePart` 交進來。上層：叫 Claude 的地方（乾爹串、/askai 高階、轉送給 Hermes 的端點、網搜備援的轉送、做檔）、乾爹面板、
  交辦研究與主控台（讀已用多少、還能花多少）、夜間工作（`budget_today`：今天能花多少）。

介面：
- `UsagePart`：一段用量（模型、各種 token、網搜次數）。官方換手（Claude 擋下、改由另一顆接手）時一次呼叫有好幾段。
- `part_from_usage(model, usage)`：API 回應裡的 `usage`（dict）→ `UsagePart`：快取寫入有分 5 分鐘、1 小時就照分的，
  細項加起來比總數 `cache_creation_input_tokens` 少時差額補進去（只有 1 小時有數字補 1 小時，其他補 5 分鐘），
  沒分就全算 5 分鐘；網搜次數讀 `server_tool_use.web_search_requests`。轉送端點與 Claude 客戶端共用。
- `parts_from_usage(model, usage)`：同上，但官方換手時照 `usage.iterations` 每一段實際跑的模型拆開（`message`、
  `fallback_message`；其他種類的不算），網搜次數算在最後一段；沒有 `iterations` 就是一段。
- `cost_usd(parts, prices)`：照每段實際跑的模型計價；價目表沒有那顆模型丟 `UnknownModelPrice`。
- `estimate_usd(model, prices, input_tokens=, max_tokens=)`：送出前預扣的估計：輸入全部照沒有快取算，輸出照上限算。
- `Charge(workspace, feature, user_id=, ref=)`：這筆算誰的。`workspace` 是 `SPONSOR`（乾爹）或 `NIGHTLY`（夜間）。
- `NIGHTLY_JOB_FEATURES`（`FEATURE_EVENING`、`FEATURE_MORNING`）：夜間工作（晚上、早上兩輪）記帳用的功能代號；`is_nightly_job(charge)`：這筆算不算夜間工作
  （那兩種功能，或夜間工作區裡 ref 是 Hermes 工作編號的，例如夜間工作叫的網搜備援）。
- `billing_period(now, billing_day)`：這一期的起點（結算日 00:00，本機時區）與下一期的起點。
- `BudgetToday`：今天的額度：這期總額與已用、還能用幾天、替乾爹留的錢、夜間工作今天還能花多少、每位乾爹的上限、
  網搜備援白天與夜間今天各幾次、是不是放寬中、是不是這期最後一天。
- `relaxed_next(last_day, base_usd)`：放寬期間給乾爹看的「之後怎樣」那半句（明天照這期剩下的錢重算；這期最後一天是
  明天開始新的一期、上限回到原本的）：提醒、開串、額度、交辦研究都用這一句；`RELAXED_RULE`：放寬的上限怎麼算那半句。
- `WebSearches(day, night)`：今天的 Claude 網搜次數，白天（夜間工作以外全部）與夜間工作分開數。
- `ClaudeLedger`：
  - `reserve(charge, estimate)` → `Reservation`：預扣；哪個上限不夠就丟 `QuotaExceeded`（哪一個、上限、已用多少）。
  - `reserve_up_to(charge, wanted, minimum, keep=)` → `Reservation`：預扣 `wanted`，但不超過這筆查的幾個上限還剩的、再
    扣掉 `keep`（做檔照格式的上限合計預扣，乾爹剩得不多時照剩的做；`keep` 留給同一輪接著要送的請求）；扣掉 `keep` 後
    剩不到 `minimum` 丟 `QuotaExceeded`（最緊的那個範圍，`estimate` 是 `minimum + keep`）。
  - `settle(reservation, parts)` → `Settled`：照實際用量結算；回這筆花了多少、這次新跨過的提醒門檻（每期每個對象只回一次）。
  - `release(reservation)`：沒送出去（送出前就失敗）撤銷預扣。
  - `settle_reserved(reservation_id)` → （`Settled`, 這次結的）或 None：bot 重啟後收做到一半的單：那一筆還是預扣中就照
    預扣額結算（回 True 與新跨過的門檻）；已經結算過回那筆的花費與 False；找不到或已撤銷回 None。
  - `spent(workspace, user_id=)`：本期那個工作區（或那位乾爹）已用多少（含還沒結算的預扣）；`period()`：本期起訖。
  - `budget_today(now=None)` → `BudgetToday`：照帳算今天的額度（規則見下）；`budget_config()`：照的是哪一份額度分配
    （設定檔現在的值）。
  - `web_searches_today()` → `WebSearches`：今天（本機時區）Claude 網搜白天與夜間工作各用了幾次（網搜備援還沒結算的
    每筆先算一次）。
  - `summary(top=)` → `Summary`：本期起訖、兩個工作區已用、各功能花費、花最多的幾位乾爹、今天的網搜次數、今天的額度（主控台）。
  - `usage_by_refs(refs, *, workspace=SPONSOR)` → `RefUsage`：那個工作區裡這幾個 `ref`（乾爹串的 id、Hermes 的工作編號）
    各花了多少美元與 token（不分期）；`spent_by_refs(refs)`：乾爹工作區的美元那一欄（過往對話列每串花費、研究結算用）。
  - `last_used`：最近一次結算或總覽算到的各對象（`pool`＝這期總額、`user:<id>`）→（已用, 上限）；`last_budget`：最近一次
    算到的 `BudgetToday`。狀態面板讀這兩個，不必查資料庫。
  - `areserve`、`areserve_up_to`、`asettle`、`asettle_reserved`、`arelease`、`aspent`、`abudget_today`、
    `aweb_searches_today`、`asummary`、`aspent_by_refs`、`ausage_by_refs`：同上，丟到這裡自己的單一執行緒跑。`asettle`、
    `asettle_reserved` 另外把這期總額新跨過的門檻通知群主（狀態面板「Claude 預算」那一項）；個人的門檻交回呼叫端轉告那位乾爹。
- `QuotaExceeded.describe()`：哪個額度不夠、還剩多少的一句話（轉告 Hermes、寫 log 用）。
- `personal_notices(notices, user_id)`、`notice_line(notice)`：挑出某位乾爹自己的門檻、給他看的一句話；
  `notice_lines(notices, user_id)`：兩步接起來，他自己的門檻各一句（轉告本人的地方都用它）。
- `get_ledger()`：bot 共用的那一本帳。
- `billing_day()`／`set_billing_day(day)`：結算日（1～31）讀寫；`billing_day_set()`：群主設過沒有（狀態面板沒設就標黃）。
- `ClaudeLedger.anote_credit_out()`：Anthropic 回「額度不足」時叫：帳上這期還沒用到總額就通知群主。
- `LedgerError`：帳寫不進去、讀不出來（`UnknownModelPrice` 也是一種）。

規則：
- 一期的總額（`claude.budget.total_usd`）是乾爹與夜間共用的一個池；設定檔裡兩邊的份額只是起點，每天照帳重算：
  - 還能用幾天＝到這期結束還有幾天（含今天）減一、至少 1：附送額度到期的時刻官方沒寫，最後一天當成不能用。
  - 替乾爹留的錢＝最近 `reserve_window_days` 天（到今天 00:00 為止）乾爹每天平均花的 × 還能用幾天 × `reserve_factor`，
    最少 `reserve_floor_usd`（還能用的只剩今天時不套：留著只會跟著額度一起過期），最多「乾爹那份 − 這期到今天 00:00
    乾爹已用」（不會小於 0）。
  - 夜間工作今天能花＝（總額 − 這期到今天 00:00 的全部已用 − 替乾爹留的錢）÷ 還能用幾天，再扣掉夜間工作今天已經花的。
    昨天沒花完的錢留在「總額 − 已用」裡，今天重算時自動分到後面幾天。照今天 00:00 那一刻的帳算，一整天都一樣（夜間
    工作一晚分好幾批，中途不會因為白天有人用了就變）；白天乾爹用多了靠「這期總額」那條擋。`BudgetToday.nightly_usd`
    另外不超過這期還沒用的（含預扣）：夜間照它排工作，報得比剩下的多就會做到一半被總額擋下。
  - 每位乾爹的上限是 `person_usd`；這期最後 `relax_last_days` 天（到這期結束還有幾天，含今天）放寬成
    max(`person_usd`, 乾爹這期能用的 ÷ 這期用過的乾爹人數（至少 1）)，乾爹這期能用的＝總額 − 乾爹以外到今天 00:00
    已用的 − 替夜間留的後面幾天（`nightly_share_usd` 平分到這期每一天 × 還能用幾天）。上限比的是這位乾爹這期全部已用，所以分的是連乾爹已用在內的全部、不是剩下的錢：剩下的錢會隨每一筆變少，
    上限就跟著縮。照今天 00:00 的帳算，一整天不變（只有當天新來的乾爹會讓人數變多）；乾爹一起用到這期總額為止。
- 預扣時查（兩個工作區共用一把 advisory lock，乾爹與夜間同時預扣也不會兩邊都看到「還夠」）：乾爹（有給人）先查個人
  上限（`user`）；每一筆都查這期已用（含還沒結算的預扣）加這次的估計不超過總額（`pool`）；夜間工作（`is_nightly_job`）
  再查今天夜間工作已花的加這次不超過今天能花的（`nightly`）。夜間工作區的其他請求（插話、本地 /askai 的網搜備援、
  認不出是哪件的 Hermes 呼叫）只查總額。
- 提醒門檻（`notice_ratios`）看這期總額與每位乾爹的上限；夜間今天能花多少每天都變，不提醒。每期每個門檻一次；放寬的
  那幾天每人的上限每天重算，個人的門檻改成每天各一次、用完講「今天的」（預扣擋下時範圍是 `user_today`），放寬前就用到
  原本上限的人：這一筆讓他這期到達或超過原本的上限、而現在的上限比原本高時，多一則 `raised`（這期一次；放寬前就被
  擋下的人，放寬後再用時也會收到）。每天記的鍵在範圍後面加 `_DAILY_SUFFIX`，跟每期一次的
  鍵分開：改了結算日、或放寬的天數不比一期短時，「那天」可能正好是某一期的起點，同一欄的鍵會撞掉那一期的門檻。
  這期結束後才結算的那一筆（上一期最後一天預扣、過了 00:00 才結算）不發個人的提醒（放寬與否都一樣）：那一期已經結束；
  這期總額給群主的通知照舊。給乾爹看的提醒只給本人：/askai 高階的回答是公開的，
  呼叫端要另外用只有本人看得到的訊息送。
- 網搜備援每天的次數：白天與夜間工作各一份，基本次數 `web_day_limit`、`web_night_limit`；今天這份錢（這期還沒用的扣掉
  替乾爹留的、平分到還能用的天數）夠付幾輪「基本次數 × 一次大約的花費」就放寬幾倍，最多三倍、不會比基本次數少。
- 先預扣再送：一個請求花多少要結束才知道，好幾串同時進行時會一起超過上限。預扣與檢查在同一個交易裡。
- 結算照實際跑的模型（`UsagePart.model`），不照請求指定的那顆：官方換手後價格不同。
- 帳寫不進去（預扣或結算）丟 `LedgerError`，呼叫端不送或停用 Claude、通知群主：花了錢沒記到，額度就不準。
- 群主也是乾爹：記在自己名下、計入總額、上限一樣。
- 一期從結算日 00:00（本機時區）起算。結算日在 `settings/runtime/claude_billing.json` 的 `billing_day`（主控台設），
  沒設或寫錯當成每月 1 號；那個月沒有那一天（31 號遇到小月）就用那個月的最後一天。沒設時這個行程第一次預扣就私訊
  群主一次（設了就解除）：期間算錯，每天能花多少、哪天重置都跟著錯。
- 兩個自我檢查都只通知、不擋：結算日沒設；Anthropic 說額度不足（`anote_credit_out`）但帳上這期還沒用到總額的 97%（別處也在用
  這份額度，或結算日設錯、帳的期間跟附送額度對不上）。
- 表在第一次用到時才建（每個行程一次）；只新增與更新，不刪。乾爹的 Discord id 在表裡存整數，程式這邊（`Charge.user_id`）是字串。之後加欄位要另寫 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`。
- 資料庫的工作丟到這裡自己的單一執行緒：預設的執行緒池只有幾條，被向量查詢、載入模型佔著時，預扣會排在後面。

例外與決策：
- 預扣的列在結算前就算進已用：bot 在送出後、結算前被重啟，那筆照估計留著（錢可能已經花了），寧可少用一點。
- 不存對話內容：只記誰、哪個功能、哪一串或哪件工作、模型、token、美元。
- 每次網搜 0.01 美元（官方每千次 10 美元），算進那一筆。
- 額度照這本帳分，不查 Anthropic：官方沒有查得到附送額度餘額與到期日的 API，查真實花費要 Admin 金鑰（能封存工作區、
  永久停掉金鑰，沒有唯讀版）。後台兩個工作區的月上限照日曆月重置、跟結算日對不齊，只當防失控。
"""
from __future__ import annotations

import asyncio
import calendar
import functools
import json
import logging
import math
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Iterable, Mapping, Optional, TypeVar

from sys_settings.llm_settings import (
    LLM_RUNTIME_CONFIG_PATH,
    ClaudeBudget,
    ClaudeModelPrice,
    load_llm_runtime_config,
)
from sys_settings.paths import runtime_path
from sys_settings.pgvector_settings import CLOUD_LLM, qualified
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts, runtime_file
from utils.pg_store import PgStore, db_errors

T = TypeVar("T")

logger = logging.getLogger(__name__)

#: 工作區：乾爹專屬功能、夜間工作（各對應 Anthropic 後台的一個工作區與一把金鑰）
SPONSOR = "sponsor"
NIGHTLY = "nightly"
#: 每次網搜的價格（官方每千次 10 美元）
WEB_SEARCH_USD = 0.01
#: 結算日（主控台設）：{"billing_day": 1～31}
BILLING_PATH = runtime_path("claude_billing.json")
#: 狀態面板「Claude 預算」那一項（門檻、結算日沒設、額度提早用完都發在這裡）
ALERT_KIND = "claude_budget"
BILLING_DAY_ALERT = "billing_day"
CREDIT_ALERT = "credit_early"
#: Anthropic 說額度不足時，帳上用到總額的這麼多成以上就當成正常用完（帳跟 Anthropic 本來就差一點：四捨五入、快取的計價、
#: 入帳的時間差），不私訊「提早用完」；期末用完由這期總額 100% 那則門檻通知
_CREDIT_MATCH_RATIO = 0.97
#: 夜間工作（夜間資料庫的晚上、早上兩輪）記帳用的功能代號：這兩種另外照「今天夜間能花多少」擋。夜間資料庫交工作時
#: 用的就是這兩個常數，兩邊不各寫一份字串：寫歪了夜間的花費會被當成白天的、不受今天的額度擋
FEATURE_EVENING = "knowledge_evening"
FEATURE_MORNING = "knowledge_morning"
NIGHTLY_JOB_FEATURES = (FEATURE_EVENING, FEATURE_MORNING)
#: Hermes 工作編號的開頭：夜間工作區裡 ref 是工作編號的那幾筆是夜間工作叫的（例如它的 Claude 網搜備援，功能是 web_fallback）
_JOB_REF_PREFIX = "job-"
#: 網搜備援的次數跟著錢放寬：一次大約花多少美元（一般情況實算約 0.056）、最多放寬到基本次數的幾倍
_WEB_SEARCH_TYPICAL_USD = 0.06
_WEB_MAX_FACTOR = 3

_USAGE = qualified(CLOUD_LLM, "claude_usage")
_NOTICES = qualified(CLOUD_LLM, "claude_quota_notices")
#: 提醒表裡「放寬後說過一次現在的上限」記的層級（門檻是 0～1 之間的幾成，0 不會撞到）
_RAISED_LEVEL = 0.0
#: 放寬的最後幾天上限怎麼算，給乾爹看的那半句（額度、用完的原因都用它）
RELAXED_RULE = "這期最後幾天上限每天重算"
#: 放寬期間每天各記一次的提醒，範圍加這個後綴（`user:<id>@day`）：跟每期一次的鍵（期初那天＋範圍）分開
_DAILY_SUFFIX = "@day"
#: 預扣與結算排隊用的 advisory lock 鍵（不帶分區：表搬家也不變）。兩個工作區共用一把：總額是同一個池，各拿各的鎖時
#: 乾爹與夜間同時預扣會兩邊都看到「還夠」
_LOCK_KEY = "claude_usage"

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

#: 這一列是不是夜間工作的（同 `is_nightly_job`）；ref 是 NULL 時先換成空字串，整個條件才不會是 NULL（NOT 起來也一樣）
_NIGHTLY_JOB_SQL = ("(feature IN (" + ", ".join(f"'{feature}'" for feature in NIGHTLY_JOB_FEATURES) + ")"
                    f" OR (workspace = '{NIGHTLY}' AND left(COALESCE(ref, ''), {len(_JOB_REF_PREFIX)})"
                    f" = '{_JOB_REF_PREFIX}'))")

_SQL_LOCK = "SELECT pg_advisory_xact_lock(hashtext(%s))"
_SQL_SUM = (f"SELECT COALESCE(SUM(cost_usd), 0) FROM {_USAGE}"
            f" WHERE workspace = %s AND status <> '{RELEASED}' AND created_at >= %s AND created_at < %s")
_SQL_SUM_USER = _SQL_SUM + " AND user_id = %s"
#: 算今天的額度要的幾個數（含還沒結算的預扣）：這期全部已用、這期到今天 00:00 的已用、其中乾爹的、最近幾天
#: （到今天 00:00）乾爹花的、夜間工作今天花的、這期用過的乾爹人數
_SQL_BOOKS = (
    "SELECT COALESCE(SUM(cost_usd) FILTER (WHERE created_at >= %(start)s), 0),"
    " COALESCE(SUM(cost_usd) FILTER (WHERE created_at >= %(start)s AND created_at < %(midnight)s), 0),"
    f" COALESCE(SUM(cost_usd) FILTER (WHERE workspace = '{SPONSOR}' AND created_at >= %(start)s"
    " AND created_at < %(midnight)s), 0),"
    f" COALESCE(SUM(cost_usd) FILTER (WHERE workspace = '{SPONSOR}' AND created_at >= %(window)s"
    " AND created_at < %(midnight)s), 0),"
    f" COALESCE(SUM(cost_usd) FILTER (WHERE {_NIGHTLY_JOB_SQL} AND created_at >= %(midnight)s), 0),"
    f" COUNT(DISTINCT user_id) FILTER (WHERE workspace = '{SPONSOR}' AND created_at >= %(start)s)"
    f" FROM {_USAGE} WHERE status <> '{RELEASED}' AND created_at >= LEAST(%(start)s, %(window)s)"
    " AND created_at < %(end)s")
_SQL_RESERVE = (f"INSERT INTO {_USAGE} (workspace, feature, user_id, ref, status, estimate_usd, cost_usd)"
                f" VALUES (%s, %s, %s, %s, '{RESERVED}', %s, %s) RETURNING id")
_SQL_SETTLE = (f"UPDATE {_USAGE} SET status = '{SETTLED}', model = %s, input_tokens = %s, cache_read_tokens = %s,"
               " cache_write_5m_tokens = %s, cache_write_1h_tokens = %s, output_tokens = %s, web_searches = %s,"
               f" cost_usd = %s, parts = %s::jsonb, settled_at = now() WHERE id = %s AND status = '{RESERVED}' RETURNING id")
_SQL_RELEASE = (f"UPDATE {_USAGE} SET status = '{RELEASED}', cost_usd = 0, settled_at = now()"
                f" WHERE id = %s AND status = '{RESERVED}' RETURNING id")
#: 重啟後照預扣額結算要的那一列（鎖住：同時有兩個行程收同一張單時只有一個結得到）
_SQL_ROW_FOR_UPDATE = (f"SELECT status, cost_usd, created_at, workspace, feature, user_id, ref FROM {_USAGE}"
                       " WHERE id = %s FOR UPDATE")
#: 照預扣額結算：花費維持預扣時的數字，用量寫成「中斷」（沒有實際的 token 數）
_SQL_SETTLE_RESERVED = (f"UPDATE {_USAGE} SET status = '{SETTLED}', parts = %s::jsonb, settled_at = now()"
                        f" WHERE id = %s AND status = '{RESERVED}' RETURNING cost_usd")
_SQL_NOTICE = (f"INSERT INTO {_NOTICES} (period_start, scope, level) VALUES (%s, %s, %s)"
               " ON CONFLICT DO NOTHING RETURNING level")
#: 今天的 Claude 網搜次數，白天（夜間工作以外）與夜間工作分開：結算過的照實際；網搜備援還在預扣中（送出了、還沒
#: 結算）的每筆先算一次，同時打進來的幾個請求才不會都讀到同一個數字、一起超過每天的上限
_WEB_COUNT = (f"CASE WHEN status = '{SETTLED}' THEN web_searches"
              f" WHEN status = '{RESERVED}' AND feature = 'web_fallback' THEN 1 ELSE 0 END")
_SQL_WEB_TODAY = (f"SELECT COALESCE(SUM({_WEB_COUNT}) FILTER (WHERE NOT {_NIGHTLY_JOB_SQL}), 0),"
                  f" COALESCE(SUM({_WEB_COUNT}) FILTER (WHERE {_NIGHTLY_JOB_SQL}), 0)"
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


#: `QuotaExceeded.scope` → 哪個額度（轉告 Hermes、寫 log 的話；給乾爹看的話在乾爹功能那邊）
_SCOPE_WORDS = {"user": "這位乾爹這期的額度", "user_today": "這位乾爹今天的額度", "pool": "這期的 Claude 總額度",
                "nightly": "今天夜間工作的額度"}


class QuotaExceeded(Exception):
    """這次的估計加上已用會超過某個上限：`scope` 是 `user`（那位乾爹這期的上限）、`pool`（這期總額，乾爹與夜間共用）
    或 `nightly`（夜間工作今天能花的）。"""

    def __init__(self, scope: str, limit: float, used: float, estimate: float) -> None:
        super().__init__(f"{_SCOPE_WORDS.get(scope, scope)}不夠：上限 {limit:.2f} 美元、已用 {used:.4f}、這次估計 {estimate:.4f}")
        self.scope, self.limit, self.used, self.estimate = scope, limit, used, estimate

    @property
    def remaining(self) -> float:
        return max(0.0, self.limit - self.used)

    def describe(self) -> str:
        """哪個額度不夠、還剩多少的一句話。"""
        return f"{_SCOPE_WORDS.get(self.scope, self.scope)}不夠（剩 {self.remaining:.2f} 美元）"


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
    """這筆算誰的：工作區、功能（`sponsor_chat`、`askai_premium`、`research`、`knowledge_evening`、`web_fallback`…）、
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


def is_nightly_job(charge: Charge) -> bool:
    """這筆算不算夜間工作：夜間工作的功能代號，或夜間工作區裡 ref 是 Hermes 工作編號的（夜間工作叫的網搜備援）。"""
    return charge.feature in NIGHTLY_JOB_FEATURES or (
        charge.workspace == NIGHTLY and (charge.ref or "").startswith(_JOB_REF_PREFIX))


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
    """新跨過的提醒門檻：哪個對象（`user:<id>`、`pool`＝這期總額）、幾成、已用多少、上限多少。`relaxed`：這期最後幾天
    放寬後的每人上限（每天重算，門檻每天各算一次）；`last_day`：這期最後一天（明天開始新的一期，上限回到 `base_usd`）。`kind`：`level`＝跨過門檻；`raised`＝這一筆讓他這期到達或超過原本的上限、
    而現在的上限已經放寬（告訴他現在的上限，`ratio` 是 0；這期一次；同一筆已經送了放寬的門檻提醒時不另送）。"""

    scope: str
    ratio: float
    used: float
    limit: float
    relaxed: bool = False
    kind: str = "level"
    last_day: bool = False
    base_usd: float = 0.0


@dataclass(frozen=True)
class Settled:
    cost_usd: float
    notices: list[Notice] = field(default_factory=list)


@dataclass(frozen=True)
class WebSearches:
    """今天（本機時區 00:00 起）的 Claude 網搜次數：白天（夜間工作以外全部）、夜間工作。"""

    day: int = 0
    night: int = 0


@dataclass(frozen=True)
class BudgetToday:
    """今天的額度（美元；已用都含還沒結算的預扣）。

    `total_usd`：這期總額；`spent_usd`：這期到現在全部已用；`days_left`：這期還能用幾天（含今天，最後一天不算）；
    `sponsor_reserve_usd`：替乾爹留的錢；`nightly_usd`：夜間工作今天還能花多少（已經扣掉今天花的，也不超過這期還沒用的）；
    `person_usd`：每位乾爹這期的上限（最後幾天放寬後的）；`web_day_limit`、`web_night_limit`：今天 Claude 網搜備援
    白天、夜間工作各最多幾次；`relaxed`：每人上限放寬中（在最後幾天、而且算出來比原本的多）；`last_day`：這期最後一天；
    `base_person_usd`：設定的每人上限（放寬前、下一期回到的那個數）。"""

    total_usd: float
    spent_usd: float
    days_left: int
    sponsor_reserve_usd: float
    nightly_usd: float
    person_usd: float
    web_day_limit: int
    web_night_limit: int
    #: 這期最後幾天、每人上限真的放寬了（上限每天照帳重算；算出來不比原本的多時不算）
    relaxed: bool = False
    #: 今天是這期最後一天：放寬中的上限用完時，明天是新的一期、上限回到 `base_person_usd`，不是照這期剩下的錢重算
    last_day: bool = False
    base_person_usd: float = 0.0


@dataclass(frozen=True)
class _Books:
    """算今天的額度要的帳（美元，含還沒結算的預扣）：這期起訖、這期全部已用、這期到今天 00:00 的已用與其中乾爹的、
    最近幾天（到今天 00:00）乾爹花的、夜間工作今天花的、這期用過的乾爹人數。"""

    period_start: datetime
    period_end: datetime
    total: float
    before_today: float
    sponsor_before_today: float
    sponsor_window: float
    nightly_jobs_today: float
    sponsors: int


@dataclass(frozen=True)
class Summary:
    """本期的總覽（含還沒結算的預扣）：各工作區已用、各功能（工作區, 功能, 美元，多的在前）、花最多的乾爹（id, 美元）、
    今天的網搜次數、今天的額度。"""

    period_start: datetime
    period_end: datetime
    workspace_usd: dict[str, float]
    by_feature: list[tuple[str, str, float]]
    top_users: list[tuple[str, float]]
    web_searches_today: WebSearches
    budget: BudgetToday


def part_from_usage(model: str, usage: Mapping[str, Any]) -> UsagePart:
    """API 回應的 `usage` → 一段用量。缺的欄位當 0（串流中斷時只拿得到一部分）。"""
    def count(value: Any) -> int:
        return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0

    split = usage.get("cache_creation") if isinstance(usage.get("cache_creation"), Mapping) else {}
    total_write = count(usage.get("cache_creation_input_tokens"))
    if "ephemeral_5m_input_tokens" in split or "ephemeral_1h_input_tokens" in split:
        write_5m, write_1h = count(split.get("ephemeral_5m_input_tokens")), count(split.get("ephemeral_1h_input_tokens"))
        # Claude 在 Anthropic 那邊連跑好幾步（伺服器端工具）時，細項只算到第一步、總數才是全部：
        # 差額照總數補上帳才跟帳單一致；只有 1 小時那格有數字時補進 1 小時，其他補進 5 分鐘
        shortfall = total_write - write_5m - write_1h
        if shortfall > 0:
            if write_1h and not write_5m:
                write_1h += shortfall
            else:
                write_5m += shortfall
    else:
        write_5m, write_1h = total_write, 0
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


def _stored_billing_day() -> Optional[int]:
    """設定檔裡的結算日；沒設或寫錯回 None。"""
    day = runtime_file.load(BILLING_PATH).get("billing_day")
    return day if isinstance(day, int) and not isinstance(day, bool) and 1 <= day <= 31 else None


def billing_day() -> int:
    """結算日（每月幾號）；沒設或寫錯當成 1 號。"""
    return _stored_billing_day() or 1


def billing_day_set() -> bool:
    """群主設過結算日沒有（沒設時帳照每月 1 號算，期間多半跟附送額度對不上）。"""
    return _stored_billing_day() is not None


def set_billing_day(day: int) -> None:
    """設結算日（1～31，對齊訂閱附送額度的帳單日）；超出範圍丟 ValueError。設好就解除「結算日沒設」的通知。"""
    if not isinstance(day, int) or isinstance(day, bool) or not 1 <= day <= 31:
        raise ValueError("結算日要是 1 到 31")
    runtime_file.update(BILLING_PATH, billing_day=day)
    owner_alerts.resolve(ALERT_KIND, BILLING_DAY_ALERT)


#: 這個行程提醒過結算日沒設了沒（一個行程只私訊一次）
_billing_day_warned = False


def _warn_if_billing_day_unset() -> None:
    global _billing_day_warned
    if _billing_day_warned or billing_day_set():
        return
    _billing_day_warned = True
    owner_alerts.emit(ALERT_KIND, BILLING_DAY_ALERT,
                      "Claude 的結算日還沒設，帳先照每月 1 號算：這期起訖、每天能花多少、乾爹的重置日都會不準。"
                      "到主控台「Claude 用量」按「設定結算日」，設成附送額度的帳單日（claude.ai 的 Billing 頁看得到）。",
                      severity="warning")


def _real_prices() -> Mapping[str, ClaudeModelPrice]:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.models


def _real_budget() -> ClaudeBudget:
    return load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH).claude.budget


def _web_limit(base: int, daily_usd: float) -> int:
    """錢多時放寬每天的網搜次數：今天這份錢夠付幾輪「基本次數 × 一次大約的花費」就放寬幾倍，最多 `_WEB_MAX_FACTOR` 倍、
    不會比基本次數少。"""
    if base <= 0:
        return 0
    rounds = int(daily_usd // (base * _WEB_SEARCH_TYPICAL_USD))
    return base * min(_WEB_MAX_FACTOR, max(1, rounds))


def _plan(books: _Books, budget: ClaudeBudget, now: datetime) -> tuple[BudgetToday, float]:
    """照帳算今天的額度（規則見模組說明）：回（今天的額度, 夜間工作今天整天能花的，還沒扣掉今天已花的）。"""
    to_end = (books.period_end.date() - now.date()).days
    days_left = max(1, to_end - 1)
    period_days = max(1, (books.period_end.date() - books.period_start.date()).days)
    room = max(0.0, budget.sponsor_share_usd - books.sponsor_before_today)
    demand = books.sponsor_window / budget.reserve_window_days * days_left * budget.reserve_factor
    # 保底是怕乾爹一陣子沒用時夜間先把錢花光；還能用的只剩今天時再留著，只會跟著額度一起過期
    floor = 0.0 if days_left == 1 else budget.reserve_floor_usd
    reserve = min(room, max(floor, demand))
    daily = max(0.0, budget.total_usd - books.before_today - reserve) / days_left
    person = budget.person_usd
    if to_end <= budget.relax_last_days:
        # 拿剩下的錢分，乾爹每花一筆上限就跟著縮，錢還剩一半就擋人；前幾天放寬時多用的人隔天也會整個被擋
        others_before = books.before_today - books.sponsor_before_today
        # 先替夜間留後面幾天的基本份（夜間那份平分到這期每一天 × 還能用幾天）：乾爹放寬的第一天就用光的話，夜間後面幾天就停了
        nightly_hold = budget.nightly_share_usd / period_days * days_left
        person = max(person, max(0.0, budget.total_usd - others_before - nightly_hold) / max(1, books.sponsors))
    # 上限真的變大了才算放寬：算出來不比原本的多時，擋下要講「這期的」，明天也還是用不了
    relaxed = person > budget.person_usd
    # 白天乾爹用得比替他留的多時，剩下的錢會比今天整天能花的少；預扣那條不必跟著改，這期總額已經擋著
    nightly_left = min(daily - books.nightly_jobs_today, budget.total_usd - books.total)
    today = BudgetToday(total_usd=budget.total_usd, spent_usd=round(books.total, 6), days_left=days_left,
                        sponsor_reserve_usd=round(reserve, 6),
                        nightly_usd=round(max(0.0, nightly_left), 6), person_usd=round(person, 6),
                        web_day_limit=_web_limit(budget.web_day_limit, daily),
                        web_night_limit=_web_limit(budget.web_night_limit, daily), relaxed=relaxed,
                        last_day=to_end <= 1, base_person_usd=budget.person_usd)
    return today, daily


class ClaudeLedger(PgStore):
    DDL = _DDL
    SCHEMA = CLOUD_LLM

    def __init__(self, *, db: Any = None, budget: Optional[Callable[[], ClaudeBudget]] = None,
                 prices: Optional[Callable[[], Mapping[str, ClaudeModelPrice]]] = None,
                 now: Optional[Callable[[], datetime]] = None) -> None:
        #: db：有 `pgvector_cursor(commit=)` 的物件（`LLMServiceSettings`）；測試換成假的。budget、prices 每次用到都叫
        #: 一次（設定檔熱讀），測試換成固定的
        super().__init__(db)
        self._budget = budget or _real_budget
        self._prices = prices or _real_prices
        self._now = now or (lambda: datetime.now(APP_TZ))
        self.last_used: dict[str, tuple[float, float]] = {}
        self.last_budget: Optional[BudgetToday] = None

    def period(self) -> tuple[datetime, datetime]:
        return billing_period(self._now(), billing_day())

    def budget_config(self) -> ClaudeBudget:
        """這本帳照的額度分配（設定檔現在的值）：主控台顯示起點與基本次數用。"""
        return self._budget()

    def _local(self, now: Optional[datetime]) -> datetime:
        if now is None:
            return self._now()
        return now.astimezone(APP_TZ) if now.tzinfo is not None else now.replace(tzinfo=APP_TZ)

    @staticmethod
    def _sum(cur, workspace: str, start: datetime, end: datetime, user_id: Optional[str]) -> float:
        if user_id is None:
            cur.execute(_SQL_SUM, (workspace, start, end))
        else:
            cur.execute(_SQL_SUM_USER, (workspace, start, end, _db_user(user_id)))
        return float(cur.fetchone()[0])

    @staticmethod
    def _books(cur, now: datetime, start: datetime, end: datetime, window_days: int) -> _Books:
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        cur.execute(_SQL_BOOKS, {"start": start, "end": end, "midnight": midnight,
                                 "window": midnight - timedelta(days=window_days)})
        total, before, sponsor_before, sponsor_window, nightly_today, sponsors = cur.fetchone()
        return _Books(period_start=start, period_end=end, total=float(total), before_today=float(before),
                      sponsor_before_today=float(sponsor_before), sponsor_window=float(sponsor_window),
                      nightly_jobs_today=float(nightly_today), sponsors=int(sponsors))

    @staticmethod
    def _web_today(cur, now: datetime) -> WebSearches:
        cur.execute(_SQL_WEB_TODAY, (now.replace(hour=0, minute=0, second=0, microsecond=0),))
        day, night = cur.fetchone()
        return WebSearches(day=int(day), night=int(night))

    def _remember(self, books: _Books, budget: ClaudeBudget, now: datetime) -> tuple[BudgetToday, float]:
        today, nightly_allowance = _plan(books, budget, now)
        self.last_budget = today
        self.last_used["pool"] = (books.total, budget.total_usd)
        return today, nightly_allowance

    def _room(self, cur, charge: Charge, now: datetime, start: datetime, end: datetime,
              budget: ClaudeBudget) -> list[tuple[str, float, float]]:
        """這筆預扣要查的上限，照查的順序：（範圍, 上限, 已用）。乾爹（有給人）先查個人的；每一筆都查這期總額；
        夜間工作再查今天夜間能花的。"""
        books = self._books(cur, now, start, end, budget.reserve_window_days)
        today, nightly_allowance = _plan(books, budget, now)
        limits = []
        if charge.workspace == SPONSOR and charge.user_id:
            used = self._sum(cur, SPONSOR, start, end, charge.user_id)
            # 放寬期間的上限每天重算：跟乾爹說的是「今天的」用完了、明天再試，不是等下次結算日
            limits.append(("user_today" if today.relaxed else "user", today.person_usd, used))
        limits.append(("pool", budget.total_usd, books.total))
        if is_nightly_job(charge):
            limits.append(("nightly", nightly_allowance, books.nightly_jobs_today))
        return limits

    def _insert_reservation(self, cur, charge: Charge, amount: float, start: datetime, end: datetime) -> Reservation:
        cur.execute(_SQL_RESERVE, (charge.workspace, charge.feature, _db_user(charge.user_id), charge.ref, amount, amount))
        row_id = cur.fetchone()[0]
        return Reservation(id=int(row_id), charge=charge, estimate_usd=amount, period_start=start, period_end=end)

    @_db_errors
    def reserve(self, charge: Charge, estimate: float) -> Reservation:
        self._ensure_tables()
        now = self._now()
        start, end = billing_period(now, billing_day())
        budget = self._budget()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_LOCK, (_LOCK_KEY,))
            for scope, limit, used in self._room(cur, charge, now, start, end, budget):
                if used + estimate > limit:
                    raise QuotaExceeded(scope, limit, used, estimate)
            return self._insert_reservation(cur, charge, estimate, start, end)

    @_db_errors
    def reserve_up_to(self, charge: Charge, wanted: float, minimum: float, keep: float = 0.0) -> Reservation:
        self._ensure_tables()
        now = self._now()
        start, end = billing_period(now, billing_day())
        budget = self._budget()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_LOCK, (_LOCK_KEY,))
            limits = self._room(cur, charge, now, start, end, budget)
            scope, limit, used = min(limits, key=lambda item: item[1] - item[2])
            # 同一輪還有請求要送（開單那一輪的回答）：整筆拿光的話，那則會被同一個上限擋下
            room = limit - used - keep
            if room < minimum:
                raise QuotaExceeded(scope, limit, used, minimum + keep)
            # 往下取到小數第 6 位：四捨五入會比剩的多一點點，下一筆就以為還有
            amount = math.floor(min(wanted, room) * 1_000_000) / 1_000_000
            return self._insert_reservation(cur, charge, amount, start, end)

    def _new_notices(self, cur, charge: Charge, start: datetime, end: datetime, now: datetime,
                     budget: ClaudeBudget) -> list[Notice]:
        """剛結算的這筆（期間 `start`～`end`）新跨過的提醒門檻；同時記下各對象的已用（`last_used`、`last_budget`）。"""
        books = self._books(cur, now, start, end, budget.reserve_window_days)
        today, _ = self._remember(books, budget, now)
        scopes = [("pool", books.total, budget.total_usd)]
        if charge.workspace == SPONSOR and charge.user_id:
            used = self._sum(cur, SPONSOR, start, end, charge.user_id)
            scopes.insert(0, (f"user:{charge.user_id}", used, today.person_usd))
        notices = []
        for scope, used, limit in scopes:
            self.last_used[scope] = (used, limit)
            relaxed = today.relaxed and scope != "pool"
            if scope != "pool" and now >= end:
                # 上一期最後一天預扣、過了 00:00 才結算：那一期已經結束，個人的提醒（放寬與否）都不發；這期總額照舊通知群主
                continue
            # 放寬期間每人的上限每天重算：門檻每天各算一次（鍵是今天、範圍加後綴），不然放寬前發過的那次會把之後的都擋掉；
            # 後綴讓它跟每期一次的鍵分開，結算日怎麼改都不會撞
            key = (now.date(), scope + _DAILY_SUFFIX) if relaxed else (start.date(), scope)
            words = dict(relaxed=relaxed, last_day=today.last_day, base_usd=budget.person_usd) if relaxed else {}
            for ratio in budget.notice_ratios:
                if used < ratio * limit:
                    continue
                cur.execute(_SQL_NOTICE, (*key, ratio))
                if cur.fetchone() is not None:
                    notices.append(Notice(scope=scope, ratio=ratio, used=used, limit=limit, **words))
            if relaxed and used >= budget.person_usd and limit > budget.person_usd:
                # 到了原本的上限、但上限已經放寬：說一次現在的上限（這期一次）。放寬前就用到或被擋下的人收過「這期的」，
                # 放寬後再用時才知道還能用
                cur.execute(_SQL_NOTICE, (start.date(), scope, _RAISED_LEVEL))
                # 同一筆已經送了放寬的門檻提醒（裡面就有現在的上限）：記下這期說過了，不另送一則
                if cur.fetchone() is not None and not any(n.scope == scope for n in notices):
                    notices.append(Notice(scope=scope, ratio=_RAISED_LEVEL, used=used, limit=limit, kind="raised",
                                          **words))
        return notices

    @_db_errors
    def settle(self, reservation: Reservation, parts: list[UsagePart]) -> Settled:
        if not parts:
            raise LedgerError("結算沒有用量")
        cost = cost_usd(parts, self._prices())
        totals = {name: sum(getattr(part, name) for part in parts)
                  for name in ("input_tokens", "cache_read_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
                               "output_tokens", "web_searches")}
        budget = self._budget()
        now = self._now()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_LOCK, (_LOCK_KEY,))
            cur.execute(_SQL_SETTLE, (parts[-1].model, totals["input_tokens"], totals["cache_read_tokens"],
                                      totals["cache_write_5m_tokens"], totals["cache_write_1h_tokens"],
                                      totals["output_tokens"], totals["web_searches"], cost,
                                      json.dumps([asdict(part) for part in parts]), reservation.id))
            if cur.fetchone() is None:
                raise LedgerError(f"第 {reservation.id} 筆預扣不在了或已經結算")
            notices = self._new_notices(cur, reservation.charge, reservation.period_start, reservation.period_end,
                                        now, budget)
        return Settled(cost_usd=cost, notices=notices)

    @_db_errors
    def settle_reserved(self, reservation_id: int) -> Optional[tuple[Settled, bool]]:
        self._ensure_tables()
        budget = self._budget()
        now = self._now()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_LOCK, (_LOCK_KEY,))
            cur.execute(_SQL_ROW_FOR_UPDATE, (reservation_id,))
            row = cur.fetchone()
            if row is None or row[0] == RELEASED:
                return None
            status, cost, created_at, workspace, feature, user_id, ref = row
            if status == SETTLED:
                return Settled(cost_usd=float(cost)), False
            cur.execute(_SQL_SETTLE_RESERVED, (json.dumps([{"interrupted": True}]), reservation_id))
            if cur.fetchone() is None:
                raise LedgerError(f"第 {reservation_id} 筆預扣結算不了")
            charge = Charge(str(workspace), str(feature), user_id=str(user_id) if user_id is not None else None,
                            ref=ref)
            # 期間照預扣那一刻算：跨過結算日才收的單算在它開單的那一期
            start, end = billing_period(created_at.astimezone(APP_TZ), billing_day())
            notices = self._new_notices(cur, charge, start, end, now, budget)
        return Settled(cost_usd=float(cost), notices=notices), True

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
    def budget_today(self, now: Optional[datetime] = None) -> BudgetToday:
        """照帳算今天的額度；`now` 給要指定時刻的呼叫端（沒帶時區當成本機時區）。"""
        self._ensure_tables()
        now = self._local(now)
        start, end = billing_period(now, billing_day())
        budget = self._budget()
        with self._cursor() as cur:
            books = self._books(cur, now, start, end, budget.reserve_window_days)
        return self._remember(books, budget, now)[0]

    @_db_errors
    def web_searches_today(self) -> WebSearches:
        self._ensure_tables()
        with self._cursor() as cur:
            return self._web_today(cur, self._now())

    @_db_errors
    def summary(self, top: int = 5) -> Summary:
        self._ensure_tables()
        now = self._now()
        start, end = billing_period(now, billing_day())
        budget = self._budget()
        with self._cursor() as cur:
            cur.execute(_SQL_BY_FEATURE, (start, end))
            by_feature = [(str(ws), str(feature), float(usd)) for ws, feature, usd in cur.fetchall()]
            cur.execute(_SQL_TOP_USERS, (start, end, top))
            top_users = [(str(uid), float(usd)) for uid, usd in cur.fetchall()]
            searches = self._web_today(cur, now)
            books = self._books(cur, now, start, end, budget.reserve_window_days)
        totals = {SPONSOR: 0.0, NIGHTLY: 0.0}
        for workspace, _feature, usd in by_feature:
            totals[workspace] = totals.get(workspace, 0.0) + usd
        today, _ = self._remember(books, budget, now)
        return Summary(period_start=start, period_end=end, workspace_usd=totals, by_feature=by_feature,
                       top_users=top_users, web_searches_today=searches, budget=today)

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
        reservation = await self._run(self.reserve, charge, estimate)
        _warn_if_billing_day_unset()
        return reservation

    async def anote_credit_out(self) -> None:
        """Anthropic 回「額度不足」：帳上這期還沒用到總額的 97%（`_CREDIT_MATCH_RATIO`）就通知群主（別處也在用這份額度，或
        結算日設錯）；用到 97% 以上當成正常用完，差的那一點是帳本來就有的誤差。帳讀不到只記一行，不影響呼叫端原本的錯誤處理。"""
        try:
            today = await self._run(self.budget_today)
        except LedgerError as exc:
            logger.warning("Anthropic 說額度不足，但讀不到帳、沒辦法核對：%s", exc)
            return
        if today.spent_usd >= today.total_usd * _CREDIT_MATCH_RATIO:
            return
        owner_alerts.emit(ALERT_KIND, CREDIT_ALERT,
                          f"Anthropic 說 API 額度不足，但帳上這期才用了 ${today.spent_usd:.2f}（總額 ${today.total_usd:g}）："
                          f"可能有別的地方在用這份額度，或結算日設錯了（現在是每月 {billing_day()} 號）。",
                          severity="warning")

    async def areserve_up_to(self, charge: Charge, wanted: float, minimum: float, keep: float = 0.0) -> Reservation:
        reservation = await self._run(self.reserve_up_to, charge, wanted, minimum, keep)
        _warn_if_billing_day_unset()
        return reservation

    async def asettle(self, reservation: Reservation, parts: list[UsagePart]) -> Settled:
        settled = await self._run(self.settle, reservation, parts)
        _alert_owner(settled.notices)
        return settled

    async def asettle_reserved(self, reservation_id: int) -> Optional[tuple[Settled, bool]]:
        result = await self._run(self.settle_reserved, reservation_id)
        if result is not None:
            _alert_owner(result[0].notices)
        return result

    async def arelease(self, reservation: Reservation) -> None:
        await self._run(self.release, reservation)

    async def aspent_by_refs(self, refs: Iterable[str]) -> dict[str, float]:
        return await self._run(self.spent_by_refs, list(refs))

    async def ausage_by_refs(self, refs: Iterable[str], *, workspace: str = SPONSOR) -> dict[str, RefUsage]:
        return await self._run(functools.partial(self.usage_by_refs, workspace=workspace), list(refs))

    async def aspent(self, workspace: str, user_id: Optional[str] = None) -> float:
        return await self._run(self.spent, workspace, user_id)

    async def abudget_today(self, now: Optional[datetime] = None) -> BudgetToday:
        return await self._run(self.budget_today, now)

    async def aweb_searches_today(self) -> WebSearches:
        return await self._run(self.web_searches_today)

    async def asummary(self, top: int = 5) -> Summary:
        return await self._run(self.summary, top)


_shared: Optional[ClaudeLedger] = None


def _alert_owner(notices: Iterable[Notice]) -> None:
    """這期總額的門檻通知群主（每期每個門檻只會進來一次）：還沒用完是提醒、用完是警報。個人的不在這裡發。"""
    for notice in notices:
        if notice.scope != "pool":
            continue
        state = "用完了" if notice.ratio >= 1.0 else f"用到 {notice.ratio:.0%}"
        owner_alerts.emit(ALERT_KIND, notice.scope, f"Claude 這期的總額度{state}（${notice.used:.2f}／${notice.limit:g}）",
                          severity="error" if notice.ratio >= 1.0 else "warning")


def personal_notices(notices: Iterable[Notice], user_id: Any) -> list[Notice]:
    """這位乾爹自己的門檻（`user:<id>`）。"""
    return [notice for notice in notices if notice.scope == f"user:{user_id}"]


def _usd(value: float) -> str:
    return f"${value:.2f}".removesuffix(".00")


def relaxed_next(last_day: bool, base_usd: float) -> str:
    """放寬期間給乾爹看的「之後怎樣」那半句：平常是明天照這期剩下的錢重算上限；這期最後一天，明天已經是新的一期，
    上限回到設定的 `base_usd`。提醒、開串、額度、交辦研究都用這一句，說法才一致。"""
    if last_day:
        return f"明天開始新的一期，上限回到 {_usd(base_usd)}。"
    return "明天會照這期剩下的錢重算上限。"


def notice_line(notice: Notice) -> str:
    """給乾爹看的一句：個人額度用到幾成、用完了要等到什麼時候；這期最後幾天放寬時講「今天的」（`relaxed_next`）。"""
    used, limit = f"${notice.used:.2f}", _usd(notice.limit)
    if notice.kind == "raised":
        return f"乾爹額度放寬了：現在上限 {limit}（已用 {used}；{RELAXED_RULE}），{relaxed_next(notice.last_day, notice.base_usd)}"
    if notice.ratio >= 1.0:
        if notice.relaxed:
            return f"你今天的乾爹額度用完了（{used}／{limit}），{relaxed_next(notice.last_day, notice.base_usd)}"
        return f"你這期的乾爹額度用完了（{used}／{limit}），下次結算日之後才能再用高階模型。"
    when = "今天" if notice.relaxed else "這期"
    return f"你{when}的乾爹額度已用到 {notice.ratio:.0%}（{used}／{limit}）。"


def notice_lines(notices: Iterable[Notice], user_id: Any) -> list[str]:
    """這位乾爹自己的門檻，各換成給他看的一句（`personal_notices` 再 `notice_line`）；沒有回空清單。"""
    return [notice_line(notice) for notice in personal_notices(notices, user_id)]


def get_ledger() -> ClaudeLedger:
    """bot 共用的那一本帳（第一次用到才建）。"""
    global _shared
    if _shared is None:
        _shared = ClaudeLedger()
    return _shared
