"""改寫使用者也會手改的文字檔：先寫暫存檔再換名，每天第一次改寫前備份一份；改之前讀磁碟上最新的內容、換名前再比一次。

架構定位：基礎層（utils），只依賴標準庫、`sys_settings.time_settings` 與 `utils.hot_files`（寫完丟掉熱讀快取）。
  上層：config.json（`ChannelConfig.update_config`）、表情與貼圖字典、`runtime_file`、LLM runtime 設定檔的寫入、
  Hermes 的身分檔、市集資料庫的每日備份（`prune_backups`）。下層：檔案系統。

介面：
- `update_text(path, transform, *, backup_dir, keep=14, missing_ok=False) -> Rewrite`：讀最新內容 → `transform(舊)` 回新內容
  （回 None 或一樣＝不用寫）→ 換名前再讀一次、被改了就照最新的重算一次 → 換名、丟熱讀快取。
- `replace_text(path, text, backup_dir=, keep=)`：整份換掉（內容整份由程式產生、不必讀舊的時用）。
- `prune_backups(backup_dir, pattern, keep)`：每日備份的檔名帶日期，照檔名排序後只留最新的 keep 份。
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
"""
from __future__ import annotations

import logging
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional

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
