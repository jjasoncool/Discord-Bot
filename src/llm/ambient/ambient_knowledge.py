"""夜間資料庫的白天這一半：聊天訊息的本文裡出現資料庫的詞或別名時，挑出可信的解釋帶進那一則的對話內容；/askai 另外
帶時間軸（問句裡的詞與人物、「上週」這類時間詞換成日期範圍的事件）。比對不用模型、不叫工具、不扣查詢額度。

架構定位：AI 功能（`llm.ambient`）。依賴 `llm.storage.knowledge_store`（發布的可信條目、人物、事件）、
  `llm.persona.member_names`（詞是不是撞到群友的名字）、`utils.chinese_text`（字界判斷，跟群友名字比對同一份）、
  `sys_settings.switches`、`llm.retrievers.web.tools`（/askai 網搜紀錄的工具名與題目類型）。上層：插話（`llm.ambient.ambient_reply`）與 /askai（`commands.llm_commands`）把回傳的幾行交給
  `generate_reply(knowledge_context=)`；主控台的退回（`commands.llm_commands.PersonalityCommands`）叫 `invalidate`、
  清單用 `category_label`；狀態面板（`commands.admin_status`）讀 `snapshot`、兩邊都先問 `switched_off`。

介面：
- `KnowledgeIndex(published, entities=)`：記憶體裡的比對表；`match(text, on=, member_parts=, limit=)` → `Match` 清單
  （詞、碰到的字、照日期挑的詞義）；`entities_in(text, member_parts=)` → 問句裡提到的人物 id。
- `KnowledgeCache(store=, ttl_seconds=, clock=)`：從資料庫讀發布清單與人物，過期才重讀（讀不到留著舊的）；`index()`、
  `drop(sense_ids)`（退回的詞義馬上從手上的清單拿掉，下一則重讀）、`state()` → `CacheState`。
- `category_label(category)`：類別代號 → 中文（新聞、梗…；主控台的清單也用）。
- `switched_off()`：夜間資料庫的兩個開關都關著（`knowledge_inject_mode` 不是 on、`knowledge_mode` 是 off；主控台清單、
  狀態面板重測這時不讀資料庫、不建表）。
- `invalidate(sense_ids=())`：群主退回條目後叫，等於共用那份的 `drop`；`snapshot()` → `CacheState`（幾個詞、上次讀成功的
  時刻、上次讀失敗的原因與時刻），狀態面板讀、不碰資料庫。
- `knowledge_lines(text, *, now, member_parts=, cache=)`：開關 `knowledge_inject_mode` 開著才比對，回要放進對話內容的
  幾行（最多 `MAX_LINES` 條）或 None。
- `timeline_lines(question, *, now, member_parts=, cache=)`：/askai 的時間軸：問句裡的時間詞換成日期範圍的事件、提到的
  人物最近的事件；開關關著或沒有就回 None。
- `date_range(text, now)`：「今天」「昨天」「前幾天」「上週」「這週」「最近」→（起, 訖）；沒有時間詞回 None。
- `asked_terms(text)`：群友問「X 是什麼」「X 是什麼意思」「X 這個梗是什麼」「什麼是 X」「X 是誰」時的那個詞 → `AskedTerm`
  清單（詞、句型、有沒有加引號）；純文字比對，不叫模型。夜間資料庫的候選之一。
- 白天收候選（寫進 `knowledge.sightings`，晚上照它挑要查的詞）：`collecting()` → 現在收不收（收的話回夜間不讀的頻道清單）；
  `asked_sightings_in_message(message)`／`collect_asked(message)`：一般訊息裡的「X 是什麼」（`on_message` 叫，有才丟背景寫）；
  `asked_sightings_in_askai(question, *, guild, channel, interaction_id, user_id, at)`／`collect_askai(question, interaction)`：
  /askai 的問題；`askai_looked_up(web_calls, intel_calls)`／`askai_lookup_sightings(...)`／
  `collect_askai_lookups(question, interaction, *, web_calls, intel_calls)`：/askai 這題查過、而且在問句裡原樣出現的詞；
  `lookup_sightings(looked, messages, *, guild)`／`collect_lookups(...)`：插話時琇紫查過的詞（`looked` 是
  `ambient_search.looked_up` 的結果，`messages` 是她這次看到的訊息、新的在前）；`lookup_term(query, texts)`：查詢字裡哪一段
  是對話裡原樣出現的詞；`slang_sightings(evidence, rows, *, guild)`／`collect_slang(guild, member_names)`：人格 agent 算出的
  群內流行語（每天 04:00 維護、人格發布之後叫）。

規則：
- 只比訊息本文，不比顯示名稱（很多暱稱就是角色名）。英數的詞要前後都是字界；中文兩個字以下的詞要前後都是字界
  （標點、頭尾、換一類文字），或同一個詞的別的寫法也出現在這句；設了「要完整比對」的詞不管長短都要前後是字界。
- 碰到的字是群友的名字（新聞人物的別名撞到群友暱稱）就不算。
- 一個詞有好幾個詞義：日期落在活躍期的那個優先，都不在就用最近的那個；帶日期，她才知道是哪時候的事。只帶可信的
  （發布清單本來就只有可信的）。插話不附網址。
- 每條一兩句（`LINE_CHARS` 字內）、最多 `MAX_LINES` 條；同一個詞只帶一次。
- 「X 是什麼」只收得很保守：句型要在子句結尾（後面只接語助詞）；X 是指示詞、代名詞、時間詞開頭，或含「的」、
  疑問詞、指示詞加量詞，或是泛用名詞、笑聲、bot 的名字，都不收（「這是什麼」「你是什麼意思」「兌換碼是什麼」
  「鳴潮的抽卡機制是什麼」）。加了引號的只看引號裡的字，其他檢查跳過。寧可漏：同一個詞還會從別的地方再收到。
- 收候選的前提：開關 `knowledge_mode` 是 dry_run 或 on、群主設過夜間不讀的頻道清單（還沒設就一個都不收）、不是清單裡的頻道、
  不是私人討論串（`channel_registry.knowledge_channel_excluded`；乾爹串在 `on_message` 開頭就交出去了）。詞裡有群友名字的不收
  （跟查詢字出網前同一套檢查：名字在詞裡任何位置都算，名字含自介、印象裡的暱稱）：「某某是誰」問的常是群友，候選晚上會送去查。寫不進資料庫只記一行警告，不重試：同一個詞還會再被問到。
- 插話查過的詞只收「問意思、問梗」的查詢（查詢字有「意思」「梗」「是什麼」「meaning」這類記號）：沒有記號的是查事實
  （規格、天氣、新聞、遊戲資料），查詢字裡的字多半也是群友剛講的，收了會把「規格」「匯率」當成詞。去掉記號後，挑最長的一段
  在她看到的某一則群友訊息裡原樣出現，那則就是出處；對不上（她改寫了、翻成英文）就不收。英數的詞要前後是字界
  （「su」不算出現在 super 裡）；中文的詞照原樣出現就算，不像比對條目那樣要求兩字以下的有字界：這個詞是她看了對話才寫進
  查詢的，「3.7 的鎖暝好強」裡的「鎖暝」就是她查的那個。版本號、數字不算詞。不管最後有沒有開口都收：查了就代表群裡在講。
- 群內流行語的佐證要一則一則核對：是那個人自己講的、沒被刪、原樣有這個詞（描述是模型寫的，佐證不一定真的有這個詞）、
  在能讀的頻道（人格 agent 讀全部頻道，包括排除的與私人討論串）；核對完還有 ≥2 個人講過才收，每則佐證一列。同一個詞
  每晚都會再算出來，靠「同一則、同一個詞、同一個來源只記一次」不重複多記。
- 退回要馬上生效：退回的詞義先從手上的清單拿掉，而且在「退回之後才開始讀」的那一次讀成功之前，讀回來的都再濾一次
  （退回時剛好有一次在讀，讀到的是退回前的資料；重讀失敗則留著舊清單，舊清單裡也已經拿掉了）。
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Iterable, Literal, NamedTuple, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from llm.persona.member_names import (
    exported_name_parts, member_names_from_guild, name_parts, names_member, query_names_member,
)
from llm.prompt.answer_line import json_value
from llm.retrievers.web.tools import ANSWER_KINDS, WEB_SEARCH_TOOL
from llm.storage.knowledge_store import Evidence, KnowledgeStore, KnowledgeStoreError, Published, Sighting
from sys_settings import switches
from sys_settings.paths import PROMPTS_DIR
from sys_settings.time_settings import APP_TZ
from utils.background_tasks import spawn
from utils.chinese_text import is_boundary, script_of

logger = logging.getLogger(__name__)

#: /askai 網路搜尋的工具名（紀錄的 `tool` 欄）
WEB_TOOL_NAME = WEB_SEARCH_TOOL["function"]["name"]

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
    current = switches.current()
    return current.knowledge_inject_mode != "on" and current.knowledge_mode == "off"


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


# ── 群友問「X 是什麼」：抽出那個詞 ──

class AskedTerm(NamedTuple):
    term: str
    #: what（X 是什麼）／meaning（X 是什麼意思）／meme（X 這個梗是什麼）／define（什麼是 X）／who（X 是誰）
    form: str
    quoted: bool


#: 先用這個擋掉絕大多數訊息（沒有這幾個字就不可能是這種問句）
_ASK_HINT = re.compile(r"是(?:什麼|甚麼|什么|啥|三小|殺小|蝦米|誰|谁)|(?:什麼|甚麼|啥)(?:是|意思)|指(?:的是)?(?:什麼|甚麼|啥)|何謂|梗")
_WHAT = r"(?:什麼|甚麼|什么|啥|三小|殺小|蝦米)"
_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("meme", re.compile(r"^(?P<x>.+?)(?:這個|的)?梗是(?:什麼|甚麼|啥|哪來的)$")),
    ("meme", re.compile(r"^(?P<x>.+?)(?:到底|又)?是(?:什麼|甚麼|啥)梗$")),
    ("meaning", re.compile(r"^(?P<x>.+?)是?(?:什麼|甚麼|啥)意思$")),
    ("meaning", re.compile(r"^(?P<x>.+?)的?意思是(?:什麼|甚麼|啥)$")),
    ("meaning", re.compile(r"^(?P<x>.+?)(?:是指|指的是)(?:什麼|甚麼|啥)$")),
    ("what", re.compile(rf"^(?P<x>.+?)(?:到底|究竟|又)?是{_WHAT}"
                        r"(?:東西|玩意兒?|鬼|來的|來著|遊戲|動畫|番|漫畫|作品|角色|人物|歌|團體|品牌|網站|軟體|app)?$",
                        re.IGNORECASE)),
    ("define", re.compile(r"^(?:什麼是|甚麼是|何謂)(?P<x>.+)$")),
    ("who", re.compile(r"^(?P<x>.+?)(?:到底|又)?是(?:誰|谁)$")),
)
_SPLIT = re.compile(r"[。！？!?\n；;…～~，,、]+")
_TRAILING = re.compile(r"[\s啊阿呀啦哩咧呢嗎喔哦欸耶勒哇]+$")
_FILLERS = ("有沒有人知道", "請問一下", "我想知道", "有人知道", "誰知道", "大家知道", "不知道", "請問", "想問", "問一下", "所以",
            "話說", "好奇", "求解", "不懂", "是說", "到底", "琇紫", "小紫", "欸", "誒")
_QUOTED = re.compile(r"[「『“\"《〈【](?P<q>[^」』”\"》〉】]+)[」』”\"》〉】]")
_NOISE = re.compile(r"\|\|.*?\|\||<a?:\w+:\d+>|<[@#][!&]?\d+>")
_BAD_START = re.compile(r"^(?:這|哪|此|那(?:個|些|種|邊|裡|是|人|遊戲|角色|東西|款|張|隻|位)|他|她|它|牠|祂|樓上|樓下|上面|下面|剛剛|剛才"
                        r"|今天|明天|昨天|現在|下一|上一|下個|上個|第[0-9一二三四五六七八九十]"
                        r"|在|要|會|想|把|被|讓|給|對|跟|就|也|都|還|又|再|才)")
_BAD_END = re.compile(r"(?:的|了|嗎|呢|吧|啊|說|要|會|想|在|是|得|著|過)$")
_BAD_ANYWHERE = re.compile(r"你|妳|您|我|咱|俺|[這那](?:個|張|些|種|款|隻|位|篇|則|部)|什麼|甚麼|啥|誰|哪|怎麼|為何|多少|幾|的")
_GENERIC = frozenset({"意思", "東西", "問題", "答案", "密碼", "兌換碼", "序號", "名字", "原因", "差別", "重點", "內容", "時間",
                      "價格", "規則", "機制", "身分", "身份", "設定", "劇情", "活動", "獎勵"})
_LAUGH = re.compile(r"^[哈呵嘿嘻笑草wW]+$")
_BOT_NAMES = frozenset({"琇紫", "小紫"})
#: 一則最長多少字還看（複製文、歌詞、公告不看）
ASK_MAX_CHARS = 200


def _strip_fillers(clause: str) -> str:
    changed = True
    while changed:
        changed = False
        for filler in _FILLERS:
            if clause.startswith(filler):
                clause, changed = clause[len(filler):].lstrip(), True
        if clause.startswith("那 "):
            clause, changed = clause[2:].lstrip(), True
    return clause


def _plausible(term: str, quoted: bool) -> bool:
    cjk = sum(script_of(ch) == "cjk" for ch in term)
    word = sum(script_of(ch) == "word" for ch in term)
    if cjk + word < 2 or len(term) > 30 or cjk > (12 if quoted else 8):
        return False
    if term in _BOT_NAMES or term in _GENERIC or _LAUGH.match(term) or re.search(r"(.)\1\1", term):
        return False
    if quoted:
        return True
    if _BAD_START.match(term) or _BAD_END.search(term) or _BAD_ANYWHERE.search(term):
        return False
    # 中文被空白切成兩段以上的像一句話；英文的多字專名（Blue Archive）照收
    parts = term.split()
    return not (len(parts) > 1 and any(script_of(p[0]) == "cjk" for p in parts))


def asked_terms(text: str) -> list[AskedTerm]:
    text = (text or "").strip()
    if not text or len(text) > ASK_MAX_CHARS or not _ASK_HINT.search(text):
        return []
    lines = [line for line in text.splitlines() if not line.lstrip().startswith(">")]
    text = _NOISE.sub(" ", "\n".join(lines))
    found: list[AskedTerm] = []
    for clause in _SPLIT.split(text):
        clause = _TRAILING.sub("", _strip_fillers(clause.strip())).strip()
        if not clause:
            continue
        for form, pattern in _PATTERNS:
            match = pattern.match(clause)
            if not match:
                continue
            raw = match.group("x").strip()
            quote = _QUOTED.search(raw)
            term = (quote.group("q") if quote else raw).strip()
            if _plausible(term, quoted=bool(quote)) and all(t.term.lower() != term.lower() for t in found):
                found.append(AskedTerm(term, form, bool(quote)))
            break
    return found


# ── 白天收候選（寫進 knowledge.sightings） ──

def collecting() -> Optional[set[int]]:
    """現在收不收候選：開關 `knowledge_mode` 是 dry_run 或 on、群主設過夜間不讀的頻道清單。收就回那份清單（可能是空的），
    不收回 None。清單要讀整份設定檔，所以呼叫端先確定真的有候選再問。"""
    if switches.current().knowledge_mode not in ("dry_run", "on"):
        return None
    from settings.channel_registry import knowledge_excluded_ids
    return knowledge_excluded_ids()


def _readable(guild, channel_id: int) -> bool:
    ids = collecting()
    if ids is None:
        return False
    from settings.channel_registry import knowledge_channel_excluded
    return not knowledge_channel_excluded(guild, channel_id, ids)


def _member_parts(guild) -> list[str]:
    """名字檢查用的片段：Discord 上的名字，加 bot 匯出給 search-mcp 的那份（含自介、印象裡的暱稱）。"""
    parts = set(name_parts(n for names in member_names_from_guild(guild).values() for n in names))
    return sorted(parts | set(exported_name_parts() or ()))


def _names_member(term: str, parts: list[str]) -> bool:
    """跟查詢字出網前同一套檢查：名字在詞裡任何位置都算（「糯糯生日」「糯糯哥」）、含識別碼也算。"""
    return query_names_member(term, parts) is not None


def _not_members(terms: list[AskedTerm], guild) -> list[AskedTerm]:
    parts = _member_parts(guild)
    return [t for t in terms if not _names_member(t.term, parts)]


def _channel_ids(channel) -> tuple[Optional[int], Optional[int]]:
    from llm.storage.raw_message_store import channel_keys
    channel_id, thread_id = channel_keys(channel)
    return int(channel_id), (int(thread_id) if thread_id else None)


def asked_sightings_in_message(message) -> list[Sighting]:
    """一則群友訊息裡「X 是什麼」的候選；不收的情況回空（沒有問句、不收、不能讀的頻道、詞是群友名字、bot 或 webhook）。"""
    guild = getattr(message, "guild", None)
    if guild is None or getattr(message.author, "bot", False) or getattr(message, "webhook_id", None):
        return []
    asked = asked_terms(message.content)
    if not asked or not _readable(guild, message.channel.id):
        return []
    channel_id, thread_id = _channel_ids(message.channel)
    seen_on = message.created_at.astimezone(APP_TZ).date()
    return [Sighting(term=t.term, origin="asked", seen_on=seen_on, guild_id=guild.id, channel_id=channel_id, thread_id=thread_id,
                     message_id=message.id, author_id=message.author.id, quote=message.content)
            for t in _not_members(asked, guild)]


def asked_sightings_in_askai(question: str, *, guild, channel, interaction_id: int, user_id: int,
                             at: datetime) -> list[Sighting]:
    """/askai 問題裡的「X 是什麼」：跟一般訊息一樣的條件；`message_id` 存那次指令的 id（/askai 沒有群友的訊息）。"""
    if guild is None or channel is None:
        return []
    asked = asked_terms(question)
    if not asked or not _readable(guild, channel.id):
        return []
    channel_id, thread_id = _channel_ids(channel)
    return [Sighting(term=t.term, origin="askai", seen_on=at.astimezone(APP_TZ).date(), guild_id=guild.id,
                     channel_id=channel_id, thread_id=thread_id, message_id=interaction_id, author_id=user_id, quote=question)
            for t in _not_members(asked, guild)]


def _write_sightings(sightings: list[Sighting]) -> None:
    try:
        written = KnowledgeStore().add_sightings(sightings)
    except KnowledgeStoreError as exc:
        logger.warning("夜間候選寫不進資料庫（%d 筆略過）：%s", len(sightings), exc)
        return
    logger.info("夜間候選：%s（新寫 %d 筆）", "、".join(dict.fromkeys(s.term for s in sightings)), written)


def _spawn_write(sightings: list[Sighting]) -> None:
    if sightings:
        spawn(asyncio.to_thread(_write_sightings, sightings), name="收夜間候選")


def collect_asked(message) -> None:
    """`on_message` 叫：有候選才丟背景寫（絕大多數訊息在問句判斷就回，不開背景工作）。"""
    try:
        _spawn_write(asked_sightings_in_message(message))
    except Exception as exc:  # 邊界：收候選出錯不能擋這則訊息後面的處理（插話、表情補字典）
        logger.warning("收夜間候選失敗：%s", exc, exc_info=True)


def collect_askai(question: str, interaction) -> None:
    """/askai 收到問題時叫：從 interaction 拿伺服器、頻道、指令 id、發問者、時間。"""
    try:
        _spawn_write(asked_sightings_in_askai(
            question, guild=interaction.guild, channel=interaction.channel, interaction_id=interaction.id,
            user_id=interaction.user.id, at=interaction.created_at))
    except Exception as exc:  # 邊界：收候選出錯不能擋這題回答
        logger.warning("收 /askai 的夜間候選失敗：%s", exc, exc_info=True)


#: 查詢字在問「這是什麼意思、什麼梗」的記號（模型照查詢規則查不懂的詞時會加）；沒有這類記號的是查事實（規格、天氣、
#: 新聞、遊戲資料），不收
_MEANING_MARKERS = ("是什麼意思", "是什麼梗", "是啥意思", "是啥梗", "什麼意思", "啥意思", "什麼梗", "是什麼", "是啥", "是誰",
                    "意思", "梗", "由來", "出處")
_MEANING_WORDS = frozenset({"meaning", "meme", "mean", "means", "slang"})
#: 去掉記號後，查詢字裡還會有的不是詞本身的字
_LOOKUP_NOISE = frozenset({"什麼", "啥", "誰", "來源", "中文", "翻譯", "網路用語", "用語", "what", "is", "does", "the", "a", "an",
                           "of", "origin"})
#: 版本號、日期不算詞（「3.7」「11/27」）；純數字的諧音（「484」）照收
_NUMBERISH = re.compile(r"^\d+(?:[.\-/:]\d+)+$")


def _strip_marker(token: str) -> str:
    """詞後面黏著的記號拿掉（「何意味是什麼梗」→「何意味」）。"""
    changed = True
    while changed:
        changed = False
        for marker in _MEANING_MARKERS:
            if token.endswith(marker) and len(token) > len(marker):
                token, changed = token[:-len(marker)], True
    return token


def lookup_term(query: str, texts: list[str]) -> Optional[tuple[str, int]]:
    """查詢字是在問某個詞的意思、而且那個詞在對話裡原樣出現 →（詞, 第幾則）；不是問意思、或都對不上回 None。
    去掉記號與雜字後從最長的一段往短的找；中文那段在對話裡常是連著寫的，空白隔開的幾個詞也試連起來的寫法。"""
    words = query.split()
    if not any(m in query for m in _MEANING_MARKERS) and not any(w.lower() in _MEANING_WORDS for w in words):
        return None
    tokens = []
    for word in words:
        if word.lower() in _MEANING_WORDS or word in _MEANING_MARKERS:
            continue
        word = _strip_marker(word)
        if word and word.lower() not in _LOOKUP_NOISE and not _NUMBERISH.match(word):
            tokens.append(word)
    lowered = [text.lower() for text in texts]
    for size in range(len(tokens), 0, -1):
        for start in range(len(tokens) - size + 1):
            run = tokens[start:start + size]
            for term in dict.fromkeys((" ".join(run), "".join(run))):
                if _NUMBERISH.match(term) or not _plausible(term, quoted=False):
                    continue
                needle = term.lower()
                for index, text in enumerate(lowered):
                    if _found(text, needle, strict=term.isascii()):
                        return term, index
    return None


def lookup_sightings(looked: list[tuple[str, tuple[dict[str, str], ...]]], messages: list, *, guild) -> list[Sighting]:
    """插話時琇紫查過的詞：查詢字裡有一段在她看到的群友訊息裡原樣出現，才收，出處是那一則。"""
    if guild is None or not looked:
        return []
    humans = [m for m in messages if m is not None and not getattr(m.author, "bot", False) and getattr(m, "content", "")]
    if not humans or collecting() is None:
        return []
    parts = _member_parts(guild)
    rows: list[Sighting] = []
    for query, top in looked:
        found = lookup_term(query, [m.content for m in humans])
        if found is None or _names_member(found[0], parts):
            continue
        term, index = found
        source = humans[index]
        if not _readable(guild, source.channel.id):
            continue
        channel_id, thread_id = _channel_ids(source.channel)
        rows.append(Sighting(term=term, origin="lookup", seen_on=source.created_at.astimezone(APP_TZ).date(),
                             guild_id=guild.id, channel_id=channel_id, thread_id=thread_id, message_id=source.id,
                             author_id=source.author.id, quote=source.content, query=query, results=top))
    return rows


def askai_looked_up(web_calls: Iterable[dict], intel_calls: Iterable[dict]) -> list[tuple[str, tuple[dict[str, str], ...]]]:
    """/askai 這題真的去查的網路搜尋與情報搜尋：（查詢字, 前幾筆）。跟插話的 `ambient_search.looked_up` 同一套條件：
    天氣、匯率、名字檢查碰到的、沒寫查詢字的不算。紀錄的樣子不同（`WebSearchTools.calls`、`IntelSearchSession.calls`）：
    網搜只留得到前 3 筆的網址，情報搜尋只有文章編號、不附。"""
    out = []
    for record in web_calls or ():
        query = str(record.get("query") or "")
        if (record.get("tool") != WEB_TOOL_NAME or not query or record.get("kind") in ANSWER_KINDS
                or record.get("name_check")):
            continue
        out.append((query, tuple({"url": str(url)[:300]} for url in record.get("result_urls") or ())))
    for record in intel_calls or ():
        query = str(record.get("query") or "")
        if record.get("tool") == "search" and query:
            out.append((query, ()))
    return out


def askai_lookup_sightings(looked: list[tuple[str, tuple[dict[str, str], ...]]], question: str, *, guild, channel,
                           interaction_id: int, user_id: int, at: datetime) -> list[Sighting]:
    """/askai 這題查過的詞：查詢字在問某個詞的意思、那個詞在問句裡原樣出現才收（`lookup_term`）。前提、頻道與名字的
    檢查跟問句那份一樣；`message_id` 存指令的 id。"""
    if guild is None or channel is None or not looked or not question:
        return []
    found = [(query, top, hit[0]) for query, top in looked if (hit := lookup_term(query, [question])) is not None]
    if not found or not _readable(guild, channel.id):
        return []
    parts = _member_parts(guild)
    channel_id, thread_id = _channel_ids(channel)
    return [Sighting(term=term, origin="askai", seen_on=at.astimezone(APP_TZ).date(), guild_id=guild.id,
                     channel_id=channel_id, thread_id=thread_id, message_id=interaction_id, author_id=user_id,
                     quote=question, query=query, results=top)
            for query, top, term in found if not _names_member(term, parts)]


def collect_askai_lookups(question: str, interaction, *, web_calls, intel_calls) -> None:
    """/askai 生成完叫（高階沒答改用本地時兩次都叫，同一個詞只記一次）：有候選才丟背景寫。問句本身是「X 是什麼」時
    開頭已經記了一列，這筆把查詢字與前幾筆補進那列（`KnowledgeStore.add_sightings`）。"""
    try:
        _spawn_write(askai_lookup_sightings(
            askai_looked_up(web_calls, intel_calls), question, guild=interaction.guild, channel=interaction.channel,
            interaction_id=interaction.id, user_id=interaction.user.id, at=interaction.created_at))
    except Exception as exc:  # 邊界：收候選出錯不能擋這題回答
        logger.warning("收 /askai 查詢的夜間候選失敗：%s", exc, exc_info=True)


def collect_lookups(looked, messages, *, guild) -> None:
    """插話生成完叫（不管有沒有開口）：有候選才丟背景寫。"""
    try:
        _spawn_write(lookup_sightings(looked, messages, guild=guild))
    except Exception as exc:  # 邊界：收候選出錯不能擋這次插話
        logger.warning("收插話查詢的夜間候選失敗：%s", exc, exc_info=True)


def slang_sightings(evidence: dict[str, dict[str, list[str]]], rows: dict[str, dict], *, guild) -> list[Sighting]:
    """群內流行語 → 候選：`evidence` 是 `publish.guild_group_slang_evidence` 的結果，`rows` 是佐證訊息在原始訊息表的那一列
    （`raw_message_store.messages_by_id`）。"""
    from llm.persona.agent.publish import GROUP_SLANG_MIN_PEOPLE
    from settings.channel_registry import knowledge_channel_excluded

    excluded = collecting() if guild is not None else None
    if excluded is None:
        return []
    out: list[Sighting] = []
    for term, who in evidence.items():
        kept = []
        for author_id, ids in who.items():
            for mid in dict.fromkeys(str(i) for i in ids):
                row = rows.get(mid)
                if not row or row.get("is_deleted") or str(row.get("author_id")) != str(author_id):
                    continue
                if term.lower() not in str(row.get("content") or "").lower():
                    continue
                where = row.get("thread_id") or row.get("channel_id")
                if not where or knowledge_channel_excluded(guild, int(where), excluded):
                    continue
                kept.append((author_id, row))
        if len({author_id for author_id, _ in kept}) < GROUP_SLANG_MIN_PEOPLE:
            continue
        for author_id, row in kept:
            out.append(Sighting(term=term, origin="slang", seen_on=row["created_at"].astimezone(APP_TZ).date(),
                                guild_id=guild.id, channel_id=int(row["channel_id"]),
                                thread_id=int(row["thread_id"]) if row.get("thread_id") else None,
                                message_id=int(row["message_id"]), author_id=int(author_id), quote=str(row["content"])))
    return out


def collect_slang(guild, member_names) -> int:
    """群內流行語寫成候選，回新寫進幾筆；不收（開關關著、清單沒設）回 0。同步、讀寫資料庫，呼叫端丟執行緒。"""
    if guild is None or collecting() is None:
        return 0
    from llm.persona.agent.publish import guild_group_slang_evidence
    from llm.storage.raw_message_store import messages_by_id

    evidence = guild_group_slang_evidence(guild.id, member_names)
    if not evidence:
        return 0
    rows = messages_by_id({mid for who in evidence.values() for ids in who.values() for mid in ids})
    sightings = slang_sightings(evidence, rows, guild=guild)
    written = KnowledgeStore().add_sightings(sightings) if sightings else 0
    logger.info("夜間候選（群內流行語）：%d 個詞、%d 則佐證，新寫 %d 筆", len({s.term for s in sightings}), len(sightings), written)
    return written


# ══════════════ 夜間這一半：交給 Hermes 的工作說明與它交回來的 JSON ══════════════

#: 三份工作說明（熱讀，改檔下一輪就生效）：晚上查詞、早上整理新聞、本地補寫草稿。工作包一律放工作的 input，不拼進說明
NIGHT_JOB_PATH = PROMPTS_DIR / "knowledge_night_job.txt"
MORNING_JOB_PATH = PROMPTS_DIR / "knowledge_morning_job.txt"
LOCAL_DRAFT_PATH = PROMPTS_DIR / "knowledge_local_draft.txt"
#: 用量帳上夜間工作的功能名（跟用量帳那邊、主控台的叫法同一組字）
FEATURE_EVENING = "knowledge_evening"
FEATURE_MORNING = "knowledge_morning"
#: 晚上那件快到時間或預算時請它收尾的話（研究的那句是寫報告，這裡是照格式交出已查好的）
NIGHT_WRAP_UP = "快到時間或預算上限了：不要再查新的詞，把已經查好的照格式交出來，還沒查完的那幾個寫 skip。"
MORNING_WRAP_UP = "快到時間或預算上限了：用已經整理好的照格式交出來。"

#: 模型寫回來的欄位最多幾個字（擋寫不停的；真正的字數上限照設定在內容檢查擋）
_HARD_TEXT = 600
_HARD_QUOTE = 600
_HARD_URL = 1000
Category = Literal["news", "version", "meme", "group", "tech", "game", "acg", "event"]
EventCategory = Literal["tech", "game", "acg", "event"]


class WebEvidenceItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    url: str = Field(min_length=1, max_length=_HARD_URL)
    quote: str = Field(default="", max_length=_HARD_QUOTE)
    page_date: Optional[date] = None


class MessageEvidenceItem(BaseModel):
    model_config = ConfigDict(extra="ignore")
    ref: str = Field(pattern=r"^m\d{1,3}$")
    quote: str = Field(default="", max_length=_HARD_QUOTE)


class NightItem(BaseModel):
    """晚上（與本地補寫）交回來的一項：一個詞（c）、一條本地草稿（d）或一條到期重查（v）的結論與佐證。"""
    model_config = ConfigDict(extra="ignore")
    ref: str = Field(pattern=r"^[cdv]\d{1,3}$")
    decision: Literal["write", "skip"]
    skip_reason: str = Field(default="", max_length=_HARD_TEXT)
    kind: Literal["public", "group", "both"] = "public"
    category: Category = "meme"
    aliases: list[str] = Field(default_factory=list, max_length=12)
    meaning: str = Field(default="", max_length=_HARD_TEXT)
    group_usage: str = Field(default="", max_length=_HARD_TEXT)
    event_date: Optional[date] = None
    active_from: Optional[date] = None
    active_to: Optional[date] = None
    event_ref: Optional[str] = Field(default=None, pattern=r"^e\d{1,3}$")
    web_evidence: list[WebEvidenceItem] = Field(default_factory=list, max_length=8)
    message_evidence: list[MessageEvidenceItem] = Field(default_factory=list, max_length=8)


class MorningEntity(BaseModel):
    model_config = ConfigDict(extra="ignore")
    name: str = Field(min_length=1, max_length=60)
    aliases: list[str] = Field(default_factory=list, max_length=8)


class MorningEvent(BaseModel):
    """早上交回來的一件事（JSON 裡的日期欄叫 `date`）。"""
    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    event_date: date = Field(alias="date")
    title: str = Field(min_length=1, max_length=_HARD_TEXT)
    summary: str = Field(min_length=1, max_length=_HARD_TEXT)
    category: EventCategory
    entities: list[MorningEntity] = Field(default_factory=list, max_length=8)
    sources: list[str] = Field(min_length=1, max_length=12)
    same_as: Optional[str] = Field(default=None, pattern=r"^e\d{1,3}$")


class Parsed(NamedTuple):
    """讀出來的幾項、丟掉幾項（格式不對、代號不在這一批、重複）、整段讀不出 JSON（`readable=False`）。"""
    items: list
    dropped: int
    readable: bool


def _parse_list(text: str, key: str, model: type[BaseModel], keep: Callable[[Any], bool]) -> Parsed:
    """整段 JSON 拿出來（`json_value`），再一項一項驗：壞的那一項丟掉，其他照收。"""
    data = json_value(text or "", dict)
    raw = data.get(key) if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return Parsed([], 0, False)
    items, dropped = [], 0
    for value in raw:
        try:
            item = model.model_validate(value)
        except ValidationError:
            dropped += 1
            continue
        if keep(item):
            items.append(item)
        else:
            dropped += 1
    return Parsed(items, dropped, True)


def parse_night_items(text: str, refs: Iterable[str]) -> Parsed:
    """晚上（與本地補寫）的 `{"items": [...]}`：代號要是這一批給過的、同一個代號只收第一項。"""
    allowed, seen = set(refs), set()

    def keep(item: NightItem) -> bool:
        if item.ref not in allowed or item.ref in seen:
            return False
        seen.add(item.ref)
        return True

    return _parse_list(text, "items", NightItem, keep)


def parse_morning_events(text: str, sources: Iterable[str], events: Iterable[str] = ()) -> Parsed:
    """早上的 `{"events": [...]}`：來源代號都要是這一包的、`same_as` 要是給過的事件代號。"""
    source_refs, event_refs = set(sources), set(events)

    def keep(item: MorningEvent) -> bool:
        return set(item.sources) <= source_refs and (item.same_as is None or item.same_as in event_refs)

    return _parse_list(text, "events", MorningEvent, keep)


# ══════════════ 程式驗證：訊息佐證、網頁佐證、時間錨點、寫進去的字、升級規則 ══════════════

#: 寫進資料庫的字不能有：網址、markdown 連結、程式碼格式、Discord 的提及（白天會原樣帶進琇紫的提示詞）
_UNSAFE_TEXT = re.compile(r"https?://|www\.|\]\(|`|<[@#][!&]?\d*>|@everyone|@here", re.IGNORECASE)
#: 群友訊息裡的網址（自己貼的連結不算佐證）
_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"'）)\]】]+", re.IGNORECASE)
#: 引文裡的省略號：照它切段，每段各自要在原文裡
_ELLIPSIS = re.compile(r"…+|\.{3,}|⋯+")
_QUOTE_MARKS = "「」『』“”\"'《》〈〉"
_WHITESPACE = re.compile(r"\s+")
_META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?([\w-]+)""", re.IGNORECASE)


