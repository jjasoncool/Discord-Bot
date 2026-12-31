"""跨模組共用慣例的守衛：同一件事只有一個來源（`RULES`），收斂過的寫法不會再各寫一份。

守的底線：
  - `RULES` 每條掃整個原始碼、不列舉模組，之後新增的檔也擋；新增共用元件時在 `RULES` 加一條
  - 啟動 gate 會跑這個檔，誤判會讓 bot 起不來，所以偵測器寧可漏判
  - 公告時區 `SERVER_TZ` 與本機時區 `APP_TZ` 同值也不可合併：本機時區一改，活動時間整批偏移、活動指紋全部失配
  - 每個 Postgres 存放的表都建在分區裡，不寫分區會落到 public
  - 訊息事件的入口沒先問是不是乾爹串就紅：乾爹串的內容不存、不外送

同檔另有偵測器本身抓與不抓的寫法、用到沒定義的全大寫常數、共用元件本身的行為幾組。
"""

import ast
import textwrap
import tempfile
import builtins
import functools
import os
import re
import sys
import tokenize
import unittest
import warnings
from unittest import mock
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from sys_settings.pgvector_settings import HYBRID_RETRIEVAL_SETTINGS as H  # noqa: E402
from settings import channel_registry as _channel_registry  # noqa: E402
from sys_settings import tool_access as _tool_access  # noqa: E402


class Rule:
    """一條「這件事只能有一個來源」的規則。

    偵測方式二選一：
      - `pattern`：逐行 regex（遮掉註解與一般字串後比對；f-string 的固定部分看得到）。形狀單純的用這個就夠。
      - `finder`：吃檔案路徑、回傳行號 list。**會被 import 別名或寫法變形繞過的
        用這個走 AST**——見 `_find_hardcoded_utc_offsets`。
    """

    def __init__(
        self,
        name: str,
        canonical: str,
        allowed: set[str],
        *,
        pattern: str | None = None,
        finder=None,
    ):
        assert (pattern is None) != (finder is None), (
            f"規則「{name}」只能有一種偵測方式（pattern 或 finder）"
        )
        self.name = name
        self.pattern = re.compile(pattern) if pattern is not None else None
        self.finder = finder
        self.canonical = canonical
        #: 合法的例外。scraper 是獨立容器（掛載 ./src/scraper → /app），
        #: 根目錄看不到 sys_settings，只能自己保留一份。以 `/` 結尾的是整個資料夾。
        self.allowed = allowed

    def allows(self, rel: str) -> bool:
        return rel in self.allowed or any(
            a.endswith("/") and rel.startswith(a) for a in self.allowed
        )


def _channel_binding_keys() -> set[str]:
    """config.json 裡頻道綁定的 key：登記表上的每一個（選頻道類的 config_key、清單類的 list_key），加 Telegram 路由那張表。"""
    keys = {s.config_key for s in _channel_registry.all_settings() if s.config_key}
    keys |= {s.list_key for s in _channel_registry.all_settings() if s.list_key}
    return keys | {"telegram_channel_routes"}


def _find_channel_binding_writes(path: Path) -> list[int]:
    """直接改 config.json 裡頻道綁定的地方：`cfg["x_channel_id"] = …`、`cfg.pop("x_channel_id")`、
    `cfg.__setitem__("x_channel_id", …)`。寫入點只有 `channel_registry.apply`／`unbind`／登記的 `apply_input`（面板與 /server_manager 都走它），
    別處自己寫會繞過綁定後動作（自動發面板、建身分組）。"""
    keys = _channel_binding_keys()

    def is_key(node) -> bool:
        return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in keys

    hits: list[int] = []
    for node in _nodes(_parse(path)):
        if isinstance(node, (ast.Assign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Subscript) and is_key(t.slice) for t in targets):
                hits.append(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
              and node.func.attr in ("pop", "__setitem__", "setdefault") and node.args and is_key(node.args[0])):
            hits.append(node.lineno)
    return hits


def _find_discarded_create_task(path: Path) -> list[int]:
    """`asyncio.create_task(...)`／`loop.create_task(...)`／`ensure_future(...)` 的回傳值直接丟掉的語句。

    丟掉就沒人留參照（event loop 只留弱參照，任務可能被回收），任務裡的例外也只會在被回收時印一行
    「Task exception was never retrieved」——哪個功能停了沒人知道。要 fire-and-forget 走
    `utils.background_tasks.spawn`；有留參照（`task = ...`、放進 list、`await`）的不在此限。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if not (isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)):
            continue
        func = node.value.func
        name = func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")
        if name in ("create_task", "ensure_future"):
            hits.append(node.lineno)
    return hits


@functools.lru_cache(maxsize=1)
def _parse(path: Path) -> ast.Module:
    """同一個檔案的規則一起跑，只需保留當前檔案的語法樹。"""
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


@functools.lru_cache(maxsize=1)
def _nodes(tree: ast.AST) -> tuple[ast.AST, ...]:
    """整棵樹只走訪一次。每條規則都要從頭讀，不能快取會被耗盡的迭代器。"""
    return tuple(ast.walk(tree))


def _find_hardcoded_utc_offsets_in_source(src: str) -> list[int]:
    r"""在原始碼字串裡找 `timezone(timedelta(hours=...))`，**連 import 別名一起抓**。

    為什麼這條規則不用 regex：`discord_bot.py` 的日記排程曾經寫成

        from datetime import timezone as _tz, timedelta as _td
        DIARY_TZ = _tz(_td(hours=8))

    形狀一模一樣，卻整整溜過 ``timezone\(timedelta\(hours=`` 這條 pattern。
    **一個換個 import 別名就能繞過的守衛，可靠度等同寫在文件裡**——而本檔存在的
    前提正是「文件會被略讀、紅掉的測試不會」。AST 看的是「這個名字綁到 datetime
    的哪個東西」，改叫什麼都躲不掉。

    只認「直接把 timedelta 呼叫塞進 timezone」這個慣用寫法（含 `datetime.timezone(...)`
    的模組屬性形式）。先把 offset 存成變數再傳進去的繞法不擋——那已經是 linter
    的作用域分析範圍，而本檔的取捨一貫是「判定明確、誤判率低」，因為**誤判會讓
    容器啟動 gate 紅掉，比漏判更難收拾**。
    """
    return _scan_tz_calls(ast.parse(src))


def _scan_tz_calls(tree: ast.Module) -> list[int]:
    """`_find_hardcoded_utc_offsets_in_source` 的核心，抽出來讓檔案入口能共用快取的 AST。"""
    # 本檔裡 timezone / timedelta 的所有叫法
    tz_names: set[str] = set()
    td_names: set[str] = set()
    dt_modules: set[str] = set()  # import datetime as X → X.timezone(...)

    for node in _nodes(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "datetime":
            for a in node.names:
                if a.name == "timezone":
                    tz_names.add(a.asname or a.name)
                elif a.name == "timedelta":
                    td_names.add(a.asname or a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                if a.name == "datetime":
                    dt_modules.add(a.asname or a.name)

    def _is_call_to(node, simple_names: set[str], attr: str) -> bool:
        if not isinstance(node, ast.Call):
            return False
        func = node.func
        if isinstance(func, ast.Name):
            return func.id in simple_names
        return (
            isinstance(func, ast.Attribute)
            and func.attr == attr
            and isinstance(func.value, ast.Name)
            and func.value.id in dt_modules
        )

    hits: set[int] = set()
    for node in _nodes(tree):
        if not _is_call_to(node, tz_names, "timezone"):
            continue
        for arg in node.args:
            if _is_call_to(arg, td_names, "timedelta") and any(
                kw.arg == "hours" for kw in arg.keywords
            ):
                hits.add(node.lineno)
    return sorted(hits)


def _find_hardcoded_utc_offsets(path: Path) -> list[int]:
    """檔案版：語法壞掉的檔案回空 list（交給 py_compile / 其他測試去抱怨）。"""
    try:
        return _scan_tz_calls(_parse(path))
    except (SyntaxError, UnicodeDecodeError):
        return []


def _find_hardcoded_app_root(path: Path) -> list[int]:
    """找寫死的容器掛載點 `"/app"`、`"/app/..."`、`"/logs"`、`"/logs/..."`（字串裡的東西 regex 看不到，走 AST）。

    容器裡這兩個路徑永遠對，但主機上的腳本、未來的 CI 找不到；掛載一改就要翻幾十處。
    根目錄與 log 目錄只有 `sys_settings.paths` 一處知道，其他地方問它。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            v = node.value
            if v in ("/app", "/logs") or v.startswith("/app/") or v.startswith("/logs/"):
                hits.append(node.lineno)
    return hits


#: 模型後端的名字（`LLMRuntimeConfig.backend` 可以填的值）
_BACKEND_NAMES = {"lemonade", "ollama", "vllm"}
#: 各家的 admin 與請求寫法：別處拿來 isinstance 判斷，就等於照廠商分支
_BACKEND_CLASSES = {"LemonadeAdmin", "OllamaAdmin", "OllamaChatStyle", "TemplateStyle", "LlamaCppStyle"}


def _find_backend_branching(path: Path) -> list[int]:
    """照後端分支的地方：字串剛好等於後端名字（`backend == "lemonade"`、以名字當 key 的表；說明文字提到廠商不算），
    或拿各家的 admin、寫法類別做 `isinstance`／`issubclass`。哪家怎麼做只在 `llm.client.backend_admin` 決定。"""
    hits: list[int] = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.lower() in _BACKEND_NAMES:
            hits.append(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("isinstance", "issubclass")
              and len(node.args) == 2
              and any((isinstance(n, ast.Name) and n.id in _BACKEND_CLASSES)
                      or (isinstance(n, ast.Attribute) and n.attr in _BACKEND_CLASSES) for n in ast.walk(node.args[1]))):
            hits.append(node.lineno)
    return hits


def _find_direct_model_load_unload(path: Path) -> list[int]:
    return _find_direct_model_load_unload_in_tree(_parse(path))


def _find_direct_model_load_unload_in_tree(tree: ast.AST) -> list[int]:
    """直接叫後端 admin 的載入、卸載、確認載入、重開、釘選（`admin.load`、`self._client.admin.unload`，不管有沒有包 to_thread）：
    換模型、讓出顯示卡、載回讀字模型只在 LLMService 做，別處自己卸載入會在閘門外動模型、跟換模型搶格子。
    只認名字叫 `admin` 的變數或屬性：取別名（`a = self._client.admin`）、`getattr` 繞得過，審查時要留意。"""
    hits: list[int] = []
    for node in _nodes(tree):
        if not (isinstance(node, ast.Attribute) and node.attr in ("load", "unload", "ensure_loaded", "restart", "pin")):
            continue
        owner = node.value
        if (isinstance(owner, ast.Name) and owner.id == "admin") or (isinstance(owner, ast.Attribute) and owner.attr == "admin"):
            hits.append(node.lineno)
    return hits


def _find_hand_rolled_rewrites(path: Path) -> list[int]:
    return _find_hand_rolled_rewrites_in_tree(_parse(path))


def _find_hand_rolled_rewrites_in_tree(tree: ast.AST) -> list[int]:
    """同一個函式裡讀一個檔（`X.read_text(`、`open(X)`）又對同一個 X 叫 `replace_text(`：自己寫「讀最新、改、寫回」。
    各寫一套就會有的缺檔照寫、有的 OSError 沒轉、有的沒有鎖；換名前再比一次、照路徑排隊只在 `update_text`。
    看的是參數文字一不一樣：先存成別的名字再寫繞得過，審查時要留意。"""
    hits: set[int] = set()
    for fn in _nodes(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        reads: set[str] = set()
        writes: list[tuple[str, int]] = []
        for node in ast.walk(fn):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "read_text":
                reads.add(ast.unparse(func.value))
            elif isinstance(func, ast.Name) and func.id == "open" and node.args:
                reads.add(ast.unparse(node.args[0]))
            elif _call_name(node) == "replace_text" and node.args:
                writes.append((ast.unparse(node.args[0]), node.lineno))
        hits.update(line for target, line in writes if target in reads)
    return sorted(hits)


_RUNTIME_CONFIG_NAMES = ("LLM_RUNTIME_CONFIG_PATH", "llm_runtime_model_path", "llm_runtime_config")


def _find_runtime_config_writes(path: Path) -> list[int]:
    return _find_runtime_config_writes_in_tree(_parse(path))


def _find_runtime_config_writes_in_tree(tree: ast.AST) -> list[int]:
    """寫 LLM runtime 設定檔的那幾行：`replace_text(`／`update_text(` 的第一個參數、`X.write_text(` 的 X、`open(X, "w"/"a")`
    的 X 文字裡有設定檔的名字。只看寫入呼叫的目標，不看整個檔有沒有提到設定檔（同一個檔提到它又寫別的檔不算）。"""
    hits: list[int] = []
    for node in _nodes(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        target = None
        if _call_name(node) in ("replace_text", "update_text") and node.args:
            target = node.args[0]
        elif isinstance(func, ast.Attribute) and func.attr == "write_text":
            target = func.value
        elif isinstance(func, ast.Name) and func.id == "open" and len(node.args) >= 2:
            mode = node.args[1]
            if isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & {"w", "a"}:
                target = node.args[0]
        if target is not None and any(name in ast.unparse(target) for name in _RUNTIME_CONFIG_NAMES):
            hits.append(node.lineno)
    return hits


_GATED_SEND_NAMES = {"chat_completion", "chat_completion_raw", "chat_completion_stream", "send", "_probe_chat", "_probe_once",
                     "check", "get_text_embedding"}
_GATED_SEND_FILES = {"services/llm_service.py", "services/llm_proxy.py"}


def _find_gated_sends_without_gate_model(path: Path) -> list[int]:
    rel = str(path.relative_to(SRC_DIR)) if path.is_absolute() else str(path)
    if rel not in _GATED_SEND_FILES:
        return []
    return _find_gated_sends_without_gate_model_in_tree(_parse(path))


def _find_gated_sends_without_gate_model_in_tree(tree: ast.AST) -> list[int]:
    """拿閘門的區塊（`async with`／`with` 的 context 文字有 exclusive 或 wait_at_most，或區塊裡 `enter_async_context(` 進的是它）
    裡叫了送請求的名字（`asyncio.to_thread(名字, …)`、`_run_to_end(名字, …)` 的第一個參數也算）卻沒有叫 `gate_model(`：
    排隊時選的名字直接送，換模型那幾分鐘排進來的請求會讓後端把換下來的模型載回來。"""
    def gated(text: str) -> bool:
        return "exclusive" in text or "wait_at_most" in text

    hits: list[int] = []
    for node in _nodes(tree):
        if not isinstance(node, (ast.With, ast.AsyncWith)):
            continue
        calls = [n for stmt in node.body for n in ast.walk(stmt) if isinstance(n, ast.Call)]
        entered = any(_call_name(c) == "enter_async_context" and c.args and gated(ast.unparse(c.args[0])) for c in calls)
        if not (entered or any(gated(ast.unparse(item.context_expr)) for item in node.items)):
            continue
        names = {_call_name(c) for c in calls}
        names |= {_call_name(ast.Call(func=c.args[0], args=[], keywords=[])) for c in calls
                  if _call_name(c) in ("to_thread", "_run_to_end") and c.args}
        if names & _GATED_SEND_NAMES and "gate_model" not in names:
            hits.append(node.lineno)
    return hits


def _find_model_changes_outside_residency(path: Path) -> list[int]:
    return _find_model_changes_outside_residency_in_tree(_parse(path))


def _find_model_changes_outside_residency_in_tree(tree: ast.AST) -> list[int]:
    """叫 `.held_backend(`（拿著閘門載入、卸載、換角色、寫設定檔的模型欄位）或 `.pin_model(`（釘選、解除釘選）的那幾行：
    各處自己載、自己釘會繞過維護時段、格子、停用、退回，釘了設定檔沒記的模型會讓設定檔要的那顆被拒絕載入。"""
    return sorted({node.lineno for node in _nodes(tree)
                   if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                   and node.func.attr in ("held_backend", "pin_model")})


def _find_raw_runtime_json_io(path: Path) -> list[int]:
    """自己 `open()`／`read_text()`／`write_text()` 一個 bot 寫的檔（`settings/runtime/` 底下、舊名 `*_runtime.json`、價格表）的那幾行。

    看的是開檔那一行的參數文字：直接寫檔名、或變數名帶 RUNTIME／runtime／PRICES／STATE。這些是程式自己寫的
    狀態檔；各寫一套讀寫，就會有的直接覆寫、有的自己快取、有的相對路徑。機制只有 `utils.runtime_file`
    一份（面板置底的 `load_runtime`／`update_runtime` 轉呼叫它；價格表的 `item_prices` 也建在它上面）。
    人手改的 `settings/article_relay.json` 走熱讀檔（`hot_files`），不在這條規則的對象裡。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if not isinstance(node, ast.Call):
            continue
        f = node.func
        if isinstance(f, ast.Attribute) and f.attr in ("read_text", "write_text"):
            target = ast.unparse(f.value)          # `X.read_text(encoding=...)` 沒有位置參數，看的是 X
        elif isinstance(f, ast.Name) and f.id == "open" and node.args:
            target = ast.unparse(node.args[0])
        else:
            continue
        if any(k in target for k in ("_runtime.json", "RUNTIME", "runtime", "PRICES", "prices_file", "STATE", "monitored_channels")):
            hits.append(node.lineno)
    return hits


def _find_hardcoded_article_urls(path: Path) -> list[int]:
    """找寫死的官方公告網址。

    為什麼這條要走 AST 而不是 regex：`_code_lines` 會把**一般字串整段遮掉**
    （否則 docstring 裡提到被禁的寫法就會誤判），而網址多半寫在一般字串裡，
    regex 規則對它是全盲的。f-string 也吃得到——JoinedStr 底下的常數片段
    `"…/news/detail/"` 一樣是 ast.Constant。

    article_monitor（轉發 embed）與 event_scheduler（活動描述）都要給官方原文網址，
    各寫一份的話，改網址時只會改到其中一邊。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and "kurogames.com" in node.value and "news/detail" in node.value):
            hits.append(node.lineno)
    return hits


def _find_img_tag_lookups(path: Path) -> list[int]:
    """找自己從 HTML 撈 `<img>` 的地方（`find_all("img")`、`select("img")`、`find("img")`）。走 AST 的理由同
    `_find_hardcoded_article_urls`：標籤名只活在字串裡。

    公告轉發、活動排程、讀圖都要從官網公告取圖片網址：各寫一份就會有一邊漏掉相對路徑補官方媒體站
    這類規則。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("find_all", "findAll", "find", "select", "select_one") and node.args
                and isinstance(node.args[0], ast.Constant) and node.args[0].value == "img"):
            hits.append(node.lineno)
    return hits


def _find_official_media_domain(path: Path) -> list[int]:
    """找寫死的官方媒體站網域（公告圖片的完整網址前綴）。走 AST 的理由同 `_find_hardcoded_article_urls`。"""
    hits = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "hw-media-cdn-mingchao.kurogame.com" in node.value:
            hits.append(node.lineno)
    return hits


# gather_pictures 也是用 fetch_for_vision 抓，同樣不比對圖床名單
_UNCHECKED_DOWNLOADS = {"ClientSession", "download_images", "fetch_for_vision", "gather_pictures", "_fetch_bytes",
                        "urlopen"}


def _find_unchecked_image_downloads(path: Path) -> list[int]:
    """讀文章裡的圖（`llm/retrievers/images/`）自己開連線、或用不比對圖床的下載函式。圖片網址出自群友貼文：
    只有 `safe_fetch.fetch` 給 `allowed=allowed_image_url`、連線用 `public_only_session`，才每一跳都比對名單、
    不連內部網路位址；aiohttp 預設會自己跟著轉址。"""
    if "/llm/retrievers/images/" not in path.as_posix():
        return []
    hits = []
    for node in _nodes(_parse(path)):
        name = node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None
        if name in _UNCHECKED_DOWNLOADS:
            hits.append(node.lineno)
    return hits


def _inside_functions(tree: ast.AST, rel: str, allowed: set[tuple[str, str]]):
    """回一個判斷 `(節點) -> bool`：節點在不在這個檔放行的那幾個函式裡（`allowed` 是 (檔, 函式名)）。整個檔放行的話，
    同一個檔裡再寫一份也擋不到，所以只放行那個函式。"""
    names = {name for file, name in allowed if file == rel}
    parents = {child: node for node in _nodes(tree) for child in ast.iter_child_nodes(node)}

    def inside(node: ast.AST) -> bool:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names:
                return True
        return False

    return inside


#: 可以只看附件的地方（名字 → (檔, 函式)）：/askai 附圖選項的那一個附件只看檔名（格式不對要在進隊伍前回發問者一句）；
#: 插話的內容閘只看附件（貼成網址的圖多半是 GIF 面板與收藏的反應 GIF，跟純貼圖一樣不讓她自己插話）
_ATTACHMENT_ONLY_ALLOWED = {
    "is_vision_image": {("commands/llm_commands.py", "_image_refusal")},
    "vision_attachments": {("llm/ambient/ambient_reply.py", "_passes_content_gate")},
}


def _find_attachment_only_picture_counts(path: Path) -> list[int]:
    """自己只看附件數一則訊息貼了哪幾張圖（`is_vision_image`、`vision_attachments`）。`(圖)` 標記、收圖、「哪幾則有圖
    卻沒附」要數得一樣，貼成網址的圖也要算，一律走 `posted_pictures`；每個名字只放行它那一個函式。"""
    return _find_attachment_only_picture_counts_in_tree(_parse(path), path.relative_to(SRC_DIR).as_posix())


def _find_attachment_only_picture_counts_in_tree(tree: ast.AST, rel: str) -> list[int]:
    found = [(node, name) for node in _nodes(tree)
             if (name := node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None)
             in _ATTACHMENT_ONLY_ALLOWED]
    if not found:
        return []  # 大部分的檔停在這裡：放行判斷要走一遍整棵樹，啟動 gate 每次都跑
    allowed = {name: _inside_functions(tree, rel, places) for name, places in _ATTACHMENT_ONLY_ALLOWED.items()}
    return sorted({node.lineno for node, name in found if not allowed[name](node)})


#: Discord 把貼上的網址直接顯示成那張圖的嵌入種類
_PICTURE_EMBED_KINDS = ("image", "gifv")


def _reads_type(node: ast.AST) -> bool:
    """`….type` 或 `getattr(…, "type", …)`。"""
    return ((isinstance(node, ast.Attribute) and node.attr == "type")
            or (_call_name(node) == "getattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
                and node.args[1].value == "type"))


def _names_picture_embed_kind(node: ast.AST, kind_names: frozenset = frozenset()) -> bool:
    """常數 `"image"`／`"gifv"`、含它們的 tuple、list、set，或同一個檔裡指定成這種 tuple、list、set 的名字。"""
    if isinstance(node, ast.Name):
        return node.id in kind_names
    items = node.elts if isinstance(node, (ast.Tuple, ast.List, ast.Set)) else [node]
    return any(isinstance(item, ast.Constant) and item.value in _PICTURE_EMBED_KINDS for item in items)


def _picture_kind_names(node: ast.Assign | ast.AnnAssign) -> set[str]:
    """`KINDS = ("image", …)` 這類指定（`frozenset(…)` 包起來的也算）指定到的名字：拿名字比也算自己認嵌入種類。"""
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    value = node.value
    if isinstance(value, ast.Call) and _call_name(value) in ("frozenset", "set", "tuple", "list") and value.args:
        value = value.args[0]
    if not isinstance(value, (ast.Tuple, ast.List, ast.Set)) or not _names_picture_embed_kind(value):
        return set()
    return {target.id for target in targets if isinstance(target, ast.Name)}


def _case_names_picture_kind(pattern: ast.AST) -> bool:
    """`case "image":`、`case "video" | "image":`。"""
    if isinstance(pattern, ast.MatchOr):
        return any(_case_names_picture_kind(each) for each in pattern.patterns)
    return isinstance(pattern, ast.MatchValue) and _names_picture_embed_kind(pattern.value)


def _find_picture_embed_checks(path: Path) -> list[int]:
    """自己認一個嵌入算不算貼成網址的圖：常數 `"gifv"`，或 `.type`（`getattr(…, "type", …)` 也算）跟 `"image"`／`"gifv"`
    比（含放進 tuple、list、set 比，或比的是同一個檔裡指定成這種 tuple、list、set 的名字），或 `match ….type:` 底下
    `case "image":`。預覽那邊讓出來、收圖那邊卻認不得，就會收兩次或漏收。請求內容的 `block.get("type") == "image"`、
    `kind == "image"` 這類別的種類不算。"""
    return _find_picture_embed_checks_in_tree(_parse(path))


def _find_picture_embed_checks_in_tree(tree: ast.AST) -> list[int]:
    hits, compares, kind_names = set(), [], set()
    for node in _nodes(tree):
        if isinstance(node, ast.Constant) and node.value == "gifv":
            hits.add(node.lineno)
        elif isinstance(node, ast.Compare):
            compares.append(node)      # 比的名字可能指定在後面（走訪不照原始碼的順序）：先收齊名字再比
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            kind_names |= _picture_kind_names(node)
        elif isinstance(node, ast.Match) and _reads_type(node.subject):
            hits.update(case.pattern.lineno for case in node.cases if _case_names_picture_kind(case.pattern))
    kind_names = frozenset(kind_names)
    for node in compares:
        sides = [node.left, *node.comparators]
        if any(_reads_type(side) for side in sides) and any(_names_picture_embed_kind(side, kind_names) for side in sides):
            hits.add(node.lineno)
    return sorted(hits)


def _find_tweet_gif_links(path: Path) -> list[int]:
    """自己寫推特 GIF 的轉檔主機或 GIF 的路徑（字串裡有 `gifconvert`、`tweet_video`，不分大小寫；正規式的 `\\.`、`[.]`
    寫法都含這兩個字，照樣抓；說明文字與註解不算）。只看這兩個字，不看 `video.twimg.com`：那是整個 X 影片的主機，別處
    講影片會用到。轉檔網址是群友寫的：怎麼認、抓那支 mp4 時每一跳放哪些網址各寫一份，就可能有一份沒擋 `url=` 指到別處，
    變成叫 bot 去抓任意網址。網址只活在字串裡，走 AST。"""
    return _find_tweet_gif_links_in_tree(_parse(path))


_TWEET_GIF_WORDS = re.compile(r"gifconvert|tweet_video", re.IGNORECASE)


def _find_tweet_gif_links_in_tree(tree: ast.Module) -> list[int]:
    return sorted({line for line, text in _code_strings_in_tree(tree) if _TWEET_GIF_WORDS.search(text)})


#: 可以自己把附件包成 ATTACHED 出處的函式：/askai 的附圖選項不是哪一則訊息的圖，沒有訊息交給收圖表
_PICTURE_SOURCE_ALLOWED = {("commands/llm_commands.py", "_option_pictures")}


def _is_attached_kind(node: ast.AST) -> bool:
    """出處的種類寫成 `ATTACHED`、`vision_image.ATTACHED` 或它的值。"""
    return ((isinstance(node, ast.Name) and node.id == "ATTACHED")
            or (isinstance(node, ast.Attribute) and node.attr == "ATTACHED")
            or (isinstance(node, ast.Constant) and node.value == "attached"))


def _find_hand_rolled_picture_tables(path: Path) -> list[int]:
    """各入口自己寫「挑哪幾則、什麼順序」那一層：自己叫 `attached_images` 把訊息的附件拿出來收，或自己組 ATTACHED 的
    `PictureSource`（一則訊息貼的圖一律經 `attached_source`、`PictureGroup` 包，收過就跳過、收滿就停才只有一份）。
    走 AST：出處常拆成好幾行、種類也可能寫成 `kind=`、`vision_image.ATTACHED`。種類放在變數裡、附件用
    `attached_images` 拿的，靠那一條擋；種類放在變數裡、又繞過 `attached_images` 自己掃附件的擋不到。"""
    return _find_hand_rolled_picture_tables_in_tree(_parse(path), path.relative_to(SRC_DIR).as_posix())


def _find_hand_rolled_picture_tables_in_tree(tree: ast.AST, rel: str) -> list[int]:
    allowed = _inside_functions(tree, rel, _PICTURE_SOURCE_ALLOWED)
    hits = []
    for node in _nodes(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name == "attached_images":
            hits.append(node.lineno)
        elif name == "PictureSource" and not allowed(node) and (
                (len(node.args) >= 3 and _is_attached_kind(node.args[2]))
                or any(kw.arg == "kind" and _is_attached_kind(kw.value) for kw in node.keywords)):
            hits.append(node.lineno)
    # 同一行的 PictureSource(…attached_images(…)) 只記一筆
    return sorted(set(hits))


def _find_spoiler_mark_checks(path: Path) -> list[int]:
    """自己看一則訊息有沒有暴雷記號：`"||" in …`、`"||" not in …`。預覽、貼成網址的圖、等預覽各認各的，一邊給模型看
    的東西另一邊會遮起來；切訊息、拿掉記號這些處理 `||` 的寫法不算。"""
    return _find_spoiler_mark_checks_in_tree(_parse(path))


def _find_spoiler_mark_checks_in_tree(tree: ast.AST) -> list[int]:
    return sorted(node.lineno for node in _nodes(tree)
                  if isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant) and node.left.value == "||"
                  and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops))


#: 可以自己等訊息更新事件的函式：自動轉貼等自己轉貼的預覽，要確定壓不壓原預覽，時間到還讀一次 API
_MESSAGE_EDIT_WAIT_ALLOWED = {("services/relay/link_repost.py", "_wait_for_preview")}
#: 可以自己隔一陣子重看訊息的嵌入的函式：共用的等預覽
_PREVIEW_POLL_ALLOWED = {("llm/preprocess/chat_line.py", "await_link_previews")}
_MESSAGE_EDIT_EVENTS = ("message_edit", "raw_message_edit")


def _reads_embeds(node: ast.AST) -> bool:
    """節點裡讀了 `….embeds` 或 `getattr(…, "embeds", …)`。"""
    return any((isinstance(n, ast.Attribute) and n.attr == "embeds")
               or (_call_name(n) == "getattr" and len(n.args) >= 2 and isinstance(n.args[1], ast.Constant)
                   and n.args[1].value == "embeds")
               for n in ast.walk(node))


def _awaits_sleep(body: list[ast.stmt]) -> bool:
    return any(isinstance(n, ast.Await) and _call_name(n.value).endswith("sleep")
               for stmt in body for n in ast.walk(stmt))


def _waits_for_message_edit(node: ast.AST) -> bool:
    if _call_name(node) != "wait_for":
        return False
    event = node.args[0] if node.args else next((kw.value for kw in node.keywords if kw.arg == "event"), None)
    return isinstance(event, ast.Constant) and event.value in _MESSAGE_EDIT_EVENTS


def _is_sleep_loop(node: ast.AST) -> bool:
    """睡一下再看一次的迴圈：`while`，或 `for … in range(…)`（數著次數等）。"""
    return ((isinstance(node, ast.While) or (isinstance(node, ast.For) and _call_name(node.iter) == "range"))
            and _awaits_sleep(node.body))


def _find_hand_rolled_preview_waits(path: Path) -> list[int]:
    """自己寫「等 Discord 替訊息長出預覽」：等訊息更新事件（`wait_for("message_edit"…)`），或睡一下再看一次的迴圈
    （`while`、`for … in range(…)`）裡看 `embeds`（條件或本體直接讀，或叫同一個檔裡讀 `embeds` 的函式）。各寫一份時
    哪幾種不用等會各認各的。"""
    return _find_hand_rolled_preview_waits_in_tree(_parse(path), path.relative_to(SRC_DIR).as_posix())


def _find_hand_rolled_preview_waits_in_tree(tree: ast.AST, rel: str) -> list[int]:
    edit_waits = [n for n in _nodes(tree) if _waits_for_message_edit(n)]
    sleep_loops = [n for n in _nodes(tree) if _is_sleep_loop(n)]
    if not edit_waits and not sleep_loops:
        return []  # 大部分的檔停在這裡：底下的放行判斷每次都要走一遍整棵樹，啟動 gate 每次都跑
    edit_wait_allowed = _inside_functions(tree, rel, _MESSAGE_EDIT_WAIT_ALLOWED)
    poll_allowed = _inside_functions(tree, rel, _PREVIEW_POLL_ALLOWED)
    embed_readers = {f.name for f in _nodes(tree)
                     if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef)) and _reads_embeds(f)}

    def looks_at_embeds(loop: ast.AST) -> bool:
        return _reads_embeds(loop) or bool({_call_name(n) for n in ast.walk(loop)} & embed_readers)

    hits = [n.lineno for n in edit_waits if not edit_wait_allowed(n)]
    hits += [n.lineno for n in sleep_loops if not poll_allowed(n) and looks_at_embeds(n)]
    return sorted(hits)


#: 函式裡用到這些名字，就是在連爬蟲容器的 API（主機是程式自己組的）
_SCRAPER_API_NAMES = {"scraper_api_url", "SCRAPER_API_URL"}


def _find_unchecked_outbound_fetches(path: Path) -> list[int]:
    """自己開 aiohttp 連線（`ClientSession(…)`）、讓 aiohttp 自己跟轉址（`allow_redirects=` 不是 False）、用 `urlopen`。
    外人寫的網址（文章裡的圖、群友貼的連結、預覽圖、活動封面、連結轉貼的預檢）要走 `safe_fetch.fetch`＋
    `public_only_session`：aiohttp 預設自己跟轉址、轉到哪都不再檢查，bot 在內網，一轉址就能被帶到內部服務。
    同一個函式裡用到爬蟲 API 網址的不算（連自己的爬蟲容器）。"""
    return _find_unchecked_outbound_fetches_in_tree(_parse(path))


def _find_unchecked_outbound_fetches_in_tree(tree: ast.AST) -> list[int]:
    parents = {child: node for node in _nodes(tree) for child in ast.iter_child_nodes(node)}

    def enclosing_function(node: ast.AST) -> ast.AST:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return tree

    def names_in(node: ast.AST) -> set[str]:
        return {n.attr if isinstance(n, ast.Attribute) else n.id
                for n in ast.walk(node) if isinstance(n, (ast.Attribute, ast.Name))}

    hits = set()
    for node in _nodes(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else func.id if isinstance(func, ast.Name) else None
        if name == "urlopen":
            hits.add(node.lineno)
        elif name == "ClientSession" and not names_in(enclosing_function(node)) & _SCRAPER_API_NAMES:
            hits.add(node.lineno)
        if any(k.arg == "allow_redirects" and not (isinstance(k.value, ast.Constant) and k.value.value is False)
               for k in node.keywords):
            hits.add(node.lineno)
    return sorted(hits)


def _find_unrestricted_image_decoding(path: Path) -> list[int]:
    """讀文章裡的圖（`llm/retrievers/images/`）自己用 Pillow 開下載來的檔案，或縮圖時沒限定格式。檔案是任何人都能
    指定的：只有 `image_slices.decode` 只用 `DOWNLOAD_FORMATS` 的解析器開、先看像素數、解完再比一次、壞檔不往外丟；
    ICO、ICNS 這類格式裡包著不照宣告尺寸的圖，只看檔頭擋不住。"""
    if "/llm/retrievers/images/" not in path.as_posix():
        return []
    return _find_unrestricted_image_decoding_in_tree(_parse(path))


def _find_unrestricted_image_decoding_in_tree(tree: ast.AST) -> list[int]:
    """`Image.open`，以及每一個用到 `fit_for_vision` 的地方——直接叫、`partial` 包起來、整個函式交給 `to_thread`
    都算——除非那次呼叫（或包它的 `partial`）有給 `formats=`。"""
    def name_of(node: ast.AST) -> str | None:
        return node.attr if isinstance(node, ast.Attribute) else node.id if isinstance(node, ast.Name) else None

    restricted: set[int] = set()
    for node in _nodes(tree):
        if isinstance(node, ast.Call) and any(keyword.arg == "formats" for keyword in node.keywords):
            target = node.args[0] if name_of(node.func) == "partial" and node.args else node.func
            restricted.add(id(target))
    hits = []
    for node in _nodes(tree):
        if isinstance(node, ast.Attribute) and node.attr == "open" and name_of(node.value) == "Image":
            hits.append(node.lineno)
        elif name_of(node) == "fit_for_vision" and isinstance(getattr(node, "ctx", None), ast.Load) \
                and id(node) not in restricted:
            hits.append(node.lineno)
    return sorted(hits)


#: Hermes 那邊的工具名（`mcp__<條目>__<工具>`）
_WIRE_TOOL_NAME = re.compile(r"^mcp__\w+?__\w+$")


def _tool_name_constants() -> frozenset[str]:
    """工具表上的名字，加 bot 自己的工具輪裡的名字（web_search、view_original_images…）。"""
    return frozenset(_tool_access.TOOLS) | frozenset(
        local for tool in _tool_access.TOOLS.values() for local in tool.local)


def _find_tool_name_lists(path: Path) -> list[int]:
    """自己列一份工具名單：tuple、list、set 裡直接寫兩個以上的工具名，或任何一個 Hermes 那邊的工具名。誰能用哪些工具
    只寫在授權表（`sys_settings.tool_access`），各處各列一份就會跟它對不上。字串常數在 regex 前會被
    遮掉，所以走 AST；set()、frozenset() 包著的也是裡面那個字面值。"""
    return _find_tool_name_lists_in_tree(_parse(path))


def _find_tool_name_lists_in_tree(tree: ast.AST) -> list[int]:
    names = _tool_name_constants()
    hits = []
    for node in _nodes(tree):
        if not isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            continue
        consts = [e.value for e in node.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
        if sum(c in names for c in consts) >= 2 or any(_WIRE_TOOL_NAME.match(c) for c in consts):
            hits.append(node.lineno)
    return hits


def _find_tool_call_text_checks(path: Path) -> list[int]:
    """自己判斷「回答裡有沒有工具呼叫漏成的文字」（`"<tool_call>" in reply` 這種）。標記不只一種，各寫一份就會有地方
    漏認，漏掉的那段標記會原樣貼給群友。字串常數在 regex 前會被遮掉，所以走 AST。"""
    return _find_tool_call_text_checks_in_tree(_parse(path))


def _find_tool_call_text_checks_in_tree(tree: ast.AST) -> list[int]:
    markers = ("<tool_call>", "</tool_call>", "<function=")
    hits = []
    for node in _nodes(tree):
        if isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops) \
                and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str) \
                and any(marker in node.left.value for marker in markers):
            hits.append(node.lineno)
    return hits


def _find_hardcoded_bahamut_floor_urls(path: Path) -> list[int]:
    """找寫死的巴哈「單一樓層」網址（`Co.php`）。走 AST 的理由同 `_find_hardcoded_article_urls`。

    社群稽查與情報搜尋都要給樓層連結，各自用 f-string 組就會分岔。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and "forum.gamer.com.tw/Co.php" in node.value):
            hits.append(node.lineno)
    return hits


def _find_hand_built_discord_urls(path: Path) -> list[int]:
    """找自己拼的 Discord 網址（`discord.com/channels`、舊網域 `discordapp.com`；說明文字不算）。網址只活在字串裡，走 AST。

    巴哈轉發、社群查詢、市集週報都要給 Discord 連結，各自用 f-string 拼就會分岔；網址只由 `channel_url` 組，
    要給人點的連結時也順便看到旁邊的 `masked_link` 與「私訊裡、封存的 thread 不要用 `<#id>`」的規則。
    """
    return _find_hand_built_discord_urls_in_tree(_parse(path))


_DISCORD_CHANNEL_URL = re.compile(r"discord(?:app)?\.com/channels")


def _find_hand_built_discord_urls_in_tree(tree: ast.Module) -> list[int]:
    return sorted({line for line, text in _code_strings_in_tree(tree) if _DISCORD_CHANNEL_URL.search(text)})


_CONTENT_LIKE = re.compile(r"\b(?:article_content|article_title|content|title|text)\s+LIKE\b", re.IGNORECASE)


def _find_content_keyword_search(path: Path) -> list[int]:
    """找直接對文章內容或標題下 `LIKE` 的 SQL（自己做一份關鍵字搜尋）。走 AST 的理由同上：SQL 只活在字串裡。

    搜尋一律走 `services.search`：各自 `LIKE '%…%'` 會少掉全文索引、短詞退路、來源上限、簡轉繁，
    也會在十萬列的表上全表掃描。
    """
    hits = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _CONTENT_LIKE.search(node.value):
            hits.append(node.lineno)
    return hits


def _find_named_module_loggers(path: Path) -> list[int]:
    """找 `getLogger("寫死的名稱")`；設定檔裡定義的類別 logger 除外。

    模組 logger 一律 `getLogger(__name__)`：名稱＝模組路徑，`settings/logging.json` 才能依前綴
    分類。寫死名稱會讓所有紀錄叫同一個名字，分不出來源，也沒辦法用設定檔拆分。
    走 AST：`_code_lines` 會把字串內容遮掉，regex 看不到括號裡寫了什麼名稱。
    """
    from utils.logger_config import ARTICLE_MONITOR_LOGGER, LLM_ANOMALY_LOGGER
    category_loggers = {ARTICLE_MONITOR_LOGGER, LLM_ANOMALY_LOGGER}
    hits = []
    for node in _nodes(_parse(path)):
        if not isinstance(node, ast.Call) or not node.args:
            continue
        func_name = getattr(node.func, "attr", getattr(node.func, "id", None))
        arg = node.args[0]
        if (func_name == "getLogger" and isinstance(arg, ast.Constant)
                and isinstance(arg.value, str) and arg.value not in category_loggers):
            hits.append(node.lineno)
    return hits


def _is_tail_slice(node: ast.AST) -> bool:
    """`x[-4:]` 這種取尾巴的切片。"""
    return (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)
            and node.slice.upper is None and isinstance(node.slice.lower, ast.UnaryOp)
            and isinstance(node.slice.lower.op, ast.USub))


def _find_handwritten_person_anchors(path: Path) -> list[int]:
    """找自己拼的「名字#user_id 尾碼」：`f"#{uid[-4:]}"`，或先 `short = uid[-4:]` 再 `f"{name}#{short}"`。

    錨點是 prompt 裡認人的鍵（聊天行、人物卡、名字對照要同一個），撞號時還要自動加長——散在
    7 處各寫一份時，改長度得改 7 個地方，漏一處兩邊就對不上。只抓這兩種形狀：`#{...}` 在本專案
    很常見（行號、訊息編號），也有不少 `[-4:]` 只是給 log 看的 trace id，誤判會擋住啟動 gate。
    """
    hits: list[int] = []
    for func in _nodes(_parse(path)):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Module)):
            continue
        sliced = {
            t.id
            for n in ast.walk(func) if isinstance(n, ast.Assign)
            if any(_is_tail_slice(x) for x in ast.walk(n.value))
            for t in n.targets if isinstance(t, ast.Name)
        }
        for node in ast.walk(func):
            if not isinstance(node, ast.JoinedStr):
                continue
            for prev, cur in zip(node.values, node.values[1:]):
                if not (isinstance(prev, ast.Constant) and str(prev.value).endswith("#")
                        and isinstance(cur, ast.FormattedValue)):
                    continue
                expr = cur.value
                if _is_tail_slice(expr) or (isinstance(expr, ast.Name) and expr.id in sliced):
                    hits.append(node.lineno)
    return sorted(set(hits))


