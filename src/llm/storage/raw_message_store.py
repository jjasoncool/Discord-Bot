"""Discord 原始訊息備份：每則訊息、編輯、刪除、表情反應全量寫進 postgres 的 discord_messages_raw 表。

架構定位：功能層（`llm/storage`），吃 Discord 訊息物件、寫資料庫。和 `store_chat`（篩選後的語意索引）並列、互不依賴；
raw 表是備份層，也是互動（反應）的真相來源。
  - 上層（誰呼叫）：`discord_bot` 的 on_message／on_message_edit／on_raw_reaction_add／remove（各自的 `enqueue_*`；
    on_message 另外在滿門檻時 `flush_raw_buffer`）、on_raw_message_delete（`record_deletion`）、on_ready（用
    `utils.background_tasks.periodic` 定期呼叫 `flush_raw_buffer`、`prime_delete_audit`）與停機收尾（`MyBot.close` 呼叫 `flush_raw_buffer`）；要看一則訊息被按了多少反應的功能查
    `get_reaction_salience`。`llm.storage.chat_index_backfill` 直接讀 discord_messages_raw 表，從這裡補寫聊天向量庫漏掉的訊息。
  - 下層（呼叫誰）：psycopg2 連線池（獨立 pool，不和 pgvector 的 LlamaIndex 共用）、`sys_settings.llm_settings.pg_savepoint`、
    `llm.preprocess.sticker_cache`、Discord 的審核日誌（`guild.audit_logs`，要有檢視審核日誌權限）。

介面：`enqueue_raw_message`、`enqueue_raw_edit`、`record_deletion`（刪除事件：判斷誰刪的再排進寫入）／`enqueue_raw_delete`、
  `prime_delete_audit`（上線時記審核日誌的基準）、`enqueue_reaction_change`、`should_trigger_flush`、
  `flush_raw_buffer`、`get_reaction_salience`、`buffer_sizes`／`total_buffer_size`；
  讀：`channel_keys`（頻道 → 表裡的 channel_id／thread_id）、`recent_deletions`、`rows_around`、`original_texts`、
  `messages_by_id`（這幾則的頻道、作者、內容、時間、有沒有被刪；同步，夜間資料庫收群內流行語用）、
  `pending_deleted_ids`（收到刪除事件、還沒寫進資料庫的訊息 id）
  （給 `llm.storage.deleted_and_edited`，篩選與組字在那邊）。

規則：四種事件各自一個緩衝；新訊息進來時任一緩衝滿 50 則就寫一批，另外每 60 秒定期寫（反應要夠即時），單次 flush 合併處理；
  純 SQL、不算 embedding；刪除是軟刪（is_deleted=TRUE），刪除時間記收到事件的時刻、不是寫入那一批的時刻；還沒寫進去就被刪的
  照樣寫入再標成已刪（同一批裡新增先於刪除），發出後馬上刪掉的才留得下來。編輯蓋掉 content，但第一次改之前的原文
  留在 original_content（之後再改不覆蓋；文字沒變的編輯事件不算），還沒寫進去就被改的也留得下。
  誰刪的記在 deleted_by：審核日誌對上的（管理員或 bot 刪別人的）記那人的 id，沒對上＝作者自己刪的、記作者 id，
  判斷不了記 NULL。說出偷刪了什麼只能用作者自己刪的，NULL 一律當成不能講。
  一批在同一個交易裡逐筆寫，每筆各自一個保存點：這筆自己的資料寫不進去（內容不合法、違反限制）只略過這筆、記 WARNING
  （只記錯誤的第一行，PostgreSQL 的 DETAIL／CONTEXT 會帶出訊息內容）；連線斷掉換一條連線整批重寫一次；
  權限、表不見這類每筆都會失敗的錯誤整批往外丟。統計是 commit 之後真的寫進去的筆數，另記略過幾筆。
  聊天向量庫的補寫照 channel_id／thread_id 的拆法與 stickers、tenor_gifs 的內容組文字：改這些欄位的語意時，
  要一起改 `chat_index_backfill.build_items`，不然補寫的文字會和即時寫入的不一樣。

例外與決策：表結構由 `src/scripts/create_raw_messages_table.sql` 手動建，程式不建表也不加欄位；後來才加的欄位
  （`ADDED_COLUMNS`）正式表上還沒有時，那幾欄先不寫、其餘照常，記一次 ERROR。
  連不上（換連線也失敗）時這批就丟了，不放回緩衝。放回要同時有緩衝上限、同時只跑一個 flush、失敗後暫停滿門檻
  觸發，少了這三件，資料庫停著時每則新訊息都會開一個 flush、各佔一條執行緒，放回的反應與編輯還可能被舊的蓋回去。
"""

from __future__ import annotations

import asyncio
import functools
import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Literal, Optional

import discord
import psycopg2
from psycopg2.errors import ProgramLimitExceeded
from psycopg2.pool import ThreadedConnectionPool

from llm.preprocess.sticker_cache import get_sticker_text
from sys_settings.llm_settings import LLMServiceSettings, pg_savepoint

logger = logging.getLogger(__name__)

#: 這一筆自己的資料寫不進去：內容不合法（22 類，例如 jsonb 裡的 \u0000）、違反限制（23 類）、超過上限（54000；psycopg2
#: 把它歸在 OperationalError，要單獨列出來）。只略過這筆；其他資料庫錯誤（連線、權限、表不見）每一筆都會一樣失敗，
#: 整批往外丟交給 `_sync_flush`
_ROW_DATA_ERRORS = (psycopg2.DataError, psycopg2.IntegrityError, ProgramLimitExceeded)

_EMPTY_STATS = {"inserted": 0, "updated": 0, "deleted": 0, "reactions_applied": 0, "failed": 0}

