"""主機上的每日備份腳本（scripts/backup_daily.py）：跑一輪 `run_backup` 留下什麼、各來源怎麼備份、怎麼清舊的。

守的底線：
- 失敗時不留半份：暫存資料夾刪掉、狀態檔記 ok=false，上次成功的日期、時刻、大小照留（狀態面板看這幾欄）
- 剩餘空間不到「最新一份完整備份（沒有就估 5 GB）＋ 10 GB」就一個指令都不跑：Postgres 也在這顆磁碟上，塞滿會掛掉
- Postgres 的匯出要整份串給 pg_restore 讀完才算數；pg_dump 失敗、被截斷、不是 pg_dump 的格式都算失敗
- .env 與名字像密鑰的檔（auth、token、session…）不進備份
- 清舊的只刪名字是日期的資料夾、留最新 3 份有 MANIFEST 的；手動放的檔、符號連結指到的資料夾都不碰

同檔另有 SQLite、市集、Hermes 各來源，腳本位置，入口與 `test` 子指令幾組。
docker、git、時鐘、剩餘空間是假的；SQLite、tar、sh、子行程是真的，都在暫存目錄裡；位置與入口兩組只讀真的 repo、不跑備份。

執行（主機上、repo 根目錄；系統的 python3，只用標準庫）：
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s scripts/test -v     （scripts/ 底下全部的測試）
    PYTHONDONTWRITEBYTECODE=1 python3 scripts/test/test_backup_daily.py           （只跑這一份）
    python3 scripts/backup_daily.py test                                          （同上，由腳本自己跑）
"""
import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

_SCRIPT = Path(__file__).resolve().parents[1] / "backup_daily.py"
_spec = importlib.util.spec_from_file_location("backup_daily", _SCRIPT)
bd = importlib.util.module_from_spec(_spec)
sys.modules["backup_daily"] = bd
_spec.loader.exec_module(bd)

GB = bd.GB
#: 正式部署的 repo 在主機上的位置：面板叫群主補跑的指令、模組說明裡的 crontab 都寫它
DEPLOYED = Path("/home/jason/discord")
TODAY = "2026-11-27"
NOW = datetime(2026, 11, 27, 7, 40, tzinfo=bd.TAIPEI)


def make_db(path: Path, table: str, rows: int = 50) -> None:
    conn = sqlite3.connect(path)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(f"CREATE TABLE {table}(n INTEGER)")
    conn.executemany(f"INSERT INTO {table} VALUES (?)", [(i,) for i in range(rows)])
    conn.commit()
    conn.close()


