"""夜間資料庫（新聞、名詞、梗）的八張表與存取：詞、別名、詞義、佐證、事件、人物、執行紀錄，以及白天收到的候選。

架構定位：服務層（`llm.storage.knowledge_store`）。依賴 `utils.pg_store`（pgvector 那個 Postgres 的連線、建表、例外）；
  八張表在分區 `knowledge`（`knowledge.terms`、`aliases`、`senses`、`evidence`、`events`、`entities`、`runs`、
  `sightings`）；
  不 import discord。上層：`llm.ambient.ambient_knowledge`（白天收候選、早晚兩輪組工作包與寫回、本地補寫、到期重查與熱度、
  排程、發布、比對）、`commands.personality_commands.PersonalityCommands`（主控台的本週新升的、照跑不寫會升的、退回）、
  `commands.admin_status`（狀態面板重測：各種最近一輪、照跑不寫幾晚、近 7 晚花費、各狀態數量）。

介面：
- 資料：`Term`（詞：種類、要不要完整比對、來源、狀態）、`Sense`（詞義：原意、群裡的用法、類別、狀態、日期、誰寫的、熱度）、
  `Evidence`（佐證：網址或訊息、引文、核對結果與怎麼核對的、照搜尋摘要核對時那段摘要）、`Event`（事件）、`Entity`（人物或
  組織）、`Published`（發布給白天比對用的一條：詞、別名、詞義、日期）。
- `KnowledgeStore(db=)`，都是同步的，呼叫端丟執行緒：
  - 詞：`upsert_term(term, kind=, source=)` → 詞的 id（不分大小寫；手寫的詞夜間不改）、`add_alias(term_id, alias, kind=)`
    （跟詞本身或已有的別名只差大小寫的不寫）、
    `find_term(text)`（照詞或別名找，不分大小寫）、`set_full_match(term_id, on)`。
  - 詞義：`add_sense(sense)` → id（直接寫成可信只有群主手寫的可以）、`write_sense(sense, evidence, promote=)` → id（夜間：
    同一個交易裡寫待確認、寫佐證，`promote` 時照升級那條改可信）、`add_evidence(evidence)`、
    `set_sense_status(sense_id, status, actor=)`（退回、退役、升級都只改狀態、不刪列；手寫的詞義夜間不改；本地補寫不能升）、
    `trusted_published()`（白天比對用：可信詞義連同詞與別名）、`promoted_since(since)`（主控台：這段時間新升的）。
  - 事件與人物：`add_event(event)` → id、`events_between(start, end)`（/askai 的時間軸）、`upsert_entity(name, aliases)` → id、
    `entities()`（全部人物與別名，白天比對用）、`events_for_entities(ids, limit=)`（這些人最近的事件，新到舊）、
    `find_events_by_sources(urls, since=)`（早上併同一件事：這段時間內來源網址有重疊的事件）、
    `add_event_sources(event_id, urls, entity_ids=)`（併進去的來源與人物）。
  - 本地補寫的草稿：`pending_drafts(limit=)` → `Draft`（還待確認的本地草稿，晚上交給線上模型重查）、
    `confirm_draft(sense_id, sense, evidence, promote=)`（重查後改寫那一條、寫佐證，通過就升可信）、
    `retire_draft(sense_id)`（重查沒過就退役）。兩者都只改還在待確認的本地草稿。
  - 到期與熱度：`senses_due(ttl_days, default_days=, now=, limit=, retry_days=, hot_people=, hot_days=, steady=)` → `DueSense`
    （夜間寫的可信詞義、照類別的天數到期要重查；熱門的提早（`steady` 的類別不提早）、已經結束的不排、重查沒過的隔幾天）、
    `senses_asked_about(categories, now=, retry_days=, after_days=, origins=, rows=)` → `DueSense`（這幾個類別裡上次驗證或
    重查之後白天有人問過的，`questions` 附那幾筆候選紀錄：最多 `rows` 筆，一般訊息的問句在前）、`mark_rechecked(sense_id)`
    （重查沒過：詞義不動、記下重查過了）、`refresh_sense(sense_id, evidence)`（意思沒變，仍可信才更新驗證時間和補佐證）、
    `supersede_sense(old_id, sense, evidence, ends_on=)` → 新詞義的 id 或 None（意思變了：
    舊的記結束日、還是可信，新的照升級那條寫，同一個交易）、`refresh_heat(since=, events_since=, guild_id=, readable=,
    timeout_seconds=)`（詞義的熱度＝這段時間一般聊天裡講到的人數，事件的＝候選紀錄裡講到的人數）。
  - 候選：`add_sightings(sightings)` → 新寫進幾筆（`Sighting`：白天看到一次候選詞一列；同一個來源、同一則訊息、同一個詞
    只記一次，那列沒有查詢字時補上後來那筆的查詢字與前幾筆）；`candidate_keys(since=, mode=, limit=, now=, not_worth_days=,
    not_found_days=, samples=)` → `Candidate`（晚上要查的：照幾個人、幾次、最近哪天排，排除已有結論的、還有本地草稿等重查的、
    同一種模式或寫入模式查過之後沒有新紀錄的，以及最近一次判定不用寫、查不到而還在各自天數內的，各帶最近幾筆紀錄
    `CandidateSample`）；`samples_for(keys, limit=)`（這幾個詞最近幾筆紀錄）、`samples_by_ids(sample_ids)`（比對時取同一批紀錄）；
    `mark_checked(keys, run_id, up_to_id=, outcome=)`（結果是 `CHECK_OUTCOMES` 之一，跟查過的那一輪記在同一列）。
  - 執行紀錄：`start_run(kind, mode=)` → id（種類 `RUN_KINDS`、模式 `RUN_MODES`）、`progress_run(run_id, **欄位)`（做完一批
    記進度）、`finish_run(run_id, status=, **欄位)`（狀態只收 `RUN_STATUSES`；`detail` 存成 JSON）、`last_runs()`（早上、晚上、
    本地各最近一輪，狀態面板）、`runs_since(since, kinds=, detail=)`（`detail=True` 連 JSON 一起回）、
    `comparison_runs()`（已完成的同題試跑，附模型與結果）、
    `count_runs(kind, mode=, status=, min_checked=)`（照跑不寫做完幾晚）、`fail_stale_runs(note)`（重啟時跑中的改成失敗）。
  - `sense_counts()`：各狀態的詞義數（狀態面板）。
- 常數：`SENSE_STATUSES`、`SOURCES`、`RUN_STATUSES`、`RUN_KINDS`、`RUN_MODES`、`TERM_KINDS`、`SIGHTING_ORIGINS`、`ASKED_ORIGINS`、
  `CHECK_OUTCOMES`；
  `KnowledgeStoreError`：連不上資料庫、SQL 出錯。

規則：
- 只增不刪：退役、退回、過期都只改狀態（群裡隔幾個月又講起來還撈得到、附日期）；意思變了也不退役舊的那條，只記結束日。
  之後加欄位要另寫 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`（`senses.rechecked_at`、`sightings.checked_outcome`、
  `evidence.checked_via`、`evidence.snippet` 是這樣加的；`runs.mode`、`runs.detail`、`sightings.checked_run` 是正式庫還沒建
  這些表時直接加進建表語句的）。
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
from typing import Any, Iterable, Optional

from sys_settings.pgvector_settings import KNOWLEDGE
from utils.pg_store import PgStore, db_errors

logger = logging.getLogger(__name__)

#: 詞義的狀態：待確認（候選或草稿）→ 可信（驗證通過）；退回（群主不要）、退役（不再用）都不刪
SENSE_STATUSES = ("pending", "trusted", "reverted", "retired")
#: 誰寫的：夜間（Hermes 經 Claude）、本地補寫、群主手寫
SOURCES = ("nightly", "local", "manual")
#: 一輪的狀態：跑中、做完、失敗（狀態面板照這個標燈號，別的字面板認不得）
RUN_STATUSES = ("running", "done", "failed")
#: 一輪是哪一種：早上收新聞、晚上比對群聊、本地補寫或同題試跑（狀態面板照這三種各列一行）
RUN_KINDS = ("morning", "evening", "local")
#: 一輪照什麼模式跑：照跑不寫（只記執行紀錄）、寫入（查證通過的升可信）；跟開關 `knowledge_mode` 的值一樣
RUN_MODES = ("dry_run", "on")
#: 詞的種類：公開名詞、群內用語、兩者都有
TERM_KINDS = ("public", "group", "both")
#: 候選從哪來：訊息裡問「X 是什麼」、/askai 問、插話時琇紫查過、人格 agent 算出來的群內流行語
SIGHTING_ORIGINS = ("asked", "askai", "lookup", "slang")
#: 群友問過「X 是誰／是什麼」的那兩種（/askai 的另外也記這題查過的詞，哪幾筆是問句由呼叫端照原句判斷）
ASKED_ORIGINS = ("asked", "askai")
#: 晚上查過一個候選的結果：寫了（照跑不寫時是會升）、判定不用寫（一般詞、大家都知道的、指某位群友）、查不到或佐證沒過。
#: 後兩種在各自的天數內不再當候選（`candidate_keys`）
CHECK_OUTCOMES = ("written", "not_worth", "not_found")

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
ALTER TABLE knowledge.senses ADD COLUMN IF NOT EXISTS rechecked_at TIMESTAMPTZ;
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
ALTER TABLE knowledge.evidence ADD COLUMN IF NOT EXISTS checked_via TEXT NOT NULL DEFAULT '';
ALTER TABLE knowledge.evidence ADD COLUMN IF NOT EXISTS snippet TEXT NOT NULL DEFAULT '';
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
ALTER TABLE knowledge.sightings ADD COLUMN IF NOT EXISTS checked_outcome TEXT;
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
# 別名：跟詞本身或這個詞已有的別名只差大小寫就不寫（白天比對不分大小寫，多存一份只會被當成另一種寫法）
_SQL_ADD_ALIAS = """
INSERT INTO knowledge.aliases (term_id, alias, kind)
SELECT %(term_id)s, %(alias)s, %(kind)s
WHERE NOT EXISTS (SELECT 1 FROM knowledge.terms WHERE id = %(term_id)s AND lower(term) = lower(%(alias)s))
  AND NOT EXISTS (SELECT 1 FROM knowledge.aliases WHERE term_id = %(term_id)s AND lower(alias) = lower(%(alias)s))
