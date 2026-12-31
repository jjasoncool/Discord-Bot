"""網路搜尋（SearXNG）做成給模型用的工具：模型自己決定要不要查、查什麼；另放付費網搜備援的請求與結果格式。

架構定位：LLM 技術層（`llm/retrievers/web`），不 import discord。上層：/askai 與乾爹串的工具輪（`commands.llm_commands`，
/askai 的開關 `askai_web_search_mode=tool`）、插話（`llm.ambient.ambient_search`）、夜間資料庫（`llm.ambient.ambient_knowledge`，
認網搜的呼叫紀錄）、search-mcp 的 `internet_search`（`llm.mcp_server`）、bot 的情報客戶端（`llm.retrievers.intel.client`，
把 search-mcp 回的結果換回來）、bot 的網搜轉送端點（`services.llm_proxy.WebSearchRelay`）、送出回答時附來源的地方、
網路搜尋的評估。下層：`search.search_web`、`intent.clean_query`、`searxng`（結果格式、`service_broken`、`url_key`）；
瀏覽器備援（`browser_search.search`）由 search-mcp 交進來，這裡不 import 它。

介面：
- `WebSearchTools(settings=, instructions=, screen=, fallback=, browser=, search=)`：`tools`／`execute(name, arguments)`／
  `instructions`／`calls`（`llm.client.tool_calls.ToolRunner`）；宣告是 `WEB_SEARCH_TOOL`，查答案（天氣、匯率）的題目
  類型是 `ANSWER_KINDS`。`search`（型別 `WebSearch`）是「去查」那一步，沒給就在這個行程查 SearXNG。
- `await WebSearchTools.execute_payload(name, arguments)`：同一工具流程，直接回字典供 MCP 使用。
- `await WebSearchTools.search_images(query)`：只給 bot 搜圖，需通過名字檢查且只走 search-mcp。查不到回空清單。
- `web_call(query, kind, route, key=, at=, ticket=, fallback=, reset_blocked=, browser=)`／`read_web_call(value)`／
  `call_proof(key, query, kind, call)`、`search_reply(outcome, record=, blocked=, cleared=, browser=)`：bot 請 search-mcp
  查時放在 MCP `_meta` 的標記內容（含送出的時刻、查不到時要不要走瀏覽器備援）、標記上的憑證怎麼算，與 search-mcp
  回給 bot 的樣子（兩邊照同一份）。
- `await screen_query(query, screen, settings)` →（原因或 None, 要不要擋）：查詢字送出前的檢查；`screen` 的型別 `QueryScreen`。
- `await search_with_fallback(query, kind, route, settings=, fallback=, browser=, record=)`：在這個行程查一次，查不到或
  壞了先試瀏覽器備援（`browser`，型別 `WebBrowser`），它沒有結果、SearXNG 又是壞了才接 `fallback`（search-mcp 用）；
  `await with_fallback(outcome, query, kind, fallback, record=)`：SearXNG 這次壞了就改用備援，備援的型別 `WebFallback`。
- `fallback_sources(records, also=)`／`source_note(urls)`：用到付費網搜的回答最後附的來源。
- `CLAUDE_WEB_*`、`claude_web_query(query, kind)`、`claude_web_outcome(blocks, text, source=)`、`outcome_payload(outcome)`／
  `outcome_from_payload(payload)`：付費網搜備援在 search-mcp 與 bot 之間沿用 Messages 格式。
- `openai_web_blocks(message)` 將 OpenAI 搜尋結果與引註轉成同一份內容區塊，沒有完成搜尋或找不到合法來源時回空清單。
- `WEB_FALLBACK_EXHAUSTED`：備援今天的次數用完時，轉送端點回給模型轉告的那句。

規則：
- 任何失敗（參數錯、SearXNG 掛了、逾時）都轉成 `{"error": ...}` 回給模型，不讓整個回答中斷
- 給了 `screen`（查詢字送出前的檢查，/askai 給：查詢字裡有群友名字或識別碼就回原因）就先檢查要送出去的查詢字
  （`screen_query`，/askai 關鍵字模式也用它）：有原因就記進這次的呼叫紀錄與 log，設定 `name_check` 是 block 才不查。
  名字怎麼比對由上層決定（這一層不認得群友名單）。插話自己在外層檢查，不給 `screen`
- 查 SearXNG 的只有 search-mcp 那個行程：bot 的呼叫端（/askai、插話）給 `search`（`services.llm_proxy.remote_web_search`：
  請 search-mcp 查，備援與記帳的號碼牌也在那一趟），參數解析、整理查詢字、名字檢查、結果格式、呼叫紀錄照舊在這裡做；
  沒給 `search` 才在這個行程查、壞了接 `fallback`（search-mcp 的 `internet_search`、網搜評估）。守衛擋 bot 端直接查
- log 的 INFO、WARNING 不記查詢字，查詢字另記一行 DEBUG；工具出了意外的錯只記例外的種類，例外本身只進 DEBUG
  （字串可能帶查詢字或網址）。怎麼臨時開 DEBUG 見 `llm.mcp_server` 的模組說明
- 給了 `fallback`（`WebFallback`：付費網搜備援，上層交進來）：SearXNG 這次壞了（`searxng.service_broken`，查不到不算）
  就改用它查同一個查詢字（已經過名字檢查）；它回 None 照原本的錯誤處理，回了錯誤（例：今天的次數用完）就把那句交給模型。
  備援真的查了（`source` 是 claude 或 openai）就把它給的網址記進這次的呼叫紀錄（`fallback_urls`）：用到付費網搜的回答要附來源
  （官方的使用條件），由送出回答的地方用 `fallback_sources`、`source_note` 加在最後
- 給了 `browser`（瀏覽器備援，search-mcp 交進來）：SearXNG 這次查不到（0 筆、沒有直接答案）或壞了就先問它，它自己
  決定這個路由走不走、現在能不能用（開關、停用、每天上限、間隔都在 `browser_search`）。它有結果就用它的、不再叫
  付費網搜。呼叫紀錄的 `fallback_reason` 是 SearXNG 壞掉的原因或 `NO_RESULTS`、`fallback_source` 是它結果上的
  `meta["source"]`（瀏覽器的結果不記 `fallback_urls`）。它沒有結果就照沒有這一層的時候處理：
  付費網搜備援的條件不變（只在 SearXNG 壞了時用）。這次算不算查過（`intel.client.search_failure`）因此是三種：
  瀏覽器有結果＝查過了；SearXNG 正常回 0 筆、瀏覽器也沒有＝查過了、沒有；SearXNG 壞了、瀏覽器也沒有＝沒查成。
- 付費網搜備援的內部請求長什麼樣（`CLAUDE_WEB_*`：模型、工具、system、輸出上限；`claude_web_query` 照題目
  類型補上要查什麼）、回應怎麼換成搜尋結果（`claude_web_outcome`）、結果怎麼在 search-mcp 與 bot 之間傳
  （`outcome_payload`／`outcome_from_payload`）也在這裡：search-mcp 發請求、bot 的轉送端點檢查與記帳，兩邊照同一份

例外與決策：
- 為什麼改成工具：關鍵字模式會先把網路結果塞進 prompt，模型自己查的遊戲情報又是另一份，
  兩邊說法不同時模型不知道該信誰。改成工具後，遊戲情報與網路搜尋在同一個工具輪裡（`combine_runners`）由模型挑，
  先後與出處的規則寫在 `settings/prompts/askai_web_rules.txt`，只在有這個工具時才給模型。
- 題目類型由模型選（`kind`：一般／新聞／天氣／匯率），不用關鍵字分類（關鍵字分不準：
  「台北今天幾度」被「今天」帶去新聞、「明天台北會下雨嗎」什麼都沒命中）。每種類型用哪些引擎、要不要限時間
  寫在 `_KINDS`：那是實測出來的引擎特性（例：新聞不限時間、照日期排，限一週會把最準的新聞引擎擋掉），不交給模型
- 天氣、匯率走 SearXNG 內建的專用引擎，答案在 `answers`。查詢字先整理成引擎認得的樣子（天氣只留英文地名、
  匯率整理成「1 USD to TWD」）；引擎有跑卻沒答案才回寫法提示，引擎這次沒回應就照實說，不叫模型改寫
- 查詢字只去掉「幫我查」這類贅字：模型寫的已經是關鍵字，不套用關鍵字模式給使用者原句用的新聞剝字（會切壞專有名詞）
- 查詢與「窄路由結果太少換通用引擎補查」走 `search_web`，和關鍵字模式同一份
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import time
from dataclasses import asdict
from typing import Any, Awaitable, Callable, Mapping, Optional

from llm.client.tool_calls import ToolArgumentError, parse_arguments
from utils import hot_files
from utils.safe_fetch import public_url

from .intent import clean_query
from .search import DAILY_TEMPERATURE, daily_period, search_daily_temperature, search_web
from .searxng import (
    IMAGE_SEARCH, MAX_IMAGE_RESULTS, WebResult, WebRetrievalOutcome, image_link, merge_results, service_broken, url_key,
)

logger = logging.getLogger(__name__)

#: 查詢字送出前的檢查：有不該出網的東西（群友名字、識別碼）回原因，沒有回 None
QueryScreen = Callable[[str], Awaitable[Optional[str]]]
#: SearXNG 壞掉時的備援：（查詢字, 題目類型）→ 和 SearXNG 同樣形狀的結果；不用或做不成回 None
WebFallback = Callable[[str, str], Awaitable[Optional[WebRetrievalOutcome]]]
#: SearXNG 查不到或壞掉時的瀏覽器備援：（查詢字, 路由）→ 和 SearXNG 同樣形狀的結果；這層沒有結果回 None
WebBrowser = Callable[[str, dict[str, Optional[str]]], Awaitable[Optional[WebRetrievalOutcome]]]
#: 呼叫紀錄 `fallback_reason` 的值：SearXNG 沒壞、只是查不到（0 筆），所以去問了瀏覽器備援
NO_RESULTS = "no_results"
#: 路由的四個參數（`search_web` 的 categories、time_range、language、engines）
ROUTE_KEYS = ("categories", "time_range", "language", "engines")
#: 「去查」那一步：（整理過的查詢字, 題目類型, 路由, 這次的呼叫紀錄）→ 結果；備援的經過由它記進呼叫紀錄
WebSearch = Callable[[str, str, dict[str, Optional[str]], dict[str, Any]], Awaitable[WebRetrievalOutcome]]

#: 模型選的題目類型 → 怎麼查。新聞不限時間、結果照日期新到舊排（怎麼查、怎麼排在 `search._search_news`）；
#: 一般搜尋不限時間；天氣、匯率指定 SearXNG 的專用引擎（引擎名稱在 AskAIWebSettings）
_KINDS: dict[str, dict[str, Any]] = {
    "general": {},
    "news": {"categories": "news"},
    DAILY_TEMPERATURE: {},
    "weather": {"engines": "weather_engines", "language": "en", "label": "天氣",
                "hint": "天氣引擎沒找到這個地點：query 只寫英文地名（例：Taipei、Kaohsiung），不要加其他字"},
    "currency": {"engines": "currency_engines", "label": "匯率",
                 "hint": "匯率引擎沒看懂：query 寫成「1 USD to TWD」這種格式（金額不加逗號＋國際幣別代碼）"},
}
#: 查的是答案（天氣、匯率：專用引擎回一個數字）、不是在查一個詞的題目類型
ANSWER_KINDS = frozenset(kind for kind, route in _KINDS.items() if "engines" in route)
_CJK = re.compile(r"[\u3400-\u9fff]")
#: 天氣查詢裡不是地名的英文字（模型常順手寫 Taipei tomorrow weather）；地名查座標只認純地名
_NOT_PLACE = {"today", "tomorrow", "tonight", "now", "weather", "forecast", "this", "next", "week", "weekend",
              "rain", "temperature", "in", "the"}
_CURRENCY = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([A-Za-z]{3})\s*(?:to|in|=|->)\s*([A-Za-z]{3})", re.IGNORECASE)


def _engine_query(kind: str, query: str) -> str:
    """把模型寫的查詢整理成專用引擎認得的樣子；其他類型原樣。整理不出來就原樣，讓引擎回沒答案、模型照提示改寫。"""
    if kind == "weather":
        words = [w for w in re.findall(r"[A-Za-z][A-Za-z.'-]*", query) if w.lower() not in _NOT_PLACE]
        return " ".join(words) or query
    if kind == "currency":
        match = _CURRENCY.search(query)
        if match:
            amount, source, target = match.groups()
            return f"{amount.replace(',', '')} {source.upper()} to {target.upper()}"
    return query

#: 宣告給模型的工具（名稱與說明是模型決定要不要查的依據）
WEB_SEARCH_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "web_search",
        # 不寫死「《鳴潮》以外」：情報工具不在時（開關關著、search-mcp 連不上）只剩這個工具，遊戲問題也要能查
        "description": (
            "一般網路搜尋。查需要即時或外部資訊的事：新聞時事、天氣、股價匯率、體育賽程比分、其他遊戲或軟體的消息、"
            "網路流行語或梗的意思。《鳴潮》的問題有 search（遊戲情報）時先用 search，沒有時也用這個查。"
            "回傳 answers（直接答案：天氣預報、匯率，有的話）與 results（標題、網址、摘要、日期）。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "空白分隔的主題關鍵字。weather 只寫英文地名（例：Taipei），不寫時間；"
                                   "daily_temperature 查臺灣測站的逐日實測均溫，填地名、起日、迄日，"
                                   "例如「臺北市 2026-01-01 2026-01-07」，含首尾最多 31 天。"
                                   "currency 寫成「1 USD to TWD」；news 不用寫時間詞（結果照日期新到舊排）",
                },
                "kind": {
                    "type": "string",
                    "enum": list(_KINDS),
                    "description": "題目類型：news＝新聞時事；weather＝天氣預報；daily_temperature＝臺灣日均溫；currency＝匯率換算；"
                                   "其他（股價、比分、其他遊戲或軟體、一般資訊）用 general。沒給就是 general",
                },
            },
            "required": ["query"],
        },
    },
}


class WebSearchTools:
    """一次 /askai 請求的網路搜尋工具（`llm.client.tool_calls.ToolRunner`）。"""

    def __init__(self, *, settings: Any, instructions: Optional[str] = None,
                 screen: Optional[QueryScreen] = None, fallback: Optional[WebFallback] = None,
                 browser: Optional[WebBrowser] = None, search: Optional[WebSearch] = None):
        # settings 是 AskAIWebSettings（以 Any 標記，和 searxng.py 一樣避免 circular import）
        self.settings = settings
        self._screen = screen
        self._fallback = fallback
        self._browser = browser
        #: 沒給＝在這個行程查 SearXNG、壞了接 `fallback`；bot 給的是請 search-mcp 查的那個（備援也在那一趟）
        self._search = search
        #: 怎麼用這個工具（接在系統提示詞後面，見 `LLMService.generate_reply`）
        self.instructions = (
            instructions if instructions is not None
            else hot_files.read_text(settings.rules_path, label="網路搜尋規則")
        )
        #: 這次請求呼叫過的工具與結果摘要（寫進 /askai 的回應紀錄）
        self.calls: list[dict[str, Any]] = []

    @property
    def tools(self) -> list[dict[str, Any]]:
        return [WEB_SEARCH_TOOL]

    async def search_images(self, query: str) -> list[dict[str, str]]:
        """只有 bot 的選圖流程能要求搜圖，對話與製檔的工具參數不開放這個種類。"""
        if self._search is None or self._screen is None or not isinstance(query, str) or not query.strip():
            return []
        query = clean_query(query)
        # 搜尋詞不能自己指定引擎，否則可能跳出圖片類別。
        if any(word.startswith(("!", "?")) for word in query.split()):
            return []
        try:
            outcome = await self._lookup(query, IMAGE_SEARCH, {"categories": IMAGE_SEARCH}, {})
            if outcome is None or outcome.meta.get("error"):
                return []
            return [{"title": hit.title, "url": hit.url, "image_url": hit.image_url,
                     "thumbnail_url": image_link(hit.thumbnail_url)}
                    for hit in outcome.results[:MAX_IMAGE_RESULTS]
                    if isinstance(hit.title, str) and hit.title.strip() and image_link(hit.url) and image_link(hit.image_url)]
        except Exception as exc:  # 邊界：查不到候選可改由本人上傳，例外可能帶查詢字。
            logger.warning("圖片搜尋失敗：%s", type(exc).__name__)
            return []

    async def _lookup(self, query: str, kind: str, route: dict[str, Optional[str]],
                      record: dict[str, Any]) -> WebRetrievalOutcome | None:
        record.update(query=query, kind=kind, route=route)
        reason, block = await screen_query(query, self._screen, self.settings)
        if reason:
            record["name_check"] = reason
        # 選圖可能自動補查，遇到名字時即使聊天只記錄也不往外送。
        if block or (kind == IMAGE_SEARCH and reason):
            return None
        if self._search is not None:
            return await self._search(query, kind, route, record)
        return await search_with_fallback(query, kind, route, settings=self.settings,
                                          fallback=self._fallback, browser=self._browser, record=record)

    async def execute(self, name: str, arguments: Any) -> str:
        """執行一個工具呼叫，回傳給模型的 JSON 字串；失敗也回 `{"error": ...}`，不往外丟。"""
        return json.dumps(await self.execute_payload(name, arguments), ensure_ascii=False)

    async def execute_payload(self, name: str, arguments: Any) -> dict[str, Any]:
        """共用工具執行與紀錄；序列化由需要字串的呼叫端處理。"""
        started = time.perf_counter()
        record: dict[str, Any] = {"tool": name, "arguments": str(arguments)[:300]}
        try:
            payload = await self._execute(name, arguments, record)
        except Exception as exc:  # 邊界：單次網搜工具呼叫失敗不應中斷回答
            logger.warning("網路搜尋工具失敗 tool=%s：%s", name, type(exc).__name__)
            logger.debug("網路搜尋工具失敗 tool=%s arguments=%s：%s", name, str(arguments)[:300], exc)
            payload = {"error": f"這次查不到（{type(exc).__name__}），請就手上的資料回答"}
        record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        if "error" in payload:
            record["error"] = str(payload["error"])[:200]
        self.calls.append(record)
        return payload

    async def _execute(self, name: str, arguments: Any, record: dict[str, Any]) -> dict[str, Any]:
        if name != WEB_SEARCH_TOOL["function"]["name"]:
            return {"error": f"沒有名為 {name} 的工具；可用的是：web_search"}
        try:
            args = parse_arguments(arguments)
        except ToolArgumentError as exc:
            return {"error": str(exc)}
        raw_query = str(args.get("query") or "").strip()
        if not raw_query:
            return {"error": "query 不能是空的：請給要查的關鍵字"}
        kind = str(args.get("kind") or "general").strip().lower()
        if kind not in _KINDS:
            return {"error": f"kind 只能是 {'／'.join(_KINDS)}"}
        route = _KINDS[kind]
        categories, time_range = route.get("categories"), route.get("time_range")
        engines = getattr(self.settings, route["engines"]) if "engines" in route else None
        if kind == DAILY_TEMPERATURE:
            if daily_period(raw_query) is None:
                return {"error": "請提供臺灣地名、起日和迄日（YYYY-MM-DD），含首尾最多 31 天，不含未來。"}
            query = raw_query
        else:
            query = _engine_query(kind, clean_query(raw_query))
        # 語系：天氣引擎只認英文地名；其他類型看查詢字有沒有中文——模型寫英文多半是國際題材，英文來源比較快、比較全
        language = route.get("language") or (None if _CJK.search(query) else "en")
        route_args = {"categories": categories, "time_range": time_range, "language": language, "engines": engines}
        outcome = await self._lookup(query, kind, route_args, record)
        if outcome is None:
            return {"error": f"查詢字裡有群友的名字或帳號（{record['name_check']}），這類不上網查；請就手上的資料回答"}
        results = [
            {key: value for key, value in (
                ("title", hit.title), ("url", hit.url), ("snippet", hit.snippet),
                ("published_date", (hit.published_date or "")[:10]),
            ) if value}
            for hit in outcome.results
        ]
        record["result_count"] = len(results)
        record["result_urls"] = [hit.url for hit in outcome.results[:3]]
        record["answer_count"] = len(outcome.answers)
        if kind == DAILY_TEMPERATURE:
            daily = outcome.meta.get(DAILY_TEMPERATURE)
            record["codis_status"] = outcome.meta.get("codis_status", "unknown")
            if not isinstance(daily, dict):
                return {"error": "未取得符合測站與日期的逐日觀測，不能改用預報。"}
            return {"answers": list(outcome.answers), DAILY_TEMPERATURE: daily, "results": []}
        if outcome.meta.get("fallback"):
            record["fallback"] = outcome.meta["fallback"]
        error = outcome.meta.get("error")
        if error and not results and not outcome.answers:
            return {"error": f"網路搜尋這次失敗（{error}），請就手上的資料回答"}
        if "hint" in route and not outcome.answers:
            # 引擎這次沒回應（逾時、被暫停）時寫法可能是對的，照實講，別叫模型改寫浪費一輪
            silent = [reason for name, reason in outcome.meta.get("unresponsive_engines") or []
                      if name in (engines or "").split(",")]
            if silent:
                return {"error": f"{route['label']}服務這次沒回應（{silent[0]}），請就手上的資料回答"}
            return {"answers": [], "results": results, "note": route["hint"]}
        # 直接答案（匯率、天氣）排在前面：數字型問題先看它，比網頁摘要準（維基摘要是 results 的第一筆，不在這裡）
        return {"answers": list(outcome.answers), "results": results} if outcome.answers else {"results": results}



async def search_with_fallback(query: str, kind: str, route: dict[str, Optional[str]], *, settings: Any,
                               fallback: Optional[WebFallback] = None, browser: Optional[WebBrowser] = None,
                               record: Optional[dict[str, Any]] = None) -> WebRetrievalOutcome:
    """在這個行程查一次：`search_web` 照路由查；查不到（0 筆、沒有直接答案）或壞了、又給了 `browser` 就先問瀏覽器備援，
    它有結果就用它的（經過記進 `record`）。它沒有結果時照舊：SearXNG 壞了又有 `fallback` 才改用備援（`with_fallback`）。"""
    if kind == DAILY_TEMPERATURE:
        # 指定測站的歷史觀測只能由原始日報提供，搜尋摘要、預報和付費備援均不能填補缺測。
        return await search_daily_temperature(query)
    if kind == IMAGE_SEARCH:
        # 圖片沒有一般網頁、瀏覽器或付費備援，路由不能覆蓋圖片類別。
        return await search_web(query, settings=settings, logger_override=logger, categories=IMAGE_SEARCH)
    outcome = await search_web(query, settings=settings, logger_override=logger, **route)
    if browser is not None:
        reason = service_broken(outcome) or (None if outcome.results or outcome.answers else NO_RESULTS)
        found = await browser(query, route) if reason is not None else None
        if found is not None:
            if record is not None:
                record.update(fallback_reason=reason, fallback_used=True, fallback_source=found.meta.get("source"))
            return found
    return await with_fallback(outcome, query, kind, fallback, record)


async def with_fallback(outcome: WebRetrievalOutcome, query: str, kind: str, fallback: Optional[WebFallback],
                        record: Optional[dict[str, Any]] = None) -> WebRetrievalOutcome:
    """SearXNG 這次壞了、又有備援就改用備援；備援回 None 照原本的結果。經過記在 `record["fallback_reason"]`。"""
    reason = service_broken(outcome)
    if reason is None or fallback is None:
        return outcome
    logger.warning("SearXNG 壞了（%s），改用備援 kind=%s", reason, kind)
    replaced = await fallback(query, kind)
    if record is not None:
        record["fallback_reason"] = reason
        record["fallback_used"] = replaced is not None
        if replaced is not None:
            record["fallback_source"] = replaced.meta.get("source")
            record["fallback_urls"] = [hit.url for hit in replaced.results if hit.url]
    return replaced if replaced is not None else outcome


#: 回答最後附幾個付費網搜的來源
SOURCE_LIMIT = 5


def fallback_sources(records: Any, also: Any = ()) -> list[str]:
    """這次回答用到的付費網搜來源：呼叫紀錄（網搜工具的 `calls`、關鍵字模式的 meta）裡備援真的查了的網址，
    加上 `also`（別處記下的來源網址：交給 Hermes 的對話由轉送端點記），照出現順序去重（同一頁換個寫法也算重複）、
    最多 `SOURCE_LIMIT` 個。沒用到回空清單。"""
    urls: dict[str, str] = {}           # 同一頁（`url_key`）→ 第一次出現的寫法
    for record in records or []:
        if not isinstance(record, dict) or record.get("fallback_source") not in ("claude", "openai"):
            continue
        for url in record.get("fallback_urls") or []:
            urls.setdefault(url_key(url), url)
    for url in also or ():
        if url:
            urls.setdefault(url_key(url), url)
    return list(urls.values())[:SOURCE_LIMIT]


def source_note(urls: list[str]) -> str:
    """附在回答最後的來源一行；網址用角括號包住，Discord 才不會每個都展開成預覽。"""
    return "來源：" + " ".join(f"<{url}>" for url in urls)


# ── 付費網搜備援 ──
# search-mcp 發請求（`llm.mcp_server.relay_web_fallback`），bot 的轉送端點（`services.llm_proxy.WebSearchRelay`）
# 補金鑰、記帳、數每天的次數；兩邊都照這一份。請求內容以轉送端點組的為準：模型、工具、system、輸出上限都由它重新填。
# 每天幾次照用量帳的今天額度（`services.claude_usage.BudgetToday` 的 `web_day_limit`、`web_night_limit`），不在這裡。

#: 用哪顆模型（只要它搜一次、整理結果與來源）
CLAUDE_WEB_MODEL = "claude-sonnet-5-5"
#: 網搜工具：一次最多搜 1 次、照台灣的位置排結果。這一版會讓模型先寫程式篩過搜尋結果再讀（不另外收程式執行的錢），
#: 搜到的網頁照樣以搜尋結果區塊回來
CLAUDE_WEB_TOOL: dict[str, Any] = {
    "type": "web_search_20260209", "name": "web_search", "max_uses": 1,
    "user_location": {"type": "approximate", "country": "TW", "timezone": "Asia/Taipei"},
}
CLAUDE_WEB_SYSTEM = ("你是搜尋助手：用 web_search 搜一次使用者給的查詢字，再用繁體中文條列重點（每點一兩句），"
                     "只寫搜尋結果裡有的事，不要補充自己的知識。")
#: 一次的輸出上限（token）
CLAUDE_WEB_MAX_TOKENS = 2000
#: 每天的次數用完時（第 N 次之後）給模型轉告的話
WEB_FALLBACK_EXHAUSTED = "今天的付費網搜備援次數用完了，已通知管理員。請就手上的資料回答。"


#: 為專用引擎整理過的查詢字（只剩地名、幣別等）要補回搜尋目的。
_FALLBACK_QUERY = {"weather": "{query} 天氣預報", "currency": "{query} 匯率", "news": "{query} 最新新聞"}


def claude_web_query(query: str, kind: str) -> str:
    """付費網搜共用的查詢句。"""
    return _FALLBACK_QUERY.get(kind, "{query}").format(query=query)


def openai_web_blocks(message: Mapping[str, Any]) -> list[dict[str, Any]]:
    """只取完成搜尋的回應。內文引註排在搜尋工具參考過的其他網頁之前，避免來源數量上限擠掉引註。"""
    def objects(value: Any) -> list[Mapping[str, Any]]:
        return [item for item in value if isinstance(item, Mapping)] if isinstance(value, list) else []

    def result(item: Mapping[str, Any]) -> Optional[WebResult]:
        url = item.get("url")
        if not isinstance(url, str) or re.search(r"[\s<>\x00-\x1f\x7f]", url) or not public_url(url):
            return None
        title = item.get("title")
        return WebResult(title=title if isinstance(title, str) else "", url=url, snippet="", engine="openai")

    output = objects(message.get("output")) if isinstance(message, Mapping) else []
    calls = [item for item in output if item.get("type") == "web_search_call" and item.get("status") == "completed"]
    if not calls:
        return []
    texts: list[str] = []
    found: list[WebResult] = []
    for item in output:
        if item.get("type") != "message":
            continue
        for part in objects(item.get("content")):
            if part.get("type") != "output_text":
                continue
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                texts.append(text)
            for citation in objects(part.get("annotations")):
                if citation.get("type") == "url_citation" and (hit := result(citation)):
                    found.append(hit)
    for call in calls:
        action = call.get("action")
        if isinstance(action, Mapping):
            for source in objects(action.get("sources")):
                if source.get("type") in (None, "url") and (hit := result(source)):
                    found.append(hit)
    if not found:
        return []
    content = [{"type": "web_search_result", "title": hit.title, "url": hit.url, "encrypted_content": ""}
               for hit in merge_results(found)]
    call_id = calls[0].get("id")
    return [{"type": "web_search_tool_result", "tool_use_id": call_id if isinstance(call_id, str) else "web_search",
             "content": content}, {"type": "text", "text": "\n".join(texts)}]


def claude_web_outcome(blocks: Any, text: str, *, source: str = "claude") -> WebRetrievalOutcome:
    """把轉送端點回的 Messages 區塊換成搜尋結果。兩家共用同一種格式，來源由呼叫端照回應的模型名稱判斷。"""
    found: list[WebResult] = []
    for block in blocks if isinstance(blocks, list) else []:
        content = block.get("content") if isinstance(block, dict) and block.get("type") == "web_search_tool_result" else None
        for item in content if isinstance(content, list) else []:   # 搜尋失敗時 content 是一個錯誤物件，不是清單
            url = str(item.get("url") or "") if isinstance(item, dict) and item.get("type") == "web_search_result" else ""
            if url:
                found.append(WebResult(title=str(item.get("title") or ""), url=url, snippet="", engine=source,
                                       published_date=item.get("page_age")))
    results = merge_results(found)      # 同一頁換個寫法（www.、結尾斜線、追蹤參數）只留一筆，和 SearXNG 那路一樣
    return WebRetrievalOutcome(results=results, answers=[text.strip()] if text.strip() else [],
                               meta={"error": None, "source": source, "result_count": len(results)})


def outcome_payload(outcome: Optional[WebRetrievalOutcome]) -> dict[str, Any]:
    """搜尋結果 → 能放進 JSON 的樣子（search-mcp 回給 bot 用）；沒有結果（不用或沒查成）是 `{"outcome": None}`。"""
    if outcome is None:
        return {"outcome": None}
    return {"results": [asdict(hit) for hit in outcome.results], "answers": list(outcome.answers),
            "meta": dict(outcome.meta)}


def outcome_from_payload(payload: Any) -> Optional[WebRetrievalOutcome]:
    """`outcome_payload` 的反向；格式不對或沒有結果回 None。"""
    if not isinstance(payload, dict) or payload.get("outcome", "") is None or not isinstance(payload.get("meta"), dict):
        return None
    results = [WebResult(title=hit.get("title", ""), url=hit["url"], snippet=hit.get("snippet", ""),
                         engine=hit.get("engine", ""), published_date=hit.get("published_date"),
                         image_url=hit.get("image_url", ""), thumbnail_url=hit.get("thumbnail_url", ""))
               for hit in payload.get("results") or []
               if isinstance(hit, dict) and isinstance(hit.get("url"), str)]
    return WebRetrievalOutcome(results=results, answers=[str(a) for a in payload.get("answers") or []],
                               meta=dict(payload["meta"]))


def call_proof(key: str, query: str, kind: str, call: dict[str, Any]) -> str:
    """標記上的憑證：用 bot 與 search-mcp 共用的金鑰，對這次的查詢字、題目類型與標記內容（路由、號碼牌、要不要備援、
    要不要清暫避表、要不要走瀏覽器備援、送出的時刻）算的 HMAC。送出去的是它、不是金鑰：MCP 套件在 DEBUG 會把整個請求（含 `_meta`）
    寫進 log，金鑰本身不能出現在請求裡；憑證綁著內容與時刻，被看到也只對得上同一個請求，而且過了
    `search_settings.WEB_CALL_MAX_AGE_SECONDS` 就不收。"""
    body = json.dumps({"query": query, "kind": kind, "route": {name: call["route"].get(name) for name in ROUTE_KEYS},
                       "ticket": call["ticket"], "fallback": call["fallback"], "reset_blocked": call["reset_blocked"],
                       "browser": call["browser"], "at": call["at"]},
                      sort_keys=True, ensure_ascii=True, separators=(",", ":"))
    return hmac.new(key.encode("utf-8"), body.encode("utf-8"), hashlib.sha256).hexdigest()


def web_call(query: str, kind: str, route: dict[str, Optional[str]], *, key: str, at: int, ticket: str = "",
             fallback: Optional[bool] = None, reset_blocked: bool = False, browser: bool = True) -> dict[str, Any]:
    """bot 請 search-mcp 查時放在 MCP `_meta` 的標記內容（鍵是 `search_settings.WEB_CALL_META`）：路由、付費網搜備援
    記帳用的號碼牌（沒有就不備援）、要不要先清引擎的暫避表、SearXNG 查不到時要不要走瀏覽器備援（`browser`，不花錢，
    跟號碼牌無關）、送出的時刻 `at`（unix 秒），加上用 `key`（兩邊共用的金鑰）算的憑證 `proof`：search-mcp 算出
    同一個值、時刻又夠近才認這是 bot 的請求。`fallback` 沒給＝有號碼牌才備援。"""
    call = {"route": {name: route.get(name) for name in ROUTE_KEYS}, "ticket": ticket,
            "fallback": bool(ticket) if fallback is None else bool(fallback), "reset_blocked": bool(reset_blocked),
            "browser": bool(browser), "at": int(at)}
    return {**call, "proof": call_proof(key, query, kind, call)}


def read_web_call(value: Any) -> Optional[dict[str, Any]]:
    """`web_call` 的反向（search-mcp 讀；只拆內容，憑證對不對、時刻夠不夠近另外比）；格式不對回 None。路由只收那
    四個鍵、值是字串或沒給；送出的時刻要是整數。回的內容不含憑證。"""
    route = value.get("route") if isinstance(value, dict) else None
    if not isinstance(route, dict) or any(not isinstance(route.get(key), (str, type(None))) for key in ROUTE_KEYS):
        return None
    ticket = value.get("ticket") or ""
    at = value.get("at")
    if not isinstance(ticket, str) or not isinstance(at, int) or isinstance(at, bool):
        return None
    return {"route": {key: route.get(key) for key in ROUTE_KEYS}, "ticket": ticket,
            "fallback": value.get("fallback") is True, "reset_blocked": value.get("reset_blocked") is True,
            "browser": value.get("browser") is True, "at": at}


def search_reply(outcome: WebRetrievalOutcome, *, record: dict[str, Any], blocked: dict[str, float],
                 cleared: Optional[list[str]] = None, browser: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    """search-mcp 回給 bot 的一次查詢：結果（`outcome_payload`）、備援的經過（`with_fallback` 記的那幾欄）、那個行程裡
    還在暫避的引擎（→ 剩幾秒）；清過暫避表時另有清掉了哪些；`browser` 是瀏覽器備援那一層的現況
    （`browser_search.status()`：開關、今天用了幾次、哪個引擎停用到什麼時候），這次有沒有走它都帶。"""
    reply = {**outcome_payload(outcome), "record": dict(record), "blocked_engines": dict(blocked)}
    if cleared is not None:
        reply["cleared_engines"] = list(cleared)
    if browser is not None:
        reply["browser"] = dict(browser)
    return reply


async def screen_query(query: str, screen: Optional[QueryScreen], settings: Any) -> tuple[Optional[str], bool]:
    """查詢字送出前的檢查：回（原因或 None, 要不要擋）。`screen` 沒給就不檢查；有原因就記一行 log，
    設定 `name_check` 是 block 才擋，record 只記。"""
    reason = await screen(query) if screen is not None else None
    if not reason:
        return None, False
    logger.info("網路搜尋的查詢字有%s name_check=%s", reason, settings.name_check)
    logger.debug("網路搜尋名字檢查 query=%r", query[:80])
    return reason, settings.name_check == "block"