def tables(path: Path) -> list[str]:
    conn = sqlite3.connect(path)
    try:
        return [row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    finally:
        conn.close()


def make_damaged_db(path: Path) -> None:
    """單檔模式、打得開，但索引跟資料對不上：integrity_check 回錯誤（quick_check 不查索引內容，看不出來）。"""
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE t(n INTEGER, s TEXT)")
    conn.execute("CREATE INDEX t_n ON t(n)")
    conn.executemany("INSERT INTO t VALUES (?, ?)", [(i, str(i)) for i in range(50)])
    conn.commit()
    # 只改索引的定義、不重建：存著的索引項目還是 n 的值，對不上新的定義
    conn.execute("PRAGMA writable_schema=ON")
    conn.execute("UPDATE sqlite_master SET sql='CREATE INDEX t_n ON t(s)' WHERE name='t_n'")
    conn.commit()
    conn.close()


class FakeTools:
    """假的 docker 與 git：照指令回應、記下每一次呼叫。匯出的內容是 PGDMP 開頭的假資料，pg_restore 讀到的要跟寫出的整份一樣才算讀得完。"""

    def __init__(self, databases=("discord_data", "search_index")):
        self.databases = list(databases)
        self.calls: list[list[str]] = []
        self.list_exit = 0
        self.list_stdout = None
        self.dump_exit: dict[str, int] = {}
        self.truncate: set[str] = set()
        self.not_custom: set[str] = set()
        self.written: dict[str, bytes] = {}
        #: git bundle 的哪一步（create、verify）回什麼結束碼；沒列的回 0
        self.git_exit: dict[str, int] = {}

    def __call__(self, args, *, stdin=None, stdout=None, timeout):
        args = list(args)
        self.calls.append(args)
        if args == ["git", "--version"]:
            return bd.Result(0, b"git version 2.56.0\n")
        if args[0] == "git":
            code = self.git_exit.get(args[4], 0) if args[3:4] == ["bundle"] else 0
            if args[3:5] == ["bundle", "create"] and code == 0:
                Path(args[5]).write_bytes(b"# v2 git bundle\n")
            return bd.Result(code, b"", b"fatal: bad object HEAD" if code else b"")
        if args[-2:] == ["pg_dump", "--version"]:
            return bd.Result(0, b"pg_dump (PostgreSQL) 18.6 (Debian 18.6-1.pgdg13+2)\n")
        if args[:5] == ["docker", "exec", "pgvector", "sh", "-c"]:
            script = args[5]
            if script == bd.LIST_DATABASES_SH:
                out = self.list_stdout if self.list_stdout is not None else "".join(f"{n}\n" for n in self.databases).encode()
                return bd.Result(self.list_exit, out, b"psql: error: boom" if self.list_exit else b"")
            name = re.search(r" -d (\S+) ", script).group(1)
            full = (b"NOTPG" if name in self.not_custom else b"PGDMP") + name.encode() * 4000
            self.written[name] = full
            stdout.write(full[: len(full) // 2] if name in self.truncate else full)
            code = self.dump_exit.get(name, 0)
            return bd.Result(code, b"", b"pg_dump: error: connection lost" if code else b"")
        if args[:3] == ["docker", "exec", "-i"] and args[-1] == bd.VERIFY_SH:
            data = stdin.read()
            ok = data in self.written.values()
            return bd.Result(0 if ok else 1, b"", b"" if ok else b"pg_restore: error: could not read input file: end of file")
        raise AssertionError(f"沒料到的指令：{args}")

    def dumps(self) -> list[str]:
        return [c[5] for c in self.calls if c[:5] == ["docker", "exec", "pgvector", "sh", "-c"] and "pg_dump" in c[5]]


class RepoCase(unittest.TestCase):
    """每個測試一個假的 repo：src 底下的 SQLite、Hermes 資料夾、雜項、空的 data/backups 與 logs。"""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="backup_daily_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.repo = self.base / "repo"
        src = self.repo / "src"
        for folder in (src / "scraper", src / "services" / "market_backup", src / "settings" / "runtime",
                       self.repo / "doc", self.repo / "data" / "backups", self.repo / "logs"):
            folder.mkdir(parents=True)
        make_db(src / "scraper" / "articles.db", "articles")
        make_db(src / "services" / "sent_articles.db", "sent")
        make_db(src / "services" / "market.db", "live_market")
        (src / "settings" / "runtime" / "music.json").write_text("{}")
        (src / "settings" / "runtime" / ".env").write_text("X=1")
        (self.repo / "doc" / "notes.md").write_text("# 筆記")
        self.hermes = self.repo / "data" / "hermes"
        self.make_hermes(self.hermes)
        self.tools = FakeTools()
        self.free = 100 * GB
        self.cfg = bd.Config.for_repo(self.repo, run=self.tools, now=lambda: NOW, free_bytes=lambda path: self.free)
        self.root = self.cfg.backups_root

    def make_hermes(self, h: Path) -> None:
        for folder in ("cron/output", "logs", "backups/config", "cache", "skills/a/venv/lib", "skills/b/node_modules/p",
                       "sessions", ".local/state/hermes/gateway-locks", "platforms"):
            (h / folder).mkdir(parents=True)
        files = {
            "config.yaml": "model: x\n", "SOUL.md": "我是誰", "install_id": "abc",
            ".env": "SECRET=1", "auth.json": "{}", "auth.lock": "", "gateway.lock": "", "gateway.pid": "1",
            ".gateway_state_x.tmp": "{}", "telegram.session": "s", "platforms/token.txt": "t",
            "cron/.jobs.lock": "", "cron/ticker_heartbeat": "1", "cron/output/job1.txt": "done",
            "logs/agent.log": "log", "backups/config/config.yaml.good": "x", "cache/keys.json": "{}",
            "skills/a/SKILL.md": "# a", "skills/a/venv/lib/x.py": "", "skills/b/node_modules/p/index.js": "",
            ".local/state/hermes/gateway-locks/g.lock": "",
        }
        for rel, text in files.items():
            (h / rel).write_text(text)
        make_db(h / "state.db", "state")
        make_db(h / "cron" / "executions.db", "executions")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(str(h / "gateway.sock"))
        sock.close()
        # 有一條連線開著：state.db 旁邊真的有 -wal／-shm
        self.hermes_writer = sqlite3.connect(h / "state.db")
        self.hermes_writer.execute("INSERT INTO state VALUES (999)")
        self.hermes_writer.commit()
        self.addCleanup(self.hermes_writer.close)

    def run_backup(self) -> int:
        with self.assertLogs(bd.logger, "INFO") as logs:
            code = bd.run_backup(self.cfg)
        self.logs = "\n".join(logs.output)
        return code

    def status(self) -> dict:
        return json.loads(self.cfg.status_file.read_text(encoding="utf-8"))


class FullRunTests(RepoCase):
    """整輪跑一次：產出的日期資料夾與狀態檔，以及一天只做一份、上次留下的暫存、另一輪鎖著時怎麼處理。"""

    def test_a_run_writes_a_complete_dated_folder_and_status(self):
        self.assertEqual(self.run_backup(), 0)
        final = self.root / TODAY
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), [TODAY], "暫存資料夾換名了，沒有留下 .tmp-")
        names = {p.relative_to(final).as_posix() for p in final.rglob("*") if p.is_file()}
        self.assertEqual(names, {"MANIFEST", "discord_data.dump", "search_index.dump", "articles.db", "sent_articles.db",
                                 "market.db", "hermes/state.db", "hermes/cron/executions.db", "hermes.tar.gz", "repo.bundle",
                                 "settings_runtime.tar.gz", "doc.tar.gz"})
        self.assertEqual(oct(final.stat().st_mode & 0o777), "0o700", "備份裡有聊天紀錄，只給自己看")
        copy = sqlite3.connect(final / "hermes" / "state.db")
        self.addCleanup(copy.close)
        self.assertIn((999,), copy.execute("SELECT n FROM state").fetchall(), "還在 WAL 裡的寫入也要在副本裡")
        with tarfile.open(final / "settings_runtime.tar.gz") as tar:
            self.assertEqual(tar.getnames(), ["runtime/music.json"], "雜項裡的 .env 也不收")
        status = self.status()
        self.assertEqual((status["date"], status["ok"], status["error"]), (TODAY, True, None))
        self.assertEqual(status["size_bytes"], bd.tree_size(final))
        self.assertEqual((status["last_success_date"], status["last_success_size_bytes"]), (TODAY, status["size_bytes"]))
        self.assertEqual(status["last_success_at"], status["finished_at"])
        self.assertIn("備份完成", self.logs)
        for call in self.tools.calls:
            self.assertNotIn("-t", call, "binary stdout：docker exec 不能配 tty")
            self.assertNotIn("-it", call)

    def test_manifest_lists_every_file_with_hash_and_size_and_comes_last(self):
        self.run_backup()
        final = self.root / TODAY
        lines = (final / "MANIFEST").read_text(encoding="utf-8").splitlines()
        self.assertTrue(lines[0].startswith(f"# backup {TODAY} started 2026-11-27T07:40:00+08:00 "), lines[0])
        for part in ("python=", "sqlite=", "pg_dump=18.6", "git=2.56.0"):
            self.assertIn(part, lines[0])
        listed = {}
        for line in lines[1:]:
            digest, size, rel = line.split("  ", 2)
            listed[rel] = (digest, int(size))
        on_disk = {p.relative_to(final).as_posix(): p for p in final.rglob("*") if p.is_file() and p.name != "MANIFEST"}
        self.assertEqual(set(listed), set(on_disk), "MANIFEST 寫完之後沒有再多出檔案（它是最後寫的），也沒漏列")
        for rel, path in on_disk.items():
            self.assertEqual(listed[rel], (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_size), rel)
        self.assertEqual(list(listed), sorted(listed), "照路徑排")

    def test_the_git_bundle_is_verified_after_it_is_made(self):
        self.assertEqual(self.run_backup(), 0)
        bundle = str(self.root / f".tmp-{TODAY}" / "repo.bundle")
        bundle_calls = [call for call in self.tools.calls if call[:1] == ["git"] and "bundle" in call]
        self.assertEqual(bundle_calls, [
            ["git", "-C", str(self.repo), "bundle", "create", bundle, "--all"],
            ["git", "-C", str(self.repo), "bundle", "verify", "--quiet", bundle],
        ], "先做（所有分支與標籤）、再驗同一個檔")

    def test_secret_named_files_in_doc_stay_out_of_its_archive(self):
        doc = self.repo / "doc"
        for folder in ("interview", "credentials"):
            (doc / folder).mkdir()
        (doc / "interview" / "plan.md").write_text("# 計畫")
        for rel in (".env", ".env.local", "prod.env", "auth.json", "api_key.txt", "server.key", "bot.session",
                    "interview/client_secret.json", "credentials/readme.md"):
            (doc / rel).write_text("SECRET=1")
        self.assertEqual(self.run_backup(), 0)
        with tarfile.open(self.root / TODAY / "doc.tar.gz") as tar:
            self.assertEqual(tar.getnames(), ["doc/interview", "doc/interview/plan.md", "doc/notes.md"],
                             "名字像密鑰的檔與資料夾（連裡面的）都不收，一般的照收")

    def test_second_run_the_same_day_does_nothing(self):
        self.run_backup()
        before = self.cfg.status_file.read_text(encoding="utf-8")
        calls = len(self.tools.calls)
        self.assertEqual(self.run_backup(), 0)
        self.assertIn("今天已經備份過", self.logs)
        self.assertEqual(len(self.tools.calls), calls, "一個指令都不跑")
        self.assertEqual(self.cfg.status_file.read_text(encoding="utf-8"), before, "狀態檔不動")

    def test_an_incomplete_dated_folder_is_redone(self):
        (self.root / TODAY).mkdir()
        (self.root / TODAY / "half.dump").write_bytes(b"x")
        self.assertEqual(self.run_backup(), 0)
        self.assertIn("沒有 MANIFEST", self.logs)
        self.assertTrue((self.root / TODAY / "MANIFEST").is_file())
        self.assertFalse((self.root / TODAY / "half.dump").exists())

    def test_leftover_tmp_folders_are_removed_but_nothing_else(self):
        for name in (".tmp-2026-11-20", f".tmp-{TODAY}"):
            (self.root / name).mkdir()
            (self.root / name / "junk").write_bytes(b"x")
        (self.root / ".tmp-notes").mkdir()
        (self.root / "pg_dumpall-20261026-0728.sql.gz").write_bytes(b"manual")
        self.assertEqual(self.run_backup(), 0)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()),
                         [".tmp-notes", TODAY, "pg_dumpall-20261026-0728.sql.gz"])

    def test_another_run_holding_the_lock_is_left_alone(self):
        (self.root / f".tmp-{TODAY}").mkdir()
        fd = os.open(self.root, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with self.assertLogs(bd.logger, "WARNING") as logs:
            self.assertEqual(bd.run_backup(self.cfg), 0)
        self.assertIn("另一輪備份正在跑", "\n".join(logs.output))
        self.assertEqual(self.tools.calls, [])
        self.assertTrue((self.root / f".tmp-{TODAY}").is_dir(), "正在跑的那輪的暫存資料夾不能被當成殘留刪掉")
        self.assertFalse(self.cfg.status_file.exists())


class FailureTests(RepoCase):
    """一步失敗時整輪的結果：`assertFailed` 核對 exit 1、備份資料夾裡什麼都沒留、狀態檔記 ok=false 與原因。"""

    def assertFailed(self, *words):
        with self.assertLogs(bd.logger, "INFO") as logs:
            code = bd.run_backup(self.cfg)
        self.assertEqual(code, 1)
        self.assertEqual([p.name for p in self.root.iterdir()], [], "失敗時暫存資料夾要刪掉、也不能有日期資料夾")
        status = self.status()
        self.assertFalse(status["ok"])
        for word in words:
            self.assertIn(word, status["error"])
        self.assertTrue(any("備份失敗" in line for line in logs.output))
        return status

    def test_failure_keeps_the_last_success(self):
        bd.write_status(self.cfg.status_file, date="2026-11-26", ok=True, started=NOW - timedelta(days=1),
                        finished=NOW - timedelta(days=1) + timedelta(minutes=9), size=123, error=None)
        self.tools.dump_exit["search_index"] = 1
        status = self.assertFailed("匯出 search_index 失敗", "connection lost")
        self.assertEqual(status["date"], TODAY)
        self.assertEqual((status["last_success_date"], status["last_success_size_bytes"]), ("2026-11-26", 123))
        self.assertEqual(status["last_success_at"], "2026-11-26T07:49:00+08:00")
        self.assertIsNone(status["size_bytes"])

    def test_a_truncated_dump_is_caught_by_reading_it_all_back(self):
        self.tools.truncate.add("discord_data")
        self.assertFailed("discord_data 的匯出讀不完整", "end of file")

    def test_a_dump_that_is_not_a_custom_archive_fails(self):
        self.tools.not_custom.add("discord_data")
        self.assertFailed("不是 pg_dump 的格式")

    def test_listing_failures(self):
        self.tools.list_exit = 2
        self.assertFailed("列不出 Postgres 的資料庫", "psql: error")
        self.tools.list_exit, self.tools.list_stdout = 0, b"\n"
        self.assertFailed("一個資料庫都沒列到")

    def test_bad_database_names_never_reach_a_command(self):
        """名稱要拼進容器裡的 shell 指令：列到一個不合規則的（只收小寫英數與底線、不以數字開頭）就一個都不匯出。"""
        self.tools.list_stdout = b"discord_data\nx; rm -rf /\n"
        self.assertFailed("資料庫名稱不合規則")
        self.assertEqual(self.tools.dumps(), [], "一個都不匯出")
        for bad in ("Upper", "1abc", "a-b", "a b", "a;b", "$x", ""):
            with self.assertRaises(bd.BackupError, msg=bad):
                bd.dump_command(bad)

    def test_a_missing_sqlite_source_fails(self):
        (self.repo / "src" / "scraper" / "articles.db").unlink()
        self.assertFailed("找不到")

    def test_an_unexpected_error_is_also_recorded(self):
        with mock.patch.object(bd, "backup_repo", side_effect=PermissionError("沒權限")):
            self.assertFailed("沒權限")

    def test_a_git_bundle_step_that_exits_non_zero_fails(self):
        for step, what in (("create", "做 git bundle失敗"), ("verify", "驗 git bundle失敗")):
            with self.subTest(step=step):
                self.tools.git_exit = {step: 128}
                self.assertFailed(what, "exit 128", "fatal: bad object HEAD")

    def test_a_damaged_market_copy_from_the_bot_fails_the_run_instead_of_backing_up_the_live_one(self):
        """bot 今天那份在、旁邊沒有 -wal，但沒過完整性檢查：不能當成今天的市集備份；照「任何一步失敗」整輪失敗，不改拿正本。"""
        make_damaged_db(self.cfg.market_backup_dir / f"market_{TODAY}.db")
        self.assertFailed("market.db 的副本沒過 integrity_check", "missing from index")


class DiskGuardTests(RepoCase):
    """開始前的剩餘空間檢查：剩餘空間設在門檻兩側各跑一輪。"""

    def make_backup(self, name: str, size: int) -> None:
        folder = self.root / name
        folder.mkdir()
        with open(folder / "big.dump", "wb") as f:
            f.truncate(size)        # 稀疏檔：大小算數、不真的佔空間
        (folder / "MANIFEST").write_text("# x\n")

    def test_refuses_when_free_space_is_below_the_newest_backup_plus_the_reserve(self):
        self.make_backup("2026-11-25", 1 * GB)
        self.make_backup("2026-11-26", 2 * GB)
        self.free = 12 * GB - 1
        self.assertEqual(self.run_backup(), 1)
        self.assertIn("剩餘空間不夠", self.status()["error"])
        self.assertIn("2026-11-26", self.status()["error"])
        self.assertEqual(self.tools.calls, [], "空間不夠就一個指令都不跑")
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["2026-11-25", "2026-11-26"])
        self.free = 12 * GB + 1024          # 最新那份還多一個 MANIFEST
        self.assertEqual(self.run_backup(), 0)

    def test_the_newest_backup_sets_the_threshold_even_when_an_older_one_is_bigger(self):
        self.make_backup("2026-11-25", 3 * GB)
        self.make_backup("2026-11-26", 1 * GB)
        self.free = 11 * GB - 1
        self.assertEqual(self.run_backup(), 1)
        self.assertIn("最新一份 2026-11-26 1.0 GB", self.status()["error"])
        self.free = 12 * GB                 # 照最新一份要 11 GB 多一點；照最大那份要 13 GB 多一點
        self.assertEqual(self.run_backup(), 0, self.status()["error"])

    def test_the_first_backup_assumes_five_gb(self):
        self.free = 15 * GB - 1
        self.assertEqual(self.run_backup(), 1)
        self.assertIn("還沒有完整備份，估 5.0 GB", self.status()["error"])
        self.free = 15 * GB
        self.assertEqual(self.run_backup(), 0)


