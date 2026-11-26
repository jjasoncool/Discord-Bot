"""夜間資料庫（新聞、名詞、梗）的七張表與存取：詞、別名、詞義、佐證、事件、人物、執行紀錄。

架構定位：服務層（`llm.storage.knowledge_store`）。依賴 `sys_settings.llm_settings` 的連線（pgvector 那個 Postgres）；
  不 import discord。上層：`llm.ambient.ambient_knowledge`（白天收候選、夜間組工作包與寫回、發布、比對）、
  `commands.llm_commands.PersonalityCommands`（主控台的本週新升的、退回）、`commands.admin_status`（狀態面板重測：
  最近一輪、各狀態數量）。

介面：
- 資料：`Term`（詞：種類、要不要完整比對、來源、狀態）、`Sense`（詞義：原意、群裡的用法、類別、狀態、日期、誰寫的、熱度）、
  `Evidence`（佐證）、`Event`（事件）、`Entity`（人物或組織）、`Published`（發布給白天比對用的一條：詞、別名、詞義、日期）。
- `KnowledgeStore(db=)`，都是同步的，呼叫端丟執行緒：
  - 詞：`upsert_term(term, kind=, source=)` → 詞的 id（手寫的詞夜間不改）、`add_alias(term_id, alias, kind=)`、
    `find_term(text)`（照詞或別名找）、`set_full_match(term_id, on)`、`candidate_terms(limit=)`（還沒有可信詞義的候選）。
  - 詞義：`add_sense(sense)` → id、`add_evidence(evidence)`、`set_sense_status(sense_id, status, actor=)`（退回、退役、
    升級都只改狀態、不刪列；手寫的詞義夜間不改）、`trusted_published()`（白天比對用：可信詞義連同詞與別名）、
    `promoted_since(since)`（主控台：這段時間新升的）。
  - 事件與人物：`add_event(event)` → id、`events_between(start, end)`（/askai 的時間軸）、`upsert_entity(name, aliases)` → id、
    `entities()`（全部人物與別名，白天比對用）、`events_for_entities(ids, limit=)`（這些人最近的事件，新到舊）。
  - 執行紀錄：`start_run(kind)` → id、`finish_run(run_id, status=, **數字)`（狀態只收 `RUN_STATUSES`）、
    `last_run()`（最近一輪，狀態面板）。
  - `sense_counts()`：各狀態的詞義數（狀態面板）。
- 常數：`SENSE_STATUSES`、`SOURCES`、`RUN_STATUSES`；`KnowledgeStoreError`：連不上資料庫、SQL 出錯。

規則：
- 只增不刪：退役、退回、過期都只改狀態（群裡隔幾個月又講起來還撈得到、附日期）。之後加欄位要另寫
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS`。
- 手寫的永遠不覆蓋：`source='manual'` 的詞與詞義，夜間的寫入（`actor='nightly'`）不改；群主自己改不受限。
- 可不可信看佐證有沒有通過程式驗證、不看是哪顆模型寫的；這一層只存結果（`Evidence.verified`），驗證在
  `ambient_knowledge`。本地補寫的草稿（`author='local'`）一律待確認，等 Claude 重查才升。
- 表在第一次用到時才建（每個行程一次）。
"""
from __future__ import annotations

import functools
import logging
import threading
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Callable, Optional, TypeVar

import psycopg2

from sys_settings.llm_settings import LLMServiceSettings

logger = logging.getLogger(__name__)
T = TypeVar("T")

#: 詞義的狀態：待確認（候選或草稿）→ 可信（驗證通過）；退回（群主不要）、退役（不再用）都不刪
SENSE_STATUSES = ("pending", "trusted", "reverted", "retired")
#: 誰寫的：夜間（Hermes 經 Claude）、本地補寫、群主手寫
SOURCES = ("nightly", "local", "manual")
#: 一輪的狀態：跑中、做完、失敗（狀態面板照這個標燈號，別的字面板認不得）
RUN_STATUSES = ("running", "done", "failed")

