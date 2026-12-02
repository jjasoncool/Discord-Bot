"""Postgres 一般表（不是 LlamaIndex 的向量表）的存放共用的機制：取連線、建表語句每個行程只跑一次、資料庫套件的例外換成
各存放自己的例外、測試沒注入替身時碰不到正式的庫。

架構定位：基礎層（`utils`）。依賴 `sys_settings.llm_settings`（pgvector 那個 Postgres 的連線）、`sys_settings.pgvector_settings`
  （分區）、psycopg2；不 import discord。上層：各存放類別（`services.claude_usage.ClaudeLedger`、`services.hermes_jobs.HermesJobStore`、
  `services.claude_documents.DocumentStore`、`llm.storage.sponsor_store.SponsorStore`、`llm.storage.image_text_store.ImageTextStore`、
  `llm.storage.knowledge_store.KnowledgeStore`）。

介面：
- `PgStore(db=None)`：存放類別的基底。子類別給 `DDL`（建表語句）與 `SCHEMA`（表建在哪個分區；舊表還在 public 的給 None）；
  `_cursor(commit=)` 取連線（`db` 是有 `pgvector_cursor(commit=)` 的物件，平常是 `LLMServiceSettings`，測試換成假的）；
  `_ensure_tables()` 在第一次讀寫前建分區與表。
- `db_errors(錯誤類別)`：裝飾讀寫方法，psycopg2 的例外換成那個類別（訊息是 `describe(exc)`，原本的留在 `__cause__`）。
- `describe(exc)`：例外的種類加第一行訊息，最多 200 字（給 log 與群主看）。
- `default_db`：沒注入資料庫時用的連線；測試模式（`test/__init__.py`）換成直接丟錯。

規則：
- 建表語句在正式的庫上每個行程只跑一次（同一份語句記一次，各存放開幾個實例都一樣，狀態面板每次重測都 new 一個也不會再建）；
  注入的連線（測試的假資料庫）每個實例自己記，換一個假的就再跑一次。建表失敗不記，下一次讀寫再試。
- 分區在建表前、同一個交易裡先建（`CREATE SCHEMA IF NOT EXISTS`，另一條語句）；表的名字由子類別的 SQL 自己寫全名
  （`pgvector_settings.qualified`），索引名不能帶分區、建在表所在的分區。
"""
from __future__ import annotations

import functools
import threading
from typing import Any, Callable, Optional, TypeVar

import psycopg2

from sys_settings.llm_settings import LLMServiceSettings
from sys_settings.pgvector_settings import SCHEMAS

T = TypeVar("T")

#: 沒注入資料庫時用哪個連線；測試模式換成直接丟錯（test/__init__.py），漏了替身的測試碰不到正式的表
default_db: Callable[[], Any] = LLMServiceSettings
#: 正式的庫上已經跑過的（分區, 建表語句）
_created: set[tuple[Optional[str], str]] = set()
_lock = threading.Lock()


def describe(exc: BaseException) -> str:
    first_line = (str(exc).strip().splitlines() or [""])[0]
    return f"{type(exc).__name__}: {first_line}"[:200]


def db_errors(error: type[Exception]) -> Callable[[Callable[..., T]], Callable[..., T]]:
    def decorate(fn: Callable[..., T]) -> Callable[..., T]:
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except psycopg2.Error as exc:
                raise error(describe(exc)) from exc
        return wrapper
    return decorate


class PgStore:
    #: 建表語句（子類別給）
    DDL: str = ""
    #: 表建在哪個分區；None＝還在 public 的舊表
    SCHEMA: Optional[str] = None

    def __init__(self, db: Any = None) -> None:
        if self.SCHEMA is not None and self.SCHEMA not in SCHEMAS:
            raise ValueError(f"不認得的分區：{self.SCHEMA!r}")
        self._db = db
        self._ready = False

    def _cursor(self, *, commit: bool = False):
        return (self._db or default_db()).pgvector_cursor(commit=commit)

    def _ensure_tables(self) -> None:
        key = (self.SCHEMA, self.DDL)
        with _lock:
            if self._ready or (self._db is None and key in _created):
                return
            with self._cursor(commit=True) as cur:
                if self.SCHEMA:
                    cur.execute(f"CREATE SCHEMA IF NOT EXISTS {self.SCHEMA}")
                cur.execute(self.DDL)
            self._ready = True
            if self._db is None:
                _created.add(key)