# ========== 設定 ==========

RAW_FLUSH_THRESHOLD = 50        # 任一 buffer 達到此量立即觸發 flush
RAW_FLUSH_INTERVAL_SECONDS = 60  # 定時 flush 週期（reaction 要夠即時）

_POOL_MIN_CONN = 1
_POOL_MAX_CONN = 4

# 匹配 Tenor GIF URL（訊息 embed 裡的 url）
_TENOR_URL_PATTERN = re.compile(r"tenor\.com/view/", re.IGNORECASE)

# ========== 模組狀態 ==========

# 四種事件的獨立 buffer
_insert_buffer: list[dict] = []
_edit_buffer: list[dict] = []
_delete_buffer: list[tuple[str, str, str | None]] = []   # (message_id, 收到刪除事件的時刻 ISO 字串, 誰刪的)
_reaction_buffer: list[dict] = []     # reaction 事件原始列表

_buffer_lock = asyncio.Lock()

#: 表建好之後才加的欄位（建表腳本結尾的 ALTER TABLE）：original_content＝第一次編輯前的原文、deleted_by＝誰刪的
ADDED_COLUMNS = ("original_content", "deleted_by")
_ADDED_COLUMNS_RECHECK_SECONDS = 600
_added_columns: frozenset[str] | None = None    # 正式表上已經有的；None＝還沒查過
_added_columns_checked_at = 0.0

_pool: ThreadedConnectionPool | None = None
_pool_lock = threading.Lock()


def _get_pool() -> ThreadedConnectionPool:
    """延遲建立 connection pool，跨 flush 共用。"""
    global _pool
    if _pool is not None:
        return _pool
    with _pool_lock:
        if _pool is not None:
            return _pool
        settings = LLMServiceSettings()
        _pool = ThreadedConnectionPool(
            minconn=_POOL_MIN_CONN,
            maxconn=_POOL_MAX_CONN,
            host=settings.pgvector_host,
            port=settings.pgvector_port,
            dbname=settings.pgvector_db,
            user=settings.pgvector_user,
            password=settings.pgvector_password,
        )
        logger.info(
            "raw_message_store: connection pool 建立 (min=%d max=%d)",
            _POOL_MIN_CONN, _POOL_MAX_CONN,
        )
        return _pool


# ========== 訊息結構化解析 ==========

def _extract_stickers(msg: discord.Message) -> list[dict] | None:
    """從 msg.stickers 抽出結構化資料。None 表示無貼圖。"""
    if not msg.stickers:
        return None
    result = []
    for s in msg.stickers:
        # StickerFormatType 是 enum；取 .value 才是 int。
        # 兼容未來 discord.py 回傳直接是 int 的情況。
        fmt = getattr(s, "format", None)
        fmt_raw = getattr(fmt, "value", fmt)
        try:
            format_type = int(fmt_raw) if fmt_raw is not None else 0
        except (TypeError, ValueError):
            format_type = 0

        entry: dict[str, Any] = {
            "id": str(s.id),
            "name": s.name,
            "format_type": format_type,
        }
        # 如果 sticker_cache 有描述就補上；去掉 [貼圖：xxx] 外層包裝
        desc = get_sticker_text(s)
        if desc:
            desc = desc.strip()
            if desc.startswith("[貼圖：") and desc.endswith("]"):
                desc = desc[len("[貼圖："):-1]
            entry["description"] = desc
        result.append(entry)
    return result if result else None


def _extract_tenor_gifs(msg: discord.Message) -> list[dict] | None:
    """從 msg.embeds 抽出 Tenor GIF（只記 url/title/description）。"""
    if not msg.embeds:
        return None
    result = []
    for embed in msg.embeds:
        url = embed.url or ""
        if not _TENOR_URL_PATTERN.search(url):
            continue
        entry: dict[str, Any] = {"url": url}
        if embed.title:
            entry["title"] = embed.title
        if embed.description:
            entry["description"] = embed.description[:200]
        result.append(entry)
    return result if result else None


def _has_non_tenor_embed(msg: discord.Message) -> bool:
    """訊息是否有 Tenor 以外的 embed（連結預覽等）。"""
    if not msg.embeds:
        return False
    for embed in msg.embeds:
        url = embed.url or ""
        if not _TENOR_URL_PATTERN.search(url):
            return True
    return False


def channel_keys(channel) -> tuple[str, str | None]:
    """頻道 → 表裡的 (channel_id, thread_id)。寫入與查詢共用這一份，兩邊才對得上。

    討論串：channel_id＝上層頻道、thread_id＝討論串本身；其他：channel_id＝頻道本身、thread_id＝None。
    """
    if isinstance(channel, discord.Thread):
        parent_id = getattr(channel, "parent_id", None)
        if parent_id:
            return str(parent_id), str(channel.id)
        # 防禦：parent_id 取不到就退而求其次
        return str(channel.id), str(channel.id)
    return str(channel.id), None


def _resolve_channel_thread(msg: discord.Message) -> tuple[str, str | None]:
    return channel_keys(msg.channel)


def _build_row(msg: discord.Message) -> dict:
    """把 discord.Message 拆解成 raw 表欄位 dict（供 INSERT/UPDATE 使用）。"""
    channel_id, thread_id = _resolve_channel_thread(msg)
    return {
        "message_id": str(msg.id),
        "guild_id": str(msg.guild.id) if msg.guild else "",
        "channel_id": channel_id,
        "thread_id": thread_id,
        "author_id": str(msg.author.id),
        "content": msg.content or "",
        "stickers": _extract_stickers(msg),
        "tenor_gifs": _extract_tenor_gifs(msg),
        "has_attachment": bool(msg.attachments),
        "has_embed": _has_non_tenor_embed(msg),
        "created_at": msg.created_at.isoformat(),
        "edited_at": msg.edited_at.isoformat() if msg.edited_at else None,
        "reply_to_id": (
            str(msg.reference.message_id)
            if msg.reference and msg.reference.message_id
            else None
        ),
        "mention_count": len(msg.mentions),
        "mentioned_users": [str(u.id) for u in msg.mentions] if msg.mentions else None,
        "original_content": None,
    }


