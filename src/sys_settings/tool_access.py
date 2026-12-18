"""工具類別與授權：模型叫得到的每個工具屬於哪一類（工具表，寫在這裡），各功能給各種對象哪幾類、哪幾個例外不給
（授權表 `settings/tool_access.json`，手改、下一次用到就生效）。

架構定位：基礎層（`sys_settings`），依賴 `sys_settings.paths`、`sys_settings.search_settings`（search-mcp 的工具名）、
  `utils.hot_files`（熱讀）。上層：/askai 與乾爹串的工具組（`commands.llm_commands` 的 `askai_tools`、`hermes_tool_plan`）、
  插話的查詢（`llm.ambient.ambient_search`）、情報客戶端（`llm.retrievers.intel`）、Claude 轉送端點（`services.llm_proxy`）、
  交辦研究與夜間工作（`llm.sponsor.research`、`llm.ambient.ambient_knowledge`）。下層：無。

介面：
- `TOOLS`（工具名 → `Tool`）：工具表。`Tool.name` 是授權表、search-mcp 與 bot 工具端點用的名字；`category` 是類別；
  `label` 給人看；`server` 是 Hermes 設定裡提供它的 MCP 條目；`local` 是 bot 自己的工具輪（本地模型）裡它叫什麼，
  空的＝本地模型沒有這個工具。
- `CATEGORIES`、`AUDIENCES`、`FEATURES`：類別、對象、功能的名字。
- `audience(owner=, sponsor=)`：發問的人算哪一種對象（是不是群主、乾爹由呼叫端判斷好交進來）。
- `allowed_tools(feature, audience)` → 這個功能給這種對象的工具名（`frozenset`）。
- `wire_name(name)`／`wire_names(names)`／`all_wire_names()`：Hermes 叫 Claude 時帶的工具名（`mcp__<條目>__<工具>`）。
- `local_names(names)`：bot 自己的工具輪裡這幾個工具的名字。
- `table_problem()` → `TableProblem`／None：授權表現在有沒有問題（找不到、寫壞了、缺了某個功能的列），給狀態面板；
  只讀本機的檔（熱讀，沒改就是快取）。

規則：
- 功能自己的開關照舊各自一個：最後拿到的工具＝這裡給的 ∩ 開關開著的，交集由呼叫端做。這裡給了、功能本身沒做的工具
  （例：插話沒有讀圖）不會出現。
- 對象：某個功能沒寫這個對象的那列時，照下一個更大的找（owner → sponsor → everyone）；system（夜間工作）不往下找。
  都沒寫＝不給工具。
- 授權表寫壞了（不是 JSON、功能／對象／類別／工具名不認得、格式不對）整份不收：記 warning、沿用上一次讀到的好內容；
  bot 剛啟動就讀不到時一律不給工具（權限表寧可少給）。這兩種、檔案不見、缺了某個功能的列，狀態面板的「設定」那一項
  照 `table_problem()` 標燈：一律不給的紅（一個功能的列都沒有也算），沿用上一次與缺列的黃（缺列可能是故意的，要關掉
  一個功能寫空的 categories）。
- 加工具：在 `TOOLS` 登記類別（測試擋漏登記），再到授權表給要用的功能。
- 共同規則跟著類別走：出網（network）的查詢字與網址送出前先過群友名字檢查；外部付費模型（paid_model）要 `claude_mode`
  開著、花費記在叫它的人、Claude 用不了就直接回做不了（不退回別的做法）。

例外與決策：
- Claude 網搜備援不是模型叫的工具，不在工具表：它是網路搜尋（出網）在 SearXNG 壞掉時的內部做法，照舊由開關
  `claude_web_fallback_mode` 管；它會花外部模型的錢，帳記在叫網路搜尋的那一題。
- Claude 做檔（`make_document`）是模型叫的工具，在工具表（外部付費模型）：模型決定要不要叫、交什麼內容，誰能用要照
  授權表給；另外有自己的開關 `claude_document_mode`。
- 工具表放程式、授權表放設定檔：工具屬於哪一類跟著程式改（新工具本來就要寫程式），誰能用哪些是群主隨時會調的。
- Hermes 那邊的工具名照工具表的 `server` 組：bot 的設定（`HermesSettings.search_mcp_server`、`tools_mcp_servers`）與
  Hermes 對話 profile 的設定檔要用同樣的條目名稱（測試核對）。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from types import MappingProxyType
from typing import Iterable, Mapping, Optional

from sys_settings.paths import SETTINGS_DIR
from sys_settings.search_settings import INTERNET_SEARCH_TOOL, READ_WEBPAGE_TOOL
from utils import hot_files

logger = logging.getLogger(__name__)

TOOL_ACCESS_PATH = SETTINGS_DIR / "tool_access.json"

#: 本機（只查 bot 自己的資料）、出網（查詢字或網址送到外面）、外部付費模型（花 Claude 的錢）
CATEGORIES = ("local", "network", "paid_model")
#: 群主、乾爹、所有人、沒有發問的人（夜間工作）
AUDIENCES = ("owner", "sponsor", "everyone", "system")
#: 插話、本地 /askai、/askai 高階、乾爹串、交辦研究、夜間工作
FEATURES = ("ambient", "askai", "askai_premium", "sponsor_chat", "research", "nightly")
#: 某個對象沒寫那列時往下找的順序
_FALLBACK = MappingProxyType({
    "owner": ("owner", "sponsor", "everyone"),
    "sponsor": ("sponsor", "everyone"),
    "everyone": ("everyone",),
    "system": ("system",),
})


@dataclass(frozen=True)
class Tool:
    name: str
    category: str
    label: str
    #: Hermes 設定裡提供它的 MCP 條目
    server: str
    #: bot 自己的工具輪（本地模型）裡它叫什麼；空的＝本地模型沒有這個工具
    local: tuple[str, ...] = ()


#: 工具表。Hermes 設定裡 search-mcp 的條目叫 intel，bot 工具端點的三個條目叫 bot_chat、bot_images、bot_docs
TOOLS: Mapping[str, Tool] = MappingProxyType({tool.name: tool for tool in (
    Tool("search", "local", "遊戲情報搜尋", "intel", ("search",)),
    Tool("fetch", "local", "讀全文", "intel", ("fetch",)),
    Tool("chat_search", "local", "聊天紀錄搜尋", "bot_chat", ("chat_search",)),
    # 本地模型有讀字模型時改給「看原圖分段」，同一個工具的另一種做法
    Tool("read_images", "local", "讀圖", "bot_images", ("read_images", "view_original_images")),
    # 宣告給模型的只有 Hermes；本地模型看到的是 bot 宣告的 web_search（輪數、額度、名字檢查在 bot），去查那一步也叫它
    Tool(INTERNET_SEARCH_TOOL, "network", "網路搜尋", "intel", ("web_search",)),
    Tool(READ_WEBPAGE_TOOL, "network", "讀網頁", "intel"),
    # 收單就回、檔在 bot 背景做（services.claude_documents）；本地模型沒有
    Tool("make_document", "paid_model", "Claude 做檔", "bot_docs"),
)})


@dataclass(frozen=True)
class _Grant:
    categories: frozenset[str]
    excluded: frozenset[str]

    def tools(self) -> frozenset[str]:
        return frozenset(name for name, tool in TOOLS.items()
                         if tool.category in self.categories and name not in self.excluded)


def _names(value, *, field: str, known: Iterable[str], where: str) -> frozenset[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f"{where} 的 {field} 要是字串的清單")
    unknown = sorted(set(value) - set(known))
    if unknown:
        raise ValueError(f"{where} 的 {field} 有不認得的名字 {unknown}")
    return frozenset(value)


def _parse(raw: str) -> dict[str, dict[str, _Grant]]:
    """整份檢查，有一處不對就整份不收（丟 ValueError，熱讀沿用上一次的好內容）。`_` 開頭的 key 是說明。"""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("最外層要是 JSON 物件")
    table: dict[str, dict[str, _Grant]] = {}
    for feature, rows in data.items():
        if feature.startswith("_"):
            continue
        if feature not in FEATURES:
            raise ValueError(f"不認得的功能 {feature!r}（可以填 {'、'.join(FEATURES)}）")
        if not isinstance(rows, dict):
            raise ValueError(f"{feature} 要是物件（對象 → 那一列）")
        grants: dict[str, _Grant] = {}
        for who, row in rows.items():
            if who.startswith("_"):
                continue
            if who not in AUDIENCES:
                raise ValueError(f"{feature} 有不認得的對象 {who!r}（可以填 {'、'.join(AUDIENCES)}）")
            where = f"{feature}.{who}"
            if not isinstance(row, dict):
                raise ValueError(f"{where} 要是物件（categories、except）")
            extra = sorted(key for key in row if not key.startswith("_") and key not in ("categories", "except"))
            if extra or "categories" not in row:
                raise ValueError(f"{where} 只能有 categories（必填）與 except，收到 {extra or '沒有 categories'}")
            grants[who] = _Grant(_names(row["categories"], field="categories", known=CATEGORIES, where=where),
                                 _names(row.get("except", []), field="except", known=TOOLS, where=where))
        table[feature] = grants
    return table


#: 上一次記過「寫壞了」的檔案修改時間：同一份壞檔只記一次（每次用到都會重讀壞檔）
_reported_mtime: Optional[int] = None
#: 檔案不見記過了沒（檔案回來就重置）
_missing_warned = False


def _on_error(exc: Exception) -> None:
    global _reported_mtime
    try:
        mtime = TOOL_ACCESS_PATH.stat().st_mtime_ns
    except OSError:
        mtime = None
    if mtime is not None and mtime == _reported_mtime:
        return
    _reported_mtime = mtime
    logger.warning("工具授權表寫壞了（%s），沿用上一次讀到的內容（bot 啟動後還沒讀成功過就一律不給工具）：%s",
                   exc, TOOL_ACCESS_PATH)


def _read() -> tuple[Optional[dict[str, dict[str, _Grant]]], Optional[str]]:
    """讀一次授權表，回（正在用的內容, 這次讀檔的錯誤）。內容是 None＝一律不給（檔案不見、或還沒讀成功過）；
    有內容又有錯誤＝檔案寫壞了、內容是上一次讀到的好內容。"""
    global _missing_warned
    errors: list[Exception] = []

    def on_error(exc: Exception) -> None:
        errors.append(exc)
        _on_error(exc)

    value = hot_files.read_parsed(TOOL_ACCESS_PATH, parse=_parse, label="工具授權表", missing_ok=True,
                                  on_error=on_error)
    if value is not None:
        _missing_warned = False
    elif not TOOL_ACCESS_PATH.exists() and not _missing_warned:
        _missing_warned = True
        logger.warning("找不到工具授權表，一律不給工具：%s", TOOL_ACCESS_PATH)
    return value, (str(errors[-1]) if errors else None)


def _table() -> dict[str, dict[str, _Grant]]:
    value, _error = _read()
    return value if value is not None else {}


@dataclass(frozen=True)
class TableProblem:
    """授權表的問題：`text` 給群主看（哪個問題、影響什麼）；`denies_all`＝現在每個功能都拿不到工具。"""

    text: str
    denies_all: bool


def table_problem() -> Optional[TableProblem]:
    """授權表現在的問題，沒問題回 None。照檔案現在的樣子讀（熱讀：沒改就是快取），只讀不寫。"""
    value, error = _read()
    where = "settings/tool_access.json"
    if value is None:
        if error is None:
            return TableProblem(f"找不到工具授權表（{where}）：每個功能都一律不給工具", denies_all=True)
        return TableProblem(f"工具授權表寫壞了、bot 啟動後還沒讀成功過：每個功能都一律不給工具（{error}）", denies_all=True)
    notes = []
    if error is not None:
        notes.append(f"工具授權表寫壞了，沿用上一次讀到的內容（{error}）")
    missing = [feature for feature in FEATURES if not value.get(feature)]
    if len(missing) == len(FEATURES):
        # 讀得進來卻一列都沒有（例如被存成 `{}`）：跟找不到一樣，每個功能都拿不到工具
        notes.append(f"工具授權表裡一個功能的列都沒有（{where}）：每個功能都一律不給工具")
        return TableProblem("；".join(notes), denies_all=True)
    if missing:
        notes.append(f"工具授權表沒有 {'、'.join(missing)} 的列：這幾個功能一律不給工具"
                     "（故意關掉的話寫一列空的 categories，這裡就不會報）")
    return TableProblem("；".join(notes), denies_all=False) if notes else None


def audience(*, owner: bool, sponsor: bool) -> str:
    """發問的人算哪一種對象：群主、乾爹、所有人。群主也算乾爹，授權表沒寫群主那列時照乾爹。"""
    if owner:
        return "owner"
    return "sponsor" if sponsor else "everyone"


def allowed_tools(feature: str, audience: str) -> frozenset[str]:
    """授權表給這個功能、這種對象的工具名（沒寫那列照下一個更大的對象找；都沒寫是空的）。名字寫錯是程式的錯，丟 ValueError。"""
    if feature not in FEATURES:
        raise ValueError(f"不認得的功能 {feature!r}")
    if audience not in _FALLBACK:
        raise ValueError(f"不認得的對象 {audience!r}")
    rows = _table().get(feature, {})
    for who in _FALLBACK[audience]:
        if who in rows:
            return rows[who].tools()
    return frozenset()


def wire_name(name: str) -> Optional[str]:
    """Hermes 叫 Claude 時這個工具帶的名字；不在工具表的回 None。"""
    tool = TOOLS.get(name)
    return f"mcp__{tool.server}__{tool.name}" if tool is not None else None


def wire_names(names: Iterable[str]) -> frozenset[str]:
    """這幾個工具在 Hermes 那邊的名字（不在工具表的略過）。"""
    return frozenset(wired for wired in map(wire_name, names) if wired)


def all_wire_names() -> frozenset[str]:
    """工具表上每個工具在 Hermes 那邊的名字：不在裡面的（記憶、技能這類 Hermes 內建的、別的 MCP 條目的）都不是我們的工具。"""
    return wire_names(TOOLS)


def local_names(names: Iterable[str]) -> frozenset[str]:
    """這幾個工具在 bot 自己的工具輪裡的名字（不在工具表的略過）。"""
    return frozenset(local for name in names if name in TOOLS for local in TOOLS[name].local)
