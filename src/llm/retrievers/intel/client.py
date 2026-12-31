"""bot 端的 search-mcp 客戶端：透過 MCP 連常駐的 search-mcp，把它的 search／fetch 交給模型當工具用，bot 自己的網路搜尋
也請它查。

架構定位：LLM 技術層（`llm.retrievers.intel`），依賴 MCP 客戶端套件、`llm.client.tool_calls`（工具的訊息格式與合併）、
  `utils.hot_files`（規則檔熱讀）、`sys_settings.tool_access`（給哪幾個工具）；不 import discord。
  上層：/askai（`commands.llm_commands` 用 `run_with_intel` 把情報工具交給回答流程）、bot 行程裡每一處網路搜尋
  （`services.llm_proxy.remote_web_search` 包給 /askai 與插話的工具、夜間資料庫、狀態面板）。下層：search-mcp
  （`llm.mcp_server --http`）。

介面：
- `await run_with_intel(generate, question=, enabled=, meta=, settings=, also=, with_intel=, after_fetch=, after_fetch_rules=,
  allowed=)`：開關開著就準備情報工具、和其他工具合成一組交給 `generate`；關著或連不上時不給情報工具。經過寫進 `meta`。
- `await prepare_intel_session(question=, settings=, after_fetch=, after_fetch_rules=, allowed=)` → `IntelSearchSession` 或
  None（連不上）。`allowed` 是授權表給這個功能的工具名（`sys_settings.tool_access`）；沒給＝工具表上 bot 直接用的全部。
- `IntelSearchSession.tools`／`execute(name, arguments)`／`instructions`／`calls`：宣告、執行、使用規則、這次的呼叫紀錄。
  `execute` 回給模型的 JSON 字串；讀全文還有下一頁時帶翻頁提示 `page_note`。
- `FETCH_TOOL`：讀全文那個工具的名稱（呼叫端要對它另算輪數時用）。
- `intel_rules(settings, after_fetch_rules=)`：怎麼用情報工具的規則（交給 Hermes 的對話也用這一份）。
- `await remote_search_web(query, settings=, categories=, time_range=, language=, engines=, kind=, ticket=,
  reset_blocked=, browser=, record=)` → `WebRetrievalOutcome`：bot 的網路搜尋，請 search-mcp 查（參數與回傳照
  `search_web`，不丟例外）。`search_failure(outcome)`：這次沒查成的原因（查成了回 None）、`searched(outcome)`：有沒有查成；
  `NOT_SEARCHED` 是 search-mcp 那一趟沒走完時 meta 裡的記號。
- `last_blocked_engines()`：最近一次從 search-mcp 看到的引擎暫避（狀態面板讀現況用，不連線）。
- `last_browser_status()`：最近一次從 search-mcp 看到的瀏覽器備援現況（同上）；`WEB_ALERT_KIND` 是它發警報用的種類。

規則：
- **每次工具呼叫各開一條短連線**（列工具清單也是）：search-mcp 是 stateless HTTP，多一次握手只要幾毫秒。
  長連線的話，搜尋到一半服務重啟，MCP 套件背景 task 裡的連線錯誤會變成「取消」整個 /askai（接不到、
  排隊的工作者跟著結束，實測過）；短連線在關閉時會把它轉成一般的錯誤，回給模型就好。
  連線都在呼叫端的 task 裡開關，/askai 按取消時進行中的搜尋一起中斷
- 工具定義每次請求從伺服器讀（search-mcp 可以單獨重啟，改了工具說明下一次就生效），不在啟動時快取
- 只給 search-mcp 上 bot 自己的工具輪也叫同一個名字的工具（工具表的 `local`）：網路搜尋在 bot 這邊是自己的 web_search
  （同名會撞、也會繞過自己的輪數與額度），讀網頁本地模型沒有；其中再只留授權表給這個功能的
- 怎麼用這組工具的規則（`settings/prompts/askai_intel_rules.txt`）只在真的有工具時才給模型：開關關著或連不上時，
  提示詞跟原本完全一樣，模型不會被要求「先查」卻沒有工具。讀全文另外加工時（`after_fetch`，/askai 附上圖上的字），
  怎麼看加工的那部分由呼叫端一起交進來（`after_fetch_rules`），接在情報規則後面：不講的話模型不知道讀全文拿得到
  圖上的字，沒讀全文就說「看不到圖」
- 結果整理成精簡的 JSON 給模型：只留回答用得到的欄位；全文截斷（論壇留言很長，也是任何人都能寫的內容）。
  讀全文的翻頁提示（`page_note`：後面還沒讀的是內文還是推文、留言）照留，排在 `text` 前面，也在 `after_fetch`
  接上的欄位（讀圖附上的字）前面：模型照順序讀，排在長內文後面容易被略過
- search 的原句一律換成使用者真正問的那句：搜尋端的重新排序要讀自然語言的問句才準，模型自己填的會跟著它改寫的
  查詢字一起變（不認得的新角色名被換成別的角色），排序就照錯的名字排
- 任何失敗（參數錯、工具不存在、逾時、搜尋端錯誤）都轉成 `{"error": ...}` 回給模型，不讓整個回答中斷
- bot 的網路搜尋只經 `remote_search_web`（守衛擋 bot 端直接叫 `search_web`）：標記放在 MCP `_meta`（`WEB_CALL_META`），
  上面有送出的時刻，與用 bot 與 search-mcp 共用的金鑰（`NOTIFY_SEARCH_RELAY_KEY`）算的憑證（`web.tools.call_proof`），
  search-mcp 算得出同一個值、時刻又夠近才照路由查、回完整的結果。金鑰沒設就不送出、回沒查成並講明是金鑰；金鑰
  本身不放進請求（MCP 套件在 DEBUG 會記整個請求）、不記 log、不放進呼叫紀錄與回傳。沒有另一條直連 SearXNG 的路
- 沒查成有兩種，判定只有 `search_failure` 一份：search-mcp 那一趟沒走完（金鑰沒設、連不上、逾時、它回錯、回的格式
  不對：標 `NOT_SEARCHED`），或它回了但 SearXNG 這次壞了（`searxng.service_broken`：出錯，或要用的引擎全沒回應）。
  有結果或直接答案、或有引擎正常回 0 筆都算查過；主搜的引擎全沒回應、但補查（換通用引擎再查一次）正常做完的也算
  查過（`meta["fallback"]["broken"]` 是 None）。不經模型的呼叫端（夜間重搜、早上新聞、本地補寫、狀態面板重測）
  照它分，不能把沒查成當成查過了、沒有；/askai 與插話的工具把錯誤那句交給模型
- 等多久照呼叫端：帶號碼牌的可能接 Claude 網搜備援，等 `_WEB_FALLBACK_SECONDS`；不帶的照 SearXNG 的時限算（`search_seconds`）；
  這次會走瀏覽器備援的路由（`browser_search.kind_of`）、開關 `web_browser_fallback_mode` 又開著，再加它整層的時限
- 瀏覽器備援（SearXNG 查不到或壞了時 search-mcp 請無頭瀏覽器開搜尋引擎的結果頁，不花錢）預設要走，標記上的 `browser`
  簽進憑證；只想知道 SearXNG 本身好不好的呼叫端（狀態面板重測）給 `browser=False`。search-mcp 每次回的查詢都帶那一層
  的現況（`_note_browser` 記下來給狀態面板）：有引擎因為被要求驗證、或連續拆不出結果而停用，就用 `owner_alerts`
  通知群主，同一次停用只講一次（認停用的那一刻），恢復了把那一把解除。search-mcp 那個行程沒有接通知，Hermes 的
  請求觸發的停用也是等 bot 下一次查詢看到才講

例外與決策：
- 走 MCP、不直接 import `services.search`：搜尋索引只掛在 search-mcp 容器（discord-bot 沒掛 `/search_data`），
  索引也只該有一個行程在寫；search-mcp 停掉時連線立刻失敗，/askai 照原本的方式回答。
"""
from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Collection, Optional, Sequence, TypeVar