_DDL = """
CREATE TABLE IF NOT EXISTS knowledge_terms (
  id          BIGSERIAL PRIMARY KEY,
  term        TEXT NOT NULL UNIQUE,
  kind        TEXT NOT NULL DEFAULT 'public',
  full_match  BOOLEAN NOT NULL DEFAULT FALSE,
  source      TEXT NOT NULL DEFAULT 'nightly',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge_aliases (
  id          BIGSERIAL PRIMARY KEY,
  term_id     BIGINT NOT NULL REFERENCES knowledge_terms(id),
  alias       TEXT NOT NULL,
  kind        TEXT NOT NULL DEFAULT 'alias',
  UNIQUE (term_id, alias)
);
CREATE INDEX IF NOT EXISTS knowledge_aliases_alias_idx ON knowledge_aliases (alias);
CREATE TABLE IF NOT EXISTS knowledge_events (
  id          BIGSERIAL PRIMARY KEY,
  event_date  DATE NOT NULL,
  title       TEXT NOT NULL,
  summary     TEXT NOT NULL,
  category    TEXT NOT NULL,
  entity_ids  BIGINT[] NOT NULL DEFAULT '{}',
  sources     JSONB NOT NULL DEFAULT '[]',
  heat        DOUBLE PRECISION NOT NULL DEFAULT 0,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS knowledge_events_date_idx ON knowledge_events (event_date);
CREATE TABLE IF NOT EXISTS knowledge_senses (
  id           BIGSERIAL PRIMARY KEY,
  term_id      BIGINT NOT NULL REFERENCES knowledge_terms(id),
  meaning      TEXT NOT NULL DEFAULT '',
  group_usage  TEXT NOT NULL DEFAULT '',
  category     TEXT NOT NULL,
  status       TEXT NOT NULL DEFAULT 'pending',
  source       TEXT NOT NULL DEFAULT 'nightly',
  author       TEXT NOT NULL DEFAULT '',
  first_seen   DATE,
  event_date   DATE,
  active_from  DATE,
  active_to    DATE,
  event_id     BIGINT REFERENCES knowledge_events(id),
  heat         DOUBLE PRECISION NOT NULL DEFAULT 0,
  verified_at  TIMESTAMPTZ,
  promoted_at  TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS knowledge_senses_term_idx ON knowledge_senses (term_id, status);
CREATE TABLE IF NOT EXISTS knowledge_evidence (
  id          BIGSERIAL PRIMARY KEY,
  sense_id    BIGINT NOT NULL REFERENCES knowledge_senses(id),
  url         TEXT,
  message_id  BIGINT,
  quote       TEXT NOT NULL DEFAULT '',
  page_date   DATE,
  verified    BOOLEAN NOT NULL DEFAULT FALSE,
  verify_note TEXT NOT NULL DEFAULT '',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge_entities (
  id          BIGSERIAL PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  aliases     TEXT[] NOT NULL DEFAULT '{}',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge_runs (
  id             BIGSERIAL PRIMARY KEY,
  kind           TEXT NOT NULL,
  status         TEXT NOT NULL DEFAULT 'running',
  started_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  finished_at    TIMESTAMPTZ,
  candidates     INTEGER NOT NULL DEFAULT 0,
  checked        INTEGER NOT NULL DEFAULT 0,
  written        INTEGER NOT NULL DEFAULT 0,
  model          TEXT NOT NULL DEFAULT '',
  input_tokens   INTEGER NOT NULL DEFAULT 0,
  output_tokens  INTEGER NOT NULL DEFAULT 0,
  usd            DOUBLE PRECISION NOT NULL DEFAULT 0,
  note           TEXT NOT NULL DEFAULT ''
);
"""

# 詞：新的就插入；已經有的、不是手寫的才更新種類（手寫的夜間不碰）。回詞的 id
_SQL_UPSERT_TERM = """
INSERT INTO knowledge_terms (term, kind, source) VALUES (%s, %s, %s)
ON CONFLICT (term) DO UPDATE SET kind = EXCLUDED.kind, updated_at = now()
  WHERE knowledge_terms.source <> 'manual' OR EXCLUDED.source = 'manual'
RETURNING id
"""
_SQL_TERM_ID = "SELECT id FROM knowledge_terms WHERE term = %s"
_SQL_ADD_ALIAS = ("INSERT INTO knowledge_aliases (term_id, alias, kind) VALUES (%s, %s, %s)"
                  " ON CONFLICT (term_id, alias) DO NOTHING")
_TERM_COLUMNS = "t.id, t.term, t.kind, t.full_match, t.source"
_SQL_FIND_TERM = (f"SELECT DISTINCT {_TERM_COLUMNS} FROM knowledge_terms t LEFT JOIN knowledge_aliases a ON a.term_id = t.id"
                  " WHERE t.term = %s OR a.alias = %s ORDER BY t.id LIMIT 1")
