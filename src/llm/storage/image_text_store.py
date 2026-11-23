"""圖上讀出來的文字的存放：讀過的圖不必再讀一次（pgvector 那個 Postgres 裡的一張普通表）。

架構定位：服務層（`llm.storage.image_text_store`），只依賴標準庫與 `sys_settings.llm_settings` 的連線；不 import discord。
  上層：一篇文章的圖（`llm.retrievers.images.document_images`）。下層：`LLMServiceSettings.pgvector_cursor`。

介面：
- `ImageText`：一張圖的結果（網址、文字、用什麼讀的、狀態、細節）。
- `ImageTextStore.get_many(urls)`：這些網址裡讀過的 → {網址: ImageText}。
- `ImageTextStore.get_by_hash(content_hash)`：同一個檔案（內容雜湊相同）在別的網址讀過的那一筆；沒有回 None。
- `ImageTextStore.put(item)`：存一筆；同一個網址已經有就換成新的（失敗紀錄也照 `item` 的值，讀到了就是清掉）。
- `ImageTextStore.record_failure(url, doc_id, fail_count=, fail_kind=, fail_reason=, retry_at=)`：記一次抓不到；
  已經有那一列（含讀好的字）只改失敗紀錄，沒有就新增一列狀態 `failed`。
- `ImageTextStore.check_writable()`：真的試寫一列再撤回（交易不提交）：群主重測「存放」用，能讀不能寫也測得出來。
- `image_key(url)`：網址的鍵（雜湊）。
- `ImageStoreError`：連不上資料庫、SQL 出錯（上層據此通知群主：讀到的字存不起來）。

規則：
- 都是同步函式（psycopg2）：async 呼叫端丟到執行緒。
- 連不上、SQL 出錯照樣往外丟（換成 `ImageStoreError`，上層不必認得資料庫套件的例外）：這次不用存放還是回錯誤，
  由讀圖工具決定。
- 只新增與更新這張表自己的列，不刪。表在第一次用到時才建（每個行程一次；在 bot 開著時刪表，要重啟才會重建）。
- 之後加欄位：建表語句只在表不存在時有用，已經建好的表要另外寫 `ALTER TABLE … ADD COLUMN IF NOT EXISTS`。
- 失敗紀錄的種類與等多久再試由上層（`document_images`）決定，這裡只照值存。

例外與決策：
- 鍵是圖片網址，不是文件：巴哈同一樓的圖換掉時文件不算變動，用文件當鍵會留下舊圖的字。這幾個圖床的網址不會換內容
  （巴哈是雜湊檔名、官網是時間戳加亂碼、imgur 是固定代號），所以不用下載就能查。另存內容的 SHA-256：同一個檔案
  貼在別的網址時，下載後比對就能沿用。不用「長得像」的比對：一圖流攻略是同一個模板，不同角色的圖很像，會拿錯字。
- 放資料庫不放檔案：情報搜尋在另一個容器，之後要把圖上的字放進索引時讀得到同一份。
- `status`：`ok` 有讀到字、`empty` 圖上沒有字、`skipped` 太小、太大或動圖所以沒讀、`failed` 只有抓不到的紀錄、
  還沒讀到過。前三種存了就不必再下載一次；`failed` 照失敗紀錄的時間再試。
- 不用 `doc_id` 查：一篇有哪些圖每次從 scraper 的資料庫現取網址。同一張圖在幾篇文章裡只有一列，`doc_id` 只記
  第一次讀到它的那篇，給人查問題用。
- 存的是照官網校正名稱之前的字，另記讀法（`method`）：名單會變、讀法會改，拿出來時再校正、讀法不同就重讀，
  不必手動清這張表。
"""
from __future__ import annotations

import functools
import hashlib
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Optional, TypeVar

import psycopg2

from sys_settings.llm_settings import LLMServiceSettings

T = TypeVar("T")

_TABLE = "image_texts"

_DDL = f"""
CREATE TABLE IF NOT EXISTS {_TABLE} (
  image_key  TEXT PRIMARY KEY,
  image_url  TEXT NOT NULL,
  doc_id     TEXT NOT NULL,
  text       TEXT NOT NULL,
  engine     TEXT NOT NULL,
  model      TEXT NOT NULL,
  status     TEXT NOT NULL,
  detail     JSONB NOT NULL DEFAULT '{{}}'::jsonb,
  content_hash TEXT NOT NULL DEFAULT '',
  method     TEXT NOT NULL DEFAULT '',
  organized  TEXT NOT NULL DEFAULT '',
  fail_count INTEGER NOT NULL DEFAULT 0,
  fail_kind  TEXT NOT NULL DEFAULT '',
  fail_reason TEXT NOT NULL DEFAULT '',
  retry_at   TIMESTAMPTZ,
  created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS {_TABLE}_content_hash_idx ON {_TABLE} (content_hash) WHERE content_hash <> '';
"""

_COLUMNS = ("image_url, doc_id, text, engine, model, status, detail, content_hash, method, organized,"
            " fail_count, fail_kind, fail_reason, retry_at")
#: 狀態：只有抓不到的紀錄、還沒讀到過
FAILED = "failed"
#: 試寫用的網址（不是任何圖床，撤回後不留）
_WRITE_CHECK_URL = "https://write-check.invalid/image-text-store"