# ========== 公開 API（被 discord_bot 事件呼叫）==========

def enqueue_raw_message(msg: discord.Message) -> None:
    """on_message 呼叫：全量寫入 raw 表（bot 訊息除外）。

    任何欄位抽取失敗都只 log、不 raise，避免污染 on_message 事件流。
    """
    if msg.author.bot:
        return
    try:
        row = _build_row(msg)
    except Exception as exc:
        logger.warning(
            "raw_message_store enqueue_raw_message 建列失敗 mid=%s: %s",
            getattr(msg, "id", "?"), exc,
        )
        return
    _insert_buffer.append(row)


def enqueue_raw_edit(after: discord.Message) -> None:
    """on_message_edit 呼叫：content/embeds/stickers 更新。

    若訊息還在 _insert_buffer（尚未落盤），直接原地替換，不排入 edit_buffer。
    """
    if after.author.bot:
        return
    mid = str(after.id)
    try:
        new_row = _build_row(after)
    except Exception as exc:
        logger.warning(
            "raw_message_store enqueue_raw_edit 建列失敗 mid=%s: %s",
            mid, exc,
        )
        return
    for i, row in enumerate(_insert_buffer):
        if row["message_id"] == mid:
            new_row["original_content"] = _original_before(row, new_row)
            _insert_buffer[i] = new_row
            return
    _edit_buffer.append(new_row)


def _original_before(old: dict, new: dict) -> str | None:
    """還沒寫進去就被改的訊息（修錯字多在 10 秒內）：記下第一次改之前的原文，已經記過就沿用；
    文字沒變（Discord 載入連結預覽也會送編輯事件）不算改。"""
    if old.get("original_content") is not None:
        return old["original_content"]
    return old["content"] if old["content"] != new["content"] else None


def enqueue_raw_delete(message_id: int | str, *, deleted_at: str | None = None,
                       deleted_by: str | None = None) -> None:
    """軟刪標記（`record_deletion` 判斷完誰刪的再叫）。`deleted_at` 沒給＝現在；`deleted_by`：`DELETED_BY_AUTHOR`、
    刪的人的 id，或 None＝不知道。

    還在 _insert_buffer 的訊息不拿掉：同一批裡新增先寫、刪除後標，發出後幾秒就刪的也留得下內容與刪除時間。
    """
    at = deleted_at or datetime.now(timezone.utc).isoformat()
    _delete_buffer.append((str(message_id), at, deleted_by))


# ========== 誰刪的（審核日誌）==========

def pending_deleted_ids() -> set[str]:
    """已經收到刪除事件、還沒寫進資料庫的訊息 id。

    刪除記號是批次寫的，資料庫要過一會才看得到；要馬上知道「這則被刪了沒」的讀取端（聊天紀錄搜尋）拿這份補上。
    判斷誰刪的那兩秒內還不在這裡。
    """
    return {message_id for message_id, _at, _by in _delete_buffer}


#: 作者自己刪的。事件當下不一定知道作者是誰，緩衝裡先放這個記號，寫入時換成那一列的 author_id
DELETED_BY_AUTHOR = "author"
#: Discord 寫審核日誌和送刪除事件幾乎同時，等一下再讀才看得到這次的紀錄
AUDIT_WAIT_SECONDS = 2.0
#: 每次讀最近幾筆「刪了別人的訊息」紀錄；同一筆紀錄只會在剛建立後的幾分鐘內累加，舊的不必看
AUDIT_LOOKBACK = 25
_AUDIT_TIMEOUT_SECONDS = 10.0
_audit_claimed: dict[int, dict[int, int]] = {}   # 伺服器 id → {紀錄 id: 已經對上幾則刪除}；有這個伺服器＝基準記好了
_audit_lock = asyncio.Lock()
_sleep = asyncio.sleep   # 測試換成不真的睡


async def prime_delete_audit(guild: discord.Guild) -> None:
    """記下審核日誌裡現有的刪除紀錄與則數當基準，之後多出來的才算新的刪除。bot 上線時對每個伺服器叫一次；
    記好了就不再記（重新連線也會觸發 on_ready）。"""
    async with _audit_lock:
        if guild.id in _audit_claimed:
            return
        entries = await _recent_delete_entries(guild)
        _audit_claimed[guild.id] = {entry.id: entry.extra.count for entry in entries}


async def record_deletion(guild: discord.Guild | None, message_id: int, channel_id: int,
                          author_id: int | None = None) -> None:
    """on_raw_message_delete 呼叫：記下刪除的時刻，等審核日誌寫好再判斷是誰刪的，然後排進寫入。

    判斷不了（不在伺服器裡、表裡沒有這則、基準還沒記好、讀審核日誌失敗）就記成不知道（None）：
    說出偷刪了什麼只看作者自己刪的，不知道的一律不講。
    """
    deleted_at = datetime.now(timezone.utc).isoformat()
    deleted_by: str | None = None
    author = str(author_id) if author_id is not None else await _author_of(str(message_id))
    if guild is not None and author is not None:
        if guild.id not in _audit_claimed:
            # 基準沒記好時分不出這次的紀錄是不是新的：這則記成不知道，基準記好後的刪除才判斷
            await _prime_quietly(guild)
        else:
            await _sleep(AUDIT_WAIT_SECONDS)
            async with _audit_lock:
                try:
                    entries = await _recent_delete_entries(guild)
                except (discord.HTTPException, asyncio.TimeoutError) as exc:
                    logger.warning("讀審核日誌失敗，這則刪除記成不知道誰刪的 mid=%s：%s", message_id, exc)
                else:
                    deleted_by = _claim_deleter(_audit_claimed[guild.id], entries, channel_id, author)
    enqueue_raw_delete(message_id, deleted_at=deleted_at, deleted_by=deleted_by)