from mcp.client.client import Client

from llm.client.gpu_gate import Priority, current_priority
from llm.client.tool_calls import ToolArgumentError, ToolRunner, combine_runners, parse_arguments
from llm.retrievers.web.browser_search import REASON_BLOCKED, REASON_LAYOUT, kind_of
from llm.retrievers.web.search import DAILY_TEMPERATURE
from llm.retrievers.web.searxng import IMAGE_SEARCH, WebRetrievalOutcome, service_broken
from llm.retrievers.web.tools import outcome_from_payload, web_call
from utils import hot_files, owner_alerts
from sys_settings.llm_settings import AskAIIntelSettings, AskAIWebSettings
from sys_settings.notify_settings import NotifyServerSettings
from sys_settings import switches, tool_access
from sys_settings.search_settings import (
    INTERNET_SEARCH_TOOL, READ_WEBPAGE_TOOL, SEARCH_PRIORITY_META, WEB_CALL_META, BrowserSearchSettings,
)
from utils.safe_fetch import public_url
from sys_settings.time_settings import APP_TZ

logger = logging.getLogger(__name__)

T = TypeVar("T")

#: 讀全文那個工具的名稱（呼叫端要對它另算輪數時用）
FETCH_TOOL = "fetch"
#: search 每筆結果給模型的欄位（id 給 fetch 用；official 讓它分開講官方與玩家說法；url 給它附連結）
_SEARCH_FIELDS = ("id", "title", "url", "source_label", "official", "published_at", "snippet")


