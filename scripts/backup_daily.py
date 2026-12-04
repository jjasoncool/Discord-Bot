"""每日備份：兩個 Postgres 資料庫、SQLite 檔、Hermes 資料與幾樣不含密鑰的雜項，寫進 VM 上當天日期的資料夾，留 3 份。

架構定位：主機上的維運腳本，不在容器裡跑、不屬於 bot 的分層。在主機上用系統的 python3 跑，只用標準庫、
  不 import 專案的模組（主機沒裝專案的套件）；測試 `scripts/test/test_backup_daily.py` 也在主機跑。
  上層：群主在主機上手動跑（狀態面板與私訊叫他補跑的就是第一行）；要排程時照下面「主機排程」加進 crontab。
      python3 scripts/backup_daily.py          （跑一輪備份）
      python3 scripts/backup_daily.py test     （只跑這支腳本自己的測試）
  Windows 主機之後經 SSH 把日期資料夾抓走（不在這裡）。
  下層：docker CLI（pgvector 容器裡的 psql、pg_dump、pg_restore）、git、sqlite3 的線上備份 API、tarfile。
  bot 只讀它寫的狀態檔：`commands.admin_status` 的「備份」一項（容器裡看得到 logs/）。

介面：
- `main(argv=None) -> int`：不帶參數跑一輪，回 exit code（0＝做完、今天已經做過或另一輪正在跑；1＝失敗）；
  `test` 只跑自己的測試（`run_own_tests`）；其他參數印用法、結束碼 2，不備份。
- `run_backup(config) -> int`：跑一輪，回 exit code 同上；路徑、跑指令、時鐘、剩餘空間都從 `Config` 拿，測試換成暫存目錄與假的。
- `run_own_tests(tests=OWN_TESTS, timeout=OWN_TESTS_TIMEOUT_S) -> int`：用現在的 python 開子行程跑測試檔
  （不寫 __pycache__）、在測試的資料夾裡跑、有時限，輸出直接上畫面；過了回 0，沒過、找不到、沒跑完回 1。
  它開的子行程設環境變數 `OWN_TESTS_ENV`：在那裡面又被叫到時直接回 1，測試忘了換成假的也不會一層層開下去。
- 產出 `data/backups/<YYYY-MM-DD>/`：
  `<資料庫>.dump`（pg_dump -Fc，還原用 pg_restore）、`articles.db`、`sent_articles.db`、`market.db`、
  `hermes/` 底下 Hermes 的各個 .db（相對位置照原樣）、`hermes.tar.gz`（Hermes 其他檔）、`repo.bundle`（git clone 得回來）、
  `settings_runtime.tar.gz`、`doc.tar.gz`、`MANIFEST`（最後寫：第一行日期與工具版本，之後每行 `sha256  大小  相對路徑`）。
- 狀態檔 `logs/backup_status.json`：date、ok、started_at、finished_at、size_bytes、error，
  與上次成功的 last_success_date、last_success_at、last_success_size_bytes（這輪失敗時照抄上一份）。

主機排程（`crontab -e` 加這兩行；flock 擋兩輪重疊，log 接到 logs/backup.log）：
    40 7 * * * /usr/bin/flock -n /home/jason/discord/run/backup.lock /usr/bin/python3 /home/jason/discord/scripts/backup_daily.py >> /home/jason/discord/logs/backup.log 2>&1
    30 12 * * * /usr/bin/flock -n /home/jason/discord/run/backup.lock /usr/bin/python3 /home/jason/discord/scripts/backup_daily.py >> /home/jason/discord/logs/backup.log 2>&1

規則：
- 一天一份（台北日期）：當天的資料夾已經有 MANIFEST 就說「今天已經備份過」結束，12:30 那輪只在早上失敗或沒跑時補做。
- 先寫進 `.tmp-<日期>/`，每個檔與資料夾 fsync 之後才換名成日期資料夾；開頭清掉上次留下的 `.tmp-<日期>/`。
- 不備份密鑰：任何 .env、Telegram session、名字像密鑰的檔（auth、token、secret、credential…）；
  Postgres 的帳號在容器裡展開（"$POSTGRES_USER"），這裡不讀 .env。
- 剩餘空間要有「最新一份完整備份的大小（沒有就 5 GB）＋ 10 GB 保留」才開始：Postgres 跟備份在同一個 XFS 上，塞滿它會掛掉。
- SQLite 檔都有別的行程在寫（WAL）：不用 cp，用 sqlite3 的線上備份 API 從唯讀連線複製，副本改回單檔模式再檢查
  （大檔 quick_check，integrity_check 太慢；小檔 integrity_check）。
- Postgres 的匯出要整份讀得回來才算數：串給 pg_restore 從頭讀到尾（pg_restore -l 只讀目錄，截斷看不出來）。
- 容器裡的 psql、pg_dump、pg_restore 都用容器的 `timeout` 自己帶時限：主機這邊逾時只砍得掉 docker CLI，容器裡的
  照跑、握著快照與每張表的鎖，下一輪還會再開一份。
- 只刪名字是日期的資料夾，只留最新 3 份有 MANIFEST 的；備份資料夾裡別的東西（手動的 pg_dumpall）不碰。
- 任何一步失敗：記 log、刪掉暫存資料夾、狀態檔寫 ok=false、exit 1。log 印到 stdout。

例外與決策：
- `os.nice(10)` 只降得到這個行程與它叫的 docker、git CLI；pg_dump 和服務它的 Postgres 後端在容器裡，這裡調不到。
- 市集資料庫：bot 每天 03:30 已經做了一份檢查過的 `market_backup/market_<日期>.db`，有今天的就直接複製那份，沒有才線上備份正本。
- Hermes 的檔一個一個先讀進暫存再放進壓縮檔：讀的時候被改的檔照讀到的內容放、讀之前不見的略過並寫進 log，整輪不因此失敗。
- 唯讀連線碰到旁邊沒有 -wal 的 WAL 資料庫（例：Hermes 的 cron/executions.db）時，SQLite 會在旁邊建出空的 -wal、-shm，
  關掉後也留著；資料庫本身不動，Hermes 之後照常沿用。
- 腳本自己也鎖住備份資料夾（flock）：手動多跑一輪時，不會把正在跑的那輪的暫存資料夾當成殘留刪掉。
- 不備份 Postgres 的帳號（pg_dumpall --globals-only）：裡面有密碼雜湊；容器第一次啟動時照 .env 建回帳號。
- 備份前不先跑自己的測試，只在群主下 `test` 時跑：排程或沒人看著時，不要因為測試沒過就少一天備份；
  備份真的失敗時，狀態面板的「備份」會亮紅、私訊群主。
"""
from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger("backup_daily")

