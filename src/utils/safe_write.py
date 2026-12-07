"""改寫使用者也會手改的文字檔：先寫暫存檔再換名，每天第一次改寫前備份一份；改之前讀磁碟上最新的內容、換名前再比一次。

架構定位：基礎層（utils），只依賴標準庫、`sys_settings.time_settings` 與 `utils.hot_files`（寫完丟掉熱讀快取）。
  上層：config.json（`ChannelConfig.update_config`）、表情與貼圖字典、`runtime_file`、LLM runtime 設定檔的寫入、
  Hermes 的身分檔、市集資料庫的每日備份（`prune_backups`）。下層：檔案系統。

介面：
- `update_text(path, transform, *, backup_dir, keep=14, missing_ok=False) -> Rewrite`：讀最新內容 → `transform(舊)` 回新內容
  （回 None 或一樣＝不用寫）→ 換名前再讀一次、被改了就照最新的重算一次 → 換名、丟熱讀快取。
- `replace_text(path, text, backup_dir=, keep=)`：整份換掉（內容整份由程式產生、不必讀舊的時用）。
- `prune_backups(backup_dir, pattern, keep)`：每日備份的檔名帶日期，照檔名排序後只留最新的 keep 份。
- `edit_json_text(text, changes) -> str`：JSON 原文只改指定的鍵（`JsonSet(path, value, after=)`／`JsonDelete(path)`），
  其他行、鍵的順序、縮排、說明用的 `"_…"` 鍵、中文、行內陣列都不動；最後核對意思跟「照 changes 改 json.loads 的結果」一樣，
  不一樣就丟 `ValueError`、不回結果。
- `Rewrite`（before／after／written／overwritten）、`NotWrittenError`（確定沒寫；繼承 OSError，原本接 OSError 的呼叫端照樣接得到）、
  `ConcurrentEditError`（換名前兩次都被別人改了）。

規則：
- 「讀最新、改、寫回」只寫在 `update_text`（守衛擋同一個函式自己讀檔又 `replace_text` 同一個檔）：同一個路徑在行程內一把鎖，
  寫入一個一個來，不靠呼叫端的約定。
- `transform` 可能被叫兩次（換名前發現被改了，照最新的重算）：只照傳進來的文字算，不要有別的副作用。
- 結果只有兩種：丟 `NotWrittenError`＝確定沒寫、原檔不動；回 `Rewrite`＝`written` 說有沒有換。換名之後就不再丟「沒寫」：
  檔案已經換了，換名後馬上又被別人存檔只標 `overwritten`，要不要多做什麼由呼叫端決定。

例外與決策：
- 直接 `open("w")` 寫到一半出錯（磁碟滿、行程被殺）會留下半個檔；換名是原子的，檔案不是舊的就是新的。
  備份放 `/logs`，誤寫時照 AGENTS.md「凍結 → 復原」從這裡拿回來（檔案有進 git 的也能用 git 還原）。
- 檔案不在預設拒絕寫：編輯器存檔換名的那一瞬間檔案不在，當成空的寫回去，整份就只剩這次改的那一項。
- 換名前的比對擋得住「讀完到換名之間」有人存檔，擋不住換名那一瞬間；那一點由 `overwritten` 告訴呼叫端。
- JSON 原地改、不整份 `json.dumps`：整份重寫會把手寫的行內陣列全部展開、鍵的順序與縮排換掉，有版控的檔 diff 會淹掉改的那一行。
  掃描器有錯時最後的意思核對會擋下，不會寫出意思不同的檔。
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
import json
from typing import Any, Callable, Optional, Sequence, Union

from sys_settings.time_settings import APP_TZ
from utils import hot_files

logger = logging.getLogger(__name__)


def _backup_once_a_day(path: Path, backup_dir: Path, keep: int) -> None:
    if not path.exists():
        return
    backup_dir.mkdir(parents=True, exist_ok=True)
    today = datetime.now(APP_TZ).strftime("%Y-%m-%d")
    target = backup_dir / f"{path.stem}_{today}{path.suffix}"
    if target.exists():
        return
    shutil.copy2(path, target)
    logger.info("已備份 %s → %s", path, target)
    prune_backups(backup_dir, f"{path.stem}_*{path.suffix}", keep)


def prune_backups(backup_dir: Path, pattern: str, keep: int) -> list[Path]:
    """只留最新的 keep 份備份（檔名帶 YYYY-MM-DD 日期，照檔名排序就是照日期），回傳刪掉的。keep ≤ 0 不刪。"""
    if keep <= 0:
        return []
    stale = sorted(Path(backup_dir).glob(pattern))[:-keep]
    for path in stale:
        path.unlink(missing_ok=True)
    return stale


def replace_text(path: str | Path, text: str, *, backup_dir: str | Path, keep: int = 14) -> None:
    """把 `path` 換成 `text`。失敗時拋例外、原檔不動。"""
    path = Path(path)
    _backup_once_a_day(path, Path(backup_dir), keep)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        if path.exists():
            shutil.copymode(path, tmp)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class NotWrittenError(OSError):
    """確定沒寫、原檔不動：檔案不在（沒給 `missing_ok`）、讀不到、換名失敗、換名前兩次都被別人改了。"""


class ConcurrentEditError(NotWrittenError):
    """讀完到換名之間，檔案連兩次被別人改了：這次不寫，請呼叫端晚點再試。"""


@dataclass(frozen=True)
class Rewrite:
    """`update_text` 的結果。`before`＝這次照著改的內容；`after`＝寫進去的（沒寫就等於 `before`）；
    `overwritten`＝換名之後讀回來已經不是 `after`（換名後馬上有人存檔）。"""
    before: str
    after: str
    written: bool
    overwritten: bool = False


#: 每個路徑一把鎖：同一個行程裡寫同一個檔一個一個來
_PATH_LOCKS: dict[str, threading.Lock] = {}
_PATH_LOCKS_GUARD = threading.Lock()


def _path_lock(path: Path) -> threading.Lock:
    key = str(path.resolve())
    with _PATH_LOCKS_GUARD:
        return _PATH_LOCKS.setdefault(key, threading.Lock())


def _read_latest(path: Path, missing_ok: bool) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        if missing_ok:
            return ""
        raise NotWrittenError(f"{path} 不存在，沒有寫入") from None
    except (OSError, UnicodeDecodeError) as exc:
        raise NotWrittenError(f"{path} 讀不到，沒有寫入：{exc}") from exc


def update_text(path: str | Path, transform: Callable[[str], Optional[str]], *, backup_dir: str | Path,
                keep: int = 14, missing_ok: bool = False) -> Rewrite:
    """照磁碟上最新的內容改寫 `path`：`transform(舊內容)` 回新內容（回 None 或跟原文一樣就不寫）。transform 丟的例外原樣往外
    （那時還沒寫）。換名前再讀一次全文，跟剛才讀的不同就照最新的再算一次；第二次還是被改丟 `ConcurrentEditError`。"""
    path = Path(path)
    with _path_lock(path):
        for _ in range(2):
            old = _read_latest(path, missing_ok)
            new = transform(old)
            if new is None or new == old:
                return Rewrite(old, old, written=False)
            if _read_latest(path, missing_ok) != old:
                logger.info("%s 在讀完之後被改了，照最新的內容重算一次", path)
                continue
            try:
                replace_text(path, new, backup_dir=backup_dir, keep=keep)
            except OSError as exc:
                raise NotWrittenError(f"{path} 寫入失敗，沒有寫入：{exc}") from exc
            hot_files.forget(path)
            try:
                back: Optional[str] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                back = None
            if back != new:
                logger.warning("%s 剛寫完就被別人改了（換名之後）", path)
            return Rewrite(old, new, written=True, overwritten=back != new)
        raise ConcurrentEditError(f"{path} 一直被別人改，這次沒有寫入，請晚點再試")


# ---------- JSON 原文只改指定的鍵 ----------

@dataclass(frozen=True)
class JsonSet:
    """把 `path`（物件鍵的 tuple，不走陣列索引）設成 `value`；鍵不在就插在同一個物件的 `after` 那個兄弟後面
    （沒給或找不到就插在物件最後）。上一層要已經存在。"""
    path: tuple[str, ...]
    value: Any
    after: Optional[str] = None


@dataclass(frozen=True)
class JsonDelete:
    """刪掉 `path` 這個成員（不在就不動）。"""
    path: tuple[str, ...]


JsonChange = Union[JsonSet, JsonDelete]


@dataclass
class _Node:
    start: int
    end: int
    kind: str                                   # object／array／scalar
    members: list["_Member"] = field(default_factory=list)


@dataclass
class _Member:
    key: str
    key_start: int
    value: _Node


class _Scanner:
    """走過 JSON 原文，記下每個物件成員的鍵、值的字元範圍；字串跳脫、巢狀、數字、true/false/null 都認。"""

    def __init__(self, text: str) -> None:
        self.text = text
        self.i = 0

    def scan(self) -> _Node:
        node = self._value()
        self._space()
        if self.i != len(self.text):
            raise ValueError(f"JSON 後面還有多的內容（第 {self.i} 個字）")
        return node

    def _space(self) -> None:
        while self.i < len(self.text) and self.text[self.i] in " \t\r\n":
            self.i += 1

    def _value(self) -> _Node:
        self._space()
        if self.i >= len(self.text):
            raise ValueError("JSON 不完整")
        ch = self.text[self.i]
        if ch == "{":
            return self._object()
        if ch == "[":
            return self._array()
        start = self.i
        if ch == '"':
            self._string()
        else:
            while self.i < len(self.text) and self.text[self.i] not in ",]} \t\r\n":
                self.i += 1
            json.loads(self.text[start:self.i])     # 數字、true、false、null；讀不懂就丟 ValueError
        return _Node(start, self.i, "scalar")

    def _string(self) -> str:
        start = self.i
        self.i += 1
        while self.i < len(self.text):
            ch = self.text[self.i]
            if ch == "\\":
                self.i += 2
                continue
            self.i += 1
            if ch == '"':
                return json.loads(self.text[start:self.i])
        raise ValueError("字串沒有收尾")

    def _object(self) -> _Node:
        node = _Node(self.i, -1, "object")
        self.i += 1
        self._space()
        if self.text[self.i:self.i + 1] == "}":
            self.i += 1
            node.end = self.i
            return node
        while True:
            self._space()
            key_start = self.i
            if self.text[self.i:self.i + 1] != '"':
                raise ValueError(f"第 {self.i} 個字應該是鍵")
            key = self._string()
            self._space()
            if self.text[self.i:self.i + 1] != ":":
                raise ValueError(f"第 {self.i} 個字應該是冒號")
            self.i += 1
            node.members.append(_Member(key, key_start, self._value()))
            self._space()
            ch = self.text[self.i:self.i + 1]
            self.i += 1
            if ch == "}":
                node.end = self.i
                return node
            if ch != ",":
                raise ValueError(f"第 {self.i - 1} 個字應該是逗號或右大括號")

    def _array(self) -> _Node:
        start = self.i
        self.i += 1
        self._space()
        if self.text[self.i:self.i + 1] == "]":
            self.i += 1
            return _Node(start, self.i, "array")
        while True:
            self._value()
            self._space()
            ch = self.text[self.i:self.i + 1]
            self.i += 1
            if ch == "]":
                return _Node(start, self.i, "array")
            if ch != ",":
                raise ValueError(f"第 {self.i - 1} 個字應該是逗號或右中括號")


def _line_indent(text: str, pos: int) -> Optional[str]:
    """`pos` 那一行前面的縮排；那一行在 `pos` 前面還有別的字（同一行好幾個成員）回 None。"""
    line_start = text.rfind("\n", 0, pos) + 1
    prefix = text[line_start:pos]
    return prefix if not prefix.strip() else None


def _render(value: Any, *, multiline: bool, indent: str) -> str:
    if not isinstance(value, (list, dict)) or not multiline:
        return json.dumps(value, ensure_ascii=False)
    return json.dumps(value, ensure_ascii=False, indent=2).replace("\n", "\n" + indent)


def _find_object(root: _Node, path: Sequence[str]) -> _Node:
    node = root
    for key in path:
        member = next((m for m in node.members if m.key == key), None) if node.kind == "object" else None
        if member is None or member.value.kind != "object":
            raise ValueError(f"找不到物件 {'.'.join(path)}")
        node = member.value
    if node.kind != "object":
        raise ValueError("最外層不是 JSON 物件")
    return node


def _apply_one(text: str, change: JsonChange) -> str:
    root = _Scanner(text).scan()
    parent = _find_object(root, change.path[:-1])
    key = change.path[-1]
    index = next((n for n, m in enumerate(parent.members) if m.key == key), None)
    if isinstance(change, JsonDelete):
        if index is None:
            return text
        member = parent.members[index]
        if index + 1 < len(parent.members):
            return text[:member.key_start] + text[parent.members[index + 1].key_start:]
        if index > 0:
            return text[:parent.members[index - 1].value.end] + text[member.value.end:]
        return text[:parent.start + 1] + text[parent.end - 1:]
    if index is not None:
        member = parent.members[index]
        old = text[member.value.start:member.value.end]
        indent = _line_indent(text, member.key_start)
        # 空的 `[]` 看不出原本的樣子，跟純量一樣：成員自己一行就照多行寫
        unstyled = member.value.kind == "scalar" or not old[1:-1].strip()
        multiline = "\n" in old or (unstyled and indent is not None)
        rendered = _render(change.value, multiline=multiline, indent=indent or "")
        return text[:member.value.start] + rendered + text[member.value.end:]
    # 鍵不在：插在指定的兄弟後面（沒有就物件最後），縮排與值的樣子照那個兄弟
    sibling = next((m for m in parent.members if m.key == change.after), None) if change.after else None
    if sibling is None and parent.members:
        sibling = parent.members[-1]
    entry_key = json.dumps(key, ensure_ascii=False)
    if sibling is None:
        outer = _line_indent(text, parent.start) or ""
        indent = outer + "  "
        rendered = _render(change.value, multiline=True, indent=indent)
        return text[:parent.start + 1] + f"\n{indent}{entry_key}: {rendered}\n{outer}" + text[parent.end - 1:]
    indent = _line_indent(text, sibling.key_start)
    sibling_text = text[sibling.value.start:sibling.value.end]
    multiline = indent is not None and ("\n" in sibling_text or sibling.value.kind != "array")
    rendered = _render(change.value, multiline=multiline, indent=indent or "")
    joint = f",\n{indent}" if indent is not None else ", "
    at = sibling.value.end
    return text[:at] + f"{joint}{entry_key}: {rendered}" + text[at:]


def _apply_to_data(data: Any, change: JsonChange) -> None:
    node = data
    for key in change.path[:-1]:
        node = node[key]
    if isinstance(change, JsonDelete):
        node.pop(change.path[-1], None)
    else:
        node[change.path[-1]] = change.value


def edit_json_text(text: str, changes: Sequence[JsonChange]) -> str:
    """JSON 原文只改 `changes` 指定的鍵，其他字一個都不動。改完核對 `json.loads(結果)` 跟「把 changes 套在 `json.loads(原文)` 上」
    一樣，不一樣（掃描器有錯）就丟 `ValueError`、不回結果。只用標準庫，不認得任何特定檔案。"""
    expected = json.loads(text)
    result = text
    for change in changes:
        if not change.path:
            raise ValueError("要改的鍵是空的")
        result = _apply_one(result, change)
        _apply_to_data(expected, change)
    if json.loads(result) != expected:
        raise ValueError("JSON 原地改完的意思跟要改的不一樣，沒有寫")
    return result