ON CONFLICT (term_id, alias) DO NOTHING
"""
_TERM_COLUMNS = "t.id, t.term, t.kind, t.full_match, t.source"
_SQL_FIND_TERM = (f"SELECT DISTINCT {_TERM_COLUMNS} FROM knowledge.terms t LEFT JOIN knowledge.aliases a ON a.term_id = t.id"
                  " WHERE lower(t.term) = lower(%s) OR lower(a.alias) = lower(%s) ORDER BY t.id LIMIT 1")
_SQL_FULL_MATCH = "UPDATE knowledge.terms SET full_match = %s, updated_at = now() WHERE id = %s"
# 晚上要查的候選：這段時間的出現紀錄照小寫的寫法歸在一起，排除已經有結論的（有可信或被退回的詞義、群主手寫的詞，
# 詞與別名都比小寫），也排除查過、之後沒有新紀錄的（最新那筆被那一輪標過）：同一種模式查過的、或寫入模式查過的
# （照跑不寫查過的開寫入後再查一次；寫入模式查過的不用照跑不寫再查，不然開關切來切去會一直重查、重複花錢）。
# 照幾個人、幾次、最近哪天排。有本地草稿等重查的詞不在這裡（晚上照 `pending_drafts` 另外交出去）。
# 最近一次查的結果是「不用寫」（`not_worth`）或「查不到、沒過」（`not_found`）的，在各自的天數內有新紀錄也不再上來：
# 「笑死」這種每天都有人講、每次都卡在同一個地方的詞，不然每晚重查。標記時整個詞的舊紀錄都改成這一輪，所以任一列就是最近一次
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
  WHERE c.id = r.last_id AND ru.kind = 'evening' AND (ru.mode = %(mode)s OR ru.mode = 'on')
)
AND NOT EXISTS (
  SELECT 1 FROM knowledge.sightings c JOIN knowledge.runs ru ON ru.id = c.checked_run
  WHERE c.term_key = r.term_key AND ru.kind = 'evening' AND (ru.mode = %(mode)s OR ru.mode = 'on')
    AND ((c.checked_outcome = 'not_worth' AND ru.started_at >= %(now)s - make_interval(days => %(not_worth_days)s))
      OR (c.checked_outcome = 'not_found' AND ru.started_at >= %(now)s - make_interval(days => %(not_found_days)s))))
AND NOT EXISTS (
  SELECT 1 FROM knowledge.terms t LEFT JOIN knowledge.aliases a ON a.term_id = t.id
  JOIN knowledge.senses se ON se.term_id = t.id AND se.status = 'pending' AND se.source = 'local'
  WHERE lower(t.term) = r.term_key OR lower(a.alias) = r.term_key)
ORDER BY r.people DESC, r.times DESC, r.last_seen DESC, r.term_key
LIMIT %(limit)s
"""
# 一般查證取最近幾筆，同題試跑取當時那幾筆。兩者送出前都要重讀原始訊息。
_SAMPLE_COLUMNS = ("term_key, id, term, origin, query, results, guild_id, channel_id, thread_id, message_id,"
                   " author_id, seen_on, quote")
