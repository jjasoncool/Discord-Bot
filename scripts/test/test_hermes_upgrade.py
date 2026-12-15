"""Hermes 升版腳本（`scripts/hermes_upgrade.py`）：檢查、升級、退回的指令，與它開頭先跑的自己的測試。

守的底線：
- 停 Hermes 之前就沒做成（檢查沒過、拉映像失敗、Ctrl-C…）：回 1，Hermes 沒被停過
- Hermes 停下之後不管怎麼失敗（含 Ctrl-C、終端機斷線、腳本自己出錯）：回 2，畫面上與備份資料夾裡都寫明備份在哪、下一步
- 照退回的指令做，data/hermes 原地回到升級前（bot 掛著這個資料夾，不能換掉），新版留下的搬開、不刪
- 備份裡有金鑰：資料夾 700、檔 600，金鑰不上畫面
- 自己的測試在任何 docker 指令之前跑；沒過或沒跑成就什麼都不動，`--force` 也跳不過

docker 是假的（`FakeDocker` 照指令回應、記下每一次），repo 在暫存目錄，tar 與子行程是真的；看記下的指令、畫面上的字與留下的檔。
`BotContractTests` 唯讀地進正在跑的 bot 容器問一次，bot 不健康就略過。

執行（主機的 repo 根目錄，系統的 python3）：
    PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s scripts/test -v     （scripts/ 底下全部的測試）
    PYTHONDONTWRITEBYTECODE=1 python3 scripts/test/test_hermes_upgrade.py         （只跑這一份）
    python3 scripts/hermes_upgrade.py test                                        （升級指令自己跑的就是這一份，只印結果）
"""
import dataclasses
import fcntl
import importlib.util
import itertools
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

_SCRIPT = Path(__file__).resolve().parents[1] / "hermes_upgrade.py"
_spec = importlib.util.spec_from_file_location("hermes_upgrade", _SCRIPT)
hu = importlib.util.module_from_spec(_spec)
sys.modules["hermes_upgrade"] = hu
_spec.loader.exec_module(hu)

GB = hu.GB
NOW = datetime(2026, 12, 3, 20, 15, 30, tzinfo=hu.TAIPEI)
STAMP = "20261203-201530"
OLD_IMAGE = "sha256:" + "a" * 64
NEW_IMAGE = "sha256:" + "b" * 64
OLD_TAG = f"nousresearch/hermes-agent:before-{STAMP}"
#: 放在假的 .env 與假指令的錯誤輸出裡：任何情況都不該出現在畫面上
SECRET = "do-not-print-5f3a"
#: 會改東西的指令，加上打包之後的檢查（看順序用）
STEPS = ("pull", "tag", "stop", "start", "pack", "verify", "up")
CHANGING = ("pull", "tag", "stop", "start", "pack", "up")


def action_of(args: list[str]) -> str:
    """指令是哪一種；不是這個部署該有的寫法就當場失敗（服務名稱、旗標寫錯在這裡現形）。"""
    exact = {
        ("docker", "compose", "pull", "hermes"): "pull",
        ("docker", "compose", "stop", "-t", "30", "hermes"): "stop",
        ("docker", "compose", "start", "hermes"): "start",
        ("docker", "compose", "up", "-d", "--no-deps", "hermes"): "up",
        ("docker", "compose", "config", "--hash", "hermes"): "config",
        ("docker", "image", "inspect", "--format", "{{.Id}}", "nousresearch/hermes-agent:stable"): "image inspect",
        ("docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", "nousresearch/hermes-agent"): "image ls",
        ("docker", "exec", "-w", "/app", "discord-bot", "python", "-c", hu.BUSY_HOURS_PY): "busy",
        ("docker", "exec", "discord-bot", "python", "-c", hu.VERSION_PY): "version",
    }
    if tuple(args) in exact:
        return exact[tuple(args)]
    if args[:3] == ["docker", "inspect", "--format"] and len(args) == 5:
        return "inspect"
    if args[:2] == ["docker", "tag"] and len(args) == 4:
        return "tag"
    if args[0] == "tar" and "-cpzf" in args:
        return "pack"
    if args[0] == "tar" and "-tzf" in args:
        return "verify"
    raise AssertionError(f"沒料到的指令：{args}")


def read_only(args: list[str]) -> bool:
    """只查不改的指令長什麼樣子（跟腳本自己的分類無關，另外寫一份）。"""
    if args[:2] == ["docker", "inspect"] or args[:3] in (["docker", "image", "inspect"], ["docker", "image", "ls"]):
        return True
    if args[:4] == ["docker", "compose", "config", "--hash"]:
        return True
    return args[:2] == ["docker", "exec"] and args[-3:-1] == ["python", "-c"] and args[-1] in (hu.BUSY_HOURS_PY, hu.VERSION_PY)


class FakeDocker:
    """假的 docker：照指令回應、記下每一次呼叫。tar 交給真的 tar（路徑都在暫存目錄裡）。"""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.options: list[dict] = []
        #: hermes 容器現在用的映像；None＝容器不在
        self.container = OLD_IMAGE
        self.running = True
        #: 每問一次「在不在跑、重啟幾次」回下一個；None＝照 running、重啟 0 次
        self.states = None
        self.inspect_broken = False
        #: 只有「容器用哪個映像」讀不到
        self.image_unreadable = False
        self.bot_health = "healthy"
        self.search_running = "true"
        self.busy = (0, "free\n")
        self.versions = {OLD_IMAGE: "0.22.5", NEW_IMAGE: "0.23.5"}
        #: stable 標籤現在指到的映像、拉下來之後會指到的映像
        self.local = OLD_IMAGE
        self.remote = NEW_IMAGE
        self.listed_tags: list[str] = []
        self.wanted_hash = self.applied_hash = "c0ffee"
        #: 動作 → 結束碼；動作 → 回應之前先做的事
        self.exits: dict[str, int] = {}
        self.before: dict = {}

    def __call__(self, args, *, timeout, cwd=None, show=False):
        args = list(args)
        self.calls.append(args)
        self.options.append({"timeout": timeout, "cwd": cwd, "show": show})
        action = action_of(args)
        if action in self.before:
            self.before[action]()
        code = self.exits.get(action, 0)
        return getattr(self, "_" + action.replace(" ", "_"))(args, code)

    def actions(self, wanted=STEPS) -> list[str]:
        return [action for action in map(action_of, self.calls) if action in wanted]

    def _inspect(self, args, code):
        template, name = args[3], args[4]
        if name == "discord-bot":
            return hu.Result(0, self.bot_health + "\n") if self.bot_health else hu.Result(1, "", "Error: No such object")
        if name == "search-mcp":
            return hu.Result(0, self.search_running + "\n") if self.search_running else hu.Result(1, "", "Error: No such object")
        assert name == "hermes", args
        if self.inspect_broken:
            return hu.Result(1, "", f"Cannot connect to the Docker daemon {SECRET}")
        if self.container is None:
            return hu.Result(1, "", "Error: No such object: hermes")
        if template == "{{.State.Running}}":
            return hu.Result(0, "true\n" if self.running else "false\n")
        if template == "{{.Image}}":
            return hu.Result(1, "", f"timeout {SECRET}") if self.image_unreadable else hu.Result(0, self.container + "\n")
        if template == "{{.State.Running}} {{.RestartCount}}":
            return hu.Result(0, (next(self.states) if self.states else f"{str(self.running).lower()} 0") + "\n")
        if template == hu.HASH_LABEL:
            return hu.Result(0, self.applied_hash + "\n")
        raise AssertionError(f"沒料到的查詢：{args}")

    def _image_inspect(self, args, code):
        return hu.Result(code, self.local + "\n")

    def _image_ls(self, args, code):
        return hu.Result(code, "".join(f"{tag}\n" for tag in ["nousresearch/hermes-agent:stable", *self.listed_tags]))

    def _config(self, args, code):
        return hu.Result(code, f"hermes {self.wanted_hash}\n")

    def _busy(self, args, code):
        code, out = self.busy
        return hu.Result(code, out, f"Traceback … {SECRET}" if code else "")

    def _version(self, args, code):
        if not self.running or self.container is None:
            return hu.Result(1, "", f"URLError: connection refused {SECRET}")
        return hu.Result(code, self.versions.get(self.container, "") + "\n")

    def _pull(self, args, code):
        if code == 0:
            self.local = self.remote
        return hu.Result(code)

    def _tag(self, args, code):
        if code == 0:
            self.listed_tags.append(args[3])
        return hu.Result(code)

    def _stop(self, args, code):
        if code == 0:
            self.running = False
        return hu.Result(code)

    def _start(self, args, code):
        if code == 0:
            self.running = True
        return hu.Result(code)

    def _up(self, args, code):
        if code == 0:
            self.container, self.running = self.local, True
        return hu.Result(code)

    def _pack(self, args, code):
        if code:
            Path(args[args.index("-cpzf") + 1]).write_bytes(b"half an archive")
            return hu.Result(code, "", f"tar: boom {SECRET}")
        return self._tar(args)

    def _verify(self, args, code):
        return hu.Result(code) if code else self._tar(args)

    @staticmethod
    def _tar(args):
        done = subprocess.run(args, capture_output=True, timeout=60, check=False)
        return hu.Result(done.returncode, done.stdout.decode(), done.stderr.decode())


def snapshot(root: Path) -> dict:
    """底下每一樣東西的種類與權限；一般檔再加內容。"""
    seen = {}
    for path in sorted(root.rglob("*")):
        seen[path.relative_to(root).as_posix()] = (path.lstat().st_mode, path.read_bytes() if path.is_file() else None)
    return seen


