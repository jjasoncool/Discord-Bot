"""bot 執行時寫的 JSON（`settings/runtime/*.json`：透過 Discord 設的值與它自己的紀錄——面板、點名、音樂、價格表、關鍵字監控…）的唯一讀寫機制。

架構定位：基礎層（`utils`）。上層：所有要記「我上次做到哪」的功能與介面層模組（面板置底 `panel_bump`、
點名、音樂、自介投稿、隔離 thread、週期提醒）。下層：`utils.hot_files`（讀，mtime 快取、壞檔沿用上次）、
`utils.safe_write`（寫，暫存檔換名、每天第一次改寫前備份到 `default_backup_dir()`，預設 `LOGS_DIR/runtime_backup`；
`update` 走 `update_text`：讀磁碟上最新的、同一個檔在行程內排隊、換名前再比一次）。

介面：
- `load(path) -> dict`：讀整份；缺檔或壞檔回空 dict，回傳的是複本，改它不會寫回。
- `save(path, data)`：整份換掉（呼叫端自己持有完整狀態時用）；寫完丟掉這個檔的熱讀快取，下一次 `load` 一定重讀。
- `update(path, **fields)`：讀磁碟上最新的內容、只合併這幾個頂層欄位再寫回（多個地方各寫自己的欄位時用；兩條路同時寫
  不同欄位不會互相蓋掉）。
- 寫入失敗拋例外，要不要吞由呼叫端決定（面板置底吞掉記 log，點名記 log）。

規則：
- `settings/runtime/` 底下的檔只能經過這裡讀寫（守衛 `test_shared_conventions`）；路徑用 `sys_settings.paths.runtime_path()`。
- 人手改的設定檔（`settings/` 底下：`article_relay.json`、`switches.json`、字典、prompt）不是這裡的對象，
  它們走各自的熱讀檔。音樂把兩種分開：歌單檔 `settings/music_playlists.json` 人手改、走熱讀檔；狀態檔 `settings/runtime/music.json` 程式寫、走這裡。

例外與決策：
- 留 JSON 檔、不搬進 SQLite（StateDB）：九個檔加起來不到 10 KB，問題是七套讀寫各自為政，不是容量；搬進資料庫要遷移資料、
  每個檔都要備份與確認，換到的只是少幾個檔。
- 備份放 `LOGS_DIR/runtime_backup`（和 config.json、字典的備份同一處），不放 `settings/`：備份是歷史紀錄，不該和程式一起掛載。
- 寫完丟快取：熱讀快取只看修改時間，同一瞬間寫兩次時修改時間一樣，不丟的話之後讀到的是第一次的內容，
  `update` 還會拿舊內容合併、蓋掉第二次寫的欄位。
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

from sys_settings.paths import LOGS_DIR
from utils.hot_files import forget, read_parsed
from utils.safe_write import replace_text, update_text

#: 每天第一次改寫前備份到這裡；環境變數 `RUNTIME_BACKUP_DIR` 可換（測試套件換成暫存目錄）
DEFAULT_BACKUP_DIR = str(LOGS_DIR / "runtime_backup")


def default_backup_dir() -> str:
    return os.environ.get("RUNTIME_BACKUP_DIR") or DEFAULT_BACKUP_DIR


def _parse(raw: str):
    return json.loads(raw)   # 不是 dict 的內容由呼叫端當成空的


def load(path: str | Path) -> dict:
    data = read_parsed(path, parse=_parse, label="狀態檔", missing_ok=True)
    return copy.deepcopy(data) if isinstance(data, dict) else {}


def save(path: str | Path, data: dict, *, backup_dir: str | Path | None = None) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    replace_text(path, json.dumps(data, ensure_ascii=False, indent=2),
                 backup_dir=backup_dir if backup_dir is not None else default_backup_dir())
    forget(path)


def update(path: str | Path, *, backup_dir: str | Path | None = None, **fields) -> None:
    Path(path).parent.mkdir(parents=True, exist_ok=True)

    def transform(raw: str) -> str:
        try:
            data = json.loads(raw) if raw.strip() else {}
        except ValueError:
            data = load(path)   # 磁碟上的壞了：照「壞檔沿用上次」拿上次讀到的好內容合併
        if not isinstance(data, dict):
            data = {}
        data.update(fields)
        return json.dumps(data, ensure_ascii=False, indent=2)

    update_text(path, transform, missing_ok=True,
                backup_dir=backup_dir if backup_dir is not None else default_backup_dir())