def _squash(text: str) -> str:
    """比對用的樣子：全形轉半形、簡轉繁（跟搜尋索引同一份正規化，兩邊都轉才公平）、去掉所有空白、小寫。網頁轉成文字時
    一段會斷成好幾行，引文照抄時多半沒有那些換行。"""
    from services.search.text import normalize
    return _WHITESPACE.sub("", normalize(text or "")).lower()


def quote_found(quote: str, page: str, min_chars: int) -> bool:
    """引文照「…」切段，夠長（`min_chars` 字以上）的每一段都要在 `page`（已經 `_squash` 過）裡，而且至少要有一段夠長。"""
    segments = [seg.strip(_QUOTE_MARKS) for seg in _ELLIPSIS.split(_squash(quote))]
    long = [seg for seg in segments if len(seg) >= max(1, min_chars)]
    return bool(long) and all(seg in page for seg in long)


def _has_needle(text: str, needles: Iterable[str]) -> bool:
    """這段字裡有這個詞（或它的別的寫法）：不分大小寫；英數的要前後是字界（跟收候選、白天比對同一個判斷）。"""
    lowered = (text or "").lower()
    return any(n and _found(lowered, n.lower(), strict=n.isascii()) for n in needles)


def normalize_url(url: str) -> str:
    """比對網址用：小寫的主機、去掉 www.、去掉 #後面與結尾的斜線（群友貼的、Hermes 查到的才對得上）。"""
    try:
        parts = urlsplit((url or "").strip())
    except ValueError:
        return (url or "").strip()
    host = (parts.hostname or "").lower().removeprefix("www.")
    path = parts.path.rstrip("/")
    return f"{parts.scheme.lower()}://{host}{path}" + (f"?{parts.query}" if parts.query else "")