class TreeCase(unittest.TestCase):
    """每個測試一個假的 repo：data/hermes（state.db、.env、socket、狀態檔）與空的 data/backups。"""

    def setUp(self):
        self.base = Path(tempfile.mkdtemp(prefix="hermes_upgrade_"))
        self.addCleanup(shutil.rmtree, self.base, True)
        self.repo = self.base / "repo"
        self.data = self.repo / "data" / "hermes"
        (self.data / "profiles" / "chat").mkdir(parents=True)
        (self.data / "skills").mkdir()
        (self.repo / "data" / "backups").mkdir()
        for rel, content, mode in ((".env", f"API_SERVER_KEY={SECRET}\n", 0o600), ("state.db", "升級前的資料庫", 0o644),
                                   ("config.yaml", "model: x\n", 0o640), ("skills/run.sh", "#!/bin/sh\n", 0o750),
                                   ("skills/shared.md", "# 共用\n", 0o664),
                                   ("profiles/chat/state.db", "對話 profile 的資料庫", 0o644)):
            (self.data / rel).write_text(content, encoding="utf-8")
            (self.data / rel).chmod(mode)
        self.write_state({"active_agents": 0, "code_version": "0.22.5", "gateway_state": "running"})
        self.make_socket(self.data, "gateway.sock")
        self.docker = FakeDocker()
        self.lines: list[str] = []
        self.sleeps: list[float] = []
        self.free = 43 * GB
        #: 量過剩餘空間的路徑
        self.measured: list[Path] = []
        #: 每問一次擁有者拿下一個，最後一個一直用
        self.owners = [(1000, 1000)]
        self.ticks = itertools.count()
        #: 假的自己的測試回什麼；每次被叫時記下在它之前已經跑了幾個 docker 指令
        self.own_result = hu.SelfTest(ran=95, seconds=2.5)
        self.own_calls: list[int] = []
        self.cfg = hu.Config.for_repo(self.repo, run=self.docker, now=self.now, sleep=self.sleeps.append,
                                      free_bytes=self.free_bytes, owner=self.owner, out=self.lines.append,
                                      self_test=self.fake_own_tests)
        self.folder = self.cfg.backup_root / STAMP
        self.umask = os.umask(0o022)
        self.addCleanup(os.umask, self.umask)

    @staticmethod
    def make_socket(folder: Path, name: str) -> None:
        """socket 的路徑有長度上限，暫存目錄的路徑可能超過：經資料夾的 fd 綁。"""
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        fd = os.open(folder, os.O_RDONLY)
        try:
            listener.bind(f"/proc/self/fd/{fd}/{name}")
        finally:
            os.close(fd)
            listener.close()

    def tearDown(self):
        self.assertNotIn(SECRET, "\n".join(self.lines), "資料夾裡的內容、指令的錯誤輸出都不上畫面")

    def owner(self, path):
        return self.owners.pop(0) if len(self.owners) > 1 else self.owners[0]

    def fake_own_tests(self) -> "hu.SelfTest":
        self.own_calls.append(len(self.docker.calls))
        return self.own_result

    def now(self) -> datetime:
        """每問一次晚一秒：標籤、資料夾、ROLLBACK.txt 要是同一個時間，多問一次名字就對不上。"""
        return NOW + timedelta(seconds=next(self.ticks))

    def free_bytes(self, path) -> int:
        self.measured.append(path)
        return self.free

    def write_state(self, data) -> None:
        text = data if isinstance(data, str) else json.dumps(data)
        (self.data / hu.STATE_FILE).write_text(text, encoding="utf-8")

    def upgrade(self, **options) -> int:
        self.ticks = itertools.count()
        self.lines.clear()
        self.docker.calls.clear()
        self.docker.options.clear()
        code = hu.upgrade(self.cfg, **options)
        self.text = "\n".join(self.lines)
        return code

    def line_with(self, word: str) -> str:
        found = [line for line in self.lines if word in line]
        self.assertEqual(len(found), 1, f"畫面上要有一行講「{word}」：{self.lines}")
        return found[0]

    def plain_up_warnings(self, text: str) -> list[str]:
        """講「這時候跑一般的 up -d 會直接換上新版、沒有備份」的那幾行。

        新映像拉好、容器還是舊的就停下時都要講：不然群主一個 up -d，Hermes 就沒備份地換成新版。
        """
        return [line for line in text.splitlines() if "不要跑" in line and "docker compose up -d" in line and "備份" in line]

    def assertWarnsAboutPlainUp(self, text=None):
        self.assertTrue(self.plain_up_warnings(self.text if text is None else text),
                        "新映像拉好、容器還是舊的：要講一般的 docker compose up -d 會直接換上新版、不會先備份")

    def assertNoPlainUpWarning(self):
        self.assertEqual(self.plain_up_warnings(self.text), [], "沒有拉好卻沒換上的映像，就不講這一句")

    def run_check(self) -> int:
        self.lines.clear()
        code = hu.main(["check"], config=self.cfg)
        self.text = "\n".join(self.lines)
        return code

    def assertBlocks(self, *words, forceable: bool):
        """這個情況 check 回剛好一項；沒加 --force 一定停下，加了只有可以強制的才繼續。"""
        problems = hu.check(self.cfg)
        self.assertEqual([p.forceable for p in problems], [forceable], [p.text for p in problems])
        for word in words:
            self.assertIn(word, problems[0].text)
        self.assertEqual(self.upgrade(), 1)
        self.assertEqual(self.docker.actions(), [], "沒加 --force：會改東西的指令一個都不跑")
        self.assertIn(problems[0].text, self.text)
        self.assertIn("檢查沒過", self.text)
        code = self.upgrade(force=True)
        if forceable:
            self.assertEqual(code, 0, self.text)
            self.assertIn("up", self.docker.actions())
            self.assertIn("--force，照樣繼續", self.text)
        else:
            self.assertEqual(code, 1)
            self.assertEqual(self.docker.actions(), [], "不能強制的，加了 --force 也不動")
            self.assertIn("檢查沒過", self.text, "是檢查這一關擋下的，不是靠後面別的步驟剛好停住")
            self.assertNotIn("照樣繼續", self.text)
            self.assertIn("--force 也不放行", self.text)
        self.assertFalse(forceable and not self.folder.is_dir(), "強制繼續的那次真的做了備份")