class ShellQuotingTests(unittest.TestCase):
    """容器裡的指令真的交給 sh 跑一次（假的 psql／pg_dump 印出拿到的參數）：帳號在 sh 裡展開、查詢字串是一整個參數。"""

    def run_in_sh(self, script: str, tool: str) -> list[str]:
        bindir = Path(tempfile.mkdtemp(prefix="fake_bin_"))
        self.addCleanup(shutil.rmtree, bindir, True)
        fake = bindir / tool
        fake.write_text('#!/bin/sh\nfor a in "$@"; do printf "%s\\n" "$a"; done\n')
        fake.chmod(0o755)
        done = subprocess.run(["sh", "-c", script], env={"PATH": f"{bindir}:/usr/bin:/bin", "POSTGRES_USER": "owner_name"},
                              capture_output=True, timeout=10, check=True)
        return done.stdout.decode().splitlines()

    def test_listing(self):
        self.assertEqual(self.run_in_sh(bd.LIST_DATABASES_SH, "psql"),
                         ["-U", "owner_name", "-d", "postgres", "-Atc",
                          "SELECT datname FROM pg_database WHERE NOT datistemplate AND datname <> 'postgres'"])
        self.assertNotIn("owner_name", bd.LIST_DATABASES_SH)

    def test_dump(self):
        self.assertEqual(self.run_in_sh(bd.dump_command("discord_data"), "pg_dump"),
                         ["-U", "owner_name", "-d", "discord_data", "-Fc", "-Z", "zstd:3", "--lock-wait-timeout=60s"])

    def test_container_commands_stop_themselves(self):
        """主機這邊逾時只砍得掉 docker CLI：容器裡的指令要自己帶時限，而且比主機這邊先到。"""
        for script, limit in ((bd.LIST_DATABASES_SH, bd.LIST_TIMEOUT_S), (bd.dump_command("discord_data"), bd.DUMP_TIMEOUT_S),
                              (bd.VERIFY_SH, bd.VERIFY_TIMEOUT_S)):
            self.assertTrue(script.startswith(f"exec timeout -s TERM -k 30 {limit} "), script)
        self.assertEqual(self.run_in_sh(bd.VERIFY_SH, "pg_restore"), ["-f", "/dev/null"])
        done = subprocess.run(["sh", "-c", bd.in_container("sleep 5", 1)], capture_output=True, timeout=20)
        self.assertEqual(done.returncode, bd.TIMED_OUT, "時間到就停、回 124")
        self.assertIn("做太久", bd._exit(bd.Result(bd.TIMED_OUT)))