_SQL_CANDIDATE_SAMPLES = f"""
SELECT {_SAMPLE_COLUMNS}
FROM (SELECT *, row_number() OVER (PARTITION BY term_key ORDER BY id DESC) AS rank
      FROM knowledge.sightings WHERE term_key = ANY(%s)) ranked
WHERE rank <= %s ORDER BY term_key, id DESC
"""
_SQL_SAMPLES_BY_IDS = f"SELECT {_SAMPLE_COLUMNS} FROM knowledge.sightings WHERE id = ANY(%s) ORDER BY term_key, id DESC"
_SQL_MARK_CHECKED = ("UPDATE knowledge.sightings SET checked_run = %s, checked_outcome = %s"
                     " WHERE term_key = ANY(%s) AND id <= %s")
_SENSE_COLUMNS = ("term_id", "meaning", "group_usage", "category", "status", "source", "author", "first_seen",
                  "event_date", "active_from", "active_to", "event_id", "heat")
_SQL_ADD_SENSE = (f"INSERT INTO knowledge.senses ({', '.join(_SENSE_COLUMNS)}) VALUES ({', '.join(['%s'] * len(_SENSE_COLUMNS))})"
                  " RETURNING id")
_EVIDENCE_COLUMNS = ("sense_id", "url", "message_id", "quote", "page_date", "verified", "verify_note", "checked_via",
                     "snippet")
_SQL_ADD_EVIDENCE = (f"INSERT INTO knowledge.evidence ({', '.join(_EVIDENCE_COLUMNS)})"
                     f" VALUES ({', '.join(['%s'] * len(_EVIDENCE_COLUMNS))}) RETURNING id")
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
# 早上併同一件事：這段時間內來源網址有一個重疊的事件（`sources` 是網址字串的 JSON 陣列）
_SQL_EVENTS_BY_SOURCES = ("SELECT id, event_date, title, summary, category, entity_ids, sources, heat FROM knowledge.events"
                          " WHERE event_date >= %s AND sources ?| %s::text[] ORDER BY event_date DESC, id DESC")
_SQL_ADD_EVENT_SOURCES = ("UPDATE knowledge.events SET"
                          " sources = (SELECT COALESCE(jsonb_agg(DISTINCT x), '[]'::jsonb)"
                          "            FROM jsonb_array_elements(sources || %s::jsonb) AS x),"
                          " entity_ids = ARRAY(SELECT DISTINCT unnest(entity_ids || %s::bigint[]))"
                          " WHERE id = %s")
