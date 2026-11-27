"""夜間資料庫（新聞、名詞、梗）的八張表與存取：詞、別名、詞義、佐證、事件、人物、執行紀錄，以及白天收到的候選。

架構定位：服務層（`llm.storage.knowledge_store`）。依賴 `utils.pg_store`（pgvector 那個 Postgres 的連線、建表、例外）；
  八張表在分區 `knowledge`（`knowledge.terms`、`aliases`、`senses`、`evidence`、`events`、`entities`、`runs`、
  `sightings`）；
  不 import discord。上層：`llm.ambient.ambient_knowledge`（白天收候選、夜間組工作包與寫回、發布、比對）、
  `commands.llm_commands.PersonalityCommands`（主控台的本週新升的、退回）、`commands.admin_status`（狀態面板重測：
  最近一輪、各狀態數量）。

介面：
- 資料：`Term`（詞：種類、要不要完整比對、來源、狀態）、`Sense`（詞義：原意、群裡的用法、類別、狀態、日期、誰寫的、熱度）、
  `Evidence`（佐證）、`Event`（事件）、`Entity`（人物或組織）、`Published`（發布給白天比對用的一條：詞、別名、詞義、日期）。
- `KnowledgeStore(db=)`，都是同步的，呼叫端丟執行緒：
  - 詞：`upsert_term(term, kind=, source=)` → 詞的 id（不分大小寫；手寫的詞夜間不改）、`add_alias(term_id, alias, kind=)`、
    `find_term(text)`（照詞或別名找，不分大小寫）、`set_full_match(term_id, on)`。
  - 詞義：`add_sense(sense)` → id（直接寫成可信只有群主手寫的可以）、`write_sense(sense, evidence, promote=)` → id（夜間：
    同一個交易裡寫待確認、寫佐證，`promote` 時照升級那條改可信）、`add_evidence(evidence)`、
    `set_sense_status(sense_id, status, actor=)`（退回、退役、升級都只改狀態、不刪列；手寫的詞義夜間不改；本地補寫不能升）、
    `trusted_published()`（白天比對用：可信詞義連同詞與別名）、`promoted_since(since)`（主控台：這段時間新升的）。
  - 事件與人物：`add_event(event)` → id、`events_between(start, end)`（/askai 的時間軸）、`upsert_entity(name, aliases)` → id、
    `entities()`（全部人物與別名，白天比對用）、`events_for_entities(ids, limit=)`（這些人最近的事件，新到舊）。
  - 候選：`add_sightings(sightings)` → 新寫進幾筆（`Sighting`：白天看到一次候選詞一列；同一個來源、同一則訊息、同一個詞
    只記一次，那列沒有查詢字時補上後來那筆的查詢字與前幾筆）；`candidate_keys(since=, mode=, limit=, samples=)` → `Candidate`
    （晚上要查的：照幾個人、幾次、最近哪天排，排除已有結論的，以及同一種模式或寫入模式查過、之後沒有新紀錄的，各帶最近
    幾筆紀錄 `CandidateSample`）；`mark_checked(keys, run_id, up_to_id=)`。
  - 執行紀錄：`start_run(kind, mode=)` → id（種類 `RUN_KINDS`、模式 `RUN_MODES`）、`progress_run(run_id, **欄位)`（做完一批
    記進度）、`finish_run(run_id, status=, **欄位)`（狀態只收 `RUN_STATUSES`；`detail` 存成 JSON）、`last_runs()`（早上、晚上
    各最近一輪，狀態面板）、`runs_since(since, kinds=)`、`fail_stale_runs(note)`（重啟時跑中的改成失敗）。
  - `sense_counts()`：各狀態的詞義數（狀態面板）。
- 常數：`SENSE_STATUSES`、`SOURCES`、`RUN_STATUSES`、`RUN_KINDS`、`RUN_MODES`、`TERM_KINDS`、`SIGHTING_ORIGINS`；
  `KnowledgeStoreError`：連不上資料庫、SQL 出錯。

規則：
- 只增不刪：退役、退回、過期都只改狀態（群裡隔幾個月又講起來還撈得到、附日期）。之後加欄位要另寫
  `ALTER TABLE … ADD COLUMN IF NOT EXISTS`（`runs.mode`、`runs.detail`、`sightings.checked_run` 是正式庫還沒建這些表時
  直接加進建表語句的）。
- 手寫的永遠不覆蓋：`source='manual'` 的詞與詞義，夜間的寫入（`actor='nightly'`）不改；群主自己改不受限。
- 可不可信看佐證有沒有通過程式驗證、不看是哪顆模型寫的；這一層只存結果（`Evidence.verified`），驗證在
  `ambient_knowledge`。本地補寫的草稿（`source='local'`）一律待確認，等 Claude 重查才升。夜間要升可信一律先寫待確認再改
  狀態：直接寫成可信不會記升級時間，主控台「本週新升的」就看不到。
- 詞不分大小寫（只有 `lower(term)` 唯一，`term` 欄本身不另設唯一：兩個唯一同時在，兩個請求同時寫同一個詞時第二個會直接
  撞錯、不會走更新那條）：候選照寫法的小寫歸在一起，同一個英數詞照原字建會變成兩個。
- 表在第一次用到時才建（每個行程一次）。
- 候選另放一張表、不先建成詞：大部分候選夜間查過就丟，建成詞會讓「還沒有可信詞義的詞」混進一堆雜訊。候選用寫法的
  小寫（`term_key`）歸在一起；夜間挑中要查的才建詞。晚上照「幾個人、幾次、最近哪天」排先後，所以每列記發問者；
  琇紫查過的記查詢字和前 3 筆結果，查證時從那幾個網址開始。被刪的訊息不刪列（只增不刪），晚上讀的時候對原始訊息表濾掉。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Optional

from sys_settings.pgvector_settings import KNOWLEDGE
from utils.pg_store import PgStore, db_errors

logger = logging.getLogger(__name__)

#: 詞義的狀態：待確認（候選或草稿）→ 可信（驗證通過）；退回（群主不要）、退役（不再用）都不刪
SENSE_STATUSES = ("pending", "trusted", "reverted", "retired")
#: 誰寫的：夜間（Hermes 經 Claude）、本地補寫、群主手寫
SOURCES = ("nightly", "local", "manual")
#: 一輪的狀態：跑中、做完、失敗（狀態面板照這個標燈號，別的字面板認不得）
RUN_STATUSES = ("running", "done", "failed")
#: 一輪是哪一種：早上收新聞、晚上比對群聊（狀態面板照這兩種各列一行）
RUN_KINDS = ("morning", "evening")
#: 一輪照什麼模式跑：照跑不寫（只記執行紀錄）、寫入（查證通過的升可信）；跟開關 `knowledge_mode` 的值一樣
RUN_MODES = ("dry_run", "on")
#: 詞的種類：公開名詞、群內用語、兩者都有
TERM_KINDS = ("public", "group", "both")
#: 候選從哪來：訊息裡問「X 是什麼」、/askai 問、插話時琇紫查過、人格 agent 算出來的群內流行語
SIGHTING_ORIGINS = ("asked", "askai", "lookup", "slang")

_DDL = """
CREATE TABLE IF NOT EXISTS knowledge.terms (
  id          BIGSERIAL PRIMARY KEY,
  term        TEXT NOT NULL,
  kind        TEXT NOT NULL DEFAULT 'public',
  full_match  BOOLEAN NOT NULL DEFAULT FALSE,
  source      TEXT NOT NULL DEFAULT 'nightly',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_terms_lower_idx ON knowledge.terms (lower(term));
CREATE TABLE IF NOT EXISTS knowledge.aliases (
  id          BIGSERIAL PRIMARY KEY,
  term_id     BIGINT NOT NULL REFERENCES knowledge.terms(id),
  alias       TEXT NOT NULL,
  kind        TEXT NOT NULL DEFAULT 'alias',
  UNIQUE (term_id, alias)
);
CREATE INDEX IF NOT EXISTS knowledge_aliases_alias_idx ON knowledge.aliases (alias);
CREATE INDEX IF NOT EXISTS knowledge_aliases_lower_idx ON knowledge.aliases (lower(alias));
CREATE TABLE IF NOT EXISTS knowledge.events (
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
CREATE INDEX IF NOT EXISTS knowledge_events_date_idx ON knowledge.events (event_date);
CREATE TABLE IF NOT EXISTS knowledge.senses (
  id           BIGSERIAL PRIMARY KEY,
  term_id      BIGINT NOT NULL REFERENCES knowledge.terms(id),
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
  event_id     BIGINT REFERENCES knowledge.events(id),
  heat         DOUBLE PRECISION NOT NULL DEFAULT 0,
  verified_at  TIMESTAMPTZ,
  promoted_at  TIMESTAMPTZ,
  created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS knowledge_senses_term_idx ON knowledge.senses (term_id, status);
CREATE TABLE IF NOT EXISTS knowledge.evidence (
  id          BIGSERIAL PRIMARY KEY,
  sense_id    BIGINT NOT NULL REFERENCES knowledge.senses(id),
  url         TEXT,
  message_id  BIGINT,
  quote       TEXT NOT NULL DEFAULT '',
  page_date   DATE,
  verified    BOOLEAN NOT NULL DEFAULT FALSE,
  verify_note TEXT NOT NULL DEFAULT '',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS knowledge_evidence_sense_idx ON knowledge.evidence (sense_id);
CREATE TABLE IF NOT EXISTS knowledge.entities (
  id          BIGSERIAL PRIMARY KEY,
  name        TEXT NOT NULL UNIQUE,
  aliases     TEXT[] NOT NULL DEFAULT '{}',
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge.sightings (
  id          BIGSERIAL PRIMARY KEY,
  term        TEXT NOT NULL,
  term_key    TEXT NOT NULL,
  origin      TEXT NOT NULL,
  query       TEXT NOT NULL DEFAULT '',
  results     JSONB NOT NULL DEFAULT '[]',
  quote       TEXT NOT NULL DEFAULT '',
  guild_id    BIGINT,
  channel_id  BIGINT,
  thread_id   BIGINT,
  message_id  BIGINT,
  author_id   BIGINT,
  seen_on     DATE NOT NULL,
  checked_run BIGINT,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS knowledge_sightings_once_idx
  ON knowledge.sightings (origin, message_id, term_key) NULLS NOT DISTINCT;
CREATE INDEX IF NOT EXISTS knowledge_sightings_term_idx ON knowledge.sightings (term_key, seen_on);
CREATE TABLE IF NOT EXISTS knowledge.runs (
  id             BIGSERIAL PRIMARY KEY,
  kind           TEXT NOT NULL,
  mode           TEXT NOT NULL DEFAULT '',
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
  note           TEXT NOT NULL DEFAULT '',
  detail         JSONB NOT NULL DEFAULT '{}'
);
"""

# 詞：新的就插入；已經有的、不是手寫的才更新種類（手寫的夜間不碰）。回詞的 id
_SQL_UPSERT_TERM = """
INSERT INTO knowledge.terms (term, kind, source) VALUES (%s, %s, %s)
ON CONFLICT ((lower(term))) DO UPDATE SET kind = EXCLUDED.kind, updated_at = now()
  WHERE terms.source <> 'manual' OR EXCLUDED.source = 'manual'
RETURNING id
"""
_SQL_TERM_ID = "SELECT id FROM knowledge.terms WHERE lower(term) = lower(%s)"
_SQL_ADD_ALIAS = ("INSERT INTO knowledge.aliases (term_id, alias, kind) VALUES (%s, %s, %s)"
                  " ON CONFLICT (term_id, alias) DO NOTHING")
_TERM_COLUMNS = "t.id, t.term, t.kind, t.full_match, t.source"
_SQL_FIND_TERM = (f"SELECT DISTINCT {_TERM_COLUMNS} FROM knowledge.terms t LEFT JOIN knowledge.aliases a ON a.term_id = t.id"
                  " WHERE lower(t.term) = lower(%s) OR lower(a.alias) = lower(%s) ORDER BY t.id LIMIT 1")
_SQL_FULL_MATCH = "UPDATE knowledge.terms SET full_match = %s, updated_at = now() WHERE id = %s"
# 晚上要查的候選：這段時間的出現紀錄照小寫的寫法歸在一起，排除已經有結論的（有可信或被退回的詞義、群主手寫的詞，
# 詞與別名都比小寫），也排除查過、之後沒有新紀錄的（最新那筆被那一輪標過）：同一種模式查過的、或寫入模式查過的
# （照跑不寫查過的開寫入後再查一次；寫入模式查過的不用照跑不寫再查，不然開關切來切去會一直重查、重複花錢）。
# 照幾個人、幾次、最近哪天排
_SQL_CANDIDATE_KEYS = """
WITH recent AS (
  SELECT term_key, count(*) AS times, count(DISTINCT author_id) AS people, min(seen_on) AS first_seen,
         max(seen_on) AS last_seen, max(id) AS last_id, array_agg(DISTINCT term) AS spellings,
         array_agg(DISTINCT origin) AS origins
  FROM knowledge.sightings WHERE seen_on >= %(since)s GROUP BY term_key
)
SELECT r.term_key, r.spellings, r.origins, r.people, r.times, r.first_seen, r.last_seen, r.last_id
FROM recent r
WHERE NOT EXISTS (
  SELECT 1 FROM knowledge.terms t LEFT JOIN knowledge.aliases a ON a.term_id = t.id
  WHERE (lower(t.term) = r.term_key OR lower(a.alias) = r.term_key)
    AND (t.source = 'manual' OR EXISTS (
      SELECT 1 FROM knowledge.senses se WHERE se.term_id = t.id AND se.status IN ('trusted', 'reverted'))))
AND NOT EXISTS (
  SELECT 1 FROM knowledge.sightings c JOIN knowledge.runs ru ON ru.id = c.checked_run
  WHERE c.id = r.last_id AND (ru.mode = %(mode)s OR ru.mode = 'on'))
ORDER BY r.people DESC, r.times DESC, r.last_seen DESC, r.term_key
LIMIT %(limit)s
"""
# 每個候選最近的幾筆出現紀錄（樣本）：引文不在這裡用，送出前另外重讀原始訊息
_SQL_CANDIDATE_SAMPLES = """
SELECT term_key, id, term, origin, query, results, guild_id, channel_id, thread_id, message_id, author_id, seen_on
FROM (SELECT *, row_number() OVER (PARTITION BY term_key ORDER BY id DESC) AS rank
      FROM knowledge.sightings WHERE term_key = ANY(%s)) ranked
WHERE rank <= %s ORDER BY term_key, id DESC
"""
_SQL_MARK_CHECKED = "UPDATE knowledge.sightings SET checked_run = %s WHERE term_key = ANY(%s) AND id <= %s"
_SENSE_COLUMNS = ("term_id", "meaning", "group_usage", "category", "status", "source", "author", "first_seen",
                  "event_date", "active_from", "active_to", "event_id", "heat")
_SQL_ADD_SENSE = (f"INSERT INTO knowledge.senses ({', '.join(_SENSE_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_SENSE_COLUMNS))})"
                  " RETURNING id")
_SQL_ADD_EVIDENCE = ("INSERT INTO knowledge.evidence (sense_id, url, message_id, quote, page_date, verified, verify_note)"
                     " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id")
# 改詞義的狀態：夜間不改手寫的；升成可信時記升級時間（主控台列本週新升的）
_SQL_SENSE_STATUS = ("UPDATE knowledge.senses SET status = %s, updated_at = now(),"
                     " promoted_at = CASE WHEN %s = 'trusted' AND status <> 'trusted' THEN now() ELSE promoted_at END,"
                     " verified_at = CASE WHEN %s = 'trusted' THEN now() ELSE verified_at END"
                     " WHERE id = %s AND (%s = 'manual' OR source <> 'manual')")
_SQL_PUBLISHED = """
SELECT t.id, t.term, t.full_match, COALESCE(array_agg(DISTINCT a.alias) FILTER (WHERE a.alias IS NOT NULL), '{}'),
       s.id, s.meaning, s.group_usage, s.category, s.first_seen, s.event_date, s.active_from, s.active_to
FROM knowledge.senses s JOIN knowledge.terms t ON t.id = s.term_id
LEFT JOIN knowledge.aliases a ON a.term_id = t.id
WHERE s.status = 'trusted'
GROUP BY t.id, s.id ORDER BY t.id, s.id
"""
_SQL_PROMOTED = ("SELECT s.id, t.term, s.meaning, s.group_usage, s.category, s.author, s.promoted_at"
                 " FROM knowledge.senses s JOIN knowledge.terms t ON t.id = s.term_id"
                 " WHERE s.status = 'trusted' AND s.promoted_at >= %s ORDER BY s.promoted_at DESC, s.id DESC")
_SQL_ADD_EVENT = ("INSERT INTO knowledge.events (event_date, title, summary, category, entity_ids, sources, heat)"
                  " VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s) RETURNING id")
_SQL_EVENTS_BETWEEN = ("SELECT id, event_date, title, summary, category, entity_ids, sources, heat FROM knowledge.events"
                       " WHERE event_date >= %s AND event_date <= %s ORDER BY event_date, id")
_SQL_UPSERT_ENTITY = ("INSERT INTO knowledge.entities (name, aliases) VALUES (%s, %s)"
                      " ON CONFLICT (name) DO UPDATE SET aliases = ("
                      "  SELECT ARRAY(SELECT DISTINCT unnest(entities.aliases || EXCLUDED.aliases))) RETURNING id")
_SQL_ENTITIES = "SELECT id, name, aliases FROM knowledge.entities ORDER BY id"
_SQL_EVENTS_FOR = ("SELECT id, event_date, title, summary, category, entity_ids, sources, heat FROM knowledge.events"
                   " WHERE entity_ids && %s::bigint[] ORDER BY event_date DESC, id DESC LIMIT %s")
_SIGHTING_COLUMNS = ("term", "term_key", "origin", "query", "results", "quote", "guild_id", "channel_id", "thread_id",
                     "message_id", "author_id", "seen_on")
# 同一個來源、同一則、同一個詞已經有一列時不另記；那列沒有查詢字、這次有，就把查詢字與前幾筆補進去（/askai 的問句
# 「X 是什麼」先記一列，同一題查過 X 的那筆生成完才到）。回這列是不是新寫的（補進去的不算新寫）
_SQL_ADD_SIGHTING = (f"INSERT INTO knowledge.sightings AS s ({', '.join(_SIGHTING_COLUMNS)})"
                     f" VALUES ({', '.join('%s::jsonb' if c == 'results' else '%s' for c in _SIGHTING_COLUMNS)})"
                     " ON CONFLICT (origin, message_id, term_key) DO UPDATE SET query = EXCLUDED.query, results = EXCLUDED.results"
                     " WHERE s.query = '' AND EXCLUDED.query <> ''"
                     " RETURNING (xmax = 0)")
_SQL_START_RUN = "INSERT INTO knowledge.runs (kind, mode) VALUES (%s, %s) RETURNING id"
_RUN_COLUMNS = ("id", "kind", "mode", "status", "started_at", "finished_at", "candidates", "checked", "written", "usd", "note")
_SQL_LAST_RUNS = (f"SELECT DISTINCT ON (kind) {', '.join(_RUN_COLUMNS)} FROM knowledge.runs ORDER BY kind, id DESC")
_SQL_RUNS_SINCE = (f"SELECT {', '.join(_RUN_COLUMNS)} FROM knowledge.runs WHERE started_at >= %s AND kind = ANY(%s)"
                   " ORDER BY id")
_SQL_FAIL_STALE = ("UPDATE knowledge.runs SET status = 'failed', finished_at = now(), note = %s"
                   " WHERE status = 'running' RETURNING id")
_SQL_SENSE_COUNTS = "SELECT status, count(*) FROM knowledge.senses GROUP BY status"
#: 欄位名只會是 `_RUN_FIELDS` 裡的（先檢查過才拼進來）；`finished` 是要不要記結束時間（做完一批記進度時不記）
_SQL_UPDATE_RUN = "UPDATE knowledge.runs SET {assignments}{finished} WHERE id = %s"
_RUN_FIELDS = frozenset({"status", "candidates", "checked", "written", "model", "input_tokens", "output_tokens", "usd", "note",
                         "detail"})

#: 一列候選的引文、查詢字最多存幾個字（夠晚上判斷上下文就好）
SIGHTING_TEXT_CHARS = 300


@dataclass(frozen=True)
class Sighting:
    """白天看到一次候選詞：`term` 是當時的寫法；`results` 是琇紫查到的前幾筆（{title, url, snippet}），沒查過就空；
    Discord 的 id 存整數（討論串時 `channel_id` 是上層頻道、`thread_id` 是串本身；/askai 的 `message_id` 是那次指令的 id）。"""
    term: str
    origin: str
    seen_on: date
    guild_id: Optional[int] = None
    channel_id: Optional[int] = None
    thread_id: Optional[int] = None
    message_id: Optional[int] = None
    author_id: Optional[int] = None
    quote: str = ""
    query: str = ""
    results: tuple[dict[str, str], ...] = ()


@dataclass(frozen=True)
class Candidate:
    """晚上要查的一個候選：小寫的鍵、看到過的寫法、從哪些來源、幾個人、幾次、最早與最近哪天、最新那筆紀錄的 id
    （查完照它標記），以及最近幾筆紀錄的樣本（`CandidateSample`）。"""
    term_key: str
    spellings: tuple[str, ...]
    origins: tuple[str, ...]
    people: int
    times: int
    first_seen: date
    last_seen: date
    last_id: int
    samples: tuple["CandidateSample", ...] = ()


@dataclass(frozen=True)
class CandidateSample:
    """一筆出現紀錄：哪一則訊息、在哪、誰、哪天，琇紫查過的話她的查詢字與前幾筆結果。引文不放這裡：送出前重讀原文
    （被刪的、私人討論串、排除的頻道要先濾掉）。"""
    id: int
    term: str
    origin: str
    seen_on: date
    guild_id: Optional[int] = None
    channel_id: Optional[int] = None
    thread_id: Optional[int] = None
    message_id: Optional[int] = None
    author_id: Optional[int] = None
    query: str = ""
    results: tuple[dict[str, str], ...] = ()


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


_db_errors = db_errors(KnowledgeStoreError)


class KnowledgeStore(PgStore):
    DDL = _DDL
    SCHEMA = KNOWLEDGE

    # ── 詞 ──
    @_db_errors
    def upsert_term(self, term: str, *, kind: str = "public", source: str = "nightly") -> int:
        """新的詞就建、已經有的（不分大小寫）照舊用那一個：同一個英數詞不會因為大小寫不同建成兩個。回詞的 id。"""
        if source not in SOURCES or kind not in TERM_KINDS:
            raise ValueError(f"不認得的來源或種類：{source}／{kind}")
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
    def candidate_keys(self, *, since: date, mode: str, limit: int, samples: int = 3) -> list[Candidate]:
        """晚上要查的候選（`since` 之後白天收到的出現紀錄，見 `_SQL_CANDIDATE_KEYS` 的排除與先後），每個帶最近
        `samples` 筆紀錄。`mode` 是這一輪的模式：照跑不寫查過的，開寫入之後還會再出現一次。"""
        if mode not in RUN_MODES:
            raise ValueError(f"不認得的模式：{mode}")
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_CANDIDATE_KEYS, {"since": since, "mode": mode, "limit": limit})
            rows = cur.fetchall()
            keys = [str(r[0]) for r in rows]
            found: dict[str, list[CandidateSample]] = {key: [] for key in keys}
            if keys and samples > 0:
                cur.execute(_SQL_CANDIDATE_SAMPLES, (keys, samples))
                for r in cur.fetchall():
                    found[str(r[0])].append(CandidateSample(
                        id=int(r[1]), term=str(r[2]), origin=str(r[3]), query=str(r[4] or ""),
                        results=tuple(dict(item) for item in (r[5] or []) if isinstance(item, dict)),
                        guild_id=r[6], channel_id=r[7], thread_id=r[8], message_id=r[9], author_id=r[10], seen_on=r[11]))
        return [Candidate(term_key=str(r[0]), spellings=tuple(sorted(str(x) for x in (r[1] or []))),
                          origins=tuple(sorted(str(x) for x in (r[2] or []))), people=int(r[3]), times=int(r[4]),
                          first_seen=r[5], last_seen=r[6], last_id=int(r[7]), samples=tuple(found[str(r[0])]))
                for r in rows]

    @_db_errors
    def mark_checked(self, term_keys: list[str], run_id: int, *, up_to_id: int) -> None:
        """這幾個候選在這一輪查過：`up_to_id` 以前的紀錄都標上（之後新收到的照樣會再讓它上來）。"""
        if not term_keys:
            return
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_MARK_CHECKED, (run_id, list(term_keys), up_to_id))

    # ── 詞義與佐證 ──
    @_db_errors
    def add_sense(self, sense: Sense) -> int:
        if sense.status not in SENSE_STATUSES or sense.source not in SOURCES:
            raise ValueError(f"不認得的狀態或來源：{sense.status}／{sense.source}")
        if sense.source == "local" and sense.status == "trusted":
            raise ValueError("本地補寫的草稿不能直接可信：要等 Claude 重查")
        if sense.status == "trusted" and sense.source != "manual":
            raise ValueError("夜間的詞義不能直接寫成可信：用 write_sense 先寫待確認再升，升級時間才記得上")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_SENSE, tuple(getattr(sense, column) for column in _SENSE_COLUMNS))
            return int(cur.fetchone()[0])

    @_db_errors
    def write_sense(self, sense: Sense, evidence: list[Evidence], *, promote: bool) -> int:
        """夜間寫一個詞義：同一個交易裡寫成待確認、寫佐證（`Evidence.sense_id` 不用填）、`promote` 時再升可信
        （照升級那條改，升級時間才記得上、主控台看得到）。回詞義的 id。"""
        if sense.status != "pending" or sense.source not in ("nightly", "local"):
            raise ValueError("夜間寫的詞義一律先寫成待確認")
        if promote and sense.source == "local":
            raise ValueError("本地補寫的草稿不能直接可信：要等 Claude 重查")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_SENSE, tuple(getattr(sense, column) for column in _SENSE_COLUMNS))
            sense_id = int(cur.fetchone()[0])
            for item in evidence:
                cur.execute(_SQL_ADD_EVIDENCE, (sense_id, item.url, item.message_id, item.quote, item.page_date,
                                                item.verified, item.verify_note))
            if promote:
                cur.execute(_SQL_SENSE_STATUS, ("trusted", "trusted", "trusted", sense_id, sense.source))
        return sense_id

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
        if actor == "local" and status == "trusted":
            raise ValueError("本地補寫不能把詞義升成可信：要等 Claude 重查")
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
    def start_run(self, kind: str, *, mode: str) -> int:
        if kind not in RUN_KINDS or mode not in RUN_MODES:
            raise ValueError(f"不認得的種類或模式：{kind}／{mode}")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_START_RUN, (kind, mode))
            return int(cur.fetchone()[0])

    @_db_errors
    def progress_run(self, run_id: int, **fields: Any) -> None:
        """跑到一半記進度（做完一批記一次），不記結束時間；欄位同 `finish_run`。"""
        self._update_run(run_id, fields, finished=False)

    @_db_errors
    def finish_run(self, run_id: int, **fields: Any) -> None:
        fields.setdefault("status", "done")
        self._update_run(run_id, fields, finished=True)

    def _update_run(self, run_id: int, fields: dict[str, Any], *, finished: bool) -> None:
        import json

        unknown = set(fields) - _RUN_FIELDS
        if unknown:
            raise ValueError(f"knowledge.runs 沒有這些欄位：{sorted(unknown)}")
        if "status" in fields and fields["status"] not in RUN_STATUSES:
            raise ValueError(f"不認得的執行狀態：{fields['status']}")
        if not fields and not finished:
            return
        self._ensure_tables()
        columns = sorted(fields)
        assignments = ", ".join(f"{c} = %s::jsonb" if c == "detail" else f"{c} = %s" for c in columns)
        values = [json.dumps(fields[c], ensure_ascii=False, default=str) if c == "detail" else fields[c] for c in columns]
        sql = _SQL_UPDATE_RUN.format(assignments=assignments or "status = status",
                                     finished=", finished_at = now()" if finished else "")
        with self._cursor(commit=True) as cur:
            cur.execute(sql, (*values, run_id))

    @_db_errors
    def last_runs(self) -> dict[str, dict[str, Any]]:
        """每種（早上、晚上）各最近一輪：種類 → 那一輪（狀態面板；不分種類的話早上那輪會蓋掉晚上的失敗）。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_LAST_RUNS)
            return {str(row[1]): dict(zip(_RUN_COLUMNS, row)) for row in cur.fetchall()}

    @_db_errors
    def runs_since(self, since: datetime, *, kinds: tuple[str, ...] = RUN_KINDS) -> list[dict[str, Any]]:
        """這個時間以後開始的幾輪（舊到新）：面板與「照跑不寫跑了幾晚」用。花了多少錢以用量帳為準，不拿這裡的加總擋。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_RUNS_SINCE, (since, list(kinds)))
            return [dict(zip(_RUN_COLUMNS, row)) for row in cur.fetchall()]

    @_db_errors
    def fail_stale_runs(self, note: str) -> list[int]:
        """還標著跑中的幾輪改成失敗（bot 重啟時：那一輪的行程已經不在了）。回改了哪幾輪。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_FAIL_STALE, (note,))
            return [int(row[0]) for row in cur.fetchall()]

    @_db_errors
    def add_sightings(self, sightings: list[Sighting]) -> int:
        """寫進候選；同一個來源、同一則訊息、同一個詞（不分大小寫）已經記過的不另記，只在那列沒有查詢字、這次有時補上查詢字
        與前幾筆。回新寫進幾筆（補的不算）。"""
        import json

        rows = []
        for item in sightings:
            if item.origin not in SIGHTING_ORIGINS:
                raise ValueError(f"不認得的候選來源：{item.origin}")
            term = item.term.strip()
            if not term:
                continue
            rows.append((term, term.lower(), item.origin, item.query[:SIGHTING_TEXT_CHARS],
                         json.dumps([dict(r) for r in item.results], ensure_ascii=False), item.quote[:SIGHTING_TEXT_CHARS],
                         item.guild_id, item.channel_id, item.thread_id, item.message_id, item.author_id, item.seen_on))
        if not rows:
            return 0
        self._ensure_tables()
        written = 0
        with self._cursor(commit=True) as cur:
            for row in rows:
                cur.execute(_SQL_ADD_SIGHTING, row)
                inserted = cur.fetchone()
                written += 1 if inserted and inserted[0] else 0
        return written

    @_db_errors
    def sense_counts(self) -> dict[str, int]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_SENSE_COUNTS)
            return {str(status): int(count) for status, count in cur.fetchall()}

