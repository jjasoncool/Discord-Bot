"""persona agent 的兩張獨立資料表：成品與過程分開存。

**為什麼不寫進 `data_discord_member_profiles_index`**（也就是 production 的
`auto_personality` 那張）：
  ① 那是向量檢索表，版本歷史塞進去會被語意召回撈出來**當成現況**餵給模型
  ② 版本歷史不需要 embedding，每列算一次 1024 維純浪費
  ③ 需要 `UNIQUE(guild_id, author_id, version)` 這種關聯約束，jsonb metadata 撐不起來

**為什麼成品與過程要分兩張**：`versions` 是要留很久的成品（漂移分析靠它），
`runs` 是量大的過程 log（`trace` 的 JSONB 可能很肥、只在除錯與評測時翻、可定期清）。
混在一起會讓成品表被 log 拖垮，而且兩者的保存政策沒辦法分開設。

建表方式比照 `ai_interactions_store`：同一個 pgvector DB 裡的普通 SQL 表、
軟連結（以 author_id 對應，無硬 FK）、`ensure_table()` idempotent。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from sys_settings.llm_settings import LLMServiceSettings

logger = logging.getLogger(__name__)

VERSIONS_TABLE = "persona_agent_versions"
RUNS_TABLE = "persona_agent_runs"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {VERSIONS_TABLE} (
  id           BIGSERIAL PRIMARY KEY,
  guild_id     TEXT NOT NULL,
  author_id    TEXT NOT NULL,
  version      INT  NOT NULL,
  persona_text TEXT NOT NULL,
  changes      JSONB NOT NULL,
  confidence   TEXT NOT NULL,
  notes        TEXT,
  model        TEXT NOT NULL,
  based_on     TEXT,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  UNIQUE (guild_id, author_id, version)
);
CREATE INDEX IF NOT EXISTS idx_persona_versions_latest
  ON {VERSIONS_TABLE} (guild_id, author_id, version DESC);

CREATE TABLE IF NOT EXISTS {RUNS_TABLE} (
  id                 BIGSERIAL PRIMARY KEY,
  run_id             TEXT NOT NULL,
  guild_id           TEXT NOT NULL,
  author_id          TEXT NOT NULL,
  status             TEXT NOT NULL,
  steps              INT  NOT NULL DEFAULT 0,
  tool_calls         INT  NOT NULL DEFAULT 0,
  prompt_tokens      INT,
  thinking_exhausted BOOLEAN NOT NULL DEFAULT FALSE,
  evidence_claimed   INT NOT NULL DEFAULT 0,
  evidence_bogus     INT NOT NULL DEFAULT 0,
  accepted_changes   INT NOT NULL DEFAULT 0,
  rejected_changes   INT NOT NULL DEFAULT 0,
  skip_reason        TEXT,
  trace              JSONB,
  rejected           JSONB,
  quote_unmatched    INT,
  quote_misses       JSONB,
  skipped_changes    JSONB,
  ref_accounting     JSONB,
  duration_ms        INT,
  error              TEXT,
  created_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_persona_runs_author_time
  ON {RUNS_TABLE} (guild_id, author_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_persona_runs_run_id ON {RUNS_TABLE} (run_id);
"""


def ensure_table() -> None:
    """建表（idempotent）。失敗只 log 不 raise —— agent 不該拖垮排程。"""
    try:
        with LLMServiceSettings().pgvector_cursor(commit=True) as cur:
            cur.execute(_DDL)
        logger.info("persona agent 資料表就緒：%s / %s", VERSIONS_TABLE, RUNS_TABLE)
    except Exception as exc:
        logger.error("建立 persona agent 資料表失敗：%s", exc, exc_info=True)


def latest_version(guild_id: int, author_id: str) -> Optional[dict[str, Any]]:
    """取該使用者最新一版。**沒有舊版本回 None；讀取失敗直接 raise**。

    兩者不能混為一談：「沒有舊版本」是第一次跑，以 production 當基準；「讀取失敗」
    時若也當成沒有舊版本，每個 keep 都會解析失敗而被退件，寫出一個只剩 add／revise
    的殘缺版本。呼叫端（`agent.run_and_persist`）接到例外就不寫入。
    """
    sql = f"""
        SELECT version, persona_text, created_at, changes
        FROM {VERSIONS_TABLE}
        WHERE guild_id = %s AND author_id = %s
        ORDER BY version DESC LIMIT 1
    """
    with LLMServiceSettings().pgvector_cursor() as cur:
        cur.execute(sql, (str(guild_id), str(author_id)))
        row = cur.fetchone()
    if not row:
        return None
    # `changes` 也回：`keep` 現在用編號指涉既有項目，解析時要拿上一版的原文照搬
    return {"version": row[0], "persona_text": row[1], "created_at": row[2],
            "changes": row[3] or []}


