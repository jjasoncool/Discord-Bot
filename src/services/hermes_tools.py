"""bot 給 Hermes 叫的工具端點（MCP）：Hermes 的對話工作叫聊天搜尋、讀圖、做檔時，這裡認出是哪件工作，用那件自己的那組工具
（只搜發問者看得到的頻道、做檔記在發問的乾爹）執行。

架構定位：服務層（`services`），不 import discord。依賴 `services.llm_proxy`（`RELAY_JOBS`：轉送端點從 Claude 回應記下
  的工具呼叫、`tool_args_key`、`string_params`）、`llm.retrievers.images.tools`（讀圖工具的名字）、`services.claude_documents`
  （做檔工具的名字）、`sys_settings.hermes_settings`（金鑰、port、逾時）、`utils.owner_alerts`、`utils.background_tasks`、
  MCP 套件的低階 server、uvicorn。工具的宣告由呼叫端交進來（`discord_bot` 給聊天搜尋、讀圖與做檔的宣告）；工具本體是
  每件工作登記時帶的那組（`RelayJob.tools`，介面層照發問者建，見 `commands.llm_commands`）。
  上層：`discord_bot`（啟動檢查前開端點、連上 Discord 後才接工作）。下層：MCP 套件、uvicorn。

介面：
- `HermesTools(tools, settings=, jobs=)`：`tools` 是 OpenAI 格式的工具宣告，列工具清單時照這份。
  - `await start()` → 有沒有開（沒設 `HermesSettings.tools_key` 不開）；`await stop()`：停掉、放出 port。
  - `enable_calls()`：bot 就緒後才開放執行。之前可驗證連線及列工具，呼叫不領取工作票。
  - `app()`：ASGI 程式（Bearer 金鑰的門＋MCP），每次叫都是新的一份（MCP 的 session 管理器一份只能跑一次）。
  - `await call(name, arguments)`：一次工具呼叫，回給 Hermes 的文字。

規則：
- 只認 `Authorization: Bearer <HERMES_TOOLS_KEY>`（hmac 比對）；Host 標頭只收 `tools_allowed_hosts`（防 DNS rebinding）；
  本文有上限。
- 認人：照工具名與參數（`tool_args_key`，只拿宣告裡型別是字串的參數：Hermes 會改寫其他型別）向
  `RELAY_JOBS.claim_tool_call` 認是哪件，正好一件才執行那件的工具。認不到（沒有任何一件記著）回一句、通知群主，log 只記
  參數的鍵、不記值；不只一件回一句請它換個寫法再查（讀圖只有文章 id，請它再叫一次同一篇；做檔請它換個標題；每件都記
  一筆、什麼都不拿掉）：認錯一件就是拿別人的頻道權限查、記到別人的帳上。
- 時間：每次最多跑 `tools_call_caps`，而且要在 Hermes 那邊的逾時（`tools_hermes_timeouts`，從轉送端點記下那筆算起：
  Hermes 排隊等鎖也算在裡面）之前回去，也不跑過那件工作被叫停的時刻（`RelayJob.ends_at`：叫停後的結果沒人收）；
  已經沒時間就不跑。
- 回給 Hermes 的一律是一般的文字結果（不標錯誤、不帶結構化內容）：Hermes 把標成錯誤的結果記成那個條目的一次錯，
  連幾次就把整個條目停用一陣子，所有對話都叫不到。工具自己回的 `{"error": …}` 照原樣當文字交回（Hermes 包成
  `{"result": …}`，不算錯）。做檔沒跑成（對不上、沒開、沒時間、逾時、出錯）回請它晚點再做的那句（`NOT_DONE_DOCUMENT`）。
- 每次呼叫記進那件工作的 `RelayJob.tool_calls`（工具、結果、花多久）；log 只在 `RelayJob.log_queries` 開著時記參數
  （乾爹串的查詢字不進 log）；做檔的參數是整份內容，一律只記鍵。

例外與決策：
- 跟 bot 同一個行程、同一個 event loop：工具要用 bot 手上的成員、頻道資料與讀圖元件。工具本體不能卡住 loop（聊天搜尋、
  讀圖本來就把同步的部分丟執行緒）。
- 內嵌的 uvicorn 不接停止訊號（`capture_signals` 什麼都不做）、不改 log 設定、不記每個請求：bot 停機靠 SIGINT 交給
  discord.py 的收尾，被 uvicorn 接走 bot 就停不乾淨。綁不到 port 時 uvicorn 會呼叫 `sys.exit`，換成一般例外交給
  `supervise` 過一下再試，不讓它結束整個 bot。
- stateless、回 JSON（不開 SSE）：每次呼叫各自獨立，bot 重啟後 Hermes 不用重新建 session。
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import json
import logging
import math
import time
from typing import Any, Iterator, Optional, Sequence

import mcp_types as types
import uvicorn
from mcp.server.lowlevel import Server
from mcp.server.transport_security import TransportSecuritySettings

from llm.retrievers.images.tools import READ_TOOL
from services.claude_documents import DOCUMENT_TOOL_NAME
from services.llm_proxy import RELAY_JOBS, Ambiguous, Claimed, RelayJob, RelayJobs, string_params, tool_args_key
from sys_settings.hermes_settings import HermesSettings
from utils import owner_alerts
from utils.background_tasks import supervise

logger = logging.getLogger(__name__)

_BEARER = "Bearer "
#: 停機時等 uvicorn 關掉 listener 最多幾秒（它每 0.1 秒看一次要不要停，還開著的連線再給一點時間）
_STOP_WAIT_SECONDS = 1.0
#: 停機時還開著的連線最多等幾秒就關掉（工具做到一半的也一樣：bot 正在關，結果送不回去也沒關係）
_GRACEFUL_SECONDS = 0.3

#: 回給 Hermes 的話（模型看得到；不講內部的事）
UNMATCHED = "這次的查詢對不上是哪一則對話送出的，沒有查。請就手上的資料回答。"
AMBIGUOUS = "同一時間有別的對話送出一模一樣的查詢，這次分不出是誰的，沒有查。換個寫法（多一個詞或換個說法）再查一次。"
#: 讀圖只有文章 id 一個參數，換不了寫法：再叫一次同一篇就認得出來（對方那件帶回結果後，它記的那筆就丟掉了）
AMBIGUOUS_SAME_DOC = "同一時間有別的對話也在讀這篇的圖，這次分不出是誰的，沒有讀。再叫一次同一篇就好。"
#: 做檔的參數是整份內容：撞到一樣的只可能是同時交了同一份，換個標題就分得出來
AMBIGUOUS_DOCUMENT = "同一時間有別的對話交了一模一樣的內容，這次分不出是誰的，沒有做。標題換一下再交一次。"
_AMBIGUOUS_BY_TOOL = {READ_TOOL: AMBIGUOUS_SAME_DOC, DOCUMENT_TOOL_NAME: AMBIGUOUS_DOCUMENT}
NOT_ENABLED = "這個工具這次沒有開，請就手上的資料回答。"
NO_TIME = "這次的查詢排太久，來不及查了。請就手上的資料回答。"
TIMED_OUT = "這次查太久沒查完。請就手上的資料回答。"
FAILED = "這次查不到。請就手上的資料回答。"
#: 做檔不是查詢：沒開成（對不上、沒開、排太久、收單太久、出錯）時請它照實跟乾爹說，不是「就手上的資料回答」
#: （那樣它會把整份內容貼進回答）
NOT_DONE_DOCUMENT = "做檔服務這次沒回應，跟乾爹說晚點再請你做。"
STARTING = "機器人啟動中，這次沒有執行工具。請稍後再試。"


def _not_done(name: str, text: str) -> str:
    """這次沒跑成時回給 Hermes 的那句：做檔換成請它晚點再做，其他工具照原本那句。"""
    return NOT_DONE_DOCUMENT if name == DOCUMENT_TOOL_NAME else text


class _QuietServer(uvicorn.Server):
    """內嵌在 bot 裡的 uvicorn：不接停止訊號（bot 停機靠 SIGINT 交給 discord.py 收尾）。"""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class _BearerGate:
    """ASGI 外層：HTTP 請求要帶對的 Bearer 金鑰，不對回 401；其他（lifespan）照常交進去。"""

    def __init__(self, app: Any, key: str) -> None:
        self.app = app
        self._key = key.encode("utf-8")

    def _allowed(self, scope: dict[str, Any]) -> bool:
        headers = dict(scope.get("headers") or [])
        value = headers.get(b"authorization", b"").decode("latin-1")
        if not (self._key and value.startswith(_BEARER)):
            return False
        return hmac.compare_digest(value[len(_BEARER):].strip().encode("latin-1"), self._key)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http" and not self._allowed(scope):
            body = json.dumps({"error": "unauthorized"}).encode("utf-8")
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        await self.app(scope, receive, send)


def _mcp_tool(declaration: dict[str, Any]) -> types.Tool:
    """OpenAI 格式的工具宣告 → MCP 的工具。"""
    function = declaration.get("function") or {}
    return types.Tool(name=str(function.get("name") or ""), description=function.get("description") or "",
                      input_schema=function.get("parameters") or {"type": "object"})


def _text(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=False)


class HermesTools:
    def __init__(self, tools: Sequence[dict[str, Any]], *, settings: Optional[HermesSettings] = None,
                 jobs: RelayJobs = RELAY_JOBS) -> None:
        self.settings = settings or HermesSettings()
        self.jobs = jobs
        self._tools = [_mcp_tool(tool) for tool in tools]
        #: 每個工具宣告裡型別是字串的參數：認人的鍵只拿這幾個（轉送端點照同一份宣告記）
        self._string_params = string_params(tools)
        self._server: Optional[_QuietServer] = None
        self._served: Optional[asyncio.Event] = None
        self._task: Optional[asyncio.Task] = None
        self._stopping = False
        self._accepting_calls = False

    # ── MCP ──
    def _mcp(self) -> Server:
        async def list_tools(_ctx: Any, _params: Any) -> types.ListToolsResult:
            return types.ListToolsResult(tools=list(self._tools))

        async def call_tool(_ctx: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
            return _text(await self.call(params.name, params.arguments or {}))

        return Server("discord-bot-tools", on_list_tools=list_tools, on_call_tool=call_tool)

    def app(self) -> _BearerGate:
        inner = self._mcp().streamable_http_app(
            stateless_http=True, json_response=True, max_request_body_size=self.settings.tools_max_body_bytes,
            transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True,
                                                         allowed_hosts=list(self.settings.tools_allowed_hosts)))
        return _BearerGate(inner, self.settings.tools_key)

    # ── 一次呼叫 ──
    def enable_calls(self) -> None:
        """連線可以提早恢復，工作要等 bot 的權限與服務都就緒。"""
        if not self._stopping:
            self._accepting_calls = True

    async def call(self, name: str, arguments: Any) -> str:
        if not self._accepting_calls:
            return STARTING
        args = arguments if isinstance(arguments, dict) else {}
        now = self.jobs.now()
        found = self.jobs.claim_tool_call(name, tool_args_key(args, self._string_params.get(name)),
                                          max_age=self.settings.tools_ticket_seconds, now=now)
        if isinstance(found, Ambiguous):
            logger.warning("bot 工具 %s：%d 件工作送出一樣的呼叫，分不出是誰的，沒有查 jobs=%s", name, len(found.job_ids),
                           list(found.job_ids))
            for job_id in found.job_ids:
                job = self.jobs.get(job_id)
                if job is not None:
                    job.tool_calls.append({"tool": name, "outcome": "ambiguous", "elapsed_ms": 0})
            return _AMBIGUOUS_BY_TOOL.get(name, AMBIGUOUS)
        if not isinstance(found, Claimed):
            # 對不上：參數的值可能有群友的話，log 只記鍵
            logger.warning("bot 工具 %s：對不上是哪件工作叫的（參數 %s），沒有查", name, sorted(args))
            owner_alerts.emit("hermes_tools", "unmatched",
                              f"Hermes 叫 bot 的工具 {name}，對不上是哪件工作送出的，沒有查。"
                              "多半是 Hermes 改了工具參數的寫法，或那件工作已經結束；看 discord_bot.log 的 bot 工具那幾行",
                              severity="warning")
            return _not_done(name, UNMATCHED)
        return await self._run(found, name, args, now)

    def _deadline(self, name: str, waited: float, left: float = math.inf) -> float:
        """這次最多跑幾秒：bot 自己的上限、Hermes 那邊的逾時扣掉已經等的再留一點回程、那件工作還剩幾秒（`left`）取最小。"""
        cap = float(self.settings.tools_call_caps.get(name, 60.0))
        hermes = float(self.settings.tools_hermes_timeouts.get(name, cap + self.settings.tools_reply_margin_seconds))
        return min(cap, hermes - waited - self.settings.tools_reply_margin_seconds, left)

    async def _run(self, found: Claimed, name: str, args: dict[str, Any], now: float) -> str:
        job: RelayJob = found.job
        record: dict[str, Any] = {"tool": name}
        started = time.perf_counter()
        deadline = self._deadline(name, now - found.at, job.ends_at - now if job.ends_at is not None else math.inf)
        if job.tools is None or name not in job.tool_names:
            record["outcome"], text = "not_enabled", _not_done(name, NOT_ENABLED)
        elif deadline <= 0:
            record["outcome"], text = "no_time", _not_done(name, NO_TIME)
        else:
            try:
                text = await asyncio.wait_for(job.tools.execute(name, args), timeout=deadline)
                record["outcome"] = "ok"
            except asyncio.TimeoutError:
                record["outcome"], text = "timeout", _not_done(name, TIMED_OUT)
            except Exception as exc:  # 邊界：一次工具呼叫，失敗回一句給模型，不讓 Hermes 記成錯
                logger.warning("bot 工具 %s 失敗 job=%s：%s: %s", name, found.job_id, type(exc).__name__, exc)
                record["outcome"], text = "error", _not_done(name, FAILED)
        record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        job.tool_calls.append(record)
        shown = args if job.log_queries and name != DOCUMENT_TOOL_NAME else sorted(args)
        logger.info("bot 工具 %s job=%s 結果=%s 等了=%.1f 秒 花了=%d ms 參數=%s", name, found.job_id, record["outcome"],
                    now - found.at, record["elapsed_ms"], shown)
        return text

    # ── 開關 ──
    async def start(self) -> bool:
        """開端點（背景跑，掛了 `supervise` 過一下再開）；沒設金鑰不開、已經開了不重開。回有沒有在跑。"""
        if not self.settings.tools_key:
            return False
        if self._task is not None:
            return True
        self._stopping = False
        self._task = supervise(self._serve, name="Hermes 的 bot 工具端點")
        return True

    async def _serve(self) -> None:
        config = uvicorn.Config(self.app(), host=self.settings.tools_host, port=self.settings.tools_port,
                                log_config=None, access_log=False, lifespan="on",
                                timeout_graceful_shutdown=_GRACEFUL_SECONDS)
        self._server, self._served = _QuietServer(config), asyncio.Event()
        try:
            await self._server.serve()
        except SystemExit:
            # 綁不到 port：uvicorn 自己叫 sys.exit。換成一般例外交給 supervise 過一下再試，不讓它結束整個 bot
            raise RuntimeError(f"工具端點起不來（{self.settings.tools_host}:{self.settings.tools_port}）") from None
        finally:
            self._served.set()
        if not self._stopping:
            raise RuntimeError("工具端點自己停了")
        await asyncio.Event().wait()      # 停機中：listener 已經關了，等 stop() 把這個 task 收掉

    async def stop(self) -> None:
        """停掉端點、放出 port（最多等 `_STOP_WAIT_SECONDS`）；沒開過就什麼都不做。"""
        self._accepting_calls = False
        self._stopping = True
        task, self._task = self._task, None
        if task is None:
            return
        if self._server is not None:
            self._server.should_exit = True
        if self._served is not None:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._served.wait(), timeout=_STOP_WAIT_SECONDS)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        logger.info("Hermes 的 bot 工具端點已停止")