def site_of(url: str) -> str:
    """哪個網站（主機名稱去掉 www.、m.）：「要兩個不同網站」照這個數。"""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except ValueError:
        return ""
    for prefix in ("www.", "m."):
        host = host.removeprefix(prefix)
    return host


def message_urls(text: str) -> set[str]:
    return {normalize_url(m.group(0).rstrip(".,;:!?")) for m in _URL_IN_TEXT.finditer(text or "")}


@dataclass
class Check:
    """一則佐證的核對結果：網頁（`url`）或群友訊息（`message_id`）；`ok` 是有沒有通過，`note` 是沒過的原因。
    群友自己貼的連結（`member_link`）照樣核對，但升級時不算。"""
    ok: bool
    note: str = ""
    quote: str = ""
    url: Optional[str] = None
    site: str = ""
    page_date: Optional[date] = None
    member_link: bool = False
    message_id: Optional[int] = None
    author_id: Optional[int] = None

    def evidence(self, sense_id: int = 0) -> Evidence:
        return Evidence(sense_id=sense_id, quote=self.quote[:500], url=self.url, message_id=self.message_id,
                        page_date=self.page_date, verified=self.ok, verify_note=self.note)

    def summary(self) -> dict[str, Any]:
        """執行紀錄裡記的（不記引文）。"""
        where = {"url": self.url, "site": self.site} if self.url else {"message": True}
        return {**where, "ok": self.ok, "note": self.note, **({"member_link": True} if self.member_link else {})}