#: 這個檔在 <repo>/scripts/，往上一層是 repo
REPO_ROOT = Path(__file__).resolve().parents[1]
#: 這支腳本自己的測試
OWN_TESTS = Path(__file__).resolve().parent / "test" / "test_backup_daily.py"
#: 自己的測試最多跑多久（秒）：平常十幾秒
OWN_TESTS_TIMEOUT_S = 600
#: 跑自己的測試的子行程設這個環境變數：在那裡面又叫到 run_own_tests，就是有測試忘了換成假的
OWN_TESTS_ENV = "BACKUP_DAILY_SELF_TEST"
TAIPEI = ZoneInfo("Asia/Taipei")
GB = 1024 ** 3
#: 留幾份完整的備份
KEEP = 3
#: 開始前除了這次要寫的量，還要留給 Postgres 的空間
RESERVE_BYTES = 10 * GB
#: 還沒有任何完整備份時，估計這次要寫多少
FIRST_ESTIMATE_BYTES = 5 * GB
MANIFEST = "MANIFEST"
DATE_DIR = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TMP_DIR = re.compile(r"^\.tmp-\d{4}-\d{2}-\d{2}$")
#: 資料庫名稱要放進容器裡的 shell 指令，只收這個樣子
DB_NAME = re.compile(r"^[a-z_][a-z0-9_]*$")
PG_CONTAINER = "pgvector"
#: 比這大的 SQLite 副本只做 quick_check（articles.db 幾百 MB，integrity_check 要很久）
FULL_CHECK_MAX_BYTES = 64 * 1024 ** 2
#: 放進壓縮檔前，檔案先讀進的暫存超過這麼大就落地（落在這次的暫存資料夾裡，不佔記憶體）
SPOOL_MAX_BYTES = 32 * 1024 ** 2
DB_SUFFIXES = (".db", ".sqlite", ".sqlite3")
#: 執行中才有、還原時用不到的檔：鎖、pid、socket、WAL 與 rollback journal（.db 走備份 API）、寫到一半的暫存
TRANSIENT_SUFFIXES = (".lock", ".pid", ".sock", ".tmp", "-wal", "-shm", "-journal")
#: 任何一層都不收的資料夾：可重建的快取、套件
SKIP_DIRS = frozenset({".cache", ".npm", "node_modules", "venv", ".venv", "__pycache__"})
#: Hermes 最上層不收的資料夾：紀錄、它自己的設定備份、快取
HERMES_SKIP_TOP = frozenset({"logs", "backups", "cache", "audio_cache", "image_cache"})
_SECRET_WORDS = re.compile(r"auth|secret|token|credential|passw|api[_-]?key|private[_-]?key")
_SECRET_NAMES = frozenset({".netrc", ".pgpass", ".git-credentials"})
_SECRET_PREFIXES = (".env.", "id_rsa", "id_ed25519", "id_ecdsa")
_SECRET_SUFFIXES = (".env", ".pem", ".key", ".p12", ".pfx", ".kdbx", ".session", ".session-journal")