class SQLiteTests(unittest.TestCase):
    """別的行程一直在寫的 SQLite：線上備份 API 從唯讀連線複製，副本改成單檔模式（不帶 -wal）再檢查。"""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="backup_sqlite_"))
        self.addCleanup(shutil.rmtree, self.base, True)

    def test_a_live_wal_database_is_copied_while_another_connection_writes(self):
        source, dest = self.base / "live.db", self.base / "copy.db"
        make_db(source, "t", rows=5000)
        stop, written = threading.Event(), [0]

        def writer():
            conn = sqlite3.connect(source)
            while not stop.is_set():
                conn.execute("INSERT INTO t VALUES (?)", (written[0],))
                conn.commit()
                written[0] += 1
            conn.close()

        thread = threading.Thread(target=writer)
        thread.start()
        try:
            while written[0] < 20:
                time.sleep(0.01)
            bd.backup_sqlite(source, dest)
        finally:
            stop.set()
            thread.join()
        self.assertGreater(written[0], 20)
        copy = sqlite3.connect(dest)
        try:
            count = copy.execute("SELECT count(*) FROM t").fetchone()[0]
            self.assertEqual(copy.execute("PRAGMA journal_mode").fetchone()[0], "delete", "副本是單檔模式")
            self.assertEqual(copy.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        finally:
            copy.close()
        self.assertGreaterEqual(count, 5020, "寫到一半也複製得到備份開始時已經提交的")
        self.assertFalse(Path(f"{dest}-wal").exists())

    def test_the_source_is_opened_read_only(self):
        """唯讀但不用 immutable：immutable 看不到還在 WAL 裡的寫入。"""
        self.assertIn("mode=ro", bd.readonly_uri(self.base / "a b.db"))
        self.assertNotIn("immutable", bd.readonly_uri(self.base / "a b.db"))
        self.assertIn("a%20b.db", bd.readonly_uri(self.base / "a b.db"))
        source = self.base / "s.db"
        make_db(source, "t")
        opened = []
        real = sqlite3.connect

        def spy(target, *args, **kwargs):
            opened.append((str(target), kwargs.get("uri", False)))
            return real(target, *args, **kwargs)

        with mock.patch.object(bd.sqlite3, "connect", side_effect=spy):
            bd.backup_sqlite(source, self.base / "c.db")
        self.assertEqual(opened[0], (bd.readonly_uri(source), True), "來源用唯讀連線開")

    def test_big_files_get_the_quick_check(self):
        """大檔只做 quick_check：integrity_check 在大檔上要很久。"""
        source = self.base / "s.db"
        make_db(source, "t")
        for limit, full in ((1 << 30, True), (0, False)):
            with mock.patch.object(bd, "FULL_CHECK_MAX_BYTES", limit), \
                    mock.patch.object(bd, "_check_copy", wraps=bd._check_copy) as check:
                dest = self.base / f"c{limit}.db"
                bd.backup_sqlite(source, dest)
            self.assertEqual(check.call_args.kwargs["full"], full)

    def test_a_bad_copy_fails(self):
        source = self.base / "s.db"
        make_db(source, "t")
        conn = sqlite3.connect(source)
        self.addCleanup(conn.close)
        for full in (True, False):
            with self.assertRaisesRegex(bd.BackupError, "row 3 missing"):
                bd._check_copy(_FakeCheck(conn), "s.db", full=full)


class _FakeCheck:
    """PRAGMA integrity_check 回錯誤的連線（其他照真的）。"""

    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql):
        if "integrity_check" in sql or "quick_check" in sql:
            return self.conn.execute("SELECT 'row 3 missing from index'")
        return self.conn.execute(sql)