# 還待確認的本地草稿（晚上交給線上模型重查），連同詞、別名、那個詞最新一筆候選紀錄的 id（查完照它標記）
_SQL_PENDING_DRAFTS = """
SELECT s.id, t.id, t.term, t.kind, s.meaning, s.group_usage, s.category, s.first_seen,
       COALESCE(array_agg(DISTINCT a.alias) FILTER (WHERE a.alias IS NOT NULL), '{}'),
       (SELECT max(si.id) FROM knowledge.sightings si WHERE si.term_key = lower(t.term))
FROM knowledge.senses s JOIN knowledge.terms t ON t.id = s.term_id
LEFT JOIN knowledge.aliases a ON a.term_id = t.id
WHERE s.status = 'pending' AND s.source = 'local'
GROUP BY s.id, t.id ORDER BY s.id LIMIT %s
"""
# 重查期間群主可能已經處理過草稿，改寫和退役都要在更新當下核對。
_PENDING_LOCAL = " WHERE id = %s AND status = 'pending' AND source = 'local'"
_SQL_CONFIRM_DRAFT = ("UPDATE knowledge.senses SET meaning = %s, group_usage = %s, category = %s, author = %s,"
                      " first_seen = %s, event_date = %s, active_from = %s, active_to = %s, event_id = %s,"
                      " source = 'nightly', updated_at = now()" + _PENDING_LOCAL)
_SQL_RETIRE_DRAFT = "UPDATE knowledge.senses SET status = 'retired', updated_at = now()" + _PENDING_LOCAL
# 到期要重查的：夜間寫的可信詞義（手寫的不重查），上次驗證早於那個類別的天數（熱門的取類別天數與 `hot_days` 小的那個，
# `steady` 的類別不照熱度提早）；已經結束的（`active_to` 在今天以前：被新意思取代的舊意思、過了期間的活動）是歷史，不重查；
# 重查沒過的隔 `retry_days` 天才再排。從最久沒驗證的開始
_SQL_SENSES_DUE = """
SELECT s.id, t.id, t.term, t.kind, s.meaning, s.group_usage, s.category, s.verified_at,
       COALESCE(array_agg(DISTINCT a.alias) FILTER (WHERE a.alias IS NOT NULL), '{}')
FROM knowledge.senses s JOIN knowledge.terms t ON t.id = s.term_id
LEFT JOIN knowledge.aliases a ON a.term_id = t.id
WHERE s.status = 'trusted' AND s.source <> 'manual'
  AND (s.active_to IS NULL OR s.active_to >= %(today)s)
  AND (s.rechecked_at IS NULL OR s.rechecked_at < %(now)s - make_interval(days => %(retry_days)s))
  AND COALESCE(s.verified_at, s.created_at) < %(now)s - make_interval(days => CASE
        WHEN s.heat >= %(hot_people)s AND NOT s.category = ANY(%(steady)s)
          THEN LEAST(COALESCE((%(ttl)s::jsonb ->> s.category)::int, %(default_days)s), %(hot_days)s)
        ELSE COALESCE((%(ttl)s::jsonb ->> s.category)::int, %(default_days)s) END)
GROUP BY s.id, t.id ORDER BY COALESCE(s.verified_at, s.created_at), s.id LIMIT %(limit)s
"""
# 群友問過的：這幾個類別（`categories`）的可信夜間詞義，上次驗證或重查（取晚的；都沒有用建立時間）之後白天有人問過
# 這個詞或別名（來源 `origins` 的候選紀錄），而且離上次驗證或重查已經 `after_days` 天。結束了的、重查沒過還在 `retry_days`
# 天內的跟到期那句一樣不排。每條附上那幾筆紀錄（最多 `rows` 筆：一般訊息的問句在前、再照新到舊），哪幾筆真的在問這個詞
# 由呼叫端判斷。一般訊息的問句排前面：/askai 的紀錄也記「這題查過的詞」，多了會把更早的真問句擠出這幾筆
_SQL_SENSES_ASKED = """
WITH checked AS (
  SELECT s.id, s.term_id, COALESCE(GREATEST(s.verified_at, s.rechecked_at), s.created_at) AS at
  FROM knowledge.senses s
  WHERE s.status = 'trusted' AND s.source <> 'manual' AND s.category = ANY(%(categories)s)
    AND (s.active_to IS NULL OR s.active_to >= %(today)s)
    AND (s.rechecked_at IS NULL OR s.rechecked_at < %(now)s - make_interval(days => %(retry_days)s))
    AND COALESCE(GREATEST(s.verified_at, s.rechecked_at), s.created_at) < %(now)s - make_interval(days => %(after_days)s)
),
asked AS (
  SELECT c.id AS sense_id,
         jsonb_agg(jsonb_build_array(q.origin, q.term, q.quote) ORDER BY (q.origin = 'asked') DESC, q.id DESC) AS questions
  FROM checked c JOIN knowledge.terms t ON t.id = c.term_id
  CROSS JOIN LATERAL (
    SELECT si.id, si.origin, si.term, si.quote FROM knowledge.sightings si
    WHERE si.origin = ANY(%(origins)s) AND si.created_at > c.at
      AND (si.term_key = lower(t.term)
           OR si.term_key IN (SELECT lower(a.alias) FROM knowledge.aliases a WHERE a.term_id = t.id))
    ORDER BY (si.origin = 'asked') DESC, si.id DESC LIMIT %(rows)s
  ) q
  GROUP BY c.id
)
SELECT s.id, t.id, t.term, t.kind, s.meaning, s.group_usage, s.category, s.verified_at,
       COALESCE(array_agg(DISTINCT a.alias) FILTER (WHERE a.alias IS NOT NULL), '{}'), q.questions
FROM asked q JOIN knowledge.senses s ON s.id = q.sense_id JOIN knowledge.terms t ON t.id = s.term_id
LEFT JOIN knowledge.aliases a ON a.term_id = t.id
GROUP BY s.id, t.id, q.questions ORDER BY COALESCE(s.verified_at, s.created_at), s.id
"""
# 到期重查沒過（查不到、拿不準、佐證沒過）：詞義不動，只記這次重查過了
_SQL_MARK_RECHECKED = ("UPDATE knowledge.senses SET rechecked_at = now(), updated_at = now()"
                       " WHERE id = %s AND source <> 'manual'")