#: 各指令最多等多久（秒）；逾時整輪算失敗
LIST_TIMEOUT_S = 120
DUMP_TIMEOUT_S = 3 * 3600
VERIFY_TIMEOUT_S = 3 * 3600
GIT_TIMEOUT_S = 1800
VERSION_TIMEOUT_S = 60
#: 容器裡的指令自己帶時限（容器的 `timeout`）：主機這邊逾時只砍得掉 docker CLI，容器裡的 pg_dump、psql 會照跑、
#: 一直握著快照與每張表的鎖，下一輪又開一份。主機這邊多等這麼久，讓容器那端先停
CLIENT_MARGIN_S = 120
#: 容器的 `timeout` 時間到時的結束碼
TIMED_OUT = 124


def in_container(command: str, seconds: int) -> str:
    """容器裡跑的 shell 指令：時間到先送 TERM、再過 30 秒送 KILL。"""
    return f"exec timeout -s TERM -k 30 {int(seconds)} {command}"


#: 在 pgvector 容器裡列出要備份的資料庫；帳號在容器裡展開，不從 .env 讀
LIST_DATABASES_SQL = "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'"
LIST_DATABASES_SH = in_container(f'psql -U "$POSTGRES_USER" -d postgres -Atc "{LIST_DATABASES_SQL}"', LIST_TIMEOUT_S)
VERIFY_SH = in_container("pg_restore -f /dev/null", VERIFY_TIMEOUT_S)


class BackupError(Exception):
    """備份的某一步沒成：訊息直接寫進 log 與狀態檔。"""


@dataclass(frozen=True)
class Result:
    returncode: int
    stdout: bytes = b""
    stderr: bytes = b""


Runner = Callable[..., Result]


def run_command(args: list[str], *, stdin=None, stdout=None, timeout: float) -> Result:
    """跑一個外部指令。stdin／stdout 給檔案物件就直接串流（大檔不進記憶體），沒給 stdout 就收進記憶體；
    逾時砍掉行程、丟 BackupError。"""
    try:
        done = subprocess.run(args, stdin=stdin if stdin is not None else subprocess.DEVNULL,
                              stdout=stdout if stdout is not None else subprocess.PIPE,
                              stderr=subprocess.PIPE, timeout=timeout, check=False)
    except subprocess.TimeoutExpired as exc:
        raise BackupError(f"{args[0]} 超過 {timeout:.0f} 秒沒做完，已中止：{' '.join(args[:4])} …") from exc
    except OSError as exc:
        raise BackupError(f"{args[0]} 跑不起來：{exc}") from exc
    return Result(done.returncode, done.stdout or b"", done.stderr or b"")


def _now_taipei() -> datetime:
    return datetime.now(TAIPEI)


def _free_bytes(path: Path) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


@dataclass
class Config:
    repo: Path
    backups_root: Path
    status_file: Path
    #: (備份裡的檔名, 來源)：別的行程一直在寫的 SQLite
    sqlite_files: tuple
    market_db: Path
    market_backup_dir: Path
    hermes_dir: Path
    #: (壓縮檔名, 資料夾)：不含密鑰的雜項
    archives: tuple
    docker: str = "docker"
    git: str = "git"
    pg_container: str = PG_CONTAINER
    keep: int = KEEP
    reserve_bytes: int = RESERVE_BYTES
    first_estimate_bytes: int = FIRST_ESTIMATE_BYTES
    run: Runner = run_command
    now: Callable[[], datetime] = _now_taipei
    free_bytes: Callable[[Path], int] = _free_bytes

    @classmethod
    def for_repo(cls, repo: Path, **overrides) -> "Config":
        """repo 底下的固定位置；overrides 換掉其中幾項（測試用）。"""
        repo = Path(repo)
        src = repo / "src"
        values = dict(
            repo=repo,
            backups_root=repo / "data" / "backups",
            status_file=repo / "logs" / "backup_status.json",
            sqlite_files=(("articles.db", src / "scraper" / "articles.db"),
                          ("sent_articles.db", src / "services" / "sent_articles.db")),
            market_db=src / "services" / "market.db",
            market_backup_dir=src / "services" / "market_backup",
            hermes_dir=repo / "data" / "hermes",
            archives=(("settings_runtime.tar.gz", src / "settings" / "runtime"), ("doc.tar.gz", repo / "doc")),
        )
        values.update(overrides)
        return cls(**values)


# ---------- 一輪 ----------