async def _prime_quietly(guild: discord.Guild) -> None:
    try:
        await prime_delete_audit(guild)
    except (discord.HTTPException, asyncio.TimeoutError) as exc:
        logger.warning("讀審核日誌失敗，還分不出誰刪的：%s", exc)


async def _recent_delete_entries(guild: discord.Guild) -> list:
    async def collect():
        return [entry async for entry in guild.audit_logs(limit=AUDIT_LOOKBACK,
                                                          action=discord.AuditLogAction.message_delete)]
    return await asyncio.wait_for(collect(), _AUDIT_TIMEOUT_SECONDS)


def _claim_deleter(claimed: dict[int, int], entries: list, channel_id: int, author: str) -> str:
    """這次的刪除是誰做的；對上就在 `claimed` 記一則。

    審核日誌只記刪別人的訊息；同一個人連刪同一位作者在同一頻道的訊息會併成一筆、則數加一，所以看則數比已經對上的多
    才算新的。一次只認領一則：同一筆紀錄多出兩則時，兩次刪除各認領一則。沒有對上的就是作者自己刪的。
    已經掉出最近幾筆的紀錄不會再累加，順手清掉。
    """
    for stale in set(claimed) - {entry.id for entry in entries}:
        del claimed[stale]
    for entry in entries:
        done = claimed.get(entry.id, 0)
        if entry.extra.count <= done:
            continue
        if getattr(entry.extra.channel, "id", None) != channel_id:
            continue
        target = getattr(entry.target, "id", None)
        if target is not None and str(target) != author:
            continue
        claimed[entry.id] = done + 1
        return str(entry.user_id) if entry.user_id else "unknown"
    return DELETED_BY_AUTHOR


async def _author_of(message_id: str) -> str | None:
    """這則訊息的作者：還在緩衝裡的直接看，不然查表；表裡沒有（bot 的訊息、bot 上線前發的）回 None。"""
    for row in _insert_buffer:
        if row["message_id"] == message_id:
            return row["author_id"]
    try:
        return await asyncio.to_thread(_author_in_db, message_id)
    except psycopg2.Error as exc:
        logger.warning("raw_message_store 查作者失敗 mid=%s：%s", message_id, exc)
        return None


def _author_in_db(message_id: str) -> str | None:
    rows = _select("SELECT author_id FROM discord_messages_raw WHERE message_id = %s", (message_id,))
    return rows[0]["author_id"] if rows else None


def enqueue_reaction_change(
    message_id: int | str,
    emoji_name: str,
    emoji_id: str | int | None,
    user_id: int | str,
    action: Literal["add", "remove"],
) -> None:
    """on_raw_reaction_add/remove 呼叫。

    參數：
        emoji_name: Unicode emoji 字元 或 自訂 emoji 名稱（不含 : :）
        emoji_id:   自訂 emoji 才有；Unicode emoji 傳 None
        user_id:    點 reaction 的使用者
        action:     "add" 或 "remove"
    """
    _reaction_buffer.append({
        "message_id": str(message_id),
        "emoji_name": emoji_name,
        "emoji_id": str(emoji_id) if emoji_id else None,
        "user_id": str(user_id),
        "action": action,
    })


def buffer_sizes() -> dict[str, int]:
    """各 buffer 當下筆數，供監控用。"""
    return {
        "insert": len(_insert_buffer),
        "edit": len(_edit_buffer),
        "delete": len(_delete_buffer),
        "reaction": len(_reaction_buffer),
    }


def total_buffer_size() -> int:
    return sum(buffer_sizes().values())


#: 最後一次整批寫入成功的時刻（`time.time()`；還沒成功過是 None）與連續失敗次數：狀態面板看資料庫寫得進去嗎
_last_flush_ok_at: Optional[float] = None
_consecutive_failures = 0


def flush_health() -> dict[str, Any]:
    """{last_ok_at, consecutive_failures, buffered}（給狀態面板）。"""
    return {"last_ok_at": _last_flush_ok_at, "consecutive_failures": _consecutive_failures,
            "buffered": total_buffer_size()}


def should_trigger_flush() -> bool:
    """任一 buffer 達閾值或總量超標時觸發立即 flush。"""
    sizes = buffer_sizes()
    if any(v >= RAW_FLUSH_THRESHOLD for v in sizes.values()):
        return True
    return total_buffer_size() >= RAW_FLUSH_THRESHOLD * 2


async def flush_raw_buffer() -> dict[str, int]:
    """批次處理所有 buffer；回傳 {inserted, updated, deleted, reactions_applied, failed}（failed＝資料壞掉、略過的筆數）。"""
    empty_stats = dict(_EMPTY_STATS)
    if total_buffer_size() == 0:
        return empty_stats

    async with _buffer_lock:
        if total_buffer_size() == 0:
            return empty_stats
        insert_batch = list(_insert_buffer)
        edit_batch = list(_edit_buffer)
        delete_batch = list(_delete_buffer)
        reaction_batch = list(_reaction_buffer)
        _insert_buffer.clear()
        _edit_buffer.clear()
        _delete_buffer.clear()
        _reaction_buffer.clear()

    global _last_flush_ok_at, _consecutive_failures
    loop = asyncio.get_running_loop()
    try:
        stats = await loop.run_in_executor(
            None,
            _sync_flush,
            insert_batch, edit_batch, delete_batch, reaction_batch,
        )
    except Exception as exc:
        _consecutive_failures += 1
        logger.error("raw_message_store flush 執行失敗: %s", exc, exc_info=True)
        return empty_stats
    _consecutive_failures = 0
    _last_flush_ok_at = time.time()

    if any(stats.values()):
        logger.info(
            "raw_message_store flush: inserted=%d updated=%d deleted=%d reactions=%d failed=%d",
            stats["inserted"], stats["updated"],
            stats["deleted"], stats["reactions_applied"], stats["failed"],
        )
    return stats