class MarketTests(RepoCase):
    """市集資料庫：bot 今天做的那份在、旁邊沒有 -wal 才直接複製，否則線上備份正本；有 -wal 代表還有寫入沒併進那個檔。"""

    def test_prefers_the_copy_the_bot_made_today(self):
        daily = self.cfg.market_backup_dir / f"market_{TODAY}.db"
        make_db(daily, "from_bot_copy")
        conn = sqlite3.connect(daily)
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.close()
        (self.cfg.market_backup_dir / "market_2026-11-26.db").write_bytes(b"old")
        tmp = self.base / "out"
        tmp.mkdir()
        self.assertIn("複製", bd.backup_market(self.cfg, tmp, TODAY))
        self.assertEqual(tables(tmp / "market.db"), ["from_bot_copy"])

    def test_falls_back_to_the_live_database(self):
        tmp = self.base / "out"
        tmp.mkdir()
        self.assertIn("線上備份正本", bd.backup_market(self.cfg, tmp, TODAY))
        self.assertEqual(tables(tmp / "market.db"), ["live_market"])

    def test_a_copy_with_a_wal_beside_it_is_not_trusted(self):
        daily = self.cfg.market_backup_dir / f"market_{TODAY}.db"
        make_db(daily, "from_bot_copy")
        keep_open = sqlite3.connect(daily)       # -wal 還在
        keep_open.execute("INSERT INTO from_bot_copy VALUES (1)")
        keep_open.commit()
        self.addCleanup(keep_open.close)
        tmp = self.base / "out"
        tmp.mkdir()
        self.assertIn("線上備份正本", bd.backup_market(self.cfg, tmp, TODAY))
        self.assertEqual(tables(tmp / "market.db"), ["live_market"])