@dataclass
class PackMessage:
    """工作包裡的一則群友訊息：代號、原始訊息表的編號、誰、哪天、拿掉雜訊後的全文（送出去的是截短的）、裡面的網址。"""
    ref: str
    message_id: int
    author_id: Optional[int]
    guild_id: Optional[int]
    seen_on: date
    text: str
    urls: frozenset = frozenset()


def check_messages(item: NightItem, *, needles: Iterable[str], own: dict[str, PackMessage], rows: dict[str, dict],
                   main_guild_id: Optional[int], min_chars: int) -> list[Check]:
    """訊息佐證：代號要是這個詞在這一批給過的；那一則現在還在原始訊息表（`rows` 是送完之後重讀的）、沒被刪、在主伺服器、
    內文有這個詞；引文要在內文裡（訊息本來就比引文的下限短時，整則照抄也算）。"""
    needles = [n for n in needles if n]
    checks = []
    for ev in item.message_evidence:
        msg = own.get(ev.ref)
        if msg is None:
            checks.append(Check(False, "代號不是這個詞的訊息", quote=ev.quote))
            continue
        row = rows.get(str(msg.message_id))
        base = dict(quote=ev.quote, message_id=msg.message_id, author_id=msg.author_id)
        if not row or row.get("is_deleted"):
            checks.append(Check(False, "訊息不在了或被刪了", **base))
            continue
        if main_guild_id is None or str(row.get("guild_id")) != str(main_guild_id):
            checks.append(Check(False, "不是主伺服器的訊息", **base))
            continue
        text = _NOISE.sub(" ", str(row.get("content") or ""))
        if not _has_needle(text, needles):
            checks.append(Check(False, "訊息裡沒有這個詞", **base))
            continue
        squashed = _squash(text)
        if not quote_found(ev.quote, squashed, min(min_chars, len(squashed))):
            checks.append(Check(False, "引文對不上訊息原文", **base))
            continue
        checks.append(Check(True, **base))
    return checks