def get_reaction_salience(message_ids: list[str]) -> dict[str, int]:
    """批次讀每則訊息的「不重複反應人數」當 salience 訊號（給 ambient callback 的 importance）。

    讀 discord_messages_raw.reaction_breakdown(jsonb) 的 reactors 數；沒進 raw 表 / 無反應 → 0
    （caller 自行視為 0）。sync——async caller 用 run_in_executor / to_thread。
    失敗回空 dict（caller 降級為「全 0」，不影響主流程）。
    """
    if not message_ids:
        return {}
    ids = [str(m) for m in message_ids]
    pool = _get_pool()
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT message_id, reaction_breakdown FROM discord_messages_raw "
                "WHERE message_id = ANY(%s)",
                (ids,),
            )
            rows = cur.fetchall()
        conn.rollback()  # 唯讀查詢：rollback 結束 txn（不留 idle-in-transaction 回 pool）
    except Exception as exc:
        conn.rollback()
        logger.warning("raw_message_store get_reaction_salience 失敗: %s", exc)
        return {}
    finally:
        pool.putconn(conn)

    out: dict[str, int] = {}
    for mid, breakdown in rows:
        # jsonb 多半已是 dict；少數 psycopg2 設定會回字串 → 補 json.loads（同 context_retriever 做法）
        if isinstance(breakdown, str):
            try:
                breakdown = json.loads(breakdown)
            except Exception:
                breakdown = None
        reactors = breakdown.get("reactors") if isinstance(breakdown, dict) else None
        out[str(mid)] = len(reactors) if isinstance(reactors, dict) else 0
    return out


# ========== 讀：被刪的訊息、編輯前的原文（給 `deleted_and_edited`）==========

#: 被刪的訊息只看這麼久以內發的：查詢要有 created_at 的範圍才用得到 (channel_id, created_at) 索引
_DELETED_MESSAGE_MAX_AGE = timedelta(days=7)
_ROW_COLUMNS = ("message_id, author_id, content, stickers, tenor_gifs, has_attachment, created_at, "
                "is_deleted, deleted_at, deleted_by")


async def recent_deletions(channel_id: str, thread_id: str | None, *, since: datetime, limit: int) -> list[dict]:
    """這個頻道（或討論串）`since` 之後被刪的訊息，最近刪的在前；誰刪的都回，篩選由呼叫端做。

    先把緩衝寫進去：剛刪的、剛發的前後文才查得到。資料庫的錯誤往外丟。
    """
    await flush_raw_buffer()
    return await asyncio.to_thread(
        _select,
        f"SELECT {_ROW_COLUMNS} FROM discord_messages_raw "
        "WHERE channel_id = %s AND thread_id IS NOT DISTINCT FROM %s AND is_deleted "
        "AND deleted_at >= %s AND created_at >= %s ORDER BY deleted_at DESC LIMIT %s",
        (channel_id, thread_id, since, since - _DELETED_MESSAGE_MAX_AGE, limit),
    )


async def rows_around(channel_id: str, thread_id: str | None, created_at: datetime, *,
                      before: int, after: int) -> tuple[list[dict], list[dict]]:
    """同一個頻道（或討論串）在某則訊息之前 `before` 則、之後 `after` 則，都照時間順序；被刪的也在裡面。"""
    def query() -> tuple[list[dict], list[dict]]:
        where = "WHERE channel_id = %s AND thread_id IS NOT DISTINCT FROM %s AND created_at {} %s"
        earlier = _select(f"SELECT {_ROW_COLUMNS} FROM discord_messages_raw {where.format('<')} "
                          "ORDER BY created_at DESC LIMIT %s", (channel_id, thread_id, created_at, before))
        later = _select(f"SELECT {_ROW_COLUMNS} FROM discord_messages_raw {where.format('>')} "
                        "ORDER BY created_at LIMIT %s", (channel_id, thread_id, created_at, after))
        return list(reversed(earlier)), later
    return await asyncio.to_thread(query)


async def original_texts(message_ids: list[int | str]) -> dict[str, str]:
    """這幾則訊息第一次編輯前的原文；沒改過的不在結果裡。資料庫的錯誤往外丟。

    還沒寫進去的改動也算：寫入緩衝裡的列帶著原文；排隊中的編輯，表裡現在的內容就是改之前的。
    """
    ids = {str(m) for m in message_ids}
    if not ids:
        return {}
    found = {row["message_id"]: row["original_content"] for row in _insert_buffer
             if row["message_id"] in ids and row.get("original_content") is not None}
    pending = {row["message_id"]: row["content"] for row in _edit_buffer if row["message_id"] in ids}
    rest = sorted(ids - found.keys())
    if rest:
        rows = await asyncio.to_thread(
            _select,
            "SELECT message_id, content, original_content FROM discord_messages_raw WHERE message_id = ANY(%s)",
            (rest,),
        )
        for row in rows:
            mid = row["message_id"]
            if row["original_content"] is not None:
                found[mid] = row["original_content"]
            elif mid in pending and pending[mid] != row["content"]:
                found[mid] = row["content"]
    return found


