"""情報搜尋的索引：從 scraper 的 articles.db 唯讀增量同步到自己的 SQLite FTS5 索引，再搜尋、讀全文。

架構定位：服務層（`services/search`），不 import discord。
  - 上層：search-mcp 行程裡的 MCP 工具（`llm.mcp_server`）、背景同步與每日維護（`services.search.background`）、
    搜尋評估（`services.search.eval`）
  - 下層：scraper 的 articles.db（唯讀）、自己的索引檔、向量那一路（`vectors.py`，pgvector＋embedding）、
    重新排序（`rerank.py`，reranker 模型）

介面：
  - `SearchIndex.search(query, sources=, since=, until=, limit=, question=)`：搜尋，回 `SearchHit` 清單
  - `SearchIndex.fetch(doc_id, page=)`：直接從 articles.db 讀一份文件的最新全文（附推文、留言），分頁；回 `FetchedDoc`
    （`body_pages`：內文到第幾頁為止）
  - `SearchIndex.sync(force=)`：增量同步；`resolve_sources(sources)`：檢查來源名稱
  - `default_index()`：照設定建的共用索引
  - `term_variants(term)`：一個關鍵字算數的寫法（版本號「4.0」⇄「4.X」）

規則：
  - articles.db 是 scraper 的資料（使用者資料），**只准唯讀開**；索引是可以刪掉重建的衍生資料，放在容器的
    `/search_data`（主機端是 repo 的 `cache/search-mcp/`，見 `SEARCH_SETTINGS.index_path`）
  - 向量、reranker 壞掉或等不到 GPU，都退回關鍵字的名次：搜尋本身不能因此失敗
  - 讀全文的分頁：內文後面接推文、留言，整段每 `fetch_page_chars` 字切一頁（內文的最後一頁可能也有推文）；
    `body_pages` 之後的頁只有推文或留言。呼叫端照它跟模型講後面還沒讀的是內文還是玩家反應
  - 慢查詢的 WARNING 只記各步耗時與原因，查詢字另記一行 DEBUG：Hermes 替乾爹串查的字也從這裡過，不記進正式的 log
    （INFO 以上）。logger 是 `services.search.index`，怎麼臨時開 DEBUG 見 `llm.mcp_server` 的模組說明

例外與決策：
  - 搜尋的步驟（常見的「召回＋重排」）：
    1. 召回：全詞（三字組索引，含全部長關鍵字）、兩字組 BM25（整句或關鍵字切成兩字一組）、
       一個字的關鍵字（走 LIKE）三路各撈一批，再照「含了幾個關鍵字」、兩字組那一路的 BM25 名次、新的在前排好
    2. 合併：關鍵字的名次和向量（語意）的名次用 RRF 合併
    3. 重排：合併後的前幾十篇讓 reranker 逐篇讀過、重新排序；呼叫端給了使用者的原句（`question`）就讀原句，
       後面接查詢字裡原句沒有的詞
    4. 同一串只留幾樓：巴哈同一個討論串的樓層只留排最前面的 `thread_floors_kept` 樓在原位，其餘移到最後。每一樓都帶著
       討論串標題，標題對得上時一串的樓層會把前段佔滿（連只有兩則留言的樓層也排在前面），別篇擠不進模型看得到的那幾筆。
       留兩樓不留一樓：reranker 有時把回覆排在主文前面，只留一樓會丟掉真正的答案（考卷量過，記在交接檔 `mcp-search-tools`）。
       PTT 的 Re: 不比照：每篇回文是另一個人寫的整篇文章，一組最多十幾篇，PTT 也沒存哪篇回哪篇，只能照標題猜
  - 版本號：查詢字裡的「4.0」也找含「4.X」的文件，反過來也是（`term_variants`）。公告寫「4.0」，玩家整理整個大版本時
    常寫「4.X」；只動查詢這邊（全詞與「含了幾個關鍵字」），索引不變
  - 新舊：關鍵字和 reranker 只看「像不像」，每次前瞻都有兌換碼文章，問「這次的」時舊版本的會把最新那篇擠出前幾十名。
    所以同一組關鍵字在最近 `recent_days` 天內再找一次，前 `recent_slots` 篇接在重排範圍後面、一起重排
    （不加分、不占原本候選的位置）；
    問句帶「這次、最新」這類字（`latest_cue_words`）時，重排分數每舊一年扣 `rerank_recency_per_year`，
    幾乎同分時新的在前；沒這麼問就不扣（問過去某件事時正確答案就是舊文）。reranker 讀到日期也判斷不了「這次」，
    不靠它分新舊
  - 兩份索引分工：三字組（trigram）擅長整段比對長詞；兩字組讓沒有空格的中文句子也能靠 BM25
    自動壓低常見詞、拉高少見詞（兩字組加進來之後，原句模式的命中率才開始上升）
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Iterable, Optional

from llm.client.gpu_gate import GpuBusy
from services.search.sources import SOURCES, Doc, Source, open_scraper_db, split_doc_id
from services.search.text import bigram_tokens, normalize, normalizer_id
from services.search.rerank import Reranker, best_passage
from services.search.vectors import VectorSearcher
from sys_settings.search_settings import SEARCH_SETTINGS
from sys_settings.time_settings import APP_TZ
from utils.rank_fusion import fuse_rankings
from utils.user_dates import parse_user_date

logger = logging.getLogger(__name__)

#: 索引結構改了就加一。索引比這個數字舊就整份重建；**比這個數字新就停下**（見 `IndexTooNew`）
SCHEMA_VERSION = 2
#: 沒有日期上限時用的結束日（比任何文章的日期都大）
_NO_UPPER_BOUND = "9999-12-31"
#: 正規化方式的新舊（數字大的較新）：裝上 opencc 之後是升級，舊環境的行程不能把它降回去
_NORMALIZER_RANK = {"nfkc": 1, "nfkc+s2t": 2}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS docs (
    id INTEGER PRIMARY KEY,
    doc_id TEXT NOT NULL UNIQUE,
    source TEXT NOT NULL,
    title TEXT NOT NULL,
    url TEXT,
    published_at TEXT NOT NULL,
    raw_hash TEXT NOT NULL,
    search_text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS docs_source_published ON docs (source, published_at);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(
    search_text, content='docs', content_rowid='id', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
    INSERT INTO docs_fts (rowid, search_text) VALUES (new.id, new.search_text);
END;
CREATE TRIGGER IF NOT EXISTS docs_ad AFTER DELETE ON docs BEGIN
    INSERT INTO docs_fts (docs_fts, rowid, search_text) VALUES ('delete', old.id, old.search_text);
END;
CREATE TRIGGER IF NOT EXISTS docs_au AFTER UPDATE ON docs BEGIN
    INSERT INTO docs_fts (docs_fts, rowid, search_text) VALUES ('delete', old.id, old.search_text);
    INSERT INTO docs_fts (rowid, search_text) VALUES (new.id, new.search_text);
END;
-- 兩字組索引：中文先在 Python 切好（bigram_tokens）再用空白隔開存入；不存原文（content=''），
-- 只拿來排名。觸發器做不了切詞，所以由同步程式自己維護
CREATE VIRTUAL TABLE IF NOT EXISTS docs_bigram USING fts5(tokens, content='', contentless_delete=1, tokenize='unicode61');
CREATE TABLE IF NOT EXISTS cursors (source TEXT PRIMARY KEY, updated_at TEXT NOT NULL, row_id INTEGER NOT NULL);
"""
_DROP = """
DROP TRIGGER IF EXISTS docs_ai; DROP TRIGGER IF EXISTS docs_ad; DROP TRIGGER IF EXISTS docs_au;
DROP TABLE IF EXISTS docs_fts; DROP TABLE IF EXISTS docs_bigram; DROP TABLE IF EXISTS docs; DROP TABLE IF EXISTS cursors; DROP TABLE IF EXISTS meta;
"""