class Page(NamedTuple):
    """抓回來的一頁：比對用的全文（`_squash` 過）；抓不到或不能用時 `text` 是空的、`note` 寫原因。"""
    text: str
    note: str = ""
    final_url: str = ""


def _decode(data: bytes, content_type: str) -> str:
    """照標頭或網頁開頭寫的編碼解碼（Big5 的論壇、GBK 的網頁）；寫錯或沒寫就當 UTF-8，壞字換掉。"""
    found = re.search(r"charset=([\w-]+)", content_type or "", re.IGNORECASE)
    charset = found.group(1) if found else None
    if charset is None:
        meta = _META_CHARSET.search(data[:4096])
        charset = meta.group(1).decode("ascii", "ignore") if meta else None
    for encoding in (charset, "utf-8"):
        if not encoding:
            continue
        try:
            return data.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


#: 網頁轉成文字後少於這麼多字就當成沒有內文（多半要跑程式才看得到）
_MIN_PAGE_CHARS = 40


def page_from_bytes(data: bytes, content_type: str, final_url: str) -> Page:
    """抓回來的位元組 → 比對用的全文。不是網頁或純文字的（圖、PDF）、轉完沒有內文的都不能用。同步、吃 CPU，呼叫端丟執行緒。"""
    from services.search.text import html_to_text

    kind = (content_type or "").split(";")[0].strip().lower()
    if kind and not (kind.startswith("text/") or "html" in kind or "xml" in kind):
        return Page("", f"不是網頁（{kind}）", final_url)
    raw = _decode(data, content_type)
    text = _squash(html_to_text(raw) if "<" in raw else raw)
    if len(text) < _MIN_PAGE_CHARS:
        return Page("", "頁面沒有內文（可能要跑程式才看得到）", final_url)
    return Page(text, "", final_url)