def run_backup(cfg: Config) -> int:
    """跑一輪；回 exit code。"""
    started = cfg.now()
    today = started.date().isoformat()
    root = cfg.backups_root
    root.mkdir(parents=True, exist_ok=True)
    lock = _try_lock(root)
    if lock is None:
        logger.warning("另一輪備份正在跑（%s 鎖著），這輪不做", root)
        return 0
    try:
        return _run_locked(cfg, started, today)
    finally:
        os.close(lock)


def _run_locked(cfg: Config, started: datetime, today: str) -> int:
    root = cfg.backups_root
    final = root / today
    if (final / MANIFEST).is_file():
        logger.info("今天已經備份過：%s", final)
        return 0
    tmp = root / f".tmp-{today}"
    logger.info("開始備份 %s", today)
    try:
        clear_leftovers(root)
        if final.exists() or final.is_symlink():
            logger.warning("%s 沒有 MANIFEST（上次沒做完），刪掉重做", final)
            _remove(final)
        check_free_space(cfg)
        tmp.mkdir(mode=0o700)
        versions = backup_everything(cfg, tmp, today)
        write_manifest(tmp, today, started, versions)
        fsync_tree(tmp)
        os.rename(tmp, final)
        _fsync_dir(root)
    except Exception as exc:  # 任何一步壞了都要清掉暫存、寫下失敗；程式自己的錯也一樣（附堆疊）
        logger.error("備份失敗：%s", exc, exc_info=not isinstance(exc, BackupError))
        _remove(tmp)
        return _finish(cfg, today=today, started=started, ok=False, size=None, error=str(exc) or type(exc).__name__)
    size = tree_size(final)
    removed = prune(root, cfg.keep)
    logger.info("備份完成：%s，%s，花了 %.0f 秒；刪掉舊的 %s", final, _human(size),
                (cfg.now() - started).total_seconds(), "、".join(removed) or "沒有")
    return _finish(cfg, today=today, started=started, ok=True, size=size, error=None)


def _finish(cfg: Config, *, today: str, started: datetime, ok: bool, size: Optional[int], error: Optional[str]) -> int:
    try:
        write_status(cfg.status_file, date=today, ok=ok, started=started, finished=cfg.now(), size=size, error=error)
    except OSError as exc:
        logger.error("狀態檔寫不進去（%s）：%s；bot 的面板會看不到這輪", cfg.status_file, exc)
        return 1
    return 0 if ok else 1


def backup_everything(cfg: Config, tmp: Path, today: str) -> dict:
    """依序做每一樣，回 MANIFEST 第一行要寫的工具版本。"""
    versions = {"python": platform.python_version(), "sqlite": sqlite3.sqlite_version,
                "pg_dump": _tool_version(cfg, [cfg.docker, "exec", cfg.pg_container, "pg_dump", "--version"]),
                "git": _tool_version(cfg, [cfg.git, "--version"])}
    for name in list_databases(cfg):
        dump_database(cfg, name, tmp / f"{name}.dump")
    for name, source in cfg.sqlite_files:
        _timed(f"SQLite {name}", lambda: backup_sqlite(Path(source), tmp / name))
    logger.info("市集資料庫：%s", backup_market(cfg, tmp, today))
    backup_hermes(cfg.hermes_dir, tmp)
    backup_repo(cfg, tmp)
    for name, folder in cfg.archives:
        folder = Path(folder)
        if not folder.is_dir():
            logger.warning("%s 不存在，%s 這次沒有", folder, name)
            continue
        selection = collect_tree(folder, split_databases=False)
        write_archive(tmp / name, folder, folder.name, selection.files)
        _log_selection(name, selection)
    return versions


def _timed(label: str, step: Callable[[], None]) -> None:
    began = time.monotonic()
    step()
    logger.info("%s：%.0f 秒", label, time.monotonic() - began)


def _tool_version(cfg: Config, args: list[str]) -> str:
    """`xxx --version` 第一行的最後一段；查不到寫問號（版本只是記錄，不擋備份）。"""
    try:
        result = cfg.run(args, timeout=VERSION_TIMEOUT_S)
    except BackupError:
        return "?"
    lines = result.stdout.decode("utf-8", "replace").strip().splitlines()
    if result.returncode != 0 or not lines:
        return "?"
    words = lines[0].split()
    # pg_dump (PostgreSQL) 18.6 (Debian …)：取第一個像版本號的那段
    return next((w for w in words if re.fullmatch(r"\d+(\.\d+)+", w)), words[-1] if words else "?")


# ---------- 鎖、殘留、空間 ----------