# 查詢字的分隔：空白與常見中英文標點
_TERM_SPLIT = re.compile(r"[\s,，。、！？!?;；:：「」『』（）()\[\]【】\"'“”‘’|/]+")
#: 兩字組那一路最多用幾組；一整段話丟進來時不讓查詢無限長
_MAX_GRAMS = 64
#: 搜尋時從 docs 讀的欄位（關鍵字、向量兩路共用）
_COLUMNS = "id, doc_id, source, title, url, published_at, search_text"
#: 版本號「N.0」「N.X」（前後不接數字、小數點或英文字）
_VERSION = re.compile(r"(?<![\d.])(\d+)\.([0x])(?![\d.a-z])", re.IGNORECASE)


class DocumentNotFound(LookupError):
    """`fetch` 的 id 不存在或格式不對。"""


class IndexTooNew(RuntimeError):
    """索引是比這個行程新的程式建的。

    src 是即時掛載的：Claude Code 開著的 MCP 行程跑的是它啟動當時的程式。若它看到新版索引就照舊版重建，
    新程式下次同步又建回新版——兩邊輪流整份重建、每次十萬多列，期間別人的搜尋會卡住或是空的。
    所以只升不降：舊行程遇到新索引就停下，請它重開。"""


@dataclass(frozen=True)
class SyncReport:
    added: int = 0
    updated: int = 0
    removed: int = 0
    rebuilt: bool = False
    skipped: bool = False      # 距離上次同步太近，這次沒做


@dataclass(frozen=True)
class SearchHit:
    doc_id: str
    source: str
    source_label: str
    official: bool
    title: str
    url: Optional[str]
    published_at: str
    snippet: str


@dataclass(frozen=True)
class FetchedDoc:
    doc_id: str
    source: str
    source_label: str
    official: bool
    title: str
    url: Optional[str]
    published_at: str
    text: str
    page: int
    total_pages: int
    #: 內文到第幾頁為止（內文是空的時候是 0）；之後的頁只有推文或留言
    body_pages: int


def parse_terms(query: str) -> list[str]:
    """查詢字正規化後依空白與標點切成關鍵字，去重、保留順序。"""
    seen: dict[str, None] = {}
    for part in _TERM_SPLIT.split(normalize(query)):
        if part and part.lower() not in seen:
            seen[part.lower()] = None
    return list(seen)


def term_variants(term: str) -> list[str]:
    """一個關鍵字算數的寫法：原本的，加上版本號換成另一種寫法的（「4.0」⇄「4.X」）。"""
    other = _VERSION.sub(lambda m: f"{m[1]}.{'x' if m[2] == '0' else '0'}", term)
    return [term] if other.lower() == term.lower() else [term, other]


def _phrase(term: str) -> str:
    return '"' + term.replace('"', '""') + '"'


def _any_phrase(term: str) -> str:
    """全詞比對：這個關鍵字的任一種寫法整段出現。"""
    variants = term_variants(term)
    return _phrase(term) if len(variants) == 1 else "(" + " OR ".join(_phrase(v) for v in variants) + ")"


