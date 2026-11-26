"""乾爹串的登記（pgvector 那個 Postgres 的一張普通表），與「這個頻道是不是乾爹串」的判斷。

架構定位：服務層（`llm.storage.sponsor_store`）。依賴 `sys_settings.llm_settings` 的連線、`utils.utils.ChannelConfig`
  （乾爹頻道綁在哪）；不 import discord，呼叫端交頻道 id 與上層頻道 id。
  上層：所有存訊息、外送訊息的入口（`discord_bot` 的訊息、編輯、刪除、表情事件，`commands.user_commands` 的關鍵字
  監控）、啟動時載入、之後的乾爹面板與串。

介面：
- `SponsorThread`：一串（討論串 id、伺服器、開串的人、模型、開串時間、最後活動時間）。
- `SponsorStore`：`add(thread)`、`delete(thread_id)`、`all_ids()`、`get(thread_id)`、`touch(thread_id, at)`（最後活動時間）、
  `set_model(thread_id, model)`、`owner_threads(owner_id, limit=, offset=)`（最近動過的在前）、`owner_count(owner_id)`；
  表在第一次用到時才建。都是同步的，呼叫端丟執行緒。
- `load_thread_ids(store=)`：從資料庫載入乾爹串的 id 到記憶體（啟動時，丟到執行緒）；讀不到記一筆警告、回 False。
- `remember_thread(thread_id)`／`forget_thread(thread_id)`：開串、刪串時更新記憶體裡的集合。
- `is_sponsor_thread(channel_id, parent_id=None)`：這個頻道是不是乾爹串。
- `SPONSOR_CHANNEL_KEY`：乾爹頻道在 config.json 的 key；`SponsorStoreError`：連不上資料庫、SQL 出錯。

規則：
- 乾爹串的內容不存、不外送：所有存訊息、外送訊息的入口一開頭就問 `is_sponsor_thread`，是就不處理
  （守衛 `test_shared_conventions` 列出每個訊息事件的入口：要嘛問過它，要嘛寫明為什麼不用問）。
- 兩個條件任一成立就算：id 在集合裡，或上層頻道是乾爹頻道。封存的討論串不在 Discord 快取裡，訊息、編輯、刪除、
  表情事件拿不到上層頻道，只有 id 集合認得出來；集合在重啟後要從資料庫載回，載入失敗時上層頻道還認得出開著的串。
- 只增刪這張表自己的列；刪串時整列刪掉（花費留在 Claude 用量帳）。之後加欄位要另寫 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`。
"""
from __future__ import annotations

import functools
import logging
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Optional, TypeVar

import psycopg2

from sys_settings.llm_settings import LLMServiceSettings
from utils.utils import ChannelConfig

logger = logging.getLogger(__name__)
T = TypeVar("T")

#: 乾爹頻道（放面板、開私人討論串的那個文字頻道）在 config.json 的 key
SPONSOR_CHANNEL_KEY = "sponsor_channel_id"

_TABLE = "sponsor_threads"
_DDL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
  thread_id      BIGINT PRIMARY KEY,
  guild_id       BIGINT NOT NULL,
  owner_id       BIGINT NOT NULL,
  model          TEXT NOT NULL,
  created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
  last_active_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS {_TABLE}_owner_idx ON {_TABLE} (owner_id, last_active_at);