def _try_lock(folder: Path) -> Optional[int]:
    """鎖住備份資料夾本身（flock 對資料夾也有效，不用另放鎖檔）；已經有人鎖著回 None。"""
    fd = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def clear_leftovers(root: Path) -> list[str]:
    """刪掉上次中斷留下的 `.tmp-<日期>/`；別的名字不碰。"""
    removed = []
    for entry in sorted(root.iterdir()):
        if TMP_DIR.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink():
            shutil.rmtree(entry)
            removed.append(entry.name)
    if removed:
        logger.info("清掉上次留下的暫存資料夾：%s", "、".join(removed))
    return removed


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def complete_backups(root: Path) -> list[Path]:
    """名字是日期、裡面有 MANIFEST 的資料夾，舊的在前。"""
    return sorted(entry for entry in root.iterdir()
                  if DATE_DIR.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink()
                  and (entry / MANIFEST).is_file())


def check_free_space(cfg: Config) -> None:
    newest = complete_backups(cfg.backups_root)[-1:]
    expected = tree_size(newest[0]) if newest else cfg.first_estimate_bytes
    need = expected + cfg.reserve_bytes
    free = cfg.free_bytes(cfg.backups_root)
    if free < need:
        basis = f"最新一份 {newest[0].name} {_human(expected)}" if newest else f"還沒有完整備份，估 {_human(expected)}"
        raise BackupError(f"剩餘空間不夠：只剩 {_human(free)}，要 {_human(need)}（{basis}，加保留 {_human(cfg.reserve_bytes)}）；"
                          "Postgres 也在這顆磁碟上，塞滿會讓它掛掉")
    logger.info("剩餘空間 %s，這次預計 %s", _human(free), _human(expected))


def tree_size(folder: Path) -> int:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(folder):
        for name in filenames:
            try:
                total += os.lstat(os.path.join(dirpath, name)).st_size
            except FileNotFoundError:
                continue
    return total


# ---------- Postgres ----------

def list_databases(cfg: Config) -> list[str]:
    result = cfg.run([cfg.docker, "exec", cfg.pg_container, "sh", "-c", LIST_DATABASES_SH],
                     timeout=LIST_TIMEOUT_S + CLIENT_MARGIN_S)
    if result.returncode != 0:
        raise BackupError(f"列不出 Postgres 的資料庫（{_exit(result)}）：{_tail(result.stderr)}")
    names = [line.strip() for line in result.stdout.decode("utf-8", "replace").splitlines() if line.strip()]
    bad = [name for name in names if not DB_NAME.fullmatch(name)]
    if bad:
        raise BackupError(f"資料庫名稱不合規則（只收小寫英數與底線），不放進指令：{bad}")
    if not names:
        raise BackupError("Postgres 一個資料庫都沒列到")
    return sorted(names)


def dump_command(name: str) -> str:
    """容器裡跑 pg_dump 的 shell 指令；名稱先驗過才拼進去。"""
    if not DB_NAME.fullmatch(name):
        raise BackupError(f"資料庫名稱不合規則：{name!r}")
    return in_container(f'pg_dump -U "$POSTGRES_USER" -d {name} -Fc -Z zstd:3 --lock-wait-timeout=60s', DUMP_TIMEOUT_S)


def _exit(result: Result) -> str:
    return "做太久，容器裡的時限到了" if result.returncode == TIMED_OUT else f"exit {result.returncode}"


def dump_database(cfg: Config, name: str, dest: Path) -> None:
    """匯出一個資料庫到 dest（串流，不經記憶體），再整份串給 pg_restore 讀一遍確認讀得完。"""
    began = time.monotonic()
    command = dump_command(name)
    with open(dest, "xb") as out:
        result = cfg.run([cfg.docker, "exec", cfg.pg_container, "sh", "-c", command], stdout=out,
                         timeout=DUMP_TIMEOUT_S + CLIENT_MARGIN_S)
        out.flush()
        os.fsync(out.fileno())
    if result.returncode != 0:
        raise BackupError(f"匯出 {name} 失敗（pg_dump {_exit(result)}）：{_tail(result.stderr)}")
    with open(dest, "rb") as f:
        head = f.read(5)
    if head != b"PGDMP":
        raise BackupError(f"{name} 的匯出不是 pg_dump 的格式（開頭 {head!r}）")
    with open(dest, "rb") as f:
        check = cfg.run([cfg.docker, "exec", "-i", cfg.pg_container, "sh", "-c", VERIFY_SH],
                        stdin=f, timeout=VERIFY_TIMEOUT_S + CLIENT_MARGIN_S)
    if check.returncode != 0:
        raise BackupError(f"{name} 的匯出讀不完整（pg_restore {_exit(check)}）：{_tail(check.stderr)}")
    logger.info("Postgres %s：%s，%.0f 秒（含整份讀回一次）", name, _human(dest.stat().st_size), time.monotonic() - began)


# ---------- SQLite ----------