class HermesTests(RepoCase):
    """Hermes 資料夾：.db 走備份 API、照原本的相對位置放在 hermes/ 底下，其他要收的進 hermes.tar.gz。"""

    def test_secrets_sockets_runtime_files_and_logs_are_left_out(self):
        selection = bd.collect_tree(self.hermes, skip_top=bd.HERMES_SKIP_TOP)
        rel = lambda paths: sorted(p.relative_to(self.hermes).as_posix() for p in paths)  # noqa: E731
        self.assertEqual(rel(selection.databases), ["cron/executions.db", "state.db"])
        self.assertEqual(rel(selection.files), [
            ".local", ".local/state", ".local/state/hermes", ".local/state/hermes/gateway-locks",
            "SOUL.md", "config.yaml", "cron", "cron/output", "cron/output/job1.txt", "cron/ticker_heartbeat",
            "install_id", "platforms", "sessions", "skills", "skills/a", "skills/a/SKILL.md", "skills/b",
        ])
        skipped = {name for names in selection.skipped.values() for name in names}
        for name in (".env", "auth.json", "auth.lock", "telegram.session", "platforms/token.txt", "gateway.sock",
                     "gateway.lock", "gateway.pid", ".gateway_state_x.tmp", "state.db-wal", "state.db-shm",
                     "cron/.jobs.lock", "logs", "backups", "cache", "skills/a/venv", "skills/b/node_modules",
                     ".local/state/hermes/gateway-locks/g.lock"):
            self.assertIn(name, skipped)
        self.assertIn("gateway.sock", selection.skipped["不是一般檔（socket 這類）"])

    def test_the_archive_and_the_databases_land_in_place(self):
        tmp = self.base / "out"
        tmp.mkdir()
        bd.backup_hermes(self.hermes, tmp)
        with tarfile.open(tmp / "hermes.tar.gz") as tar:
            names = tar.getnames()
            self.assertEqual(tar.extractfile("hermes/config.yaml").read(), b"model: x\n")
        self.assertIn("hermes/sessions", names, "空資料夾也留著")
        for secret in ("hermes/.env", "hermes/auth.json", "hermes/state.db", "hermes/logs/agent.log"):
            self.assertNotIn(secret, names)
        self.assertEqual(tables(tmp / "hermes" / "cron" / "executions.db"), ["executions"])

    def test_secret_names(self):
        for name in (".env", ".env.local", "prod.env", "auth.json", "OAuth_cache", "api_key.txt", "apikey", "my.pem",
                     "server.key", "bot.session", "bot.session-journal", "id_rsa", "id_ed25519.pub", ".netrc", ".pgpass",
                     "credentials.json", "client_secret.json", "token.txt", "passwords.txt"):
            self.assertTrue(bd.is_secret_name(name), name)
        for name in ("config.yaml", "SOUL.md", "kanban.db", "install_id", "environment.md", "keyboard.txt", "notes.md"):
            self.assertFalse(bd.is_secret_name(name), name)

    def test_a_file_that_vanishes_or_shrinks_while_archiving_does_not_break_the_run(self):
        """Hermes 一直在寫：讀之前不見的略過、記警告，讀到一半被改短的照讀到的長度寫；`write_archive` 不丟例外。"""
        folder = self.base / "tree"
        folder.mkdir()
        (folder / "keep.txt").write_text("keep")
        big = folder / "big.txt"
        big.write_bytes(b"x" * 100_000)
        gone = folder / "gone.txt"
        real = shutil.copyfileobj

        def shrink_while_reading(src, dst, *args, **kwargs):
            if str(getattr(src, "name", "")) == str(big):
                os.truncate(big, 10)       # 讀到一半被改短
            return real(src, dst, *args, **kwargs)

        with mock.patch.object(bd.shutil, "copyfileobj", side_effect=shrink_while_reading), \
                self.assertLogs(bd.logger, "WARNING") as logs:
            vanished = bd.write_archive(self.base / "t.tar.gz", folder, "tree", [folder / "keep.txt", gone, big])
        self.assertEqual(vanished, ["gone.txt"])
        self.assertIn("gone.txt", "\n".join(logs.output))
        with tarfile.open(self.base / "t.tar.gz") as tar:
            self.assertEqual(tar.getnames(), ["tree/keep.txt", "tree/big.txt"])
            self.assertEqual(tar.extractfile("tree/big.txt").read(), b"x" * 10)