async def fetch_page(session, url: str, *, max_bytes: int, timeout: float) -> Page:
    """抓一頁網頁佐證：外人寫的網址，走 `safe_fetch`（只連公開網路、每一跳都檢查、邊讀邊算大小），只讀前 `max_bytes`。"""
    from utils.safe_fetch import PAGE_ACCEPT, browser_headers, fetch

    got = await fetch(session, url, max_bytes=max_bytes, timeout=timeout, truncate=True,
                      headers=browser_headers(accept=PAGE_ACCEPT))
    if got.data is None:
        return Page("", f"抓不到（{got.kind}：{got.reason}）", got.final_url or url)
    return await asyncio.to_thread(page_from_bytes, got.data, got.content_type, got.final_url or url)


def check_web(item: NightItem, *, needles: Iterable[str], pages: dict[str, Page], member_urls: set[str],
              min_chars: int) -> list[Check]:
    """網頁佐證：那一頁（`pages`，照網址先抓好）抓得到、有內文、有這個詞，引文夠長的每一段都在頁面裡。群友自己在工作包的
    訊息裡貼過的連結照樣核對，但標成 `member_link`：升級時不算（不然先貼一個連結再問「X 是什麼」就能自己造佐證）。"""
    needles = [n for n in needles if n]
    checks = []
    for ev in item.web_evidence:
        page = pages.get(ev.url) or Page("", "沒抓")
        base = dict(quote=ev.quote, url=ev.url, site=site_of(page.final_url or ev.url), page_date=ev.page_date,
                    member_link=normalize_url(ev.url) in member_urls
                    or (bool(page.final_url) and normalize_url(page.final_url) in member_urls))
        if not page.text:
            checks.append(Check(False, page.note or "抓不到", **base))
        elif not any(_squash(n) in page.text for n in needles):     # 頁面已經去掉空白，不看字界
            checks.append(Check(False, "頁面裡沒有這個詞", **base))
        elif not quote_found(ev.quote, page.text, min_chars):
            checks.append(Check(False, "引文對不上頁面", **base))
        else:
            checks.append(Check(True, **base))
    return checks


