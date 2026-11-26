"""夜間資料庫的白天這一半：聊天訊息的本文裡出現資料庫的詞或別名時，挑出可信的解釋帶進那一則的對話內容；/askai 另外
帶時間軸（問句裡的詞與人物、「上週」這類時間詞換成日期範圍的事件）。比對不用模型、不叫工具、不扣查詢額度。

架構定位：AI 功能（`llm.ambient`）。依賴 `llm.storage.knowledge_store`（發布的可信條目、人物、事件）、
  `llm.persona.member_names`（詞是不是撞到群友的名字）、`utils.chinese_text`（字界判斷，跟群友名字比對同一份）、
  `sys_settings.switches`。上層：插話（`llm.ambient.ambient_reply`）與 /askai（`commands.llm_commands`）把回傳的幾行交給
  `generate_reply(knowledge_context=)`；主控台的退回（`commands.llm_commands.PersonalityCommands`）叫 `invalidate`、
  清單用 `category_label`；狀態面板（`commands.admin_status`）讀 `snapshot`、兩邊都先問 `switched_off`。

介面：
- `KnowledgeIndex(published, entities=)`：記憶體裡的比對表；`match(text, on=, member_parts=, limit=)` → `Match` 清單
  （詞、碰到的字、照日期挑的詞義）；`entities_in(text, member_parts=)` → 問句裡提到的人物 id。
- `KnowledgeCache(store=, ttl_seconds=, clock=)`：從資料庫讀發布清單與人物，過期才重讀（讀不到留著舊的）；`index()`、
  `drop(sense_ids)`（退回的詞義馬上從手上的清單拿掉，下一則重讀）、`state()` → `CacheState`。
- `category_label(category)`：類別代號 → 中文（新聞、梗…；主控台的清單也用）。
- `switched_off()`：夜間資料庫的開關都關著（主控台清單、狀態面板重測這時不讀資料庫、不建表）。
- `invalidate(sense_ids=())`：群主退回條目後叫，等於共用那份的 `drop`；`snapshot()` → `CacheState`（幾個詞、上次讀成功的
  時刻、上次讀失敗的原因與時刻），狀態面板讀、不碰資料庫。
- `knowledge_lines(text, *, now, member_parts=, cache=)`：開關 `knowledge_inject_mode` 開著才比對，回要放進對話內容的
  幾行（最多 `MAX_LINES` 條）或 None。
- `timeline_lines(question, *, now, member_parts=, cache=)`：/askai 的時間軸：問句裡的時間詞換成日期範圍的事件、提到的
  人物最近的事件；開關關著或沒有就回 None。
- `date_range(text, now)`：「今天」「昨天」「前幾天」「上週」「這週」「最近」→（起, 訖）；沒有時間詞回 None。

規則：
- 只比訊息本文，不比顯示名稱（很多暱稱就是角色名）。英數的詞要前後都是字界；中文兩個字以下的詞要前後都是字界
  （標點、頭尾、換一類文字），或同一個詞的別的寫法也出現在這句；設了「要完整比對」的詞不管長短都要前後是字界。
- 碰到的字是群友的名字（新聞人物的別名撞到群友暱稱）就不算。
- 一個詞有好幾個詞義：日期落在活躍期的那個優先，都不在就用最近的那個；帶日期，她才知道是哪時候的事。只帶可信的
  （發布清單本來就只有可信的）。插話不附網址。
- 每條一兩句（`LINE_CHARS` 字內）、最多 `MAX_LINES` 條；同一個詞只帶一次。
- 退回要馬上生效：退回的詞義先從手上的清單拿掉，而且在「退回之後才開始讀」的那一次讀成功之前，讀回來的都再濾一次
  （退回時剛好有一次在讀，讀到的是退回前的資料；重讀失敗則留著舊清單，舊清單裡也已經拿掉了）。
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Callable, Iterable, NamedTuple, Optional

from llm.persona.member_names import names_member
from llm.storage.knowledge_store import KnowledgeStore, KnowledgeStoreError, Published
from sys_settings import switches
from utils.chinese_text import is_boundary

logger = logging.getLogger(__name__)

#: 一則最多帶幾條、每條最多幾個字（上線前用插話紀錄重播再調）
MAX_LINES = 5
LINE_CHARS = 80
#: 中文詞多短算「短詞」（要字界或同詞的別的寫法也出現）
SHORT_CJK = 2
#: 時間軸最多帶幾件事件
MAX_EVENTS = 8
#: 「最近」「前幾天」往回算幾天
_RECENT_DAYS = 14
_FEW_DAYS = 7
_CATEGORY_LABELS = {"news": "新聞", "version": "版本", "meme": "梗", "group": "群內用語", "tech": "科技", "game": "遊戲",
                    "acg": "動漫", "event": "大事"}


@dataclass(frozen=True)
class Match:
    term: str
    needle: str
    entry: Published


def _needles(entry: Published) -> list[str]:
    return [entry.term, *[a for a in entry.aliases if a and a != entry.term]]


def _found(text: str, needle: str, *, strict: bool) -> bool:
    """`needle` 在 `text` 裡出現、而且（`strict` 時）前後都是字界。"""
    start = text.find(needle)
    while start >= 0:
        if not strict or (is_boundary(text, start) and is_boundary(text, start + len(needle))):
            return True
        start = text.find(needle, start + 1)
    return False


def _strict(needle: str, full_match: bool) -> bool:
    return full_match or needle.isascii() or len(needle) <= SHORT_CJK


def _covers(entry: Published, on: date) -> bool:
    return (entry.active_from is None or entry.active_from <= on) and (entry.active_to is None or on <= entry.active_to)


def _recency(entry: Published) -> date:
    return entry.event_date or entry.active_from or entry.first_seen or date.min


class KnowledgeIndex:
    def __init__(self, published: Iterable[Published], entities: Iterable[tuple[int, str, tuple[str, ...]]] = ()):
        self._published = list(published)
        self._by_term: dict[int, list[Published]] = {}
        for entry in self._published:
            self._by_term.setdefault(entry.term_id, []).append(entry)
        self._entities = list(entities)

    def __len__(self) -> int:
        return len(self._by_term)

    def without(self, sense_ids: Iterable[int]) -> "KnowledgeIndex":
        gone = set(sense_ids)
        return KnowledgeIndex([e for e in self._published if e.sense_id not in gone], self._entities)

    def _pick(self, entries: list[Published], on: date) -> Published:
        covering = [e for e in entries if _covers(e, on)]
        return max(covering or entries, key=lambda e: (_recency(e), e.sense_id))

    def match(self, text: str, *, on: date, member_parts: Iterable[str] = (), limit: int = MAX_LINES) -> list[Match]:
        lowered = (text or "").lower()
        parts = list(member_parts)
        found: list[Match] = []
        for entries in self._by_term.values():
            first = entries[0]
            needles = [n for n in _needles(first) if n and not names_member(n, parts)]
            hits = [n for n in needles if n.lower() in lowered]
            if not hits:
                continue
            ok = [n for n in hits if _found(lowered, n.lower(), strict=_strict(n, first.full_match))]
            # 短詞沒有字界：同一個詞的別的寫法也出現在這句才算（設了完整比對的不放寬）
            if not ok and not first.full_match and len(set(hits)) >= 2:
                ok = hits
            if ok:
                found.append(Match(term=first.term, needle=ok[0], entry=self._pick(entries, on)))
        found.sort(key=lambda m: lowered.find(m.needle.lower()))
        return found[:limit]

    def entities_in(self, text: str, *, member_parts: Iterable[str] = ()) -> list[int]:
        lowered = (text or "").lower()
        parts = list(member_parts)
        hits = []
        for entity_id, name, aliases in self._entities:
            for needle in (name, *aliases):
                if needle and not names_member(needle, parts) and _found(lowered, needle.lower(),
                                                                         strict=_strict(needle, False)):
                    hits.append(entity_id)
                    break
        return hits


def category_label(category: str) -> str:
    return _CATEGORY_LABELS.get(category, category)


def line_for(match: Match) -> str:
    entry = match.entry
    label = category_label(entry.category)
    when = (f"{entry.event_date:%Y-%m-%d}" if entry.event_date
            else f"群裡 {entry.first_seen:%Y-%m} 起" if entry.first_seen else "")
    text = (entry.group_usage or entry.meaning or "").strip().replace("\n", " ")
    if len(text) > LINE_CHARS:
        text = text[:LINE_CHARS].rstrip() + "…"
    head = f"{match.term}（{label}{'，' + when if when else ''}）"
    return f"{head}：{text}"


class CacheState(NamedTuple):
    """狀態面板看的：手上的清單幾個詞、上次讀成功的時刻、上次讀失敗的原因與時刻（之後讀成功就清掉）。時刻是 `clock()` 的值。"""
    count: int
    loaded_at: Optional[float]
    error: Optional[str] = None
    error_at: Optional[float] = None


class KnowledgeCache:
    def __init__(self, store: Optional[KnowledgeStore] = None, *, ttl_seconds: float = 900,
                 clock: Callable[[], float] = time.monotonic):
        self.store = store or KnowledgeStore()
        self.ttl = ttl_seconds
        self.clock = clock
        self._index = KnowledgeIndex([])
        self._next_read: Optional[float] = None       # None＝下一次比對前要讀
        self._loaded_at: Optional[float] = None
        self._error: Optional[tuple[str, float]] = None
        self._generation = 0                          # 每退回一次加一
        self._dropped: dict[int, int] = {}            # 退回的詞義 → 退回時的世代
        self._lock = asyncio.Lock()

    def _due(self) -> bool:
        return self._next_read is None or self.clock() >= self._next_read

    def drop(self, sense_ids: Iterable[int] = ()) -> None:
        self._generation += 1
        for sense_id in sense_ids:
            self._dropped[int(sense_id)] = self._generation
        if self._dropped:
            self._index = self._index.without(self._dropped)
        self._next_read = None

    def state(self) -> CacheState:
        error, error_at = self._error or (None, None)
        return CacheState(len(self._index), self._loaded_at, error, error_at)

    async def index(self) -> KnowledgeIndex:
        if not self._due():
            return self._index
        async with self._lock:
            if self._due():
                started = self._generation
                try:
                    published = await asyncio.to_thread(self.store.trusted_published)
                    entities = await asyncio.to_thread(self.store.entities)
                except KnowledgeStoreError as exc:   # 讀不到就用舊的（退回的已經拿掉），過一個週期再試
                    logger.warning("夜間資料庫：發布清單讀不到，沿用舊的：%s", exc)
                    self._error = (str(exc), self.clock())
                else:
                    # 退回之後才開始讀的，讀到的就是退回後的資料，那幾條不用再濾
                    self._dropped = {sid: gen for sid, gen in self._dropped.items() if gen > started}
                    self._index = KnowledgeIndex(published, entities).without(self._dropped)
                    self._loaded_at, self._error = self.clock(), None
                self._next_read = self.clock() + self.ttl
        return self._index


_CACHE: Optional[KnowledgeCache] = None


def switched_off() -> bool:
    return switches.current().knowledge_inject_mode != "on"


def invalidate(sense_ids: Iterable[int] = ()) -> None:
    if _CACHE is not None:
        _CACHE.drop(sense_ids)


def snapshot() -> CacheState:
    return _CACHE.state() if _CACHE is not None else CacheState(0, None)


def _cache(cache: Optional[KnowledgeCache]) -> KnowledgeCache:
    global _CACHE
    if cache is not None:
        return cache
    if _CACHE is None:
        _CACHE = KnowledgeCache()
    return _CACHE


async def knowledge_lines(text: str, *, now: datetime, member_parts: Iterable[str] = (),
                          cache: Optional[KnowledgeCache] = None) -> Optional[list[str]]:
    if switches.current().knowledge_inject_mode != "on" or not (text or "").strip():
        return None
    index = await _cache(cache).index()
    lines = [line_for(m) for m in index.match(text, on=now.date(), member_parts=member_parts)]
    return lines or None


def date_range(text: str, now: datetime) -> Optional[tuple[date, date]]:
    today = now.date()
    if "上週" in text or "上周" in text:
        monday = today - timedelta(days=today.weekday() + 7)
        return monday, monday + timedelta(days=6)
    if "這週" in text or "這周" in text or "本週" in text:
        return today - timedelta(days=today.weekday()), today
    if "前幾天" in text:
        return today - timedelta(days=_FEW_DAYS), today
    if "最近" in text:
        return today - timedelta(days=_RECENT_DAYS), today
    if "昨天" in text:
        return today - timedelta(days=1), today - timedelta(days=1)
    if "今天" in text:
        return today, today
    return None


async def timeline_lines(question: str, *, now: datetime, member_parts: Iterable[str] = (),
                         cache: Optional[KnowledgeCache] = None) -> Optional[list[str]]:
    if switches.current().knowledge_inject_mode != "on" or not (question or "").strip():
        return None
    cache = _cache(cache)
    index = await cache.index()
    events = []
    try:
        span = date_range(question, now)
        if span is not None:
            events += await asyncio.to_thread(cache.store.events_between, *span)
        people = index.entities_in(question, member_parts=member_parts)
        if people:
            events += await asyncio.to_thread(cache.store.events_for_entities, people, limit=MAX_EVENTS)
    except KnowledgeStoreError as exc:
        logger.warning("夜間資料庫：時間軸讀不到：%s", exc)
        return None
    seen, lines = set(), []
    for event in sorted(events, key=lambda e: (e.event_date, e.id or 0)):
        if event.id in seen:
            continue
        seen.add(event.id)
        summary = event.summary.strip().replace("\n", " ")
        if len(summary) > LINE_CHARS:
            summary = summary[:LINE_CHARS].rstrip() + "…"
        lines.append(f"[{event.event_date:%Y-%m-%d}] {event.title}：{summary}")
    return lines[-MAX_EVENTS:] or None