def readonly_uri(path: Path) -> str:
    """唯讀連線字串：不用 immutable（會看不到還在 WAL 裡的寫入）。"""
    return f"file:{urllib.parse.quote(str(Path(path).resolve()))}?mode=ro"


def backup_sqlite(source: Path, dest: Path) -> None:
    """線上備份 API 從唯讀連線複製一份（一步做完：整段在同一個讀取交易裡，是某一瞬間的完整內容），再檢查副本。"""
    if not source.is_file():
        raise BackupError(f"找不到 {source}")
    full = source.stat().st_size <= FULL_CHECK_MAX_BYTES
    reader = sqlite3.connect(readonly_uri(source), uri=True, timeout=60)
    try:
        copy = sqlite3.connect(dest)
        try:
            reader.backup(copy)
            _check_copy(copy, dest.name, full=full)
        finally:
            copy.close()
    finally:
        reader.close()
    _fsync_file(dest)


def _check_copy(copy: sqlite3.Connection, label: str, *, full: bool) -> None:
    """副本改成單檔模式（來源是 WAL 的話副本也標成 WAL，拿走時就少了 -wal），再做完整性檢查。"""
    copy.execute("PRAGMA journal_mode=DELETE").fetchall()
    pragma = "integrity_check" if full else "quick_check"
    rows = [row[0] for row in copy.execute(f"PRAGMA {pragma}").fetchall()]
    if rows != ["ok"]:
        raise BackupError(f"{label} 的副本沒過 {pragma}：{rows[:3]}")


def backup_market(cfg: Config, tmp: Path, today: str) -> str:
    """今天 03:30 bot 做的那份在（而且沒有 -wal 跟著）就複製它，否則線上備份正本；回一句用了哪份。"""
    dest = tmp / "market.db"
    daily = Path(cfg.market_backup_dir) / f"market_{today}.db"
    if daily.is_file() and not Path(f"{daily}-wal").exists():
        shutil.copyfile(daily, dest)
        copy = sqlite3.connect(dest)
        try:
            _check_copy(copy, dest.name, full=True)
        finally:
            copy.close()
        _fsync_file(dest)
        return f"複製 bot 今天做的 {daily.name}"
    backup_sqlite(Path(cfg.market_db), dest)
    return f"今天的 {daily.name} 還沒有，線上備份正本"


# ---------- Hermes、雜項 ----------

@dataclass
class Selection:
    databases: list = field(default_factory=list)
    #: 要放進壓縮檔的：資料夾、一般檔、符號連結
    files: list = field(default_factory=list)
    #: 原因 → 相對路徑
    skipped: dict = field(default_factory=dict)

    def skip(self, reason: str, rel: str) -> None:
        self.skipped.setdefault(reason, []).append(rel)


_VANISHED = "讀的時候不見了"


def is_secret_name(name: str) -> bool:
    """名字看起來是密鑰或登入資料（.env、auth、token、session…）；寧可多擋，被擋的名字會寫進 log。"""
    lower = name.lower()
    return (lower in _SECRET_NAMES or lower.startswith(_SECRET_PREFIXES) or lower.endswith(_SECRET_SUFFIXES)
            or bool(_SECRET_WORDS.search(lower)))


def skip_reason(name: str, mode: int, *, top_skip: bool = False) -> Optional[str]:
    """這個檔或資料夾不收的原因；要收回 None。"""
    if stat.S_ISSOCK(mode) or stat.S_ISFIFO(mode) or stat.S_ISCHR(mode) or stat.S_ISBLK(mode):
        return "不是一般檔（socket 這類）"
    if is_secret_name(name):
        return "名字像密鑰"
    if stat.S_ISDIR(mode):
        return "紀錄、快取、套件" if top_skip or name in SKIP_DIRS else None
    if name.endswith(TRANSIENT_SUFFIXES):
        return "執行中才有的檔（鎖、pid、WAL、暫存）"
    return None


def collect_tree(root: Path, *, skip_top=frozenset(), split_databases: bool = True) -> Selection:
    """走一遍 root（不跟符號連結）：資料庫檔另外列（走備份 API），其他要收的列進壓縮檔，不收的記原因。"""
    selection = Selection()
    root = Path(root)

    def visit(folder: Path, top: bool) -> None:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except FileNotFoundError:
            selection.skip(_VANISHED, folder.relative_to(root).as_posix())
            return
        for entry in entries:
            path = Path(entry.path)
            rel = path.relative_to(root).as_posix()
            try:
                mode = entry.stat(follow_symlinks=False).st_mode
            except FileNotFoundError:
                selection.skip(_VANISHED, rel)
                continue
            reason = skip_reason(entry.name, mode, top_skip=top and entry.name in skip_top)
            if reason:
                selection.skip(reason, rel)
            elif stat.S_ISDIR(mode):
                selection.files.append(path)
                visit(path, False)
            elif split_databases and stat.S_ISREG(mode) and entry.name.endswith(DB_SUFFIXES):
                selection.databases.append(path)
            else:
                selection.files.append(path)

    visit(root, True)
    return selection