#: 可以自己比對「#數字」錨點的地方：(檔, 函式名或模組層的變數名)。都只拿錨點來判斷，不改要送出去的字
_ANCHOR_PATTERN_ALLOWED = {
    # 叫人的判斷：先拿掉她照抄的尾碼再比名字
    ("llm/ambient/ambient_reply.py", "_ANCHOR_TAIL"),
    # 出網的查詢字含 #尾碼 就不送
    ("llm/persona/member_names.py", "_IDENTIFIER"),
    # 模型在聊天搜尋工具的參數裡寫「名字#尾碼」：拆成名字與尾碼找是誰
    ("llm/retrievers/chat_search.py", "resolve_author"),
}
#: 試正規式的句子：比得到「#4455」整段、拿掉 # 就比不到的，就是在比錨點。後面沒字的那幾句給錨在句尾（`$`）的寫法
_ANCHOR_PROBES = ("阿明#4455 你看", "阿明＃4455 你看", "阿明#4455", "阿明＃4455")
_NO_ANCHOR_PROBES = ("阿明 4455 你看", "阿明 4455")


def _covers_anchor_digits(pattern: re.Pattern, text: str) -> bool:
    start = text.index("4455")
    return any(m.start() <= start and m.end() >= start + 4 for m in pattern.finditer(text))


def _is_anchor_pattern(text: str) -> bool:
    """這段字當正規式時是不是在比「#數字」錨點。編不成正規式的不算；只比到三碼以內的（選行的 `#N`）、
    前面要有固定字的（`db#12`、`<#頻道>`）、有沒有 # 都比得到的數字都不算。"""
    if not (("#" in text or "＃" in text or "uff03" in text.lower()) and ("\\d" in text or "0-9" in text)):
        return False
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        try:
            pattern = re.compile(text)
        except (re.error, OverflowError, RecursionError):
            return False
    return (any(_covers_anchor_digits(pattern, probe) for probe in _ANCHOR_PROBES)
            and not any(_covers_anchor_digits(pattern, probe) for probe in _NO_ANCHOR_PROBES))


def _find_hand_rolled_anchor_patterns(path: Path) -> list[int]:
    return _find_hand_rolled_anchor_patterns_in_tree(_parse(path), path.relative_to(SRC_DIR).as_posix())


def _find_hand_rolled_anchor_patterns_in_tree(tree: ast.Module, rel: str) -> list[int]:
    """自己寫比對「#數字」錨點的正規式（字串常數；f-string 裡的值當成 4 試，尾碼位數常寫成常數；docstring 不算）。
    放行照 `_ANCHOR_PATTERN_ALLOWED`：字串在放行的函式裡，或是放行的模組層變數的值。"""
    def text_of(node: ast.AST) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(v.value if isinstance(v, ast.Constant) else "4" for v in node.values)
        return None

    docstrings = {id(n.body[0].value) for n in _nodes(tree)
                  if isinstance(n, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and n.body
                  and isinstance(n.body[0], ast.Expr) and isinstance(n.body[0].value, ast.Constant)}
    found = [node for node in _nodes(tree)
             if id(node) not in docstrings and (text := text_of(node)) is not None and _is_anchor_pattern(text)]
    if not found:
        return []  # 大部分的檔停在這裡：放行判斷要走一遍整棵樹
    names = {name for file, name in _ANCHOR_PATTERN_ALLOWED if file == rel}
    parents = {child: node for node in _nodes(tree) for child in ast.iter_child_nodes(node)}

    def allowed(node: ast.AST) -> bool:
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node.name in names
            if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id in names for t in node.targets):
                return True
        return False

    # f-string 的固定部分也是字串常數：整段 f-string 算過了，不重複回同一行
    return sorted({node.lineno for node in found if not allowed(node)})


def _find_syndication_urls(path: Path) -> list[int]:
    """找自己寫的 Twitter syndication CDN 網址。查貼文（類型、內文、縮圖）一律走 `utils.link_fix.fetch_tweet`，
    token 演算法與失敗時的 fail-open 規則只有一份。網址寫在字串裡，regex 規則看不到（字串會被遮掉），所以走 AST。"""
    return sorted({
        node.lineno for node in _nodes(_parse(path))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "syndication.twimg.com" in node.value
    })


def _find_tweet_media(path: Path) -> list[int]:
    """轉貼與模型讀同一份媒體清單，避免一邊把動圖封面當照片。"""
    return [line for line, text in _code_strings_in_tree(_parse(path)) if text == "mediaDetails"]


def _find_preview_markers(path: Path) -> list[int]:
    """找自己寫的連結預覽標記 `[預覽：`（說明文字不算）。存進向量庫、給模型看的聊天行、判斷前拿掉都要同一個寫法：
    標記一變，`is_link_only` 認不出只貼網址的訊息、降溫閘會把影片標題當成群友在嫌它吵。字串裡的寫法 regex 看不到，走 AST。"""
    return sorted({line for line, text in _code_strings_in_tree(_parse(path)) if "[預覽：" in text})


def _find_think_block_parsing(path: Path) -> list[int]:
    """找自己去掉 `<think>` 區塊、取模型最後一行的寫法。一律走 `llm.prompt.answer_line.final_line`：
    模型會在結論前多寫「第二行：」這類前綴，各寫一份就會有一份沒處理（看圖補字典曾把前綴寫進字典）。
    `<think>` 寫在字串裡，regex 規則看不到，所以走 AST。"""
    return sorted({
        node.lineno for node in _nodes(_parse(path))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and "<think>" in node.value
    })


#: 找「一對括號之間全部」的 regex：`\{[\s\S]*\}`、`\[.*\]` 這類
_BRACKET_SPAN = re.compile(r"\\[\[{](?:\[\\s\\S\]|\.)[*+]")


def _find_json_slicing(path: Path) -> list[int]:
    """自己從模型回答裡切出 JSON 再讀：找第一個開括號、最後一個閉括號切出來讀（`json.loads(文字[find(...):rfind(...)])`），
    或用「括號之間全部」的 regex 比對再讀（`json.loads(比對.group(...))`）。一律走 `llm.prompt.answer_line.json_value`：
    思考區塊、圍欄、前後的說明各寫一份就會有一份沒處理。照固定前綴切的（SSE 的 `data:`）、照 HTML 標籤抓的不算。"""
    tree = _parse(path)
    bracket_regex = any(isinstance(node, ast.Constant) and isinstance(node.value, str) and _BRACKET_SPAN.search(node.value)
                        for node in _nodes(tree))

    def finds(expr) -> bool:
        return any(isinstance(inner, ast.Call) and isinstance(inner.func, ast.Attribute)
                   and inner.func.attr in ("find", "rfind", "index", "rindex") for inner in ast.walk(expr))

    # 先存進變數再切的（`start = s.find("[")`、`start, end = s.find("["), s.rfind("]")`）也算：記下這些變數名
    found_names = set()
    for node in _nodes(tree):
        if isinstance(node, ast.Assign) and finds(node.value):
            for target in node.targets:
                found_names.update(n.id for n in ast.walk(target) if isinstance(n, ast.Name))
    hits = set()
    for node in _nodes(tree):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "loads"
                and isinstance(node.func.value, ast.Name) and node.func.value.id == "json" and node.args):
            continue
        arg = node.args[0]
        sliced = (isinstance(arg, ast.Subscript) and isinstance(arg.slice, ast.Slice)
                  and any(finds(bound) or any(isinstance(n, ast.Name) and n.id in found_names for n in ast.walk(bound))
                          for bound in (arg.slice.lower, arg.slice.upper) if bound is not None))
        grouped = bracket_regex and (
            (isinstance(arg, ast.Call) and isinstance(arg.func, ast.Attribute) and arg.func.attr == "group")
            or (isinstance(arg, ast.Subscript) and not isinstance(arg.slice, ast.Slice)))
        if sliced or grouped:
            hits.add(node.lineno)
    return sorted(hits)