class CheckTests(TreeCase):
    """升級前的檢查與提醒：`check` 子指令只查不改，`upgrade` 照同一份檢查擋下。

    擋下分兩種（`assertBlocks`）：查不到 hermes 容器或資料夾、bot 不是 healthy、search-mcp 沒在跑、剩餘空間不夠，
    `--force` 也不放行；夜間或維護時段、有工作在跑、每日備份在跑，或這幾樣查不到，`--force` 才放行。提醒只印、不擋。
    """

    def test_check_only_asks_and_creates_nothing(self):
        before = snapshot(self.repo)
        self.assertEqual(self.run_check(), 0)
        self.assertIn("檢查通過", self.text)
        self.assertIn("0.22.5", self.text)
        self.assertTrue(self.docker.calls)
        for call in self.docker.calls:
            self.assertTrue(read_only(call), f"check 跑了不是查詢的指令：{call}")
        self.assertEqual(snapshot(self.repo), before, "check 不建、不改任何檔")

    def test_the_busy_hours_question_is_the_one_the_bot_understands(self):
        asked = ["docker", "exec", "-w", "/app", "discord-bot", "python", "-c",
                 "from sys_settings.time_settings import busy_hours; print(busy_hours(lead_seconds=600) or 'free')"]
        self.assertEqual(hu.busy_hours_command(self.cfg), asked)
        hu.check(self.cfg)
        self.assertIn(asked, self.docker.calls)

    def test_a_missing_container_cannot_be_forced(self):
        self.docker.container = None
        self.assertBlocks("hermes", "容器", forceable=False)

    def test_a_missing_data_folder_cannot_be_forced(self):
        self.cfg.data_dir = self.repo / "data" / "nowhere"
        self.assertBlocks("nowhere", forceable=False)

    def test_a_bot_that_is_not_healthy_cannot_be_forced(self):
        self.docker.bot_health = "starting"
        self.assertBlocks("discord-bot", "healthy", "starting", forceable=False)

    def test_a_stopped_search_mcp_cannot_be_forced(self):
        self.docker.search_running = "false"
        self.assertBlocks("search-mcp", forceable=False)

    def test_too_little_free_space_cannot_be_forced(self):
        self.free = 15 * GB
        self.assertEqual(hu.check(self.cfg), [], "剛好 15 GB 可以")
        self.free = 14 * GB
        self.assertBlocks("14.0 GB", "15 GB", forceable=False)
        self.assertEqual(set(self.measured), {self.repo / "data"}, "量的是 data/ 所在的磁碟")

    def test_a_busy_window_stops_unless_forced(self):
        self.docker.busy = (0, "每日維護（04:00～07:30）\n")
        self.assertBlocks("每日維護（04:00～07:30）", forceable=True)

    def test_log_lines_before_the_bots_answer_are_not_taken_for_a_window(self):
        self.docker.busy = (0, "INFO 載入設定\nfree\n")
        self.assertEqual(hu.check(self.cfg), [])

    def test_a_bot_that_cannot_say_whether_it_is_busy_stops_unless_forced(self):
        self.docker.busy = (1, "")
        self.assertBlocks("問不到", forceable=True)
        self.docker.busy = (1, "free\n")
        self.assertEqual([p.forceable for p in hu.check(self.cfg)], [True], "指令失敗時，印了什麼都不算數")

    def test_a_silent_bot_stops_unless_forced(self):
        self.docker.busy = (0, "\n")
        self.assertBlocks("問不到", forceable=True)

    def test_running_jobs_stop_unless_forced(self):
        self.write_state({"active_agents": 2})
        self.assertBlocks("有工作在跑", "本地模型", "研究", forceable=True)

    def test_an_unreadable_job_count_stops_unless_forced(self):
        for state in ({"active_agents": None}, {"active_agents": "2"}, {"active_agents": True}, {"active_agents": -1},
                      {"code_version": "0.22.5"}, [1], "{壞掉的 JSON"):
            with self.subTest(state=state):
                self.write_state(state)
                self.assertEqual([(p.forceable, "讀不到" in p.text) for p in hu.check(self.cfg)], [(True, True)])

    def test_a_missing_state_file_stops_unless_forced(self):
        self.cfg.data_dir = self.repo / "data" / "empty"
        (self.cfg.data_dir).mkdir()
        (self.cfg.data_dir / "state.db").write_text("x")
        self.assertBlocks("讀不到", "gateway_state.json", forceable=True)

    def test_the_job_count_is_not_read_while_hermes_is_stopped(self):
        self.docker.running = False
        for state in ({"active_agents": 5}, "{壞掉的 JSON"):
            with self.subTest(state=state):
                self.write_state(state)
                self.assertEqual(hu.check(self.cfg), [], "容器停著：狀態檔是上次留下的")

    def test_a_running_daily_backup_stops_unless_forced(self):
        fd = os.open(self.cfg.daily_backups, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertBlocks("每日備份", forceable=True)

    def test_the_backup_lock_is_let_go_at_once_and_a_missing_folder_is_fine(self):
        self.assertEqual(hu.check(self.cfg), [])
        fd = os.open(self.cfg.daily_backups, os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)      # 檢查沒有留著鎖：每日備份這時候鎖得到
        self.cfg.daily_backups = self.repo / "data" / "no-backups-yet"
        self.assertEqual(hu.check(self.cfg), [])

    @unittest.skipIf(os.geteuid() == 0, "root 什麼資料夾都打得開")
    def test_a_backup_folder_that_cannot_be_opened_stops_unless_forced(self):
        self.cfg.daily_backups.chmod(0o000)
        self.addCleanup(self.cfg.daily_backups.chmod, 0o755)
        self.assertEqual([(p.forceable, "每日備份" in p.text) for p in hu.check(self.cfg)], [(True, True)])

    def test_force_passes_only_what_can_be_forced(self):
        self.docker.busy = (0, "夜間工作（晚上那輪 01:00～02:20）\n")
        self.write_state({"active_agents": 1})
        self.assertEqual(self.upgrade(force=True), 0, self.text)
        self.assertEqual(self.text.count("--force，照樣繼續"), 4, "兩項、前後各檢查一次，每一項都講一聲")
        self.docker.search_running = "false"
        self.docker.container, self.docker.local = OLD_IMAGE, OLD_IMAGE
        self.assertEqual(self.upgrade(force=True), 1)
        self.assertEqual(self.docker.actions(), [])
        self.assertNotIn("照樣繼續", self.text, "有一項強制不了：其他幾項也沒有繼續")

    def test_notices_never_fail_the_check(self):
        self.assertEqual(self.run_check(), 0)
        self.assertNotIn("注意", self.text, "沒有要提醒的就不提醒")
        self.docker.wanted_hash = "changed"
        old = self.cfg.backup_root / "20261120-101500"
        old.mkdir(parents=True)
        (self.cfg.backup_root / "stray-file").write_text("x")
        self.docker.listed_tags = ["nousresearch/hermes-agent:before-20261120-101500", "nousresearch/hermes-agent:0.22.5"]
        self.assertEqual(self.run_check(), 0, self.text)
        self.assertIn("檢查通過", self.text)
        self.assertIn("還沒套用", self.text)
        self.assertIn(f"{old}（空的）", self.text)
        (old / "hermes.tar.gz").write_text("x")
        self.assertEqual(self.run_check(), 0, self.text)
        self.assertIn(str(old), self.text)
        self.assertIn("金鑰", self.text)
        self.assertIn("docker rmi nousresearch/hermes-agent:before-20261120-101500", self.text)
        self.assertNotIn("stray-file", self.text)
        self.assertNotIn("hermes-agent:0.22.5", self.text, "只列升級留下的標籤")
        self.assertNotIn("hermes-agent:stable", self.text)

    def test_a_notice_whose_question_got_no_answer_is_not_printed(self):
        self.docker.wanted_hash = "changed"
        self.docker.local = NEW_IMAGE
        self.docker.exits.update({"config": 1, "image inspect": 1})
        self.assertEqual(self.run_check(), 0, self.text)
        self.assertNotIn("注意", self.text, "問不到就不提醒：不知道有沒有變更、有沒有拉過")
        self.docker.exits.clear()
        self.docker.local = OLD_IMAGE
        self.docker.applied_hash = ""               # 容器上沒有這個標記
        self.assertEqual(self.run_check(), 0, self.text)
        self.assertNotIn("還沒套用", self.text)

    def test_an_upgrade_folder_that_cannot_be_listed_does_not_break_the_check(self):
        self.cfg.backup_root.write_text("不是資料夾", encoding="utf-8")
        self.assertEqual(self.run_check(), 0, self.text)
        self.assertIn("檢查通過", self.text)

    def test_an_unfinished_upgrade_is_pointed_at_and_its_old_image_is_not_offered_for_deletion(self):
        self.docker.versions[NEW_IMAGE] = ""            # 新版一直沒回應
        self.assertEqual(self.upgrade(), 2)
        earlier = "nousresearch/hermes-agent:before-20261120-101500"
        self.docker.listed_tags.append(earlier)
        self.assertEqual(self.run_check(), 0, self.text)
        pointer = self.line_with("沒做完")
        self.assertIn(str(self.folder / "UPGRADE-FAILED.txt"), pointer)
        self.assertIn(OLD_TAG, pointer)
        self.assertIn("金鑰", pointer, "這次的壓縮檔做好了，裡面有金鑰")
        self.assertNotIn(f"docker rmi {OLD_TAG}", self.text, "退回可能還要靠它：不給一行貼了就刪的指令")
        self.assertNotIn(f"    {self.folder}（", self.text, "也不列進「用不到了就刪」")
        self.assertIn(f"docker rmi {earlier}", self.text, "別次留下的照舊列")
        self.docker.container = None                    # 連容器都不在了：檢查擋下
        self.assertEqual(self.upgrade(), 1)
        self.assertIn(str(self.folder / "UPGRADE-FAILED.txt"), self.line_with("沒做完"), "檢查擋下時也要指到上次的下一步")

    def test_an_unfinished_upgrade_without_a_backup_is_not_said_to_hold_keys(self):
        self.docker.exits["stop"] = 1
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual([entry.name for entry in self.folder.iterdir()], ["UPGRADE-FAILED.txt"])
        self.assertEqual(self.run_check(), 0, self.text)
        pointer = self.line_with("沒做完")
        self.assertIn(str(self.folder / "UPGRADE-FAILED.txt"), pointer)
        self.assertIn("沒有備份", pointer)
        self.assertNotIn("金鑰", self.text)
        self.assertNotIn("docker rmi", self.text, "那個標籤指著容器正在用的映像")

    def test_a_failing_check_says_so_and_exits_one(self):
        self.docker.bot_health = "unhealthy"
        self.assertEqual(self.run_check(), 1)
        self.assertIn("unhealthy", self.text)
        self.assertNotIn("檢查通過", self.text)

    def test_check_never_passes_what_only_force_could_pass(self):
        self.docker.busy = (0, "每日維護（04:00～07:30）\n")
        self.assertEqual(self.run_check(), 1)
        self.assertIn("每日維護", self.text)
        self.assertNotIn("檢查通過", self.text)
        self.assertNotIn("照樣繼續", self.text, "check 沒有 --force 可以加")
        problem = self.line_with("每日維護")
        self.assertIn("升級時加 --force", problem, "--force 是 upgrade 的；check 沒有這個選項")

    def test_a_passing_check_without_a_readable_version_does_not_invent_one(self):
        self.docker.versions = {}
        self.assertEqual(self.run_check(), 0)
        self.assertIn("檢查通過", self.text)
        self.assertIn("讀不到", self.text)
        self.docker.versions = {OLD_IMAGE: "<html>not a version</html>"}
        self.assertEqual(self.run_check(), 0)
        self.assertNotIn("html", self.text, "不像版本號的東西不印")


class BeforeHermesIsTouchedTests(TreeCase):
    """停 Hermes 之前的那一段：拉映像、拉完再檢查一次、打標籤、建資料夾、Ctrl-C，以及 `--dry-run` 與之前拉過的映像。

    - 在這裡停下的，Hermes 都沒被停過；沒做成的回 1，映像沒變回 0
    - 拉映像要好幾分鐘，所以拉完再檢查一次：bot 壞了、有工作開始跑、容器被重建過都停在這裡
    - 新映像拉好、容器還是舊的就停下時，提醒一般的 up -d 會不備份就換上新版（`plain_up_warnings`）
    """

    def test_a_failed_pull_touches_nothing(self):
        self.docker.exits["pull"] = 1
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("沒拉成", self.text)
        self.assertNoPlainUpWarning()
        self.assertEqual(self.docker.actions(), ["pull"])
        self.assertFalse(self.cfg.backup_root.exists())

    def test_an_unchanged_image_leaves_hermes_alone(self):
        self.docker.remote = OLD_IMAGE
        self.assertEqual(self.upgrade(), 0)
        self.assertIn("已經是最新的映像", self.text)
        self.assertIn("0.22.5", self.text)
        self.assertNoPlainUpWarning()
        self.assertEqual(self.docker.actions(), ["pull"])
        self.assertFalse(self.cfg.backup_root.exists())

    def test_an_unchanged_image_ends_there_whatever_happened_during_the_pull(self):
        self.docker.remote = OLD_IMAGE
        self.docker.before["pull"] = lambda: self.write_state({"active_agents": 1})
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertIn("已經是最新的映像", self.text)
        self.assertNotIn("新映像已經拉好", self.text, "沒有拉到新的，就不說拉好了")
        self.assertEqual(self.docker.actions(), ["pull"])

    def test_a_pulled_image_that_cannot_be_read_leaves_hermes_alone(self):
        self.docker.before["pull"] = lambda: self.docker.exits.update({"image inspect": 1})
        self.assertEqual(self.upgrade(), 1, self.text)
        self.assertIn("讀不到", self.text)
        self.assertWarnsAboutPlainUp()
        self.assertEqual(self.docker.actions(), ["pull"])
        self.assertFalse(self.cfg.backup_root.exists())

    def test_an_owner_that_cannot_be_read_stops_before_anything(self):
        def unreadable(path):
            raise PermissionError(13, "Permission denied")
        self.cfg.owner = unreadable
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("擁有者", self.text)
        self.assertEqual(self.docker.actions(), [])

    def test_a_bot_that_turns_unhealthy_during_the_pull_stops_before_hermes_is_stopped(self):
        self.docker.before["pull"] = lambda: setattr(self.docker, "bot_health", "unhealthy")
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("新映像已經拉好", self.text)
        self.assertWarnsAboutPlainUp()
        self.assertEqual(self.docker.actions(), ["pull"])
        self.assertFalse(self.cfg.backup_root.exists())

    def test_force_does_not_carry_a_bot_that_turns_unhealthy_during_the_pull(self):
        self.docker.before["pull"] = lambda: setattr(self.docker, "bot_health", "unhealthy")
        self.assertEqual(self.upgrade(force=True), 1)
        self.assertIn("--force 也不放行", self.text)
        self.assertIn("新映像已經拉好", self.text)
        self.assertEqual(self.docker.actions(), ["pull"])
        self.assertFalse(self.cfg.backup_root.exists())

    def test_a_job_that_starts_during_the_pull_stops_before_hermes_is_stopped(self):
        self.docker.before["pull"] = lambda: self.write_state({"active_agents": 1})
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("有工作在跑", self.text)
        self.assertIn("新映像已經拉好", self.text)
        self.assertEqual(self.docker.actions(), ["pull"])

    def test_a_container_recreated_during_the_pull_stops_before_hermes_is_stopped(self):
        self.docker.before["pull"] = lambda: setattr(self.docker, "container", "sha256:" + "c" * 64)
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("重建過", self.text)
        self.assertEqual(self.docker.actions(), ["pull"], "記下的舊映像已經不是容器在用的：不打標籤、不停、不備份")
        self.assertFalse(self.cfg.backup_root.exists())

    def test_a_container_that_cannot_be_read_after_the_pull_stops_before_hermes_is_stopped(self):
        self.docker.before["pull"] = lambda: setattr(self.docker, "image_unreadable", True)
        self.assertEqual(self.upgrade(), 1)
        self.assertIn("讀不到", self.text)
        self.assertWarnsAboutPlainUp()
        self.assertEqual(self.docker.actions(), ["pull"])
        self.assertFalse(self.cfg.backup_root.exists())

    def test_a_second_run_picks_up_the_image_that_is_already_pulled(self):
        self.docker.local = NEW_IMAGE
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify", "up"])

    def test_an_old_image_that_cannot_be_named_stops_before_anything(self):
        self.docker.container = "hermes-agent:stable; rm -rf /"
        self.assertEqual(self.upgrade(), 1)
        self.assertEqual(self.docker.actions(), [])

    def test_a_failed_tag_or_folder_stops_before_hermes_is_stopped(self):
        self.docker.exits["tag"] = 1
        self.assertEqual(self.upgrade(), 1)
        self.assertEqual(self.docker.actions(), ["pull", "tag"])
        self.assertFalse(self.cfg.backup_root.exists())
        self.assertWarnsAboutPlainUp()
        del self.docker.exits["tag"]
        self.docker.container, self.docker.local = OLD_IMAGE, OLD_IMAGE
        self.folder.mkdir(parents=True)             # 同一秒的資料夾已經在了
        self.assertEqual(self.upgrade(), 1)
        self.assertEqual(self.docker.actions(), ["pull", "tag"])
        self.assertIn("沒有動 Hermes", self.text)
        self.assertWarnsAboutPlainUp()

    def test_ctrl_c_before_hermes_is_stopped_ends_with_a_sentence_and_exit_one(self):
        def ctrl_c():
            raise KeyboardInterrupt
        for at in ("busy", "pull", "tag"):
            with self.subTest(at=at):
                self.docker.before = {at: ctrl_c}
                try:
                    code = self.upgrade()
                except KeyboardInterrupt:
                    self.fail("Ctrl-C 直接變成一段堆疊，沒講 Hermes 有沒有被動到")
                self.assertEqual(code, 1)
                self.assertIn("中斷", self.text)
                self.assertIn("還沒動到 Hermes", self.text)
                self.assertNotIn("stop", self.docker.actions())
                if at == "busy":
                    self.assertNoPlainUpWarning()       # 還沒開始拉
                else:
                    self.assertWarnsAboutPlainUp()
        self.assertFalse(self.cfg.backup_root.exists())

    def test_dry_run_only_asks_creates_nothing_and_prints_each_step(self):
        before = snapshot(self.repo)
        self.assertEqual(self.run_check(), 0)
        checked = {tuple(call) for call in self.docker.calls}
        self.assertEqual(self.upgrade(dry_run=True), 0)
        for call in self.docker.calls:
            self.assertTrue(read_only(call), f"--dry-run 跑了不是查詢的指令：{call}")
            self.assertIn(tuple(call), checked, "--dry-run 跑的指令，check 也都跑：沒有多出別的")
        self.assertEqual(snapshot(self.repo), before, "--dry-run 不建、不改任何東西")
        planned = [line for line in self.lines if line.startswith("會執行：")]
        self.assertEqual(len(planned), 6, self.text)
        for index, word in enumerate(("compose pull", "docker tag", "compose stop", "tar -C", "ROLLBACK.txt", "compose up")):
            self.assertIn(word, planned[index])
        self.assertEqual(self.upgrade(), 0, self.text)
        printed = "\n".join(planned)
        for call in self.docker.calls:
            if action_of(call) in STEPS:
                self.assertIn(shlex.join(call), printed, "真的會跑的指令，--dry-run 都印過，一字不差")

    def test_dry_run_stops_at_the_checks_like_the_real_run(self):
        self.docker.bot_health = "starting"
        self.assertEqual(self.upgrade(dry_run=True), 1)
        self.assertNotIn("會執行", self.text)

    def test_an_image_pulled_earlier_and_not_yet_in_use_is_pointed_out(self):
        self.assertEqual(self.run_check(), 0)
        self.assertNotIn("已經拉過", self.text)
        self.assertNoPlainUpWarning()
        self.docker.local = NEW_IMAGE
        self.assertEqual(self.run_check(), 0, "只是提醒，不擋")
        self.assertIn("已經拉過新的映像、還沒換上", self.text)
        self.assertWarnsAboutPlainUp()
        self.assertEqual(self.upgrade(dry_run=True), 0)
        self.assertIn("已經拉過新的映像、還沒換上", self.text)
        self.assertWarnsAboutPlainUp()


class UpgradeTests(TreeCase):
    """停 Hermes 之後的那一段：停、打包、起新版、等它站穩，以及每一個沒做完的出口。

    - 備份沒做成（打包失敗、沒有 state.db、壓縮檔被截斷）：把舊容器開回來、不起新版
    - 沒做完、容器還是舊的：叫人開回來（`assertStartLine`）；換成新的或不見了：給退回的指令（`assertRollbackLines`），
      備份還沒做好時只換回舊映像
    """

    def test_the_order_the_private_backup_and_when_the_rollback_file_appears(self):
        before = snapshot(self.data)
        seen = {}
        rollback, part, archive = self.folder / "ROLLBACK.txt", self.folder / "hermes.tar.gz.part", self.folder / "hermes.tar.gz"
        self.docker.before["stop"] = lambda: seen.update(
            stop=(oct(self.folder.stat().st_mode & 0o777), list(self.docker.listed_tags)))
        self.docker.before["pack"] = lambda: seen.update(pack=rollback.exists())
        self.docker.before["verify"] = lambda: seen.update(verify=(rollback.exists(), oct(part.stat().st_mode & 0o777)))
        self.docker.before["up"] = lambda: seen.update(up=(rollback.exists(), archive.exists(), part.exists()))
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify", "up"])
        self.assertIn(["docker", "tag", OLD_IMAGE, OLD_TAG], self.docker.calls)
        self.assertEqual(seen["stop"], ("0o700", [OLD_TAG]), "停 Hermes 之前：資料夾建好了、舊映像留住了")
        self.assertEqual(seen["pack"], False)
        self.assertEqual(seen["verify"], (False, "0o600"), "還在檢查時沒有 ROLLBACK.txt；寫到一半的壓縮檔別人也讀不到")
        self.assertEqual(seen["up"], (True, True, False), "起新版之前：壓縮檔檢查過、改了名，ROLLBACK.txt 寫好了")
        self.assertEqual(oct(self.folder.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(self.cfg.backup_root.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct(archive.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(rollback.stat().st_mode & 0o777), "0o600")
        with tarfile.open(archive) as tar:
            names = tar.getnames()
        for member in ("hermes/state.db", "hermes/.env", "hermes/profiles/chat/state.db"):
            self.assertIn(member, names)
        self.assertNotIn("hermes/gateway.sock", names)
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["ROLLBACK.txt", "hermes.tar.gz"])
        self.assertEqual(snapshot(self.data), before, "data/hermes 只讀：一個位元組、一個權限都沒變")
        self.assertEqual(os.umask(0o022), 0o022, "跑完把 umask 放回去")

    def test_every_command_has_a_time_limit_and_runs_in_the_repository(self):
        self.assertEqual(self.upgrade(), 0, self.text)
        self.docker.exits["pack"] = 2
        self.docker.container, self.docker.local = OLD_IMAGE, OLD_IMAGE
        self.cfg.now = lambda: NOW.replace(second=31)
        calls, options = list(self.docker.calls), list(self.docker.options)
        self.assertEqual(self.upgrade(), 2)
        for call, option in zip(calls + self.docker.calls, options + self.docker.options):
            self.assertIsInstance(option["timeout"], (int, float), call)
            self.assertGreater(option["timeout"], 0, call)
            self.assertEqual(option["cwd"], self.repo, f"compose 要在 repo 底下才找得到設定檔：{call}")
            if action_of(call) in ("busy", "version", "inspect", "image inspect", "image ls", "config", "verify"):
                self.assertFalse(option["show"], f"查詢的輸出不直接上畫面：{call}")
            if action_of(call) in CHANGING:
                self.assertTrue(option["show"], f"docker 與 tar 自己印的進度與錯誤要上畫面：{call}")
        limits = {action_of(call): option["timeout"] for call, option in zip(calls, options)}
        self.assertGreater(limits["stop"], self.cfg.stop_seconds, "停容器的時限要比給 Hermes 收尾的秒數長，不然還在收尾就被當成沒停成")
        self.assertGreaterEqual(limits["pull"], 900, "拉映像可能要一刻鐘")
        for action in ("pack", "verify", "up"):
            self.assertGreaterEqual(limits[action], 300, f"{action} 不是查詢，給的時間要以分鐘計")

    def test_a_backup_that_cannot_be_made_restarts_the_old_container(self):
        self.docker.exits["pack"] = 2
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "start"])
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["UPGRADE-FAILED.txt", "hermes.tar.gz.FAILED"])
        self.assertIn("備份沒做成", self.text)
        self.assertIn("開回來", self.text)
        self.assertIn(str(self.folder), self.text)
        self.assertNotIn("可能是停著", self.text, "舊的已經開回來了，不講它可能停著")
        note = (self.folder / "UPGRADE-FAILED.txt").read_text(encoding="utf-8")
        self.assertIn("開回來", note)
        self.assertIn("沒有升級", note)
        self.assertWarnsAboutPlainUp()
        self.assertWarnsAboutPlainUp(note)

    def test_a_backup_that_cannot_be_made_still_puts_the_umask_back(self):
        """每個出口都要放回 umask，不是只有做完那條路。"""
        self.docker.exits["pack"] = 2
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(oct(os.umask(0o022)), "0o22", "沒做完也把 umask 放回去")

    def test_an_archive_without_the_database_is_not_a_backup(self):
        os.rename(self.data / "state.db", self.data / "state.db.moved")
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify", "start"])
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["UPGRADE-FAILED.txt", "hermes.tar.gz.FAILED"])
        self.assertNotIn("可能是停著", self.text)

    def test_a_cut_off_archive_is_not_a_backup(self):
        part = self.folder / "hermes.tar.gz.part"
        self.docker.before["verify"] = lambda: os.truncate(part, part.stat().st_size // 2)
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify", "start"])
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ["UPGRADE-FAILED.txt", "hermes.tar.gz.FAILED"])

    def test_when_the_old_container_does_not_come_back_the_next_step_is_spelled_out(self):
        self.docker.exits.update(pack=2, start=1)
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "start"])
        self.assertIn("備份沒做成", self.text)
        self.assertStartLine("還沒做完，不能拿來退回")

    def test_an_archive_that_failed_its_check_is_never_called_usable(self):
        self.docker.exits.update(verify=1, start=1)
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify", "start"])
        self.assertStartLine("還沒做完，不能拿來退回")
        self.assertFalse((self.folder / "ROLLBACK.txt").exists())

    def assertFailureBlock(self, usable: str) -> str:
        """畫面上與備份資料夾裡都有：沒做完、備份資料夾在哪、備份能不能用。回那一段。"""
        self.assertIn("升級沒做完", self.text)
        block = self.text[self.text.index("升級沒做完"):]
        self.assertIn(f"備份資料夾：{self.folder}（備份{usable}）", block)
        note = (self.folder / "UPGRADE-FAILED.txt").read_text(encoding="utf-8")
        self.assertIn(block, note, "終端機斷線時畫面看不到：同樣的幾行也寫在備份資料夾裡")
        self.assertEqual(oct((self.folder / "UPGRADE-FAILED.txt").stat().st_mode & 0o777), "0o600", "裡面有路徑與指令，一樣只給自己看")
        return block

    def assertStartLine(self, usable: str):
        """沒做完、容器還是舊的：資料沒動過，叫人把它開回來，不叫人換回備份；也提醒一般的 up -d。"""
        block = self.assertFailureBlock(usable)
        self.assertIn(f"cd {self.repo} && docker compose start hermes", block)
        self.assertNotIn("failed-data", block, "容器還是舊的、資料沒動過：不叫人把資料換回備份")
        self.assertWarnsAboutPlainUp(block)

    def assertRollbackLines(self):
        """沒做完、容器已經不是舊的：ROLLBACK.txt 的每一行都印出來，不叫人開回舊容器。"""
        block = self.assertFailureBlock("已經做好、檢查過")
        self.assertIn(str(self.folder / "ROLLBACK.txt"), block)
        for line in (self.folder / "ROLLBACK.txt").read_text(encoding="utf-8").splitlines():
            self.assertIn(line, block)
        self.assertNotIn("compose start", block)
        self.assertEqual(self.plain_up_warnings(block), [], "容器已經不是舊的：沒有「還沒換上的映像」可以提醒")

    def test_a_failed_stop_says_to_start_the_old_container(self):
        self.docker.exits["stop"] = 1
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop"])
        self.assertStartLine("還沒做完，不能拿來退回")

    def test_a_failed_up_with_the_old_container_still_there_says_to_start_it(self):
        self.docker.exits["up"] = 1
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify", "up"])
        self.assertIn("沒開成", self.text)
        self.assertEqual(self.sleeps, [], "沒開成就不等它起來")
        self.assertNotIn("沒起來", self.text)
        self.assertStartLine("已經做好、檢查過")

    def test_a_failed_up_with_the_new_container_gives_the_rollback_lines(self):
        self.docker.exits["up"] = 1
        self.docker.before["up"] = lambda: setattr(self.docker, "container", NEW_IMAGE)
        self.assertEqual(self.upgrade(), 2)
        self.assertRollbackLines()

    def test_a_failed_up_with_the_container_gone_gives_the_rollback_lines(self):
        self.docker.exits["up"] = 1
        self.docker.before["up"] = lambda: setattr(self.docker, "container", None)
        self.assertEqual(self.upgrade(), 2)
        self.assertRollbackLines()

    def test_when_the_container_cannot_be_asked_both_ways_are_given_start_first(self):
        self.docker.exits["up"] = 1
        self.docker.before["up"] = lambda: setattr(self.docker, "inspect_broken", True)
        self.assertEqual(self.upgrade(), 2)
        block = self.assertFailureBlock("已經做好、檢查過")
        self.assertIn("查不到", block)
        self.assertIn("docker inspect --format '{{.Image}}' hermes", block)
        self.assertIn(OLD_IMAGE, block)
        self.assertLess(block.index("docker compose start hermes"), block.index("failed-data"))
        warning = self.plain_up_warnings(block)
        self.assertEqual(len(warning), 1)
        self.assertLess(block.index("docker compose start hermes"), block.index(warning[0]))
        self.assertLess(block.index(warning[0]), block.index("印出別的"), "那一句跟著「容器還是舊的」那條路講")

    def test_a_container_that_is_not_the_old_one_before_the_backup_is_done_gets_no_rollback_file_to_follow(self):
        self.docker.exits["stop"] = 1
        self.docker.before["stop"] = lambda: setattr(self.docker, "container", None)
        self.assertEqual(self.upgrade(), 2)
        block = self.assertFailureBlock("還沒做完，不能拿來退回")
        self.assertNotIn("ROLLBACK.txt", block, "沒有檢查過的備份就沒有 ROLLBACK.txt 可以照")
        self.assertNotIn("failed-data", block)
        self.assertIn(f"docker tag {OLD_TAG} nousresearch/hermes-agent:stable", block)
        self.assertIn("docker compose up -d --no-deps hermes", block)

    def interrupt_during_pack(self, how) -> None:
        self.docker.before["pack"] = how
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack"])
        self.assertIn("中斷", self.text)
        self.assertStartLine("還沒做完，不能拿來退回")
        self.assertFalse((self.folder / "ROLLBACK.txt").exists())
        self.assertFalse((self.folder / "hermes.tar.gz").exists())

    def test_ctrl_c_during_the_backup_ends_with_the_next_step(self):
        def ctrl_c():
            raise KeyboardInterrupt
        self.interrupt_during_pack(ctrl_c)

    def test_ctrl_c_during_the_backup_still_puts_the_umask_back(self):
        """中斷是另一個出口：例外從半路跳出來，不是照常回來。"""
        def ctrl_c():
            raise KeyboardInterrupt
        self.interrupt_during_pack(ctrl_c)
        self.assertEqual(oct(os.umask(0o022)), "0o22", "中斷了也把 umask 放回去")

    def signal_during_pack(self, number) -> None:
        leaked = []

        def mine(signum, frame):
            leaked.append(signum)
        previous = signal.signal(number, mine)
        self.addCleanup(signal.signal, number, previous)
        self.interrupt_during_pack(lambda: os.kill(os.getpid(), number))
        self.assertEqual(leaked, [], "腳本自己接住了，沒有漏給原本的處理方式")
        self.assertIs(signal.getsignal(number), mine, "離開那一段之後把原本的處理方式放回去")

    def test_being_told_to_terminate_during_the_backup_ends_with_the_next_step(self):
        self.signal_during_pack(signal.SIGTERM)

    def test_a_lost_terminal_during_the_backup_ends_with_the_next_step(self):
        self.signal_during_pack(signal.SIGHUP)

    def test_ctrl_c_while_waiting_for_the_new_version_ends_with_the_rollback_lines(self):
        def ctrl_c(seconds):
            raise KeyboardInterrupt
        self.cfg.sleep = ctrl_c
        self.assertEqual(self.upgrade(), 2)
        self.assertIn("中斷", self.text)
        self.assertRollbackLines()

    def signal_while_the_next_step_is_told(self, number, at: str, then=None) -> None:
        """Hermes 停下之後，正在講下一步時又來一個訊號：那幾行照樣講完，結束碼照樣是 2。"""
        leaked = []
        previous = signal.signal(number, lambda signum, frame: leaked.append(signum))
        self.addCleanup(signal.signal, number, previous)

        def arm():
            # 從這裡起第一次問容器，就是沒做完那一段在問它用哪個映像
            self.docker.before["inspect"] = lambda: os.kill(os.getpid(), number)
            if then:
                then()
        self.docker.before[at] = arm
        try:
            code = self.upgrade()
        except KeyboardInterrupt:
            self.fail(f"講到一半被打斷，下一步沒講完：{self.lines}")
        self.assertEqual(code, 2)
        self.assertEqual(leaked, [])
        self.assertStartLine("還沒做完，不能拿來退回")

    def test_a_signal_while_the_next_step_is_told_does_not_cut_it_off(self):
        self.docker.exits["stop"] = 1
        self.signal_while_the_next_step_is_told(signal.SIGTERM, "stop")

    def test_a_second_ctrl_c_does_not_cut_off_the_next_step(self):
        def ctrl_c():
            raise KeyboardInterrupt
        self.signal_while_the_next_step_is_told(signal.SIGINT, "pack", ctrl_c)
        self.assertIn("中斷", self.text)

    def test_signals_are_left_alone_until_hermes_is_about_to_be_stopped(self):
        handlers = {}
        self.docker.before["pull"] = lambda: handlers.update(pull=signal.getsignal(signal.SIGTERM))
        self.docker.before["stop"] = lambda: handlers.update(stop=signal.getsignal(signal.SIGTERM))
        before = signal.getsignal(signal.SIGTERM)
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertIs(handlers["pull"], before)
        self.assertIsNot(handlers["stop"], before)
        self.assertIs(signal.getsignal(signal.SIGTERM), before)

    def test_an_error_of_the_scripts_own_after_the_stop_still_ends_with_the_next_step(self):
        self.docker.before["verify"] = lambda: (self.folder / "ROLLBACK.txt").mkdir()   # 讓寫檔那一步出錯
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.actions(), ["pull", "tag", "stop", "pack", "verify"])
        self.assertIn("出錯", self.text)
        block = self.assertFailureBlock("已經做好、檢查過")
        self.assertIn("docker compose start hermes", block)

    def test_an_error_that_is_not_about_files_after_the_stop_ends_the_same_way(self):
        def broken():
            raise RuntimeError("意料之外")
        self.docker.before["up"] = broken
        self.assertEqual(self.upgrade(), 2)
        self.assertIn("出錯", self.text)
        self.assertStartLine("已經做好、檢查過")

    def test_the_next_step_reaches_the_folder_even_when_the_screen_is_gone(self):
        def gone(text):
            raise OSError(5, "Input/output error")
        self.docker.exits["stop"] = 1
        self.docker.before["stop"] = lambda: setattr(self.cfg, "out", gone)
        self.assertEqual(hu.upgrade(self.cfg), 2)
        note = (self.folder / "UPGRADE-FAILED.txt").read_text(encoding="utf-8")
        self.assertIn("docker compose start hermes", note)

    def test_a_container_that_keeps_restarting_never_counts_as_up(self):
        self.docker.before["up"] = lambda: setattr(self.docker, "states", (f"true {n}" for n in itertools.count(1)))
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(set(self.sleeps), {5})
        self.assertEqual(sum(self.sleeps), 180, "等滿 3 分鐘（假的睡覺）才放棄")
        self.assertIn("3 分鐘內沒起來", self.text)
        self.assertIn("docker logs --tail 50 hermes", self.text)
        self.assertLess(self.text.index("沒起來"), self.text.index("升級沒做完"))
        self.assertRollbackLines()

    def test_one_running_poll_is_not_enough_two_stable_ones_and_a_version_are(self):
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertEqual(self.sleeps, [5], "第一次看到在跑不算，隔 5 秒再看一次")

    def test_a_poll_that_is_not_running_starts_the_count_again(self):
        self.docker.before["up"] = lambda: setattr(self.docker, "states", iter(
            ["true 0", "false 0", "true 0", "true 1", "true 1"] + ["true 1"] * 99))
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertEqual(self.sleeps, [5, 5, 5, 5])

    def test_a_container_that_stays_up_without_answering_never_counts_as_up(self):
        self.docker.versions[NEW_IMAGE] = ""
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(sum(self.sleeps), 180)
        self.assertIn("沒起來", self.text)
        self.assertRollbackLines()

    def test_the_wait_is_as_long_as_the_configuration_says(self):
        self.cfg.start_wait_seconds = 20
        self.docker.versions[NEW_IMAGE] = ""
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(sum(self.sleeps), 20)
        self.assertIn("20 秒內沒起來", self.text)

    def test_a_container_that_comes_up_on_the_old_image_is_not_called_upgraded(self):
        self.docker.before["up"] = lambda: setattr(self.docker, "local", OLD_IMAGE)    # 起來的還是原本那個映像
        self.assertEqual(self.upgrade(), 2)
        self.assertEqual(self.docker.container, OLD_IMAGE)
        self.assertIn("沒有換成新版", self.text)
        self.assertNotIn("新：Hermes", self.text, "沒換成就不印做完的那幾行")
        self.assertStartLine("已經做好、檢查過")

    def test_a_new_container_whose_image_cannot_be_read_is_not_given_an_image_it_was_not_seen_with(self):
        self.docker.before["up"] = lambda: setattr(self.docker, "image_unreadable", True)
        self.assertEqual(self.upgrade(), 0, self.text)
        new = self.line_with("新：Hermes")
        self.assertIn("0.23.5", new)
        self.assertIn("讀不到", new)
        self.assertIn(NEW_IMAGE, new, "剛拉的是哪個還是講")

    def test_a_changed_owner_of_the_data_folder_is_pointed_out(self):
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertNotIn("擁有者", self.text, "沒變就不提")
        self.docker.container, self.docker.local = OLD_IMAGE, OLD_IMAGE
        self.cfg.now = lambda: NOW.replace(second=31)
        self.owners = [(1000, 1000), (10000, 10000)]
        self.assertEqual(self.upgrade(), 0, self.text)
        line = self.line_with("擁有者")
        self.assertIn("10000:10000", line)
        self.assertIn(f"sudo chown -R 1000:1000 {self.data}", line)

    def test_the_last_lines_say_where_the_backup_is_what_it_holds_and_what_to_do_next(self):
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertIn("舊：Hermes", self.text)
        last = self.text[self.text.index("舊：Hermes"):]
        lines = last.splitlines()
        self.assertIn("0.22.5", lines[0])
        self.assertIn(OLD_IMAGE, lines[0])
        self.assertIn(OLD_TAG, lines[0])
        self.assertIn("0.23.5", lines[1])
        self.assertIn(NEW_IMAGE, lines[1])
        self.assertNotIn("讀不到", lines[1])
        backup = self.line_with("備份：")
        self.assertIn(str(self.folder / "hermes.tar.gz"), backup)
        self.assertIn("金鑰", backup)
        self.assertIn("還沒刪的對話", backup)
        delete = self.line_with("7 天內）刪掉")
        self.assertIn(str(self.folder), delete)
        self.assertIn(f"docker rmi {OLD_TAG}", delete)
        self.assertTrue(any("docker image prune -a" in line and "不要" in line for line in lines))
        self.assertIn(f"照 {self.folder / 'ROLLBACK.txt'}", last)
        for line in (self.folder / "ROLLBACK.txt").read_text(encoding="utf-8").splitlines():
            self.assertIn(f"    {line}", lines, "退回的那幾行整段印出來")
        self.assertNoPlainUpWarning()
        after = lines[-len(hu.after_lines(self.cfg)):]
        self.assertIn("自己看", after[0])
        items: list[str] = []
        for line in after[1:]:
            if re.match(r"  \d\. ", line):
                items.append(line)
            else:
                items[-1] += "\n" + line
        chat_log = str(self.data / "profiles" / "chat" / "logs" / "agent.log")
        self.assertEqual(len(items), 4, items)
        for item, words in zip(items, (("docker logs hermes --since 5m", "錯誤", "遷移"),
                                       ("機器人狀態", "全部重測", "「Claude API」", "綠"),
                                       ("乾爹串", "查資料", "docker logs discord-bot",
                                        "grep -E '少了授權給這件的工具|請求又帶了'", "後面沒有它的「又帶了」",
                                        "沒印東西不算沒事", "工具=[…]", "不能拿來判斷", chat_log, "mcp__"),
                                       ("私訊", "認不出是哪件工作"))):
            for word in words:
                self.assertIn(word, item)

    def test_the_closing_lines_are_the_same_whatever_happened_to_the_version_and_name_this_service(self):
        self.assertEqual(self.upgrade(), 0, self.text)
        closing = len(hu.after_lines(self.cfg))
        self.assertEqual(hu.after_lines(self.cfg), self.lines[-closing:])
        self.docker.container, self.docker.local = OLD_IMAGE, OLD_IMAGE
        self.cfg.now = lambda: NOW.replace(second=31)
        self.docker.versions[NEW_IMAGE] = "0.22.5"
        self.assertEqual(self.upgrade(), 0, self.text)
        self.assertEqual(hu.after_lines(self.cfg), self.lines[-closing:], "版本號沒變、只換映像也一樣要看")
        self.assertIn("docker logs agent --since 5m", "\n".join(hu.after_lines(dataclasses.replace(self.cfg, service="agent"))),
                      "看 log 的指令寫的是這個部署的服務名稱")


