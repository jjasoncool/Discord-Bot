"""MCP server：把情報搜尋（`services.search`）包成兩個工具，另加一個網路搜尋工具，給 LLM 客戶端呼叫。

兩種跑法：
  - 常駐（正式）：docker-compose 的 `search-mcp` 服務執行 `python -m llm.mcp_server --http`，聽 8765 port
    （主機那端只綁 127.0.0.1）；順便在背景定期同步索引、每天補算向量（見 `services.search.background`）。
    客戶端是這台的 Claude Code，照 repo 根目錄的 `.mcp.json` 連 `http://127.0.0.1:8765/mcp`。不用 token：
    只有本機連得到
  - stdio：不帶參數執行，給除錯或沒有常駐服務時用（`docker exec -i search-mcp python -m llm.mcp_server`）

這一層只做協定（宣告工具、轉進呼叫、把結果包回去）；查詢、同步、讀全文都在 `services.search`。
bot（/askai）也是這裡的 MCP 客戶端（`llm.retrievers.intel`，連 `http://search-mcp:8765/mcp`）：索引只掛在
search-mcp 容器、也只該有一個行程在寫，所以 bot 不直接 import `services.search`。

**stdio 模式下 stdout 是協定通道**：不能 print，log 一律寫 `mcp_server.log`（見 `main`）。

網路搜尋（`internet_search`，名稱在 `sys_settings.search_settings.INTERNET_SEARCH_TOOL`）：給 Hermes 用（它連不到外網），
包 /askai 同一份 `WebSearchTools`（SearXNG、題目類型的路由），/askai 讀工具清單時濾掉這個。查詢字送出前檢查群友名字，
名字片段讀 bot 匯出的那份（`llm.persona.member_names.exported_name_parts`），還沒匯出時也當成有問題（記下或擋，
照 `AskAIWebSettings.name_check`）。SearXNG 壞掉時改請 bot 代查 Claude 網搜（`bot_web_fallback`：POST bot 的
`/claude/web_search`，帶通知伺服器的共用密鑰；`NOTIFY_BOT_URL` 或密鑰沒設就不代查）。開關、每天次數、記帳都在 bot 那邊。
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from typing import Any, Literal, Optional

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

from llm.persona.member_names import exported_name_parts, query_names_member
import aiohttp

from llm.retrievers.web.searxng import WebResult, WebRetrievalOutcome
from llm.retrievers.web.tools import WebSearchTools
from services.search import SOURCES, DocumentNotFound, IndexTooNew, SearchIndex, default_index
from sys_settings.llm_settings import AskAIWebSettings
from sys_settings.notify_settings import SECRET_HEADER, NotifyServerSettings
from sys_settings.search_settings import INTERNET_SEARCH_TOOL, SEARCH_SETTINGS

logger = logging.getLogger(__name__)

#: 測試換成假資料庫的索引用；正式執行用 SEARCH_SETTINGS 建的共用索引
index_provider = default_index

#: 這些錯誤的訊息是寫給模型看的（例：可用的來源有哪些），要原文送回去讓它改參數重試；
#: 其他例外 SDK 只回「Error executing tool」，細節留在 log
_READABLE_ERRORS = (ValueError, DocumentNotFound, FileNotFoundError, IndexTooNew)

#: 來源代號由登記表產生：加來源只要在 services.search.sources 登記，工具定義跟著變
SourceKey = Literal[tuple(SOURCES)]  # type: ignore[valid-type]

_SOURCE_HELP = "、".join(f"{key}（{s.label}，{'官方' if s.official else '玩家說法'}）" for key, s in SOURCES.items())

server = MCPServer(
    name="wuwa-intel",
    instructions=(
        "鳴潮（Wuthering Waves）的情報搜尋：官網公告、官方 FB、PTT、巴哈姆特的全文。"
        "先用 search 找，再用 fetch 讀全文。回答時分開講官方說法與玩家說法，並附上連結。"
    ),
)


@server.tool(description=(
    "搜尋鳴潮的官網公告、官方 FB、PTT、巴哈文章。"
    "query 用空白分隔關鍵字，直接寫角色名、活動名、版本號（例：「3.2 前瞻 兌換碼」）；"
    "搜不到時換同義詞或拆短再搜。"
    f"sources 可選，不給就全部搜：{_SOURCE_HELP}。"
    "since、until 是 YYYY-MM-DD，起訖都含當天。"
    "question 可選：使用者原本問的整句話（例：「卜靈是什麼身分？」）；給了的話，最後排序會用它判斷哪篇真的在回答，"
    "比只看關鍵字準。換關鍵字重搜時也照樣帶同一句。"
    "每種來源各取前幾筆，每筆標明來源與是否官方；要看全文用 fetch 帶 id。"
))
def search(
    query: str,
    sources: Optional[list[SourceKey]] = None,
    since: Optional[str] = None,
    until: Optional[str] = None,
    limit: int = 10,
    question: Optional[str] = None,
) -> dict[str, Any]:
    index: SearchIndex = index_provider()
    started = time.monotonic()
    try:
        hits = index.search(query, sources=sources, since=since, until=until, limit=limit, question=question)
    except _READABLE_ERRORS as exc:
        raise ToolError(str(exc)) from exc
    logger.info("search query=%r question=%r sources=%s since=%s until=%s → %d 筆（%.1f 秒）",
                query, question, sources, since, until, len(hits), time.monotonic() - started)
    return {"results": [
        {
            "id": h.doc_id,
            "title": h.title,
            "url": h.url,
            "source": h.source,
            "source_label": h.source_label,
            "official": h.official,
            "published_at": h.published_at,
            "snippet": h.snippet,
        }
        for h in hits
    ]}


@server.tool(description=(
    "讀一份文件的全文（id 來自 search 的結果）。PTT 會附推文、巴哈會附留言。"
    "內容太長會分頁，page 從 1 開始，回傳裡有 total_pages。"
))
def fetch(id: str, page: int = 1) -> dict[str, Any]:  # noqa: A002 — 參數名照 MCP search/fetch 慣例
    try:
        doc = index_provider().fetch(id, page)
    except _READABLE_ERRORS as exc:
        raise ToolError(str(exc)) from exc
    logger.info("fetch id=%s page=%d/%d", id, doc.page, doc.total_pages)
    return {
        "id": doc.doc_id,
        "title": doc.title,
        "url": doc.url,
        "text": doc.text,
        "page": doc.page,
        "total_pages": doc.total_pages,
        "metadata": {
            "source": doc.source,
            "source_label": doc.source_label,
            "official": doc.official,
            "published_at": doc.published_at,
        },
    }


async def _member_name_screen(query: str) -> Optional[str]:
    """查詢字裡有群友名字或識別碼就回原因；bot 還沒匯出名字片段時也回原因（沒檢查到不能當成沒問題）。"""
    parts = exported_name_parts()
    if parts is None:
        return "群友名單還沒準備好"
    return query_names_member(query, parts)


#: 請 bot 代查最多等幾秒（Claude 網搜一次約十幾秒）
_BOT_FALLBACK_SECONDS = 60


def bot_web_fallback(settings: NotifyServerSettings):
    """SearXNG 壞掉時請 bot 代查 Claude 網搜（給 `WebSearchTools(fallback=)`）；bot 網址或密鑰沒設回 None（不代查）。
    bot 回錯、逾時、連不上都回 None，照原本的錯誤處理。"""
    if not (settings.bot_url and settings.shared_secret):
        return None
    url = settings.bot_url.rstrip("/") + "/claude/web_search"

    async def fallback(query: str, kind: str) -> Optional[WebRetrievalOutcome]:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=_BOT_FALLBACK_SECONDS)) as session:
                async with session.post(url, json={"query": query, "kind": kind},
                                        headers={SECRET_HEADER: settings.shared_secret}) as response:
                    if response.status != 200:
                        logger.warning("請 bot 代查 Claude 網搜失敗：HTTP %s", response.status)
                        return None
                    body = await response.json()
        except Exception as exc:  # 邊界：代查失敗照 SearXNG 原本的錯誤回模型
            logger.warning("請 bot 代查 Claude 網搜失敗：%s", exc)
            return None
        if not isinstance(body, dict) or body.get("outcome", "") is None:
            return None
        results = [WebResult(**{k: hit.get(k) for k in ("title", "url", "snippet", "engine", "published_date")})
                   for hit in body.get("results") or [] if isinstance(hit, dict)]
        return WebRetrievalOutcome(results=results, answers=list(body.get("answers") or []), meta=dict(body.get("meta") or {}))

    return fallback


@server.tool(name=INTERNET_SEARCH_TOOL, description=(
    "搜尋網路（SearXNG 轉 Yahoo、DuckDuckGo 等），查新聞、名詞、梗、遊戲以外的資料用；鳴潮的公告與攻略先用 search。"
    "query 寫關鍵字；kind 是題目類型：general（一般，預設）、news（新聞，照日期新到舊）、weather（天氣，只寫英文地名）、"
    "currency（匯率，寫成「1 USD to TWD」）。結果是標題、網址、摘要與日期；直接答案（匯率、天氣）在 answers。"
    "不要查群友的名字或帳號：含群友名字的查詢字會被記下或擋掉。"
))
async def internet_search(query: str, kind: str = "general") -> dict[str, Any]:
    tools = WebSearchTools(settings=AskAIWebSettings(), instructions="", screen=_member_name_screen,
                           fallback=bot_web_fallback(NotifyServerSettings()))
    payload = json.loads(await tools.execute("web_search", {"query": query, "kind": kind}))
    call = tools.calls[-1] if tools.calls else {}
    logger.info("internet_search kind=%s 結果=%s 名字檢查=%s 錯誤=%s", kind, call.get("result_count"),
                call.get("name_check", "-"), call.get("error", "-"))
    return payload


def http_options() -> dict[str, Any]:
    """常駐模式的 HTTP 設定（`main` 與測試共用）。

    - 容器裡聽 0.0.0.0；只綁本機是 docker-compose 的 `ports` 在做
    - Host 標頭白名單：MCP 套件預設只認 127.0.0.1，改聽 0.0.0.0 後要自己列（防 DNS rebinding：
      惡意網頁讓瀏覽器把自己的網域解析到 127.0.0.1 來打這個 port，Host 會是那個網域，被擋下）
    - stateless：每個請求各自獨立、不記 session。容器重開（例如改了程式）後客戶端不必重新連線
    """
    return {
        "host": SEARCH_SETTINGS.mcp_host,
        "stateless_http": True,
        "transport_security": TransportSecuritySettings(
            enable_dns_rebinding_protection=True, allowed_hosts=list(SEARCH_SETTINGS.mcp_allowed_hosts)),
    }


def uvicorn_config(app: Any) -> "uvicorn.Config":
    """常駐模式的 uvicorn 設定（`main` 與測試共用）。

    不用 MCP 套件自己的 `server.run("streamable-http")`：它建的 uvicorn 沒設 `timeout_graceful_shutdown`，
    收到停止訊號後會等所有連線關掉才結束，而 Claude Code 的 MCP 客戶端一直連著，結果每次都等到 Docker
    10 秒後 SIGKILL（exit 137）。這裡只多設一個等待上限，其餘和套件相同。
    """
    import uvicorn

    return uvicorn.Config(
        app,
        host=SEARCH_SETTINGS.mcp_host,
        port=SEARCH_SETTINGS.mcp_port,
        log_level=server.settings.log_level.lower(),
        timeout_graceful_shutdown=SEARCH_SETTINGS.mcp_shutdown_grace_seconds,
    )


def main(argv: Optional[list[str]] = None) -> None:
    from utils.logger_config import configure_logging

    parser = argparse.ArgumentParser(description="情報搜尋的 MCP server")
    parser.add_argument("--http", action="store_true", help="常駐模式：走 HTTP，並在背景定期同步索引、每天補算向量")
    args = parser.parse_args(argv)

    if not args.http:
        # stdio：stdout 是協定通道，log 只寫自己的檔
        configure_logging(force=True, root_handlers=["mcp_file"])
        logger.info("MCP server 啟動（stdio）")
        server.run("stdio")
        return

    from services.search import background

    # 自己一個容器：log 寫自己的檔，也輸出到畫面（docker logs search-mcp 看得到）
    configure_logging(force=True, root_handlers=["console", "mcp_file"])
    logger.info("MCP server 啟動（HTTP，port %d）", SEARCH_SETTINGS.mcp_port)
    background.start_in_background()
    import uvicorn

    uvicorn.Server(uvicorn_config(server.streamable_http_app(**http_options()))).run()


if __name__ == "__main__":
    main()