def _find_thread_unarchive(path: Path) -> list[int]:
    """自己呼叫 `edit(archived=False)` 解封 thread。一律走 `utils.discord_threads.reopen_thread`：封存的 thread
    改不了也刪不了訊息，失敗怎麼處理只留一份。"""
    return sorted({
        node.lineno for node in _nodes(_parse(path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "edit"
        and any(k.arg == "archived" and isinstance(k.value, ast.Constant) and k.value.value is False
                for k in node.keywords)
    })


def _find_config_json_writes(path: Path) -> list[int]:
    """自己寫 config.json：`open(...config.json..., "w")` 或舊的整份覆寫 `save_config`。一律走
    `ChannelConfig.update_config`：寫入前重讀最新內容、只改這次的 key、安全寫入加備份（
    整份寫回快取的話，手改的內容會被蓋掉，檔案壞掉時會被寫成只剩一個 key）。"""
    hits = set()
    for node in _nodes(_parse(path)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
        if name == "save_config":
            hits.add(node.lineno)
        if name == "open" and node.args:
            target = node.args[0]
            mode = node.args[1] if len(node.args) > 1 else next((k.value for k in node.keywords if k.arg == "mode"), None)
            if (isinstance(target, ast.Constant) and isinstance(target.value, str) and "config.json" in target.value
                    and isinstance(mode, ast.Constant) and isinstance(mode.value, str) and set(mode.value) & set("wax+")):
                hits.add(node.lineno)
    return sorted(hits)


# 開關集中到 settings/switches.json 之前就有的欄位：之後改到哪個功能就搬過去、從這裡移除（
# 有改到才搬）。改了要重啟或重建容器才生效，是它們該搬的原因。
_LEGACY_SWITCH_FIELDS = {
    "sys_settings/llm_settings.py:AmbientChatSettings.enabled",
    "sys_settings/llm_settings.py:AmbientChatSettings.use_shared_identity",
    "sys_settings/llm_settings.py:AmbientChatSettings.use_examples",
    "sys_settings/llm_settings.py:AmbientChatSettings.style_refs_enabled",
    "sys_settings/llm_settings.py:AmbientChatSettings.style_refs_debug",
    "sys_settings/llm_settings.py:AmbientChatSettings.callback_enabled",
    "sys_settings/llm_settings.py:AmbientChatSettings.callback_debug",
    "sys_settings/llm_settings.py:AmbientChatSettings.followup_enabled",
    "sys_settings/llm_settings.py:AmbientChatSettings.hook_enabled",
    "sys_settings/llm_settings.py:AmbientChatSettings.hook_knn_enabled",
    "sys_settings/llm_settings.py:AmbientChatSettings.hook_debug",
    "sys_settings/llm_settings.py:AmbientChatSettings.tag_spicy_dark_launch",
    "sys_settings/llm_settings.py:PersonaAgentSettings.enabled",
    "sys_settings/llm_settings.py:PersonaAgentSettings.mode",
    "sys_settings/llm_settings.py:PersonaAgentSettings.publish_mode",
    "sys_settings/llm_settings.py:DiaryReflectionSettings.enabled",
    "sys_settings/llm_settings.py:DiaryReflectionSettings.use_shared_identity",
    "sys_settings/llm_settings.py:EmojiAutofillSettings.mode",
    "sys_settings/periodic_reminder_settings.py:PeriodicReminderSettings.enabled",
    "sys_settings/pgvector_settings.py:RetrievalSourceConfig.enabled",
    "sys_settings/pgvector_settings.py:RetrievalSourceConfig.persist_mode",
}
# 名稱看得出是開關的：開／關、模式、試跑、灰度（dark_launch）、除錯輸出、use_／enable_ 開頭
_SWITCH_FIELD = re.compile(r"^(enabled|mode|dry_run|use_.*|enable_.*|.*_enabled|.*_mode|.*_dry_run|.*_debug|.*_dark_launch)$")


def _find_switch_fields(path: Path) -> list[int]:
    """sys_settings 裡新加的開關欄位（enabled、mode、dry_run…）。功能開關一律放 `settings/switches.json`
    （名稱、預設、允許的值寫在 `sys_settings.switches.Switches`）：改了就生效、不用重啟，也只有一個地方找。
    細項參數（逾時、張數）不算開關，照舊放各自的 sys_settings 類別。"""
    rel = Path(path).relative_to(SRC_DIR).as_posix()
    if not rel.startswith("sys_settings/"):
        return []
    hits = []
    for cls in (n for n in _parse(path).body if isinstance(n, ast.ClassDef)):
        for st in cls.body:
            if (isinstance(st, ast.AnnAssign) and isinstance(st.target, ast.Name) and _SWITCH_FIELD.match(st.target.id)
                    and f"{rel}:{cls.name}.{st.target.id}" not in _LEGACY_SWITCH_FIELDS):
                hits.append(st.lineno)
    return hits


def _find_hand_rolled_daily_quotas(path: Path) -> list[int]:
    """`_quota = ["", 0]` 這種自己用（日期, 次數）記每天額度的寫法。每天幾次的計數一律用 `utils.daily_quota.DailyQuota`
    （看圖補字典、插話查詢都用它）。寫法是個 list 字面值，所以走 AST。"""
    hits: list[int] = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        value = node.value
        if not (isinstance(value, ast.List) and len(value.elts) == 2
                and all(isinstance(e, ast.Constant) for e in value.elts)
                and isinstance(value.elts[0].value, str) and isinstance(value.elts[1].value, int)):
            continue
        if any(isinstance(t, ast.Name) and "quota" in t.id.lower() for t in targets):
            hits.append(node.lineno)
    return hits


def _is_http_startswith(node: ast.AST) -> bool:
    """`x.startswith("http://")`、`x.startswith(("http://", "https://"))` 這兩種寫法。"""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "startswith"
            and node.args):
        return False
    arg = node.args[0]
    consts = arg.elts if isinstance(arg, ast.Tuple) else [arg]
    return any(isinstance(c, ast.Constant) and isinstance(c.value, str) and c.value.startswith(("http://", "https://"))
               for c in consts)


def _find_link_only_checks_in_tree(tree: ast.AST) -> list[int]:
    hits = []
    for node in _nodes(tree):
        if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in ("all", "any")
                and node.args and isinstance(node.args[0], ast.GeneratorExp)
                and any(_is_http_startswith(inner) for inner in ast.walk(node.args[0].elt))):
            hits.append(node.lineno)
    return sorted(set(hits))


def _find_hand_rolled_link_only_checks(path: Path) -> list[int]:
    """`all(t.startswith("http://") or t.startswith("https://") for t in text.split())` 這種自己判斷「整則只有連結」
    的寫法（單一字串或 tuple 都抓）。一律用 `llm.preprocess.emoji_text_utils.is_link_only`（純表情、純貼圖是同模組的
    `is_emoji_or_symbol_only`），插話的內容閘、插話回憶、/askai 的相關名額才會用同一套標準。
    all(...)／any(...) 的生成式裡有 startswith(http) 就抓；單獨的 `url.startswith("https://")` 是在驗網址，不抓。
    網址寫在字串裡，regex 規則看不到（字串會被遮掉），所以走 AST。"""
    return _find_link_only_checks_in_tree(_parse(path))


def _find_ffprobe_calls(path: Path) -> list[int]:
    """找自己組 ffprobe 指令的地方。讀影片長度一律走 `utils.media_probe.probe_duration`（逾時、失敗回 0、
    收掉子行程只有一份）。指令寫在字串裡，所以走 AST。"""
    return sorted({
        node.lineno for node in _nodes(_parse(path))
        if isinstance(node, ast.Constant) and node.value == "ffprobe"
    })


@functools.lru_cache(maxsize=1)
def _code_strings_in_tree(tree: ast.AST) -> tuple[tuple[int, str], ...]:
    """程式裡的字串常數（含 f-string 的固定部分）→ (行號, 內容)；docstring 不算。SQL、連線字串寫在字串裡，
    逐行比對會被遮掉，要看字串本身就走這裡。"""
    docstrings: set[int] = set()
    for node in _nodes(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                docstrings.add(id(first.value))
    return tuple((node.lineno, node.value) for node in _nodes(tree)
                 if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings)


_INVENTORY_ENDPOINT = re.compile(r"/api/v1/(models|system-stats)\b")


def _find_backend_inventory_endpoints(path: Path) -> list[int]:
    return _find_backend_inventory_endpoints_in_tree(_parse(path))


def _find_backend_inventory_endpoints_in_tree(tree: ast.Module) -> list[int]:
    """程式字串裡寫了後端的模型清單、顯示卡用量端點（docstring 不算）：怎麼推類型、卡剩多少只有 `LemonadeAdmin.inventory` 一份。"""
    return sorted({line for line, text in _code_strings_in_tree(tree) if _INVENTORY_ENDPOINT.search(text)})


def _find_browser_user_agents(path: Path) -> list[int]:
    """自己寫的瀏覽器識別字串（字串裡有 `Mozilla/5.0`）或自己 import fake_useragent。
    抓圖、抓網頁要像瀏覽器的標頭只有 `utils.safe_fetch.browser_headers` 一份：轉發的圖、活動封面各寫一份的話，
    識別字串過時被擋時只會改到其中一處。"""
    return _find_browser_user_agents_in_tree(_parse(path))


def _find_browser_user_agents_in_tree(tree: ast.Module) -> list[int]:
    hits = {line for line, text in _code_strings_in_tree(tree) if "Mozilla/5.0" in text}
    for node in _nodes(tree):
        if isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "fake_useragent" for alias in node.names):
            hits.add(node.lineno)
        elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "fake_useragent":
            hits.add(node.lineno)
    return sorted(hits)


def _find_hand_rolled_foreground_waits(path: Path) -> list[int]:
    """自己寫「前景在用模型就等」的迴圈（`while` 的條件裡叫 `foreground_recently_active`）。半夜的批次讓路給前景只有
    `gpu_gate.yield_to_foreground` 一份：等多久就照常進行、等了幾秒記一行、不叫 `note_foreground_activity`
    （那會把插話壓住），各寫一份就會有一份忘了上限、一直等下去。只看一次的 `if`（插話讓位、這一批延後）不算。"""
    return _find_hand_rolled_foreground_waits_in_tree(_parse(path))


def _find_hand_rolled_foreground_waits_in_tree(tree: ast.Module) -> list[int]:
    def calls_it(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Call) and ((isinstance(n.func, ast.Name) and n.func.id == "foreground_recently_active")
                                               or (isinstance(n.func, ast.Attribute)
                                                   and n.func.attr == "foreground_recently_active"))
                   for n in ast.walk(node))

    return sorted(node.lineno for node in _nodes(tree) if isinstance(node, ast.While) and calls_it(node.test))


def _find_sqlite_openers(path: Path) -> list[int]:
    """自己拼 articles.db 的路徑，或自己寫 SQLite 的唯讀／immutable 連線參數的字串。

    articles.db 是 WAL 模式、爬蟲一直在寫：要用 `mode=ro`、不能用 `immutable=1`（會看不到還在 WAL 裡的新公告，
    活動排程出過這個錯）。規則寫在註解守不住：改用 immutable 或漏掉 mode=ro 都不會紅。路徑與連線字串只有
    `sys_settings.paths` 一份。只看程式裡的字串常數，docstring 與 log 文案提到檔名不算。"""
    return sorted({
        lineno for lineno, text in _code_strings_in_tree(_parse(path))
        if (text.endswith("articles.db") and not text.endswith("sent_articles.db")) or "mode=ro" in text or "immutable=" in text
    })


#: 保存點的 SQL 語句：SAVEPOINT 名稱、RELEASE [SAVEPOINT] 名稱、ROLLBACK TO [SAVEPOINT] 名稱（f-string 只剩關鍵字也算）。
#: 只認整句長這樣的字串：log 文案、例外訊息裡提到 savepoint 不算，免得誤判擋住啟動 gate
_IDENT = r"[A-Za-z_][A-Za-z0-9_]*"
_SAVEPOINT_STATEMENT = re.compile(
    rf"^(SAVEPOINT(\s+{_IDENT})?|RELEASE\s+SAVEPOINT(\s+{_IDENT})?|RELEASE\s+{_IDENT}"
    rf"|ROLLBACK\s+TO\s+SAVEPOINT(\s+{_IDENT})?|ROLLBACK\s+TO\s+{_IDENT})$",
    re.IGNORECASE,
)


def _find_handwritten_savepoints_in_tree(tree: ast.Module) -> list[int]:
    """自己寫保存點 SQL（SAVEPOINT／RELEASE／ROLLBACK TO）的字串，一句一句看（以分號切開）。保存點的機制只有一份
    （`pg_savepoint`）：失敗要撤回那一段、失敗後也要 RELEASE（不然每壞一筆就多疊一層子交易）、rowcount 要在 RELEASE 之前讀，
    三件各自寫一定有一處漏；在它開的區段裡自己撤回或釋放，它收尾時也會失敗。"""
    return sorted({
        lineno for lineno, text in _code_strings_in_tree(tree)
        if any(_SAVEPOINT_STATEMENT.match(part.strip()) for part in text.split(";"))
    })


def _find_handwritten_savepoints(path: Path) -> list[int]:
    return _find_handwritten_savepoints_in_tree(_parse(path))


def _find_hand_rolled_shared_resources_in_tree(tree: ast.Module) -> list[int]:
    """自己寫「全程式共用一份」：`get_shared_*`／`close_shared_*` 裡用 `global` 改模組變數。只開一次、
    關了不再開這兩件各自寫，總有一份漏掉「關了不再開」，停機時又開一條沒人關的連線，行程退不出去。"""
    return sorted(
        node.lineno for node in _nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and node.name.startswith(("get_shared_", "close_shared_"))
        and any(isinstance(inner, ast.Global) for inner in ast.walk(node))
    )


def _find_hand_rolled_shared_resources(path: Path) -> list[int]:
    return _find_hand_rolled_shared_resources_in_tree(_parse(path))


def _find_market_db_opens_in_tree(tree: ast.Module) -> list[int]:
    """自己開市集資料庫：用到 `MARKET_DB` 這個名字，或程式裡寫了 `market.db` 這個檔名。商品與交易的正本只能經
    `services.market_db` 讀寫：共用一條連線排隊寫入，自己另開一條的話兩邊的寫入會互相等、讀到寫一半的資料。"""
    found = set()
    for node in _nodes(tree):
        if isinstance(node, ast.Name) and node.id == "MARKET_DB":
            found.add(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "MARKET_DB":
            found.add(node.lineno)
        elif isinstance(node, ast.alias) and node.name == "MARKET_DB":
            found.add(getattr(node, "lineno", 0))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.endswith("market.db"):
            found.add(node.lineno)
    return sorted(found)


def _find_market_db_opens(path: Path) -> list[int]:
    return _find_market_db_opens_in_tree(_parse(path))


def _find_user_date_parsing(path: Path) -> list[int]:
    """指令層（接使用者輸入的地方）自己用 strptime／fromisoformat 解析日期。使用者在視窗打的日期一律走
    `utils.user_dates`，全形、各種分隔符號、只寫日期這些寬鬆規則才只有一份。
    只看 commands/：別處的 fromisoformat 多半是讀自己存的 ISO 字串，不是人打的字。"""
    if Path(path).relative_to(SRC_DIR).parts[0] != "commands":
        return []
    return sorted({
        node.lineno for node in _nodes(_parse(path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        and node.func.attr in ("strptime", "fromisoformat")
    })


# 每種送出／寫紀錄各自只准哪些函式呼叫（共用一份白名單時，搬移那段直接送出或寫主頻道紀錄也擋不到）
_RELAY_SENDERS = {
    "publish_to_channel": {"_send_unit", "resend_telegram_by_id"},
    "mark_message_published": {"_send_unit"},
    "mark_not_tracked": {"_skip_if_stale"},
    "moving_deliveries": {"_move_unit", "_record_after_deleted"},
}


def _find_relay_sends_outside_helper(path: Path) -> list[int]:
    """Telegram 轉發端在共用的 `_send_unit` 以外送出或寫發送紀錄。送出前要過濾、紀錄要記實際送到的頻道
    （主頻道或隔離 thread），各寫一份就會有一條路繞過過濾，或把隔離的記成主頻道。
    - `resend_telegram_by_id` 是 /resend_article：指定要強制再送的那一則，不過濾、也不寫發送紀錄，所以只准它送、不准寫紀錄。
    - 搬移（把已在主頻道的移進隔離區）經 `_send_unit` 送；改紀錄（`moving_deliveries`）只准 `_move_unit` 與
      原貼文全刪後重試的 `_record_after_deleted`。
    - 頻道 0（停止追蹤、不算送出）只准發文太久不送的 `_skip_if_stale` 記。"""
    if Path(path).relative_to(SRC_DIR).as_posix() != "services/relay/telegram_relay_service.py":
        return []
    found = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr in _RELAY_SENDERS
                    and owner not in _RELAY_SENDERS[child.func.attr]):
                found.append(child.lineno)
            visit(child, owner)

    visit(_parse(path), None)
    return sorted(found)


_TRADE_THREAD_READERS = {"read_trade_thread", "transcript"}


def _find_trade_thread_reads(path: Path) -> list[int]:
    """交易與商品模組自己翻交易 thread 的歷史。讀交易 thread 一律走 `TradeService.read`（`TradeThreadLog`）：
    讀多少則、哪些訊息算通知或按鈕只在一處（各處各讀各的時，讀太少就會漏）。
    `transcript` 讀的是自由市場的需求貼文，不是交易 thread。"""
    if Path(path).relative_to(SRC_DIR).as_posix() not in (
            "services/community/trade_service.py", "services/community/shop_service.py"):
        return []
    found = []

    def visit(node, owner):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, child.name)
                continue
            if (isinstance(child, ast.Call) and isinstance(child.func, ast.Attribute)
                    and child.func.attr == "history" and owner not in _TRADE_THREAD_READERS):
                found.append(child.lineno)
            visit(child, owner)

    visit(_parse(path), None)
    return sorted(found)


def _string_mentions(*needles: str):
    """找指向特定檔案或工具的字串（說明文字 docstring 不算）。網址或路徑寫在字串裡，
    regex 規則看不到（字串會被遮掉），所以走 AST。"""
    def finder(path: Path) -> list[int]:
        return sorted({line for line, text in _code_strings_in_tree(_parse(path))
                       if any(needle in text for needle in needles)})
    return finder


#: 字典一律走各自的讀寫模組：讀取者各自解析、各自快取的話，使用者手改字典要等 04:00
#: 偵測到新表情才會全部生效；AI 補描述也只能經過「不覆寫人寫的描述」那一關。
_find_emoji_dictionary_paths = _string_mentions("emoji_dictionary.txt")
_find_sticker_dictionary_paths = _string_mentions("sticker_dictionary.txt")
#: 人物卡的表頭標記：讀到它的就是在自己拆檢索回來的人物卡。/askai 與乾爹串各拆一份就會分岔
#: （例如一份只認本人），同一題在兩個場合拿到的卡就不一樣。
_find_persona_card_header_reads = _string_mentions("persona_card_header")
#: Anthropic 的 Files API：做檔的成品留在那邊，內容是乾爹串的。下載前要看上傳上限、交完不論成敗都要刪，
#: 別處自己打就可能下載放不上 Discord 的檔，或漏刪一直留在 Anthropic。
_find_files_api_calls = _string_mentions("/v1/files")


def _find_sleep_until_in_tree(tree: ast.Module) -> list[int]:
    """`asyncio.sleep(...)` 的秒數是從某個時刻算出來的（`.total_seconds()`，直接寫或先存進變數）。

    這是手寫定時排程的特徵：「算出離下一次還有幾秒、睡到那時」。固定間隔的 sleep
    （輪詢、重試、限速）不算，那些不是排程。
    """
    def calls_total_seconds(node: ast.AST) -> bool:
        return any(isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "total_seconds" for n in ast.walk(node))

    hits: set[int] = set()
    for func in _nodes(tree):
        if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        timed: set[str] = set()
        for node in ast.walk(func):
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None \
                    and calls_total_seconds(node.value):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                timed.update(t.id for t in targets if isinstance(t, ast.Name))
        for node in ast.walk(func):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "sleep" and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "asyncio" and node.args):
                continue
            arg = node.args[0]
            if calls_total_seconds(arg) or any(isinstance(n, ast.Name) and n.id in timed for n in ast.walk(arg)):
                hits.add(node.lineno)
    return sorted(hits)


def _find_tool_call_messages(path: Path) -> list[int]:
    """自己組工具呼叫訊息（`{"role": "tool", ...}` 或帶 `tool_call_id` 的 dict）的地方。格式一律走
    `llm.client.tool_calls`：每個 tool_call_id 都要回、id 要對上，少一則後端就拒絕。"""
    found = []
    for node in _nodes(_parse(path)):
        if not isinstance(node, ast.Dict):
            continue
        pairs = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
        role = pairs.get("role")
        if "tool_call_id" in pairs or (isinstance(role, ast.Constant) and role.value == "tool"):
            found.append(node.lineno)
    return sorted(found)


_SPLITTER_NAME = re.compile(r"^_?split\w*(text|content|message)", re.IGNORECASE)


def _find_message_splitters(path: Path) -> list[int]:
    """自己寫「把長文切成 Discord 放得下的多段」的函式。一律走 `utils.discord_content.split_message`：不丟內容、
    優先在換行與空白切、不把暴雷標記 `||` 切壞。"""
    return sorted(
        node.lineno for node in _nodes(_parse(path))
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and _SPLITTER_NAME.match(node.name)
    )


def _find_direct_searxng_queries(path: Path) -> list[int]:
    """直接呼叫 `fetch_web_results` 打 SearXNG 的地方。一律走 `llm.retrievers.web.search_web`：哪類題目用哪組引擎、
    結果太少時換通用引擎補查，都是實測出來的規則，只能有一份。"""
    found = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "fetch_web_results":
                found.append(node.lineno)
    return sorted(found)


def _find_direct_browser_opens(path: Path) -> list[int]:
    """自己叫瀏覽器服務開頁的寫法：呼叫 `camofox_open`／`_open_page`，或讀設定的 `camofox_url`（要自己連它）。
    開哪個網址、多久開一次、每天幾次、哪個引擎停用中都在 `browser_search` 管，繞過去就沒有節流，網址也不再只由
    程式用查詢字組。"""
    found = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in ("camofox_open", "_open_page"):
                found.append(node.lineno)
        elif isinstance(node, ast.Attribute) and node.attr == "camofox_url":
            found.append(node.lineno)
    return sorted(set(found))


def _find_local_web_searches(path: Path) -> list[int]:
    """在這個行程直接查 SearXNG 的寫法：import 或呼叫 `search_web`，或建沒有給 `search=` 的 `WebSearchTools`（沒給就在
    這個行程查）。查 SearXNG 的只有 search-mcp：bot 的網搜一律請它查，引擎暫避、快取、被擋的紀錄才只有一份。"""
    found = []
    for node in _nodes(_parse(path)):
        if isinstance(node, ast.ImportFrom) and any(alias.name == "search_web" for alias in node.names):
            found.append(node.lineno)
        elif isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "search_web":
                found.append(node.lineno)
            elif name == "WebSearchTools" and not any(kw.arg in ("search", None) for kw in node.keywords):
                found.append(node.lineno)       # `**kwargs` 看不出有沒有給，當成有（寧可漏判）
    return sorted(found)


def _url_name(node: ast.AST) -> bool:
    """`url`、`result.url`、`hit_url` 這類名字裡有 url 的變數或屬性。"""
    name = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
    return "url" in name.lower()


def _find_raw_url_dedup_in_tree(tree: ast.AST) -> list[int]:
    hits = []
    for node in _nodes(tree):
        if (isinstance(node, ast.Compare) and any(isinstance(op, (ast.In, ast.NotIn)) for op in node.ops)
                and _url_name(node.left)):
            hits.append(node.lineno)                                    # url not in seen
        elif isinstance(node, ast.DictComp) and _url_name(node.key):
            hits.append(node.lineno)                                    # {r.url: r for r in results}
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "fromkeys"
                and node.args and isinstance(node.args[0], (ast.GeneratorExp, ast.ListComp))
                and _url_name(node.args[0].elt)):
            hits.append(node.lineno)                                    # dict.fromkeys(r.url for r in results)
    return sorted(set(hits))


def _find_raw_url_dedup(path: Path) -> list[int]:
    """網路搜尋的結果自己拿網址字串判斷「是不是同一頁」（`url not in seen`、以網址為鍵的 dict）。同一頁常換個寫法出現
    （http／https、www.、結尾斜線、追蹤參數），字串比對留下兩筆、佔掉名額；一律用 `searxng.merge_results`（結果）或
    `url_key`（只有網址時）。只看網路搜尋的資料夾：別處比網址是在認「這則送過沒」，不是同一頁的判斷。"""
    rel = Path(path).relative_to(SRC_DIR).as_posix()
    if not rel.startswith("llm/retrievers/web/"):
        return []
    return _find_raw_url_dedup_in_tree(_parse(path))


def _find_sleep_until(path: Path) -> list[int]:
    return _find_sleep_until_in_tree(_parse(path))


#: 守則檔路徑在程式裡的叫法：設定欄位（`x.guardrails_path`）與指令模組的常數
_GUARDRAILS_PATH_ATTRS = {"guardrails_path", "guardrails_file_path", "GUARDRAILS_FILE_PATH"}
_GUARDRAILS_PATH_CONSTANTS = {"GUARDRAILS_FILE_PATH"}
_GUARDRAILS_FILE_NAME = "persona_guardrails.txt"


def _find_guardrails_path_uses_in_tree(tree: ast.Module) -> list[int]:
    """守則檔的路徑被拿去做「交給 `persona_system(guardrails=…)`」以外的事：自己讀它、先放進變數、交給別的函式。

    人設的層次（身分 → 守則 → 場合規則 → 範例卡 → 模型補丁）只有 `persona_system` 一份；某個場合自己讀守則檔來拼，
    層次就各寫各的，換模型時的補丁也接不上。守則是每個場合都會帶的那一層，所以看它的路徑流到哪裡。
    只認路徑怎麼被用、不認它出現在一行的哪個位置：只比對「路徑後面接右括號」的話，後面多一個參數就躲得掉，
    合法的呼叫把守則寫在最後一個參數反而被擋。

    不算違規的只有：`persona_system(…, guardrails=<這裡面>)`（含 import 時改的別名）、定義常數的那一行
    （`GUARDRAILS_FILE_PATH = …` 的右邊）、設定類別裡的欄位定義（那是名字，不是取用）。
    程式裡直接寫守則檔檔名的字串也算違規；設定欄位的預設值那一份列在規則的 allowed。
    """
    stackers = {"persona_system"} | {
        alias.asname for node in _nodes(tree) if isinstance(node, ast.ImportFrom)
        for alias in node.names if alias.name == "persona_system" and alias.asname
    }
    fine: set[int] = set()
    for node in _nodes(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name in stackers:
                for keyword in node.keywords:
                    if keyword.arg == "guardrails":
                        fine.update(id(inner) for inner in ast.walk(keyword.value))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, ast.Name) and target.id in _GUARDRAILS_PATH_CONSTANTS for target in targets):
                fine.update(id(inner) for inner in ast.walk(node.value))

    def uses_the_path(node) -> bool:
        if isinstance(node, ast.Attribute):
            return node.attr in _GUARDRAILS_PATH_ATTRS
        return isinstance(node, ast.Name) and node.id in _GUARDRAILS_PATH_CONSTANTS and isinstance(node.ctx, ast.Load)

    hits = {node.lineno for node in _nodes(tree) if uses_the_path(node) and id(node) not in fine}
    hits |= {lineno for lineno, text in _code_strings_in_tree(tree) if text.endswith(_GUARDRAILS_FILE_NAME)}
    return sorted(hits)


def _find_guardrails_path_uses(path: Path) -> list[int]:
    return _find_guardrails_path_uses_in_tree(_parse(path))


def _find_hermes_home_paths_in_tree(tree: ast.Module) -> list[int]:
    """自己指到 Hermes 設定目錄（compose 掛在 bot 的 /hermes）的字串。那裡有 Hermes 的設定、金鑰與記憶，bot 只寫
    SOUL.md，路徑只從 `HermesSettings.soul_path` 拿（那個欄位載入時檢查檔名）。"""
    return sorted({lineno for lineno, text in _code_strings_in_tree(tree) if text == "/hermes" or text.startswith("/hermes/")})


def _find_hermes_home_paths(path: Path) -> list[int]:
    return _find_hermes_home_paths_in_tree(_parse(path))


def _holds_guilds(node: ast.AST) -> bool:
    """取 guilds 的那個物件：`bot`、`client`，或任何 `….bot`、`….client`（`self.bot`、`interaction.client`、`ctx.bot`）。"""
    if isinstance(node, ast.Name):
        return node.id in ("bot", "client")
    return isinstance(node, ast.Attribute) and node.attr in ("bot", "client")


def _find_guild_lists_in_tree(tree: ast.Module) -> list[int]:
    found = set()
    for node in _nodes(tree):
        if isinstance(node, ast.Attribute) and node.attr == "guilds" and _holds_guilds(node.value):
            found.add(node.lineno)
        elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
              and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value == "guilds"):
            found.add(node.lineno)
    return sorted(found)


def _find_guild_lists(path: Path) -> list[int]:
    """直接讀 bot 所在的伺服器清單：`bot.guilds` 這類寫法與 `getattr(…, "guilds")`。走 AST：逐行比對會先遮掉字串，
    `getattr(bot, "guilds", None)` 裡的 "guilds" 看不到。"""
    return _find_guild_lists_in_tree(_parse(path))


def _call_name(node: ast.AST) -> str:
    func = node.func if isinstance(node, ast.Call) else None
    return func.attr if isinstance(func, ast.Attribute) else (func.id if isinstance(func, ast.Name) else "")


_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _own_nodes(scope: ast.AST):
    """`scope`（模組或一個函式）自己的節點，不進巢狀的函式與類別：名字只在同一個函式裡追。"""
    stack = list(ast.iter_child_nodes(scope))
    while stack:
        node = stack.pop()
        yield node
        if not isinstance(node, _SCOPE_NODES):
            stack.extend(ast.iter_child_nodes(node))


def _scopes(tree: ast.Module):
    yield tree
    yield from (n for n in _nodes(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)))


def _bound_names(target: ast.AST) -> set[str]:
    """賦值、迴圈變數、`x.append(…)` 的收件者裡寫到的名字（`a`、`a, b`、`a[i]`、`a.b` 都算寫到 `a`）。"""
    if isinstance(target, (ast.Tuple, ast.List)):
        return set().union(*map(_bound_names, target.elts))
    while isinstance(target, (ast.Subscript, ast.Attribute, ast.Starred)):
        target = target.value
    return {target.id} if isinstance(target, ast.Name) else set()


def _carried_names(scope: ast.AST, carries) -> set[str]:
    """同一個函式裡帶著某種東西的名字：賦值的值、迴圈（含推導式）跑的對象 `carries(值, 已知的名字)` 成立，寫到的名字
    就帶著；`x.append(帶著的)`／`extend`／`add`／`insert` 讓 `x` 也帶著。反覆追到不再變（先收進清單再迴圈也追得到）。"""
    nodes = list(_own_nodes(scope))
    names: set[str] = set()
    while True:
        size = len(names)
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if node.value is not None and carries(node.value, names):
                    names |= set().union(*map(_bound_names, targets))
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)) and carries(node.iter, names):
                names |= _bound_names(node.target)
            elif (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                  and node.func.attr in ("append", "extend", "add", "insert", "appendleft")
                  and any(carries(arg, names) for arg in node.args)):
                names |= _bound_names(node.func.value)
        if len(names) == size:
            return names