class RollbackTests(TreeCase):
    """退回的指令：寫的是這一次的資料夾、標籤、擁有者與舊版本，照著做能原地還原。

    照著做的那一項用 sh 真的跑 docker 以外的那幾行（搬檔、解壓），在暫存目錄裡比對前後。
    """

    def test_the_lines_name_this_run_and_this_deployment(self):
        lines = hu.rollback_lines(self.cfg, STAMP, "0.22.5", (1000, 1000))
        commands = [line for line in lines if not line.startswith("#")]
        self.assertEqual(commands, [
            f"cd {self.repo}",
            "docker compose stop -t 30 hermes",
            f"mkdir data/hermes-upgrade/{STAMP}/failed-data",
            f"find data/hermes -mindepth 1 -maxdepth 1 -exec mv -t data/hermes-upgrade/{STAMP}/failed-data {{}} +",
            f"tar -C data -xpzf data/hermes-upgrade/{STAMP}/hermes.tar.gz",
            f"docker tag {OLD_TAG} nousresearch/hermes-agent:stable",
            "docker compose up -d --no-deps hermes",
        ])
        notes = "\n".join(line for line in lines if line.startswith("#"))
        for word in ("0.22.5", STAMP, "sudo chown -R 1000:1000 data/hermes", "資料夾本身要留著", "只做一次", "金鑰", "7 天內",
                     f"docker rmi {OLD_TAG}"):
            self.assertIn(word, notes)
        self.assertNotIn("None", "\n".join(hu.rollback_lines(self.cfg, STAMP, "", (1000, 1000))))

    def test_the_file_an_upgrade_writes_names_that_run(self):
        self.owners = [(1234, 5678)]
        self.assertEqual(self.upgrade(), 0, self.text)
        text = (self.folder / "ROLLBACK.txt").read_text(encoding="utf-8")
        for word in ("sudo chown -R 1234:5678 data/hermes", "Hermes 0.22.5", STAMP, f"docker tag {OLD_TAG} "):
            self.assertIn(word, text)

    def test_a_deployment_with_another_service_name_rolls_back_that_service(self):
        """預設的服務名稱就叫 hermes，退回指令把它寫死也看不出來：換一個名稱才驗得到。"""
        self.cfg.service = "agent"
        docker = self.docker

        def as_hermes(args, **options):
            # 假的 docker 只認 hermes：服務與容器名稱換回去再交給它
            return docker(["hermes" if arg == "agent" else arg for arg in args], **options)
        self.cfg.run = as_hermes
        self.assertEqual(self.upgrade(), 0, self.text)
        # 只比對 compose 那兩行：路徑 data/hermes 裡也有 hermes
        wanted = ["docker compose stop -t 30 agent", "docker compose up -d --no-deps agent"]
        written = (self.folder / "ROLLBACK.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual([line for line in written if line.startswith("docker compose")], wanted)
        shown = self.text[self.text.index("要退回舊版"):].splitlines()
        self.assertEqual([line.strip() for line in shown if line.startswith("    docker compose")], wanted,
                         "畫面上印的退回指令也是這個服務")

    def test_following_the_lines_restores_the_data_in_place(self):
        before = snapshot(self.data)
        inode = self.data.stat().st_ino
        self.assertEqual(self.upgrade(), 0, self.text)
        # 新版開過之後：資料庫被改寫、權限變了、多了檔案
        (self.data / "state.db").write_text("新版改寫過的資料庫", encoding="utf-8")
        (self.data / ".env").chmod(0o644)
        (self.data / "profiles" / "chat" / "new-in-this-version.json").write_text("{}")
        (self.data / ".hidden-new").write_text("x")
        lines = (self.folder / "ROLLBACK.txt").read_text(encoding="utf-8").splitlines()
        script = "\n".join(line for line in lines if not line.startswith(("#", "docker ")))
        done = subprocess.run(["sh", "-ec", script], cwd=self.base, capture_output=True, timeout=60, check=False)
        self.assertEqual(done.returncode, 0, done.stderr.decode())
        self.assertEqual(self.data.stat().st_ino, inode, "data/hermes 還是同一個資料夾：bot 掛著的就是它")
        after = snapshot(self.data)
        socket_name = "gateway.sock"                # 壓縮檔不收 socket：Hermes 啟動時自己再建
        self.assertEqual(after, {name: entry for name, entry in before.items() if name != socket_name},
                         "內容與每個檔的權限回到升級前")
        failed = self.folder / "failed-data"
        self.assertEqual((failed / "state.db").read_text(encoding="utf-8"), "新版改寫過的資料庫")
        for name in (".hidden-new", "profiles/chat/new-in-this-version.json", socket_name):
            self.assertTrue(os.path.lexists(failed / name), f"新版留下的 {name} 搬進備份資料夾、沒有刪")


class EntryTests(TreeCase):
    """入口：命令列怎麼下、打錯回什麼、真的設定指到這個 repo、只用標準庫。"""

    def test_the_real_configuration_points_at_this_repository(self):
        cfg = hu.Config.for_repo(hu.REPO_ROOT)
        self.assertEqual(hu.REPO_ROOT, _SCRIPT.parents[1])
        self.assertTrue((hu.REPO_ROOT / "docker-compose.yaml").is_file(), "往上數到的是 repo 的根目錄")
        self.assertEqual(cfg.data_dir, hu.REPO_ROOT / "data" / "hermes")
        self.assertEqual(cfg.backup_root, hu.REPO_ROOT / "data" / "hermes-upgrade")
        self.assertNotIn(cfg.daily_backups, cfg.backup_root.parents, "裡面有金鑰：不放進每日備份的資料夾")
        self.assertEqual((cfg.min_free_gb, cfg.stop_seconds, cfg.start_wait_seconds), (15, 30, 180))
        self.assertEqual(cfg.now().utcoffset(), timedelta(hours=8), "資料夾與標籤的時間是台北時間")

    def test_the_file_runs_by_itself_from_any_folder(self):
        usage = "hermes_upgrade.py upgrade [--force] [--dry-run]"
        for argv, code, word in ((["--help"], 0, "upgrade"), (["--help"], 0, "test"), (["upgrade", "--help"], 0, "--dry-run"),
                                 (["chek"], 1, "chek"), (["chek"], 1, usage), (["chek"], 1, "hermes_upgrade.py test"),
                                 (["check", "--force"], 1, usage), (["upgrade", "--forse"], 1, usage),
                                 (["test", "--force"], 1, usage)):
            with self.subTest(argv=argv):
                done = subprocess.run([sys.executable, str(_SCRIPT), *argv], cwd=self.base, capture_output=True,
                                      timeout=60, check=False)
                self.assertEqual(done.returncode, code, done.stderr.decode())
                self.assertIn(word, (done.stdout + done.stderr).decode())

    def test_only_the_standard_library_is_imported(self):
        import ast
        tree = ast.parse(_SCRIPT.read_text(encoding="utf-8"))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                names.add(node.module.split(".")[0])
        self.assertLessEqual(names, set(sys.stdlib_module_names), "主機的 python 沒有專案的套件")

    def test_upgrade_options_reach_the_upgrade(self):
        self.assertEqual(hu.main(["upgrade", "--dry-run"], config=self.cfg), 0)
        self.assertEqual(self.docker.actions(CHANGING), [])
        self.docker.busy = (0, "每日維護（04:00～07:30）\n")
        self.assertEqual(hu.main(["upgrade", "--dry-run"], config=self.cfg), 1)
        self.assertEqual(hu.main(["upgrade", "--dry-run", "--force"], config=self.cfg), 0)
        self.assertEqual(hu.main(["upgrade", "--force"], config=self.cfg), 0)
        self.assertIn("up", self.docker.actions())

    def test_a_mistyped_command_never_exits_with_the_code_for_a_broken_upgrade(self):
        for argv in ([], ["upgrde"], ["upgrade", "--forse"], ["check", "--force"], ["test", "x"]):
            with self.subTest(argv=argv), open(os.devnull, "w") as quiet:
                stderr, sys.stderr = sys.stderr, quiet
                try:
                    with self.assertRaises(SystemExit) as raised:
                        hu.main(argv, config=self.cfg)
                finally:
                    sys.stderr = stderr
                self.assertEqual(raised.exception.code, 1)
        self.assertEqual(self.docker.calls, [])
        self.assertEqual(self.own_calls, [], "打錯指令連測試都不跑")


class OwnTestsTests(TreeCase):
    """升級指令開頭先跑自己的測試：`Config.self_test` 換成假的，看它在 docker 指令之前跑、沒過時擋下什麼。

    腳本是在容器重啟、不齊全時用的，動 Hermes 之前先確認它自己與跟 bot 的約定都還對。
    """

    COMMANDS = (["check"], ["upgrade"], ["upgrade", "--dry-run"], ["upgrade", "--force"],
                ["upgrade", "--force", "--dry-run"])

    def main(self, argv) -> int:
        self.lines.clear()
        self.docker.calls.clear()
        self.own_calls.clear()
        code = hu.main(argv, config=self.cfg)
        self.text = "\n".join(self.lines)
        return code

    def test_the_own_tests_run_first_and_say_how_many_and_how_long(self):
        for argv in self.COMMANDS:
            with self.subTest(argv=argv):
                self.assertEqual(self.main(argv), 0, self.text)
                self.assertEqual(self.own_calls, [0], "只跑一次，而且在任何 docker 指令之前")
                self.assertIn("自己的測試過了：95 個，花了 2.5 秒。", self.lines[:2])
                self.assertTrue(self.docker.calls, "過了就往下做")

    def test_skipped_tests_are_listed_with_the_reason(self):
        self.own_result = hu.SelfTest(ran=95, seconds=2.5, skipped=(("t.BotContractTests.test_x", "discord-bot 現在是 starting"),))
        self.assertEqual(self.main(["check"]), 0, self.text)
        self.assertIn("自己的測試過了：94 個，花了 2.5 秒，略過 1 個：", self.text)
        self.assertIn("t.BotContractTests.test_x（discord-bot 現在是 starting）", self.text)

    def assertStoppedByOwnTests(self, argv):
        self.assertEqual(self.main(argv), 1, self.text)
        self.assertEqual(self.docker.calls, [], "一個 docker 指令都不跑，連查詢也不跑")
        self.assertIn("腳本自己的測試沒過，什麼都沒動", self.text)
        self.assertIn(str(hu.OWN_TESTS), self.text, "說去哪裡看細節")
        self.assertNotIn("檢查通過", self.text)
        self.assertNotIn("會執行", self.text)
        if "--force" in argv:
            self.assertIn("--force 也跳不過", self.text)
        self.assertFalse(self.cfg.backup_root.exists())

    def test_failing_own_tests_stop_everything_even_with_force(self):
        self.own_result = hu.SelfTest(ran=95, seconds=2.5, failed=("test_hermes_upgrade.CheckTests.test_x",
                                                                   "test_hermes_upgrade.UpgradeTests.test_y"))
        for argv in self.COMMANDS:
            with self.subTest(argv=argv):
                self.assertStoppedByOwnTests(argv)
                self.assertIn("2 個沒過（共 95 個）", self.text)
                self.assertIn("    test_hermes_upgrade.CheckTests.test_x", self.lines)
                self.assertIn("    test_hermes_upgrade.UpgradeTests.test_y", self.lines)

    def test_own_tests_that_did_not_run_stop_everything_even_with_force(self):
        for result in (hu.SelfTest(trouble="找不到 /x/test_hermes_upgrade.py"), hu.SelfTest(ran=0)):
            self.own_result = result
            for argv in self.COMMANDS:
                with self.subTest(result=result, argv=argv):
                    self.assertStoppedByOwnTests(argv)
        self.own_result = hu.SelfTest(trouble="找不到 /x/test_hermes_upgrade.py")
        self.main(["upgrade"])
        self.assertIn("找不到 /x/test_hermes_upgrade.py", self.text)

    def test_a_long_list_of_failures_is_cut_short(self):
        self.own_result = hu.SelfTest(ran=95, failed=tuple(f"t.C.test_{n}" for n in range(30)))
        self.assertEqual(self.main(["check"]), 1)
        self.assertIn("    t.C.test_19", self.lines)
        self.assertNotIn("    t.C.test_20", self.lines)
        self.assertIn("    …還有 10 個", self.lines)

    def test_the_test_command_only_runs_the_tests(self):
        self.assertEqual(self.main(["test"]), 0)
        self.assertEqual(self.own_calls, [0])
        self.assertEqual(self.docker.calls, [])
        self.assertIn("自己的測試過了", self.text)
        self.own_result = hu.SelfTest(ran=95, failed=("t.C.test_x",))
        self.assertEqual(self.main(["test"]), 1)
        self.assertEqual(self.docker.calls, [])
        self.assertIn("    t.C.test_x", self.lines)

    def test_ctrl_c_during_the_own_tests_touches_nothing(self):
        def ctrl_c():
            raise KeyboardInterrupt
        self.cfg.self_test = ctrl_c
        for argv, said in ((["upgrade"], "還沒動到 Hermes"), (["upgrade", "--dry-run"], "還沒動到 Hermes"),
                           (["check"], "什麼都沒動"), (["test"], "什麼都沒動")):
            with self.subTest(argv=argv):
                try:
                    code = self.main(argv)
                except KeyboardInterrupt:
                    self.fail("Ctrl-C 直接變成一段堆疊，沒講有沒有動到東西")
                self.assertEqual(code, 1)
                self.assertIn("中斷", self.text)
                self.assertIn(said, self.text)
                self.assertEqual(self.docker.calls, [])

    def test_ctrl_c_during_the_checks_touches_nothing(self):
        def ctrl_c():
            raise KeyboardInterrupt
        self.docker.before = {"busy": ctrl_c}
        try:
            code = self.main(["check"])
        except KeyboardInterrupt:
            self.fail("Ctrl-C 直接變成一段堆疊，沒講有沒有動到東西")
        self.assertEqual(code, 1)
        self.assertIn("中斷了，什麼都沒動", self.text)
        self.assertEqual(self.docker.actions(CHANGING), [])

    def test_only_for_repo_hands_out_the_real_runner(self):
        self.assertIs(hu.Config.for_repo(self.repo).self_test, hu.run_own_tests)
        bare = hu.Config(repo=self.repo, data_dir=self.data, backup_root=self.cfg.backup_root,
                         daily_backups=self.cfg.daily_backups, run=self.docker, out=self.lines.append)
        self.assertFalse(bare.self_test().ok)
        self.lines.clear()
        self.assertEqual(hu.main(["upgrade"], config=bare), 1, "直接建的 Config：寧可擋下，也不要沒跑測試就升")
        self.assertEqual(self.docker.calls, [])


class OwnTestRunnerTests(unittest.TestCase):
    """真的跑測試的那隻，跑的是這裡寫的小測試檔。"""

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp(prefix="hermes_upgrade_own_"))
        self.addCleanup(shutil.rmtree, self.folder, True)
        # 升級指令跑自己的測試時，這一份也在那個子行程裡：先拿掉它設的環境變數，這裡才叫得動真的那隻；
        # 不寫 __pycache__ 要靠 -B 自己做到，跑這份測試的人設了 PYTHONDONTWRITEBYTECODE 也一樣拿掉
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        os.environ.pop(hu.SELF_TEST_ENV, None)
        os.environ.pop("PYTHONDONTWRITEBYTECODE", None)

    def write(self, name: str, body: str) -> Path:
        path = self.folder / name
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path

    def test_a_passing_file_reports_what_ran_and_what_was_skipped(self):
        self.write("helper_for_sample.py", "VALUE = 1\n")
        tests = self.write("test_sample.py", f"""
            import os, sys, unittest
            import helper_for_sample

            class Sample(unittest.TestCase):
                def test_prints(self):
                    print("測試自己印的字")
                    sys.stdout.write("沒換行的字")
                    self.assertEqual(helper_for_sample.VALUE, 1)

                def test_same_python_and_marked(self):
                    self.assertEqual(sys.executable, {sys.executable!r})
                    self.assertEqual(os.environ.get({hu.SELF_TEST_ENV!r}), "1")

                @unittest.skip("這裡沒有 docker")
                def test_skipped(self):
                    pass
        """)
        report = hu.run_own_tests(tests, timeout=60)
        self.assertTrue(report.ok, report)
        self.assertEqual(report.ran, 3)
        self.assertEqual(report.skipped, (("test_sample.Sample.test_skipped", "這裡沒有 docker"),))
        self.assertGreater(report.seconds, 0)
        self.assertEqual(list(self.folder.rglob("__pycache__")), [], "不寫 __pycache__：check 與 --dry-run 不建任何檔")

    def test_failures_errors_and_unexpected_passes_are_named(self):
        tests = self.write("test_sample.py", """
            import unittest

            class Sample(unittest.TestCase):
                def test_fine(self):
                    pass

                def test_wrong(self):
                    self.assertEqual(1, 2)

                def test_broken(self):
                    raise RuntimeError("壞了")

                @unittest.expectedFailure
                def test_should_have_failed(self):
                    pass
        """)
        report = hu.run_own_tests(tests, timeout=60)
        self.assertFalse(report.ok)
        self.assertEqual(report.ran, 4)
        self.assertEqual(sorted(report.failed), ["test_sample.Sample.test_broken", "test_sample.Sample.test_should_have_failed",
                                                 "test_sample.Sample.test_wrong"])

    def test_a_file_that_cannot_be_imported_does_not_pass(self):
        tests = self.write("test_sample.py", "import no_such_module_for_this_test\n")
        report = hu.run_own_tests(tests, timeout=60)
        self.assertFalse(report.ok)
        self.assertTrue(report.failed)

    def test_what_did_not_run_is_trouble(self):
        missing = self.folder / "test_missing.py"
        self.assertIn(str(missing), hu.run_own_tests(missing, timeout=60).trouble)
        empty = self.write("test_empty.py", "import unittest\n")
        self.assertIn("一個測試都沒跑到", hu.run_own_tests(empty, timeout=60).trouble)
        dies = self.write("test_dies.py", "import os\nos._exit(3)\n")
        self.assertIn("讀不懂", hu.run_own_tests(dies, timeout=60).trouble)

    def test_a_run_that_takes_too_long_is_stopped(self):
        tests = self.write("test_sample.py", """
            import time, unittest

            class Sample(unittest.TestCase):
                def test_slow(self):
                    time.sleep(30)
        """)
        report = hu.run_own_tests(tests, timeout=1)
        self.assertIn("秒沒跑完", report.trouble)
        self.assertLess(report.seconds, 20)

    def test_called_again_inside_its_own_run_it_does_not_go_deeper(self):
        marker = self.folder / "ran"
        tests = self.write("test_sample.py", f"""
            import unittest
            from pathlib import Path

            class Sample(unittest.TestCase):
                def test_marks(self):
                    Path({str(marker)!r}).write_text("x")
        """)
        os.environ[hu.SELF_TEST_ENV] = "1"
        report = hu.run_own_tests(tests, timeout=60)
        self.assertFalse(report.ok)
        self.assertIn("換成假的", report.trouble)
        self.assertFalse(marker.exists(), "沒有再開子行程")