@dataclass(frozen=True)
class ImageText:
    image_url: str
    doc_id: str
    text: str
    #: 用什麼讀的：`ocr`（讀字模型＋主模型整理）、`vision`（主模型自己看圖）、`none`（沒讀）
    engine: str
    model: str
    status: str
    #: 切了幾塊、硬切幾刀、照官網改了哪些名稱這類細節，查問題用
    detail: dict[str, Any] = field(default_factory=dict)
    #: 圖片內容的 SHA-256（十六進位）；沒下載到內容的是空字串
    content_hash: str = ""
    #: 用哪種讀法讀的（`reader.read_method`）：和現在的讀法不同，上層會重讀
    method: str = ""
    #: 主模型對照縮圖把 `text` 分段後的字（「看原圖分段」做過才有）；重讀時清掉
    organized: str = ""
    #: 抓不到的紀錄：連續幾次、哪一種、原因、這個時間之前不再試（沒有失敗時是 0、空字串、None）
    fail_count: int = 0
    fail_kind: str = ""
    fail_reason: str = ""
    retry_at: Optional[datetime] = None


class ImageStoreError(RuntimeError):
    """存放出錯：連不上資料庫、SQL 出錯（表被刪了也是）。"""


def _store_errors(fn: Callable[..., T]) -> Callable[..., T]:
    """資料庫套件的例外換成 `ImageStoreError`（原本的留在 `__cause__`）。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except psycopg2.Error as exc:
            first_line = (str(exc).strip().splitlines() or [""])[0]
            raise ImageStoreError(f"{type(exc).__name__}: {first_line}"[:200]) from exc
    return wrapper


def image_key(url: str) -> str:
    return hashlib.sha1(url.encode("utf-8")).hexdigest()


class ImageTextStore:
    def __init__(self, settings: Optional[LLMServiceSettings] = None) -> None:
        self._settings = settings
        self._ready = False
        self._lock = threading.Lock()

    def _cursor(self, *, commit: bool = False):
        return (self._settings or LLMServiceSettings()).pgvector_cursor(commit=commit)

    def _ensure_table(self) -> None:
        with self._lock:
            if self._ready:
                return
            with self._cursor(commit=True) as cur:
                cur.execute(_DDL)
            self._ready = True

    @_store_errors
    def get_many(self, urls: list[str]) -> dict[str, ImageText]:
        if not urls:
            return {}
        self._ensure_table()
        keys = [image_key(url) for url in urls]
        with self._cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE image_key = ANY(%s)", (keys,))
            rows = cur.fetchall()
        return {item.image_url: item for item in map(_row_to_item, rows)}

    @_store_errors
    def get_by_hash(self, content_hash: str) -> Optional[ImageText]:
        if not content_hash:
            return None
        self._ensure_table()
        with self._cursor() as cur:
            cur.execute(f"SELECT {_COLUMNS} FROM {_TABLE} WHERE content_hash = %s ORDER BY created_at DESC LIMIT 1",
                        (content_hash,))
            rows = cur.fetchall()
        return _row_to_item(rows[0]) if rows else None

    @_store_errors
    def check_writable(self) -> None:
        """試寫一列再撤回：借的是不提交的連線，關掉時整段撤回，表裡不會留下這一列。"""
        self._ensure_table()
        with self._cursor() as cur:
            cur.execute(
                f"INSERT INTO {_TABLE} (image_key, {_COLUMNS})"
                f" VALUES (%s, %s, '', '', 'none', '', '{FAILED}', '{{}}'::jsonb, '', '', '', 0, '', '', NULL)"
                " ON CONFLICT (image_key) DO NOTHING",
                (image_key(_WRITE_CHECK_URL), _WRITE_CHECK_URL),
            )

    @_store_errors
    def put(self, item: ImageText) -> None:
        self._ensure_table()
        with self._cursor(commit=True) as cur:
            cur.execute(
                f"INSERT INTO {_TABLE} (image_key, {_COLUMNS})"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s, %s, %s)"
                " ON CONFLICT (image_key) DO UPDATE SET doc_id = EXCLUDED.doc_id, text = EXCLUDED.text,"
                " engine = EXCLUDED.engine, model = EXCLUDED.model, status = EXCLUDED.status,"
                " detail = EXCLUDED.detail, content_hash = EXCLUDED.content_hash, method = EXCLUDED.method,"
                " organized = EXCLUDED.organized, fail_count = EXCLUDED.fail_count, fail_kind = EXCLUDED.fail_kind,"
                " fail_reason = EXCLUDED.fail_reason, retry_at = EXCLUDED.retry_at, created_at = now()",
                (image_key(item.image_url), item.image_url, item.doc_id, item.text, item.engine, item.model,
                 item.status, json.dumps(item.detail, ensure_ascii=False), item.content_hash, item.method,
                 item.organized, item.fail_count, item.fail_kind, item.fail_reason, item.retry_at),
            )

    @_store_errors
    def record_failure(self, url: str, doc_id: str, *, fail_count: int, fail_kind: str, fail_reason: str,
                       retry_at: datetime) -> None:
        self._ensure_table()
        with self._cursor(commit=True) as cur:
            cur.execute(
                f"INSERT INTO {_TABLE} (image_key, {_COLUMNS})"
                f" VALUES (%s, %s, %s, '', 'none', '', '{FAILED}', '{{}}'::jsonb, '', '', '', %s, %s, %s, %s)"
                " ON CONFLICT (image_key) DO UPDATE SET fail_count = EXCLUDED.fail_count,"
                " fail_kind = EXCLUDED.fail_kind, fail_reason = EXCLUDED.fail_reason, retry_at = EXCLUDED.retry_at",
                (image_key(url), url, doc_id, fail_count, fail_kind, fail_reason, retry_at),
            )


def _row_to_item(row: tuple) -> ImageText:
    (image_url, doc_id, text, engine, model, status, detail, content_hash, method, organized,
     fail_count, fail_kind, fail_reason, retry_at) = row
    if isinstance(detail, str):
        detail = json.loads(detail or "{}")
    return ImageText(image_url, doc_id, text, engine, model, status, detail or {}, content_hash or "", method or "",
                     organized or "", int(fail_count or 0), fail_kind or "", fail_reason or "", retry_at)