_SQL_FULL_MATCH = "UPDATE knowledge_terms SET full_match = %s, updated_at = now() WHERE id = %s"
_SQL_CANDIDATES = (f"SELECT {_TERM_COLUMNS} FROM knowledge_terms t WHERE NOT EXISTS ("
                   " SELECT 1 FROM knowledge_senses s WHERE s.term_id = t.id AND s.status IN ('trusted', 'reverted'))"
                   " ORDER BY t.created_at, t.id LIMIT %s")
_SENSE_COLUMNS = ("term_id", "meaning", "group_usage", "category", "status", "source", "author", "first_seen",
                  "event_date", "active_from", "active_to", "event_id", "heat")
_SQL_ADD_SENSE = (f"INSERT INTO knowledge_senses ({', '.join(_SENSE_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_SENSE_COLUMNS))})"
                  " RETURNING id")
_SQL_ADD_EVIDENCE = ("INSERT INTO knowledge_evidence (sense_id, url, message_id, quote, page_date, verified, verify_note)"
                     " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id")
# 改詞義的狀態：夜間不改手寫的；升成可信時記升級時間（主控台列本週新升的）
_SQL_SENSE_STATUS = ("UPDATE knowledge_senses SET status = %s, updated_at = now(),"
                     " promoted_at = CASE WHEN %s = 'trusted' AND status <> 'trusted' THEN now() ELSE promoted_at END,"
                     " verified_at = CASE WHEN %s = 'trusted' THEN now() ELSE verified_at END"
                     " WHERE id = %s AND (%s = 'manual' OR source <> 'manual')")
_SQL_PUBLISHED = """
SELECT t.id, t.term, t.full_match, COALESCE(array_agg(DISTINCT a.alias) FILTER (WHERE a.alias IS NOT NULL), '{}'),
       s.id, s.meaning, s.group_usage, s.category, s.first_seen, s.event_date, s.active_from, s.active_to
FROM knowledge_senses s JOIN knowledge_terms t ON t.id = s.term_id
LEFT JOIN knowledge_aliases a ON a.term_id = t.id
WHERE s.status = 'trusted'
GROUP BY t.id, s.id ORDER BY t.id, s.id
"""
_SQL_PROMOTED = ("SELECT s.id, t.term, s.meaning, s.group_usage, s.category, s.author, s.promoted_at"
                 " FROM knowledge_senses s JOIN knowledge_terms t ON t.id = s.term_id"
                 " WHERE s.status = 'trusted' AND s.promoted_at >= %s ORDER BY s.promoted_at DESC, s.id DESC")
_SQL_ADD_EVENT = ("INSERT INTO knowledge_events (event_date, title, summary, category, entity_ids, sources, heat)"
                  " VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s) RETURNING id")
_SQL_EVENTS_BETWEEN = ("SELECT id, event_date, title, summary, category, entity_ids, sources, heat FROM knowledge_events"
                       " WHERE event_date >= %s AND event_date <= %s ORDER BY event_date, id")
_SQL_UPSERT_ENTITY = ("INSERT INTO knowledge_entities (name, aliases) VALUES (%s, %s)"
                      " ON CONFLICT (name) DO UPDATE SET aliases = ("
                      "  SELECT ARRAY(SELECT DISTINCT unnest(knowledge_entities.aliases || EXCLUDED.aliases))) RETURNING id")
_SQL_ENTITIES = "SELECT id, name, aliases FROM knowledge_entities ORDER BY id"
_SQL_EVENTS_FOR = ("SELECT id, event_date, title, summary, category, entity_ids, sources, heat FROM knowledge_events"
                   " WHERE entity_ids && %s::bigint[] ORDER BY event_date DESC, id DESC LIMIT %s")
_SQL_START_RUN = "INSERT INTO knowledge_runs (kind) VALUES (%s) RETURNING id"
_SQL_LAST_RUN = ("SELECT kind, status, started_at, finished_at, candidates, checked, written, usd, note"
                 " FROM knowledge_runs ORDER BY id DESC LIMIT 1")
_SQL_SENSE_COUNTS = "SELECT status, count(*) FROM knowledge_senses GROUP BY status"
_RUN_FIELDS = frozenset({"status", "candidates", "checked", "written", "model", "input_tokens", "output_tokens", "usd", "note"})

#: 沒注入資料庫時用哪個連線；測試模式換成直接丟錯（test/__init__.py），漏了替身的測試碰不到正式的表
_default_db: Callable[[], Any] = LLMServiceSettings