# 已被退回或手寫的詞義不能因為重查又被發布。意思沒變只刷新驗證時間，有變則記結束日留作歷史。
_TRUSTED_NON_MANUAL = " WHERE id = %s AND status = 'trusted' AND source <> 'manual'"
_SQL_REFRESH_SENSE = "UPDATE knowledge.senses SET verified_at = now(), updated_at = now()" + _TRUSTED_NON_MANUAL
_SQL_END_SENSE = "UPDATE knowledge.senses SET active_to = %s, updated_at = now()" + _TRUSTED_NON_MANUAL
# 詞義的熱度＝這段時間一般聊天（原始訊息表）裡講到這個詞或別名的人數：只算主伺服器、讀得到的頻道（`readable`：頻道或
# 討論串本身的 id，呼叫端照夜間不讀的清單算好）、沒被刪的。英數的寫法前後要是字界（不然「TES」連 test 都算），其他照
# 子字串。先用 strpos 篩，只有篩到的才跑正規式；一句掃完這段時間的訊息，不是一個詞一句
_SQL_SENSE_HEAT = r"""
WITH words AS (
  SELECT DISTINCT se.id AS sense_id, lower(w.word) AS word,
         CASE WHEN w.word ~ '^[ -~]+$'
              THEN '(^|[^a-z0-9])' || regexp_replace(lower(w.word), '([^a-z0-9 ])', '\\\1', 'g') || '($|[^a-z0-9])'
         END AS pattern
  FROM knowledge.senses se JOIN knowledge.terms t ON t.id = se.term_id
  CROSS JOIN LATERAL (SELECT t.term UNION SELECT a.alias FROM knowledge.aliases a WHERE a.term_id = t.id) AS w(word)
  WHERE se.status = 'trusted' AND w.word <> ''
),
said AS (
  SELECT m.author_id, lower(m.content) AS content FROM discord_messages_raw m
  WHERE m.created_at >= %(since)s AND m.guild_id = %(guild_id)s AND NOT COALESCE(m.is_deleted, false) AND m.content <> ''
    AND COALESCE(m.thread_id, m.channel_id) = ANY(%(readable)s)
),
people AS (
  SELECT w.sense_id, count(DISTINCT s.author_id) AS people
  FROM words w JOIN said s ON strpos(s.content, w.word) > 0 AND (w.pattern IS NULL OR s.content ~ w.pattern)
  GROUP BY w.sense_id
)
UPDATE knowledge.senses s SET heat = h.people
FROM (SELECT x.id, COALESCE(p.people, 0) AS people FROM knowledge.senses x LEFT JOIN people p ON p.sense_id = x.id
      WHERE x.status = 'trusted') h
WHERE s.id = h.id AND s.heat IS DISTINCT FROM h.people::double precision
"""
# 事件的熱度＝這段時間候選紀錄裡講到的人數：它的人物（名字、別名）或連到它的可信詞
_SQL_EVENT_HEAT = """
UPDATE knowledge.events e SET heat = h.people
FROM (
  SELECT ev.id, count(DISTINCT si.author_id) AS people
  FROM knowledge.events ev
  LEFT JOIN LATERAL (
    SELECT lower(en.name) AS k FROM knowledge.entities en WHERE en.id = ANY(ev.entity_ids)
    UNION SELECT lower(x) FROM knowledge.entities en, unnest(en.aliases) AS x WHERE en.id = ANY(ev.entity_ids)
    UNION SELECT lower(t.term) FROM knowledge.senses se JOIN knowledge.terms t ON t.id = se.term_id
          WHERE se.event_id = ev.id AND se.status = 'trusted'
  ) keys ON TRUE
  LEFT JOIN knowledge.sightings si ON si.seen_on >= %(since)s AND si.term_key = keys.k
  WHERE ev.event_date >= %(events_since)s
  GROUP BY ev.id
) h
WHERE e.id = h.id AND e.heat IS DISTINCT FROM h.people::double precision
"""
_SQL_COUNT_RUNS = "SELECT count(*) FROM knowledge.runs WHERE kind = %s AND mode = %s AND status = %s AND checked >= %s"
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
_SQL_RUNS_SINCE = "SELECT {columns} FROM knowledge.runs WHERE started_at >= %s AND kind = ANY(%s) ORDER BY id"
_SQL_COMPARISON_RUNS = ("SELECT {columns} FROM knowledge.runs WHERE kind = 'local' AND mode = 'dry_run'"
                        " AND status = 'done' AND detail->>'reason' = 'compare' ORDER BY id")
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
    """一筆出現紀錄：哪一則訊息、在哪、誰、哪天，琇紫查過的話她的查詢字與前幾筆結果。`quote` 是收的當下的原文：一般訊息
    送出前一律重讀原始訊息表（被刪的、改過的、私人討論串、排除的頻道要先濾掉），只有 /askai 的問句（原始表沒有）用它。"""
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
    quote: str = ""


@dataclass(frozen=True)
class Draft:
    """一條還待確認的本地草稿：詞義與它的詞、別名，加上那個詞最新一筆候選紀錄的 id（重查完照它標記；沒有紀錄是 None）。"""
    sense_id: int
    term_id: int
    term: str
    kind: str
    meaning: str
    group_usage: str
    category: str
    first_seen: Optional[date] = None
    aliases: tuple[str, ...] = ()
    last_id: Optional[int] = None


