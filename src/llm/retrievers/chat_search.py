"""搜尋這個伺服器的聊天紀錄，做成給模型用的工具：/askai 問「誰說過／誰常說某句話」「之前有人提過…嗎」時，
由模型自己決定要不要查、查什麼（開關 `askai_chat_search_mode`）；插話用鎖在所在頻道的那一種（`ambient_chat_search_mode`）。

架構定位：服務層（`llm/retrievers`）。上層：介面層 `commands.llm_commands`（和情報、網路搜尋一起交給
`run_with_intel(also=…)`，模型在同一個工具輪裡挑）、功能層 `llm.ambient.ambient_reply`（建好交給 `ambient_search`）。下層：`context_retriever.search_chat`（語意路）、pgvector
（字面路，`LLMServiceSettings.pgvector_connect`）、`llm.preprocess.person_anchor`（名字#尾碼）、`emoji_text_utils`（品質閘）。
不 import discord：成員名字、頻道名稱、bot 自己的 id 由指令層查好交進來。

介面：
- `ChatSearchTools(settings=, member_names=, channel_names=, self_id=, instructions=, fixed_channel_id=, allowed_channel_ids=, pending_deleted=)`：`ToolRunner`——
  `tools`（宣告一個 chat_search）、`instructions`（規則檔 `askai_chat_search_rules.txt`，改檔即生效）、`execute`；
  `calls` 記這次請求查了什麼（寫進 /askai 的回應紀錄）。`phrase_search`／`topic_search` 是兩種模式的後端（同步、碰 DB）。
- `CHAT_SEARCH_TOOL`：宣告（名稱與說明是模型決定要不要查的依據）；`ONE_CHANNEL_TOOL` 是鎖在一個頻道時的宣告。
- `earliest_mention(term, timeout_seconds=)`：聊天表裡含這個詞的訊息，每個頻道最早那則的時間（夜間資料庫查「群裡第一次
  出現」用；能不能讀那個頻道由呼叫端照自己的規則濾）。同步、碰 DB，逾時與資料庫錯誤往外丟。

規則：
- 兩種模式由模型選：phrase＝照字面找（ILIKE 子字串）、按人與頻道計數＋每人最近幾則原文，給「誰常說、誰說過」這類要數
  的問題；topic＝照意思找（`search_chat` 全庫、同一人同一句折成一則），回最像的幾則例句，加上「最像的 N 句裡誰說了幾句」
  的統計（距離在上限內才算、同一句重複講的算次數），給印象、話題與「誰最常欺負／嘲笑／稱讚…」這類沒有字面關鍵字的題目。
  phrase 一筆都沒有時自動改走 topic，回傳裡註明「不是一字不差」。`contains` 把兩種模式的範圍都鎖在含某個詞的句子。
- `since`（本地日期 YYYY-MM-DD）把兩種模式都鎖在那天 00:00 起的訊息：問「最近在聊什麼」時，全時間的語意搜尋會被舊的
  相似句佔掉名額。換成向量庫存的 UTC isoformat 字串再比大小（同一種寫法，字串比大小就是比先後）；讀不懂或晚於今天回錯誤。
- 結果一律標「頻道、名字#尾碼、時間」：/askai 本來只看一個頻道的視窗，全庫搜回來的東西不標出處會混在一起。
- 聊天表沒存 guild_id（只有 channel_id），bot 目前只在一個伺服器，所以不分伺服器。bot 自己的訊息不算（`self_id`）。
- 給了 `allowed_channel_ids`（/askai 交發問者看得到的頻道與討論串）就只回這些頻道的訊息，頻道名稱也只認這些：
  bot 看得到全部頻道，但不能替看不到的人轉述。封存的討論串不在快取裡、算不出誰看得到，一律當成看不到。
  在 Python 端濾，不放進 SQL：metadata 沒有統計資料，`= ANY(幾十個頻道)` 會讓規劃器改走全表掃描；
  語意模式多撈一倍，補被濾掉的那些。
- 給了 `fixed_channel_id` 就只查那個頻道：宣告裡沒有 `channel` 參數，模型填了也不看。插話是在公開頻道回話，
  全庫搜回來的東西會帶著別的頻道（成人頻道、管理群、私人討論串）的名稱與原文，所以鎖在它所在的那一個。
- 群友已經刪掉的訊息不給模型看原文：聊天向量庫沒有刪除的路徑，刪了的還在裡面，照原始訊息表的軟刪記號濾掉。
  語意模式對折疊後要用的那些則（最多 `topic_tally_limit`）查一次；字面模式只查要附的例句（每人多留幾則備用），計數不扣
  ——逐筆回原始訊息表查太貴（資料不在快取時把查詢時間加倍、常見詞會撞逾時），而已刪的只佔千分之幾。
  刪除記號是批次寫進資料庫的，剛刪的那一分鐘資料庫還看不到：上層把「還沒寫進去的已刪 id」的函式交進來
  （`pending_deleted=`，這一層不能 import 寫入端），兩邊合起來算。
- 掃描、向量查詢、查已刪這三條查詢都有時間上限（`statement_timeout_seconds`），逾時回錯誤給模型；語意模式查詢失敗也回錯誤，不回「0 句」
  （模型會把沒查成當成沒這回事）。字面模式要找的話不到 `phrase_min_chars` 個字就改照意思找，回傳裡註明。
- 任何失敗（參數錯、名字對不到、DB 壞）都回 `{"error": ...}` 給模型，不往外丟。DB 是同步的，`execute` 丟到執行緒。

例外與決策：topic 的統計只數最像的 N 句、不是全庫，向量抓的是主題不是態度，含蓄的欺負會漏；要判態度得再加一層 reranker，
等看過效果再說。字面比對用 ILIKE 子字串而不是 `dedup_key` 的正規化——資料庫端沒有同一份正規化；句子中間夾標點或空白
（「好 了 啦」）會漏，模型可以換寫法再查。字面模式一次掃描就把計數與最近幾則一起算出來（CTE 引用兩次會物化一次）：
三個字以上走 text 的 trigram 索引，幾毫秒；兩個字以下用不到索引、要掃整張表，資料在快取裡約 0.3 秒，
不在時十幾秒（這台的記憶體留不住這塊快取，多半是後者）。鎖頻道省不了：插話那個頻道佔全表九成七以上。
語意模式是先折疊（同一人同一句只留最新那則當代表）再查已刪：代表那則被刪時整組一起不見、連次數也少算，
代表沒刪而組裡有已刪的則次數多算。已刪只佔千分之幾、給出去的文字不會多，先這樣。
"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import time
from collections import defaultdict
from datetime import date, datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

from llm.client.tool_calls import ToolArgumentError, parse_arguments
from llm.preprocess import person_anchor
from llm.preprocess.emoji_text_utils import is_emoji_or_symbol_only, is_link_only
from llm.retrievers import context_retriever
from sys_settings.llm_settings import AskAIChatSearchSettings, LLMServiceSettings
from sys_settings.pgvector_settings import HYBRID_RETRIEVAL_SETTINGS
from sys_settings.time_settings import APP_TZ
from utils import hot_files
from utils.user_dates import parse_user_date

logger = logging.getLogger(__name__)

_LLM_SETTINGS = LLMServiceSettings()
MODES = ("phrase", "topic")
#: 原始訊息表：只讀它的軟刪記號，用來濾掉群友已經刪掉的訊息
_RAW_TABLE = "discord_messages_raw"
#: 字面模式每個人的例句多留幾則備用：剛好挑到已刪的訊息時有得補
_EXAMPLE_SPARES = 3

#: 宣告給模型的工具（名稱與說明是模型決定要不要查的依據）
CHAT_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "chat_search",
        "description": (
            "搜尋這個伺服器的聊天紀錄（發問者看得到的頻道；沒給 since 就是所有時間）。問「誰說過／誰常說某句話」「之前有人提過某件事嗎」"
            "「某人講過什麼」「最近在聊什麼」時用。phrase＝照字面找那句話、按人與頻道計數，附每人最近幾則原文（口頭禪、名言、要數次數的問題）；"
            "topic＝照意思找（印象、話題、誰最常欺負／嘲笑／稱讚某人這類沒有固定字眼的行為），回最像的幾則含誰、哪個頻道、何時，"
            "加上最像的句子裡誰說了幾句的統計。結果裡的 name 是「名字#尾碼」。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "要找的那句話（phrase）或主題（topic）；不要把「誰常說」這類問法寫進去"},
                "mode": {"type": "string", "enum": list(MODES),
                         "description": "phrase＝字面、計數；topic＝語意。沒給就是 topic"},
                "author": {"type": "string", "description": "只找這個人說的：用對話或名字對照裡看到的名字，可含 #尾碼"},
                "channel": {"type": "string", "description": "只找這個頻道（頻道名稱）"},
                "contains": {"type": "string",
                             "description": "句子裡要含的詞，把範圍鎖在提到它的句子（例：找對阿喵說的話就填 阿喵）"},
                "since": {"type": "string",
                          "description": "只找這天（含）之後的訊息，YYYY-MM-DD。問最近、這幾天、某天以來在聊什麼時給那段時間的起點，"
                                         "舊的相似句才不會佔掉名額"},
            },
            "required": ["query"],
        },
    },
}


def _one_channel_tool() -> dict[str, Any]:
    """鎖在一個頻道時的宣告：沒有 channel 參數，說明只講這個頻道。內容固定，接上去不會讓提示詞快取每次失效。"""
    tool = copy.deepcopy(CHAT_SEARCH_TOOL)
    function = tool["function"]
    function["description"] = function["description"].replace(
        "搜尋這個伺服器的聊天紀錄（發問者看得到的頻道；沒給 since 就是所有時間）", "搜尋這個頻道的聊天紀錄（沒給 since 就是所有時間）")
    del function["parameters"]["properties"]["channel"]
    return tool


ONE_CHANNEL_TOOL: dict[str, Any] = _one_channel_tool()


def _connect():
    return _LLM_SETTINGS.pgvector_connect()


def _when(ts: Any) -> str:
    """向量庫的 timestamp（isoformat，帶 +00:00）→ 本地時間「YYYY-MM-DD HH:MM」；讀不懂回空字串。"""
    try:
        dt = datetime.fromisoformat(str(ts))
    except (TypeError, ValueError):
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(APP_TZ).strftime("%Y-%m-%d %H:%M")


def _today() -> date:
    """本地的今天（測試換掉它）。"""
    return datetime.now(APP_TZ).date()


def _since_bound(raw: Any) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """模型給的 since → (那天, 向量庫比大小用的下限, 給模型的錯誤)；沒給三個都是 None。

    下限是那天本地 00:00 換成 UTC 的 isoformat：向量庫存的 timestamp 是 `created_at.isoformat()`（UTC、帶 +00:00），
    同一種寫法字串比大小才等於比先後。"""
    text = str(raw or "").strip()
    if not text:
        return None, None, None
    day = parse_user_date(text)
    if day is None:
        return None, None, f"since 要寫成 YYYY-MM-DD（例：{_today():%Y-%m-%d}），收到的是「{text}」"
    if day > _today():
        return None, None, f"since 不能晚於今天（{_today():%Y-%m-%d}）"
    bound = datetime.combine(day, datetime.min.time(), tzinfo=APP_TZ).astimezone(timezone.utc).isoformat()
    return f"{day:%Y-%m-%d}", bound, None


def _clip(text: str, limit: int) -> str:
    text = re.sub(r"\s+", " ", (text or "")).strip()
    return text if len(text) <= limit else text[: max(1, limit - 1)] + "…"


class ChatSearchTools:
    """一次 /askai 請求的聊天紀錄搜尋工具（`llm.client.tool_calls.ToolRunner`）。"""

    def __init__(self, *, member_names: Mapping[Any, list[str]], channel_names: Mapping[Any, str],
                 self_id: Any = None, settings: Optional[AskAIChatSearchSettings] = None,
                 instructions: Optional[str] = None, fixed_channel_id: Any = None,
                 allowed_channel_ids: Optional[Iterable[Any]] = None,
                 pending_deleted: Optional[Callable[[], Iterable[Any]]] = None):
        self.settings = settings or AskAIChatSearchSettings()
        #: author_id → [顯示名稱, …]（`member_names_from_guild`；第一個是顯示名稱，bot 不在裡面）
        self.member_names = {str(uid): list(names) for uid, names in member_names.items() if names}
        #: 只回這些頻道與討論串的訊息（None＝不限；/askai 交發問者看得到的）
        self.allowed_channel_ids = (frozenset(str(cid) for cid in allowed_channel_ids)
                                    if allowed_channel_ids is not None else None)
        #: channel_id → 頻道或 thread 名稱（只有指令層查得到的；封存的 thread 標成未知頻道；有白名單時只留名單裡的）
        self.channel_names = {str(cid): str(name) for cid, name in channel_names.items()
                              if name and self.allowed(cid)}
        self.self_id = str(self_id) if self_id else None
        #: 給了就只查這個頻道（宣告裡也沒有 channel 參數）
        self.fixed_channel_id = str(fixed_channel_id) if fixed_channel_id else None
        #: 取「收到刪除事件、還沒寫進資料庫」的訊息 id 的函式（上層交進來；沒給就只看資料庫）
        self._pending_deleted = pending_deleted
        #: 怎麼用這個工具（接在系統提示詞後面，見 `LLMService.generate_reply`）
        self.instructions = (
            instructions if instructions is not None
            else hot_files.read_text(self.settings.rules_path, label="聊天紀錄搜尋規則")
        )
        #: 這次請求呼叫過的工具與結果摘要（寫進 /askai 的回應紀錄）
        self.calls: list[dict[str, Any]] = []

    @property
    def tools(self) -> list[dict[str, Any]]:
        return [ONE_CHANNEL_TOOL if self.fixed_channel_id else CHAT_SEARCH_TOOL]

    # ── 名字、頻道 ────────────────────────────────────────────────────────
    def label(self, user_id: Any) -> str:
        names = self.member_names.get(str(user_id or ""))
        if names:
            return person_anchor.label(names[0], user_id)
        tail = person_anchor.suffix(user_id)
        return f"已離開的成員#{tail}" if tail else "已離開的成員"

    def allowed(self, channel_id: Any) -> bool:
        """這個頻道的訊息能不能給模型看：沒有白名單都可以，有白名單只看名單裡的。"""
        return self.allowed_channel_ids is None or str(channel_id or "") in self.allowed_channel_ids

    def channel_label(self, channel_id: Any) -> str:
        return self.channel_names.get(str(channel_id or "")) or "未知頻道"

    def resolve_author(self, raw: Any) -> tuple[Optional[str], Optional[str]]:
        """模型給的名字 → author_id。對到一個人回 (id, None)；對不到或對到好幾個回 (None, 給模型的錯誤)。"""
        # `@` 後面可能隔著空白：交給 Hermes 的題目是那個寫法，模型會照抄
        text = str(raw or "").strip().lstrip("@").strip()
        if not text:
            return None, None
        mention = re.fullmatch(r"<@!?(\d+)>|(\d{15,})", text)
        if mention:
            return (mention.group(1) or mention.group(2)), None
        anchored = re.fullmatch(r"(.*?)\s*#(\d{2,})", text)
        name, tail = (anchored.group(1).strip(), anchored.group(2)) if anchored else (text, "")
        key = name.casefold()
        exact: list[str] = []
        partial: list[str] = []
        for uid, names in self.member_names.items():
            if tail and not uid.endswith(tail):
                continue
            folded = [n.casefold() for n in names]
            if key and key in folded:
                exact.append(uid)
            elif key and any(key in n for n in folded):
                partial.append(uid)
            elif not key and tail:
                exact.append(uid)
        hits = exact or partial
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            return None, f"找不到叫「{text}」的人：用對話或名字對照裡看到的名字（可含 #尾碼）"
        shown = "、".join(self.label(uid) for uid in hits[:6])
        return None, f"有好幾個人對得上「{text}」：{shown}；請用帶 #尾碼的名字"

    def resolve_channel(self, raw: Any) -> tuple[Optional[str], Optional[str]]:
        text = str(raw or "").strip().lstrip("#")
        if not text:
            return None, None
        if text.isdigit() and text in self.channel_names:
            return text, None
        key = text.casefold()
        exact = [cid for cid, name in self.channel_names.items() if name.casefold() == key]
        partial = [cid for cid, name in self.channel_names.items() if key in name.casefold()]
        hits = exact or partial
        if len(hits) == 1:
            return hits[0], None
        if not hits:
            return None, f"沒有叫「{text}」的頻道"
        return None, f"有好幾個頻道對得上「{text}」：{'、'.join(self.channel_names[c] for c in hits[:6])}"

    # ── 執行 ──────────────────────────────────────────────────────────────
    async def execute(self, name: str, arguments: Any) -> str:
        """執行一個工具呼叫，回傳給模型的 JSON 字串；失敗也回 `{"error": ...}`，不往外丟。"""
        started = time.perf_counter()
        record: dict[str, Any] = {"tool": name, "arguments": str(arguments)[:300]}
        try:
            payload = await self._execute(name, arguments, record)
        except Exception as exc:   # 邊界：每個工具呼叫；失敗轉成錯誤回給模型，不中斷回答
            logger.warning("聊天搜尋工具失敗 tool=%s：%s: %s", name, type(exc).__name__, exc)
            payload = {"error": f"這次查不到（{type(exc).__name__}），請就手上的資料回答"}
        record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        if "error" in payload:
            record["error"] = str(payload["error"])[:200]
        self.calls.append(record)
        return json.dumps(payload, ensure_ascii=False)

    async def _execute(self, name: str, arguments: Any, record: dict[str, Any]) -> dict[str, Any]:
        if name != CHAT_SEARCH_TOOL["function"]["name"]:
            return {"error": f"沒有名為 {name} 的工具；可用的是：chat_search"}
        try:
            args = parse_arguments(arguments)
        except ToolArgumentError as exc:
            return {"error": str(exc)}
        query = str(args.get("query") or "").strip()
        if not query:
            return {"error": "query 不能是空的：寫要找的那句話或主題"}
        mode = str(args.get("mode") or "topic").strip().lower()
        if mode not in MODES:
            return {"error": f"mode 只能是 {'／'.join(MODES)}"}
        author_id, error = self.resolve_author(args.get("author"))
        if error:
            return {"error": error}
        if self.fixed_channel_id:
            channel_id = self.fixed_channel_id      # 模型填了 channel 也不看
        else:
            channel_id, error = self.resolve_channel(args.get("channel"))
            if error:
                return {"error": error}
        contains = str(args.get("contains") or "").strip() or None
        since, since_timestamp, error = _since_bound(args.get("since"))
        if error:
            return {"error": error}
        record.update(query=query, mode=mode, author_id=author_id, channel_id=channel_id, contains=contains)
        if since:
            record["since"] = since
        scope = {"author_id": author_id, "channel_id": channel_id, "contains": contains,
                 "since_timestamp": since_timestamp}
        payload = await self._search(query, mode, scope, record)
        if since:
            payload["since"] = since
        return payload

    async def _search(self, query: str, mode: str, scope: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
        """照模式查；字面太短或一筆都沒有改照意思找，回傳裡註明。"""
        too_short = mode == "phrase" and len("".join(query.split())) < self.settings.phrase_min_chars
        if too_short:
            record["fallback"] = "topic"
            payload = await asyncio.to_thread(self.topic_search, query, **scope)
            payload["note"] = (f"「{query}」太短，沒有照字面數（至少 {self.settings.phrase_min_chars} 個字才數得動），改照意思找。"
                               + payload["note"])
        elif mode == "phrase":
            payload = await asyncio.to_thread(self.phrase_search, query, **scope)
            if payload["total"]:
                record["result_count"] = payload["total"]
                return payload
            record["fallback"] = "topic"
            payload = await asyncio.to_thread(self.topic_search, query, **scope)
            payload["note"] = f"照字面找不到「{query}」，改照意思找。" + payload["note"]
        else:
            payload = await asyncio.to_thread(self.topic_search, query, **scope)
        record["result_count"] = payload["counted"]
        return payload

    # ── 兩種模式的後端（同步、碰 DB） ─────────────────────────────────────
    def phrase_search(self, query: str, *, author_id: Optional[str] = None, channel_id: Optional[str] = None,
                      contains: Optional[str] = None, since_timestamp: Optional[str] = None) -> dict[str, Any]:
        """照字面找：按人與頻道計數，每人附最近幾則原文。一次掃描：計數與最近幾則都從同一個 CTE 來。
        `since_timestamp` 是向量庫寫法的時間下限（`_since_bound`），計數與例句都只算那之後的。"""
        s = self.settings
        where = ["text ILIKE %s ESCAPE '\\'"]
        params: list[Any] = [context_retriever.ilike_pattern(query)]
        if contains:
            where.append("text ILIKE %s ESCAPE '\\'")
            params.append(context_retriever.ilike_pattern(contains))
        if author_id:
            where.append("metadata_->>'author_id' = %s")
            params.append(author_id)
        if channel_id:
            where.append("metadata_->>'channel_id' = %s")
            params.append(channel_id)
        if since_timestamp:
            where.append("metadata_->>'timestamp' >= %s")
            params.append(since_timestamp)
        table = HYBRID_RETRIEVAL_SETTINGS.physical_table(HYBRID_RETRIEVAL_SETTINGS.get_chat_table_name())
        sql = f"""
            WITH hits AS (
                SELECT metadata_->>'author_id' AS author, metadata_->>'channel_id' AS channel,
                       metadata_->>'timestamp' AS ts, text, metadata_->>'message_id' AS mid
                FROM {table} WHERE {' AND '.join(where)}
            )
            SELECT 'count', author, channel, count(*)::text, max(ts), NULL FROM hits GROUP BY author, channel
            UNION ALL
            SELECT 'recent', author, channel, ts, text, mid
            FROM (SELECT author, channel, ts, text, mid FROM hits ORDER BY ts DESC LIMIT %s) AS recent
        """
        with _connect() as conn:
            with conn.cursor() as cur:
                # 沒有 trigram 索引時是全表掃描，冷快取可能十幾秒；超過就放棄、回錯誤給模型（SET LOCAL 只活在這個交易）
                cur.execute("SET LOCAL statement_timeout = %s", (int(s.statement_timeout_seconds * 1000),))
                cur.execute(sql, tuple([*params, s.phrase_scan_rows]))
                rows = cur.fetchall()
        groups = [(author, channel, int(n), last) for kind, author, channel, n, last, _mid in rows
                  if kind == "count" and self.allowed(channel)]
        recent = [(author, channel, ts, text, mid) for kind, author, channel, ts, text, mid in rows
                  if kind == "recent" and self.allowed(channel)]

        counts: dict[str, int] = defaultdict(int)
        per_channel: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        latest: dict[str, str] = {}
        for author, channel, n, last in groups:
            author = str(author or "")
            if not author or author == self.self_id:
                continue
            counts[author] += int(n)
            per_channel[author][str(channel or "")] += int(n)
            latest[author] = max(latest.get(author, ""), str(last or ""))
        listed = sorted(counts, key=lambda a: (-counts[a], a))[: s.phrase_speakers]
        # 例句：只替要列出來的人挑，每人多留幾則備用，再一次問「這幾則有沒有被刪」——刪掉的原文不給模型看
        candidates: dict[str, list[tuple[Any, Any, str, Any]]] = defaultdict(list)
        for author, channel, ts, text, mid in recent:
            author = str(author or "")
            if author in listed and len(candidates[author]) < s.phrase_examples + _EXAMPLE_SPARES:
                candidates[author].append((channel, ts, text, mid))
        deleted = self._deleted_ids([mid for rows in candidates.values() for _channel, _ts, _text, mid in rows])
        examples = {
            author: [f"[{_when(ts)} #{self.channel_label(channel)}] {_clip(text, s.text_max_chars)}"
                     for channel, ts, text, mid in rows if str(mid or "") not in deleted][: s.phrase_examples]
            for author, rows in candidates.items()
        }
        speakers = []
        for author in listed:
            channels = sorted(per_channel[author].items(), key=lambda kv: -kv[1])[: s.phrase_channels]
            speakers.append({
                "name": self.label(author), "count": counts[author],
                "channels": [f"{self.channel_label(cid)} {n}" for cid, n in channels],
                "latest": _when(latest[author])[:10], "examples": examples.get(author, []),
            })
        payload: dict[str, Any] = {"mode": "phrase", "query": query, "total": sum(counts.values()), "speakers": speakers}
        if contains:
            payload["contains"] = contains
        if len(counts) > len(speakers):
            payload["note"] = f"還有 {len(counts) - len(speakers)} 個人說過，只列說最多次的 {len(speakers)} 個"
        return payload

    def _deleted_ids(self, message_ids: list[Any]) -> set[str]:
        """這幾則裡群友已經刪掉的：原始訊息表的軟刪記號，加上還沒寫進資料庫的刪除。"""
        ids = [str(mid) for mid in message_ids if mid]
        if not ids:
            return set()
        pending = {str(mid) for mid in self._pending_deleted()} if self._pending_deleted is not None else set()
        with _connect() as conn:
            with conn.cursor() as cur:
                # 主鍵查詢平常幾毫秒；磁碟忙的時候幾十到上百個隨機頁面也會拖，一樣給上限
                cur.execute("SET LOCAL statement_timeout = %s", (int(self.settings.statement_timeout_seconds * 1000),))
                cur.execute(f"SELECT message_id FROM {_RAW_TABLE} WHERE message_id = ANY(%s) AND is_deleted", (ids,))
                return {str(row[0]) for row in cur.fetchall()} | (pending & set(ids))

    def topic_search(self, query: str, *, author_id: Optional[str] = None, channel_id: Optional[str] = None,
                     contains: Optional[str] = None, since_timestamp: Optional[str] = None) -> dict[str, Any]:
        """照意思找：全庫語意搜尋。回最像的幾則例句，加上「最像的 N 句裡誰說了幾句」的統計——距離在上限內才算像，
        同一人同一句重複講的算進次數。這樣「誰最常欺負某人」答的是「像欺負的句子裡誰最多」，不是誰最常提到名字。"""
        s = self.settings
        # 有白名單、又沒指定頻道時多撈一倍：撈回來的會有一些落在發問者看不到的頻道、要濾掉
        filtering = self.allowed_channel_ids is not None and channel_id is None
        rows = context_retriever.search_chat(
            question=query, limit=s.topic_tally_limit * (2 if filtering else 1), logger=logger, candidate_ids=None,
            channel_id=channel_id, author_id=author_id, text_contains=contains, since_timestamp=since_timestamp,
            return_meta=True, min_chars=s.topic_min_chars, collapse=True,
            timeout_seconds=s.statement_timeout_seconds, raise_errors=True,
        )
        rows = [row for row in rows if self.allowed(row.get("channel_id"))][: s.topic_tally_limit]
        deleted = self._deleted_ids([row.get("message_id") for row in rows])
        kept: list[tuple[dict[str, Any], str]] = []
        for row in rows:
            if str(row.get("message_id") or "") in deleted:
                continue
            text = (row.get("text") or "").strip()
            distance = row.get("distance")
            if str(row.get("author_id") or "") == self.self_id or is_emoji_or_symbol_only(text) or is_link_only(text):
                continue
            if distance is None or distance > s.topic_max_distance:
                continue
            kept.append((row, text))
        results = []
        for row, text in kept[: s.topic_limit]:
            item = {"when": _when(row.get("timestamp")), "channel": self.channel_label(row.get("channel_id")),
                    "name": self.label(row.get("author_id")), "text": _clip(text, s.text_max_chars)}
            if (row.get("repeat_count") or 1) > 1:
                item["repeats"] = row["repeat_count"]
            results.append(item)
        counts: dict[str, int] = defaultdict(int)
        examples: dict[str, list[str]] = defaultdict(list)
        for row, text in kept:
            author = str(row.get("author_id") or "")
            counts[author] += int(row.get("repeat_count") or 1)
            if len(examples[author]) < s.phrase_examples:
                examples[author].append(
                    f"[{_when(row.get('timestamp'))} #{self.channel_label(row.get('channel_id'))}] {_clip(text, s.text_max_chars)}")
        speakers = [{"name": self.label(author), "count": counts[author], "examples": examples[author]}
                    for author in sorted(counts, key=lambda a: (-counts[a], a))[: s.phrase_speakers]]
        payload: dict[str, Any] = {
            "mode": "topic", "query": query, "counted": sum(counts.values()), "speakers": speakers, "results": results,
            "note": f"統計只數最像的 {len(kept)} 句（同一句重複講的算次數），不是全庫；這些句子是意思相近、不是一字不差",
        }
        if contains:
            payload["contains"] = contains
        return payload


def earliest_mention(term: str, *, timeout_seconds: float) -> dict[str, str]:
    """含這個詞（不分大小寫的子字串，跟字面模式同一種比對）的訊息，每個頻道最早那則的時間：頻道 id → 向量庫存的
    timestamp 字串（isoformat，帶時區，同一種格式所以字串比大小就是比先後）。頻道在 Python 端濾、不放進 SQL，理由同
    白名單；只回每個頻道一列，掃描量跟字面模式一樣、回傳很小。"""
    term = (term or "").strip()
    if not term:
        return {}
    table = HYBRID_RETRIEVAL_SETTINGS.physical_table(HYBRID_RETRIEVAL_SETTINGS.get_chat_table_name())
    sql = (f"SELECT metadata_->>'channel_id', min(metadata_->>'timestamp') FROM {table}"
           " WHERE text ILIKE %s ESCAPE '\\' GROUP BY 1")
    with _connect() as conn:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = %s", (int(timeout_seconds * 1000),))
            cur.execute(sql, (context_retriever.ilike_pattern(term),))
            rows = cur.fetchall()
    return {str(channel): str(first) for channel, first in rows if channel and first}