def messages_by_id(message_ids) -> dict[str, dict]:
    """這幾則在表裡的那一列：message_id → {guild_id, channel_id, thread_id, author_id, content, created_at, is_deleted}；
    表裡沒有的不在結果裡。同步、讀資料庫，呼叫端丟執行緒。"""
    ids = sorted({str(m) for m in message_ids})
    if not ids:
        return {}
    rows = _select(
        "SELECT message_id, guild_id, channel_id, thread_id, author_id, content, created_at, is_deleted"
        " FROM discord_messages_raw WHERE message_id = ANY(%s)",
        (ids,),
    )
    return {row["message_id"]: row for row in rows}


def _select(sql: str, params: tuple) -> list[dict]:
    """唯讀查詢 → 每列一個 dict；查完 rollback 結束交易，連線不帶著交易回池子。"""
    pool = _get_pool()
    conn = pool.getconn()
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            names = [col[0] for col in cur.description]
            rows = [dict(zip(names, row)) for row in cur.fetchall()]
        conn.rollback()
    finally:
        pool.putconn(conn)
    return rows


# ========== 同步 DB 操作（在 executor thread 執行）==========

def _sync_flush(
    insert_batch: list[dict],
    edit_batch: list[dict],
    delete_batch: list[tuple[str, str, str | None]],
    reaction_batch: list[dict],
) -> dict[str, int]:
    """寫一批到資料庫。連線層的錯誤（池子給到已斷的連線、伺服器端把閒置連線關了）換一條連線再寫一次：
    這批寫不進去就整批丟了，停機收尾和聊天向量庫的補寫都靠這張表完整。資料本身的錯誤不重試。"""
    pool = _get_pool()
    for attempt in (1, 2):
        conn = pool.getconn()
        broken = False
        try:
            return _write_all(conn, insert_batch, edit_batch, delete_batch, reaction_batch)
        except (psycopg2.OperationalError, psycopg2.InterfaceError) as exc:
            broken = True
            if attempt == 1:
                logger.warning("raw_message_store: 連線壞了（%s），換一條連線重試一次", exc)
                continue
            raise
        finally:
            pool.putconn(conn, close=broken)   # 壞掉的連線不放回池子，下一個拿到的人才不會再踩到
    return dict(_EMPTY_STATS)   # 迴圈一定 return 或 raise；給型別檢查看


def _write_all(conn, insert_batch: list[dict], edit_batch: list[dict], delete_batch: list[tuple[str, str, str | None]],
               reaction_batch: list[dict]) -> dict[str, int]:
    """整批在同一個交易裡寫；每筆各自包保存點（`_write_row`），壞的那筆只撤回那筆，交易不會進入失敗狀態，
    所以 commit 之後的統計就是真的寫進去的筆數。"""
    stats = dict(_EMPTY_STATS)
    try:
        conn.autocommit = False
        with conn.cursor() as cur:
            added = _present_added_columns(cur)
            for key, batch, write in (
                ("inserted", insert_batch, functools.partial(_write_inserts, added=added)),
                ("updated", edit_batch, functools.partial(_write_edits, added=added)),
                ("deleted", delete_batch, functools.partial(_write_deletes, added=added)),
                ("reactions_applied", reaction_batch, _apply_reactions),
            ):
                if batch:
                    stats[key], failed = write(cur, batch)
                    stats["failed"] += failed
        conn.commit()
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass   # 連線已經斷了就 rollback 不了，交給呼叫端換連線
        raise
    return stats


def _present_added_columns(cur) -> frozenset[str]:
    """表建好之後才加的欄位裡，正式表上已經有的。都有就不再查；缺的每 10 分鐘再查一次，跑完建表腳本不必重啟。

    缺欄位時其他欄位照常寫、記一次 ERROR：這張表是聊天向量庫補寫與停機收尾的依靠，不能因為新欄位整批寫不進去。
    """
    global _added_columns, _added_columns_checked_at
    now = time.monotonic()
    if _added_columns is not None and (
        len(_added_columns) == len(ADDED_COLUMNS)
        or now - _added_columns_checked_at < _ADDED_COLUMNS_RECHECK_SECONDS
    ):
        return _added_columns
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'discord_messages_raw' AND column_name = ANY(%s)",
        (list(ADDED_COLUMNS),),
    )
    found = frozenset(row[0] for row in cur.fetchall())
    missing = [name for name in ADDED_COLUMNS if name not in found]
    if missing and found != _added_columns:
        logger.error(
            "discord_messages_raw 缺欄位 %s：這幾欄先不記、其餘照常寫；跑 src/scripts/create_raw_messages_table.sql 補上",
            "、".join(missing),
        )
    _added_columns, _added_columns_checked_at = found, now
    return found


def _json_or_none(value: Any) -> str | None:
    """List/dict → JSON 字串；None → None（讓 psycopg2 以 NULL 送入）。"""
    if value is None:
        return None
    return json.dumps(value, ensure_ascii=False)


def _first_line(exc: BaseException) -> str:
    """錯誤訊息只留第一行：PostgreSQL 的 DETAIL／CONTEXT 會帶出原始值（貼圖、Tenor 的標題），不寫進 log。"""
    text = str(exc).strip()
    return text.splitlines()[0] if text else type(exc).__name__