class RunCommandTests(unittest.TestCase):
    """真的跑一個小指令：時限到了會停、跑不起來不丟例外、輸出收得回來。"""

    def test_output_is_captured_and_a_failure_is_just_a_code(self):
        done = hu.run_command(["sh", "-c", "echo out; echo err >&2; exit 3"], timeout=20)
        self.assertEqual((done.code, done.out, done.err), (3, "out\n", "err\n"))

    def test_a_command_that_takes_too_long_is_stopped(self):
        self.assertEqual(hu.run_command(["sleep", "30"], timeout=0.05).code, hu.TIMED_OUT)

    def test_a_command_that_cannot_start_does_not_raise(self):
        self.assertEqual(hu.run_command(["no-such-command-for-this-test"], timeout=5).code, hu.NOT_RUN)

    def test_a_command_cannot_sit_waiting_for_the_keyboard(self):
        reader, writer = os.pipe()                  # 沒人寫、也不關的管子：當成沒人在打字的鍵盤
        keyboard = os.dup(0)
        os.dup2(reader, 0)
        try:
            done = hu.run_command(["cat"], timeout=3)
        finally:
            os.dup2(keyboard, 0)
            for fd in (keyboard, reader, writer):
                os.close(fd)
        self.assertEqual(done.code, 0, "指令要讀鍵盤時馬上讀到結尾，不會停在那裡等")

    def test_commands_run_in_the_folder_they_are_given(self):
        folder = Path(tempfile.mkdtemp(prefix="hermes_upgrade_cwd_"))
        self.addCleanup(shutil.rmtree, folder, True)
        self.assertEqual(hu.run_command(["pwd"], timeout=20, cwd=folder).out.strip(), str(folder.resolve()))