class KnowledgeStoreError(RuntimeError):
    """連不上資料庫、SQL 出錯。"""


@dataclass(frozen=True)
class Term:
    id: int
    term: str
    kind: str
    full_match: bool
    source: str


@dataclass(frozen=True)
class Sense:
    term_id: int
    category: str
    meaning: str = ""
    group_usage: str = ""
    status: str = "pending"
    source: str = "nightly"
    author: str = ""
    first_seen: Optional[date] = None
    event_date: Optional[date] = None
    active_from: Optional[date] = None
    active_to: Optional[date] = None
    event_id: Optional[int] = None
    heat: float = 0.0


@dataclass(frozen=True)
class Evidence:
    sense_id: int
    quote: str
    url: Optional[str] = None
    message_id: Optional[int] = None
    page_date: Optional[date] = None
    verified: bool = False
    verify_note: str = ""


@dataclass(frozen=True)
class Event:
    event_date: date
    title: str
    summary: str
    category: str
    entity_ids: tuple[int, ...] = ()
    sources: tuple[str, ...] = ()
    heat: float = 0.0
    id: Optional[int] = None


@dataclass(frozen=True)
class Published:
    """白天比對用的一條：詞、別名、要不要完整比對、詞義（原意、群裡的用法、類別）與它的日期。"""

    term_id: int
    term: str
    full_match: bool
    aliases: tuple[str, ...]
    sense_id: int
    meaning: str
    group_usage: str
    category: str
    first_seen: Optional[date] = None
    event_date: Optional[date] = None
    active_from: Optional[date] = None
    active_to: Optional[date] = None


def _db_errors(fn: Callable[..., T]) -> Callable[..., T]:
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except psycopg2.Error as exc:
            first_line = (str(exc).strip().splitlines() or [""])[0]
            raise KnowledgeStoreError(f"{type(exc).__name__}: {first_line}"[:200]) from exc
    return wrapper