class IntelSearchSession:
    """一次 /askai 請求的情報工具：宣告給模型的工具清單，以及執行模型要的工具呼叫。"""

    def __init__(self, target: Any, tools: list[Any], *, question: str, settings: AskAIIntelSettings,
                 instructions: str = "", after_fetch: Optional[Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = None):
        self._target = target
        self._tools = {tool.name: tool for tool in tools}
        self.question = question
        self.settings = settings
        #: 讀全文回來之後再加工那一篇（/askai 讀文章裡的圖）；由呼叫端交進來，這層不認得讀圖
        self._after_fetch = after_fetch
        #: 怎麼用這組工具（接在系統提示詞後面，見 `LLMService.generate_reply`）
        self.instructions = instructions
        #: 這次請求呼叫過的工具與結果摘要（寫進 /askai 的回應紀錄）
        self.calls: list[dict[str, Any]] = []

    @property
    def tools(self) -> list[dict[str, Any]]:
        """OpenAI 格式的工具宣告（`chat_with_tools` 的 tools），名稱與說明都照 search-mcp 給的。"""
        return [
            {"type": "function",
             "function": {"name": tool.name, "description": tool.description or "", "parameters": tool.input_schema}}
            for tool in self._tools.values()
        ]

    async def execute(self, name: str, arguments: Any) -> str:
        """執行一個工具呼叫，回傳給模型的 JSON 字串；失敗也回 `{"error": ...}`，不往外丟。"""
        started = time.perf_counter()
        record: dict[str, Any] = {"tool": name, "arguments": str(arguments)[:300]}
        try:
            payload = await self._execute(name, arguments, record)
        except Exception as exc:
            logger.warning("情報搜尋工具失敗 tool=%s：%s: %s", name, type(exc).__name__, exc)
            payload = {"error": f"這次查不到（{type(exc).__name__}），請就手上的資料回答"}
        record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        if "error" in payload:
            record["error"] = str(payload["error"])[:200]
        self.calls.append(record)
        return json.dumps(payload, ensure_ascii=False)

    async def _execute(self, name: str, arguments: Any, record: dict[str, Any]) -> dict[str, Any]:
        if name not in self._tools:
            return {"error": f"沒有名為 {name} 的工具；可用的是：{', '.join(self._tools)}"}
        try:
            args = parse_arguments(arguments)
        except ToolArgumentError as exc:
            return {"error": str(exc)}
        options = {}
        if name == "search":
            # 模型寫的查詢字（下面會換成發問者的原句）：回應紀錄與夜間候選看它查了什麼
            record["query"] = str(args.get("query") or "")[:200]
            args["limit"] = self._search_limit(args.get("limit"))
            if self.question:
                args["question"] = self.question
            # 行程間不會帶過 ContextVar，只有插話與背景工作要請搜尋端降級。
            priority = current_priority()
            if priority > Priority.DIRECT:
                options["meta"] = {SEARCH_PRIORITY_META: priority.name}
        result = await _call_tool(self._target, self.settings, name, args, **options)
        if result.is_error:
            text = "".join(getattr(part, "text", "") for part in result.content or [])
            return {"error": text or "工具執行失敗"}
        data = result.structured_content or {}
        if name == "search":
            results = [{key: hit[key] for key in _SEARCH_FIELDS if hit.get(key) not in (None, "")}
                       for hit in data.get("results") or []]
            record["result_ids"] = [hit.get("id") for hit in results]
            return {"results": results}
        if name == FETCH_TOOL:
            record["result_ids"] = [data.get("id")]
            document = self._compact_document(data)
            return await self._after_fetch(document) if self._after_fetch is not None else document
        return data

    def _search_limit(self, requested: Any) -> int:
        try:
            wanted = int(requested)
        except (TypeError, ValueError):
            return self.settings.search_limit
        return max(1, min(wanted, self.settings.search_limit))

    def _compact_document(self, data: dict[str, Any]) -> dict[str, Any]:
        meta = data.get("metadata") or {}
        text = data.get("text") or ""
        limit = self.settings.fetch_max_chars
        if len(text) > limit:
            # 正常不會發生：search-mcp 每頁字數（SEARCH_SETTINGS.fetch_page_chars）不超過這個上限，被截掉的
            # 內容一定能翻頁讀到（守衛測試看著）。真的發生時照實講這一頁後段沒附上，別讓模型以為翻頁就接得上
            text = text[:limit] + f"…（這一頁後段約 {len(text) - limit} 字沒有附上）"
        doc = {
            "id": data.get("id"), "title": data.get("title"), "url": data.get("url"),
            "source_label": meta.get("source_label"), "official": meta.get("official"),
            "published_at": meta.get("published_at"), "page": data.get("page"),
            "total_pages": data.get("total_pages"), "page_note": data.get("page_note"), "text": text,
        }
        return {key: value for key, value in doc.items() if value not in (None, "")}


def _connect(target: Any, settings: AskAIIntelSettings, *, timeout: Optional[float] = None) -> Client:
    """一條短連線（`async with` 用）。`target` 是網址，單元測試換成同一個行程裡的 `MCPServer`。"""
    return Client(target, read_timeout_seconds=timeout or settings.call_timeout_seconds)


async def _call_tool(target, settings: AskAIIntelSettings, name: str, args: dict, *, timeout=None, **options):
    seconds = timeout or settings.call_timeout_seconds
    try:
        async with _connect(target, settings, timeout=seconds) as client:
            return await client.call_tool(name, args, read_timeout_seconds=seconds, **options)
    except Exception as exc:  # 邊界：MCP 連線和工具呼叫也會拋出例外群組，網址或查詢字不能帶進失敗訊息。
        raise ConnectionError(type(exc).__name__) from exc


async def remote_read_webpage(url: str, *, server=None) -> dict | None:
    """製檔查證只讀這次搜尋的網址。授權和成員檢查在呼叫端，下載和轉址檢查沿用 search-mcp。"""
    if not public_url(url):
        return None
    settings = AskAIIntelSettings()
    try:
        result = await _call_tool(server if server is not None else settings.mcp_url, settings,
                                  READ_WEBPAGE_TOOL, {"url": url})
    except ConnectionError as exc:
        logger.warning("製檔讀網頁失敗 kind=%s", exc)
        return None
    data = result.structured_content
    if result.is_error or not isinstance(data, dict) or not isinstance(data.get("text"), str):
        return None
    return data


#: 帶號碼牌（SearXNG 壞了會接 Claude 網搜備援）時最多等幾秒：search-mcp 那邊備援一次最多等 60 秒、重試一次
_WEB_FALLBACK_SECONDS = 150.0
#: 不帶備援時，在 SearXNG 自己的時限之外多等幾秒（連線、search-mcp 整理結果）
_WEB_SEARCH_SLACK_SECONDS = 10.0
#: search-mcp 那一趟沒走完（金鑰沒設、連不上、逾時、它回錯）時結果 meta 裡的記號：這次沒查，不是查了沒有結果
NOT_SEARCHED = "not_searched"
#: 最近一次 search-mcp 回報的引擎暫避：`at` 是看到的時刻、`until` 是引擎 → 暫避到的時刻（都是 `time.time()`）
_blocked_seen: dict[str, Any] = {}
#: 標記上「送出的時刻」用的時鐘（測試換掉）
_clock = time.time
#: 狀態面板「網路搜尋」那一項的種類（`commands.admin_status` 用它登記）；瀏覽器備援的引擎停用時警報發在它底下
WEB_ALERT_KIND = "web_search"
#: 最近一次 search-mcp 回報的瀏覽器備援現況：`at` 看到的時刻、`mode` 開關、`used`／`limit` 今天整層開了幾頁、`problem`
#: 整層用不了的原因、`engines`（引擎 → `label`、`used`、`limit`、`until` 停用到的時刻、`reason`）
_browser_seen: dict[str, Any] = {}
#: 引擎 → 已經通知過群主的那一次停用（它停用的那一刻）
_browser_told: dict[str, float] = {}
#: 要通知群主的停用原因 → 那句話
_BROWSER_ALERTS = {
    REASON_BLOCKED: "🧭 網搜的瀏覽器備援：{label} 要求驗證或擋下了查詢，停用到 {until}，到點自動恢復；其他引擎照常。",
    REASON_LAYOUT: ("🧭 網搜的瀏覽器備援：{label} 的結果頁連續拆不出任何一筆，可能改版了，停用到 {until}；"
                    "要對照新的頁面改取出的寫法（llm/retrievers/web/browser_search.py 的引擎表）。"),
}


def search_seconds(settings: Any) -> float:
    """不帶備援的一次查詢最多等幾秒：主搜與補查各一次（各 `timeout_seconds`）、等 `retry_delay_seconds` 後整個重來一次，
    再加一點餘裕。`settings` 是 AskAIWebSettings。"""
    return 4 * settings.timeout_seconds + settings.retry_delay_seconds + _WEB_SEARCH_SLACK_SECONDS


def search_failure(outcome: WebRetrievalOutcome) -> Optional[str]:
    """這次沒查成的原因；查成了（含正常查到 0 筆）回 None。沒查成＝search-mcp 那一趟沒走完（`NOT_SEARCHED`），或它回了
    但 SearXNG 這次壞了（`searxng.service_broken`：出錯，或要用的引擎全沒回應）。有結果或直接答案、有引擎正常回
    0 筆都算查過：只有一部分引擎沒回應不算壞。

    跟 `service_broken` 問的不是同一件事。它問「值不值得過幾秒再試、要不要換備援」：主搜的引擎全沒回應就算壞，
    補查有沒有做完不管。這裡問「能不能下『查過了、沒有』的結論」：主搜沒查成，但補查（`search._search` 換通用引擎
    再查的那一趟，狀況記在 `meta["fallback"]`）正常做完、它自己沒壞，就是查過了。補查也壞了、或沒記下它壞了沒，
    照 `service_broken` 的原因算沒查成。"""
    meta = outcome.meta or {}
    if meta.get(NOT_SEARCHED):
        return str(meta.get("error") or "搜尋服務沒回應")
    reason = service_broken(outcome)
    if reason is None:
        return None
    fallback = meta.get("fallback")
    if isinstance(fallback, dict) and fallback.get("attempted") and fallback.get("broken", reason) is None:
        return None
    return reason


def searched(outcome: WebRetrievalOutcome) -> bool:
    """這次有沒有查成（`search_failure` 是 None）。沒查成的不能當成查過了、沒有結果。"""
    return search_failure(outcome) is None


def last_blocked_engines() -> Optional[tuple[float, dict[str, float]]]:
    """最近一次從 search-mcp 看到的引擎暫避：（看到的時刻, 引擎 → 暫避到的時刻）；這個行程還沒查過回 None。"""
    if not _blocked_seen:
        return None
    return _blocked_seen["at"], dict(_blocked_seen["until"])


def last_browser_status() -> Optional[dict[str, Any]]:
    """最近一次從 search-mcp 看到的瀏覽器備援現況（欄位見 `_browser_seen`）；這個行程還沒查過回 None。"""
    return {**_browser_seen, "engines": {name: dict(info) for name, info in _browser_seen["engines"].items()}} \
        if _browser_seen else None


def _number(value: Any) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _note_browser(status: Any) -> None:
    """記下 search-mcp 回報的瀏覽器備援現況。有引擎因為被要求驗證或拆不出結果而停用、這一次停用還沒講過，就通知群主
    （同一次停用只講一次）；先前講過、現在沒在停用的，把那一把警報解除。格式不對的整份不記。"""
    engines = status.get("engines") if isinstance(status, dict) else None
    if not isinstance(engines, dict):
        return
    now = time.time()
    seen: dict[str, dict[str, Any]] = {}
    for name, info in engines.items():
        if not isinstance(info, dict):
            continue
        left = _number(info.get("disabled_for"))
        seen[str(name)] = {"label": str(info.get("label") or name), "used": int(_number(info.get("used"))),
                           "limit": int(_number(info.get("limit"))), "until": now + left if left > 0 else 0.0,
                           "reason": str(info.get("reason") or "") if left > 0 else "",
                           "since": _number(info.get("since"))}
    _browser_seen.clear()
    _browser_seen.update(at=now, mode=str(status.get("mode") or "off"), used=int(_number(status.get("used"))),
                         limit=int(_number(status.get("limit"))), problem=str(status.get("problem") or ""), engines=seen)
    for name, info in seen.items():
        key = f"browser_{name}"
        text = _BROWSER_ALERTS.get(info["reason"])
        if text is not None:
            if _browser_told.get(name) != info["since"]:
                _browser_told[name] = info["since"]
                until = datetime.fromtimestamp(info["until"], APP_TZ).strftime("%m-%d %H:%M")
                owner_alerts.emit(WEB_ALERT_KIND, key, text.format(label=info["label"], until=until), severity="warning")
        elif name in _browser_told:
            del _browser_told[name]
            owner_alerts.resolve(WEB_ALERT_KIND, key)


def _relay_key() -> str:
    """bot 與 search-mcp 共用的金鑰（`NOTIFY_SEARCH_RELAY_KEY`）：標記上的憑證用它算，search-mcp 算得出同一個值才認
    這是 bot 的請求。"""
    return NotifyServerSettings().search_relay_key or ""


def _not_searched(reason: str) -> WebRetrievalOutcome:
    return WebRetrievalOutcome(results=[], answers=[], meta={"error": reason, NOT_SEARCHED: True})


async def remote_search_web(query: str, *, settings: Any = None, categories: Optional[str] = None,
                            time_range: Optional[str] = None, language: Optional[str] = None,
                            engines: Optional[str] = None, kind: Optional[str] = None, ticket: str = "",
                            reset_blocked: bool = False, browser: bool = True,
                            record: Optional[dict[str, Any]] = None,
                            logger_override: Optional[logging.Logger] = None,
                            intel_settings: Optional[AskAIIntelSettings] = None, server: Any = None,
                            ) -> WebRetrievalOutcome:
    """bot 的網路搜尋：請 search-mcp 照這個路由查（它叫 `search_web`：補查、重查、快取、引擎暫避都在那邊），回同樣形狀的
    結果，不往外丟例外。`settings`（AskAIWebSettings，沒給用預設）只拿來算等多久，查的時候用的是 search-mcp 那邊的
    同一份設定。

    - `ticket`：Claude 網搜備援記帳用的號碼牌（`services.llm_proxy.remote_web_search` 登記）；沒給就不備援。
    - `kind`：題目類型，備援照它寫查詢；沒給時新聞路由當 news、其他當 general。
    - `reset_blocked`：查之前先清 search-mcp 的引擎暫避表，清掉了哪些放在 `meta["cleared_engines"]`。
    - `browser`：SearXNG 查不到（0 筆）或壞了時要不要走瀏覽器備援（不花錢，跟號碼牌無關；走不走得成還要看那邊的
      開關、路由、停用與每天上限）。只想知道 SearXNG 本身好不好的給 False。
    - `record`：給了就把備援的經過（`fallback_reason`、`fallback_used`、`fallback_source`、`fallback_urls`）記進去。
    金鑰沒設（不送出）、search-mcp 連不上、逾時、回錯、回的格式不對：回空結果，`meta["error"]` 是原因、
    `meta[NOT_SEARCHED]` 是 True。
    `server` 給單元測試用（同一個行程裡的 `MCPServer`）。"""
    log = logger_override or logger
    intel = intel_settings or AskAIIntelSettings()
    target = server if server is not None else intel.mcp_url
    route = {"categories": categories, "time_range": time_range, "language": language, "engines": engines}
    if kind in (DAILY_TEMPERATURE, IMAGE_SEARCH):
        # 專用來源查不到時，不授權一般搜尋的備援。
        ticket, browser = "", False
    seconds = _WEB_FALLBACK_SECONDS if ticket else search_seconds(settings or AskAIWebSettings())
    if browser and kind_of(route) is not None and switches.current().web_browser_fallback_mode == "on":
        # 瀏覽器備援排在 Claude 網搜前面，整層有自己的時限。開關關著時那一層馬上回沒有，不多等（bot 與 search-mcp
        # 讀同一份開關檔）
        seconds += BrowserSearchSettings().total_seconds
    key = _relay_key()
    if not key:
        log.warning("bot 的網路搜尋沒送出：NOTIFY_SEARCH_RELAY_KEY 沒設，search-mcp 不會認這個請求")
        return _not_searched("金鑰 NOTIFY_SEARCH_RELAY_KEY 沒設，沒送出")
    kind = kind or ("news" if categories == "news" else "general")
    mark = web_call(query, kind, route, key=key, at=int(_clock()), ticket=ticket, reset_blocked=reset_blocked,
                    browser=browser)
    if kind == IMAGE_SEARCH:
        # 舊版看到未知種類仍會送一般網搜。包住標記讓它找不到憑證，在出網前拒收。
        mark = {IMAGE_SEARCH: mark}
    try:
        result = await _call_tool(target, intel, INTERNET_SEARCH_TOOL, {"query": query, "kind": kind},
                                  timeout=seconds, meta={WEB_CALL_META: mark})
    except ConnectionError as exc:
        log.warning("請 search-mcp 查網路沒查成：%s", exc)
        log.debug("請 search-mcp 查網路沒查成：%s", exc.__cause__)  # 例外的字串可能帶查詢字，只進 DEBUG
        return _not_searched(f"搜尋服務連不上或逾時（{exc}）")
    if result.is_error:
        log.warning("請 search-mcp 查網路，它回錯誤")
        log.debug("search-mcp 回的錯誤：%s", "".join(getattr(part, "text", "") for part in result.content or [])[:200])
        return _not_searched("搜尋服務回錯誤")
    payload = result.structured_content
    outcome = outcome_from_payload(payload)
    if outcome is None or not isinstance(payload, dict):
        log.warning("search-mcp 回的不是搜尋結果（兩邊的程式版本可能不一樣，要一起重啟）")
        return _not_searched("搜尋服務回的格式不對")
    blocked = payload.get("blocked_engines")
    if isinstance(blocked, dict):
        now = time.time()
        _blocked_seen.update(at=now, until={str(name): now + float(left) for name, left in blocked.items()
                                            if isinstance(left, (int, float))})
    _note_browser(payload.get("browser"))
    if isinstance(payload.get("cleared_engines"), list):
        outcome.meta["cleared_engines"] = [str(name) for name in payload["cleared_engines"]]
    if record is not None and isinstance(payload.get("record"), dict):
        record.update(payload["record"])
    return outcome


def intel_rules(settings: AskAIIntelSettings, after_fetch_rules: str = "") -> str:
    """怎麼用情報工具的規則（熱讀規則檔），讀全文另外加工時把它的說明接在後面（/askai 與交給 Hermes 的對話共用）。"""
    instructions = hot_files.read_text(settings.rules_path, label="情報查詢規則")
    if not after_fetch_rules.strip():
        return instructions
    return f"{instructions.rstrip()}\n\n{after_fetch_rules.strip()}" if instructions.strip() else after_fetch_rules.strip()


async def prepare_intel_session(*, question: str, settings: Optional[AskAIIntelSettings] = None,
                                server: Any = None,
                                after_fetch: Optional[Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = None,
                                after_fetch_rules: str = "",
                                allowed: Optional[Collection[str]] = None,
                                ) -> Optional[IntelSearchSession]:
    """讀 search-mcp 的工具清單、準備這次請求的工具。連不上（服務沒開、網路斷）回 None：呼叫端照原本的方式回答。

    `after_fetch_rules`：讀全文加工後怎麼看（和 `after_fetch` 一起給），接在情報規則後面。
    `allowed`：授權表給這個功能的工具名，只給其中的；沒給＝工具表上 bot 直接用的全部。
    `server` 給單元測試用（同一個行程裡的 `MCPServer`）；正式環境連設定裡的網址。"""
    settings = settings or AskAIIntelSettings()
    target = server if server is not None else settings.mcp_url
    try:
        async with _connect(target, settings) as client:
            listed = await client.list_tools()
    except Exception as exc:
        logger.warning("連不上情報搜尋服務（%s），這次不查：%s: %s", settings.mcp_url, type(exc).__name__, exc)
        return None
    instructions = intel_rules(settings, after_fetch_rules if after_fetch is not None else "")
    names = tool_access.TOOLS if allowed is None else allowed
    offered = [tool for tool in listed.tools
               if tool.name in names and tool.name in tool_access.local_names([tool.name])]
    return IntelSearchSession(target, offered, question=question, settings=settings,
                              instructions=instructions, after_fetch=after_fetch)


async def run_with_intel(generate: Callable[[Optional[ToolRunner]], Awaitable[T]], *, question: str,
                         enabled: bool, meta: dict[str, Any], settings: Optional[AskAIIntelSettings] = None,
                         server: Any = None, also: Sequence[Optional[ToolRunner]] = (),
                         with_intel: Sequence[Optional[ToolRunner]] = (),
                         after_fetch: Optional[Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]] = None,
                         after_fetch_rules: str = "", allowed: Optional[Collection[str]] = None) -> T:
    """開關開著就準備情報工具、交給 `generate`；關著或連不上就不給情報工具（照原本的方式回答）。

    `also`：其他一起交給模型的工具（/askai 的網路搜尋），和情報工具合成一組（`combine_runners`），模型在同一個
    工具輪裡挑要查哪邊；情報關著或連不上時就只給它們，都沒有時 `generate(None)`。
    `with_intel`：只在情報工具有連上時才一起給的工具（/askai 的讀圖工具：要帶情報工具查到的文章 id，沒有情報工具
    就沒有東西可讀，給了只會讓模型白叫一輪）。
    `after_fetch`：讀全文回來後再加工那一篇（/askai 讀文章裡的圖，把圖上的字接上去）；`after_fetch_rules`：告訴模型
    讀全文會多拿到什麼、怎麼看（接在情報規則後面，只在有 `after_fetch` 時給）。
    `allowed`：授權表給這個功能的工具名（情報工具只給其中的）。
    查情報的經過寫進 `meta`（`connected`：有沒有連上；`calls`：呼叫了哪些情報工具），給 /askai 的回應紀錄用。
    每次工具呼叫的短連線都在呼叫端的 task 裡開關：/askai 把整段包成一個 task，按取消時搜尋一起中斷。"""
    if not enabled:
        return await generate(combine_runners(*also))
    session = await prepare_intel_session(question=question, settings=settings, server=server, after_fetch=after_fetch,
                                          after_fetch_rules=after_fetch_rules, allowed=allowed)
    meta["connected"] = session is not None
    try:
        return await generate(combine_runners(session, *also, *(with_intel if session is not None else ())))
    finally:
        if session is not None:
            meta["calls"] = session.calls