def write_archive(dest: Path, root: Path, arc_root: str, paths: list) -> list[str]:
    """把 paths 寫成 tar.gz（成員名稱 `<arc_root>/<相對路徑>`）；回讀之前就不見了的那幾個。

    一般檔先整份讀進暫存、用讀到的長度寫：讀的時候被改長改短，壓縮檔都還是完整的。"""
    vanished = []
    with tarfile.open(dest, "w:gz", compresslevel=6) as tar:
        for path in paths:
            path = Path(path)
            rel = path.relative_to(root).as_posix()
            arcname = f"{arc_root}/{rel}"
            try:
                mode = os.lstat(path).st_mode
                if stat.S_ISREG(mode):
                    _add_file(tar, path, arcname, spool_dir=dest.parent)
                elif stat.S_ISDIR(mode) or stat.S_ISLNK(mode):
                    tar.addfile(tar.gettarinfo(str(path), arcname))
            except FileNotFoundError:
                vanished.append(rel)
    _fsync_file(dest)
    if vanished:
        logger.warning("%s：%d 個檔讀之前就不見了，略過：%s", dest.name, len(vanished), "、".join(vanished[:10]))
    return vanished


def _add_file(tar: tarfile.TarFile, path: Path, arcname: str, *, spool_dir: Path) -> None:
    with open(path, "rb") as f, tempfile.SpooledTemporaryFile(max_size=SPOOL_MAX_BYTES, dir=spool_dir) as spool:
        info = tar.gettarinfo(arcname=arcname, fileobj=f)
        shutil.copyfileobj(f, spool)
        info.size = spool.tell()
        spool.seek(0)
        tar.addfile(info, spool)


def backup_hermes(hermes_dir: Path, tmp: Path) -> None:
    """Hermes 的 .db 一個一個走備份 API（放在 hermes/ 底下、相對位置照原樣），其他檔放進 hermes.tar.gz。"""
    hermes_dir = Path(hermes_dir)
    if not hermes_dir.is_dir():
        logger.warning("%s 不存在，這次沒有 Hermes", hermes_dir)
        return
    began = time.monotonic()
    selection = collect_tree(hermes_dir, skip_top=HERMES_SKIP_TOP)
    for source in selection.databases:
        rel = source.relative_to(hermes_dir)
        if not source.exists():
            selection.skip(_VANISHED, rel.as_posix())
            continue
        dest = tmp / "hermes" / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        backup_sqlite(source, dest)
    for rel in write_archive(tmp / "hermes.tar.gz", hermes_dir, "hermes", selection.files):
        selection.skip(_VANISHED, rel)
    _log_selection(f"Hermes（{time.monotonic() - began:.0f} 秒）", selection)


def _log_selection(label: str, selection: Selection) -> None:
    skipped = "；".join(f"{reason} {len(names)}（{'、'.join(names[:6])}{'…' if len(names) > 6 else ''}）"
                       for reason, names in selection.skipped.items())
    logger.info("%s：資料庫 %d 個、壓縮檔 %d 項；略過 %s", label, len(selection.databases), len(selection.files),
                skipped or "沒有")


def backup_repo(cfg: Config, tmp: Path) -> None:
    """git bundle（所有分支與標籤），做完驗一次。"""
    bundle = tmp / "repo.bundle"
    for args, what in (([cfg.git, "-C", str(cfg.repo), "bundle", "create", str(bundle), "--all"], "做 git bundle"),
                       ([cfg.git, "-C", str(cfg.repo), "bundle", "verify", "--quiet", str(bundle)], "驗 git bundle")):
        result = cfg.run(args, timeout=GIT_TIMEOUT_S)
        if result.returncode != 0:
            raise BackupError(f"{what}失敗（exit {result.returncode}）：{_tail(result.stderr)}")
    _fsync_file(bundle)
    logger.info("git bundle：%s", _human(bundle.stat().st_size))


# ---------- MANIFEST、fsync、清舊的 ----------