class LocationTests(unittest.TestCase):
    """搬了位置之後，算 repo 根目錄的層數、叫群主照貼的指令都要跟著改，不然照貼跑不起來。"""

    def test_the_real_configuration_points_at_this_repository(self):
        self.assertEqual(bd.REPO_ROOT, _SCRIPT.parents[1])
        self.assertTrue((bd.REPO_ROOT / "docker-compose.yaml").is_file(), "往上數到的是 repo 的根目錄")
        cfg = bd.Config.for_repo(bd.REPO_ROOT)
        self.assertEqual(cfg.backups_root, bd.REPO_ROOT / "data" / "backups")
        self.assertEqual(cfg.status_file, bd.REPO_ROOT / "logs" / "backup_status.json", "bot 讀的是 repo 根目錄的 logs/")

    def test_the_rerun_command_and_the_crontab_lines_name_this_script(self):
        here = DEPLOYED / _SCRIPT.relative_to(bd.REPO_ROOT)
        panel = (bd.REPO_ROOT / "src" / "commands" / "admin_status.py").read_text(encoding="utf-8")
        self.assertIn(f'\nBACKUP_RERUN = "python3 {here}"\n', panel, "狀態面板與私訊叫群主在主機上補跑的指令")
        crontab = [line for line in bd.__doc__.splitlines() if "flock" in line and "python3" in line]
        self.assertEqual(len(crontab), 2)
        for line in crontab:
            self.assertIn(f"/usr/bin/python3 {here} ", line)