def _reads_channel(expr: ast.AST, names: set[str]) -> bool:
    """`expr` 裡有翻頻道（`….history(`／`….pins(`），或用到翻出來的東西（`names`）。"""
    return any((isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute) and n.func.attr in ("history", "pins"))
               or (isinstance(n, ast.Name) and n.id in names) for n in ast.walk(expr))


#: 刪訊息的呼叫：一則（`.delete(`、`delete_message(`）與一次刪一批（`delete_messages(`）
_DELETE_CALLS = ("delete", "delete_message", "delete_messages")


def _deletes(node: ast.AST) -> bool:
    return any(_call_name(n) in _DELETE_CALLS for n in ast.walk(node))


def _find_sweep_delete_loops_in_tree(tree: ast.Module) -> list[int]:
    """翻頻道（`….history(`／`….pins(`）再刪訊息：直接在翻的迴圈裡刪、先把翻的結果存成變數或收進清單再迴圈刪
    （含推導式裡刪、`delete_messages(` 一次刪一批），以及 `….purge(`（Discord 自己翻再刪）。走 AST、同一個函式裡
    追名字：翻與刪在不同行，逐行比對看不到。"""
    found: set[int] = set()
    for scope in _scopes(tree):
        names = _carried_names(scope, _reads_channel)
        for node in _own_nodes(scope):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "purge":
                found.add(node.lineno)
            elif isinstance(node, ast.Call) and _call_name(node) == "delete_messages" and any(
                    _reads_channel(arg, names) for arg in node.args):
                found.add(node.lineno)
            elif isinstance(node, (ast.For, ast.AsyncFor)) and _reads_channel(node.iter, names) and any(
                    _deletes(stmt) for stmt in node.body):
                found.add(node.lineno)
            elif (isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp))
                  and any(_reads_channel(gen.iter, names) for gen in node.generators) and _deletes(node.elt)):
                found.add(node.lineno)
    return sorted(found)


def _find_sweep_delete_loops(path: Path) -> list[int]:
    return _find_sweep_delete_loops_in_tree(_parse(path))


def _fetched_message(expr: ast.AST, names: set[str]) -> bool:
    """`expr` 的值就是 `fetch_message(…)` 拿到的那則（`await` 包著、`a or b`、`a if c else b` 也算），或拿到的名字。
    只看值本身、不看裡面用到什麼：`m.thread` 是另一個東西，刪它不是刪那則訊息。"""
    while isinstance(expr, ast.Await):
        expr = expr.value
    if isinstance(expr, ast.BoolOp):
        return any(_fetched_message(value, names) for value in expr.values)
    if isinstance(expr, ast.IfExp):
        return _fetched_message(expr.body, names) or _fetched_message(expr.orelse, names)
    return (isinstance(expr, ast.Name) and expr.id in names) or _call_name(expr) == "fetch_message"


def _find_fetch_then_delete_in_tree(tree: ast.Module) -> list[int]:
    """先 `fetch_message(…)` 再 `.delete()`：直接接著刪、或先存成變數再刪（同一個函式裡追名字）。"""
    found: set[int] = set()
    for scope in _scopes(tree):
        names = _carried_names(scope, _fetched_message)
        found.update(node.lineno for node in _own_nodes(scope)
                     if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                     and node.func.attr == "delete" and _fetched_message(node.func.value, names))
    return sorted(found)


def _find_fetch_then_delete(path: Path) -> list[int]:
    return _find_fetch_then_delete_in_tree(_parse(path))


def _reads_resolved(node: ast.AST) -> bool:
    """`….resolved` 或 `getattr(…, "resolved", …)`：Discord 跟著回覆一起附上的那則。"""
    if isinstance(node, ast.Attribute) and node.attr == "resolved":
        return True
    return (_call_name(node) == "getattr" and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant)
            and node.args[1].value == "resolved")


def _find_reply_target_reads_in_tree(tree: ast.Module) -> list[int]:
    """同一個檔又讀 Discord 附上的被回覆那則（`resolved`）、又自己 `fetch_message(`：自己寫了一份「回覆指到的那則：
    附上的優先、沒有才讀」。看整個檔：讀的那段常拆成另一個小函式，只看同一個函式抓不到。回 `fetch_message(` 那幾行。"""
    nodes = _nodes(tree)
    if not any(_reads_resolved(node) for node in nodes):
        return []
    return sorted(node.lineno for node in nodes if isinstance(node, ast.Call) and _call_name(node) == "fetch_message")


def _find_reply_target_reads(path: Path) -> list[int]:
    return _find_reply_target_reads_in_tree(_parse(path))


def _find_repost_poster_reads_in_tree(tree: ast.Module) -> list[int]:
    """自己認 bot 的自動轉貼是替誰轉的：`if`／條件式的條件叫 `is_link_repost(`、分支裡讀 `resolved`（原訊息）。
    只看分支：同一個函式先排除轉貼、再讀別的回覆（插話認她掛錯人）是另一件事，不算。"""
    found = []
    for node in _nodes(tree):
        if not isinstance(node, (ast.If, ast.IfExp)) or not any(
                _call_name(n) == "is_link_repost" for n in ast.walk(node.test)):
            continue
        branches = [*node.body, *node.orelse] if isinstance(node, ast.If) else [node.body, node.orelse]
        if any(_reads_resolved(n) for branch in branches for n in ast.walk(branch)):
            found.append(node.lineno)
    return sorted(found)


def _find_repost_poster_reads(path: Path) -> list[int]:
    return _find_repost_poster_reads_in_tree(_parse(path))


def _find_picture_question_words_in_tree(tree: ast.Module) -> list[int]:
    """自己寫一份「在問某張圖」的字詞樣式：程式裡的字串（docstring 不算）同時有「張」「圖」和選項的 `|`。"""
    return sorted({line for line, text in _code_strings_in_tree(tree) if "張" in text and "圖" in text and "|" in text})


def _find_picture_question_words(path: Path) -> list[int]:
    return _find_picture_question_words_in_tree(_parse(path))


def _runs_a_hermes_job(node: ast.AST) -> bool:
    """`….run(`：收件者叫 runner（`runner`、`self.runner`、`deps.runner`），或帶 `on_started=`（HermesJobs 開成時的回呼）。"""
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "run"):
        return False
    receiver = node.func.value
    name = receiver.attr if isinstance(receiver, ast.Attribute) else (receiver.id if isinstance(receiver, ast.Name) else "")
    return name.lower().endswith("runner") or any(k.arg == "on_started" for k in node.keywords)


def _expects_running(node: ast.AST) -> bool:
    """`expect="running"`（或 tuple、list 裡有 "running"）：比對還是跑中才改這件的結果。"""
    if not isinstance(node, ast.keyword) or node.arg != "expect":
        return False
    values = node.value.elts if isinstance(node.value, (ast.Tuple, ast.List, ast.Set)) else [node.value]
    return any(isinstance(v, ast.Constant) and v.value == "running" for v in values)


def _find_hand_rolled_job_recording_in_tree(tree: ast.Module) -> list[int]:
    """自己寫一件 Hermes 工作的單件收尾：同一個函式（含裡面的小函式）裡又叫 runner 的 `.run(`、又用 `expect="running"`
    改這件的結果。回那個函式的行號。"""
    return sorted({
        node.lineno for node in _nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(_runs_a_hermes_job(n) for n in ast.walk(node)) and any(_expects_running(n) for n in ast.walk(node))
    })


def _find_hand_rolled_job_recording(path: Path) -> list[int]:
    return _find_hand_rolled_job_recording_in_tree(_parse(path))


def _find_hand_rolled_notice_lines_in_tree(tree: ast.Module) -> list[int]:
    """自己把本人的門檻換成句子：推導式或迴圈跑的是 `personal_notices(` 的結果（直接叫或先存成變數），裡面叫 `notice_line(`。
    回推導式或迴圈那一行。"""
    def carries(value: ast.AST, names: set[str]) -> bool:
        return any(_call_name(n) == "personal_notices" or (isinstance(n, ast.Name) and n.id in names)
                   for n in ast.walk(value))

    def says(node: ast.AST) -> bool:
        return any(_call_name(n) == "notice_line" for n in ast.walk(node))

    found: set[int] = set()
    for scope in _scopes(tree):
        names = _carried_names(scope, carries)
        for node in _own_nodes(scope):
            if isinstance(node, (ast.ListComp, ast.SetComp, ast.GeneratorExp, ast.DictComp)):
                body = [node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]
                if any(carries(g.iter, names) for g in node.generators) and any(says(b) for b in body):
                    found.add(node.lineno)
            elif (isinstance(node, (ast.For, ast.AsyncFor)) and carries(node.iter, names)
                  and any(says(b) for b in node.body)):
                found.add(node.lineno)
    return sorted(found)


def _find_hand_rolled_notice_lines(path: Path) -> list[int]:
    return _find_hand_rolled_notice_lines_in_tree(_parse(path))


#: 跟一週有關的時間詞（`utils.user_dates.TIME_WORDS` 裡要照週一算的那幾個寫法）
_WEEK_WORDS = ("上週", "上周", "這週", "這周", "本週")


def _names_a_week_word(text: str) -> bool:
    """拿來在句子裡找時間詞的字串：整個就是一個週的時間詞（`"上週" in text`、寫法清單），或是有它的 `|` 樣式。
    「本週完成 3 筆」這種給人看的字不算：看板照週一算這週是另一件事。"""
    return text.strip() in _WEEK_WORDS or ("|" in text and any(word in text for word in _WEEK_WORDS))