def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def write_manifest(folder: Path, today: str, started: datetime, versions: dict) -> Path:
    """最後寫：第一行日期、開始時刻與工具版本，之後每個檔一行 `sha256  大小  相對路徑`（照路徑排）。"""
    files = sorted((p for p in folder.rglob("*") if p.is_file() and p.name != MANIFEST),
                   key=lambda p: p.relative_to(folder).as_posix())
    header = f"# backup {today} started {started.isoformat(timespec='seconds')} " \
             + " ".join(f"{key}={value}" for key, value in versions.items())
    lines = [header] + [f"{_sha256(p)}  {p.stat().st_size}  {p.relative_to(folder).as_posix()}" for p in files]
    target = folder / MANIFEST
    with open(target, "x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
        f.flush()
        os.fsync(f.fileno())
    return target


def _fsync_file(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _fsync_dir(path: Path) -> None:
    _fsync_file(path)    # Linux 上資料夾也是用唯讀開、fsync


def fsync_tree(folder: Path) -> None:
    """每個檔與資料夾都 fsync（由下往上，資料夾最後）：換名之前，裡面的東西都已經在磁碟上。"""
    for dirpath, _dirnames, filenames in os.walk(folder, topdown=False):
        for name in filenames:
            _fsync_file(Path(dirpath) / name)
        _fsync_dir(Path(dirpath))


def prune(root: Path, keep: int) -> list[str]:
    """只留最新 keep 份完整的；名字是日期的其他資料夾（舊的、沒做完的）刪掉。名字不是日期的、不是資料夾的不碰。"""
    dated = sorted(entry for entry in root.iterdir()
                   if DATE_DIR.fullmatch(entry.name) and entry.is_dir() and not entry.is_symlink())
    kept = set(complete_backups(root)[-keep:]) if keep > 0 else set()
    removed = []
    for entry in dated:
        if entry in kept:
            continue
        try:
            shutil.rmtree(entry)
            removed.append(entry.name)
        except OSError as exc:
            logger.error("刪不掉舊備份 %s：%s（下次開始前的空間檢查會把它算進去）", entry, exc)
    if removed:
        _fsync_dir(root)
    return removed


# ---------- 狀態檔 ----------

def _read_json(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_status(path: Path, *, date: str, ok: bool, started: datetime, finished: datetime, size: Optional[int],
                 error: Optional[str]) -> dict:
    """寫給 bot 看的狀態檔（暫存檔換名，bot 不會讀到寫一半的）。這輪失敗時，上次成功的那幾欄照抄上一份。"""
    previous = _read_json(path)
    data = {
        "date": date, "ok": ok,
        "started_at": started.isoformat(timespec="seconds"), "finished_at": finished.isoformat(timespec="seconds"),
        "size_bytes": size, "error": (error or "")[:500] or None,
    }
    if ok:
        data.update(last_success_date=date, last_success_at=data["finished_at"], last_success_size_bytes=size)
    else:
        data.update({key: previous.get(key) for key in ("last_success_date", "last_success_at", "last_success_size_bytes")})
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return data


# ---------- 小工具 ----------

def _tail(raw: bytes, limit: int = 300) -> str:
    text = raw.decode("utf-8", "replace").strip()
    return text[-limit:] if text else "（沒有錯誤訊息）"


def _human(size: int) -> str:
    if size >= GB:
        return f"{size / GB:.1f} GB"
    return f"{size / 1024 ** 2:.1f} MB"


def run_own_tests(tests: Path = OWN_TESTS, timeout: float = OWN_TESTS_TIMEOUT_S) -> int:
    """`test` 子指令：用現在的 python 開子行程跑測試檔（-B：不寫 __pycache__），輸出直接上畫面；過了回 0，其他回 1。"""
    if os.environ.get(OWN_TESTS_ENV):
        print("在自己的測試裡又叫到 run_own_tests：那個測試要把它換成假的。", flush=True)
        return 1
    if not tests.is_file():
        print(f"找不到這支腳本的測試：{tests}", flush=True)
        return 1
    try:
        # 在測試的資料夾裡跑：-m 會把下指令所在的資料夾排在 import 路徑最前面，那裡的同名檔會蓋掉標準庫
        done = subprocess.run([sys.executable, "-B", "-m", "unittest", "discover", "-s", str(tests.parent),
                               "-t", str(tests.parent), "-p", tests.name],
                              cwd=tests.parent, env={**os.environ, OWN_TESTS_ENV: "1"},
                              stdin=subprocess.DEVNULL, timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        print(f"測試超過 {timeout:.0f} 秒沒跑完，已中止。", flush=True)
        return 1
    except OSError as exc:
        print(f"測試跑不起來：{exc}", flush=True)
        return 1
    # 一個測試都沒跑到時 unittest 回 5：也算沒過
    return 0 if done.returncode == 0 else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="backup_daily.py", description="每日備份：不帶參數跑一輪。")
    parser.add_argument("command", nargs="?", choices=["test"], help="test：只跑這支腳本自己的測試，過了回 0、沒過回 1")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "test":
        return run_own_tests()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", stream=sys.stdout)
    os.nice(10)
    return run_backup(Config.for_repo(REPO_ROOT))


if __name__ == "__main__":
    sys.exit(main())