class DeploymentTests(unittest.TestCase):
    """腳本寫死的名字要跟 compose 檔一致；叫群主 grep 的那兩句要跟 bot 記的一致。"""

    def test_names_match_the_compose_file(self):
        text = (hu.REPO_ROOT / "docker-compose.yaml").read_text(encoding="utf-8")
        cfg = hu.Config.for_repo(hu.REPO_ROOT)
        for needed in (f"\n  {cfg.service}:\n    image: {cfg.image}:{cfg.tag}\n    container_name: {cfg.service}\n",
                       f"container_name: {cfg.bot}\n", f"container_name: {cfg.search}\n",
                       "source: ./data/hermes"):
            self.assertIn(needed, text)

    def test_the_bot_still_logs_the_phrases_the_closing_lines_grep_for(self):
        text = (hu.REPO_ROOT / "src" / "services" / "llm_proxy.py").read_text(encoding="utf-8")
        for phrase in (hu.CHAT_TOOL_GAP_LOG, hu.CHAT_TOOL_BACK_LOG):
            self.assertIn(phrase, text, "bot 改了這句，群主 grep 起來永遠是空的、會當成沒事")


#: bot 的 busy_hours 會印的時段名稱（時間照設定，所以只比對樣子）
KNOWN_WINDOW = re.compile(r"每日維護（\d\d:\d\d～\d\d:\d\d）|夜間工作（(晚上|早上)那輪 \d\d:\d\d～\d\d:\d\d）")