def _find_hand_rolled_week_ranges_in_tree(tree: ast.Module) -> list[int]:
    """自己把句子裡的「上週」「這週」換成日期範圍：同一個函式裡有找週的時間詞的字串（docstring 不算）、又叫 `.weekday()`。
    回那個函式的行號。"""
    return sorted({
        node.lineno for node in _nodes(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and any(_call_name(n) == "weekday" for n in ast.walk(node))
        and any(_names_a_week_word(text) for _line, text in _code_strings_in_tree(node))
    })


def _find_hand_rolled_week_ranges(path: Path) -> list[int]:
    return _find_hand_rolled_week_ranges_in_tree(_parse(path))


RULES = [
    Rule(
        name="跑遍 bot 所在的伺服器、拿「主伺服器」（別人把 bot 拉進去的伺服器也在 guilds 裡，排第一個時維護會跑在別人那邊）",
        finder=_find_guild_lists,
        canonical="utils.discord_members.served_guilds(client)（只有群主擁有的伺服器）、main_guild(client)（主伺服器）；"
                  "私訊裡指哪個伺服器用 home_guild",
        # 找出別人的伺服器、私訊群主的那個 cog 本來就要看全部
        allowed={"utils/discord_members.py", "commands/owner_alert_commands.py"},
    ),
    Rule(
        name="在模型更新流程外自行試答或改線上模型價目（跳過候選核價、群主核准或防止重複付費）",
        pattern=r"\b(?:trial_model|write_online_config)\s*\(",
        canonical="services.model_updates.check_daily／execute（排程與管理面板共用的核價、試答、核准和回復）",
        allowed={"services/model_updates.py", "services/hermes_jobs.py", "services/llm_service.py"},
    ),
    Rule(
        name="anthropic 套件（Claude 的官方 SDK）",
        pattern=r"^\s*(import\s+anthropic\b|from\s+anthropic\b)",
        canonical="llm.client.anthropic_client（ClaudeClient；轉換、錯誤分類、金鑰都在那裡，別處不要自己叫套件）",
        allowed={"llm/client/anthropic_client.py"},
    ),
    Rule(
        name="Anthropic 的 Files API（程式執行做出來的檔：讀資訊、下載、刪除）",
        finder=_find_files_api_calls,
        canonical="services.claude_documents.ClaudeFiles（下載前看上傳上限、交完不論成敗都刪、404 算已經刪了；"
                  "刪不掉的由 DocumentOrders.sweep 每小時再刪）",
        allowed={"services/claude_documents.py"},
    ),
    Rule(
        name="製作附件的語意判斷及複核，正式入口共用同一份權限和代判預算",
        pattern=r"\boutput_intent\.classify\s*\(",
        canonical="commands.llm_commands.LLMCommands.decide_output",
        # 本地評估須直接呼叫同一份分類器，不提供代判回呼，也不能建立製作計畫。
        allowed={"commands/llm_commands.py", "scripts/askai_eval/intent.py"},
    ),
    Rule(
        name="付費附件的製作計畫，兩個入口都要先經過共用判斷",
        pattern=r"\bplan_output\s*\(",
        canonical="commands.llm_commands.LLMCommands.decide_output",
        allowed={"services/openai_outputs.py", "commands/llm_commands.py"},
    ),
    Rule(
        name="網路參考圖的檢索與候選清單（共用工具授權、姓名及網址檢查）",
        pattern=r"\b(?:search_images|reference_candidates|reference_query)\s*\(",
        canonical="commands.llm_commands.LLMCommands.pick_reference",
        allowed={"utils/output_intent.py", "llm/retrievers/web/tools.py", "services/openai_images.py",
                 "commands/llm_commands.py"},
    ),
    Rule(
        name="同一批附件重送或改私訊時重建檔案串流",
        pattern=r"\bdiscord\.File\(\s*(?:io\.)?BytesIO\(\s*doc\.data\s*\)",
        canonical="utils.discord_content.attachment_files（檔名與內容依交付順序成對傳入）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="網路參考圖下載與本人確認",
        pattern=r"\b(?:load_candidate|SelectedReference)\s*\(",
        canonical="commands.askai_documents.ReferencePicker（先顯示原圖，再交回原製作入口）",
        allowed={"services/openai_images.py", "commands/askai_documents.py"},
    ),
    Rule(
        name="將文字稿排成 PDF（嵌入中文字型，不載入外部內容）",
        pattern=r"\b(?:from|import)\s+reportlab\b",
        canonical="utils.pdf_document.render（限制字數，交由背景執行緒排版）",
        allowed={"utils/pdf_document.py"},
    ),
    Rule(
        name="檢查 Office 附件裡的 Excel 工作簿",
        finder=_string_mentions("xl/workbook.xml"),
        canonical="utils.office_document.valid（Claude 和 GPT 共用，交檔前檢查工作表和靜態值）",
        allowed={"utils/office_document.py"},
    ),
    Rule(
        name="OpenAI 原生產圖與製檔工具",
        finder=_string_mentions("/v1/images/", "image_generation", "code_interpreter"),
        canonical="services.openai_outputs.native_request（單一授權工具、共用預扣與結算）",
        allowed={"services/openai_outputs.py", "services/openai_images.py", "services/openai_documents.py"},
    ),
    Rule(
        name="OpenAI 做檔的容器存取",
        finder=_string_mentions("/v1/containers/"),
        canonical="services.openai_documents.generate_document（只讀本次工具回應引用的檔案，結束清除）",
        allowed={"services/openai_documents.py"},
    ),
    Rule(
        name="工具名單（誰能用哪些工具；各處各列一份就會跟授權表對不上）",
        finder=_find_tool_name_lists,
        canonical="sys_settings.tool_access（工具表 TOOLS、授權表 settings/tool_access.json 用 allowed_tools 讀；"
                  "Hermes 那邊的名字用 wire_name／wire_names）",
        allowed={"sys_settings/tool_access.py"},
    ),
    Rule(
        name="回答裡有沒有工具呼叫漏成的文字",
        finder=_find_tool_call_text_checks,
        canonical="llm.client.tool_calls.has_tool_call_text（generate_reply 在工具輪之後的每個出口都檢查）",
        allowed={"llm/client/tool_calls.py"},
    ),
    Rule(
        name="讀文章裡的圖：下載網址",
        finder=_find_unchecked_image_downloads,
        canonical="utils.safe_fetch.fetch(allowed=sources.allowed_image_url)＋ public_only_session",
        allowed=set(),
    ),
    Rule(
        name="抓外人寫的網址：每一跳都檢查、只連公開網路、邊讀邊算大小（aiohttp 自己跟轉址就能被帶進內網）",
        finder=_find_unchecked_outbound_fetches,
        canonical="utils.safe_fetch.fetch(session, url, …)，連線用 utils.safe_fetch.public_only_session()",
        # 這幾個連的主機是設定或程式自己組的，不是外人寫的：Hermes、Anthropic（中轉、做檔與 Files API）、OpenAI（產圖與做檔）、SearXNG、
        # 瀏覽器備援的瀏覽器服務（連的是它的控制介面；外面的網頁是瀏覽器在開，不是這個行程）。
        # 爬蟲是另一個容器，本來就是去抓外面的網頁。search-mcp（llm/mcp_server.py）不在這裡：它的讀網頁工具抓的是模型寫的網址
        allowed={"utils/safe_fetch.py", "services/hermes_jobs.py", "services/llm_proxy.py",
                 "services/claude_documents.py", "services/openai_outputs.py", "llm/retrievers/web/searxng.py",
                 "llm/retrievers/web/browser_search.py", "scraper/", "telegram_scraper/"},
    ),
    Rule(
        name="讀文章裡的圖：解開下載來的檔案",
        finder=_find_unrestricted_image_decoding,
        canonical="llm.preprocess.image_slices.decode；縮圖用 fit_for_vision(formats=vision_image.DOWNLOAD_FORMATS)",
        allowed=set(),
    ),
    Rule(
        name="OpenCC 轉換器的載入（簡繁字形）",
        pattern=r"OpenCC\(",
        canonical="utils.chinese_text.opencc_converter(config)；要給人看的字只換錯的字形用 traditional_glyphs",
        allowed={"utils/chinese_text.py"},
    ),
    Rule(
        name="全站時區",
        finder=_find_hardcoded_utc_offsets,
        canonical="sys_settings.time_settings.APP_TZ",
        allowed={
            "sys_settings/time_settings.py",
            # scraper 是獨立容器（掛 ./src/scraper → /app），看不到 sys_settings
            "scraper/tools/extract_fingerprint.py",
            # event_time_parser.SERVER_TZ 是「公告宣告的時區」，不是「本機時區」。
            # 值相同但語意不同，**收斂會出事**——見 AnnouncementTimezoneTests。
            "services/events/event_time_parser.py",
        },
    ),
    Rule(
        name="每天的維護時段（各寫一份，改時段時會有地方沒跟著改）",
        pattern=r"\w*time\(\s*7\s*,\s*30\s*\)",
        canonical="sys_settings.time_settings.in_maintenance(now)（MAINTENANCE_START／MAINTENANCE_END）",
        allowed={"sys_settings/time_settings.py"},
    ),
    Rule(
        name="時區別名（一個東西多個名字＝收斂了等於沒收斂）",
        pattern=r"^\s*_?[A-Z_]*TZ\w* = APP_TZ",
        canonical="直接用 APP_TZ",
        allowed=set(),
    ),
    Rule(
        name="容器掛載點的路徑（寫死 /app、/logs 在容器外就找不到）",
        finder=_find_hardcoded_app_root,
        canonical="sys_settings.paths（APP_ROOT、LOGS_DIR、SETTINGS_DIR、prompt_file()…）",
        allowed={
            "sys_settings/paths.py",
            # 爬蟲是獨立容器（各自掛子目錄到 /app），看不到 sys_settings
            "scraper/",
            "telegram_scraper/",
            "test/",
        },
    ),
    Rule(
        name="settings/runtime/ 底下 bot 寫的 JSON（面板、點名、音樂、價格表、關鍵字監控）的讀寫",
        finder=_find_raw_runtime_json_io,
        canonical="utils.runtime_file.load / save / update（面板走 panel_bump 的 load_runtime / update_runtime）",
        allowed={
            "utils/runtime_file.py",
            # 人手改的 LLM 設定（llm_runtime_config.json），嚴格讀取、缺檔要炸；不是程式寫的狀態
            "sys_settings/llm_settings.py",
            # 爬蟲是獨立容器，看不到 utils
            "scraper/",
            "telegram_scraper/",
            "scripts/",
            "test/",
        },
    ),
    # 連線參數各抄一份的話，要加逾時或換驅動就得每一處都改
    Rule(
        name="pgvector 連線",
        pattern=r"psycopg2\.connect\(",
        canonical="LLMServiceSettings.pgvector_connect()",
        allowed={"sys_settings/llm_settings.py"},
    ),
    Rule(
        name="Postgres 存放的例外轉換：五份各抄一套，測試擋正式庫的擋板也跟著抄、漏了一份",
        pattern=r"splitlines\(\) or \[\s*\]\)\[0\]",   # 字串遮成空白後的 `[""]`
        canonical="utils.pg_store（PgStore、db_errors、describe）",
        allowed={"utils/pg_store.py"},
    ),
    # 少了借出前檢查的那一處：資料庫關掉閒置太久的連線後，下一個拿到那條連線的操作就失敗
    Rule(
        name="LlamaIndex 向量庫（PGVectorStore）的建立：三處各自建，就會有一處漏掉借出前檢查",
        pattern=r"PGVectorStore\.from_params\(",
        canonical="LLMServiceSettings.pgvector_vector_store(table_name=…, embed_dim=…)",
        allowed={"sys_settings/llm_settings.py"},
    ),
    Rule(
        name="取 thread：快取沒有就 fetch、封存的也要拿得到、「不存在」與「暫時失敗」要分開（曾把一次 5xx 當成串被刪而清紀錄重開）",
        pattern=r"\.fetch_channel\(",
        canonical="utils.discord_threads.fetch_thread(client, thread_id, raise_errors=…)",
        allowed={
            "utils/discord_threads.py",
            # 取的是文字頻道不是 thread：Telegram 轉發的主頻道、搬隔離區的一次性腳本
            "services/relay/telegram_relay_service.py",
            "scripts/telegram_move_to_quarantine.py",
            # 取的是論壇頻道本身：建標籤前要最新的標籤清單（快取可能還沒跟上）
            "utils/discord_content.py",
        },
    ),
    Rule(
        name="建論壇標籤（create_tag 或自己拿快取的清單 edit(available_tags=…) 都是整份覆寫，快取沒跟上時後一次會把前一次蓋掉）",
        pattern=r"\.create_tag\(|\bavailable_tags\s*=",
        canonical="utils.discord_content.ensure_forum_tags(forum, names)（找標籤用 find_forum_tags）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="取伺服器成員：先查快取、沒有再向 API 查（快取偶爾漏人，接單曾因此失敗）",
        pattern=r"\bguild\.fetch_member\(",
        canonical="utils.discord_members.resolve_member(guild, user_id)",
        allowed={
            "utils/discord_members.py",
            # 點名刻意只用 API：快取漏人會把還在的人誤判成離開而踢掉
            "services/community/rollcall_service.py",
        },
    ),
    Rule(
        name="實體表名（沒消毒會有 identifier 注入風險）",
        pattern=r'f"data_\{',
        canonical="HybridRetrievalSettings.physical_table() / chat_table() / source_table()",
        allowed={"sys_settings/pgvector_settings.py"},
    ),
    Rule(
        name="prompt 檔 mtime 快取",
        # 字串內容在掃描前會被遮成空白，比對式不能靠引號裡的字：認「名字以 PROMPT_CACHE 結尾的變數被指定成一個 dict」
        pattern=r'^\s*_?\w*PROMPT_CACHE\s*(?::[^=]*)?=\s*\{',
        canonical="utils.hot_files.read_text() / read_json()",
        allowed={"utils/hot_files.py"},
    ),
    Rule(
        name="system 段的人設各層（身分、守則、場合規則、範例卡、模型補丁）只由一個函式疊："
             "各場合自己讀守則檔來拼，層次會各寫各的，換模型時的補丁也接不上",
        finder=_find_guardrails_path_uses,
        canonical="llm.prompt.prompt_builder.persona_system(identity=…, guardrails=…, rules=…, examples=…, model=…)",
        # 守則檔的檔名只寫在設定欄位的預設值
        allowed={"sys_settings/llm_settings.py"},
    ),
    Rule(
        name="人物卡分到 prompt 的哪一段（發問者、被 @ 的人、其他在場的人）：各拆各的，同一題在不同場合拿到的卡就不一樣",
        finder=_find_persona_card_header_reads,
        canonical="llm.persona.persona_card_builder.split_persona_cards(rag_context, asker_id, mentioned_ids)＋mention_hints",
        allowed={
            # 產生表頭、分段的那一份
            "llm/persona/persona_card_builder.py",
            # 插話：卡攤平成一串、截短，不分發問者與被 @ 的人
            "llm/ambient/ambient_reply.py",
            # 精簡版的字數預算：只量第一張卡有多長
            "llm/persona/agent/publish.py",
        },
    ),
    Rule(
        name="bot 行程裡開 HTTP server（uvicorn）：預設會接走 SIGINT、改掉 log 設定，bot 就停不乾淨",
        pattern=r"\buvicorn\.(Server|run)\(",
        canonical="services.hermes_tools.HermesTools（不接停止訊號、不改 log 設定、綁不到 port 不結束 bot）",
        # search-mcp 與爬蟲是自己一個容器、自己一個行程，uvicorn 就是它們的主程式
        allowed={"services/hermes_tools.py", "llm/mcp_server.py", "scraper/"},
    ),
    Rule(
        name="Hermes 的設定目錄（掛在 bot 的 /hermes）：bot 只能寫 SOUL.md，那裡另有 Hermes 的設定、金鑰與記憶",
        finder=_find_hermes_home_paths,
        canonical="sys_settings.hermes_settings.HermesSettings.soul_path ＋ services.hermes_jobs.write_soul",
        allowed={"sys_settings/hermes_settings.py"},
    ),
    Rule(
        name="模組 logger 一律用 __name__（分類與去向寫在 settings/logging.json）",
        finder=_find_named_module_loggers,
        canonical="logging.getLogger(__name__)",
        # discord_bot.py 以 script 執行（__name__ 是 __main__），明確命名成 discord_bot；
        # scraper 是獨立容器、有自己的 utils/logger.py；scripts 是手動執行的 CLI 工具
        allowed={"discord_bot.py", "scraper/", "scripts/"},
    ),
    Rule(
        name="prompt 裡認人的錨點（名字#尾碼）",
        finder=_find_handwritten_person_anchors,
        canonical="llm.preprocess.person_anchor.label() / suffix()",
        allowed={"llm/preprocess/person_anchor.py"},
    ),
    Rule(
        name="模型寫的文字送出前拿掉照抄的「名字#尾碼」只有一份：自己比對 #數字 的話，撞號加長的尾碼、名字要對到同一個人、"
             "網址裡的 # 不動這幾條各寫各的，會把「工單#1234」當成人，或漏掉加長的尾碼",
        finder=_find_hand_rolled_anchor_patterns,
        canonical="llm.persona.member_names.strip_reply_anchors(text, guild, mention_ids=)"
                  "（比對本身是 person_anchor.strip_anchors；有沒有像錨點的地方 person_anchor.has_anchor）",
        # 叫人的判斷、出網查詢字的檢查、聊天搜尋工具認人在 finder 裡放行（只放行那個變數或函式）
        allowed={"llm/preprocess/person_anchor.py"},
    ),
    Rule(
        name="群友的 Discord 名字（顯示名稱、伺服器暱稱、全域名稱）",
        pattern=r"\.global_name\b|\.nick\b",
        canonical="llm.persona.member_names.member_names_from_guild()",
        # 名字要從同一處讀：04:00 維護發布精簡版時的名字表、收群內流行語時擋群友名字、白天的名字對照與找人，才會一致
        allowed={"llm/persona/member_names.py"},
    ),
    Rule(
        name="查 X 貼文（syndication CDN）",
        finder=_find_syndication_urls,
        canonical="utils.link_fix.fetch_tweet / llm.preprocess.tweet_context.expand_tweets",
        allowed={"utils/link_fix.py"},
    ),
    Rule(
        name="分辨 X 貼文的影片、動圖與照片",
        finder=_find_tweet_media,
        canonical="utils.link_fix.tweet_media",
        allowed={"utils/link_fix.py"},
    ),
    Rule(
        name="壓掉訊息的連結預覽（壓了 Discord 就清空那則的預覽；替代網址還沒長出預覽就壓，群友什麼都看不到）",
        pattern=r"\bsuppress\s*=\s*True",
        canonical="services.relay.link_repost.repost_fixed_links（轉貼長出預覽才壓原訊息的）",
        allowed={"services/relay/link_repost.py"},
    ),
    Rule(
        name="連結預覽的標記 `[預覽：…]`（存進向量庫、給模型看、判斷前拿掉要同一個寫法）",
        finder=_find_preview_markers,
        canonical="llm.preprocess.emoji_text_utils.preview_text／preview_marker／strip_preview_markers",
        allowed={"llm/preprocess/emoji_text_utils.py"},
    ),
    Rule(
        name="讀寫自訂表情字典",
        finder=_find_emoji_dictionary_paths,
        canonical="llm.preprocess.emoji_dictionary.entries() / fill()",
        allowed={"llm/preprocess/emoji_dictionary.py"},
    ),
    Rule(
        name="讀寫別的伺服器的貼圖字典",
        finder=_find_sticker_dictionary_paths,
        canonical="llm.preprocess.sticker_dictionary.lookup() / add()",
        allowed={"llm/preprocess/sticker_dictionary.py"},
    ),
    Rule(
        name="不用 print 記錄（只會出現在 docker logs，不會進 log 檔）",
        pattern=r"(?<![\w.])print\(",
        canonical="logging.getLogger(__name__)",
        # scraper 是獨立容器；scripts 是手動執行的 CLI 工具。
        # telegram_scraper 也是獨立容器，但它用 logger（log_config.py 由入口設定）
        allowed={"scraper/", "scripts/"},
    ),
    Rule(
        name="爬蟲下載 Telegram 媒體（卡住偵測）",
        pattern=r"\.download_media\(",
        canonical="telegram_scraper.media_download.fetch_media_file",
        # Telethon 的 download_media 沒有逾時，照片曾卡 1～1.6 小時、整輪補掃跟著停；一律經過卡住偵測
        allowed={"telegram_scraper/media_download.py"},
    ),
    Rule(
        name="中央氣象署測站日報（查詢與製檔共用站名、單位和缺測規則）",
        finder=_string_mentions("codis.cwa.gov.tw", "report_month"),
        canonical="llm.retrievers.web.search.search_daily_temperature（經由網路搜尋工具）",
        allowed={"llm/retrievers/web/search.py"},
    ),
    Rule(
        name="讀外人寫的網頁：標頭、大小上限、時限、解碼與抽內文（讀網頁工具與夜間核對網頁佐證各寫一份時，Hermes 讀得到的引文程式對不上）",
        pattern=r"\bpage_text\b|\bPAGE_ACCEPT\b|\bwebpage_(?:max_bytes|timeout_seconds|read_timeout_seconds)\b",
        canonical="services.search.text.read_page(session, url) → WebPage（session 用 utils.safe_fetch.public_only_session()）",
        allowed={"services/search/text.py", "utils/safe_fetch.py", "sys_settings/search_settings.py"},
    ),
    Rule(
        name="像瀏覽器的請求標頭（識別字串過時被擋時，各寫一份的只會改到其中一處）",
        finder=_find_browser_user_agents,
        canonical="utils.safe_fetch.browser_headers(accept=)",
        # link_fix 帶的是 Discord 自己抓預覽的識別字串（照 Discord 看到的預覽判斷），不是假裝瀏覽器。
        # 爬蟲是另一個容器，讀不到 utils
        allowed={"utils/safe_fetch.py", "utils/link_fix.py", "scraper/", "telegram_scraper/"},
    ),
    Rule(
        name="顯示卡排程與跨行程等待標記",
        finder=_string_mentions("LEMONADE_GPU_LOCK_PATH", "lemonade_gpu.lock", "gpu_priority"),
        canonical="llm.client.gpu_gate.gpu_priority(Priority) 與 gpu_exclusive",
        allowed={"llm/client/gpu_gate.py"},
    ),
    Rule(
        name="忙碌時由原發問者決定是否付費代判",
        pattern=r"\b(?:gpu_choice|decide_wait)\b",
        canonical="commands.askai_documents.gpu_choice（兩入口共用本人確認）",
        allowed={"commands/askai_documents.py", "commands/llm_commands.py", "commands/sponsor_commands.py"},
    ),
    Rule(
        name="半夜的批次讓路給前景（等到前景沒在用模型；等太久照常進行）",
        finder=_find_hand_rolled_foreground_waits,
        canonical="llm.client.gpu_gate.yield_to_foreground(label, grace_seconds=)",
        allowed={"llm/client/gpu_gate.py"},
    ),
    Rule(
        name="Discord 上傳單檔上限（離上限留一點餘裕）",
        pattern=r"filesize_limit\s*-\s*512|DEFAULT_FILE_SIZE_LIMIT_BYTES",
        canonical="utils.discord_content.upload_limit（頻道、伺服器）／DM_UPLOAD_LIMIT（私訊）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="回覆某則訊息、那則不在了換下一則",
        pattern=r"fail_if_not_exists\s*=\s*True",
        canonical="utils.discord_content.ReplySender（寫明 fail_if_not_exists=True 的回覆重送只走這一份）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="爬蟲存媒體檔（已有完整的檔不重抓、中斷不傷舊檔）",
        pattern=r"\bdownload_with_stall_guard\(",
        canonical="telegram_scraper.media_download.fetch_media_file",
        # Telethon 對已存在的路徑是當場清空再寫：同一個檔被另一則訊息再下載時，一中斷舊檔就毀了
        allowed={"telegram_scraper/media_download.py"},
    ),
    Rule(
        name="取模型回答的最後一行結論（去思考區塊與照抄格式的前綴）",
        finder=_find_think_block_parsing,
        canonical="llm.prompt.answer_line.final_line",
        allowed={"llm/prompt/answer_line.py"},
    ),
    Rule(
        name="從模型回答裡切出 JSON（去思考區塊、圍欄、前後的說明）",
        finder=_find_json_slicing,
        canonical="llm.prompt.answer_line.json_value",
        allowed={"llm/prompt/answer_line.py"},
    ),
    Rule(
        name="功能開關（開／關、off／dry_run／on）",
        finder=_find_switch_fields,
        canonical="settings/switches.json（名稱、預設、允許的值：sys_settings.switches.Switches）",
        allowed={"sys_settings/switches.py"},
    ),
    Rule(
        name="寫 config.json",
        finder=_find_config_json_writes,
        canonical="ChannelConfig.update_config（重讀最新內容、只改這次的 key、安全寫入加備份）",
        allowed={"utils/utils.py"},
    ),
    Rule(
        name="整則只有連結的判斷（純連結、純表情、純貼圖要同一套標準）",
        finder=_find_hand_rolled_link_only_checks,
        canonical="llm.preprocess.emoji_text_utils.is_link_only／is_emoji_or_symbol_only",
        allowed={
            "llm/preprocess/emoji_text_utils.py",
            # 爬蟲是獨立容器，判斷的是網頁上的連結，不是聊天訊息
            "scraper/",
        },
    ),
    Rule(
        name="每天最多做幾次的計數（換日歸零）",
        finder=_find_hand_rolled_daily_quotas,
        canonical="utils.daily_quota.DailyQuota",
        allowed=set(),
    ),
    Rule(
        name="讀影片長度（ffprobe）",
        finder=_find_ffprobe_calls,
        canonical="utils.media_probe.probe_duration",
        allowed={"utils/media_probe.py"},
    ),
    Rule(
        name="原始訊息表的「誰刪的」只在寫入與給模型看的那兩處讀寫：只有作者自己刪的能講、管理員刪的與不知道的一律不給，"
             "這條篩選只有一份（別處自己查已刪的訊息給模型，會把管理員刪掉的東西講出來）",
        pattern=r"deleted_by",
        canonical="llm.storage.deleted_and_edited.deleted_context(guild, channel, tz=…, asked=…)",
        allowed={"llm/storage/raw_message_store.py", "llm/storage/deleted_and_edited.py"},
    ),
    Rule(
        name="Discord 附件、連結預覽的圖給模型：先抓代理的縮小版、不行才抓原檔、10 MB、縮圖、拆幀丟執行緒只有一份"
             "（自己 read() 再拆幀，大一點的 GIF 就整張丟掉、還卡住主流程）",
        pattern=r"extract_key_frames\(",
        canonical="llm.preprocess.vision_image.fetch_for_vision(session, remote_image(附件或預覽上的圖))",
        # Telegram 過濾拆的是自己下載到硬碟的檔案，不是 Discord 上的圖
        allowed={"llm/preprocess/vision_image.py", "services/relay/telegram_filter.py"},
    ),
    Rule(
        name="一輪給模型看的圖：收哪幾張、額度（張數、動圖、總幀數）、沒抓到的記在哪一則只有一份（插話、/askai、乾爹串"
             "各寫一份時，乾爹串沒有動圖與幀數上限、抓不到也不講，/askai 聊天紀錄的圖一張都不收）",
        pattern=r"\bfetch_for_vision\(",
        canonical="llm.preprocess.vision_image.gather_pictures(Gathered(PictureBudget(…)), [PictureSource／PictureGroup…])",
        allowed={"llm/preprocess/vision_image.py"},
    ),
    Rule(
        name="一則訊息貼了哪幾張可看的圖只有一份：`(圖)` 標記、收圖、「哪幾則有圖卻沒附」要數得一樣，各自掃附件就會對不起來；"
             "貼成網址的圖要一起算",
        finder=_find_attachment_only_picture_counts,
        canonical="llm.preprocess.vision_image.posted_pictures(msg)（附件 vision_attachments＋貼成網址的圖 is_linked_picture）",
        # /askai 附圖選項的那一個附件、插話的內容閘在 finder 裡放行（只放行那兩個函式）
        allowed={"llm/preprocess/vision_image.py"},
    ),
    Rule(
        name="嵌入算不算貼成網址的圖只認一次：預覽那邊讓出來、收圖那邊卻認不得，就會收兩次或漏收",
        finder=_find_picture_embed_checks,
        canonical="llm.preprocess.vision_image.is_linked_picture(msg, embed)",
        # /askai 評估腳本照快照造假的 Tenor 嵌入（種類 gifv），不是在認種類
        allowed={"llm/preprocess/vision_image.py", "scripts/askai_eval/harness.py"},
    ),
    Rule(
        name="推特 GIF 的轉檔網址怎麼認、抓那支 mp4 時每一跳放哪些網址只有一份（轉檔網址是群友寫的，各認各的就可能有一份"
             "沒擋 `url=` 指到別處，變成叫 bot 去抓任意網址）；看 `gifconvert`、`tweet_video` 兩個字",
        finder=_find_tweet_gif_links,
        canonical="llm.preprocess.vision_image.remote_image（認網址 tweet_gif_video、每一跳檢查 is_tweet_gif_mp4；"
                  "抓與拆幀在 fetch_for_vision）",
        allowed={"llm/preprocess/vision_image.py"},
    ),
    Rule(
        name="一輪要收哪幾則的圖（把訊息包成出處、照表分段收、同一則只收一次、收滿就停）只有一份：三個入口各寫一份時，"
             "同一則的圖收兩次、收滿了還往回讀 Discord、「剛貼的」各認各的",
        finder=_find_hand_rolled_picture_tables,
        canonical="llm.preprocess.vision_image.gather_pictures(Gathered(PictureBudget(…)), [PictureSource／PictureGroup…])"
                  "（訊息貼的圖用 attached_source／PictureGroup 包；剛貼的 own_run、這幾個人貼的 posts_by）",
        # /askai 附圖選項那一個函式在 finder 裡放行（只放行那個函式）
        allowed={"llm/preprocess/vision_image.py"},
    ),
    Rule(
        name="一則訊息有沒有暴雷記號只有一份：連結預覽、貼成網址的圖、等預覽各認各的，就會一邊給模型看、另一邊遮起來",
        finder=_find_spoiler_mark_checks,
        canonical="llm.preprocess.vision_image.has_spoiler_marks(msg)",
        allowed={"llm/preprocess/vision_image.py"},
    ),
    Rule(
        name="等 Discord 替訊息長出預覽只有一份：各寫一份時哪幾種不用等（X、暴雷、已經有預覽、`<網址>`、按掉預覽）"
             "會各認各的",
        finder=_find_hand_rolled_preview_waits,
        canonical="llm.preprocess.chat_line.await_link_previews(訊息們, seconds=, reposted=)"
                  "（自動轉貼等自己轉貼的預覽是例外：要確定壓不壓原預覽，時間到還讀一次 API）",
        # 共用的那一份與自動轉貼那一份在 finder 裡放行（只放行那兩個函式）
        allowed=set(),
    ),
    Rule(
        name="跑子行程（ffmpeg 這類）：每一處都要有逾時、逾時要收掉行程（轉發一次只處理一則，卡住整條就停）",
        pattern=r"create_subprocess_exec\(|create_subprocess_shell\(|subprocess\.(?:run|Popen|check_output)\(",
        canonical="utils.media_probe.run_process(cmd, timeout=…)（媒體用同一個函式 run_media_tool）",
        allowed={"utils/media_probe.py", "scraper/", "telegram_scraper/"},
    ),
    Rule(
        name="開 articles.db：路徑與唯讀連線字串只有一份（mode=ro、不用 immutable）",
        finder=_find_sqlite_openers,
        canonical="sys_settings.paths.sqlite_readonly_uri(path)（articles.db 的路徑用 ARTICLES_DB）",
        allowed={"sys_settings/paths.py", "scraper/", "telegram_scraper/"},
    ),
    Rule(
        name="交易裡的保存點：撤回失敗的那段、失敗後也收掉保存點，機制只有一份",
        finder=_find_handwritten_savepoints,
        canonical="sys_settings.llm_settings.pg_savepoint(cur, name)",
        allowed={"sys_settings/llm_settings.py", "scraper/", "telegram_scraper/"},
    ),
    Rule(
        name="全程式共用一份的資源（資料庫連線）：只開一次、停機關掉後不再開，機制只有一份",
        finder=_find_hand_rolled_shared_resources,
        canonical="utils.shared_resource.SharedResource(name, open, close)（對外照舊包成 get_shared_*／close_shared_*）",
        allowed={"utils/shared_resource.py", "scraper/", "telegram_scraper/"},
    ),
    Rule(
        name="市集資料庫（商品與交易的正本）只經一個模組讀寫",
        finder=_find_market_db_opens,
        canonical="services.market_db（MarketDB、get_shared_market_db）",
        allowed={"services/market_db.py", "sys_settings/paths.py"},
    ),
    Rule(
        name="指令的管理員限制：has_permissions 擋下時回英文錯誤還記一筆 ERROR",
        pattern=r"checks\.has_permissions\(",
        canonical="utils.discord_members.require_access(interaction, admin_only=True)（或 permission=…）",
        allowed=set(),
    ),
    Rule(
        name="Telegram 轉發送出與寫發送紀錄",
        finder=_find_relay_sends_outside_helper,
        canonical="MessageRelayWorker._send_unit（送出前由呼叫端過濾、決定去向）",
        allowed=set(),
    ),
    Rule(
        name="解除 thread 封存",
        finder=_find_thread_unarchive,
        canonical="utils.discord_threads.reopen_thread（取得 thread 用 fetch_thread）",
        # 收成 reopen_thread 之前就有的寫法：改到哪個檔就換掉、從這裡移除
        allowed={
            "utils/discord_threads.py",
            "commands/community_lookup_commands.py",
            "services/relay/bahamut_monitor.py",
        },
    ),
    Rule(
        name="官方公告原文網址",
        finder=_find_hardcoded_article_urls,
        canonical="services.source_urls.official_article_url()",
        allowed={"services/source_urls.py"},
    ),
    Rule(
        name="對公告、FB、論壇文章做關鍵字搜尋",
        finder=_find_content_keyword_search,
        canonical="services.search（SearchIndex.search／fetch）",
        # VersionDateResolver 找的是固定格式的公告（維護預告、第二期卡池），不是給人搜尋
        allowed={"services/events/event_scheduler.py"},
    ),
    Rule(
        name="名次融合（RRF）",
        pattern=r"def\s+_?\w*rrf\w*\s*\(",
        canonical="utils.rank_fusion（rrf_score／fuse_rankings）",
        allowed={"utils/rank_fusion.py"},
    ),
    Rule(
        name="從官網公告 HTML 取圖片網址（相對路徑要補成官方媒體站）",
        finder=_find_img_tag_lookups,
        canonical="services.source_urls.official_image_urls(html)",
        # 爬蟲是獨立容器，看不到 services；它解析的是別的網站
        allowed={"services/source_urls.py", "scraper/"},
    ),
    Rule(
        name="官方媒體站的網域（公告圖片的相對路徑補成完整網址）",
        finder=_find_official_media_domain,
        canonical="services.source_urls.OFFICIAL_MEDIA_BASE",
        allowed={"services/source_urls.py", "scraper/"},
    ),
    Rule(
        name="巴哈單一樓層網址",
        finder=_find_hardcoded_bahamut_floor_urls,
        canonical="services.source_urls.bahamut_floor_url()",
        allowed={"services/source_urls.py"},
    ),
    Rule(
        name="Discord 頻道、thread、訊息的網址（自己拼的網址各寫一份，格式一改就要找遍全專案）",
        finder=_find_hand_built_discord_urls,
        canonical="utils.discord_content.channel_url（只有 id 時）／物件的 jump_url；連結字用 masked_link",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="讀交易 thread 的歷史",
        finder=_find_trade_thread_reads,
        canonical="TradeService.read（services.community.trade_service.TradeThreadLog）",
        allowed=set(),
    ),
    Rule(
        name="解析使用者在視窗打的日期／時間",
        finder=_find_user_date_parsing,
        canonical="utils.user_dates.parse_user_date / parse_user_datetime",
        # 點名讀的是自己存在 runtime 檔的 ISO 截止時間、狀態面板讀的是備份腳本寫的 ISO 時刻，都不是人打的字
        allowed={"commands/rollcall_commands.py", "commands/admin_status.py"},
    ),
    Rule(
        name="頻道沒綁定的判斷（比對 ChannelConfig.DEFAULT_ID）",
        pattern=r"[!=]=\s*ChannelConfig\.DEFAULT_ID",
        canonical="ChannelConfig.get_configured_id()／同步版 configured_id()（沒綁定回 None）",
        # 收成 get_configured_id 之前就有的寫法：改到哪個檔就換掉、從這裡移除
        allowed={
            "utils/utils.py",
            "services/community/member_welcome.py",
            "llm/ambient/ambient_reply.py",
            "llm/ambient/ambient_diary.py",
            "commands/periodic_reminder_commands.py",
            "commands/management_commands.py",
            "commands/community_lookup_commands.py",
        },
    ),
    Rule(
        name="工具呼叫的訊息格式（assistant 的 tool_calls、role: tool 的回覆、解析工具參數）",
        finder=_find_tool_call_messages,
        canonical="llm.client.tool_calls（assistant_message／tool_message／call_name_and_arguments／parse_arguments）",
        allowed={"llm/client/tool_calls.py"},
    ),
    Rule(
        name="把長文切成 Discord 放得下的多段",
        finder=_find_message_splitters,
        canonical="utils.discord_content.split_message",
        allowed={
            "utils/discord_content.py",
            # 搜尋索引的切段是給向量用的（有重疊、每段帶標題），不是切訊息
            "services/search/chunking.py",
            # 巴哈轉發的 embed 切段（第一段放標題、首段與後續段上限不同）：共用版之前就有的，改到再搬
            "services/relay/bahamut_monitor.py",
        },
    ),
    Rule(
        name="網路搜尋（SearXNG 的引擎路由與結果太少時補查）",
        finder=_find_direct_searxng_queries,
        canonical="llm.retrievers.web.search_web",
        allowed={"llm/retrievers/web/"},
    ),
    Rule(
        name="請無頭瀏覽器開頁（網搜的瀏覽器備援；節流、停用、網址怎麼組只有一份）",
        finder=_find_direct_browser_opens,
        canonical="llm.retrievers.web.browser_search.search（交給 tools.search_with_fallback(browser=)）",
        allowed={"llm/retrievers/web/browser_search.py"},
    ),
    Rule(
        name="bot 的網路搜尋（查 SearXNG 的只有 search-mcp 那個行程）",
        finder=_find_local_web_searches,
        canonical="llm.retrievers.intel.client.remote_search_web（工具用 WebSearchTools(search="
                  "services.llm_proxy.remote_web_search(charge))）",
        # search-mcp 的 internet_search 與網搜評估（量引擎品質，直接打 SearXNG）在這個行程查
        allowed={"llm/retrievers/web/", "llm/mcp_server.py"},
    ),
    Rule(
        name="網路搜尋的結果：同一頁只留一筆（換個寫法的網址也是同一頁）",
        finder=_find_raw_url_dedup,
        canonical="llm.retrievers.web.searxng.merge_results（結果）／url_key（只有網址時）",
        allowed={"llm/retrievers/web/searxng.py"},
    ),
    Rule(
        name="定時排程（算出離下一次還有幾秒、睡到那時）",
        finder=_find_sleep_until,
        canonical="utils.due_loop.run_due_loop（tick 回傳下一次的時刻）",
        allowed=set(),
    ),
    Rule(
        name="指令一律用斜線（前綴指令是一般訊息，會被當聊天存進向量庫）",
        pattern=r"@(?:commands|bot)\.command\(",
        canonical="@app_commands.command（discord.app_commands）",
        allowed=set(),
    ),
    Rule(
        name="通知群主要人介入（私訊＋「重新偵測」按鈕、機器人狀態）",
        pattern=r"def\s+notify_owner_\w+\s*\(",
        canonical="utils.owner_alerts.emit(kind, key, text)（一行通知用 inform；重測與狀態在 owner_alert_commands 登記）",
        allowed=set(),
    ),
    Rule(
        name="切段後自己逐則送（第一則回應、其餘 followup 的流程每處都少一半）",
        pattern=r"for [\w, ]+ in (?:enumerate\()?split_message\(",
        canonical="utils.utils.safe_send_interaction_text（回互動的長清單）／utils.discord_content.send_model_text（模型寫的文字）",
        allowed={"utils/utils.py", "utils/discord_content.py"},
    ),
    Rule(
        name="換畫面自己判斷回應過沒、自己清 content／embed（面板上每一處都會少寫一半）",
        pattern=r"\.(?:edit_message|edit_original_response)\(content=None, embed=None, view=",
        canonical="utils.discord_content.edit_screen(interaction, view=…)（embed 版面板給 embed=）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="面板上一次操作做壞了救回畫面（try／except Exception 加救援再加 HTTPException）",
        pattern=r"救援畫面也改不了",
        canonical="utils.discord_content.guarded_screen(interaction, label, run, rescue=…, log=logger)",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="把頻道綁定寫進 config.json（會繞過綁定後動作）",
        finder=_find_channel_binding_writes,
        canonical="settings.channel_registry.apply(setting, bot=, guild=, channel=)／unbind(setting, bot=, guild=)／登記的 setting.apply_input（表單類、清單類）",
        allowed={"settings/channel_registry.py"},
    ),
    Rule(
        name="照 id 刪一則訊息（找不到算已經刪了、其他錯誤記警告；各寫一份時總有一份漏接其中一種）",
        pattern=r"get_partial_message\(.*\)\.delete\(",
        canonical="utils.discord_content.delete_message(channel, message_id, what=, log=)",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="先 fetch_message 再刪（多打一次 API；找不到、刪不掉、連線斷各寫一份時總有一份漏接）",
        finder=_find_fetch_then_delete,
        canonical="utils.discord_content.delete_message(channel, message_id, what=, log=)（只有 id 就照 id 刪，不先讀）",
        # 沒有例外：要先看內容才決定刪不刪的，翻頻道的用 sweep_bot_messages、照 id 的讀完照樣交給 delete_message
        allowed=set(),
    ),
    Rule(
        name="讀回覆指到的那則（Discord 附上的優先、沒有才讀；各寫一份時，有的漏看附上的那份多打 API、有的漏接連線錯誤、"
             "已刪的也白讀一次）：同一個檔又讀 reference.resolved 又自己 fetch_message",
        finder=_find_reply_target_reads,
        canonical="utils.discord_content.referenced_message(channel, reference, cached=, what=, log=)"
                  "（只有 id 時 message_by_id）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="bot 的自動轉貼是替誰轉的（/askai 的聊天行標記與收圖各認一次時，一處認得原貼者、一處當成 bot 的）",
        finder=_find_repost_poster_reads,
        canonical="llm.preprocess.chat_line.repost_poster(msg)",
        allowed={"llm/preprocess/chat_line.py"},
    ),
    Rule(
        name="「在問某張圖」的字詞（插話與 /askai 各寫一份時，一邊加了字、另一邊照舊，同一句話一邊收別人的圖一邊不收）",
        finder=_find_picture_question_words,
        canonical="llm.preprocess.chat_line.asks_about_a_picture(text)",
        allowed={"llm/preprocess/chat_line.py"},
    ),
    Rule(
        name="翻頻道找 bot 自己的某種訊息再逐則刪（頻道不在、讀不到、缺權限、沒有成員快取、刪不掉，各寫一份時總有一份接錯）"
             "：在翻的迴圈裡刪、先存成變數或收進清單再刪、purge",
        finder=_find_sweep_delete_loops,
        canonical="utils.discord_content.sweep_bot_messages(channel, pick, what=, limit=, pins=, skip=, me=, log=) → Swept"
                  "（幾次的合起來用 merge_swept）",
        allowed={"utils/discord_content.py"},
    ),
    Rule(
        name="背景任務：結果被丟掉的 create_task（沒人留參照、失敗沒人知道）",
        finder=_find_discarded_create_task,
        canonical="utils.background_tasks.spawn（該一直跑的迴圈用 supervise）",
        allowed={
            # 獨立容器，看不到 utils
            "scraper/",
            "telegram_scraper/",
        },
    ),
    Rule(
        name="限時拿 GPU 閘門：只限制等的時間（整段包進 timeout 會在做到一半時放掉閘門，執行緒裡的工作卻還在跑）",
        pattern=r"enter_async_context\(\s*(self\.)?_?(gate|gpu_exclusive|stream_exclusive)\(",
        canonical="llm.client.gpu_gate.wait_at_most(gate, seconds)（等不到丟 GpuBusy）",
        allowed={"llm/client/gpu_gate.py"},
    ),
    Rule(
        name="照後端名字分支（各家寫法散在服務層時，Ollama 那段送的思考開關與上下文長度對方根本收不到，也沒人發現）",
        finder=_find_backend_branching,
        canonical="llm.client.backend_admin（admin_for、chat_style_for、snapshot_probes）",
        allowed={
            # 哪家用哪個、各家自己的事
            "llm/client/backend_admin.py",
            "llm/client/lemonade_admin.py",
            "llm/client/ollama_admin.py",
            # 設定檔允許的後端名稱
            "sys_settings/llm_settings.py",
        },
    ),
    Rule(
        name="直接叫後端載入、卸載模型（閘門外動模型會擠掉格子；換模型時顯示卡放不下，後端會清空全部模型）",
        finder=_find_direct_model_load_unload,
        canonical="LLMService：設定檔 backends.<後端>.swap_in_models 換入、release_model 讓出顯示卡、held_backend 載入卸載與換角色"
                  "（都拿著 GPU 閘門）、pin_model 釘選",
        allowed={
            "services/llm_service.py",
            # 各家 admin 自己的載入、卸載與自癒重開
            "llm/client/backend_admin.py",
            "llm/client/lemonade_admin.py",
            "llm/client/ollama_admin.py",
            # embedding、重排模型推自己的載入選項：不佔對話模型的格子，換模型不動它們
            "llm/client/embedding_client.py",
            "services/search/rerank.py",
        },
    ),
    Rule(
        name="自己打後端的模型清單、顯示卡用量（第二份就會有第二套「類型怎麼推、卡剩多少」）",
        finder=_find_backend_inventory_endpoints,
        canonical="llm.client.lemonade_admin.LemonadeAdmin.inventory（經 LLMService.backend_inventory）",
        allowed={"llm/client/lemonade_admin.py"},
    ),
    Rule(
        name="拿著閘門改模型（載入、卸載、釘選、換角色）不經模型常駐（會繞過維護時段、格子、停用、退回）",
        finder=_find_model_changes_outside_residency,
        canonical="services.model_residency.ModelResidency（每分鐘的常駐檢查、主控台「模型」的勾選與換角色）",
        allowed={"services/model_residency.py", "services/llm_service.py"},
    ),
    Rule(
        name="拿著閘門送請求卻沒照 gate_model 決定送哪顆（排隊時選的舊名照送，後端會把換下來的模型載回來）",
        finder=_find_gated_sends_without_gate_model,
        canonical="services.llm_service.LLMService.gate_model（拿到閘門之後、送出之前叫）",
        allowed=set(),
    ),
    Rule(
        name="自己寫 LLM runtime 設定檔（整份重寫會把手寫的排版洗掉、蓋掉群主剛存的；沒驗證寫壞了整份不採用）",
        finder=_find_runtime_config_writes,
        canonical="sys_settings.llm_settings.update_llm_runtime_config（只改這次的鍵、保留排版、驗證、換名前比對、備份）",
        allowed={"sys_settings/llm_settings.py"},
    ),
    Rule(
        name="自己寫「讀最新內容、改、寫回」會被手改的檔（缺檔照寫會只剩這次改的、換名前沒再比會蓋掉剛存的、沒有鎖會互相蓋掉）",
        finder=_find_hand_rolled_rewrites,
        canonical="utils.safe_write.update_text（讀最新、transform、換名前再比、照路徑的鎖；換名之後不丟「沒寫」）",
        allowed={
            "utils/safe_write.py",
            # 身分檔整份由 bot 產生，讀只為比對內容有沒有變，不是照舊內容改
            "services/hermes_jobs.py",
        },
    ),
    Rule(
        name="交給 Hermes 的長工作自己寫單件收尾（跑、記 run id、照用量帳記花費、比對還是跑中才改結果）：研究與夜間各寫一份時，"
             "一份出錯往外丟、一份吞掉，研究組報告出錯還會把做完、花了錢的那件收掉並標成失敗",
        finder=_find_hand_rolled_job_recording,
        canonical="services.hermes_jobs.run_recorded（出錯往不往外丟給 reraise=）",
        allowed={"services/hermes_jobs.py"},
    ),
    Rule(
        name="自己把本人的額度門檻換成句子（personal_notices 再逐一 notice_line，六處各寫一份）",
        finder=_find_hand_rolled_notice_lines,
        canonical="services.claude_usage.notice_lines(notices, user_id)",
        allowed={"services/claude_usage.py"},
    ),
    Rule(
        name="對話自行拼裝夜間知識（插話、乾爹串與 /askai 的名字排除、查詢失敗處理要一致）",
        pattern=r"\b(?:knowledge_lines|timeline_lines)\s*\(",
        canonical="llm.ambient.ambient_knowledge.knowledge_for_reply",
        allowed={"llm/ambient/ambient_knowledge.py"},
    ),
    Rule(
        name="自己把「上週」「這週」換成日期範圍（研究與夜間資料庫各寫一份，週的算法、「上周」這類寫法要兩邊一起改）",
        finder=_find_hand_rolled_week_ranges,
        canonical="utils.user_dates.time_words／word_range（「最近」幾天由呼叫端給）",
        allowed={"utils/user_dates.py"},
    ),
]


def _source_files():
    for path in Path(SRC_DIR).rglob("*.py"):
        rel = str(path.relative_to(SRC_DIR))
        if rel.startswith("test/") or "__pycache__" in rel:
            continue
        yield rel, path


def _code_lines(path: Path) -> list[tuple[int, str]]:
    """回傳 (行號, 只剩程式碼的該行)——註解與一般字串遮成空白。f-string 的固定部分照樣看得到：
    Python 3.12 起 f-string 拆成 FSTRING_* token、不算 STRING，「實體表名」那條 pattern 靠這點才比得到。

    用 `tokenize` 而不是「開頭是不是 #」：說明文字裡本來就會提到被禁的樣式
    （例如 docstring 寫「不要自己 psycopg2.connect(...)」），用行首判斷會誤判，
    而**誤判會讓容器啟動 gate 紅掉**，比漏判更難收拾。
    """
    src = path.read_text(encoding="utf-8")
    lines = src.splitlines()
    masked = list(lines)
    try:
        with tokenize.open(path) as fh:
            tokens = list(tokenize.generate_tokens(fh.readline))
    except (tokenize.TokenError, SyntaxError, UnicodeDecodeError):
        return list(enumerate(lines, 1))
    for tok in tokens:
        if tok.type not in (tokenize.COMMENT, tokenize.STRING):
            continue
        (r1, c1), (r2, c2) = tok.start, tok.end
        for row in range(r1, r2 + 1):
            i = row - 1
            if i >= len(masked):
                break
            line = masked[i]
            start = c1 if row == r1 else 0
            end = c2 if row == r2 else len(line)
            masked[i] = line[:start] + " " * (end - start) + line[end:]
    return list(enumerate(masked, 1))


def _scan_rules(files, rules: list[Rule]) -> dict[Rule, list[str]]:
    """按檔案共用語法樹和遮罩文字，按規則分組回報，留住每一條違規的檔名與行號。"""
    offenders = {rule: [] for rule in rules}
    for rel, path in files:
        lines = None
        try:
            for rule in rules:
                if rule.allows(rel):
                    continue
                if rule.finder is not None:
                    hits = rule.finder(path)
                else:
                    if lines is None:
                        lines = _code_lines(path)
                    assert rule.pattern is not None
                    hits = (i for i, line in lines if rule.pattern.search(line))
                offenders[rule].extend(f"{rel}:{i}" for i in hits)
        finally:
            # 下一輪可能在同一路徑驗證修改後的原始碼。
            _parse.cache_clear()
            _nodes.cache_clear()
            _code_strings_in_tree.cache_clear()
    return offenders


class NoReinventedWheelsTests(unittest.TestCase):
    """掃原始碼而非列舉模組——列舉只擋得住今天存在的檔案，掃描連明天新增的也擋。"""

    def test_every_shared_component_has_one_source(self):
        for rule, offenders in _scan_rules(_source_files(), RULES).items():
            with self.subTest(rule=rule.name):
                self.assertEqual(
                    offenders, [],
                    f"「{rule.name}」只能有一個來源（{rule.canonical}）；"
                    f"以下自己造了一份：{offenders}",
                )

    def test_shared_scan_preserves_lines_exemptions_and_fresh_reads(self):
        """兩條規則讀同一批字串也都能報錯，允許的目錄不影響其他規則，重掃要看到已修好的檔案。"""
        rules = [
            Rule("字串", "共用", {"allowed/"}, finder=_string_mentions("marker")),
            Rule("字尾", "共用", set(), finder=_string_mentions("ker")),
            Rule("變數", "共用", set(), pattern=r"marker"),
        ]
        with tempfile.TemporaryDirectory() as folder:
            first, second = Path(folder) / "a.py", Path(folder) / "b.py"
            first.write_text('"""marker"""\nvalue = "marker"\nmarker = None\n', encoding="utf-8")
            second.write_text('value = "marker"\n', encoding="utf-8")
            files = [("a.py", first), ("allowed/b.py", second)]
            found = _scan_rules(iter(files), rules)
            self.assertEqual(found[rules[0]], ["a.py:2"])
            self.assertEqual(found[rules[1]], ["a.py:2", "allowed/b.py:1"])
            self.assertEqual(found[rules[2]], ["a.py:3"])
            second.write_text("value = None\n", encoding="utf-8")
            self.assertEqual(_scan_rules(files[1:], rules), {rule: [] for rule in rules})


class TimezoneGuardTests(unittest.TestCase):
    """守衛自己的守衛：證明「換個 import 別名」躲不掉。

    真實漏網：`discord_bot.py` 的日記排程寫成 `_tz(_td(hours=8))`
    （`timezone as _tz` / `timedelta as _td`），regex 版守衛完全沒反應，違規就這樣
    綠燈躺著。這一組釘住 AST 版——**沒有它，哪天有人把 finder「簡化」回 regex，
    一樣不會有任何測試變紅**，漏網的寫法又會溜過去。
    """

    def test_catches_plain_form(self):
        src = "from datetime import timezone, timedelta\nTZ = timezone(timedelta(hours=8))\n"
        self.assertEqual(_find_hardcoded_utc_offsets_in_source(src), [2])

    def test_catches_aliased_form(self):
        """真實漏網的那一種。"""
        src = (
            "from datetime import timezone as _tz, timedelta as _td\n"
            "DIARY_TZ = _tz(_td(hours=8))\n"
        )
        self.assertEqual(_find_hardcoded_utc_offsets_in_source(src), [2])

    def test_catches_module_attribute_form(self):
        src = "import datetime as dt\nTZ = dt.timezone(dt.timedelta(hours=8))\n"
        self.assertEqual(_find_hardcoded_utc_offsets_in_source(src), [2])

    def test_ignores_timedelta_used_as_duration(self):
        """`timedelta(hours=8)` 當「時間長度」是完全合法的，不可以誤判。"""
        src = "from datetime import timedelta\nGRACE = timedelta(hours=8)\n"
        self.assertEqual(_find_hardcoded_utc_offsets_in_source(src), [])

    def test_ignores_timezone_utc(self):
        src = "from datetime import timezone\nUTC = timezone.utc\n"
        self.assertEqual(_find_hardcoded_utc_offsets_in_source(src), [])


class LinkOnlyFinderTests(unittest.TestCase):
    """「整則只有連結」規則的偵測器本身：抓 all(...)／any(...) 裡的 startswith(http)（單一字串與 tuple），不抓單純驗網址的 startswith。"""

    def _scan(self, src):
        return _find_link_only_checks_in_tree(ast.parse(src))

    def test_catches_plain_and_tuple_forms(self):
        src = (
            "def a(s):\n    return all(t.startswith('http://') or t.startswith('https://') for t in s.split())\n"
            "def b(s):\n    return any(t.startswith(('http://', 'https://')) for t in s.split())\n"
        )
        self.assertEqual(self._scan(src), [2, 4])

    def test_ignores_plain_url_validation(self):
        src = "def ok(url):\n    return url.startswith('https://') and 'x' in url\n"
        self.assertEqual(self._scan(src), [])


class SharedResourceFinderTests(unittest.TestCase):
    """「共用一份的資源只有一套機制」規則的偵測器：抓 get_shared_*／close_shared_* 裡的 global，放過包一層的寫法。"""

    def _scan(self, src):
        return _find_hand_rolled_shared_resources_in_tree(ast.parse(src))

    def test_catches_hand_rolled_accessors(self):
        src = (
            "_db = None\n"
            "async def get_shared_db():\n"
            "    global _db\n"
            "    return _db\n"
            "def close_shared_db():\n"
            "    global _db\n"
        )
        self.assertEqual(self._scan(src), [2, 5])

    def test_allows_wrapping_the_shared_resource(self):
        src = (
            "_shared = SharedResource('db', _open, _close)\n"
            "async def get_shared_db():\n"
            "    return await _shared.get()\n"
            "def helper():\n"
            "    global _other\n"
        )
        self.assertEqual(self._scan(src), [])


class MarketDBFinderTests(unittest.TestCase):
    """「市集資料庫只經一個模組」規則的偵測器：名字、import、結尾是 market.db 的字串都抓；句子中間提到檔名的說明文字不抓。"""

    def _scan(self, src):
        return _find_market_db_opens_in_tree(ast.parse(src))

    def test_catches_name_import_and_file_name(self):
        src = (
            "from sys_settings.paths import MARKET_DB\n"
            "import aiosqlite\n"
            "db = aiosqlite.connect(str(MARKET_DB))\n"
            "other = aiosqlite.connect('services/market.db')\n"
            "x = paths.MARKET_DB\n"
        )
        self.assertEqual(self._scan(src), [1, 3, 4, 5])

    def test_ignores_docstrings_and_other_names(self):
        src = '"""市集資料庫在 market.db 以外的說明。"""\nfrom sys_settings.paths import MARKET_BACKUP_DIR\n'
        self.assertEqual(self._scan(src), [])


class DiscordUrlFinderTests(unittest.TestCase):
    """「Discord 網址只由 channel_url 組」規則的偵測器：一般字串與 f-string 都抓，說明文字與註解不算。"""

    def _scan(self, src):
        return _find_hand_built_discord_urls_in_tree(ast.parse(src))

    def test_catches_plain_and_f_strings(self):
        src = (
            "a = 'https://discord.com/channels/1/2'\n"
            "b = f'[看]( https://discord.com/channels/{g}/{t})'\n"
            "c = channel_url(g, t)\n"
            "d = 'https://discordapp.com/channels' + f'/{g}/{t}'\n"
        )
        self.assertEqual(self._scan(src), [1, 2, 4])

    def test_ignores_docstrings_and_comments(self):
        src = '"""網址長得像 https://discord.com/channels/g/t。"""\n# https://discord.com/channels/x/y\nx = 1\n'
        self.assertEqual(self._scan(src), [])


class SweepDeleteLoopFinderTests(unittest.TestCase):
    """「翻頻道再逐則刪只走 sweep_bot_messages」規則的偵測器：翻最近的訊息或釘選、迴圈裡刪的都抓，先存成變數、
    先收進清單、推導式裡刪、一次刪一批、purge 也抓；只翻不刪的、照 id 刪不翻的、交給 sweep_bot_messages 的不抓。"""

    def _scan(self, src):
        return _find_sweep_delete_loops_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_history_and_pins_loops_that_delete(self):
        src = """
            async def a(channel):
                async for m in channel.history(limit=50):
                    if m.author.id == 1:
                        await m.delete()
            async def b(channel):
                async for m in channel.pins():
                    await delete_message(channel, m.id, what="x")
            async def c(channel, pins):
                async for m in channel.pins() if pins else channel.history(limit=5):
                    await channel.get_partial_message(m.id).delete()
        """
        self.assertEqual(self._scan(src), [3, 7, 10])

    def test_catches_history_kept_in_a_variable_or_a_list_and_purge(self):
        src = """
            async def a(channel):
                messages = channel.history(limit=50)
                async for m in messages:
                    await m.delete()
            async def b(thread):
                found = []
                async for m in thread.history(limit=None):
                    if m.author.id == 1:
                        found.append(m)
                for m in found:
                    await m.delete()
            async def c(channel):
                stale = [m async for m in channel.pins() if m.author.id == 1]
                ids = [m.id for m in stale]
                for mid in ids:
                    await delete_message(channel, mid, what="x")
            async def d(channel):
                await channel.purge(limit=10, check=lambda m: m.author.id == 1)
            async def e(channel):
                old = [m async for m in channel.history(limit=5)]
                await channel.delete_messages(old)
                await asyncio.gather(*(m.delete() for m in old))
        """
        self.assertEqual(self._scan(src), [4, 11, 16, 19, 22, 23])

    def test_ignores_loops_that_only_read_or_delete_by_id(self):
        src = """
            async def a(thread):
                found = []
                async for m in thread.history(limit=None):
                    found.append(m)
                for m in found:
                    await m.edit(view=None)
            async def b(channel, ids):
                for mid in ids:
                    await delete_message(channel, mid, what="x")
            async def c(channel):
                return await sweep_bot_messages(channel, pick, what="x", pins=True)
            async def d(channel, found):
                async for m in channel.history(limit=5):
                    found.append(m.id)
            async def e(channel, found):
                for m in found:
                    await m.delete()
        """
        self.assertEqual(self._scan(src), [], "名字只在同一個函式裡追：別的函式收的清單不算")


class FetchThenDeleteFinderTests(unittest.TestCase):
    """「照 id 刪一則只走 delete_message」規則的偵測器（先讀再刪那半）：`fetch_message` 直接接 `.delete()`、
    先存成變數（含 `a or await …fetch_message(…)`）再刪都抓；讀了只改、刪讀到的別的東西、照 id 刪的不抓。"""

    def _scan(self, src):
        return _find_fetch_then_delete_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_direct_and_stored_fetches(self):
        src = """
            async def a(channel, mid):
                await (await channel.fetch_message(mid)).delete()
            async def b(channel, mid):
                old = await channel.fetch_message(mid)
                await old.delete()
            async def c(thread, sent, mid):
                try:
                    msg = sent.get(mid) or await thread.fetch_message(mid)
                    again = msg
                    await again.delete()
                except discord.NotFound:
                    pass
        """
        self.assertEqual(self._scan(src), [3, 6, 11])

    def test_ignores_edits_other_objects_and_deleting_by_id(self):
        src = """
            async def a(channel, mid):
                msg = await channel.fetch_message(mid)
                await msg.edit(view=None)
                await msg.thread.delete()
            async def b(channel, mid):
                await delete_message(channel, mid, what="x")
            async def c(channel, message):
                await message.delete()
        """
        self.assertEqual(self._scan(src), [])


class ReplyTargetReadFinderTests(unittest.TestCase):
    """「讀回覆指到的那則只走 referenced_message」規則的偵測器：同一個檔讀了 `resolved`（屬性或 getattr）又自己
    `fetch_message(` 就抓，讀的那段拆成另一個函式也抓；只讀附上的、只照 id 讀的不抓。"""

    def _scan(self, src):
        return _find_reply_target_reads_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_reading_the_attached_copy_and_fetching_in_one_file(self):
        src = """
            async def a(msg):
                resolved = msg.reference.resolved
                return resolved or await msg.channel.fetch_message(msg.reference.message_id)
            async def b(channel, reference):
                found = getattr(reference, "resolved", None)
                return found or await _read(channel, reference.message_id)
            async def _read(channel, mid):
                return await channel.fetch_message(mid)
        """
        self.assertEqual(self._scan(src), [4, 9])

    def test_ignores_files_that_only_do_one_of_them(self):
        self.assertEqual(self._scan("""
            def a(msg):
                return getattr(getattr(msg, "reference", None), "resolved", None)
        """), [])
        self.assertEqual(self._scan("""
            async def a(thread, mid):
                return await thread.fetch_message(mid)
            def b(inputs):
                return inputs.resolved_question
        """), [])


class RepostPosterFinderTests(unittest.TestCase):
    """「轉貼替誰轉的只走 repost_poster」規則的偵測器：條件是 `is_link_repost(` 的 `if`／條件式、分支裡讀 `resolved`
    （屬性或 getattr）就抓；先排除轉貼、分支外才讀別的回覆的不抓。"""

    def _scan(self, src):
        return _find_repost_poster_reads_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_reading_the_original_inside_a_repost_branch(self):
        src = """
            def a(msg):
                return (getattr(getattr(msg.reference, "resolved", None), "author", None)
                        if is_link_repost(msg) else None)
            def b(msg):
                if is_link_repost(msg):
                    return msg.reference.resolved.author
                return msg.author
        """
        self.assertEqual(self._scan(src), [3, 6])

    def test_ignores_ruling_reposts_out_before_reading_another_reply(self):
        src = """
            def a(replied):
                if replied.author.id != 1 or is_link_repost(replied):
                    return ""
                return getattr(getattr(replied, "reference", None), "resolved", None)
        """
        self.assertEqual(self._scan(src), [])


class PictureQuestionWordsFinderTests(unittest.TestCase):
    """「在問某張圖只走 asks_about_a_picture」規則的偵測器：字串裡有「張」「圖」與 `|` 的樣式就抓；docstring、
    只有其中幾個的字串不抓。"""

    def _scan(self, src):
        return _find_picture_question_words_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_a_pattern_of_picture_words(self):
        src = """
            import re
            WORDS = re.compile(r"這張|上面那張圖|截圖")
        """
        self.assertEqual(self._scan(src), [3])

    def test_ignores_docstrings_and_other_strings(self):
        src = """
            def a():
                \"\"\"這張|那張圖 的說明。\"\"\"
                return "這張圖" + "a|b"
        """
        self.assertEqual(self._scan(src), [])


class JobRecordingFinderTests(unittest.TestCase):
    """「單件收尾只走 run_recorded」規則的偵測器：同一個函式（含裡面的小函式）裡叫 runner 的 `.run(`（或帶 `on_started=`）、
    又用 `expect="running"`（含 tuple）就抓；只有其中一樣的不抓。"""

    def _scan(self, src):
        return _find_hand_rolled_job_recording_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_running_and_finishing_a_job_in_one_function(self):
        src = """
            async def a(self, job):
                result = await self.runner.run(spec)
                store.update(job.job_id, expect="running", status="done")
            async def b(deps, job_id):
                async def finish(status):
                    deps.jobs.update(job_id, expect=("running",), status=status)
                result = await deps.jobs_api.run(spec, on_started=save)
                await finish("done")
        """
        self.assertEqual(self._scan(src), [2, 5])

    def test_ignores_one_without_the_other(self):
        src = """
            async def a(self, job):
                return await self.runner.run(spec)
            def b(store, job):
                store.update(job.job_id, expect="queued", status="running")
                store.update(job.job_id, expect="running", status="interrupted")
            def c(loop):
                return loop.run(main())
        """
        self.assertEqual(self._scan(src), [])


class NoticeLinesFinderTests(unittest.TestCase):
    """「本人的門檻換成句子只走 notice_lines」規則的偵測器：推導式或迴圈跑 `personal_notices(` 的結果（直接或先存成變數）、
    裡面叫 `notice_line(` 就抓；自己組一個 Notice 再叫 `notice_line(`、只挑門檻不換句子的不抓。"""

    def _scan(self, src):
        return _find_hand_rolled_notice_lines_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_comprehensions_and_loops_over_personal_notices(self):
        src = """
            def a(notices, uid):
                return [notice_line(n) for n in personal_notices(notices, uid)]
            def b(order):
                mine = personal_notices(order.notices, order.user)
                return [*(cu.notice_line(n) for n in mine)]
            def c(notices, uid, lines):
                for n in personal_notices(notices, uid):
                    lines.append(notice_line(n))
        """
        self.assertEqual(self._scan(src), [3, 6, 8])

    def test_ignores_a_single_notice_and_plain_filtering(self):
        src = """
            def a(user, used):
                return notice_line(Notice(f"user:{user}", 1.0, used, 10.0))
            def b(notices, uid):
                return [n.scope for n in personal_notices(notices, uid)]
            def c(notices):
                return [notice_line(n) for n in notices]
        """
        self.assertEqual(self._scan(src), [])


class WeekRangeFinderTests(unittest.TestCase):
    """「上週、這週的日期範圍只走 utils.user_dates」規則的偵測器：同一個函式裡拿週的時間詞在句子裡找（`in`、寫法清單、
    `|` 樣式）、又叫 `.weekday()` 就抓；docstring 提到、給人看的字裡有「本週」、只有其中一樣的不抓。"""

    def _scan(self, src):
        return _find_hand_rolled_week_ranges_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_week_words_with_weekday(self):
        src = """
            def a(text, today):
                if "上周" in text:
                    return today - timedelta(days=today.weekday() + 7)
            def b(text, now):
                if any(word in text for word in ("這週", "本週")):
                    return now.date() - timedelta(days=now.weekday())
            def c(text, today):
                if re.search(r"上週|上周", text):
                    return today.weekday()
        """
        self.assertEqual(self._scan(src), [2, 5, 8])

    def test_ignores_docstrings_labels_and_one_without_the_other(self):
        src = """
            def a(today):
                \"\"\"「上週」換成日期範圍。\"\"\"
                return today - timedelta(days=today.weekday())
            def b():
                return "本週新升的知識"
            def c(now, done):
                monday = now.date() - timedelta(days=now.weekday())
                return f"本週完成 {done}"
            def d(text):
                return "上週" in text
        """
        self.assertEqual(self._scan(src), [])


class GuildListFinderTests(unittest.TestCase):
    """「跑遍伺服器、拿主伺服器只走 served_guilds／main_guild」規則的偵測器：屬性與 getattr 兩種寫法都抓。"""

    def _scan(self, src):
        return _find_guild_lists_in_tree(ast.parse(src))

    def test_catches_attribute_and_getattr_forms(self):
        src = (
            "for g in bot.guilds: pass\n"
            "x = self.bot.guilds[0]\n"
            "y = interaction.client.guilds\n"
            "z = list(getattr(bot, 'guilds', None) or [])\n"
            "w = served_guilds(bot)\n"
            "v = guild.members\n"
        )
        self.assertEqual(self._scan(src), [1, 2, 3, 4])

    def test_ignores_docstrings_and_comments(self):
        src = '"""不直接用 `bot.guilds`、`getattr(bot, "guilds")`。"""\n# bot.guilds\nx = 1\n'
        self.assertEqual(self._scan(src), [])


class BrowserHeaderFinderTests(unittest.TestCase):
    """「像瀏覽器的標頭只有一份」規則的偵測器：字串裡的識別字串與 fake_useragent 的 import 都抓，說明文字不算。"""

    def _scan(self, src):
        return _find_browser_user_agents_in_tree(ast.parse(src))

    def test_catches_hand_written_agents_and_the_library(self):
        src = (
            "HEADERS = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/127.0'}\n"
            "ua = f'Mozilla/5.0 (X11; Linux x86_64; rv:{major}.0)'\n"
            "from fake_useragent import UserAgent\n"
            "import fake_useragent\n"
            "headers = browser_headers()\n"
        )
        self.assertEqual(self._scan(src), [1, 2, 3, 4])

    def test_ignores_docstrings_and_comments(self):
        src = '"""以前寫死 Mozilla/5.0 的識別字串。"""\n# Mozilla/5.0\nx = browser_headers(accept=PAGE_ACCEPT)\n'
        self.assertEqual(self._scan(src), [])


class ForegroundWaitFinderTests(unittest.TestCase):
    """「讓路給前景只有一份」規則的偵測器：自己寫的等待迴圈抓、只看一次的 if 不抓。"""

    def _scan(self, src):
        return _find_hand_rolled_foreground_waits_in_tree(ast.parse(src))

    def test_catches_wait_loops(self):
        src = (
            "async def f():\n"
            "    while stream_busy() or foreground_recently_active(30):\n"
            "        await asyncio.sleep(2)\n"
            "    while gpu_gate.foreground_recently_active(grace):\n"
            "        await asyncio.sleep(2)\n"
        )
        self.assertEqual(self._scan(src), [2, 4])

    def test_one_off_checks_and_the_shared_helper_pass(self):
        src = (
            "async def f():\n"
            "    if stream_busy() or foreground_recently_active(30):\n"
            "        return None\n"
            "    await yield_to_foreground('label', grace_seconds=30)\n"
            "    while queue:\n"
            "        queue.pop()\n"
        )
        self.assertEqual(self._scan(src), [])


class DirectModelLoadFinderTests(unittest.TestCase):
    """「直接叫後端載入、卸載模型」規則的偵測器：抓得到的寫法、刻意不抓的寫法都釘住。"""

    def _scan(self, src):
        return _find_direct_model_load_unload_in_tree(ast.parse(src))

    def test_catches_admin_calls_with_or_without_to_thread(self):
        src = (
            "admin.load(model_name='m', recipe_options={}, timeout=1)\n"
            "await asyncio.to_thread(self._client.admin.unload, model='m')\n"
            "admin.ensure_loaded(model='m', options={})\n"
            "self.admin.restart(model='m')\n"
            "await asyncio.to_thread(self._client.admin.pin, model='m')\n"
        )
        self.assertEqual(sorted(self._scan(src)), [1, 2, 3, 4, 5])

    def test_unrelated_load_calls_pass(self):
        src = (
            "data = json.load(fp)\n"
            "model.load(path)\n"
            "svc.release_model('m')\n"
        )
        self.assertEqual(self._scan(src), [])


class InventoryEndpointFinderTests(unittest.TestCase):
    """「自己打後端的模型清單、顯示卡用量」規則的偵測器。"""

    def test_catches_the_endpoints_in_code_strings(self):
        src = 'requests.get(host + "/api/v1/system-stats")\nurl = f"{host}/api/v1/models"\n'
        self.assertEqual(_find_backend_inventory_endpoints_in_tree(ast.parse(src)), [1, 2])

    def test_docstrings_and_other_paths_pass(self):
        src = 'def f():\n    """讀 /api/v1/models 的那層在 lemonade_admin。"""\n    get("/api/v1/health")\n'
        self.assertEqual(_find_backend_inventory_endpoints_in_tree(ast.parse(src)), [])


class ModelChangeFinderTests(unittest.TestCase):
    """「拿著閘門改模型不經模型常駐」規則的偵測器。"""

    def test_catches_holding_the_backend_and_pinning(self):
        src = "async with llm.held_backend('x', gate_seconds=1) as s:\n    pass\nawait self._llm.pin_model('m', pinned=False)\n"
        self.assertEqual(_find_model_changes_outside_residency_in_tree(ast.parse(src)), [1, 3])

    def test_other_calls_and_the_word_in_strings_pass(self):
        src = "x = 'held_backend('\nawait llm.backend_inventory()\nmodel.pin(1)\n"
        self.assertEqual(_find_model_changes_outside_residency_in_tree(ast.parse(src)), [])


class GatedSendFinderTests(unittest.TestCase):
    """「拿著閘門送請求卻沒經 gate_model」規則的偵測器。"""

    def _scan(self, src):
        return _find_gated_sends_without_gate_model_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_gated_sends_without_gate_model(self):
        src = """
        async def a(self):
            async with stream_exclusive():
                await self._client.chat_completion(model=m)
        async def b(self):
            async with wait_at_most(gpu_exclusive("probe"), 5):
                await asyncio.to_thread(check, model)
        async def c(self):
            async with contextlib.AsyncExitStack() as stack:
                lease = await stack.enter_async_context(wait_at_most(self._gate("hermes"), 5))
                await self._client.chat_completion_raw(body)
        """
        self.assertEqual(self._scan(src), [3, 6, 9])

    def test_gate_model_inside_or_no_send_passes(self):
        src = """
        async def a(self):
            async with stream_exclusive():
                live = self.gate_model(model)
                await send(live)
        async def b(self):
            async with gpu_exclusive("swap:" + model):
                await self._swap_round(model, jobs)
        async def c(self):
            async with lock:
                await self._client.chat_completion(model=m)
        """
        self.assertEqual(self._scan(src), [])


class RuntimeConfigWriteFinderTests(unittest.TestCase):
    """「自己寫 LLM runtime 設定檔」規則的偵測器。"""

    def _scan(self, src):
        return _find_runtime_config_writes_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_writes_aimed_at_the_config(self):
        src = """
        replace_text(LLM_RUNTIME_CONFIG_PATH, text, backup_dir=b)
        Path(self.settings.llm_runtime_model_path).write_text(text)
        with open(llm_runtime_config, "w") as f:
            pass
        update_text(LLM_RUNTIME_CONFIG_PATH, transform, backup_dir=b)
        """
        self.assertEqual(sorted(self._scan(src)), [2, 3, 4, 6])

    def test_writing_another_file_in_the_same_module_passes(self):
        src = """
        def write_soul(target, text):
            replace_text(target, text, backup_dir=default_backup_dir())
        cfg = load_llm_runtime_config(LLM_RUNTIME_CONFIG_PATH)
        dump.write_text(json.dumps(prompt))
        with open(llm_runtime_config) as f:
            pass
        """
        self.assertEqual(self._scan(src), [])


class HandRolledRewriteFinderTests(unittest.TestCase):
    """「自己寫讀最新、改、寫回」規則的偵測器。"""

    def _scan(self, src):
        return _find_hand_rolled_rewrites_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_reading_then_replacing_the_same_file(self):
        src = """
        def add(path):
            raw = path.read_text(encoding="utf-8")
            replace_text(path, raw + "x", backup_dir=b)

        def edit(name):
            with open(name) as f:
                data = json.load(f)
            safe_write.replace_text(name, json.dumps(data), backup_dir=b)
        """
        self.assertEqual(self._scan(src), [4, 9])

    def test_ignores_whole_writes_and_other_files(self):
        src = """
        def write_soul(target, text):
            replace_text(target, text, backup_dir=b)

        def copy(src, dst):
            raw = src.read_text()
            replace_text(dst, raw, backup_dir=b)
        """
        self.assertEqual(self._scan(src), [])


class ToolNameListFinderTests(unittest.TestCase):
    """「工具名單只在授權表」的偵測器：兩個以上的工具名、任何一個 Hermes 那邊的工具名列在一起都抓；只有一個工具名、
    拿常數組的、不是工具名的不抓。"""

    def _scan(self, src):
        return _find_tool_name_lists_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_hand_written_tool_lists(self):
        src = """
            ONLY = ("internet_search", "read_webpage")
            CHAT = ("mcp__intel__search",)
            if name in {"search", "fetch"}:
                pass
            ok = frozenset(["chat_search", "web_search"])
        """
        self.assertEqual(self._scan(src), [2, 3, 4, 6])

    def test_single_names_constants_and_other_words_pass(self):
        src = """
            KIND_ORDER = ("discord_perm", "scraper", "web_search", "gpu_lock")
            pair = (WEB_TOOL, INTEL_SEARCH)
            timeouts = {"chat_search": 90.0, "read_images": 300.0}
            servers = ("bot_chat", "bot_images")
        """
        self.assertEqual(self._scan(src), [])


class ToolCallTextFinderTests(unittest.TestCase):
    """「回答裡有沒有工具呼叫原文只判斷一次」的偵測器：抓拿標記字串做 `in` 判斷的地方，不抓說明文字。"""

    def _scan(self, src):
        return _find_tool_call_text_checks_in_tree(ast.parse(src))

    def test_catches_hand_written_marker_checks(self):
        src = (
            'if "<tool_call>" in raw_reply:\n    pass\n'
            'ok = "<function=" not in text\n'
        )
        self.assertEqual(self._scan(src), [1, 3])

    def test_docstrings_and_the_shared_helper_call_pass(self):
        src = (
            'def f(reply):\n    """回答裡夾著 <tool_call> 就不送。"""\n    return has_tool_call_text(reply)\n'
        )
        self.assertEqual(self._scan(src), [])


class AttachmentOnlyPictureCountFinderTests(unittest.TestCase):
    """「一則訊息貼了哪幾張圖只數一次」的偵測器：`is_vision_image` 只放行 /askai 附圖選項那一個函式、`vision_attachments`
    只放行插話內容閘那一個函式（各自只在自己的檔），同一個檔的其他地方照抓；`posted_pictures` 不抓。"""

    SRC = (
        "def _image_refusal(image):\n"
        "    if not is_vision_image(image.filename):\n"
        "        return None\n"
        "def _context_sources(messages):\n"
        "    return [a for m in messages for a in m.attachments if vision_image.is_vision_image(a.filename)]\n"
        "ok = filter(is_vision_image, names)\n"
        "def _passes_content_gate(msg):\n"
        "    if vision_attachments(msg):\n"
        "        return is_vision_image(msg.content)\n"
        "def _marker(msg):\n"
        "    return len(vision_image.vision_attachments(msg)), len(posted_pictures(msg))\n"
    )

    def _scan(self, rel):
        return _find_attachment_only_picture_counts_in_tree(ast.parse(self.SRC), rel)

    def test_only_the_attached_picture_option_may_check_a_file_name(self):
        self.assertEqual([5, 6, 8, 9, 11], self._scan("commands/llm_commands.py"))

    def test_only_the_content_gate_may_count_attachments_alone(self):
        self.assertEqual([2, 5, 6, 9, 11], self._scan("llm/ambient/ambient_reply.py"))

    def test_the_same_function_names_elsewhere_are_not_let_through(self):
        self.assertEqual([2, 5, 6, 8, 9, 11], self._scan("llm/sponsor/thread_chat.py"))

    def test_counting_posted_pictures_passes(self):
        self.assertEqual([], _find_attachment_only_picture_counts_in_tree(
            ast.parse("n = len(posted_pictures(msg))\nok = vision_image.posted_pictures(msg)\n"), "llm/x.py"))


class TweetGifLinkFinderTests(unittest.TestCase):
    """「推特 GIF 的轉檔網址只認一次」的偵測器：字串裡寫轉檔主機或 GIF 的路徑（一般字串、`\\.` 與 `[.]` 的正規式、f-string、
    大寫）都抓；X 影片主機的其他路徑、說明文字、註解與叫共用函式的不抓。"""

    def _scan(self, src):
        return _find_tweet_gif_links_in_tree(ast.parse(src))

    def test_catches_the_converter_and_the_gif_path_written_in_strings(self):
        src = (
            "a = 'https://gifconvert.vxtwitter.com/convert.avif'\n"
            "b = re.compile(r'https://video\\.twimg\\.com/tweet_video/')\n"
            "c = f'https://video.twimg.com/tweet_video/{name}.mp4'\n"
            "d = vision_image.tweet_gif_video(url)\n"
            "e = ('GIFCONVERT.vxtwitter.com',)\n"
            "f = re.compile(r'gifconvert[.]vxtwitter[.]com')\n"
            "g = re.compile(r'video[.]twimg[.]com/TWEET_VIDEO/')\n"
        )
        self.assertEqual([1, 2, 3, 5, 6, 7], self._scan(src))

    def test_other_x_video_paths_docstrings_and_comments_pass(self):
        src = ('"""推特 GIF 是 video.twimg.com 的 tweet_video，gifconvert 把它轉成 avif。"""\n'
               "# https://video.twimg.com/tweet_video/a.mp4\n"
               "a = 'https://video.twimg.com/ext_tw_video/1/pu/vid/a.mp4'\n"
               "b = 'video.twimg.com'\n")
        self.assertEqual([], self._scan(src))


class AnchorPatternFinderTests(unittest.TestCase):
    """「送出前拿掉照抄的名字#尾碼只有一份」的偵測器：照正規式比不比得到「#4455」認，寫法不同（全形＃、`[0-9]`、
    lookbehind、錨在句尾、f-string 的位數）都抓；選行的 `#N`、前面要有固定字的編號、頻道 `<#id>`、說明文字不抓；放行的只放那個
    變數或函式。"""

    def _scan(self, src, rel="llm/x.py"):
        return _find_hand_rolled_anchor_patterns_in_tree(ast.parse(src), rel)

    def test_catches_patterns_that_match_an_anchor(self):
        src = (
            "a = re.sub(r'[#＃]\\d{4,}', '', text)\n"
            "B = re.compile(r'\\S+#\\d+')\n"
            "c = re.compile(r'(?<=#)[0-9]{4}')\n"
            "D = re.compile(rf'\\uff03[0-9]{{{N},}}')\n"
            "def f(t):\n"
            "    return re.search(r'(.*?)\\s*#(\\d{2,})', t)\n"
            "g = re.sub(r'\\s*[#＃]\\d+$', '', name)\n"
            "h = re.fullmatch(r'(.+)#(\\d+)$', name)\n"
        )
        self.assertEqual([1, 2, 3, 4, 6, 7, 8], self._scan(src))

    def test_other_numbers_docstrings_and_comments_pass(self):
        src = ('"""[#＃]\\\\d{4,}"""\n'
               "# re.compile(r'#\\d{4,}')\n"
               "a = re.compile(r'^(?:#(\\d{1,3})|\\[#(\\d{1,3})\\])')\n"
               "b = re.compile(r'db#(\\d+)')\n"
               "c = re.compile(r'<[@#]!?\\d+>')\n"
               "d = re.compile(r'[#\\s]*(\\d+)')\n"
               "d2 = re.compile(r'#?(\\d+)$')\n"
               "e = f'#{n} [12:00]'\n")
        self.assertEqual([], self._scan(src))

    def test_only_the_allowed_variable_or_function_passes(self):
        src = ("_ANCHOR_TAIL = re.compile(r'[#＃]\\d+')\n"
               "OTHER = re.compile(r'[#＃]\\d+')\n"
               "def _addressed(t):\n"
               "    return re.sub(r'#\\d+', '', t)\n")
        self.assertEqual([2, 4], self._scan(src, "llm/ambient/ambient_reply.py"))
        self.assertEqual([1, 2, 4], self._scan(src, "llm/ambient/ambient_diary.py"))
        src = "def resolve_author(t):\n    return re.fullmatch(r'(.*?)\\s*#(\\d{2,})', t)\n"
        self.assertEqual([], self._scan(src, "llm/retrievers/chat_search.py"))


class PictureEmbedCheckFinderTests(unittest.TestCase):
    """「嵌入算不算貼成網址的圖只認一次」的偵測器：抓常數 `"gifv"`、嵌入的 `.type`（或 `getattr(…, "type", …)`）跟
    `"image"`／`"gifv"` 比（直接寫、放在指定好的名字裡、`match` 的 `case`）；不抓請求內容的 `get("type")`、別的種類欄位、
    訊息種類、說明文字裡提到 gifv、放的不是 image 的名字。"""

    def _scan(self, src):
        return _find_picture_embed_checks_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_checking_an_embed_kind(self):
        src = """
            def a(e, kind):
                if e.type == "image":
                    return getattr(e, "type", None) in ("image", "video")
                if "image" != getattr(e, "type", ""):
                    return e.type in {"image"}
                if e.type not in ["image"]:
                    return kind == "gifv"
            KINDS = ["rich", "gifv"]
        """
        self.assertEqual(self._scan(src), [3, 4, 5, 6, 7, 8, 9])

    def test_ignores_other_kinds_and_mentions(self):
        src = """
            def a(block, kind, m, msg):
                \"\"\"預覽上的 gifv 照旗標。\"\"\"
                if block.get("type") == "image" or kind == "image":
                    return m.kind in ("image", "video")
                if msg.type == discord.MessageType.reply or getattr(m, "type", None) in _SPOKEN:
                    return e.type == "rich"
                return {"type": "image"}
        """
        self.assertEqual(self._scan(src), [])

    def test_catches_kinds_kept_in_a_name_and_match_cases(self):
        src = """
            IMAGE_KINDS: tuple = ("image",)
            PICTURES = frozenset({"image", "video"})
            OTHER = ("rich", "video")
            def a(e):
                if e.type in IMAGE_KINDS:
                    return getattr(e, "type", None) not in PICTURES
                match e.type:
                    case "rich":
                        return e.type in OTHER
                    case "video" | "image":
                        return True
        """
        self.assertEqual(self._scan(src), [6, 7, 11])

    def test_ignores_other_names_and_match_on_other_fields(self):
        src = """
            KINDS = ("image", "video")
            TEXT = ("text", "rich")
            def b(block, kind, e):
                if kind in KINDS or e.type in TEXT or e.kind in KINDS:
                    return True
                match block.get("type"):
                    case "image":
                        return True
                match kind:
                    case "image" | "video":
                        return False
        """
        self.assertEqual(self._scan(src), [])


class HandRolledPictureTableTests(unittest.TestCase):
    """「一輪要收哪幾則的圖只有一份」的偵測器：抓自己叫 `attached_images`、自己組 ATTACHED 出處的幾種寫法（拆成好幾行、
    `kind=`、種類放在變數裡），不抓預覽、手上的圖、共用的包法；只放行 /askai 附圖選項那一個函式。"""

    SRC = (
        "def _context_sources(m, r, kind, x):\n"
        "    a = PictureSource(m, 'own', ATTACHED, remote=attached_images(m))\n"
        "    b = PictureSource(\n"
        "        m, 'own',\n"
        "        kind=vision_image.ATTACHED,\n"
        "        remote=x,\n"
        "    )\n"
        "    c = PictureSource(m, r, kind, remote=attached_images(m))\n"
        "    d = vision_image.attached_images(m, spoilers=False)\n"
        "    e = vision_image.PictureSource(m, r, 'attached', remote=x)\n"
        "    return [a, b, c, d, e]\n"
        "def _not_attached(m, r, x):\n"
        "    return [PictureSource(m, r, PREVIEW, remote=x), PictureSource(None, r, EMBEDDED, ready=x),\n"
        "            attached_source(m, r), vision_attachments(m), PictureSource(m, r, kind=vision_image.PREVIEW)]\n"
        "async def _option_pictures(image, budget):\n"
        "    source = PictureSource(None, _FROM_OPTION, ATTACHED, remote=[remote_image(image)])\n"
    )

    def _scan(self, rel):
        return _find_hand_rolled_picture_tables_in_tree(ast.parse(self.SRC), rel)

    def test_catches_hand_rolled_attached_sources_in_any_shape(self):
        self.assertEqual([2, 3, 8, 9, 10, 16], self._scan("llm/x.py"))

    def test_only_the_attached_picture_option_is_let_through(self):
        self.assertEqual([2, 3, 8, 9, 10], self._scan("commands/llm_commands.py"),
                         "同一個檔的其他函式自己組 ATTACHED 出處照抓")


class SpoilerMarkFinderTests(unittest.TestCase):
    """「暴雷記號只有一份」的偵測器：抓 `"||" in`／`"||" not in`，不抓數記號、接字串、拿掉記號、編碼這些處理 `||` 的寫法。"""

    def _scan(self, src):
        return _find_spoiler_mark_checks_in_tree(ast.parse(textwrap.dedent(src)))

    def test_catches_checking_a_message_for_spoiler_marks(self):
        src = """
            def a(msg):
                return "||" in msg.content
            def b(text):
                if '||' not in text:
                    return text
        """
        self.assertEqual(self._scan(src), [3, 5])

    def test_ignores_other_handling_of_the_marks(self):
        src = """
            def a(text, chunk):
                odd = text.count("||") % 2
                chunk = "||" + chunk
                plain = text.replace("||", " ")
                marker = "||".encode("utf-16-le")
                return "|" in text
        """
        self.assertEqual(self._scan(src), [])


class PreviewWaitFinderTests(unittest.TestCase):
    """「等預覽只有一份」的偵測器：睡一下再看一次的 `while`、`for … in range(…)`，條件或本體看 `embeds`（直接或經同一個
    檔的函式）的都抓，等訊息更新事件也抓；跟預覽無關的等待、`asyncio.wait_for`、只讀一次 `embeds`、走訪一串資料的
    `for` 不抓；只放行共用的那一份與自動轉貼那一份。"""

    SRC = """
        async def a(msg):
            waited = 0
            while waited < 3 and not msg.embeds:
                await asyncio.sleep(0.5)
        def _still(m):
            return not getattr(m, "embeds", None)
        async def b(m):
            while _still(m):
                await _async_sleep(0.5)
        async def c(bot):
            await bot.wait_for("raw_message_edit", check=lambda p: True)
            await bot.wait_for(event="message_edit", timeout=3)
        async def d(task, msg):
            while not done:
                await asyncio.sleep(1)
            await asyncio.wait_for(task, 2)
            await bot.wait_for("message", timeout=3)
            for e in msg.embeds:
                pass
        async def await_link_previews(messages, seconds):
            while any(_still(m) for m in messages):
                await _async_sleep(0.5)
        async def _wait_for_preview(bot, repost):
            await bot.wait_for("raw_message_edit", check=lambda p: True)
        async def e(msg):
            for _ in range(6):
                if msg.embeds:
                    break
                await asyncio.sleep(0.5)
        async def f(msg):
            waited = 0
            while True:
                if msg.embeds or waited > 3:
                    break
                await asyncio.sleep(0.5)
                waited += 0.5
        async def g(m, items):
            while True:
                if not _still(m):
                    return
                await asyncio.sleep(0.5)
            for _ in range(3):
                await asyncio.sleep(1)
            for msg in items:
                print(msg.embeds)
                await asyncio.sleep(1)
    """

    def _scan(self, rel):
        return _find_hand_rolled_preview_waits_in_tree(ast.parse(textwrap.dedent(self.SRC)), rel)

    def test_catches_hand_rolled_waits_for_previews(self):
        self.assertEqual(self._scan("llm/x.py"), [4, 9, 12, 13, 22, 25, 27, 33, 39])

    def test_only_the_shared_wait_and_the_repost_wait_are_let_through(self):
        self.assertEqual(self._scan("llm/preprocess/chat_line.py"), [4, 9, 12, 13, 25, 27, 33, 39])
        self.assertEqual(self._scan("services/relay/link_repost.py"), [4, 9, 12, 13, 22, 27, 33, 39])

    def test_a_file_with_only_one_kind_of_wait_is_still_scanned(self):
        loop_only = "async def a(msg):\n    while not msg.embeds:\n        await asyncio.sleep(0.5)\n"
        edit_only = "async def b(bot):\n    await bot.wait_for('message_edit')\n"
        for src in (loop_only, edit_only):
            self.assertEqual(_find_hand_rolled_preview_waits_in_tree(ast.parse(src), "llm/x.py"), [2], src)


class RawUrlDedupFinderTests(unittest.TestCase):
    """「網路搜尋的同一頁只留一筆」的偵測器：抓拿網址字串去重的幾種寫法，不抓用 `url_key` 算出的鍵。"""

    def _scan(self, src):
        return _find_raw_url_dedup_in_tree(ast.parse(src))

    def test_catches_string_comparisons_of_urls(self):
        src = (
            'if url not in seen:\n    pass\n'
            'dup = hit.url in urls\n'
            'by_url = {r.url: r for r in results}\n'
            'unique = list(dict.fromkeys(r.url for r in results))\n'
        )
        self.assertEqual(self._scan(src), [1, 3, 4, 5])

    def test_keys_from_url_key_and_field_lookups_pass(self):
        src = (
            'key = url_key(url)\nif key not in seen:\n    pass\n'
            'if "url" in item:\n    pass\n'
            'urls.setdefault(url_key(url), url)\n'
        )
        self.assertEqual(self._scan(src), [])


class ImageDecodingFinderTests(unittest.TestCase):
    """「解開下載來的檔案只走 decode」規則的偵測器：抓 `Image.open`、沒給 `formats=` 的 `fit_for_vision`（含 partial 包起來的）。"""

    def _scan(self, src):
        return _find_unrestricted_image_decoding_in_tree(ast.parse(src))

    def test_catches_direct_opening_and_unrestricted_thumbnails(self):
        src = (
            "im = Image.open(BytesIO(data))\n"
            "small = fit_for_vision(data)\n"
            "small = await asyncio.to_thread(partial(fit_for_vision, max_side=512), data)\n"
            "small = vision_image.fit_for_vision(data, max_side=512)\n"
            "small = await asyncio.to_thread(fit_for_vision, data)\n"
        )
        self.assertEqual(self._scan(src), [1, 2, 3, 4, 5])

    def test_restricted_calls_pass(self):
        src = (
            "decoded = decode(data, max_pixels=10)\n"
            "small = fit_for_vision(data, formats=DOWNLOAD_FORMATS)\n"
            "small = await asyncio.to_thread(partial(fit_for_vision, formats=DOWNLOAD_FORMATS), data)\n"
        )
        self.assertEqual(self._scan(src), [])


class OutboundFetchFinderTests(unittest.TestCase):
    """「抓外人寫的網址走 safe_fetch」規則的偵測器：抓自己開的連線（連爬蟲 API 的不算、巢狀函式另外看）、
    `allow_redirects=` 不是 False、`urlopen`。"""

    def _scan(self, src):
        return _find_unchecked_outbound_fetches_in_tree(ast.parse(src))

    def test_catches_plain_sessions_redirects_and_urlopen(self):
        src = (
            "async def a(url):\n"
            "    async with aiohttp.ClientSession() as s:\n"
            "        return await s.get(url)\n"
            "async def b(session, url, follow):\n"
            "    await session.get(url, allow_redirects=True)\n"
            "    await session.get(url, allow_redirects=follow)\n"
            "def c(url):\n"
            "    return urlopen(url)\n"
            "async def d(self):\n"
            "    base = self.scraper_api_url\n"
            "    async def inner(u):\n"
            "        async with ClientSession() as s:\n"
            "            return await s.get(u)\n"
        )
        self.assertEqual(self._scan(src), [2, 5, 6, 8, 12])

    def test_scraper_api_sessions_and_checked_fetches_pass(self):
        src = (
            "async def a(self):\n"
            "    async with aiohttp.ClientSession() as s:\n"
            "        return await s.get(f'{self.scraper_api_url}/api')\n"
            "async def b():\n"
            "    async with aiohttp.ClientSession() as s:\n"
            "        return await s.get(SCRAPER_API_URL + '/health')\n"
            "async def c(url):\n"
            "    async with public_only_session() as s:\n"
            "        return await fetch(s, url, max_bytes=1, timeout=1)\n"
            "async def d(session, url):\n"
            "    return await session.get(url, allow_redirects=False)\n"
            "def e(session: aiohttp.ClientSession):\n"
            "    return session\n"
        )
        self.assertEqual(self._scan(src), [])


class SavepointFinderTests(unittest.TestCase):
    """「保存點只有一份」規則的偵測器本身：抓 SQL 字串（含 f-string、小寫）裡的 SAVEPOINT，不抓 docstring 與註解。"""

    def _scan(self, src):
        return _find_handwritten_savepoints_in_tree(ast.parse(src))

    def test_catches_plain_lowercase_short_and_f_strings(self):
        src = (
            "def a(cur, n):\n"
            "    cur.execute('SAVEPOINT s1')\n"
            "    cur.execute(f'rollback to savepoint {n}')\n"
            "    cur.execute(\"RELEASE SAVEPOINT s1\")\n"
            "    cur.execute('ROLLBACK TO raw_row')\n"
            "    cur.execute('RELEASE raw_row')\n"
            "    cur.execute('SELECT 1; SAVEPOINT s2')\n"
        )
        self.assertEqual(self._scan(src), [2, 3, 4, 5, 6, 7])

    def test_ignores_docstrings_comments_and_prose(self):
        src = (
            '"""這個模組用 SAVEPOINT 隔開每一筆。"""\n'
            "def a(cur, log):\n"
            '    """失敗時 ROLLBACK TO SAVEPOINT。"""\n'
            "    log.warning('savepoint 失敗：%s', 1)\n"
            "    x = 1\n"
            "    '''這裡用 SAVEPOINT 隔開'''\n"
            "    topics = ('版本', 'release', '前瞻')\n"
            "    log.info('release_model: 已卸載 model=%s', x)\n"
            "    raise RuntimeError('SAVEPOINT name invalid')  # SAVEPOINT 在共用元件裡\n"
        )
        self.assertEqual(self._scan(src), [])


class SleepUntilFinderTests(unittest.TestCase):
    """「定時排程」規則的偵測器本身。四份手寫排程都是先把秒數存進變數再睡，
    只認 `asyncio.sleep(x.total_seconds())` 的話一份都抓不到。"""

    def _scan(self, src):
        return _find_sleep_until_in_tree(ast.parse(src))

    def test_catches_seconds_computed_into_a_variable(self):
        src = (
            "import asyncio\n"
            "async def loop(target, now):\n"
            "    wait_seconds = (target - now).total_seconds()\n"
            "    await asyncio.sleep(max(wait_seconds, 1))\n"
        )
        self.assertEqual(self._scan(src), [4])

    def test_ignores_fixed_intervals(self):
        src = (
            "import asyncio\n"
            "INTERVAL = 6 * 3600\n"
            "async def loop():\n"
            "    await asyncio.sleep(INTERVAL)\n"
            "    await asyncio.sleep(0.5)\n"
        )
        self.assertEqual(self._scan(src), [])


class PromptCacheRuleTests(unittest.TestCase):
    """「prompt 檔 mtime 快取」這條規則真的抓得到：自己寫一份 prompt 快取的典型寫法。"""

    def _hits(self, src):
        rule = next(r for r in RULES if r.name == "prompt 檔 mtime 快取")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.py"
            path.write_text(src, encoding="utf-8")
            assert rule.pattern is not None
            return [i for i, line in _code_lines(path) if rule.pattern.search(line)]

    def test_catches_a_module_level_prompt_cache_dict(self):
        self.assertEqual([1], self._hits('_PROMPT_CACHE: dict = {"text": None, "key": None}\n'))
        self.assertEqual([2], self._hits('import os\n_SYSTEM_PROMPT_CACHE = {"text": None}\n'))

    def test_ignores_reads_of_it_and_mentions_in_text(self):
        src = ('"""原本各自寫 _PROMPT_CACHE = {"text": None}"""\n'
               'if _PROMPT_CACHE["key"] == key:\n    pass\n'
               '# _PROMPT_CACHE = {"text": None}\n')
        self.assertEqual([], self._hits(src))


class HermesHomePathFinderTests(unittest.TestCase):
    """「Hermes 的設定目錄」規則的偵測器本身：掛載點 /hermes 底下的路徑抓，服務網址與名字像的字串不抓。"""

    def test_paths_under_the_mount_are_caught_but_the_service_url_is_not(self):
        src = ('a = "/hermes/config.yaml"\nb = "http://hermes:8642"\nc = f"/hermes/{name}"\nd = Path("/hermes")\n'
               'e = "hermes-net"\n')
        self.assertEqual([1, 3, 4], _find_hermes_home_paths_in_tree(ast.parse(src)))


class JsonSlicingFinderTests(unittest.TestCase):
    """「從模型回答裡切出 JSON」規則的偵測器本身：切片後讀、regex 比對後讀都抓得到，整段讀不算。"""

    def _hits(self, src):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "sample.py"
            path.write_text(src, encoding="utf-8")
            return _find_json_slicing(path)

    def test_bounds_kept_in_variables_are_caught(self):
        two_lines = ('import json\ns = raw.strip()\nstart = s.find("[")\nend = s.rfind("]")\n'
                     'data = json.loads(s[start : end + 1])\n')
        self.assertEqual([5], self._hits(two_lines), "原本兩個抽取器的寫法")
        self.assertEqual([3], self._hits('import json\nstart, end = s.find("["), s.rfind("]")\n'
                                         'data = json.loads(s[start : end + 1])\n'))
        self.assertEqual([3], self._hits('import json, re\nm = re.search(r"\\[.*\\]", raw)\nobj = json.loads(m[0])\n'))

    def test_slices_and_regex_groups_are_caught(self):
        self.assertEqual([3], self._hits('import json\ns = raw.strip()\ndata = json.loads(s[s.find("[") : s.rfind("]") + 1])\n'))
        self.assertEqual([3], self._hits('import json, re\nm = re.search(r"\\{.*\\}", raw)\nobj = json.loads(m.group(0))\n'))

    def test_reading_a_whole_string_or_a_fixed_prefix_is_fine(self):
        self.assertEqual([], self._hits('import json\ndata = json.loads(raw)\nmore = json.loads(path.read_text())\n'))
        self.assertEqual([], self._hits('import json\nchunk = json.loads(line[len("data: "):])\n'), "SSE 的固定前綴")
        self.assertEqual([], self._hits('import json, re\nR = re.compile(r"<script>(.*?)</script>")\n'
                                        'm = R.search(html)\ndata = json.loads(m.group(1))\n'), "照 HTML 標籤抓的")


class GuardrailsPathFinderTests(unittest.TestCase):
    """「人設各層只由一個函式疊」規則的偵測器本身：守則檔的路徑只能交給 `persona_system(guardrails=…)`，
    寫成什麼樣子、放在一行的哪裡都一樣。"""

    def _scan(self, src):
        return _find_guardrails_path_uses_in_tree(ast.parse(src))

    def test_catches_a_surface_reading_the_file_itself(self):
        src = (
            "def ambient(paths):\n"
            "    if _SETTINGS.guardrails_path:\n"
            "        paths.append(Path(_SETTINGS.guardrails_path))\n"
            "def askai():\n"
            "    guardrails = _read_prompt_file(GUARDRAILS_FILE_PATH)\n"
        )
        self.assertEqual(self._scan(src), [2, 3, 5])

    def test_catches_forms_a_line_pattern_would_miss(self):
        src = (
            "def more_arguments_after_it():\n"
            "    return hot_files.read_text(GUARDRAILS_FILE_PATH, label='守則')\n"
            "def kept_in_a_variable_first():\n"
            "    path = _SETTINGS.guardrails_path\n"
            "    return open(path).read()\n"
            "def another_function_stacks_the_layers():\n"
            "    return my_own_layers(guardrails=cfg.guardrails_path)\n"
            "def the_constant_of_another_module():\n"
            "    return llm_commands.GUARDRAILS_FILE_PATH.read_text()\n"
            "def the_file_name_itself():\n"
            "    return hot_files.read_text(prompt_file('persona_guardrails.txt'))\n"
        )
        self.assertEqual(self._scan(src), [2, 4, 7, 9, 11])

    def test_allows_handing_it_to_the_one_stacker_and_defining_it(self):
        src = (
            "from llm.prompt.prompt_builder import persona_system as stack\n"
            "GUARDRAILS_FILE_PATH = Path(ASKAI_SETTINGS.guardrails_file_path)\n"
            "class Settings:\n"
            "    guardrails_path: str = prompt_file(name)\n"
            "def last_argument_on_one_line(m):\n"
            "    return persona_system(identity=_SETTINGS.identity_path, model=m, guardrails=_SETTINGS.guardrails_path)\n"
            "def behind_a_switch(m):\n"
            "    return prompt_builder.persona_system(\n"
            "        guardrails=GUARDRAILS_FILE_PATH if use_guardrails else None,\n"
            "        model=m,\n"
            "    )\n"
            "def imported_under_another_name(m):\n"
            "    return stack(guardrails=GUARDRAILS_FILE_PATH, model=m)\n"
        )
        self.assertEqual(self._scan(src), [])

    def test_ignores_docstrings_and_comments(self):
        src = (
            '"""守則在 persona_guardrails.txt，路徑是 _SETTINGS.guardrails_path。"""\n'
            "# GUARDRAILS_FILE_PATH 只交給 persona_system\n"
            "x = 1\n"
        )
        self.assertEqual(self._scan(src), [])


class AnnouncementTimezoneTests(unittest.TestCase):
    """**這一組守的是「不可以合併」**，跟本檔其他規則方向相反。

    `SERVER_TZ`（公告宣告的伺服器時間，遊戲決定、固定 UTC+8）曾經被誤併進
    `APP_TZ`（本機時區，可設定）。兩者今天同值，所以測試不會紅、人也看不出來，
    但只要 `APP_UTC_OFFSET_HOURS` 一改就有兩種災情：

      ① 公告「10:00（伺服器時間）」被當成新時區的 10:00 → 活動時間整批偏移
      ② `event_fingerprint` 用它正規化 → 既有指紋全部失配 → 去重表失效、
         所有舊活動被重新建立一次（`created_events` 是持久化的）

    值相同不代表是同一件事——這裡刻意驗「不是同一個物件」而不是「值不同」。
    """

    def test_server_tz_is_independent_of_app_tz(self):
        from services.events.event_time_parser import SERVER_TZ
        from sys_settings.time_settings import APP_TZ

        self.assertIsNot(
            SERVER_TZ, APP_TZ,
            "SERVER_TZ 是公告宣告的時區、APP_TZ 是本機時區，不可以指向同一個物件",
        )

    def test_server_tz_is_pinned_to_utc8(self):
        """公告的閘門只認 UTC+8／GMT+8，所以這個常數必須釘死。"""
        from services.events.event_time_parser import SERVER_TZ

        self.assertEqual(SERVER_TZ.utcoffset(None).total_seconds() / 3600, 8)

    def test_fingerprint_is_stable_regardless_of_app_tz(self):
        """同一時刻換個時區寫法，指紋要一樣（指紋先換到公告時區再算）。改成照本機時區換的話，本機時區還是
        UTC+8 時這裡測不出來。"""
        from datetime import datetime, timedelta, timezone

        from services.events.event_time_parser import SERVER_TZ, event_fingerprint

        start = datetime(2026, 8, 20, 10, 0, tzinfo=SERVER_TZ)
        end = datetime(2026, 9, 3, 23, 59, tzinfo=SERVER_TZ)
        baseline = event_fingerprint("坎特蕾拉", start, end)
        # 同一時刻、換個時區表示 → 指紋必須相同
        other = timezone(timedelta(hours=0))
        self.assertEqual(
            baseline,
            event_fingerprint("坎特蕾拉", start.astimezone(other), end.astimezone(other)),
        )


class UndefinedConstantTests(unittest.TestCase):
    """引用了不存在的模組層常數 → 執行期才 NameError。

    **這組測試存在的原因**：一次 patch 腳本在寫檔前就中斷，`ESTIMATE_SCALE_RANGE`
    的定義沒被寫進去，但引用它的程式碼寫進去了。`py_compile` 全過（Python 執行期
    才解析名字）、303 個測試也全過（那段分支的條件在假資料裡從沒成立），
    直到真的跑起來才炸。

    只查 ALL_CAPS 名字：那幾乎一定是模組層常數，判定明確、誤判率低。
    完整的名字解析要做作用域分析，那是 linter 的工作，這裡只補最會出事的那一類。
    """

    def test_no_constant_is_used_without_being_defined(self):
        offenders = []
        for rel, path in _source_files():
            tree = _parse(path)
            defined = set(dir(builtins))
            for node in _nodes(tree):
                if isinstance(node, ast.Assign):
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            defined.add(t.id)
                        elif isinstance(t, ast.Tuple):
                            defined.update(
                                e.id for e in t.elts if isinstance(e, ast.Name)
                            )
                elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                    defined.add(node.target.id)
                elif isinstance(node, (ast.Import, ast.ImportFrom)):
                    for a in node.names:
                        defined.add((a.asname or a.name).split(".")[0])
                elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    defined.add(node.name)
                elif isinstance(node, ast.Global):
                    defined.update(node.names)
                elif isinstance(node, (ast.For, ast.comprehension)):
                    target = getattr(node, "target", None)
                    if isinstance(target, ast.Name):
                        defined.add(target.id)

            for node in _nodes(tree):
                if (
                    isinstance(node, ast.Name)
                    and isinstance(node.ctx, ast.Load)
                    and node.id.isupper()
                    and len(node.id) > 2
                    and node.id not in defined
                ):
                    offenders.append(f"{rel}:{node.lineno} {node.id}")

        self.assertEqual(
            offenders, [],
            f"引用了沒有定義的常數（執行期才會 NameError）：{offenders}",
        )


class CanonicalHelperTests(unittest.TestCase):
    """正規元件本身的行為（規則指向它們，它們得先是對的）。"""

    def test_table_name_is_sanitized(self):
        self.assertEqual(H.physical_table("ok_name_1"), "data_ok_name_1")
        self.assertEqual(H.physical_table('a-b";DROP TABLE x'), "data_abDROPTABLEx")

    def test_source_table_raises_when_unknown_and_no_default(self):
        with self.assertRaises(KeyError):
            H.source_table("no_such_source")

    def test_timezone_offset_comes_from_settings(self):
        from sys_settings.time_settings import APP_TZ, TimeSettings

        self.assertEqual(TimeSettings().app_utc_offset_hours, 8)
        self.assertEqual(APP_TZ.utcoffset(None).total_seconds() / 3600, 8)

    def test_askai_no_longer_owns_the_timezone(self):
        """askai 不留自己的時區欄位——留著會變成第二個真相來源。"""
        from sys_settings.llm_settings import AskAICommandSettings

        self.assertNotIn("taipei_utc_offset_hours", AskAICommandSettings.model_fields)

    def test_the_database_connection_gives_up_connecting_after_a_few_seconds(self):
        # 資料庫卡住而不是拒絕連線時，沒有上限的連線會把呼叫的執行緒一直掛著
        from sys_settings.llm_settings import LLMServiceSettings

        fake = mock.Mock()
        with mock.patch.dict(sys.modules, {"psycopg2": fake}):
            LLMServiceSettings().pgvector_connect()
        kwargs = fake.connect.call_args.kwargs
        self.assertEqual(LLMServiceSettings().pgvector_connect_timeout_seconds, kwargs["connect_timeout"])
        self.assertTrue(0 < kwargs["connect_timeout"] <= 30)
        for name in ("host", "port", "dbname", "user", "password"):
            self.assertIn(name, kwargs)

    def test_prompt_loader_handles_missing_files(self):
        from utils import hot_files

        self.assertEqual(hot_files.read_text("/nope/missing.txt"), "")
        self.assertIsNone(hot_files.read_json("/nope/missing.json"))


class PgStoreTests(unittest.TestCase):
    """Postgres 一般表的共用元件：建表每個行程一次、分區先建、例外換成各存放的、測試碰不到正式庫；新表都在分區裡。"""

    class _Db:
        """代替資料庫（跟 LLMServiceSettings 一樣有 pgvector_cursor，游標就是自己）：記下每句 SQL；
        fail_first 讓第一句丟連不上的錯。"""

        def __init__(self, fail_first=False):
            self.statements, self.fail_first = [], fail_first

        def pgvector_cursor(self, *, commit=False):
            import contextlib

            @contextlib.contextmanager
            def cursor():
                yield self
            return cursor()

        def execute(self, sql, params=()):
            if self.fail_first:
                self.fail_first = False
                import psycopg2
                raise psycopg2.OperationalError("could not connect\nsecond line")
            self.statements.append(sql)

    def _store(self, **attrs):
        from utils import pg_store

        return type("Store", (pg_store.PgStore,), {"DDL": "CREATE TABLE IF NOT EXISTS knowledge.t (id int)",
                                                    "SCHEMA": "knowledge", **attrs})

    def test_the_schema_comes_first_and_an_injected_db_runs_the_ddl_once_per_instance(self):
        store_cls, db = self._store(), self._Db()
        store = store_cls(db)
        store._ensure_tables()
        store._ensure_tables()
        self.assertEqual(db.statements, ["CREATE SCHEMA IF NOT EXISTS knowledge", "CREATE TABLE IF NOT EXISTS knowledge.t (id int)"])
        store_cls(db)._ensure_tables()
        self.assertEqual(len(db.statements), 4, "換一個實例（測試的新替身）就再跑一次")

    def test_the_real_database_runs_each_ddl_once_per_process_and_retries_after_a_failure(self):
        from utils import pg_store

        db = self._Db(fail_first=True)
        store_cls = self._store(DDL="CREATE TABLE IF NOT EXISTS knowledge.once_per_process (id int)")
        with mock.patch.object(pg_store, "default_db", lambda: db), mock.patch.object(pg_store, "_created", set()):
            import psycopg2
            with self.assertRaises(psycopg2.OperationalError):
                store_cls()._ensure_tables()
            store_cls()._ensure_tables()
            store_cls()._ensure_tables()
        self.assertEqual(db.statements.count("CREATE TABLE IF NOT EXISTS knowledge.once_per_process (id int)"), 1,
                         "失敗不記、下一次再試；成功後別的實例（狀態面板每次重測都 new 一個）不再建")

    def test_a_test_double_and_the_real_database_do_not_share_the_once_per_process_mark(self):
        """假資料庫建過表，不代表正式的庫建過；正式的庫建過，換一個假的也要再建（不然測試看不到建表語句）。"""
        from utils import pg_store

        real, fake = self._Db(), self._Db()
        store_cls = self._store(DDL="CREATE TABLE IF NOT EXISTS knowledge.shared_mark (id int)")
        with mock.patch.object(pg_store, "default_db", lambda: real), mock.patch.object(pg_store, "_created", set()):
            store_cls(fake)._ensure_tables()
            store_cls()._ensure_tables()
            store_cls(self._Db())._ensure_tables()
            another = self._Db()
            store_cls(another)._ensure_tables()
        self.assertEqual(len(real.statements), 2, "假的建過，正式的庫照樣要建")
        self.assertEqual(len(another.statements), 2, "正式的庫建過，新的假資料庫照樣要建")

    def test_old_public_tables_skip_the_schema_and_unknown_schemas_are_refused(self):
        db = self._Db()
        self._store(SCHEMA=None, DDL="CREATE TABLE IF NOT EXISTS t (id int)")(db)._ensure_tables()
        self.assertEqual(db.statements, ["CREATE TABLE IF NOT EXISTS t (id int)"])
        with self.assertRaises(ValueError):
            self._store(SCHEMA="public")(db)

    def test_database_errors_become_the_stores_own_error_with_the_first_line(self):
        import psycopg2
        from utils import pg_store

        class StoreError(RuntimeError):
            pass

        @pg_store.db_errors(StoreError)
        def broken():
            raise psycopg2.OperationalError("could not connect\nsecond line")

        with self.assertRaises(StoreError) as ctx:
            broken()
        self.assertEqual(str(ctx.exception), "OperationalError: could not connect")
        self.assertIsInstance(ctx.exception.__cause__, psycopg2.OperationalError)

    def test_tests_cannot_reach_the_real_database(self):
        from utils import pg_store

        with self.assertRaises(RuntimeError):
            self._store()()._ensure_tables()
        self.assertIsNot(pg_store.default_db, pg_store.LLMServiceSettings, "test/__init__.py 換掉了沒注入時的連線")

    def test_qualified_names_only_take_known_schemas_and_plain_identifiers(self):
        from sys_settings.pgvector_settings import qualified

        self.assertEqual(qualified("cloud_llm", "claude_usage"), "cloud_llm.claude_usage")
        for schema, table in (("public", "x"), ("cloud_llm", "x; DROP TABLE y"), ("cloud_llm", "X"), ("chat", "")):
            with self.assertRaises(ValueError):
                qualified(schema, table)

    def test_every_store_builds_its_tables_inside_a_schema(self):
        """新表不寫分區會落到 public：每個存放的建表語句、外鍵都要寫分區；還在 public 的舊表列在這裡、等搬家時拿掉。"""
        import importlib
        from sys_settings.pgvector_settings import SCHEMAS
        from utils import pg_store

        still_public = {"ImageTextStore"}
        for module in ("services.claude_usage", "services.hermes_jobs", "services.claude_documents",
                       "llm.storage.sponsor_store", "llm.storage.image_text_store", "llm.storage.knowledge_store"):
            importlib.import_module(module)
        stores = {cls.__name__: cls for cls in pg_store.PgStore.__subclasses__()
                  if cls.__module__.split(".")[0] in ("services", "llm")}
        found = {path.relative_to(SRC_DIR).as_posix() for path in Path(SRC_DIR).rglob("*.py")
                 if "/test/" not in path.as_posix() and "(PgStore)" in path.read_text(encoding="utf-8")}
        self.assertEqual(len(found), len(stores), f"有存放沒列進上面的 import：{sorted(found)}")
        for name, cls in stores.items():
            targets = re.findall(r"(?:CREATE TABLE IF NOT EXISTS|REFERENCES)\s+([\w.]+)", cls.DDL)
            self.assertTrue(targets, name)
            if name in still_public:
                self.assertIsNone(cls.SCHEMA, name)
                continue
            self.assertIn(cls.SCHEMA, SCHEMAS, name)
            self.assertEqual([t for t in targets if not t.startswith(cls.SCHEMA + ".")], [], f"{name} 有表沒寫分區")


class DiscardedCreateTaskFinderTests(unittest.TestCase):
    """守衛的 finder 本身：只抓「結果被丟掉」的那幾種寫法，留著參照的不抓（抓錯會讓 gate 紅掉）。"""

    def test_flags_only_statements_that_drop_the_task(self):
        src = textwrap.dedent("""
            import asyncio
            async def f():
                asyncio.create_task(a())                        # 丟掉
                asyncio.get_running_loop().create_task(b())     # 丟掉
                asyncio.ensure_future(c())                      # 丟掉
                task = asyncio.create_task(d())                 # 留著
                tasks.append(asyncio.create_task(e()))          # 留著
                await asyncio.create_task(g())                  # 留著
                spawn(h(), name="x")                            # 走統一入口
        """)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "m.py"
            path.write_text(src, encoding="utf-8")
            self.assertEqual(_find_discarded_create_task(path), [4, 5, 6])



# ── 乾爹串不進紀錄：收到訊息內容的入口一開頭就問「是不是乾爹串」 ──

#: 收到訊息內容的事件（存訊息、外送訊息的入口都從這幾個進來）
_MESSAGE_EVENTS = {"on_message", "on_message_edit", "on_raw_message_edit", "on_raw_message_delete",
                   "on_raw_bulk_message_delete", "on_raw_reaction_add", "on_raw_reaction_remove",
                   "on_reaction_add", "on_reaction_remove", "on_typing"}
#: 不用問的訊息事件入口（檔案, 函式）→ 為什麼：不存內容、不外送
_SPONSOR_GUARD_EXEMPT = {
    ("discord_bot.py", "on_typing"): "只記這個頻道有人在打字（插話的靜默期），不碰內容",
    ("commands/periodic_reminder_commands.py", "on_message"): "只在提醒頻道裡把面板置底，不碰內容",
    ("commands/forum_monitor.py", "on_message"): "只記購物車交易對話的最後動靜時間，別的頻道直接略過",
    ("commands/forum_monitor.py", "on_raw_reaction_add"): "只處理交易的接單表情",
}


def _is_event_handler(node: ast.AST) -> bool:
    """`@bot.event` 或 `@commands.Cog.listener()` 裝飾的訊息事件函式。"""
    if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)) or node.name not in _MESSAGE_EVENTS:
        return False
    return any(ast.unparse(d).endswith(".event") or "listener" in ast.unparse(d) for d in node.decorator_list)