def evidence_history(guild_id: int, author_id: str) -> dict[str, list[str]]:
    """每段描述文字 → 它在所有版本裡引用過的證據 id（依版本先後、去重）。

    給 keep 沿用證據用。**只看上一版不夠**：keep 以前每晚都從最近 7 天重挑證據，
    正確的那則一旦被換掉，上一版就只剩湊數的。真實案例（米拉第 6 項，文字 v7～v12
    一字未改）：

        v7～v10  「智障的8:2原則還是太煩了」     ← 這句話的依據
        v11～v12 「看過有遊戲業的人發影片…」     ← 09-23 被換成這則，跟描述無關

    文字一字不差才算同一項。keep 從 09-22 起沿用原文，之後的鏈是連續的；
    之前被標 keep 卻改寫過文字的（例如「糯糯」那項）追不回來。

    讀取失敗回空 dict——等同只沿用上一版的證據，不擋寫入。
    """
    sql = f"""
        SELECT changes
        FROM {VERSIONS_TABLE}
        WHERE guild_id = %s AND author_id = %s
        ORDER BY version
    """
    try:
        with LLMServiceSettings().pgvector_cursor() as cur:
            cur.execute(sql, (str(guild_id), str(author_id)))
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning("讀取證據歷史失敗（keep 只沿用上一版的證據）：%s", exc)
        return {}
    history: dict[str, list[str]] = {}
    for (changes,) in rows:
        for c in changes if isinstance(changes, list) else []:
            if not isinstance(c, dict) or str(c.get("type") or "") == "drop":
                continue
            text = str(c.get("text") or "").strip()
            ids = c.get("evidence_msg_ids")
            if not text or not isinstance(ids, list):
                continue
            seen = history.setdefault(text, [])
            for i in ids:
                if str(i) not in seen:
                    seen.append(str(i))
    return history


#: 這些 skip_reason 是**合法結果，不是失敗**。模型自認資料不足而不寫版本，跟它跑掛掉
#: 是兩回事——把前者算成失敗會讓話少的人被越勒越緊（預算降 70% → 50% → 隔離），
#: 而他們正是最需要多撈資料的族群，方向剛好相反。
_NON_FAILURE_SKIPS = ("confidence=low",)


#: 隔離期間每晚記的那一列。它沒有真的跑，所以不算失敗、也不打斷連續失敗：算成失敗的話
#: 最近幾筆永遠是它、隔離解不開；算成成功又等於隔天就放行。
QUARANTINED = "quarantined"

#: 叫模型逾時的那列。也不算失敗、不打斷連續失敗：兩步都有輸出上限，寫個不停的先撞上限、記成
#: rejected_schema 照算；還會逾時的多半是後端慢或卡住，跟這個人的資料無關，降預算救不了。
#: 算成功又會把之前真的失敗歸零。
TIMEOUT = "timeout"
#: 逾時還記成 error 的舊紀錄，錯誤欄以例外名稱開頭；一樣不算
_OLD_TIMEOUT_ERROR = "LlmTimeoutError%"


def _is_failure(status: str, skip_reason: Optional[str]) -> bool:
    """這一次執行算不算失敗（用於連續失敗計數；隔離與逾時那列不經過這裡，見 `failure_streak`）。

    狀態不是 ok 就算，寫成了版本也一樣（用滿步數照樣產出、寫入，仍算）；ok 但沒寫成版本的，
    原因不是資料不足（`_NON_FAILURE_SKIPS`）才算。
    """
    if status != "ok":
        return True
    if not skip_reason:
        return False
    return not any(ok in skip_reason for ok in _NON_FAILURE_SKIPS)


@dataclass(frozen=True)
class FailureStreak:
    """最近連續幾次算失敗的執行（`_is_failure`），與其中最近那次的時間（沒有連續失敗時是 None）。"""

    count: int = 0
    last_failed_at: Optional[datetime] = None


def failure_streak(guild_id: int, author_id: str, *, look_back: int = 5) -> FailureStreak:
    """數最近連續幾次算失敗（`_is_failure`），隔離與逾時那列在 SQL 就排除。

    給「漸進降級 + 隔離」用：連續失敗越多次就把預算調得越保守，超過門檻就跳過並
    列進維運報告。**重點不是省 GPU（一人一晚約 3 分鐘），是避免沉默失敗**——
    某個人永遠跑不成而沒人知道，才是真正的損害。最近那次失敗的時間給呼叫端算隔離到哪天。

    隔離與逾時那列要在 SQL 排除、不能讀出來再跳過：`LIMIT` 會被它們佔滿，隔離幾晚之後
    最近幾筆全是隔離那列，數出來變成 0。
    """
    sql = f"""
        SELECT status, skip_reason, created_at FROM {RUNS_TABLE}
        WHERE guild_id = %s AND author_id = %s AND status NOT IN %s
          AND NOT (status = 'error' AND coalesce(error, '') LIKE %s)
        ORDER BY created_at DESC LIMIT %s
    """
    try:
        with LLMServiceSettings().pgvector_cursor() as cur:
            cur.execute(sql, (str(guild_id), str(author_id), (QUARANTINED, TIMEOUT),
                              _OLD_TIMEOUT_ERROR, look_back))
            rows = cur.fetchall()
    except Exception as exc:
        logger.warning("讀取連續失敗次數失敗（視為 0）：%s", exc)
        return FailureStreak()
    count = 0
    last_failed_at = None
    for status, skip_reason, created_at in rows:
        if not _is_failure(status, skip_reason):
            break
        count += 1
        last_failed_at = last_failed_at or created_at
    return FailureStreak(count, last_failed_at)


