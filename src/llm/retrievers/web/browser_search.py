"""網搜的瀏覽器備援：SearXNG 查不到或壞了時，請無頭瀏覽器開搜尋引擎的結果頁，把頁面上的結果換成 `WebResult`。

架構定位：LLM 技術層（`llm/retrievers/web`），只依賴 aiohttp 與基礎層，不 import discord。上層：
`tools.search_with_fallback(browser=)`（search-mcp 的 `llm.mcp_server` 把 `search` 交進去，Hermes 與 bot 的請求都經過）、
search-mcp 的 HTTP 入口（`from_browser_net`）。下層：瀏覽器服務（Camofox）的 REST API，網址是設定裡固定的內部位址
（`BrowserSearchSettings.camofox_url`）。

介面：
- `await search(query, route, *, settings=None)` → `WebRetrievalOutcome` 或 None：`route` 是那次查詢的路由（`tools.ROUTE_KEYS`
  那四個鍵），照 `kind_of(route)` 的題目類型、`KIND_ENGINES` 的順序一個個引擎試，第一個有結果就回（`meta["source"]` 是
  `SOURCE`）；這層沒有結果（開關關著、這類題目不走、都停用、今天用完、時間用完、每個引擎都沒查到）回 None。不丟例外。
- `kind_of(route)`：這個路由走這一層的哪一類（一般、新聞），不走回 None。
- `status(settings=None)`：這個行程裡這一層的現況（開關、今天開了幾頁、每個引擎用了幾次、停用還剩幾秒與原因、
  整層用不了的原因），search-mcp 每次回 bot 的查詢都帶著。
- `ENGINES`（引擎表：一個引擎一筆 `Engine`，頁面上的選擇器在它的 `select`）、`KIND_ENGINES`（題目類型 → 用表上哪幾筆、
  照什麼順序）。
- `read_page(engine, page, *, now)` → `PageRead`：一頁取出的東西 → 結果與判定（`FOUND`／`BLOCKED`／`NOTHING`／
  `UNPARSED`／`FAILED`），純函式；`now` 拿來把「8 小時前」換成日期。
- `await camofox_open(url, script, settings)` → `OpenedPage`：開一頁、跑取出腳本、關分頁。`search` 經 `_open_page` 叫它，
  換別的瀏覽器時換這一步，引擎表、取出腳本與 `read_page` 照用。
- `from_browser_net(address)`：這個來源位址是不是瀏覽器那張網路上的容器（在 `SearchSettings.mcp_blocked_subnets` 的
  子網裡、又不是 `mcp_allowed_gateways` 放行的閘道位址）；`net_problem()`：這兩個設定對不上時回原因（讀不懂丟錯）。
- `reset()`：清掉這個行程記的狀態（測試用）。

規則：
- 開的網址只由程式照引擎表用查詢字組，不收別人給的網址。**要用這個瀏覽器開任意網頁（模型或群友給的網址）之前，
  必須先替瀏覽器服務設存取金鑰（`CAMOFOX_ACCESS_KEY`）**：現在沒設，任何連得到它的程式都叫得動它的控制介面，
  網頁裡的程式也有機會；只開搜尋引擎的結果頁時這個風險才壓得住。
- 瀏覽器服務的位址要是 search-mcp 會擋的來源才用（`_shield_problem`：在被擋的子網裡、又不是放行的閘道位址）：
  瀏覽器開的是外面的網頁，它連得進 search-mcp 的話，網頁裡的程式就叫得動 search-mcp 的工具。不是的話、或那兩個
  設定對不上（`net_problem`），整層不用、記 WARNING，原因放在 `status()` 的 `problem`。
- 節流都在這裡，呼叫端不用管：同時只開一頁（排隊）、任何兩次開頁隔 `min_gap_seconds`、同一個引擎隔
  `engine_gap_seconds`（都從上一頁做完算起）、每天整層與每個引擎各有上限（`utils.daily_quota`，開一頁算一次；
  新聞的引擎另一個較小的數字，早上固定那幾條新聞查詢全落到這層也用不完整層的額度）、開一頁有時限、
  一次查詢整層有時限。等不到就跳過那個引擎，不讓呼叫端多等。
- 停用各引擎各算各的：要求驗證或被擋（`BLOCKED`）停 `blocked_cooldown_seconds`；頁面開得了卻拆不出任何一筆
  （`UNPARSED`）連續 `unparsed_limit` 次當成對方改版，停 `layout_cooldown_seconds`。停用時記一行 WARNING；通知群主
  由 bot 看到 `status()` 的內容時發（這個行程沒有接通知）。瀏覽器服務連不上（`OpenerDown`）不算引擎的事：
  整層先停 `opener_retry_seconds`。
- 看時間、睡覺、今天是哪一天、開頁、解析瀏覽器服務的位址都經過可換的名字（`_clock`、`_sleep`、`_now`、`_wall`、
  `_open_page`、`_resolve`），測試換成假的，不會真的連出去。
- log 的 INFO、WARNING 不記查詢字與網址，只記引擎、筆數、耗時、判定；查詢字另記一行 DEBUG。

例外與決策：
- 引擎表每筆有四樣：結果頁網址怎麼組、在頁面裡跑的取出腳本、頁面上的連結怎麼還原成真正的網址、驗證頁的字樣。
  DuckDuckGo 用簡易頁面（`html.duckduckgo.com`，連結是 `duckduckgo.com/l/?uddg=<網址>`）；Bing 的連結是
  `bing.com/ck/a?…&u=a1<base64url 的網址>`；Bing 新聞、Brave 新聞的連結直接是新聞網站的網址。還原不了的那筆丟掉。
  結果頁上找不到真正網址的不放進表（連結是站內的代碼：Brave 的一般搜尋 `/go/v1#…`、Google `goto?url=…`）：
  沒有網址的結果模型不能引用、也不能接著讀。選擇器不寫會變的部分（Brave 的 class 後面那串 `svelte-…`）。
- 新聞的結果照日期新到舊排、沒日期的接在後面，路由指定了時間範圍就濾掉早於那段時間的（`search.newest_first`、
  `search.within`，跟 SearXNG 那路同一份規則）；頁面上的時間（「8 小時前」「5 hours ago」）用 `searxng.text_date` 換成
  日期，讀不懂的不給日期。濾完一則都不剩算那一頁沒有結果，換下一個引擎。
- 驗證頁與「沒有結果」的頁面沒有樣本（實測時三個引擎都沒遇到），這兩種是推定：驗證頁＝沒有任何結果區塊，加上
  回 403、429 或頁面開頭、標題、網址有常見字樣（`_CHALLENGE` 與各引擎的 `challenge`）；沒有結果＝頁面上有那個引擎
  表示查不到的區塊（`.no-results`、`.b_no`；兩個新聞頁不知道長怎樣，沒寫）。遇到真的再照樣本補。認不出是沒有結果的
  空頁會算成拆不出結果。
- 同一個查詢字 `cache_seconds` 內不重開頁面，「沒有結果」也記：模型常把查不到的字原樣再查一次，每次都開頁只會
  讓引擎更快要求驗證。
- 停用與次數只記在這個行程的記憶體，search-mcp 重啟就忘：重啟很少，寫檔換來的只是重啟後多試一次。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import re
import socket
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Awaitable, Callable, Optional
from urllib.parse import parse_qs, quote, urlsplit

import aiohttp

from sys_settings import switches
from sys_settings.search_settings import SEARCH_SETTINGS, BrowserSearchSettings
from sys_settings.time_settings import APP_TZ
from utils.daily_quota import DailyQuota
from utils.safe_fetch import public_url

from .search import newest_first, within
from .searxng import WebResult, WebRetrievalOutcome, merge_results, text_date

logger = logging.getLogger(__name__)

#: 這一層查到的結果在 `WebRetrievalOutcome.meta["source"]` 與呼叫紀錄 `fallback_source` 的值
SOURCE = "browser"
#: 一頁的判定
FOUND, BLOCKED, NOTHING, UNPARSED, FAILED = "found", "blocked", "nothing", "unparsed", "failed"
#: 停用的原因（`status()` 回的 `reason`）：要求驗證或被擋、可能改版
REASON_BLOCKED, REASON_LAYOUT = "blocked", "layout"

_TITLE_CHARS = 160
_SNIPPET_CHARS = 400
#: 一頁最多看幾個結果區塊、查詢字最多幾個字、瀏覽器服務一次回應最多幾個位元組：頁面內容是外面來的，先設上限
_MAX_ROWS = 30
_MAX_QUERY_CHARS = 200
_MAX_REPLY_BYTES = 512_000
#: 這幾種狀態碼加上沒有結果區塊＝被擋
_BLOCKED_STATUS = frozenset({403, 429})
#: 驗證頁常見的字樣（頁面開頭、標題、網址；只在沒有任何結果區塊時看）
_CHALLENGE = re.compile(
    r"captcha|unusual traffic|are you a (?:robot|human)|verify (?:that )?you(?:'re| are) (?:a )?human|not a robot|"
    r"access denied|too many requests|不是機器人|真人驗證|人機驗證|驗證您是|异常流量|異常流量", re.IGNORECASE)


class OpenerDown(Exception):
    """瀏覽器服務連不上（不是哪個引擎的事）。"""


class PageFailed(Exception):
    """這一頁沒開成或沒取成（逾時、瀏覽器服務回錯、回的東西讀不懂）：一時的，不算引擎擋人或改版。"""


@dataclass(frozen=True)
class OpenedPage:
    """開一頁的結果：`status` 是那一頁的 HTTP 狀態碼（不知道就 None）、`data` 是取出腳本回的物件、
    `navigated` 是頁面有沒有載入成功。"""

    status: Optional[int]
    data: Any
    navigated: bool = True


@dataclass(frozen=True)
class PageRead:
    verdict: str
    results: list[WebResult] = field(default_factory=list)


@dataclass(frozen=True)
class Selectors:
    """結果頁上取東西的 CSS 選擇器。取一段字的那幾個可以寫成 `選擇器@屬性`：取那個元素的屬性、不取它的字。"""

    #: 一個結果一個區塊
    rows: str
    #: 區塊裡的結果連結：取它的網址；沒給 `title` 時標題也用它的字
    link: str
    snippet: str = ""
    title: str = ""
    #: 區塊上標的時間（日期或「8 小時前」）
    date: str = ""
    #: 頁面表示查不到的區塊（整頁找，不在結果區塊裡）
    nothing: str = ""


@dataclass(frozen=True)
class Engine:
    """引擎表的一筆。"""

    #: 名稱：結果的 `engine` 欄、狀態與 log 用
    name: str
    #: 給人看的名字（狀態面板、通知）
    label: str
    #: 查詢字 → 結果頁網址
    page_url: Callable[[str, BrowserSearchSettings], str]
    #: 結果頁上的選擇器；在頁面裡跑的取出腳本照它組（`script`）
    select: Selectors
    #: 頁面上的連結 → 真正的網址；還原不了回 None
    link: Callable[[str], Optional[str]]
    #: 引擎自己的網域：指回這裡的連結不是結果
    hosts: tuple[str, ...]
    #: 這個引擎的驗證頁另外的字樣（共用的在 `_CHALLENGE`）
    challenge: Optional[re.Pattern[str]] = None
    #: 新聞的結果頁：結果照日期排、照路由的時間範圍濾，每天的上限用新聞的那個
    news: bool = False

    @property
    def script(self) -> str:
        """在結果頁裡跑的取出腳本。"""
        return _script(self.select)


def _pick(selector: str) -> str:
    """結果區塊裡取一段字的寫法：`選擇器` 取那個元素的字，`選擇器@屬性` 取它的屬性；沒給就是空字串。"""
    if not selector:
        return "''"
    css, _, name = selector.partition("@")
    node = f"row.querySelector({json.dumps(css)})"
    return f"attr({node}, {json.dumps(name)})" if name else f"text({node})"


def _script(select: Selectors) -> str:
    """取出腳本：每個結果區塊取連結的網址、標題（沒給選擇器就用連結的字）、摘要、時間，加上判定用的頁面網址、標題、
    開頭的字、有沒有「查不到」的區塊。回 JSON 字串；每段字在頁面裡就截短。"""
    found = f"!!document.querySelector({json.dumps(select.nothing)})" if select.nothing else "false"
    return (
        "(() => {\n"
        "  const text = (el) => (el ? (el.innerText || el.textContent || '').trim().slice(0, 600) : '');\n"
        "  const attr = (el, name) => (el ? (el.getAttribute(name) || '').trim().slice(0, 600) : '');\n"
        f"  const rows = [...document.querySelectorAll({json.dumps(select.rows)})].slice(0, {_MAX_ROWS}).map((row) => {{\n"
        f"    const a = row.querySelector({json.dumps(select.link)});\n"
        f"    return {{title: {_pick(select.title) if select.title else 'text(a)'}, "
        f"href: a && a.href ? String(a.href).slice(0, 2000) : '', "
        f"snippet: {_pick(select.snippet)}, date: {_pick(select.date)}}};\n"
        "  });\n"
        "  const body = document.body ? document.body.innerText || '' : '';\n"
        "  return JSON.stringify({url: location.href.slice(0, 500), title: (document.title || '').slice(0, 200), "
        f"text: body.slice(0, 600), rows, nothing: {found}}});\n"
        "})()"
    )


def _query_param(href: str, hosts: tuple[str, ...], path: str, name: str) -> Optional[str]:
    """`href` 是 `hosts` 上 `path` 那個轉址連結時回它的 `name` 參數（沒有回空字串）；不是那個連結回 None。"""
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    if not _host_in(parts.hostname or "", hosts) or parts.path.rstrip("/") != path.rstrip("/"):
        return None
    return (parse_qs(parts.query).get(name) or [""])[0]


def _ddg_link(href: str) -> Optional[str]:
    """DuckDuckGo 簡易頁面的連結是 `duckduckgo.com/l/?uddg=<網址>`（廣告是另一種站內連結，不收）。"""
    target = _query_param(href, ("duckduckgo.com",), "/l", "uddg")
    return href if target is None else target or None


def _bing_link(href: str) -> Optional[str]:
    """Bing 的連結是 `bing.com/ck/a?…&u=a1<base64url 的網址>`。"""
    packed = _query_param(href, ("bing.com",), "/ck/a", "u")
    if packed is None:
        return href
    if not packed.startswith("a1"):
        return None
    body = packed[2:]
    try:
        return base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)).decode("utf-8")
    except (binascii.Error, ValueError):
        return None


_BING_CHALLENGE = re.compile(r"/turing/captcha|請解決以下難題|solve the challenge", re.IGNORECASE)
#: 引擎表。要加引擎就加一筆，再排進 `KIND_ENGINES`
ENGINES: dict[str, Engine] = {
    engine.name: engine for engine in (
        Engine(
            name="duckduckgo", label="DuckDuckGo",
            page_url=lambda query, settings: (f"https://html.duckduckgo.com/html/?q={quote(query, safe='')}"
                                              f"&kl={quote(settings.ddg_region, safe='')}"),
            select=Selectors(rows=".result", link="a.result__a", snippet=".result__snippet", nothing=".no-results"),
            link=_ddg_link, hosts=("duckduckgo.com",),
            challenge=re.compile(r"bots use DuckDuckGo|anomaly", re.IGNORECASE),
        ),
        Engine(
            name="bing", label="Bing",
            page_url=lambda query, settings: (f"https://www.bing.com/search?q={quote(query, safe='')}"
                                              "&setlang=zh-Hant&cc=TW&mkt=zh-TW"),
            select=Selectors(rows="li.b_algo", link="h2 a", snippet=".b_caption p", date=".news_dt", nothing=".b_no"),
            link=_bing_link, hosts=("bing.com",),
            challenge=_BING_CHALLENGE,
        ),
        Engine(
            name="bing_news", label="Bing 新聞", news=True,
            page_url=lambda query, settings: (f"https://www.bing.com/news/search?q={quote(query, safe='')}"
                                              "&setlang=zh-Hant&cc=TW&mkt=zh-TW"),
            # 時間寫在來源那一行的 aria-label（「8 小時前」），畫面上的字少一個「前」
            select=Selectors(rows=".news-card", link="a.title", snippet=".snippet",
                             date=".source span[aria-label]@aria-label"),
            link=_bing_link, hosts=("bing.com",), challenge=_BING_CHALLENGE,
        ),
        Engine(
            name="brave_news", label="Brave 新聞", news=True,
            page_url=lambda query, settings: f"https://search.brave.com/news?q={quote(query, safe='')}",
            # 連結包著來源、時間與標題，標題另外取；時間在來源旁邊，沒有的那幾則在摘要下面
            select=Selectors(rows='[data-type="news"]', link=".result-content > a[href]", title=".title",
                             snippet=".description", date=".age-header .t-tertiary, .age-snippet"),
            link=lambda href: href, hosts=("brave.com",),
        ),
    )
}
#: 題目類型 → 用表上哪幾筆、照什麼順序試。沒列的類型不走這一層；要加類型就加一列，再讓 `kind_of` 認得它的路由
KIND_ENGINES: dict[str, tuple[str, ...]] = {
    "general": ("duckduckgo", "bing"),
    "news": ("bing_news", "brave_news"),
}


def kind_of(route: dict[str, Optional[str]]) -> Optional[str]:
    """這個路由在 SearXNG 查不到時走這一層的哪一類；不走回 None。一般搜尋＝沒指定分類、時間範圍、引擎；新聞＝分類是
    新聞、沒指定引擎（時間範圍照給，抓回來再濾）。指定了引擎的（天氣、匯率的專用引擎）與其他分類不走。"""
    if route.get("engines"):
        return None
    if route.get("categories") == "news":
        return "news"
    if not route.get("categories") and not route.get("time_range"):
        return "general"
    return None


def _host_in(host: str, hosts: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    return any(host == name or host.endswith("." + name) for name in hosts)


def _clean(value: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", value).strip()[:limit] if isinstance(value, str) else ""


def _dated(date_text: str, snippet: str, now: datetime) -> tuple[Optional[str], str]:
    """結果區塊上標的時間（「2024年9月12日」「8 小時前」「5 hours ago」）→（ISO 日期或 None, 拿掉開頭那段時間的摘要）。
    讀不懂的當成沒有日期。"""
    stamp = text_date(date_text, now) if date_text else None
    if stamp is not None and snippet.startswith(date_text):
        snippet = snippet[len(date_text):].lstrip(" ·")
    return stamp, snippet


def read_page(engine: Engine, page: OpenedPage, *, now: datetime) -> PageRead:
    """一頁取出的東西 → 結果與判定。有還原得出網址的結果就是 `FOUND`（同一頁只留一筆，順序照頁面）；一個結果區塊
    都沒有、又像驗證頁是 `BLOCKED`；頁面沒載入成功是 `FAILED`；頁面自己說查不到是 `NOTHING`；其餘（開得了卻拆不出
    任何一筆）是 `UNPARSED`。"""
    data = page.data if isinstance(page.data, dict) else {}
    rows = data.get("rows") if isinstance(data.get("rows"), list) else []
    found: list[WebResult] = []
    for row in rows[:_MAX_ROWS]:
        if not isinstance(row, dict):
            continue
        title = _clean(row.get("title"), _TITLE_CHARS)
        url = engine.link(row["href"]) if isinstance(row.get("href"), str) and row["href"] else None
        if not title or not url or not public_url(url) or _host_in(urlsplit(url).hostname or "", engine.hosts):
            continue
        published, snippet = _dated(_clean(row.get("date"), 40), _clean(row.get("snippet"), _SNIPPET_CHARS), now)
        found.append(WebResult(title=title, url=url, snippet=snippet, engine=engine.name, published_date=published))
    results = merge_results(found)
    if results:
        return PageRead(FOUND, results)
    if not rows and (page.status in _BLOCKED_STATUS or _challenged(engine, data)):
        return PageRead(BLOCKED)
    if not page.navigated or (page.status is not None and page.status >= 500):
        return PageRead(FAILED)
    if data.get("nothing") is True and not rows:
        return PageRead(NOTHING)
    return PageRead(UNPARSED)


def _challenged(engine: Engine, data: dict[str, Any]) -> bool:
    seen = " ".join(_clean(data.get(name), 700) for name in ("title", "text", "url"))
    return bool(_CHALLENGE.search(seen) or (engine.challenge is not None and engine.challenge.search(seen)))


def _ip(address: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """位址（IPv6 包著的 IPv4 換回 IPv4）；讀不懂丟 ValueError。"""
    ip = ipaddress.ip_address(address)
    return ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None else ip


def _blocked_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    return [ipaddress.ip_network(subnet, strict=False) for subnet in SEARCH_SETTINGS.mcp_blocked_subnets]


def _in_blocked_subnet(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return any(ip.version == network.version and ip in network for network in _blocked_networks())


def net_problem() -> Optional[str]:
    """被擋的子網（`mcp_blocked_subnets`）與放行的閘道位址（`mcp_allowed_gateways`）這兩個設定對不對得上：對得上回
    None；放行的位址不在任何一段被擋的子網裡（多半是 compose 那邊改了子網或閘道、這邊沒跟著改）回原因。設定讀不懂
    丟 ValueError。"""
    _blocked_networks()       # 沒有放行任何位址時下面那行不會去讀子網：先讀一次，讀不懂在這裡就丟
    outside = [address for address in SEARCH_SETTINGS.mcp_allowed_gateways if not _in_blocked_subnet(_ip(address))]
    if outside:
        return (f"放行的閘道位址 {'、'.join(outside)} 不在被擋的子網裡（SearchSettings 的 mcp_allowed_gateways 與 "
                "mcp_blocked_subnets 對不上，兩個都要跟 docker-compose 的 browser-net 一樣）")
    return None


def from_browser_net(address: str) -> bool:
    """這個來源位址是不是瀏覽器那張網路上的容器：在被擋的子網裡、又不是放行的閘道位址（主機經發佈的 port 連進來時
    容器看到的來源）。位址或設定讀不懂丟 ValueError。"""
    ip = _ip(address)
    return _in_blocked_subnet(ip) and ip not in {_ip(gateway) for gateway in SEARCH_SETTINGS.mcp_allowed_gateways}


# ── 瀏覽器服務（Camofox）──

async def _camofox_call(session: aiohttp.ClientSession, method: str, url: str, body: dict[str, Any], *,
                        timeout: float) -> dict[str, Any]:
    """打瀏覽器服務一次，回 JSON 物件。連不上丟 `OpenerDown`；逾時、回錯、太大、不是 JSON 物件丟 `PageFailed`。"""
    try:
        async with session.request(method, url, json=body, allow_redirects=False,
                                   timeout=aiohttp.ClientTimeout(total=timeout)) as response:
            if response.status >= 400:
                raise PageFailed(f"http_{response.status}")
            raw = b""
            async for chunk in response.content.iter_chunked(65536):
                raw += chunk
                if len(raw) > _MAX_REPLY_BYTES:
                    raise PageFailed("too_big")
    except aiohttp.ClientConnectorError as exc:
        raise OpenerDown(type(exc).__name__) from exc
    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
        raise PageFailed(type(exc).__name__) from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        raise PageFailed("not_json") from exc
    if not isinstance(data, dict):
        raise PageFailed("not_json")
    return data


def _evaluated(reply: dict[str, Any]) -> dict[str, Any]:
    """取出腳本的回應（`{ok, result}`，`result` 是腳本回的 JSON 字串）→ 物件。"""
    result = reply.get("result")
    if reply.get("ok") is False or not isinstance(result, str):
        raise PageFailed("evaluate_failed")
    try:
        data = json.loads(result)
    except ValueError as exc:
        raise PageFailed("evaluate_failed") from exc
    if not isinstance(data, dict):
        raise PageFailed("evaluate_failed")
    return data


async def camofox_open(url: str, script: str, settings: BrowserSearchSettings) -> OpenedPage:
    """請瀏覽器服務開一頁、在頁面裡跑取出腳本、關掉分頁。頁面開了之後每 `poll_seconds` 取一次，有結果區塊或頁面說
    查不到就停，最多等 `settle_seconds`。分頁不論成敗都關（被取消時也關）。"""
    base = settings.camofox_url.rstrip("/")
    user = settings.camofox_user
    async with aiohttp.ClientSession() as session:
        tab = await _camofox_call(session, "POST", f"{base}/tabs", {"userId": user, "sessionKey": "search", "url": url},
                                  timeout=settings.open_timeout_seconds)
        tab_id = tab.get("tabId")
        if not isinstance(tab_id, str) or not tab_id:
            raise PageFailed("no_tab")
        tab_url = f"{base}/tabs/{quote(tab_id, safe='')}"
        try:
            started = _clock()
            while True:
                data = _evaluated(await _camofox_call(session, "POST", f"{tab_url}/evaluate",
                                                      {"userId": user, "expression": script},
                                                      timeout=settings.open_timeout_seconds))
                if data.get("rows") or data.get("nothing") or _clock() - started >= settings.settle_seconds:
                    break
                await _sleep(settings.poll_seconds)
        finally:
            try:
                await _camofox_call(session, "DELETE", tab_url, {"userId": user}, timeout=5.0)
            except (OpenerDown, PageFailed) as exc:
                logger.debug("瀏覽器備援：分頁沒關成（%s）", exc)
    status = tab.get("httpStatus")
    return OpenedPage(status=status if isinstance(status, int) and not isinstance(status, bool) else None, data=data,
                      navigated=tab.get("navigationOk") is not False)


async def _resolve_host(host: str) -> list[str]:
    infos = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return sorted({str(info[4][0]) for info in infos})


# ── 可換的名字（測試換成假的）──

#: 開一頁、跑取出腳本、回結果的那一步
PageOpener = Callable[[str, str, BrowserSearchSettings], Awaitable[OpenedPage]]
_open_page: PageOpener = camofox_open
#: 瀏覽器服務的主機名稱 → 位址
_resolve: Callable[[str], Awaitable[list[str]]] = _resolve_host
#: 算間隔、時限、停用到什麼時候
_clock = time.monotonic
_sleep = asyncio.sleep
#: 停用的時刻（給 bot 認是不是同一次停用、顯示用）
_wall = time.time


def _now() -> datetime:
    """每天的次數算哪一天。"""
    return datetime.now(APP_TZ)


# ── 這個行程記的狀態 ──

@dataclass
class _EngineState:
    quota: DailyQuota
    #: 停用到的時刻（`_clock()`）、原因、停用的那一刻（`_wall()`）
    disabled_until: float = 0.0
    reason: str = ""
    since: float = 0.0
    #: 連續幾次拆不出結果
    unparsed: int = 0
    #: 上一頁做完的時刻
    last_done: float = float("-inf")


_states: dict[str, _EngineState] = {}
_total = DailyQuota(0)
_last_done = float("-inf")
#: 整層先不用到什麼時候（瀏覽器服務連不上、位址不在被擋的子網裡）與原因
_down_until = 0.0
_down_reason = ""
#: （題目類型, 時間範圍, 查詢字）→（到期的時刻, 結果或 None）
_recent: dict[tuple[str, str, str], tuple[float, Optional[WebRetrievalOutcome]]] = {}
_RECENT_MAX = 200
_gate: Optional[asyncio.Lock] = None


def reset() -> None:
    """清掉停用、次數、間隔、快取（測試用；正式環境靠重啟 search-mcp）。"""
    global _last_done, _down_until, _down_reason, _gate
    _states.clear()
    _total.reset()
    _recent.clear()
    _last_done, _down_until, _down_reason, _gate = float("-inf"), 0.0, "", None


def _state(name: str) -> _EngineState:
    if name not in _states:
        _states[name] = _EngineState(quota=DailyQuota(0))
    return _states[name]


def status(settings: Optional[BrowserSearchSettings] = None) -> dict[str, Any]:
    """這一層現在的樣子：`mode`（開關）、`used`／`limit`（今天整層開了幾頁）、`problem`（整層先不用的原因，沒有是空字串）、
    `engines`（引擎 → `label`、`used`、`limit`、`disabled_for` 停用還剩幾秒、`reason`、`since` 停用的時刻）。"""
    settings = settings or BrowserSearchSettings()
    today, now = _now(), _clock()
    engines: dict[str, dict[str, Any]] = {}
    for name, engine in ENGINES.items():
        state = _state(name)
        left = max(0.0, state.disabled_until - now)
        engines[name] = {"label": engine.label, "used": state.quota.used(today), "limit": _engine_limit(engine, settings),
                         "disabled_for": round(left, 1), "reason": state.reason if left > 0 else "",
                         "since": state.since if left > 0 else 0.0}
    return {"mode": switches.current().web_browser_fallback_mode, "used": _total.used(today),
            "limit": settings.daily_limit, "problem": _down_reason if now < _down_until else "", "engines": engines}


def _engine_limit(engine: Engine, settings: BrowserSearchSettings) -> int:
    return settings.news_engine_daily_limit if engine.news else settings.engine_daily_limit


async def _shield_problem(settings: BrowserSearchSettings) -> Optional[str]:
    """瀏覽器服務的每個位址是不是都是 search-mcp 會擋的來源（在被擋的子網裡、又不是放行的閘道位址）：是回 None，
    不是、或那兩個設定本身對不上、讀不懂回原因。解析不到位址丟 `OpenerDown`。"""
    host = urlsplit(settings.camofox_url).hostname or ""
    try:
        addresses = await _resolve(host)
    except OSError as exc:
        raise OpenerDown(type(exc).__name__) from exc
    if not addresses:
        raise OpenerDown("no_address")
    try:
        problem = net_problem()
        outside = [address for address in addresses if not from_browser_net(address)]
    except ValueError:
        return "SearchSettings 的 mcp_blocked_subnets、mcp_allowed_gateways 或瀏覽器服務的位址讀不懂"
    if problem:
        return problem
    if outside:
        return (f"瀏覽器服務的位址 {'、'.join(outside)} 不是 search-mcp 會擋的來源（要在 SearchSettings.mcp_blocked_subnets "
                "的子網裡、又不是 mcp_allowed_gateways 放行的閘道位址）")
    return None


def _stop_layer(reason: str, settings: BrowserSearchSettings) -> None:
    global _down_until, _down_reason
    _down_until, _down_reason = _clock() + settings.opener_retry_seconds, reason
    logger.warning("瀏覽器備援先不用（%d 秒內不再試）：%s", settings.opener_retry_seconds, reason)


def _disable(engine: Engine, state: _EngineState, reason: str, seconds: float) -> None:
    state.disabled_until, state.reason, state.since, state.unparsed = _clock() + seconds, reason, _wall(), 0
    logger.warning("瀏覽器備援：%s %s，停用 %d 分鐘", engine.label,
                   "要求驗證或擋下了查詢" if reason == REASON_BLOCKED else "的結果頁連續拆不出任何一筆（可能改版）",
                   seconds // 60)


def _remember(key: tuple[str, str, str], outcome: Optional[WebRetrievalOutcome], settings: BrowserSearchSettings) -> None:
    now = _clock()
    for old in [name for name, (expires, _kept) in _recent.items() if expires <= now]:
        del _recent[old]
    while len(_recent) >= _RECENT_MAX:
        del _recent[next(iter(_recent))]
    _recent[key] = (now + settings.cache_seconds, outcome)


def _recalled(key: tuple[str, str, str]) -> tuple[bool, Optional[WebRetrievalOutcome]]:
    kept = _recent.get(key)
    if kept is None or kept[0] <= _clock():
        return False, None
    outcome = kept[1]
    return True, None if outcome is None else replace(outcome, meta={**outcome.meta, "cached": True})


async def search(query: str, route: dict[str, Optional[str]], *,
                 settings: Optional[BrowserSearchSettings] = None) -> Optional[WebRetrievalOutcome]:
    """SearXNG 查不到或壞了之後的瀏覽器備援：照路由的題目類型（`kind_of`）、`KIND_ENGINES` 的順序試，第一個有結果就回；
    這層沒有結果回 None。"""
    global _gate
    settings = settings or BrowserSearchSettings()
    query = " ".join(query.split())[:_MAX_QUERY_CHARS]
    kind = kind_of(route)
    names = KIND_ENGINES.get(kind or "", ())
    if not names or not query or switches.current().web_browser_fallback_mode != "on":
        return None
    time_range = route.get("time_range") or ""
    deadline = _clock() + settings.total_seconds
    if _gate is None:
        _gate = asyncio.Lock()
    async with _gate:
        key = (kind or "", time_range, query.lower())
        hit, kept = _recalled(key)
        if hit:
            return kept
        # 排隊排到時間用完、整層還在先不用的那段時間：不開頁
        if _clock() >= deadline or _clock() < _down_until:
            return None
        try:
            problem = await _shield_problem(settings)
            if problem:
                _stop_layer(problem, settings)
                return None
            opened, outcome = await _try_engines(query, names, time_range, settings, deadline)
        except OpenerDown as exc:
            _stop_layer(f"瀏覽器服務連不上（{exc}）", settings)
            return None
        if opened:
            _remember(key, outcome, settings)
        return outcome


async def _try_engines(query: str, names: tuple[str, ...], time_range: str, settings: BrowserSearchSettings,
                       deadline: float) -> tuple[bool, Optional[WebRetrievalOutcome]]:
    """照順序一個個引擎開頁，回（有沒有開過頁, 結果或 None）。停用的、今天用完的、等間隔會等過頭的引擎跳過。"""
    global _last_done
    opened = False
    for name in names:
        engine, state = ENGINES[name], _state(name)
        today = _now()
        limit = _engine_limit(engine, settings)
        if state.disabled_until > _clock():
            continue
        if _total.remaining(today, settings.daily_limit) <= 0:
            break
        if state.quota.remaining(today, limit) <= 0:
            continue
        wait = max(_last_done + settings.min_gap_seconds, state.last_done + settings.engine_gap_seconds) - _clock()
        if _clock() + max(wait, 0.0) >= deadline:
            continue
        if wait > 0:
            await _sleep(wait)
        _total.take(today, settings.daily_limit)
        state.quota.take(today, limit)
        opened = True
        started = _clock()
        try:
            page = await asyncio.wait_for(_open_page(engine.page_url(query, settings), engine.script, settings),
                                          timeout=max(0.001, min(settings.open_timeout_seconds, deadline - started)))
            read = read_page(engine, page, now=today)
            if read.verdict == FOUND and engine.news:
                # 新聞：早於路由那段時間的濾掉、照日期新到舊排；濾完不剩＝這一頁沒有要的新聞
                kept = newest_first(within(read.results, time_range or None, today))
                read = PageRead(FOUND, kept) if kept else PageRead(NOTHING)
        except (PageFailed, asyncio.TimeoutError) as exc:
            read = PageRead(FAILED)
            logger.info("瀏覽器備援 engine=%s 這一頁沒取成：%s", name, str(exc) or type(exc).__name__)
        finally:
            _last_done = state.last_done = _clock()
        logger.info("瀏覽器備援 engine=%s 判定=%s 結果=%d（%.1f 秒）", name, read.verdict, len(read.results),
                    _clock() - started)
        logger.debug("瀏覽器備援 engine=%s query=%r", name, query[:80])
        if read.verdict == FOUND:
            state.unparsed = 0
            results = read.results[:settings.max_results]
            return True, WebRetrievalOutcome(results=results, answers=[], meta={
                "error": None, "source": SOURCE, "engine": name, "result_count": len(results)})
        if read.verdict == BLOCKED:
            _disable(engine, state, REASON_BLOCKED, settings.blocked_cooldown_seconds)
        elif read.verdict == NOTHING:
            state.unparsed = 0
        elif read.verdict == UNPARSED:
            state.unparsed += 1
            if state.unparsed >= settings.unparsed_limit:
                _disable(engine, state, REASON_LAYOUT, settings.layout_cooldown_seconds)
    return opened, None