def _write_row(cur, kind: str, mid: Any, write):
    """包一個保存點寫一筆（或一則訊息的一組反應），回傳 `write()` 的結果。

    這筆自己的資料寫不進去（`_ROW_DATA_ERRORS`，或送出前就失敗的 Python 錯誤，例如內文有 NUL）：撤回這筆、記 WARNING、
    回 None，交易照常往下寫。其他資料庫錯誤往外丟：每一筆都會一樣失敗，交給 `_sync_flush`。
    """
    try:
        with pg_savepoint(cur, "raw_row"):
            return write()
    except Exception as exc:  # 邊界：一筆訊息；這筆的資料寫不進去只略過這筆，其餘照常提交
        if isinstance(exc, psycopg2.Error) and not isinstance(exc, _ROW_DATA_ERRORS):
            raise
        logger.warning("raw_message_store %s 失敗、略過 mid=%s：%s: %s", kind, mid, type(exc).__name__, _first_line(exc))
        return None


def _write_inserts(cur, batch: list[dict], *, added: frozenset[str] = frozenset()) -> tuple[int, int]:
    """回 (新寫進去的筆數, 略過的筆數)；已經在表裡的（ON CONFLICT）兩邊都不算。"""
    keep_original = "original_content" in added
    sql = f"""
        INSERT INTO discord_messages_raw (
            message_id, guild_id, channel_id, thread_id, author_id,
            content, stickers, tenor_gifs, has_attachment, has_embed,
            created_at, edited_at,
            reply_to_id, mention_count, mentioned_users{", original_content" if keep_original else ""}
        ) VALUES (
            %(message_id)s, %(guild_id)s, %(channel_id)s, %(thread_id)s, %(author_id)s,
            %(content)s, %(stickers)s::jsonb, %(tenor_gifs)s::jsonb,
            %(has_attachment)s, %(has_embed)s,
            %(created_at)s, %(edited_at)s,
            %(reply_to_id)s, %(mention_count)s, %(mentioned_users)s::jsonb{", %(original_content)s" if keep_original else ""}
        )
        ON CONFLICT (message_id) DO NOTHING
    """
    inserted = failed = 0
    for row in batch:
        def write(row=row):
            params = {"original_content": None, **row}
            params["stickers"] = _json_or_none(row["stickers"])
            params["tenor_gifs"] = _json_or_none(row["tenor_gifs"])
            params["mentioned_users"] = _json_or_none(row["mentioned_users"])
            cur.execute(sql, params)
            return cur.rowcount   # 要在保存點收掉之前讀：RELEASE 之後 rowcount 會變成 -1

        written = _write_row(cur, "新增", row.get("message_id"), write)
        if written is None:
            failed += 1
        elif written > 0:
            inserted += 1
    return inserted, failed


def _write_edits(cur, batch: list[dict], *, added: frozenset[str] = frozenset()) -> tuple[int, int]:
    """回 (改到的筆數, 略過的筆數)；訊息不在表裡（bot 啟動前的舊訊息）時改到 0 筆、不算略過。

    第一次改才記原文：SET 右邊讀到的 content 是改之前的值（同一句 UPDATE 都看舊的那一列）；
    文字沒變（Discord 載入連結預覽也會送編輯事件）不算改。
    """
    original = (
        ",\n            original_content = CASE WHEN original_content IS NULL AND content IS DISTINCT FROM %(content)s"
        " THEN content ELSE original_content END"
        if "original_content" in added else ""
    )
    sql = f"""
        UPDATE discord_messages_raw SET
            content = %(content)s,
            stickers = %(stickers)s::jsonb,
            tenor_gifs = %(tenor_gifs)s::jsonb,
            has_attachment = %(has_attachment)s,
            has_embed = %(has_embed)s,
            edited_at = %(edited_at)s{original}
        WHERE message_id = %(message_id)s
    """
    updated = failed = 0
    for row in batch:
        def write(row=row):
            params = {
                "message_id": row["message_id"],
                "content": row["content"],
                "stickers": _json_or_none(row["stickers"]),
                "tenor_gifs": _json_or_none(row["tenor_gifs"]),
                "has_attachment": row["has_attachment"],
                "has_embed": row["has_embed"],
                "edited_at": row["edited_at"],
            }
            cur.execute(sql, params)
            return cur.rowcount

        changed = _write_row(cur, "編輯", row.get("message_id"), write)
        if changed is None:
            failed += 1
        else:
            updated += changed
    return updated, failed


def _write_deletes(cur, batch: list[tuple[str, str, str | None]], *,
                   added: frozenset[str] = frozenset()) -> tuple[int, int]:
    """軟刪，刪除時間用收到事件的時刻；表裡沒有的訊息（bot 上線前發的）對不到、自然是 0。回 (標記的筆數, 略過的筆數)。
    誰刪的：作者自己刪的寫成那一列的 author_id，不知道的寫 NULL。"""
    first_at: dict[str, str] = {}
    by: dict[str, str | None] = {}
    for mid, deleted_at, deleted_by in batch:
        first_at.setdefault(mid, deleted_at)   # 同一則收到兩次事件時記先到的那次
        by[mid] = by.get(mid) or deleted_by
    mids = list(first_at)
    times = [first_at[mid] for mid in mids]

    def write():
        if "deleted_by" in added:
            cur.execute(
                f"""
                UPDATE discord_messages_raw SET is_deleted = TRUE, deleted_at = d.deleted_at,
                    deleted_by = CASE WHEN d.deleted_by = '{DELETED_BY_AUTHOR}' THEN discord_messages_raw.author_id
                                      ELSE d.deleted_by END
                FROM unnest(%s::text[], %s::timestamptz[], %s::text[]) AS d(message_id, deleted_at, deleted_by)
                WHERE discord_messages_raw.message_id = d.message_id
                """,
                (mids, times, [by[mid] for mid in mids]),
            )
        else:
            cur.execute(
                """
                UPDATE discord_messages_raw SET is_deleted = TRUE, deleted_at = d.deleted_at
                FROM unnest(%s::text[], %s::timestamptz[]) AS d(message_id, deleted_at)
                WHERE discord_messages_raw.message_id = d.message_id
                """,
                (mids, times),
            )
        return cur.rowcount

    shown = "、".join(mids[:3]) + ("…" if len(mids) > 3 else "")
    marked = _write_row(cur, "刪除", f"{len(mids)} 則（{shown}）", write)
    return (0, len(mids)) if marked is None else (marked, 0)