def time_mismatch(first_seen: Optional[date], today: date, page_dates: Iterable[Optional[date]], *, fresh_days: int,
                  stale_days: int) -> bool:
    """時間對不上：群裡這幾天才開始講，而有日期的網頁佐證全都是很久以前的（多半是撞名的舊東西，不是群裡講的那個）。
    沒有日期的佐證不算；一個有日期的都沒有就不擋。"""
    dated = [d for d in page_dates if d is not None]
    if first_seen is None or not dated or (today - first_seen).days > fresh_days:
        return False
    return all((today - d).days > stale_days for d in dated)


def text_problems(label: str, text: str, *, limit: int, member_parts: list[str]) -> list[str]:
    """一段要寫進資料庫、白天會帶給琇紫的字：字數、網址與提及與格式符號、群友的名字。"""
    problems = []
    if len(text or "") > limit:
        problems.append(f"{label}超過 {limit} 字")
    if _UNSAFE_TEXT.search(text or ""):
        problems.append(f"{label}有網址、提及或格式符號")
    if text and _names_member(text, member_parts):
        problems.append(f"{label}有群友的名字")
    return problems


def copies_messages(text: str, sources: Iterable[str], run: int) -> bool:
    """這段字跟工作包裡哪一則群友訊息有連續 `run` 個字一樣（照抄原文）。"""
    squashed = _squash(text)
    if len(squashed) < run:
        return False
    pool = [_squash(src) for src in sources if src]
    return any(squashed[i:i + run] in src for i in range(len(squashed) - run + 1) for src in pool)