class KnowledgeStore:
    def __init__(self, db: Any = None) -> None:
        #: 有 `pgvector_cursor(commit=)` 的物件（`LLMServiceSettings`）；測試換成假的
        self._db = db
        self._ready = False
        self._lock = threading.Lock()

    def _cursor(self, *, commit: bool = False):
        return (self._db or _default_db()).pgvector_cursor(commit=commit)

    def _ensure_tables(self) -> None:
        with self._lock:
            if self._ready:
                return
            with self._cursor(commit=True) as cur:
                cur.execute(_DDL)
            self._ready = True

    # ── 詞 ──
    @_db_errors
    def upsert_term(self, term: str, *, kind: str = "public", source: str = "nightly") -> int:
        if source not in SOURCES:
            raise ValueError(f"不認得的來源：{source}")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_UPSERT_TERM, (term, kind, source))
            row = cur.fetchone()
            if row is None:            # 手寫的詞、夜間來寫：不改，照樣回它的 id
                cur.execute(_SQL_TERM_ID, (term,))
                row = cur.fetchone()
            return int(row[0])

    @_db_errors
    def add_alias(self, term_id: int, alias: str, *, kind: str = "alias") -> None:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_ALIAS, (term_id, alias, kind))

    @_db_errors
    def find_term(self, text: str) -> Optional[Term]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_FIND_TERM, (text, text))
            row = cur.fetchone()
        return Term(int(row[0]), str(row[1]), str(row[2]), bool(row[3]), str(row[4])) if row else None

    @_db_errors
    def set_full_match(self, term_id: int, on: bool) -> None:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_FULL_MATCH, (bool(on), term_id))

    @_db_errors
    def candidate_terms(self, *, limit: int = 50) -> list[Term]:
        """還沒有可信（或被退回）詞義的詞：夜間要查的候選，先來先查。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_CANDIDATES, (limit,))
            return [Term(int(r[0]), str(r[1]), str(r[2]), bool(r[3]), str(r[4])) for r in cur.fetchall()]

    # ── 詞義與佐證 ──
    @_db_errors
    def add_sense(self, sense: Sense) -> int:
        if sense.status not in SENSE_STATUSES or sense.source not in SOURCES:
            raise ValueError(f"不認得的狀態或來源：{sense.status}／{sense.source}")
        if sense.source == "local" and sense.status == "trusted":
            raise ValueError("本地補寫的草稿不能直接可信：要等 Claude 重查")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_SENSE, tuple(getattr(sense, column) for column in _SENSE_COLUMNS))
            return int(cur.fetchone()[0])

    @_db_errors
    def add_evidence(self, evidence: Evidence) -> int:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_EVIDENCE, (evidence.sense_id, evidence.url, evidence.message_id, evidence.quote,
                                            evidence.page_date, evidence.verified, evidence.verify_note))
            return int(cur.fetchone()[0])

    @_db_errors
    def set_sense_status(self, sense_id: int, status: str, *, actor: str = "nightly") -> bool:
        """改一個詞義的狀態（只改不刪）；`actor='nightly'` 時碰不到手寫的。回有沒有改到。"""
        if status not in SENSE_STATUSES or actor not in SOURCES:
            raise ValueError(f"不認得的狀態或來源：{status}／{actor}")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_SENSE_STATUS, (status, status, status, sense_id, actor))
            return cur.rowcount > 0

    @_db_errors
    def trusted_published(self) -> list[Published]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_PUBLISHED)
            rows = cur.fetchall()
        return [Published(term_id=int(r[0]), term=str(r[1]), full_match=bool(r[2]),
                          aliases=tuple(sorted(str(a) for a in (r[3] or []))), sense_id=int(r[4]), meaning=str(r[5]),
                          group_usage=str(r[6]), category=str(r[7]), first_seen=r[8], event_date=r[9],
                          active_from=r[10], active_to=r[11]) for r in rows]

    @_db_errors
    def promoted_since(self, since: datetime) -> list[dict[str, Any]]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_PROMOTED, (since,))
            keys = ("sense_id", "term", "meaning", "group_usage", "category", "author", "promoted_at")
            return [dict(zip(keys, row)) for row in cur.fetchall()]

    # ── 事件與人物 ──
    @_db_errors
    def add_event(self, event: Event) -> int:
        import json
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_EVENT, (event.event_date, event.title, event.summary, event.category,
                                         list(event.entity_ids), json.dumps(list(event.sources)), event.heat))
            return int(cur.fetchone()[0])

    @_db_errors
    def events_between(self, start: date, end: date) -> list[Event]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_EVENTS_BETWEEN, (start, end))
            return [self._event(r) for r in cur.fetchall()]

    @_db_errors
    def entities(self) -> list[tuple[int, str, tuple[str, ...]]]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_ENTITIES)
            return [(int(r[0]), str(r[1]), tuple(str(a) for a in (r[2] or []))) for r in cur.fetchall()]

    @_db_errors
    def events_for_entities(self, ids: list[int], *, limit: int = 5) -> list[Event]:
        if not ids:
            return []
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_EVENTS_FOR, (list(ids), limit))
            return [self._event(r) for r in cur.fetchall()]

    @staticmethod
    def _event(r) -> Event:
        return Event(id=int(r[0]), event_date=r[1], title=str(r[2]), summary=str(r[3]), category=str(r[4]),
                     entity_ids=tuple(int(x) for x in (r[5] or [])), sources=tuple(r[6] or []), heat=float(r[7]))

    @_db_errors
    def upsert_entity(self, name: str, aliases: tuple[str, ...] = ()) -> int:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_UPSERT_ENTITY, (name, list(aliases)))
            return int(cur.fetchone()[0])

    # ── 執行紀錄 ──
    @_db_errors
    def start_run(self, kind: str) -> int:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_START_RUN, (kind,))
            return int(cur.fetchone()[0])

    @_db_errors
    def finish_run(self, run_id: int, **fields: Any) -> None:
        unknown = set(fields) - _RUN_FIELDS
        if unknown:
            raise ValueError(f"knowledge_runs 沒有這些欄位：{sorted(unknown)}")
        fields.setdefault("status", "done")
        if fields["status"] not in RUN_STATUSES:
            raise ValueError(f"不認得的執行狀態：{fields['status']}")
        self._ensure_tables()
        columns = sorted(fields)
        sql = (f"UPDATE knowledge_runs SET {', '.join(f'{c} = %s' for c in columns)}, finished_at = now() WHERE id = %s")
        with self._cursor(commit=True) as cur:
            cur.execute(sql, (*(fields[c] for c in columns), run_id))

    @_db_errors
    def last_run(self) -> Optional[dict[str, Any]]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_LAST_RUN)
            row = cur.fetchone()
        keys = ("kind", "status", "started_at", "finished_at", "candidates", "checked", "written", "usd", "note")
        return dict(zip(keys, row)) if row else None

    @_db_errors
    def sense_counts(self) -> dict[str, int]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_SENSE_COUNTS)
            return {str(status): int(count) for status, count in cur.fetchall()}