class EntryTests(unittest.TestCase):
    """命令列入口：`main` 照參數只做備份或只跑測試（兩者都換成假的，只看叫了哪個）。"""

    def test_no_argument_runs_one_backup_without_running_the_tests_first(self):
        """排程時沒人看著：不能因為測試沒過就少一天備份。"""
        with mock.patch.object(bd, "run_backup", return_value=0) as backup, \
                mock.patch.object(bd, "run_own_tests") as own, \
                mock.patch.object(bd.os, "nice"), mock.patch.object(bd.logging, "basicConfig"):
            self.assertEqual(bd.main([]), 0)
        backup.assert_called_once()
        self.assertEqual(backup.call_args.args[0].repo, bd.REPO_ROOT)
        own.assert_not_called()

    def test_the_test_command_only_runs_the_tests(self):
        for result in (0, 1):
            with self.subTest(result=result), mock.patch.object(bd, "run_backup") as backup, \
                    mock.patch.object(bd, "run_own_tests", return_value=result) as own:
                self.assertEqual(bd.main(["test"]), result)
                own.assert_called_once_with()
                backup.assert_not_called()

    def test_a_mistyped_argument_neither_backs_up_nor_tests(self):
        for argv in (["tset"], ["test", "x"], ["--force"]):
            with self.subTest(argv=argv), mock.patch.object(bd, "run_backup") as backup, \
                    mock.patch.object(bd, "run_own_tests") as own, contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as raised:
                    bd.main(argv)
                self.assertNotEqual(raised.exception.code, 0)
                backup.assert_not_called()
                own.assert_not_called()

    def test_the_file_runs_by_itself_from_any_folder(self):
        """crontab 與照貼的指令不會先 cd 到 repo：換到別的資料夾也要跑得起來。"""
        done = subprocess.run([sys.executable, str(_SCRIPT), "--help"], cwd=tempfile.gettempdir(), capture_output=True,
                              timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        self.assertIn("test", done.stdout.decode())

    def test_the_tests_it_runs_are_these(self):
        self.assertEqual(bd.OWN_TESTS, Path(__file__).resolve())


class OwnTestsTests(unittest.TestCase):
    """`run_own_tests`（`test` 子指令）真的開子行程，跑的是這裡寫的小測試檔。它的輸出直接寫到 fd 1、2，這裡接進暫存檔再讀回來。"""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="backup_own_tests_"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        # `backup_daily.py test` 跑這份測試時，這一份也在那個子行程裡：先拿掉它設的環境變數，這裡才叫得動真的那隻；
        # 不寫 __pycache__ 要靠 -B 自己做到，跑這份測試的人設了 PYTHONDONTWRITEBYTECODE 也一樣拿掉
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(bd.OWN_TESTS_ENV, None)
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)

    def write(self, name: str, body: str) -> Path:
        path = self.folder / name
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path

    def run_tests(self, tests: Path, timeout: float = 60) -> tuple[int, str]:
        with tempfile.TemporaryFile() as screen:
            saved = [os.dup(1), os.dup(2)]
            sys.stdout.flush()
            sys.stderr.flush()
            os.dup2(screen.fileno(), 1)
            os.dup2(screen.fileno(), 2)
            try:
                code = bd.run_own_tests(tests, timeout=timeout)
            finally:
                sys.stdout.flush()
                sys.stderr.flush()
                os.dup2(saved[0], 1)
                os.dup2(saved[1], 2)
                for fd in saved:
                    os.close(fd)
            screen.seek(0)
            return code, screen.read().decode("utf-8", "replace")

    def test_a_passing_file_returns_zero_and_shows_the_run(self):
        """子行程裡核對：跟這裡同一個 python、測試資料夾裡的模組 import 得到、設了防遞迴的環境變數。"""
        self.write("helper_for_sample.py", "VALUE = 1\n")
        tests = self.write("test_sample.py", f"""
            import os, sys, unittest
            import helper_for_sample

            class Sample(unittest.TestCase):
                def test_same_python_and_marked(self):
                    self.assertEqual(sys.executable, {sys.executable!r})
                    self.assertEqual(helper_for_sample.VALUE, 1)
                    self.assertEqual(os.environ.get({bd.OWN_TESTS_ENV!r}), "1")
        """)
        code, shown = self.run_tests(tests)
        self.assertEqual(code, 0, shown)
        self.assertIn("Ran 1 test", shown)
        self.assertEqual(list(self.folder.rglob("__pycache__")), [], "不寫 __pycache__")

    def test_a_failing_file_returns_one_and_names_the_test(self):
        tests = self.write("test_sample.py", """
            import unittest

            class Sample(unittest.TestCase):
                def test_wrong(self):
                    self.assertEqual(1, 2)
        """)
        code, shown = self.run_tests(tests)
        self.assertEqual(code, 1)
        self.assertIn("test_wrong", shown)
        self.assertIn("FAILED", shown)

    def test_a_missing_or_empty_file_is_not_a_pass(self):
        missing = self.folder / "test_missing.py"
        code, shown = self.run_tests(missing)
        self.assertEqual(code, 1)
        self.assertIn(str(missing), shown)
        code, shown = self.run_tests(self.write("test_empty.py", "import unittest\n"))
        self.assertEqual(code, 1, "一個測試都沒跑到也算沒過")

    def test_a_run_that_takes_too_long_is_stopped(self):
        tests = self.write("test_sample.py", """
            import time, unittest

            class Sample(unittest.TestCase):
                def test_slow(self):
                    time.sleep(30)
        """)
        started = time.monotonic()
        code, shown = self.run_tests(tests, timeout=1)
        self.assertEqual(code, 1)
        self.assertIn("沒跑完", shown)
        self.assertLess(time.monotonic() - started, 20)

    def test_the_folder_the_owner_is_in_does_not_leak_into_the_run(self):
        # -m 會把下指令所在的資料夾排在 import 路徑最前面：那裡的同名檔會蓋掉標準庫
        elsewhere = Path(tempfile.mkdtemp(prefix="backup_own_tests_cwd_"))
        self.addCleanup(shutil.rmtree, elsewhere, True)
        (elsewhere / "shadow_for_sample.py").write_text("VALUE = 1\n", encoding="utf-8")
        tests = self.write("test_sample.py", """
            import importlib.util, unittest

            class Sample(unittest.TestCase):
                def test_not_from_the_owners_folder(self):
                    self.assertIsNone(importlib.util.find_spec("shadow_for_sample"))
        """)
        here = os.getcwd()
        os.chdir(elsewhere)
        self.addCleanup(os.chdir, here)
        code, shown = self.run_tests(tests)
        self.assertEqual(code, 0, shown)

    def test_called_again_inside_its_own_run_it_does_not_go_deeper(self):
        """測試忘了把它換成假的時，不會一層層開子行程下去。"""
        marker = self.folder / "ran"
        tests = self.write("test_sample.py", f"""
            import unittest
            from pathlib import Path

            class Sample(unittest.TestCase):
                def test_marks(self):
                    Path({str(marker)!r}).write_text("x")
        """)
        os.environ[bd.OWN_TESTS_ENV] = "1"
        code, shown = self.run_tests(tests)
        self.assertEqual(code, 1)
        self.assertIn("換成假的", shown)
        self.assertFalse(marker.exists(), "沒有再開子行程")


class PruneTests(unittest.TestCase):
    """清舊的（`prune`）：七天的日期資料夾夾著一個沒做完的，旁邊放手動的檔、名字像日期的檔、符號連結與格式不對的資料夾。"""

    def test_keeps_the_newest_three_complete_and_never_touches_other_names(self):
        root = Path(tempfile.mkdtemp(prefix="backup_prune_"))
        self.addCleanup(shutil.rmtree, root, True)
        for day in range(20, 27):
            folder = root / f"2026-11-{day}"
            folder.mkdir()
            if day != 25:
                (folder / "MANIFEST").write_text("# x\n")
        (root / "pg_dumpall-20261026-0728.sql.gz").write_bytes(b"manual")
        (root / "manual").mkdir()
        (root / "manual" / "keep.txt").write_text("keep")
        (root / "2026-11-01").write_text("a file named like a date")
        (root / "2026-11-02").symlink_to(root / "manual", target_is_directory=True)
        (root / "2026-11-3").mkdir()
        removed = bd.prune(root, 3)
        self.assertEqual(removed, ["2026-11-20", "2026-11-21", "2026-11-22", "2026-11-25"],
                         "舊的與沒做完的（沒有 MANIFEST）刪掉")
        self.assertEqual(sorted(p.name for p in root.iterdir()),
                         ["2026-11-01", "2026-11-02", "2026-11-23", "2026-11-24", "2026-11-26", "2026-11-3", "manual",
                          "pg_dumpall-20261026-0728.sql.gz"])
        self.assertEqual((root / "manual" / "keep.txt").read_text(), "keep", "符號連結指到的資料夾不能被跟著刪")
        self.assertEqual(bd.prune(root, 3), [])


if __name__ == "__main__":
    unittest.main()