def content_problems(item: NightItem, *, settings, member_parts: list[str], package_texts: Iterable[str],
                     colliding: Iterable[str] = ()) -> list[str]:
    """一項要寫的內容能不能寫進去：解釋、群裡的用法、別名各自過 `text_problems`；群裡的用法不能照抄群友的訊息；別名不能
    撞到資料庫裡別的詞（`colliding` 是查過撞到的那幾個）；寫了要寫卻沒有解釋也不行。"""
    s = settings
    problems = []
    if not (item.meaning or item.group_usage).strip():
        problems.append("沒有解釋")
    problems += text_problems("解釋", item.meaning, limit=s.meaning_max_chars, member_parts=member_parts)
    problems += text_problems("群裡的用法", item.group_usage, limit=s.usage_max_chars, member_parts=member_parts)
    if item.group_usage and copies_messages(item.group_usage, package_texts, s.copy_run_chars):
        problems.append("群裡的用法照抄了群友的訊息")
    if len(item.aliases) > s.max_aliases:
        problems.append(f"別名超過 {s.max_aliases} 個")
    for alias in item.aliases:
        problems += text_problems(f"別名「{alias[:20]}」", alias, limit=s.alias_max_chars, member_parts=member_parts)
    clash = sorted(set(colliding))
    if clash:
        problems.append("別名撞到別的詞：" + "、".join(a[:20] for a in clash[:3]))
    return problems


def promotable(kind: str, web: list[Check], messages: list[Check], *, problems: Iterable[str], mismatch: bool,
               settings) -> tuple[bool, list[str]]:
    """能不能升可信：公開名詞要有 `web_min_sites` 個不同網站的網頁通過（群友自己貼的不算），群內用語要有 `group_min_messages`
    則通過的訊息、來自 `group_min_people` 個人，兩者都有的兩樣都要；時間對不上、內容不過都不升。回（升不升, 理由）。"""
    s = settings
    reasons = list(problems)
    if mismatch:
        reasons.append("時間對不上（群裡最近才講，佐證都是很久以前的）")
    if kind in ("public", "both"):
        sites = {c.site for c in web if c.ok and not c.member_link and c.site}
        if len(sites) < s.web_min_sites:
            reasons.append(f"通過核對的網頁只有 {len(sites)} 個網站（要 {s.web_min_sites} 個，群友自己貼的不算）")
    if kind in ("group", "both"):
        passed = [c for c in messages if c.ok]
        people = {c.author_id for c in passed if c.author_id is not None}
        if len(passed) < s.group_min_messages or len(people) < s.group_min_people:
            reasons.append(f"通過核對的群友訊息 {len(passed)} 則、{len(people)} 個人"
                           f"（要 {s.group_min_messages} 則、{s.group_min_people} 個人）")
    return not reasons, reasons