@dataclass(frozen=True)
class DueSense:
    """一條到期要重查的可信詞義（夜間寫的）。`questions`：照「群友問過」排進來的（`senses_asked_about`）才有，上次驗證之後
    問過這個詞的候選紀錄（來源、寫法、原句）。"""
    sense_id: int
    term_id: int
    term: str
    kind: str
    meaning: str
    group_usage: str
    category: str
    verified_at: Optional[datetime] = None
    aliases: tuple[str, ...] = ()
    questions: tuple[tuple[str, str, str], ...] = ()


def _due_sense(r, **extra) -> DueSense:
    return DueSense(sense_id=int(r[0]), term_id=int(r[1]), term=str(r[2]), kind=str(r[3]), meaning=str(r[4]),
                    group_usage=str(r[5]), category=str(r[6]), verified_at=r[7],
                    aliases=tuple(sorted(str(a) for a in (r[8] or []))), **extra)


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
    """一則佐證：網頁（`url`）或群友訊息（`message_id`）。`checked_via` 是怎麼核對的（讀了整頁 `page`、頁面讀不到改用搜尋
    摘要 `snippet`、群友訊息 `message`；舊的列是空的），照摘要核對的 `snippet` 存當時那段摘要（之後搜尋結果會變）。"""
    sense_id: int
    quote: str
    url: Optional[str] = None
    message_id: Optional[int] = None
    page_date: Optional[date] = None
    verified: bool = False
    verify_note: str = ""
    checked_via: str = ""
    snippet: str = ""


def _set_sense_status(cur, sense_id: int, status: str, *, actor: str) -> None:
    cur.execute(_SQL_SENSE_STATUS, (status, status, status, sense_id, actor))


def _save_evidence(cur, sense_id: int, evidence: Iterable[Evidence], *, promote: bool = False) -> None:
    """用同一筆交易的詞義編號寫佐證。夜間通過驗證的最後才升級，讓主控台能讀到升級時間。"""
    for item in evidence:
        row = tuple(sense_id if column == "sense_id" else getattr(item, column) for column in _EVIDENCE_COLUMNS)
        cur.execute(_SQL_ADD_EVIDENCE, row)
    if promote:
        _set_sense_status(cur, sense_id, "trusted", actor="nightly")