def write_version(
    *,
    guild_id: int,
    author_id: str,
    persona_text: str,
    changes: list[dict[str, Any]],
    confidence: str,
    notes: str,
    model: str,
    based_on: str,
) -> Optional[int]:
    """寫入新版本（版本號自動遞增）。回傳版本號；失敗或描述是空的回 None。

    **永不原地覆蓋**——這正是要修掉的痛點：production 的 `auto_personality` 是
    一人一卡、寫新的就蓋掉舊的，寫壞了沒有退路。

    空描述不寫：它會變成最新一版，下一晚模型以空白為基準、上一版的條目全部斷掉。
    驗證層已經擋只剩刪除的 diff，這裡是寫進表之前的最後一道。
    """
    if not persona_text.strip():
        logger.error("persona 版本的描述是空的，不寫入 author=%s（%d 項變更）",
                     author_id, len(changes))
        return None
    sql = f"""
        INSERT INTO {VERSIONS_TABLE}
          (guild_id, author_id, version, persona_text, changes,
           confidence, notes, model, based_on)
        SELECT %s, %s, COALESCE(MAX(version), 0) + 1, %s, %s::jsonb, %s, %s, %s, %s
        FROM {VERSIONS_TABLE} WHERE guild_id = %s AND author_id = %s
        RETURNING version
    """
    params = (
        str(guild_id), str(author_id), persona_text,
        json.dumps(changes, ensure_ascii=False),
        confidence, notes, model, based_on,
        str(guild_id), str(author_id),
    )
    try:
        with LLMServiceSettings().pgvector_cursor(commit=True) as cur:
            cur.execute(sql, params)
            version = cur.fetchone()[0]
        logger.info(
            "persona agent 寫入版本 author=%s v%d（%d 項變更，based_on=%s）",
            author_id, version, len(changes), based_on,
        )
        return version
    except Exception as exc:
        logger.error("寫入 persona 版本失敗 author=%s：%s", author_id, exc, exc_info=True)
        return None


def record_run(
    *,
    run_id: str,
    guild_id: int,
    author_id: str,
    status: str,
    steps: int,
    tool_calls: int,
    prompt_tokens: Optional[int],
    thinking_exhausted: bool,
    evidence_claimed: int,
    evidence_bogus: int,
    accepted_changes: int,
    rejected_changes: int,
    skip_reason: Optional[str],
    rejected: Optional[list[dict[str, Any]]],
    quote_unmatched: Optional[int],
    quote_misses: Optional[list[str]],
    skipped_changes: Optional[list[dict[str, Any]]],
    ref_accounting: Optional[dict[str, list[Any]]],
    trace: list[dict[str, Any]],
    duration_ms: int,
    error: Optional[str],
) -> bool:
    """記一次執行。**成功與失敗都要記**——失敗率與幻覺率是調參的唯一依據。"""
    sql = f"""
        INSERT INTO {RUNS_TABLE}
          (run_id, guild_id, author_id, status, steps, tool_calls, prompt_tokens,
           thinking_exhausted, evidence_claimed, evidence_bogus, accepted_changes,
           rejected_changes, skip_reason, trace, rejected, quote_unmatched,
           quote_misses, skipped_changes, ref_accounting, duration_ms, error)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,
                %s::jsonb,%s::jsonb,%s::jsonb,%s,%s)
    """
    def _json(value):
        """序列化失敗不該賠掉整列。

        `rejected` 裝的是 LLM 原樣輸出，jsonb 不吃的字元（`\u0000`）會讓整句 INSERT
        炸掉；而「這次 run 沒被記錄」會連帶讓 `failure_streak` 數不到它，
        隔離機制就永遠爬不到門檻。寧可丟掉這個欄位也要把 run 記下來。
        """
        if value is None:
            return None
        try:
            return json.dumps(value, ensure_ascii=False).replace("\\u0000", "")
        except (TypeError, ValueError) as exc:
            logger.warning("persona agent run 的 %s 欄位序列化失敗，改存 null：%s",
                           type(value).__name__, exc)
            return None

    params = (
        run_id, str(guild_id), str(author_id), status, steps, tool_calls,
        prompt_tokens, thinking_exhausted, evidence_claimed, evidence_bogus,
        accepted_changes, rejected_changes, skip_reason,
        _json(trace),
        # `[]` 與 NULL 意義不同：前者是「沒有任何一項被退」，後者是「本次沒算」
        _json(rejected),
        quote_unmatched,
        _json(quote_misses),
        _json(skipped_changes),
        _json(ref_accounting),
        duration_ms, error,
    )
    try:
        with LLMServiceSettings().pgvector_cursor(commit=True) as cur:
            cur.execute(sql, params)
        return True
    except Exception as exc:
        logger.error("記錄 persona agent run 失敗：%s", exc, exc_info=True)
        return False