def _like_pattern(term: str) -> str:
    return "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _rerank_query(query: str, question: Optional[str]) -> str:
    """reranker 讀的那句：原句，後面接查詢字裡原句沒有的詞；沒有原句就是查詢字。
    比對不分大小寫，接上的詞照查詢字原本的寫法：沒有原句時 reranker 讀的也是原本的寫法。"""
    asked = normalize((question or "").strip())
    if not asked:
        return normalize(query)
    lowered = asked.lower()
    added: dict[str, str] = {}
    for term in _TERM_SPLIT.split(normalize(query)):
        key = term.lower()
        if term and key not in lowered and key not in added:
            added[key] = term
    return " ".join([asked, *added.values()])


def _age_years(published_at: str, today: date) -> float:
    """發文到今天幾年（未來的日期算 0）；日期讀不懂也算 0，不因此扣分。"""
    try:
        published = date.fromisoformat(str(published_at)[:10])
    except ValueError:
        return 0.0
    return max(0, (today - published).days) / 365


class SearchIndex:
    """情報搜尋的索引。每次搜尋前自動做增量同步（有最短間隔），也可以手動 `sync()`。"""

    def __init__(
        self,
        *,
        index_path: Optional[Path] = None,
        articles_db_path: Optional[Path] = None,
        sources: Optional[dict[str, Source]] = None,
        per_source_limit: Optional[int] = None,
        max_limit: Optional[int] = None,
        candidate_pool: Optional[int] = None,
        snippet_chars: Optional[int] = None,
        fetch_page_chars: Optional[int] = None,
        sync_min_interval_seconds: Optional[float] = None,
        vector_store: Optional[VectorSearcher] = None,
        vector_enabled: Callable[[], bool] = lambda: True,
        vector_weight: Optional[float] = None,
        vector_max_distance: Optional[float] = None,
        reranker: Optional[Reranker] = None,
        rerank_enabled: Callable[[], bool] = lambda: True,
        gpu_wait_seconds: Optional[float] = None,
        slow_search_seconds: Optional[float] = None,
        recent_days: Optional[int] = None,
        rerank_recency_per_year: Optional[float] = None,
        today: Optional[Callable[[], date]] = None,
        thread_floors_kept: Optional[int] = None,
    ):
        s = SEARCH_SETTINGS
        self.index_path = Path(index_path or s.index_path)
        self.articles_db_path = Path(articles_db_path or s.articles_db_path)
        self.sources = sources or SOURCES
        self.per_source_limit = per_source_limit or s.per_source_limit
        self.max_limit = max_limit or s.max_limit
        self.candidate_pool = candidate_pool or s.candidate_pool
        self.snippet_chars = snippet_chars or s.snippet_chars
        self.fetch_page_chars = fetch_page_chars or s.fetch_page_chars
        self.sync_min_interval = (s.sync_min_interval_seconds if sync_min_interval_seconds is None
                                  else sync_min_interval_seconds)
        self._last_sync = float("-inf")
        #: 同一個行程裡同時只有一個同步（背景定期同步、每日維護、搜尋前的同步共用這個物件）
        self._sync_lock = threading.Lock()
        #: 向量那一路；None＝只用關鍵字（單元測試、或 SEARCH_SETTINGS.vector_enabled 關掉時）
        self.vector_store = vector_store
        #: 每次搜尋都問一次（正式環境接 settings/switches.json 的 search_vector_mode，改了就生效）
        self.vector_enabled = vector_enabled
        self.vector_candidates = s.vector_candidates
        self.rrf_k = s.rrf_k
        self.fusion_weights = {"關鍵字": s.lexical_weight,
                               "向量": s.vector_weight if vector_weight is None else vector_weight}
        #: 「近期」名單看最近幾天、保留幾格重排名額（0＝不加）；今天幾號問 `today`（測試換成固定日期）
        self.recent_days = s.recent_days if recent_days is None else recent_days
        self.recent_slots = s.recent_slots
        self.today = today or (lambda: datetime.now(APP_TZ).date())
        #: 問句帶「這次、最新」這類字時，重排分數每舊一年扣多少，幾乎同分時新的在前（0＝不扣）
        self.rerank_recency_per_year = (s.rerank_recency_per_year if rerank_recency_per_year is None
                                        else rerank_recency_per_year)
        self.latest_cue_words = s.latest_cue_words
        self.vector_max_distance = s.vector_max_distance if vector_max_distance is None else vector_max_distance
        #: 重新排序；None＝不重排。開關每次搜尋都問（正式環境接 switches.json 的 search_rerank_mode）
        self.reranker = reranker
        self.rerank_enabled = rerank_enabled
        self.rerank_candidates = s.rerank_candidates
        self.rerank_passage_chars = s.rerank_passage_chars
        #: 同一個討論串在前段最多留幾樓（0＝不收斂）
        self.thread_floors_kept = s.thread_floors_kept if thread_floors_kept is None else thread_floors_kept
        #: 一次搜尋（問句向量＋重排）共用的等 GPU 額度（秒）
        self.gpu_wait_seconds = s.query_gpu_wait_seconds if gpu_wait_seconds is None else gpu_wait_seconds
        #: 一次搜尋超過這麼多秒就把每一步的時間寫進 log
        self.slow_search_seconds = s.slow_search_log_seconds if slow_search_seconds is None else slow_search_seconds

    # ---------- 連線 ----------

    def _open_source(self) -> sqlite3.Connection:
        """scraper 的資料庫只能唯讀開（連線字串與理由在 `sys_settings.paths`）。"""
        return open_scraper_db(self.articles_db_path)

    def _open_index(self) -> sqlite3.Connection:
        self.index_path.parent.mkdir(parents=True, exist_ok=True)
        # 自己管交易（BEGIN IMMEDIATE），兩個行程同時同步時靠 SQLite 的寫入鎖排隊
        con = sqlite3.connect(self.index_path, timeout=60, isolation_level=None)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    @staticmethod
    def _ensure_schema(con: sqlite3.Connection) -> bool:
        """建立或檢查索引結構；索引比這個行程舊（結構版本或正規化方式）就清掉重建，比較新就丟
        `IndexTooNew`。回傳是否清掉了舊索引。"""
        normalizer = normalizer_id()
        has_meta = con.execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone()
        current = dict(con.execute("SELECT key, value FROM meta").fetchall()) if has_meta else {}
        rebuilt = False
        if current:
            try:
                their_schema = int(current.get("schema") or 0)
            except ValueError:
                their_schema = 0
            mine = (SCHEMA_VERSION, _NORMALIZER_RANK.get(normalizer, 0))
            theirs = (their_schema, _NORMALIZER_RANK.get(current.get("normalizer"), 0))
            if theirs > mine:
                raise IndexTooNew(
                    f"搜尋索引是比這個行程新的程式建的（索引：結構 {theirs[0]}、正規化 {current.get('normalizer')}；"
                    f"這個行程：結構 {SCHEMA_VERSION}、正規化 {normalizer}）。請重開這個行程"
                    f"（MCP 的話重開 Claude Code）。")
            if theirs < mine or current.get("normalizer") != normalizer:
                logger.info("搜尋索引比這個行程舊（%s → 結構 %s、正規化 %s），整份重建", current, SCHEMA_VERSION, normalizer)
                con.executescript(_DROP)
                rebuilt = True
        con.executescript(_SCHEMA)
        con.executemany("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        [("schema", str(SCHEMA_VERSION)), ("normalizer", normalizer)])
        return rebuilt

    # ---------- 同步 ----------

    def sync(self, *, force: bool = False) -> SyncReport:
        """把 scraper 資料庫的新增、修改、刪除跟上。`force=False` 時距離上次太近就跳過。

        同一個行程裡已經有人在同步時（背景那一輪還沒跑完）：`force=False`（搜尋前的順手同步）就跳過，
        直接讀已經寫好的資料，不排在背景的寫入交易後面——那一輪若超過 60 秒，搜尋會因鎖逾時失敗；
        `force=True`（背景、每日維護）才排隊等。也避免兩邊同時判定要整份重建、互相交錯。"""
        if not force and time.monotonic() - self._last_sync < self.sync_min_interval:
            return SyncReport(skipped=True)
        if not self._sync_lock.acquire(blocking=force):
            return SyncReport(skipped=True)
        try:
            return self._sync_locked()
        finally:
            self._sync_lock.release()

    def _sync_locked(self) -> SyncReport:
        started = time.monotonic()
        added = updated = removed = 0
        with closing(self._open_source()) as src, closing(self._open_index()) as con:
            # 建表要在開交易之前：executescript 會先自動 COMMIT，把交易提早結束
            rebuilt = self._ensure_schema(con)
            con.execute("BEGIN IMMEDIATE")
            try:
                for source in self.sources.values():
                    a, u, r = self._sync_source(con, src, source)
                    added, updated, removed = added + a, updated + u, removed + r
                con.execute("COMMIT")
            except BaseException:
                if con.in_transaction:
                    con.execute("ROLLBACK")
                raise
        self._last_sync = time.monotonic()
        if added or updated or removed or rebuilt:
            logger.info("搜尋索引同步：新增 %d、更新 %d、移除 %d%s（%.1f 秒）", added, updated, removed,
                        "、整份重建" if rebuilt else "", time.monotonic() - started)
        return SyncReport(added, updated, removed, rebuilt)

    def _sync_source(self, con, src, source: Source) -> tuple[int, int, int]:
        row = con.execute("SELECT updated_at, row_id FROM cursors WHERE source = ?", (source.key,)).fetchone()
        cursor = (row["updated_at"], row["row_id"]) if row else ("", 0)
        added = updated = removed = 0
        last = cursor
        for change in source.scan(src, cursor):
            last = change.cursor
            existing = con.execute("SELECT id, raw_hash FROM docs WHERE doc_id = ?", (change.doc_id,)).fetchone()
            if change.deleted:
                if existing:
                    con.execute("DELETE FROM docs WHERE id = ?", (existing["id"],))
                    con.execute("DELETE FROM docs_bigram WHERE rowid = ?", (existing["id"],))
                    removed += 1
                continue
            if existing and existing["raw_hash"] == change.raw_hash:
                continue
            doc = change.build()
            search_text = self._search_text(doc)
            values = (doc.source, doc.title, doc.url, doc.published_at, change.raw_hash, search_text)
            if existing:
                doc_pk = existing["id"]
                con.execute("UPDATE docs SET source=?, title=?, url=?, published_at=?, raw_hash=?, search_text=?"
                            " WHERE id = ?", (*values, doc_pk))
                con.execute("DELETE FROM docs_bigram WHERE rowid = ?", (doc_pk,))
                updated += 1
            else:
                doc_pk = con.execute("INSERT INTO docs (source, title, url, published_at, raw_hash, search_text,"
                                     " doc_id) VALUES (?, ?, ?, ?, ?, ?, ?)", (*values, change.doc_id)).lastrowid
                added += 1
            con.execute("INSERT INTO docs_bigram (rowid, tokens) VALUES (?, ?)",
                        (doc_pk, " ".join(bigram_tokens(search_text))))
        if last != cursor:
            con.execute("INSERT OR REPLACE INTO cursors (source, updated_at, row_id) VALUES (?, ?, ?)",
                        (source.key, *last))
        return added, updated, removed

    @staticmethod
    def _search_text(doc: Doc) -> str:
        return normalize("\n".join(part for part in (doc.title, doc.body) if part))

    # ---------- 搜尋 ----------

    def resolve_sources(self, sources: Optional[Iterable[str]]) -> list[str]:
        if not sources:
            return list(self.sources)
        keys = list(dict.fromkeys(sources))
        unknown = [k for k in keys if k not in self.sources]
        if unknown:
            raise ValueError(f"不認得的來源：{', '.join(unknown)}；可用的有：{', '.join(self.sources)}")
        return keys

    @staticmethod
    def _date_range(since: Optional[str], until: Optional[str]) -> tuple[str, str]:
        def parse(value, name) -> Optional[date]:
            if value in (None, ""):
                return None
            parsed = parse_user_date(str(value))
            if parsed is None:
                raise ValueError(f"{name} 要是 YYYY-MM-DD 格式的日期，收到：{value}")
            return parsed
        start, end = parse(since, "since"), parse(until, "until")
        # 起訖都含當天：until 那天的 23:59:59 也要算進去。模型想表達「不設上限」時可能傳 9999-12-31，
        # 加一天會超出日期範圍——那就等於沒有上限
        try:
            end_text = (end + timedelta(days=1)).isoformat() if end else _NO_UPPER_BOUND
        except OverflowError:
            end_text = _NO_UPPER_BOUND
        return (start.isoformat() if start else "", end_text)

    def search(self, query: str, *, sources: Optional[Iterable[str]] = None, since: Optional[str] = None,
               until: Optional[str] = None, limit: Optional[int] = None,
               question: Optional[str] = None) -> list[SearchHit]:
        """`query` 是查詢字（關鍵字或整句都可以）；`question` 是使用者的原句，只給重新排序用。

        為什麼分開：關鍵字適合找（全詞、BM25），reranker 是拿自然語言的問句訓練的，拿「卜靈 身分」這種
        斷片去判斷哪篇在回答，反而排不準（2026-10-08 評估：關鍵字模式加上重排，MRR 0.559 → 0.483）。
        原句後面接查詢字裡原句沒有的詞：模型查的常是原句沒提到的名字（問「哪隻跟今汐同屬性」、查「穗穗 屬性」），
        只讀原句時 reranker 不知道這次在找誰，答案排不上；原句照樣留著，模型把名字改寫錯時還有原句的寫法。

        超過 `slow_search_seconds` 就把每一步花的時間寫進 log：慢可能是冷快取（硬碟讀取）或等 GPU，要分得出來。"""
        timings: dict[str, float] = {}
        notes: list[str] = []
        started = time.monotonic()
        try:
            return self._search(query, sources=sources, since=since, until=until, limit=limit, question=question,
                                timings=timings, notes=notes)
        finally:
            total = time.monotonic() - started
            if total >= self.slow_search_seconds:
                steps = "、".join(f"{name} {seconds:.1f}" for name, seconds in timings.items())
                logger.warning("搜尋花了 %.1f 秒（%s）%s", total, steps, "".join(f"；{n}" for n in notes))
                logger.debug("慢的那次搜尋 query=%r", query)

    def _search(self, query: str, *, sources, since, until, limit, question, timings: dict[str, float],
                notes: list[str]) -> list[SearchHit]:
        keys = self.resolve_sources(sources)
        start, end = self._date_range(since, until)
        limit = max(1, min(int(limit or self.max_limit), self.max_limit))
        terms = parse_terms(query)
        with _timed(timings, "同步"):
            try:
                self.sync()
            except sqlite3.OperationalError as exc:
                # 別的行程（手動同步、stdio 版）正握著索引的寫入鎖：照樣用已經寫好的資料搜尋
                if "locked" not in str(exc):
                    raise
                logger.warning("搜尋前同步時索引被別的行程鎖住，這次用現有的資料：%s", exc)
                notes.append("同步被鎖住，用現有的資料")
        if not terms:
            return []
        with _timed(timings, "向量"):
            vector_ids, gpu_busy = self._vector_doc_ids(query, keys, start, end, max_wait_seconds=self.gpu_wait_seconds)
        # 一次搜尋共用一個等 GPU 的額度：向量那步等不到（GPU 被佔著），重排就不再等第二次；
        # 向量那步花掉的時間也從額度扣（含算向量本身，寧可少等也不讓人多等）
        gpu_left = 0.0 if gpu_busy else self.gpu_wait_seconds - timings["向量"]
        if gpu_busy:
            notes.append("顯示卡忙：向量、重排都略過，只用關鍵字")

        recent_start = self._recent_start(start, end)
        with _timed(timings, "關鍵字"), closing(self._open_index()) as con:
            ordered = self._keyword_ranking(con, query, terms, keys, start, end)
            # 近期：同一組關鍵字只在最近幾天裡再排一次。常見的詞（前瞻、兌換碼）在整個範圍裡命中上千篇，
            # 撈候選的上限會讓最新那篇根本進不了上面那份名單
            recent = self._keyword_ranking(con, query, terms, keys, recent_start, end) if recent_start else []
            if not ordered and not vector_ids:
                return []
            vector_rows = []
            marks = ",".join("?" * len(keys))
            for i in range(0, len(vector_ids), 500):
                chunk = vector_ids[i:i + 500]
                # 向量那邊理應已照來源、日期篩過；這裡再篩一次，不讓範圍外的文件混進結果
                vector_rows += con.execute(
                    f"SELECT {_COLUMNS} FROM docs WHERE doc_id IN ({','.join('?' * len(chunk))})"
                    f" AND source IN ({marks}) AND published_at >= ? AND published_at < ?",
                    (*chunk, *keys, start, end)).fetchall()

        if vector_ids:
            # 關鍵字與向量各自的名次用 RRF 合併：兩邊都排前面的浮上來，只有一邊找到的也不會被埋掉
            by_doc = {row["doc_id"]: row for row in [*ordered, *vector_rows]}
            fused = fuse_rankings(
                {"關鍵字": [row["doc_id"] for row in ordered], "向量": [d for d in vector_ids if d in by_doc]},
                weights=self.fusion_weights, k=self.rrf_k)
            ordered = [by_doc[doc_id] for doc_id in fused]
        ordered, head_size = self._with_recent_slots(ordered, recent)
        # 重排在來源上限之前：先決定誰最相關，再每種來源取前幾筆
        with _timed(timings, "重排"):
            ordered = self._rerank(query, ordered, question=question, max_wait_seconds=gpu_left, head_size=head_size)
        with _timed(timings, "同串"):
            ordered = self._cap_threads(ordered)

        hits: list[SearchHit] = []
        per_source: dict[str, int] = {}
        for row in ordered:
            if per_source.get(row["source"], 0) >= self.per_source_limit:
                continue
            per_source[row["source"]] = per_source.get(row["source"], 0) + 1
            source = self.sources[row["source"]]
            hits.append(SearchHit(
                doc_id=row["doc_id"], source=source.key, source_label=source.label, official=source.official,
                title=row["title"], url=row["url"], published_at=row["published_at"],
                snippet=self._snippet(row["search_text"], terms),
            ))
            if len(hits) >= limit:
                break
        return hits

    def _cap_threads(self, rows: list) -> list:
        """同一個討論串只留排最前面的 `thread_floors_kept` 篇在原位，其餘照原本的順序移到最後（不刪：別篇不夠時照樣補上）。
        哪些是同一串問來源（`Source.thread_keys`，巴哈要讀 scraper 的資料庫）；讀不到就照原本的名次。"""
        if self.thread_floors_kept <= 0:
            return rows
        wanted: dict[str, dict[str, Optional[str]]] = {}
        for row in rows:
            found = split_doc_id(row["doc_id"], self.sources)
            if found:
                wanted.setdefault(found[0].key, {})[found[1]] = row["url"]
        try:
            with closing(self._open_source()) as src:
                threads = {f"{key}:{native}": f"{key}:{thread}" for key, docs in wanted.items()
                           for native, thread in self.sources[key].thread_keys(src, docs).items()}
        except (sqlite3.Error, OSError) as exc:
            logger.warning("讀不到哪些文件是同一串，這次照原本的名次：%s", exc)
            return rows
        seen: dict[str, int] = {}
        kept, later = [], []
        for row in rows:
            thread = threads.get(row["doc_id"])
            if thread is not None:
                seen[thread] = seen.get(thread, 0) + 1
            (later if thread is not None and seen[thread] > self.thread_floors_kept else kept).append(row)
        return kept + later

    def _recent_start(self, start: str, end: str) -> str:
        """「近期」那份名單從哪天起算；呼叫端的範圍本來就只在最近幾天內、或整個在那之前，回空字串（不加這份名單）。"""
        if self.recent_days <= 0:
            return ""
        cutoff = (self.today() - timedelta(days=self.recent_days)).isoformat()
        return cutoff if start < cutoff < end else ""

    def _with_recent_slots(self, ordered: list, recent: list) -> tuple[list, int]:
        """近期名單的前 `recent_slots` 篇還不在重排範圍（前 `rerank_candidates` 篇）的，接在範圍後面一起重排；
        回傳（名單, 重排幾篇）。只保證 reranker 讀得到它們、由它決定排哪：不加分，也不占原本候選的位置。
        占掉範圍最後幾格的話，排在那幾格的舊題目答案就讀不到；當成第三份名單一起 RRF 合併的話，新文章會把舊題目的
        答案擠下去，沒有重排時（顯示卡忙）更明顯（考卷量過，記在交接檔 `mcp-search-tools`）。"""
        head = ordered[:self.rerank_candidates]
        head_ids = {row["doc_id"] for row in head}
        extra = [row for row in recent if row["doc_id"] not in head_ids][:self.recent_slots]
        if not extra:
            return ordered, len(head)
        extra_ids = {row["doc_id"] for row in extra}
        rest = [row for row in ordered[len(head):] if row["doc_id"] not in extra_ids]
        return head + extra + rest, len(head) + len(extra)

    def _keyword_ranking(self, con: sqlite3.Connection, query: str, terms: list[str], keys: list[str],
                         start: str, end: str) -> list[sqlite3.Row]:
        """關鍵字那一路：在 [start, end) 裡撈候選，照「含了幾個關鍵字」、兩字組的 BM25 名次、新的在前排好。"""
        long_terms = [t for t in terms if len(t) >= 3]
        # 兩個字的詞本身就是一組兩字組，交給兩字組索引；只有一個字的才走 LIKE
        single_chars = [t for t in terms if len(t) == 1]
        grams = list(dict.fromkeys(bigram_tokens(normalize(query))))[:_MAX_GRAMS]
        marks = ",".join("?" * len(keys))
        where = f"d.source IN ({marks}) AND d.published_at >= ? AND d.published_at < ?"
        params = [*keys, start, end]
        pool = self.candidate_pool
        # 沒有篩來源、日期時（最常見），全文索引自己排出前幾名就好，不必每個命中都回 docs 表看來源與日期：
        # 常見的字會命中幾千篇，一篇一次隨機讀，冷快取時要十幾到幾十秒（2026-10-09「今汐 配隊」命中 5,174 篇，
        # 回 docs 表讀 16 MB、只查全文索引 1.3 MB）。條件全都成立時兩種寫法的結果相同
        unfiltered = set(keys) == set(self.sources) and not start and end == _NO_UPPER_BOUND
        candidate_ids: dict[int, None] = {}
        fuzzy_rank: dict[int, int] = {}

        def fts(table: str, match: str) -> list[int]:
            if unfiltered:
                return [r[0] for r in con.execute(
                    f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY bm25({table}) LIMIT ?",
                    (match, pool))]
            # 有篩來源、日期時：先用 (source, published_at) 這個小索引挑出符合的文章編號，再讓全文索引的命中
            # 跟這份清單比對——不要每個命中都回 docs 大表讀一列（冷快取時「只查官方」一次要 35 秒，2026-10-09）。
            # rowid 前面的 + 是讓這個條件不交給全文索引逐筆查找（那樣快取熱時反而要 1 秒多），改成先全文再比對
            return [r[0] for r in con.execute(
                f"SELECT rowid FROM {table} WHERE {table} MATCH ? AND +rowid IN"
                f" (SELECT id FROM docs WHERE source IN ({marks}) AND published_at >= ? AND published_at < ?)"
                f" ORDER BY bm25({table}) LIMIT ?",
                (match, *params, pool))]

        if long_terms:
            # 全詞：每個長關鍵字都要整段出現（三字組索引）
            candidate_ids.update(dict.fromkeys(fts("docs_fts", " AND ".join(_any_phrase(t) for t in long_terms))))
        if grams:
            # 兩字組：任一組命中就進來，BM25 依命中多寡與稀有程度排名（常見詞權重自動變低）
            for rank, doc_pk in enumerate(fts("docs_bigram", " OR ".join(_phrase(g) for g in grams))):
                fuzzy_rank[doc_pk] = rank
                candidate_ids.setdefault(doc_pk, None)
        for term in single_chars:
            # 一個字的詞兩字組查不到（例如角色名「椿」），改用 LIKE（掃整張表，十萬列約一秒內）
            candidate_ids.update(dict.fromkeys(r[0] for r in con.execute(
                f"SELECT d.id FROM docs d WHERE d.search_text LIKE ? ESCAPE '\\' AND {where}"
                f" ORDER BY d.published_at DESC LIMIT ?", (_like_pattern(term), *params, pool))))

        rows = []
        ids = list(candidate_ids)
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            # 只讀候選（最多幾百篇），順便篩來源：沒篩選時全文索引那步沒看來源，索引裡若有這個行程
            # 不認得的來源（新版程式加了來源、這個行程還沒重開），在這裡濾掉，不讓整次搜尋失敗
            rows += con.execute(
                f"SELECT {_COLUMNS} FROM docs WHERE id IN ({','.join('?' * len(chunk))}) AND source IN ({marks})",
                (*chunk, *keys)).fetchall()

        lowered = [[v.lower() for v in term_variants(t)] for t in terms]
        scored = []
        for row in rows:
            text = row["search_text"].lower()
            scored.append((row, sum(any(v in text for v in variants) for variants in lowered)))
        # 新的在前當最後的決勝，所以先依日期排，再用穩定排序依主要條件排
        scored.sort(key=lambda item: item[0]["published_at"], reverse=True)
        scored.sort(key=lambda item: (-item[1], fuzzy_rank.get(item[0]["id"], pool)))
        return [row for row, _ in scored]

    def _rerank(self, query: str, rows: list, *, question: Optional[str] = None,
                max_wait_seconds: Optional[float] = None, head_size: Optional[int] = None) -> list:
        """前 `head_size` 篇（預設 `rerank_candidates`，近期名單補進來的另外加）照 reranker 的分數重排，其餘照舊接在後面。
        有原句就讓 reranker 讀原句加上查詢字裡原句沒有的詞（`_rerank_query`）；每篇挑哪一段還是看查詢字
        （關鍵字就是要找的詞，原句多了「是什麼」這類虛字）。
        `max_wait_seconds` 是這次搜尋剩下的等 GPU 額度，用完（≤ 0）就不重排。
        reranker 壞掉、GPU 等太久、回傳筆數不對，都照原本的名次（搜尋本身不能因此失敗）。"""
        if self.reranker is None or len(rows) < 2 or not self.rerank_enabled():
            return rows
        if max_wait_seconds is not None and max_wait_seconds <= 0:
            logger.info("這次搜尋等 GPU 的額度已用完，不重排、照原本的名次")
            return rows
        size = self.rerank_candidates if head_size is None else head_size
        head, tail = rows[:size], rows[size:]
        passages = [best_passage(query, row["search_text"], self.rerank_passage_chars) for row in head]
        try:
            scores = self.reranker.rerank(_rerank_query(query, question), passages, max_wait_seconds=max_wait_seconds)
        except Exception as exc:
            logger.warning("重新排序失敗，這次照原本的名次：%s", exc)
            return rows
        if len(scores) != len(head):
            logger.warning("重新排序回傳 %d 個分數、送了 %d 篇，這次照原本的名次", len(scores), len(head))
            return rows
        # reranker 判得出相關、判不出新舊：答得到的分數都擠在 0.99 以上。問的是「這次、最新」時每舊一年扣一點，
        # 差不多的就新的在前，明顯比較相關的舊文照樣在前；沒這麼問就不扣——問過去某件事（「2022 年那次展覽」）時，
        # 正確答案本來就是舊文，一律扣會讓提到同一件事的新文排到前面（考卷量過，記在交接檔 `mcp-search-tools`）。
        # 扣完還同分照原本的名次（sorted 是穩定排序）
        if self._asks_latest(f"{question or ''} {query}"):
            today = self.today()
            scores = [score - self.rerank_recency_per_year * _age_years(row["published_at"], today)
                      for score, row in zip(scores, head)]
        order = sorted(range(len(head)), key=lambda i: -scores[i])
        return [head[i] for i in order] + tail

    def _asks_latest(self, text: str) -> bool:
        """問句或查詢字裡有沒有「這次、最新、現在」這類字（`SEARCH_SETTINGS.latest_cue_words`）。"""
        normalized = normalize(text)
        return any(normalize(word) in normalized for word in self.latest_cue_words)

    def _vector_doc_ids(self, query: str, keys: list[str], start: str, end: str, *,
                        max_wait_seconds: Optional[float] = None) -> tuple[list[str], bool]:
        """向量那一路的名次，以及「是不是因為 GPU 被佔著才沒做」（是的話重排也不必再等）。
        壞掉（pgvector、embedding 連不上）就退回只用關鍵字，搜尋本身不能因此失敗。"""
        if self.vector_store is None or not self.vector_enabled():
            return [], False
        try:
            return self.vector_store.search(normalize(query), sources=keys, start=start, end=end,
                                            k=self.vector_candidates, max_distance=self.vector_max_distance,
                                            max_wait_seconds=max_wait_seconds), False
        except GpuBusy as exc:
            logger.warning("向量搜尋失敗，這次只用關鍵字：%s", exc)
            return [], True
        except Exception as exc:
            logger.warning("向量搜尋失敗，這次只用關鍵字：%s", exc)
            return [], False

    def _snippet(self, text: str, terms: list[str]) -> str:
        """命中的關鍵字前後各取一段；沒有整段命中（模糊那一路）就取開頭。"""
        lowered = text.lower()
        variants = [v for t in terms for v in term_variants(t)]
        positions = [lowered.find(v.lower()) for v in sorted(variants, key=len, reverse=True)]
        positions = [p for p in positions if p >= 0]
        pos = min(positions) if positions else 0
        half = self.snippet_chars // 2
        start = max(0, pos - half // 2)
        piece = " ".join(text[start:start + self.snippet_chars].split())
        return ("…" if start > 0 else "") + piece + ("…" if start + self.snippet_chars < len(text) else "")

    # ---------- 讀全文 ----------

    def fetch(self, doc_id: str, page: int = 1) -> FetchedDoc:
        """直接從 scraper 的資料庫讀最新的全文（附推文、留言），不經過索引。"""
        found = split_doc_id(doc_id, self.sources)
        if not found:
            raise DocumentNotFound(f"沒有這份文件：{doc_id}（格式是「來源:編號」，來源有 {', '.join(self.sources)}）")
        source, native_key = found
        with closing(self._open_source()) as src:
            loaded = source.load(src, native_key)
        if not loaded:
            raise DocumentNotFound(f"沒有這份文件：{doc_id}")
        doc, extras = loaded
        full = doc.body + (f"\n\n{extras}" if extras else "")
        size = self.fetch_page_chars
        pages = [full[i:i + size] for i in range(0, len(full), size)] or [""]
        if not 1 <= page <= len(pages):
            raise ValueError(f"頁數超出範圍：這份文件共 {len(pages)} 頁")
        return FetchedDoc(
            doc_id=doc.doc_id, source=source.key, source_label=source.label, official=source.official,
            title=doc.title, url=doc.url, published_at=doc.published_at, text=pages[page - 1],
            page=page, total_pages=len(pages), body_pages=(len(doc.body) + size - 1) // size,
        )


@contextmanager
def _timed(timings: dict[str, float], name: str):
    """把區塊花的秒數記進 timings[name]（中途丟例外也記）。"""
    started = time.monotonic()
    try:
        yield
    finally:
        timings[name] = time.monotonic() - started


_default: Optional[SearchIndex] = None


def default_index() -> SearchIndex:
    """照 `SEARCH_SETTINGS` 建的共用索引（search-mcp 行程裡的 MCP 工具、背景同步、每日維護都用這一個）。"""
    global _default
    if _default is None:
        from services.search.rerank import HttpReranker
        from services.search.vectors import PgVectorStore
        from sys_settings import switches

        # 建立 PgVectorStore、HttpReranker 都不會連線；開關關著時一次都不會碰 pgvector、embedding、reranker
        _default = SearchIndex(vector_store=PgVectorStore(),
                               vector_enabled=lambda: switches.current().search_vector_mode == "on",
                               reranker=HttpReranker(),
                               rerank_enabled=lambda: switches.current().search_rerank_mode == "on")
    return _default
