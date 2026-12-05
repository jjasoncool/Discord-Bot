"""bot 端的情報搜尋客戶端：透過 MCP 連常駐的 search-mcp，把它的 search／fetch 交給模型當工具用。

架構定位：LLM 技術層（`llm.retrievers.intel`），依賴 MCP 客戶端套件、`llm.client.tool_calls`（工具的訊息格式與合併）、
  `utils.hot_files`（規則檔熱讀）、`sys_settings.tool_access`（給哪幾個工具）；不 import discord。
  上層：/askai（`commands.llm_commands` 用 `run_with_intel` 把情報工具交給回答流程）。下層：search-mcp（`llm.mcp_server --http`）。

介面：
- `await run_with_intel(generate, question=, enabled=, meta=, settings=, also=, with_intel=, after_fetch=, after_fetch_rules=,
  allowed=)`：開關開著就準備情報工具、和其他工具合成一組交給 `generate`；關著或連不上時不給情報工具。經過寫進 `meta`。
- `await prepare_intel_session(question=, settings=, after_fetch=, after_fetch_rules=, allowed=)` → `IntelSearchSession` 或
  None（連不上）。`allowed` 是授權表給這個功能的工具名（`sys_settings.tool_access`）；沒給＝工具表上 bot 直接用的全部。
- `IntelSearchSession.tools`／`execute(name, arguments)`／`instructions`／`calls`：宣告、執行、使用規則、這次的呼叫紀錄。
  `execute` 回給模型的 JSON 字串；讀全文還有下一頁時帶翻頁提示 `page_note`。
- `FETCH_TOOL`：讀全文那個工具的名稱（呼叫端要對它另算輪數時用）。
- `intel_rules(settings, after_fetch_rules=)`：怎麼用情報工具的規則（交給 Hermes 的對話也用這一份）。
- `await ask_web_fallback(query, kind, ticket, settings=, server=)` → `WebRetrievalOutcome` 或 None：bot 自己的網搜在
  SearXNG 壞掉時請 search-mcp 打 Claude 網搜（號碼牌放在 MCP `_meta`；誰登記、怎麼記帳見 `services.llm_proxy.claude_web_fallback`）。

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

例外與決策：
- 走 MCP、不直接 import `services.search`：搜尋索引只掛在 search-mcp 容器（discord-bot 沒掛 `/search_data`），
  索引也只該有一個行程在寫；search-mcp 停掉時連線立刻失敗，/askai 照原本的方式回答。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Awaitable, Callable, Collection, Optional, Sequence, TypeVar

from mcp.client.client import Client

from llm.client.tool_calls import ToolArgumentError, ToolRunner, combine_runners, parse_arguments
from llm.retrievers.web.searxng import WebRetrievalOutcome
from llm.retrievers.web.tools import outcome_from_payload
from utils import hot_files
from sys_settings.llm_settings import AskAIIntelSettings
from sys_settings import tool_access
from sys_settings.search_settings import INTERNET_SEARCH_TOOL, WEB_TICKET_META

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
        if name == "search":
            # 模型寫的查詢字（下面會換成發問者的原句）：回應紀錄與夜間候選看它查了什麼
            record["query"] = str(args.get("query") or "")[:200]
            args["limit"] = self._search_limit(args.get("limit"))
            if self.question:
                args["question"] = self.question
        async with _connect(self._target, self.settings) as client:
            result = await client.call_tool(name, args, read_timeout_seconds=self.settings.call_timeout_seconds)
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


#: 請 search-mcp 打 Claude 網搜最多等幾秒：它那邊一次最多等 60 秒、重試一次
_WEB_FALLBACK_SECONDS = 150.0


async def ask_web_fallback(query: str, kind: str, ticket: str, *, settings: Optional[AskAIIntelSettings] = None,
                           server: Any = None) -> Optional[WebRetrievalOutcome]:
    """bot 自己的網搜在 SearXNG 壞掉時，請 search-mcp 打 Claude 網搜：叫它的 `internet_search`，號碼牌放在 MCP 的
    `_meta`（`WEB_TICKET_META`；模型看不到、Hermes 也帶不了），search-mcp 看到號碼牌就不再查 SearXNG、直接走 Claude，
    結果照 `outcome_payload` 的樣子交回。連不上、出錯、沒查成都回 None（照原本的錯誤處理）。
    `server` 給單元測試用（同一個行程裡的 `MCPServer`）。"""
    settings = settings or AskAIIntelSettings()
    target = server if server is not None else settings.mcp_url
    try:
        async with _connect(target, settings, timeout=_WEB_FALLBACK_SECONDS) as client:
            result = await client.call_tool(INTERNET_SEARCH_TOOL, {"query": query, "kind": kind},
                                            read_timeout_seconds=_WEB_FALLBACK_SECONDS, meta={WEB_TICKET_META: ticket})
    except Exception as exc:   # 邊界：備援做不成就照 SearXNG 原本的錯誤回模型
        logger.warning("請 search-mcp 打 Claude 網搜失敗：%s: %s", type(exc).__name__, exc)
        return None
    if result.is_error:
        logger.warning("請 search-mcp 打 Claude 網搜失敗：%s", "".join(getattr(p, "text", "") for p in result.content or [])[:200])
        return None
    return outcome_from_payload(result.structured_content)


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