def _asks_sponsor_first(node: ast.AST) -> bool:
    """函式一開頭就問：前面只能有說明字串與「條件成立就 return」的 if；第一個不是這兩種的敘述之前，
    要有一個條件裡叫了 `is_sponsor_thread`、成立就 return 的 if。那個 return 只能是空的，或交給乾爹功能
    （`return hand_to_sponsor(...)`），不能順手做別的事。"""
    for stmt in node.body:
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant) and isinstance(stmt.value.value, str):
            continue
        if not (isinstance(stmt, ast.If) and not stmt.orelse and len(stmt.body) == 1
                and isinstance(stmt.body[0], ast.Return)):
            return False
        if any(isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "is_sponsor_thread"
               for n in ast.walk(stmt.test)):
            value = stmt.body[0].value
            return value is None or (isinstance(value, ast.Call)
                                     and getattr(value.func, "id", getattr(value.func, "attr", None)) == "hand_to_sponsor")
    return False


class SponsorThreadEntryGuardTests(unittest.TestCase):
    """乾爹串的內容不存、不外送：新增的訊息事件入口沒問 `is_sponsor_thread`、也沒寫明為什麼不用問，就紅。"""

    def test_every_message_event_entry_asks_about_sponsor_threads_first(self):
        seen, missing = set(), []
        for rel, path in _source_files():
            for node in _nodes(_parse(path)):
                if not _is_event_handler(node):
                    continue
                seen.add((rel, node.name))
                if (rel, node.name) not in _SPONSOR_GUARD_EXEMPT and not _asks_sponsor_first(node):
                    missing.append(f"{rel}:{node.lineno} {node.name}")
        self.assertEqual(missing, [], "訊息事件的入口要一開頭就問 is_sponsor_thread（或列進 _SPONSOR_GUARD_EXEMPT 寫理由）")
        self.assertIn(("discord_bot.py", "on_message"), seen, "偵測器認得主要的入口")
        zombies = sorted(set(_SPONSOR_GUARD_EXEMPT) - seen)
        self.assertEqual(zombies, [], "例外清單裡的入口已經不在了，拿掉")

    def test_the_detector_itself(self):
        def first(src):
            tree = ast.parse(textwrap.dedent(src))
            return next(n for n in _nodes(tree) if _is_event_handler(n))

        ok = first("""
            @bot.event
            async def on_message(message):
                \"\"\"說明\"\"\"
                if message.author == bot.user:
                    return
                if is_sponsor_thread(message.channel.id, None):
                    return
                store(message)
            """)
        self.assertTrue(_asks_sponsor_first(ok))
        late = first("""
            class C:
                @commands.Cog.listener()
                async def on_message_edit(self, before, after):
                    store(after)
                    if is_sponsor_thread(after.channel.id):
                        return
            """)
        self.assertFalse(_asks_sponsor_first(late), "先存了才問不算")
        busy_if = first("""
            @bot.event
            async def on_message(message):
                if message.content:
                    store(message)
                if is_sponsor_thread(message.channel.id):
                    return
            """)
        self.assertFalse(_asks_sponsor_first(busy_if), "前面的 if 有做事（不是只有 return）也不算")
        with_else = first("""
            @bot.event
            async def on_message(message):
                if not message.content:
                    return
                else:
                    store(message)
                if is_sponsor_thread(message.channel.id):
                    return
            """)
        self.assertFalse(_asks_sponsor_first(with_else), "else 裡做事也不算")
        combined = first("""
            @bot.event
            async def on_raw_reaction_add(payload):
                if payload.user_id == 1 or sponsor_store.is_sponsor_thread(payload.channel_id):
                    return
            """)
        self.assertTrue(_asks_sponsor_first(combined))
        handed = first("""
            @bot.event
            async def on_message(message):
                if is_sponsor_thread(message.channel.id):
                    return hand_to_sponsor(bot, message)
            """)
        self.assertTrue(_asks_sponsor_first(handed), "交給乾爹功能回話可以")
        sneaky = first("""
            @bot.event
            async def on_message(message):
                if is_sponsor_thread(message.channel.id):
                    return store(message)
            """)
        self.assertFalse(_asks_sponsor_first(sneaky), "return 裡順手存訊息不算")
        self.assertFalse(_is_event_handler(ast.parse("async def on_message(m): pass").body[0]), "沒裝飾的不是入口")


if __name__ == "__main__":
    unittest.main()