class BotContractTests(unittest.TestCase):
    """升級指令進 bot 容器問的兩件事，對著正在跑的 bot 真的問一次：bot 那邊的模組、函式、參數改了名，升級時只會當成問不到。

    只讀：用腳本自己組的指令（`busy_hours_command`、`version_command`）與它自己讀答案的寫法，不另外抄一份。
    docker 不能用、bot 不是 healthy、Hermes 沒在跑時略過；這時候 `check` 自己會擋下，不必在這裡算沒過。
    """

    def setUp(self):
        self.cfg = hu.Config.for_repo(hu.REPO_ROOT)

    def require(self, template: str, name: str, wanted: str, why: str) -> None:
        state = hu._ask(self.cfg, ["docker", "inspect", "--format", template, name])
        if state.code == hu.NOT_RUN:
            self.skipTest("這裡沒有 docker 指令")
        if state.code != 0:
            self.skipTest(f"docker 查不到 {name}（docker 不能用，或沒有這個容器）")
        if state.out.strip() != wanted:
            self.skipTest(f"{name} 現在是 {state.out.strip()[:40] or '（空的）'}，不是 {wanted}：{why}")

    def test_the_bot_answers_the_busy_hours_question(self):
        self.require("{{.State.Health.Status}}", self.cfg.bot, "healthy", "等 bot 好了再驗")
        answer = hu._ask(self.cfg, hu.busy_hours_command(self.cfg), hu.BOT_TIMEOUT_S)
        self.assertEqual(answer.code, 0, f"bot 那邊跑不起來：{answer.err[-500:]}")
        window = hu._last_line(answer.out)
        self.assertTrue(window == hu.FREE or KNOWN_WINDOW.fullmatch(window), f"印出來的不是 free 也不是時段名稱：{window!r}")

    def test_the_bot_reads_the_hermes_version(self):
        self.require("{{.State.Health.Status}}", self.cfg.bot, "healthy", "等 bot 好了再驗")
        self.require("{{.State.Running}}", self.cfg.service, "true", "Hermes 沒在跑就讀不到版本")
        answer = hu._ask(self.cfg, hu.version_command(self.cfg))
        self.assertEqual(answer.code, 0, f"bot 那邊讀不到 Hermes 的版本：{answer.err[-500:]}")
        self.assertRegex(hu._last_line(answer.out), f"^{hu.VERSION.pattern}$")
        self.assertEqual(hu.hermes_version(self.cfg), hu._last_line(answer.out))


if __name__ == "__main__":
    unittest.main()