# ========== Reaction 合併邏輯 ==========

def _build_emoji_key(emoji_name: str, emoji_id: str | None) -> str:
    """把 (name, id) 壓縮成唯一 key。

    - Unicode emoji：emoji_id=None → key = name（即 emoji 字元本身，例如 "👍"）
    - Custom emoji：emoji_id 有值 → key = "name:id"（避免跨 guild 同名衝突）
    """
    if emoji_id:
        return f"{emoji_name}:{emoji_id}"
    return emoji_name


def _classify_emoji_category(emoji_name: str, emoji_id: str | None) -> str:
    """呼叫 reaction_classifier 做分類。若 P2 還沒實作，fallback 為 neutral。"""
    try:
        from llm.persona.reaction_classifier import classify_reaction
        return classify_reaction(emoji_name, emoji_id)
    except ImportError:
        return "neutral"


def _recompute_derived(reactors: dict[str, list[str]]) -> dict[str, Any]:
    """從 reactors 重新算 by_emoji、by_category、各總計。

    reactors schema: {"user_id": ["emoji_key_1", "emoji_key_2", ...]}
      → 同一 user 對同一 message 可能點多種 emoji，但 Discord 不允許同一 emoji 點兩次
    """
    by_emoji: dict[str, int] = {}
    by_category: dict[str, int] = {
        "agree": 0, "laugh": 0, "think": 0, "negative": 0, "neutral": 0,
    }
    for user_id, emoji_keys in reactors.items():
        for key in emoji_keys:
            by_emoji[key] = by_emoji.get(key, 0) + 1
            # 從 key 還原 (name, id) 再送分類
            if ":" in key:
                name, _, emoji_id = key.rpartition(":")
                # 判斷是否為合法 custom emoji id（全數字）
                if emoji_id.isdigit():
                    cat = _classify_emoji_category(name, emoji_id)
                else:
                    cat = _classify_emoji_category(key, None)
            else:
                cat = _classify_emoji_category(key, None)
            by_category[cat] = by_category.get(cat, 0) + 1

    total = sum(by_emoji.values())
    return {
        "by_emoji": by_emoji,
        "by_category": by_category,
        "_total": total,
        "_unique_users": len(reactors),
        "_diversity": len(by_emoji),
    }


def _apply_reactions(cur, batch: list[dict]) -> tuple[int, int]:
    """套用 reaction 增減事件到 raw 表；回 (套用的訊息數, 略過的訊息數)。

    策略：
    1. 先按 message_id 分組，每組是同一訊息的多筆事件
    2. 對每則訊息：鎖住那一列讀當前 reaction_breakdown → 套 delta → 寫回（讀與寫包在同一個保存點）
    3. 若訊息還沒進 raw 表（事件比 insert 先到），直接 skip 並記 log

    讀那句鎖列（FOR UPDATE）：定期 flush 和滿門檻的 flush 可能同時在兩條執行緒寫，都讀到同一個舊值的話，
    後提交的會把先提交那批的反應蓋掉。照 message_id 排序處理，兩批同時鎖到同幾列時順序一致、不會互相卡死。
    """
    # 按 message_id 分組
    by_msg: dict[str, list[dict]] = {}
    for ev in batch:
        by_msg.setdefault(ev["message_id"], []).append(ev)

    applied = failed = skipped_missing = 0
    for mid, events in sorted(by_msg.items()):
        def write(mid=mid, events=events) -> bool:
            cur.execute(
                "SELECT reaction_breakdown FROM discord_messages_raw WHERE message_id = %s FOR UPDATE",
                (mid,),
            )
            row = cur.fetchone()
            if row is None:
                # 訊息不在 raw 表：可能是 bot 啟動前的舊訊息，或事件順序問題
                return False

            breakdown = row[0] or {"reactors": {}, "by_emoji": {}, "by_category": {}}
            reactors: dict[str, list[str]] = dict(breakdown.get("reactors") or {})

            for ev in events:
                key = _build_emoji_key(ev["emoji_name"], ev["emoji_id"])
                uid = ev["user_id"]
                current = list(reactors.get(uid, []))
                if ev["action"] == "add":
                    if key not in current:
                        current.append(key)
                    reactors[uid] = current
                else:  # remove
                    if key in current:
                        current.remove(key)
                    if current:
                        reactors[uid] = current
                    else:
                        reactors.pop(uid, None)

            derived = _recompute_derived(reactors)
            new_breakdown = {
                "reactors": reactors,
                "by_emoji": derived["by_emoji"],
                "by_category": derived["by_category"],
            }

            cur.execute(
                """
                UPDATE discord_messages_raw SET
                    reaction_total = %s,
                    reaction_unique_users = %s,
                    reaction_diversity = %s,
                    reaction_breakdown = %s::jsonb,
                    reactions_updated_at = NOW()
                WHERE message_id = %s
                """,
                (
                    derived["_total"],
                    derived["_unique_users"],
                    derived["_diversity"],
                    json.dumps(new_breakdown, ensure_ascii=False),
                    mid,
                ),
            )
            return True

        done = _write_row(cur, "反應", mid, write)
        if done is None:
            failed += 1
        elif done:
            applied += 1
        else:
            skipped_missing += 1

    if skipped_missing > 0:
        logger.debug(
            "raw_message_store: %d 筆 reaction 事件對應的訊息尚未入庫，先 skip",
            skipped_missing,
        )
    return applied, failed