def _insert_sense(cur, sense: Sense, evidence: Iterable[Evidence] = (), *, promote: bool = False) -> int:
    cur.execute(_SQL_ADD_SENSE, tuple(getattr(sense, column) for column in _SENSE_COLUMNS))
    sense_id = int(cur.fetchone()[0])
    _save_evidence(cur, sense_id, evidence, promote=promote)
    return sense_id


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
        """加一個別名；跟詞本身或已有的別名只差大小寫的不寫。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_ALIAS, {"term_id": term_id, "alias": alias, "kind": kind})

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
    def candidate_keys(self, *, since: date, mode: str, limit: int, now: datetime, not_worth_days: int,
                       not_found_days: int, samples: int = 3) -> list[Candidate]:
        """晚上要查的候選（`since` 之後白天收到的出現紀錄，見 `_SQL_CANDIDATE_KEYS` 的排除與先後），每個帶最近
        `samples` 筆紀錄。`mode` 是這一輪的模式：照跑不寫查過的，開寫入之後還會再出現一次。最近一次查的結果是不用寫的，
        `now` 往前 `not_worth_days` 天內不再出現；查不到、佐證沒過的是 `not_found_days` 天；過了之後還要有新紀錄才出現。"""
        if mode not in RUN_MODES:
            raise ValueError(f"不認得的模式：{mode}")
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_CANDIDATE_KEYS, {"since": since, "mode": mode, "limit": limit, "now": now,
                                              "not_worth_days": int(not_worth_days), "not_found_days": int(not_found_days)})
            rows = cur.fetchall()
            keys = [str(r[0]) for r in rows]
            found = self._samples(cur, keys, samples)
        return [Candidate(term_key=str(r[0]), spellings=tuple(sorted(str(x) for x in (r[1] or []))),
                          origins=tuple(sorted(str(x) for x in (r[2] or []))), people=int(r[3]), times=int(r[4]),
                          first_seen=r[5], last_seen=r[6], last_id=int(r[7]), samples=tuple(found[str(r[0])]))
                for r in rows]

    @staticmethod
    def _sample_rows(rows: Iterable[tuple], keys: Iterable[str] = ()) -> dict[str, list[CandidateSample]]:
        found: dict[str, list[CandidateSample]] = {key: [] for key in keys}
        for r in rows:
            found.setdefault(str(r[0]), []).append(CandidateSample(
                id=int(r[1]), term=str(r[2]), origin=str(r[3]), query=str(r[4] or ""),
                results=tuple(dict(item) for item in (r[5] or []) if isinstance(item, dict)),
                guild_id=r[6], channel_id=r[7], thread_id=r[8], message_id=r[9], author_id=r[10], seen_on=r[11],
                quote=str(r[12] or "")))
        return found

    @classmethod
    def _samples(cls, cur, keys: list[str], limit: int) -> dict[str, list[CandidateSample]]:
        if not keys or limit <= 0:
            return cls._sample_rows((), keys)
        cur.execute(_SQL_CANDIDATE_SAMPLES, (keys, limit))
        return cls._sample_rows(cur.fetchall(), keys)

    @_db_errors
    def samples_for(self, term_keys: list[str], *, limit: int = 3) -> dict[str, list[CandidateSample]]:
        """這幾個詞（小寫的鍵）最近 `limit` 筆候選紀錄（本地草稿、到期重查的詞送出前要附上下文）。"""
        keys = [str(key) for key in dict.fromkeys(term_keys) if key]
        if not keys:
            return {}
        self._ensure_tables()
        with self._cursor() as cur:
            return self._samples(cur, keys, limit)

    @_db_errors
    def samples_by_ids(self, sample_ids: list[int]) -> dict[str, list[CandidateSample]]:
        """只取指定的出現紀錄，避免比對時混入線上查證後才收到的訊息。"""
        if not sample_ids:
            return {}
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_SAMPLES_BY_IDS, (sample_ids,))
            return self._sample_rows(cur.fetchall())

    @_db_errors
    def mark_checked(self, term_keys: list[str], run_id: int, *, up_to_id: int, outcome: str) -> None:
        """這幾個候選在這一輪查過、結果是 `outcome`（`CHECK_OUTCOMES`）：`up_to_id` 以前的紀錄都標上（之後新收到的照樣
        會再讓它上來，判定不用寫、查不到的要先過了各自的天數）。"""
        if outcome not in CHECK_OUTCOMES:
            raise ValueError(f"不認得的查詢結果：{outcome}")
        if not term_keys:
            return
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_MARK_CHECKED, (run_id, outcome, list(term_keys), up_to_id))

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
            return _insert_sense(cur, sense)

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
            return _insert_sense(cur, sense, evidence, promote=promote)

    @_db_errors
    def add_evidence(self, evidence: Evidence) -> int:
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            _save_evidence(cur, evidence.sense_id, (evidence,))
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
            _set_sense_status(cur, sense_id, status, actor=actor)
            return cur.rowcount > 0

    @_db_errors
    def pending_drafts(self, *, limit: int) -> list[Draft]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_PENDING_DRAFTS, (limit,))
            rows = cur.fetchall()
        return [Draft(sense_id=int(r[0]), term_id=int(r[1]), term=str(r[2]), kind=str(r[3]), meaning=str(r[4]),
                      group_usage=str(r[5]), category=str(r[6]), first_seen=r[7],
                      aliases=tuple(sorted(str(a) for a in (r[8] or []))), last_id=int(r[9]) if r[9] is not None else None)
                for r in rows]

    @_db_errors
    def confirm_draft(self, sense_id: int, sense: Sense, evidence: list[Evidence], *, promote: bool) -> bool:
        """線上模型重查過一條本地草稿：同一個交易裡改寫成它的版本（算夜間寫的）、寫佐證、`promote` 時照升級那條改可信。
        那一條已經不是待確認的本地草稿（群主退回了、別的一輪處理過）就什麼都不寫，回 False。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_CONFIRM_DRAFT, (sense.meaning, sense.group_usage, sense.category, sense.author, sense.first_seen,
                                             sense.event_date, sense.active_from, sense.active_to, sense.event_id, sense_id))
            if cur.rowcount <= 0:
                return False
            _save_evidence(cur, sense_id, evidence, promote=promote)
        return True

    @_db_errors
    def retire_draft(self, sense_id: int) -> bool:
        """只退役仍待確認的本地草稿。已經確認或退回就回 False。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_RETIRE_DRAFT, (sense_id,))
            return cur.rowcount > 0

    @_db_errors
    def senses_due(self, ttl_days: dict[str, int], *, default_days: int, now: datetime, limit: int, retry_days: int,
                   hot_people: int, hot_days: int, steady: tuple[str, ...] = ()) -> list[DueSense]:
        """到期要重查的可信詞義（夜間寫的；`ttl_days` 是類別 → 天數，沒列到的用 `default_days`；熱度到 `hot_people` 人的
        最多 `hot_days` 天，`steady` 的類別不照熱度提早），最久沒驗證的在前。已經結束的不排；重查沒過的（`mark_rechecked`）
        `retry_days` 天內不排。"""
        import json

        self._ensure_tables()
        with self._cursor() as cur:
            # 結束日是本機的日期：照 `now` 的時區換，不讓資料庫照它自己的時區換（凌晨跑時會差一天）
            cur.execute(_SQL_SENSES_DUE, {"now": now, "today": now.date(), "ttl": json.dumps(dict(ttl_days)),
                                          "default_days": int(default_days),
                                          "limit": limit, "retry_days": int(retry_days), "hot_people": float(hot_people),
                                          "hot_days": int(hot_days), "steady": list(steady)})
            rows = cur.fetchall()
        return [_due_sense(r) for r in rows]

    @_db_errors
    def senses_asked_about(self, categories: tuple[str, ...], *, now: datetime, retry_days: int, after_days: int,
                           origins: tuple[str, ...] = ASKED_ORIGINS, rows: int = 20) -> list[DueSense]:
        """`categories` 的可信詞義（夜間寫的），上次驗證或重查之後白天有人問過這個詞（來源 `origins` 的候選紀錄）、離上次
        驗證或重查已經 `after_days` 天的，最久沒驗證的在前；`DueSense.questions` 是那幾筆紀錄（來源、寫法、原句；最多
        `rows` 筆，一般訊息的問句在前、再照新到舊）。已經結束的、重查沒過還在 `retry_days` 天內的不排（同 `senses_due`）。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_SENSES_ASKED, {"now": now, "today": now.date(), "categories": list(categories),
                                            "retry_days": int(retry_days), "after_days": int(after_days),
                                            "origins": list(origins), "rows": int(rows)})
            found = cur.fetchall()
        return [_due_sense(r, questions=tuple((str(o), str(t), str(q or "")) for o, t, q in (r[9] or [])))
                for r in found]

    @_db_errors
    def mark_rechecked(self, sense_id: int) -> bool:
        """到期重查沒過：詞義不動，記下這次重查過了（`senses_due` 隔幾天才再排）。夜間碰不到手寫的。回有沒有改到。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_MARK_RECHECKED, (sense_id,))
            return cur.rowcount > 0

    @_db_errors
    def refresh_sense(self, sense_id: int, evidence: list[Evidence]) -> bool:
        """意思沒變的夜間詞義仍可信才補佐證。先更新並鎖住那一列，不動升級時間。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_REFRESH_SENSE, (sense_id,))
            if cur.rowcount <= 0:
                return False
            _save_evidence(cur, sense_id, evidence)
        return True

    @_db_errors
    def supersede_sense(self, old_id: int, sense: Sense, evidence: list[Evidence], *, ends_on: date) -> Optional[int]:
        """到期重查發現意思變了：同一個交易裡把舊的那條的 `active_to` 記成 `ends_on`（舊的不退役、還是可信，當歷史），
        再照 `write_sense` 那條寫新的一條並升可信（升級時間記得上）。舊的那條已經不是可信的夜間詞義（重查途中被群主退回、
        手寫的）就什麼都不寫，回 None；不然回新詞義的 id。"""
        if sense.status != "pending" or sense.source != "nightly":
            raise ValueError("新的詞義一律是夜間寫的、先寫成待確認")
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_END_SENSE, (ends_on, old_id))
            if cur.rowcount <= 0:
                return None
            return _insert_sense(cur, sense, evidence, promote=True)

    @_db_errors
    def refresh_heat(self, *, since: date, events_since: date, guild_id: int, readable: list[int],
                     timeout_seconds: float) -> tuple[int, int]:
        """重算熱度（只改有變的列），回（改了幾條詞義, 幾件事件）。詞義看 `since` 以後主伺服器 `guild_id` 讀得到的頻道
        （`readable`：頻道或討論串本身的 id）裡講到的人數；事件照舊看候選紀錄，`events_since` 之前的事件不算（舊事件本來就
        沒人講）。兩句共用 `timeout_seconds` 的時間上限，逾時丟 `KnowledgeStoreError`、什麼都沒改。"""
        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute("SET LOCAL statement_timeout = %s", (int(timeout_seconds * 1000),))
            cur.execute(_SQL_SENSE_HEAT, {"since": since, "guild_id": str(guild_id),
                                          "readable": [str(int(i)) for i in readable]})
            senses = max(cur.rowcount, 0)
            cur.execute(_SQL_EVENT_HEAT, {"since": since, "events_since": events_since})
            return senses, max(cur.rowcount, 0)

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

    @_db_errors
    def find_events_by_sources(self, urls: list[str], *, since: date) -> list[Event]:
        urls = [str(u) for u in dict.fromkeys(urls) if u]
        if not urls:
            return []
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_EVENTS_BY_SOURCES, (since, urls))
            return [self._event(r) for r in cur.fetchall()]

    @_db_errors
    def add_event_sources(self, event_id: int, urls: list[str], *, entity_ids: tuple[int, ...] = ()) -> None:
        """同一件事又在別處看到：來源網址與人物併進那件（不重複）。"""
        import json

        self._ensure_tables()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD_EVENT_SOURCES, (json.dumps([str(u) for u in urls], ensure_ascii=False),
                                                 [int(i) for i in entity_ids], int(event_id)))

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
        """每種（早上、晚上、本地）各最近一輪：種類 → 那一輪（狀態面板；不分種類的話早上那輪會蓋掉晚上的失敗）。"""
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_LAST_RUNS)
            return {str(row[1]): dict(zip(_RUN_COLUMNS, row)) for row in cur.fetchall()}

    @_db_errors
    def runs_since(self, since: datetime, *, kinds: tuple[str, ...] = RUN_KINDS, detail: bool = False) -> list[dict[str, Any]]:
        """這個時間以後開始的幾輪（舊到新）：面板、主控台、本地補寫看晚上那輪為什麼失敗。`detail=True` 連那一輪的 JSON
        一起回（照跑不寫的結果、早上整理出來的事件）。花了多少錢以用量帳為準，不拿這裡的加總擋。"""
        columns = (*_RUN_COLUMNS, "detail") if detail else _RUN_COLUMNS
        return self._read_runs(_SQL_RUNS_SINCE, columns, (since, list(kinds)))

    @_db_errors
    def comparison_runs(self) -> list[dict[str, Any]]:
        """已完成的本地同題試跑，依序附上結果與模型，排除故障補寫。"""
        return self._read_runs(_SQL_COMPARISON_RUNS, (*_RUN_COLUMNS, "detail", "model"))

    def _read_runs(self, sql: str, columns: tuple[str, ...], params: tuple = ()) -> list[dict[str, Any]]:
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(sql.format(columns=", ".join(columns)), params)
            return [dict(zip(columns, row)) for row in cur.fetchall()]

    @_db_errors
    def count_runs(self, kind: str, *, mode: str, status: str = "done", min_checked: int = 0) -> int:
        """這一種、這個模式、這個狀態、核對過至少 `min_checked` 項的有幾輪（開寫入前要照跑不寫做完幾晚：沒送出任何詞的
        晚上不算）。"""
        if kind not in RUN_KINDS or mode not in RUN_MODES or status not in RUN_STATUSES:
            raise ValueError(f"不認得的種類、模式或狀態：{kind}／{mode}／{status}")
        self._ensure_tables()
        with self._cursor() as cur:
            cur.execute(_SQL_COUNT_RUNS, (kind, mode, status, int(min_checked)))
            return int(cur.fetchone()[0])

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