"""
_SQL_ADD = (f"INSERT INTO {_TABLE} (thread_id, guild_id, owner_id, model, created_at, last_active_at)"
            " VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (thread_id) DO NOTHING")
_SQL_DELETE = f"DELETE FROM {_TABLE} WHERE thread_id = %s"
_SQL_ALL_IDS = f"SELECT thread_id FROM {_TABLE}"
_COLUMNS = "thread_id, guild_id, owner_id, model, created_at, last_active_at"
_SQL_GET = f"SELECT {_COLUMNS} FROM {_TABLE} WHERE thread_id = %s"
_SQL_TOUCH = f"UPDATE {_TABLE} SET last_active_at = %s WHERE thread_id = %s"
_SQL_SET_MODEL = f"UPDATE {_TABLE} SET model = %s WHERE thread_id = %s"
_SQL_OWNER = (f"SELECT {_COLUMNS} FROM {_TABLE} WHERE owner_id = %s"
              " ORDER BY last_active_at DESC, thread_id DESC LIMIT %s OFFSET %s")
_SQL_OWNER_COUNT = f"SELECT count(*) FROM {_TABLE} WHERE owner_id = %s"

#: 沒注入資料庫時用哪個連線；測試模式換成直接丟錯（test/__init__.py），漏了替身的測試碰不到正式的表
_default_db: Callable[[], Any] = LLMServiceSettings
#: 記憶體裡的乾爹串 id（每則訊息都要問，不能每次查資料庫）
_thread_ids: set[int] = set()
_ids_lock = threading.Lock()


class SponsorStoreError(RuntimeError):
    """連不上資料庫、SQL 出錯。"""


@dataclass(frozen=True)
class SponsorThread:
    thread_id: int
    guild_id: int
    owner_id: int
    #: 這串用哪顆 Claude 模型（乾爹在第一則的選單選，之後不每句切換）
    model: str
    created_at: datetime
    last_active_at: datetime


def _db_errors(fn: Callable[..., T]) -> Callable[..., T]:
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except psycopg2.Error as exc:
            first_line = (str(exc).strip().splitlines() or [""])[0]
            raise SponsorStoreError(f"{type(exc).__name__}: {first_line}"[:200]) from exc
    return wrapper


class SponsorStore:
    def __init__(self, db: Any = None) -> None:
        #: 有 `pgvector_cursor(commit=)` 的物件（`LLMServiceSettings`）；測試換成假的
        self._db = db
        self._ready = False
        self._lock = threading.Lock()

    def _cursor(self, *, commit: bool = False):
        return (self._db or _default_db()).pgvector_cursor(commit=commit)

    def _ensure_table(self) -> None:
        with self._lock:
            if self._ready:
                return
            with self._cursor(commit=True) as cur:
                cur.execute(_DDL)
            self._ready = True

    @_db_errors
    def add(self, thread: SponsorThread) -> None:
        self._ensure_table()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_ADD, (thread.thread_id, thread.guild_id, thread.owner_id, thread.model,
                                   thread.created_at, thread.last_active_at))
        remember_thread(thread.thread_id)

    @_db_errors
    def delete(self, thread_id: int) -> None:
        self._ensure_table()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_DELETE, (thread_id,))
        forget_thread(thread_id)

    @_db_errors
    def all_ids(self) -> set[int]:
        self._ensure_table()
        with self._cursor() as cur:
            cur.execute(_SQL_ALL_IDS)
            return {int(row[0]) for row in cur.fetchall()}

    @_db_errors
    def get(self, thread_id: int) -> Optional[SponsorThread]:
        self._ensure_table()
        with self._cursor() as cur:
            cur.execute(_SQL_GET, (int(thread_id),))
            row = cur.fetchone()
        return _thread(row) if row else None

    @_db_errors
    def touch(self, thread_id: int, at: datetime) -> None:
        self._ensure_table()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_TOUCH, (at, int(thread_id)))

    @_db_errors
    def set_model(self, thread_id: int, model: str) -> None:
        self._ensure_table()
        with self._cursor(commit=True) as cur:
            cur.execute(_SQL_SET_MODEL, (model, int(thread_id)))

    @_db_errors
    def owner_threads(self, owner_id: int, *, limit: int, offset: int = 0) -> list[SponsorThread]:
        self._ensure_table()
        with self._cursor() as cur:
            cur.execute(_SQL_OWNER, (int(owner_id), limit, offset))
            return [_thread(row) for row in cur.fetchall()]

    @_db_errors
    def owner_count(self, owner_id: int) -> int:
        self._ensure_table()
        with self._cursor() as cur:
            cur.execute(_SQL_OWNER_COUNT, (int(owner_id),))
            return int(cur.fetchone()[0])


def _thread(row) -> SponsorThread:
    thread_id, guild_id, owner_id, model, created_at, last_active_at = row
    return SponsorThread(thread_id=int(thread_id), guild_id=int(guild_id), owner_id=int(owner_id), model=str(model),
                         created_at=created_at, last_active_at=last_active_at)


def load_thread_ids(store: Optional[SponsorStore] = None) -> bool:
    """從資料庫載入乾爹串的 id（同步，啟動時丟到執行緒）；讀不到記一筆警告、回 False，集合維持原樣。"""
    try:
        ids = (store or SponsorStore()).all_ids()
    except SponsorStoreError as exc:
        logger.warning("乾爹串：從資料庫載入討論串 id 失敗，只靠上層頻道認：%s", exc)
        return False
    with _ids_lock:
        _thread_ids.update(ids)
    logger.info("乾爹串：載入 %d 個討論串 id", len(ids))
    return True


def remember_thread(thread_id: int) -> None:
    with _ids_lock:
        _thread_ids.add(int(thread_id))


def forget_thread(thread_id: int) -> None:
    with _ids_lock:
        _thread_ids.discard(int(thread_id))


def is_sponsor_thread(channel_id: Any, parent_id: Any = None) -> bool:
    """這個頻道是不是乾爹串：id 在集合裡，或上層頻道是乾爹頻道（綁了才算）。"""
    try:
        cid = int(channel_id)
    except (TypeError, ValueError):
        return False
    if cid in _thread_ids:
        return True
    if parent_id is None:
        return False
    configured = ChannelConfig.configured_id(SPONSOR_CHANNEL_KEY, caller="sponsor_store")
    try:
        return int(parent_id) == configured    # 沒綁時 configured 是 None，不會相等
    except (TypeError, ValueError):
        return False
