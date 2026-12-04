"""Hermes 升版：先檢查、拉新映像，停 Hermes 把整個 data/hermes 打包備份，再用新映像開起來；沒做完說下一步，做完印怎麼退回。

架構定位：主機上的維運腳本，不在容器裡跑、不屬於 bot 的分層。群主在主機上用系統的 python3 跑，只用標準庫、
  不 import 專案的模組（主機沒裝專案的套件）。它是容器在重啟、不齊全時用的，所以測試 `scripts/test/test_hermes_upgrade.py`
  也在主機跑、不靠容器。
  上層：群主手動執行，在哪個資料夾下指令都可以：
      python3 scripts/hermes_upgrade.py check
      python3 scripts/hermes_upgrade.py upgrade [--force] [--dry-run]
      python3 scripts/hermes_upgrade.py test
  下層：docker CLI（inspect、image ls、compose config／pull／stop／start／up、tag、進 bot 容器問兩件事）、tar；
  自己的測試（同一個 python 開的子行程）。
  時段不寫在這裡：問 bot 容器的 `sys_settings.time_settings.busy_hours`，跟 bot 自己看的是同一份設定。
  進 bot 容器問的那兩行是跟 bot 的約定：測試照 `busy_hours_command`、`version_command` 組的指令真的進去問一次。

介面：
- `main(argv=None, config=None) -> int`：照子指令跑，回 exit code。
- `own_tests(config) -> bool`：跑 `Config.self_test`、印結果（過了幾個、花多久、略過的與原因；沒過的測試名稱），回過了沒。
  `check`、`upgrade`（含 `--dry-run`）一開始先叫它；`test` 子指令只叫它。
- `run_own_tests(tests=OWN_TESTS, timeout=SELF_TEST_TIMEOUT_S) -> SelfTest`：真的那隻，`Config.for_repo` 給：用現在的
  python 開子行程跑測試檔（不寫 __pycache__）、有時限、輸出收起來，只取結果（`SelfTest.ok`、`failed`、`skipped`、`trouble`）。
- `check(config) -> list[Problem]`：只讀的檢查，回沒過的幾項（`Problem.forceable`：`--force` 跳不跳得過）。
- `notices(config) -> list[str]`：只提醒、不擋的事（compose 有還沒套用的變更、拉過還沒換上的映像、
  沒做完的那次升級的下一步寫在哪、之前升級留下可以刪的資料夾與映像標籤）；檢查沒過時也印。
- `run_check(config) -> int`：`check` 子指令；先跑自己的測試，再檢查、印結果，回 0（可以升）或 1。
- `upgrade(config, *, force, dry_run) -> int`：整個升級；路徑、跑指令、時鐘、睡覺、剩餘空間、擁有者都從 `Config` 拿，
  測試換成暫存目錄與假的。
- `rollback_lines(config, stamp, old_version, owner) -> list[str]`：退回的指令（只印出來、寫進 ROLLBACK.txt，腳本自己不跑）。
- `hermes_version(config) -> str`：從 bot 容器問 Hermes 現在的版本；讀不到回空字串。
- `after_lines(cfg) -> list[str]`：做完之後請群主自己看的那幾樣（腳本不替他看）。
- `Config.run(argv, *, timeout, cwd=None, show=False) -> Result(code, out, err)`：跑外部指令的那隻手，預設 `run_command`。
  換掉它的要守同一個約定：一定有時限；逾時回 124、跑不起來回 127，都不丟例外；`show` 時輸出直接上畫面、不收回來。
- exit code：0＝做完，或沒有東西要做；1＝還沒動到 Hermes 就停了；2＝Hermes 停下之後才失敗（畫面上有下一步）。
- 產出 `data/hermes-upgrade/<YYYYMMDD-HHMMSS>/`（只有自己讀得到）：`hermes.tar.gz`（整個 data/hermes）、`ROLLBACK.txt`；
  沒做完時多一份 `UPGRADE-FAILED.txt`（畫面上那幾行）。舊映像留成 `<映像>:before-<同一個時間>`。

規則：
- 順序：檢查 → 拉映像（Hermes 照常在跑）→ 映像沒變就結束 → 再檢查一次（容器也要還是一開始那個映像）→
  舊映像打標籤、建資料夾 → 停 Hermes → 打包、檢查壓縮檔 → 寫 ROLLBACK.txt → 起新版 → 等它站穩 →
  確認容器用的是新映像。停機只有停 Hermes 之後那一段。
- 一開始先跑自己的測試（含進 bot 容器真的問一次的約定測試）：沒過、找不到、沒跑完都停下、回 1，`--force` 也跳不過。
- 測試裡叫 `main`、`upgrade`、`run_check` 時，`Config.self_test` 一定換成假的；真的那隻在它開的子行程裡被叫到時
  直接回沒跑成（環境變數 `SELF_TEST_ENV`），不會一層層再跑下去。
- `check` 與 `--dry-run` 只查不改：不跑會改東西的指令、不建任何檔（自己的測試只在暫存目錄裡建檔、跑完清掉）；
  `--dry-run` 跑的查詢不超出 `check` 跑的那幾個。
- 每個外部指令都有時限。會上畫面的只有 docker 與 tar 自己印的進度與錯誤；查詢與進容器問話的輸出收起來，只取答案。
- data/hermes 只讀（tar -c）：不寫、不搬、不刪裡面任何東西。腳本不刪東西；退回的指令照著做一次也不刪
  （做第二次會蓋掉第一次搬開的，所以那幾行寫明只做一次）。
- 備份裡有 Hermes 的金鑰與當下還沒刪的對話：資料夾 700、檔 600，不放進每日備份的資料夾（那裡的約定是不含密鑰）。
- ROLLBACK.txt 在壓縮檔檢查過之後才寫：在那之前沒有東西可以退回。
- 查不到的不當成沒事：問不到時段、讀不到有沒有工作在跑，都停下（`--force` 才繼續）。

例外與決策：
- 先拉映像才停 Hermes：拉映像要一陣子，容器在重建之前一直用舊映像，拉失敗什麼都沒動。代價是拉好到換上之間，
  一般的 `docker compose up -d` 會直接換上新版、沒有備份：停在這段時間的每個出口都多講這一句。
- 起新版用 `--no-deps`：不讓 compose 去動 bot 與 search-mcp；它也不等這兩個，所以檢查先確認兩個都好。
- 退回時 data/hermes 這個資料夾本身要留著：bot 把它掛在容器裡，換掉資料夾 bot 會一直看著搬走的那個。
- 等新版起來時不讀 Hermes 自己的狀態檔：新版可能改欄位。看容器連兩次都在跑、重啟次數沒變，而且問得到版本才算。
- 備份沒做成、舊容器也開回來了，就不印「可能停著」那一段：Hermes 已經在跑，只講這次沒升。
- 新版起來之後讀不到容器用哪個映像，不算沒升成：版本已經問得到、Hermes 在跑；做完那幾行改說映像讀不到。
- 終端機斷線也當成中斷：畫面可能已經看不到，所以沒做完時同樣的幾行另外寫進備份資料夾。
- 停 Hermes 之前的 Ctrl-C 也接（拉映像要好幾分鐘，最常在這時候按）：只講還沒動到 Hermes、回 1，不丟一段堆疊。
  `check`、`test` 裡的 Ctrl-C 也一樣，只講什麼都沒動。
- 每次都先跑自己的測試：腳本是在容器重啟、不齊全時用的，動 Hermes 之前先確認它自己與跟 bot 的約定都還對；只用標準庫，
  幾秒跑完。約定測試在 bot 不是 healthy、Hermes 沒在跑時略過、不算沒過：那時候 `check` 自己會擋下。
- 直接建的 `Config`（沒經 `for_repo`）跑測試的那隻手一律回沒過：寧可擋下，也不要沒跑測試就升。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional, Union
from zoneinfo import ZoneInfo

#: 這個檔在 <repo>/scripts/，往上一層是 repo
REPO_ROOT = Path(__file__).resolve().parents[1]
TAIPEI = ZoneInfo("Asia/Taipei")
GB = 1024 ** 3

EXIT_OK = 0
#: 還沒動到 Hermes 就停了
EXIT_UNTOUCHED = 1
#: Hermes 停下之後才失敗
EXIT_BROKEN = 2

ARCHIVE = "hermes.tar.gz"
ROLLBACK = "ROLLBACK.txt"
FAILURE_NOTE = "UPGRADE-FAILED.txt"
#: 退回時把新版留下的資料搬進備份資料夾裡的這個子資料夾
FAILED_DATA = "failed-data"
#: 壓縮檔裡一定要有的檔：沒有它就不是完整的 Hermes 資料
MUST_HOLD = "state.db"
#: Hermes 自己寫的狀態檔與裡面「正在跑的工作」的計數欄位
STATE_FILE = "gateway_state.json"
JOBS_FIELD = "active_agents"

#: 問 bot 現在是不是（或 10 分鐘內就到）夜間工作或每日維護的時段；沒事印 free，不然印時段的名字
BUSY_HOURS_PY = "from sys_settings.time_settings import busy_hours; print(busy_hours(lead_seconds=600) or 'free')"
#: 從 bot 容器讀 Hermes 的版本（主機不在 Hermes 的網路裡）
VERSION_PY = ("import json,urllib.request as u; "
              "print(json.load(u.urlopen('http://hermes:8642/health', timeout=5)).get('version', ''))")
FREE = "free"
#: 版本號只收這個樣子：它會印在畫面與 ROLLBACK.txt 裡
VERSION = re.compile(r"[0-9A-Za-z.+_-]{1,40}")
#: 映像 id 只收這個樣子：它會放進 docker tag 的參數
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
HASH_LABEL = '{{index .Config.Labels "com.docker.compose.config-hash"}}'

#: 各指令最多等多久（秒）
QUERY_TIMEOUT_S = 30
BOT_TIMEOUT_S = 90
HASH_TIMEOUT_S = 60
PULL_TIMEOUT_S = 3600
TAG_TIMEOUT_S = 60
#: 停容器：除了給 Hermes 收尾的秒數，再多等這麼久
STOP_MARGIN_S = 90
START_TIMEOUT_S = 120
UP_TIMEOUT_S = 600
TAR_TIMEOUT_S = 1800
VERIFY_TIMEOUT_S = 600
#: 起新版之後每隔幾秒看一次
POLL_SECONDS = 5
#: 指令逾時、跑不起來時回的結束碼（跟 shell 的慣例一樣）
TIMED_OUT = 124
NOT_RUN = 127

#: 這支腳本自己的測試
OWN_TESTS = Path(__file__).resolve().parent / "test" / "test_hermes_upgrade.py"
#: 自己的測試最多跑多久（秒）：平常幾秒，含進 bot 容器問兩次
SELF_TEST_TIMEOUT_S = 300
#: 沒過的測試最多列幾個名字：一次壞一大片時，前幾個就看得出是哪裡
SHOW_FAILED = 20
#: 跑自己的測試的子行程設這個環境變數：在那裡面又叫到真的那隻，就是有測試忘了換成假的
SELF_TEST_ENV = "HERMES_UPGRADE_SELF_TEST"
#: 子行程裡跑測試檔、最後一行印結果（JSON）：測試自己印的字都在它前面，前面先換行，沒換行的字才不會黏上去
_SELF_TEST_PY = """\
import io, json, os, sys, unittest
folder, name = sys.argv[1], sys.argv[2]
os.environ[sys.argv[3]] = "1"
suite = unittest.defaultTestLoader.discover(folder, pattern=name, top_level_dir=folder)
result = unittest.TextTestRunner(stream=io.StringIO(), verbosity=0).run(suite)
failed = [test.id() for test, _ in result.failures + result.errors] + [test.id() for test in result.unexpectedSuccesses]
skipped = [[test.id(), str(reason)] for test, reason in result.skipped]
sys.stdout.write("\\n" + json.dumps({"ran": result.testsRun, "failed": failed, "skipped": skipped}) + "\\n")
"""


@dataclass(frozen=True)
class Result:
    code: int
    out: str = ""
    err: str = ""


@dataclass(frozen=True)
class SelfTest:
    """自己的測試跑完的結果。trouble 不是空字串＝沒跑成（找不到、逾時、結果讀不懂）。"""
    ran: int = 0
    seconds: float = 0.0
    #: 沒過的測試名稱（失敗、出錯、不該過卻過了）
    failed: tuple = ()
    #: (測試名稱, 略過的原因)
    skipped: tuple = ()
    trouble: str = ""

    @property
    def ok(self) -> bool:
        return not self.trouble and not self.failed and self.ran > 0


def _self_test_not_given() -> SelfTest:
    return SelfTest(trouble="沒有給跑測試的那隻手（Config 要經 Config.for_repo 建）")


@dataclass(frozen=True)
class Problem:
    """檢查沒過的一項。forceable：`--force` 跳不跳得過。"""
    text: str
    forceable: bool


Runner = Callable[..., Result]


def run_command(args: list[str], *, timeout: float, cwd: Optional[Path] = None, show: bool = False) -> Result:
    """跑一個外部指令，一定有時限。show：輸出直接上畫面（拉映像的進度、docker 與 tar 的錯誤）；不然收起來不印。
    逾時（行程砍掉）與跑不起來都只回結束碼，呼叫端一律當成失敗。"""
    stream = None if show else subprocess.PIPE
    try:
        done = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, stdout=stream, stderr=stream,
                              timeout=timeout, check=False)
    except subprocess.TimeoutExpired:
        return Result(TIMED_OUT)
    except OSError:
        return Result(NOT_RUN)
    return Result(done.returncode, _decode(done.stdout), _decode(done.stderr))


def _decode(raw: Optional[bytes]) -> str:
    return (raw or b"").decode("utf-8", "replace")


def _now_taipei() -> datetime:
    return datetime.now(TAIPEI)


def _free_bytes(path: Path) -> int:
    st = os.statvfs(path)
    return st.f_bavail * st.f_frsize


def _owner(path: Path) -> tuple[int, int]:
    st = os.stat(path)
    return st.st_uid, st.st_gid


def _say(text: str) -> None:
    print(text, flush=True)


@dataclass
class Config:
    repo: Path
    data_dir: Path
    #: 每次升級在這裡開一個時間命名的資料夾
    backup_root: Path
    #: 每日備份的資料夾：只拿來看每日備份是不是正在跑
    daily_backups: Path
    image: str = "nousresearch/hermes-agent"
    tag: str = "stable"
    #: compose 的服務名稱；容器也叫這個名字
    service: str = "hermes"
    bot: str = "discord-bot"
    search: str = "search-mcp"
    min_free_gb: int = 15
    stop_seconds: int = 30
    start_wait_seconds: int = 180
    run: Runner = run_command
    now: Callable[[], datetime] = _now_taipei
    sleep: Callable[[float], None] = time.sleep
    free_bytes: Callable[[Path], int] = _free_bytes
    owner: Callable[[Path], tuple] = _owner
    out: Callable[[str], None] = _say
    #: 跑這支腳本自己的測試；真的那隻（run_own_tests）由 for_repo 給，測試換成假的
    self_test: Callable[[], SelfTest] = _self_test_not_given

    @classmethod
    def for_repo(cls, repo: Path, **overrides) -> "Config":
        """repo 底下的固定位置；overrides 換掉其中幾項（測試用）。"""
        repo = Path(repo)
        data = repo / "data"
        values = dict(repo=repo, data_dir=data / "hermes", backup_root=data / "hermes-upgrade",
                      daily_backups=data / "backups", self_test=run_own_tests)
        values.update(overrides)
        return cls(**values)


@dataclass
class _Run:
    """這一次升級的名字與走到哪。"""
    stamp: str
    folder: Path
    old_image: str
    old_version: str
    owner: tuple
    #: 這次拉下來的映像
    new_image: str = ""
    #: 新版起來之後，讀到容器用的就是它；讀不到時做完那幾行不說容器用哪個映像
    swapped: bool = False
    rollback: list = field(default_factory=list)
    archive_ok: bool = False
    rollback_written: bool = False
    new_version: str = ""
    #: 備份沒做成、舊容器已經開回來：Hermes 在跑，不用印「可能停著」那一段
    restored: bool = False


# ---------- 指令 ----------

def _ask(cfg: Config, args: list[str], timeout: float = QUERY_TIMEOUT_S) -> Result:
    """只查不改的指令：輸出收起來。compose 要在 repo 底下才找得到設定檔，所以一律在那裡跑。"""
    return cfg.run(args, timeout=timeout, cwd=cfg.repo)


def _do(cfg: Config, args: list[str], timeout: float) -> Result:
    """會改東西的指令：進度與錯誤直接上畫面。"""
    return cfg.run(args, timeout=timeout, cwd=cfg.repo, show=True)


def _inspect(template: str, name: str) -> list[str]:
    return ["docker", "inspect", "--format", template, name]


def busy_hours_command(cfg: Config) -> list[str]:
    return ["docker", "exec", "-w", "/app", cfg.bot, "python", "-c", BUSY_HOURS_PY]


def version_command(cfg: Config) -> list[str]:
    return ["docker", "exec", cfg.bot, "python", "-c", VERSION_PY]


def _pull(cfg: Config) -> list[str]:
    return ["docker", "compose", "pull", cfg.service]


def _tag(cfg: Config, run: _Run) -> list[str]:
    return ["docker", "tag", run.old_image, _old_tag(cfg, run.stamp)]


def _stop(cfg: Config) -> list[str]:
    return ["docker", "compose", "stop", "-t", str(cfg.stop_seconds), cfg.service]


def _start(cfg: Config) -> list[str]:
    return ["docker", "compose", "start", cfg.service]


def _up(cfg: Config) -> list[str]:
    return ["docker", "compose", "up", "-d", "--no-deps", cfg.service]


def _pack(cfg: Config, part: Path) -> list[str]:
    # socket 這類不是檔案的東西 tar 會略過、照樣回 0；那一行警告不用印
    return ["tar", "-C", str(cfg.data_dir.parent), "--warning=no-file-ignored", "-cpzf", str(part), cfg.data_dir.name]


def _verify(cfg: Config, part: Path) -> list[str]:
    return ["tar", "-tzf", str(part), f"{cfg.data_dir.name}/{MUST_HOLD}"]


def _old_tag(cfg: Config, stamp: str) -> str:
    return f"{cfg.image}:before-{stamp}"


def _no_plain_up(cfg: Config) -> str:
    """新映像拉好、容器還是舊的這段時間要多講的一句：compose 看到映像不一樣就重建容器，那條路沒有備份。"""
    return (f"升級做完之前不要跑不指定服務的 docker compose up -d（或 up -d {cfg.service}）："
            "它會直接把 Hermes 換成新映像，不會先備份。")


def _last_line(text: str) -> str:
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""


def _image_id(result: Result) -> str:
    """查詢回的映像 id；查不到或不像 id 回空字串。"""
    value = result.out.strip()
    return value if result.code == 0 and IMAGE_ID.fullmatch(value) else ""


def hermes_version(cfg: Config) -> str:
    """Hermes 現在的版本；讀不到回空字串。"""
    answer = _ask(cfg, version_command(cfg))
    value = _last_line(answer.out)
    return value if answer.code == 0 and VERSION.fullmatch(value) else ""


# ---------- 自己的測試 ----------

def run_own_tests(tests: Path = OWN_TESTS, timeout: float = SELF_TEST_TIMEOUT_S) -> SelfTest:
    """用現在的 python 開子行程跑測試檔（-B：不寫 __pycache__）、有時限、輸出收起來，只取最後一行的結果。"""
    if os.environ.get(SELF_TEST_ENV):
        return SelfTest(trouble="在自己的測試裡又叫到真的跑測試那隻：那個測試要把 Config.self_test 換成假的")
    if not tests.is_file():
        return SelfTest(trouble=f"找不到 {tests}")
    started = time.monotonic()
    done = run_command([sys.executable, "-B", "-c", _SELF_TEST_PY, str(tests.parent), tests.name, SELF_TEST_ENV],
                       timeout=timeout, cwd=tests.parent)
    seconds = time.monotonic() - started
    if done.code == TIMED_OUT:
        return SelfTest(seconds=seconds, trouble=f"超過 {timeout:.0f} 秒沒跑完")
    if done.code == NOT_RUN:
        return SelfTest(trouble=f"{sys.executable} 跑不起來")
    report = _self_test_report(_last_line(done.out))
    if report is None:
        return SelfTest(seconds=seconds, trouble=f"結果讀不懂（結束碼 {done.code}）")
    ran, failed, skipped = report
    if ran == 0:
        return SelfTest(seconds=seconds, trouble="一個測試都沒跑到")
    return SelfTest(ran=ran, seconds=seconds, failed=failed, skipped=skipped)


def _self_test_report(line: str) -> Optional[tuple]:
    """子行程最後一行印的結果：(跑了幾個, 沒過的名稱, (名稱, 略過的原因))；不是那個樣子回 None。"""
    try:
        data = json.loads(line)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    ran, failed, skipped = data.get("ran"), data.get("failed"), data.get("skipped")
    if type(ran) is not int or not isinstance(failed, list) or not isinstance(skipped, list):
        return None
    if not all(isinstance(name, str) for name in failed):
        return None
    if not all(isinstance(pair, list) and len(pair) == 2 and all(isinstance(x, str) for x in pair) for pair in skipped):
        return None
    return ran, tuple(failed), tuple(tuple(pair) for pair in skipped)


def own_tests(cfg: Config) -> bool:
    """跑這支腳本自己的測試、印結果；回過了沒。"""
    cfg.out("跑這支腳本自己的測試…")
    report = cfg.self_test()
    if report.ok:
        passed = report.ran - len(report.skipped)
        skipped = f"，略過 {len(report.skipped)} 個：" if report.skipped else "。"
        cfg.out(f"自己的測試過了：{passed} 個，花了 {report.seconds:.1f} 秒{skipped}")
        for name, why in report.skipped:
            cfg.out(f"    {name}（{why}）")
        return True
    if report.trouble:
        cfg.out(f"自己的測試沒跑成：{report.trouble}。")
    else:
        cfg.out(f"自己的測試有 {len(report.failed)} 個沒過（共 {report.ran} 個）：")
        for name in report.failed[:SHOW_FAILED]:
            cfg.out(f"    {name}")
        if len(report.failed) > SHOW_FAILED:
            cfg.out(f"    …還有 {len(report.failed) - SHOW_FAILED} 個")
    cfg.out(f"看細節：python3 {shlex.quote(str(OWN_TESTS))}")
    return False


# ---------- 檢查 ----------

def check(cfg: Config) -> list[Problem]:
    """只讀的檢查；回沒過的幾項。"""
    problems: list[Problem] = []

    def hard(text: str) -> None:
        problems.append(Problem(text, False))

    def soft(text: str) -> None:
        problems.append(Problem(text, True))

    container = _ask(cfg, _inspect("{{.State.Running}}", cfg.service))
    if container.code != 0:
        hard(f"docker 查不到 {cfg.service} 這個容器（沒建過，或 docker 現在不能用）。")
    if not cfg.data_dir.is_dir():
        hard(f"找不到 Hermes 的資料夾 {cfg.data_dir}。")

    health = _ask(cfg, _inspect("{{.State.Health.Status}}", cfg.bot))
    status = health.out.strip() if health.code == 0 else ""
    if status != "healthy":
        now = f"現在是 {status[:40]}" if status else "docker 查不到它的狀態"
        hard(f"{cfg.bot} 不是 healthy（{now}）：Hermes 起來時要連 bot 的工具端點，等 bot 好了再升。")

    search = _ask(cfg, _inspect("{{.State.Running}}", cfg.search))
    if search.code != 0 or search.out.strip() != "true":
        hard(f"{cfg.search} 沒在跑：Hermes 起來時連不到它，就沒有查情報的工具。先把它開起來再升。")

    try:
        free = cfg.free_bytes(cfg.data_dir.parent)
    except OSError:
        hard(f"讀不到 {cfg.data_dir.parent} 所在磁碟的剩餘空間。")
    else:
        if free < cfg.min_free_gb * GB:
            hard(f"磁碟只剩 {free / GB:.1f} GB，不到 {cfg.min_free_gb} GB：資料庫和每日備份也在這顆磁碟上，"
                 "每升一次還多留一份約 3 GB 的舊映像。清出空間再升。")

    busy = _ask(cfg, busy_hours_command(cfg), BOT_TIMEOUT_S)
    window = _last_line(busy.out) if busy.code == 0 else ""
    if not window:
        soft("問不到 bot 現在是不是夜間或維護時段。")
    elif window != FREE:
        soft(f"現在是（或 10 分鐘內就到）{window[:60]}。")

    # 容器停著時狀態檔是上次留下的，不代表現在；容器查不到時上面已經擋下
    if container.code == 0 and container.out.strip() != "false" and cfg.data_dir.is_dir():
        state_file = cfg.data_dir / STATE_FILE
        jobs = running_jobs(state_file)
        if jobs is None:
            soft(f"讀不到 Hermes 有沒有工作在跑（{state_file}）。")
        elif jobs > 0:
            # 狀態檔的數字不等於幾件工作（一件對話就可能算成兩個）：只講有沒有
            soft("Hermes 現在有工作在跑。現在停掉會中斷它：對話會改由本地模型回答；研究或夜間的工作會失敗，"
                 "已經花的錢拿不回來。等它做完再升。")

    backing_up = daily_backup_running(cfg.daily_backups)
    if backing_up is None:
        soft(f"看不出每日備份是不是正在跑（{cfg.daily_backups} 打不開）。")
    elif backing_up:
        soft("每日備份正在跑（它在讀 Hermes 的資料夾），等它跑完再升。")
    return problems


def running_jobs(state_file: Path) -> Optional[int]:
    """Hermes 的狀態檔記的「正在跑的工作」計數（0＝閒著）；讀不到、不是 0 以上的整數回 None（不知道，不當成閒著）。"""
    try:
        with open(state_file, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None
    value = data.get(JOBS_FIELD) if isinstance(data, dict) else None
    if type(value) is not int or value < 0:
        return None
    return value


def daily_backup_running(folder: Path) -> Optional[bool]:
    """每日備份跑的時候鎖著自己的資料夾：試著鎖一下、馬上放開。沒有這個資料夾＝沒在跑；打不開回 None。"""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)        # 關掉就放開鎖
    return False


def notices(cfg: Config) -> list[str]:
    """只提醒、不擋的事。"""
    lines: list[str] = []
    wanted = _ask(cfg, ["docker", "compose", "config", "--hash", cfg.service], HASH_TIMEOUT_S)
    applied = _ask(cfg, _inspect(HASH_LABEL, cfg.service))
    want = (_last_line(wanted.out).split() or [""])[-1] if wanted.code == 0 else ""
    have = applied.out.strip() if applied.code == 0 else ""
    if want and have and want != have:
        lines.append(f"注意：compose 或 .env 裡 {cfg.service} 的設定有還沒套用的變更，升級時的 up -d 會一起套用。")

    using = _image_id(_ask(cfg, _inspect("{{.Image}}", cfg.service)))
    pulled = _image_id(_ask(cfg, _local_image(cfg)))
    if using and pulled and using != pulled:
        lines.append(f"注意：之前已經拉過新的映像、還沒換上（{cfg.image}:{cfg.tag} 跟容器在用的不一樣）："
                     "升級時就算沒有更新的可拉，也會換上它。")
        lines.append(f"    {_no_plain_up(cfg)}")

    try:
        folders = sorted(entry for entry in cfg.backup_root.iterdir() if entry.is_dir())
    except OSError:         # 還沒升過（沒有這個資料夾），或看不到裡面
        folders = []
    listed = _ask(cfg, ["docker", "image", "ls", "--format", "{{.Repository}}:{{.Tag}}", cfg.image])
    prefix = f"{cfg.image}:before-"
    tags = sorted({line.strip() for line in listed.out.splitlines() if line.strip().startswith(prefix)}) \
        if listed.code == 0 else []
    # 沒做完的那幾次另外講：下一步寫在它自己的資料夾裡，那次的舊映像可能還要用來退回，不列進可以刪的
    unfinished = [folder for folder in folders if _unfinished(folder)]
    for folder in unfinished:
        lines.append(f"注意：{folder.name} 那次升級沒做完：當時的現況與下一步寫在 {folder / FAILURE_NOTE}。"
                     f"處理好之前先留著這個資料夾（{_contents(folder)}）與舊映像 {_old_tag(cfg, folder.name)}。")
    folders = [folder for folder in folders if folder not in unfinished]
    tags = [tag for tag in tags if tag not in {_old_tag(cfg, folder.name) for folder in unfinished}]
    if folders or tags:
        lines.append("注意：之前升級留下的，確認用不到了就刪：")
        lines += [f"    {folder}（{_contents(folder)}）" for folder in folders]
        lines += [f"    舊映像 {tag}（約 3 GB）：docker rmi {tag}" for tag in tags]
    return lines


def _unfinished(folder: Path) -> bool:
    """那次升級留了沒做完的紀錄；看不到裡面時不算。"""
    try:
        return (folder / FAILURE_NOTE).is_file()
    except OSError:
        return False


def _contents(folder: Path) -> str:
    """留下的資料夾裡有什麼；看不到裡面當成有備份。"""
    try:
        names = [entry.name for entry in folder.iterdir()]
    except OSError:
        names = [ARCHIVE]
    if any(name.startswith(ARCHIVE) or name == FAILED_DATA for name in names):
        return "裡面的備份有金鑰與當時還沒刪的對話"
    return "裡面沒有備份" if names else "空的"


def _report(cfg: Config, problems: list[Problem], force: bool) -> bool:
    """印出每一項；回要不要停下。"""
    blocked = any(not problem.forceable for problem in problems) or (bool(problems) and not force)
    for problem in problems:
        if not problem.forceable:
            note = "（--force 也不放行）" if force else ""
        elif blocked:
            note = "（這一項，升級時加 --force 跳得過）"
        else:
            note = "（--force，照樣繼續）"
        cfg.out(f"✗ {problem.text}{note}")
    return blocked


def run_check(cfg: Config) -> int:
    """`check` 子指令：只查，什麼都不改。"""
    if not own_tests(cfg):
        cfg.out("腳本自己的測試沒過，什麼都沒動。")
        return EXIT_UNTOUCHED
    blocked = _report(cfg, check(cfg), force=False)
    for line in notices(cfg):
        cfg.out(line)
    if blocked:
        cfg.out("檢查沒過，先不要升。")
        return EXIT_UNTOUCHED
    version = hermes_version(cfg)
    cfg.out(f"檢查通過：現在是 Hermes {version}，可以升" if version else "檢查通過，可以升（現在的 Hermes 版本讀不到）")
    return EXIT_OK


# ---------- 升級 ----------

def upgrade(cfg: Config, *, force: bool = False, dry_run: bool = False) -> int:
    """整個升級；回 exit code。"""
    # 備份裡有金鑰：這段時間建的資料夾與檔（含 tar 還在寫的那個）一律只有自己讀得到，權限只靠這一行
    previous = os.umask(0o077)
    try:
        return _upgrade(cfg, force, dry_run)
    finally:
        os.umask(previous)


def _upgrade(cfg: Config, force: bool, dry_run: bool) -> int:
    pulling = False
    try:
        if not own_tests(cfg):
            cfg.out("腳本自己的測試沒過，什麼都沒動" + ("（--force 也跳不過）。" if force else "。"))
            return EXIT_UNTOUCHED
        run = _first_look(cfg, force)
        if not isinstance(run, _Run):
            return run
        if dry_run:
            return _plan(cfg, run)
        pulling = True
        stopped = _fetch(cfg, run, force)
    except KeyboardInterrupt:
        # 停 Hermes 之前的 Ctrl-C（多半在拉映像那幾分鐘）：講清楚停在哪，不丟一段堆疊
        cfg.out("中斷了，還沒動到 Hermes。")
        if pulling:
            cfg.out(f"新映像可能已經拉好：{_no_plain_up(cfg)}")
        return EXIT_UNTOUCHED
    if stopped is not None:
        return stopped
    code = _swap_guarded(cfg, run)
    if code != EXIT_OK:
        return code
    _owner_note(cfg, run)
    for line in summary_lines(cfg, run):
        cfg.out(line)
    return EXIT_OK


def _first_look(cfg: Config, force: bool) -> Union[int, _Run]:
    """檢查、提醒，記下舊映像、舊版本與擁有者：只查不改。回這次升級，或到此為止的 exit code。"""
    stamp = cfg.now().strftime("%Y%m%d-%H%M%S")
    cfg.out("檢查能不能升…")
    blocked = _report(cfg, check(cfg), force)
    for line in notices(cfg):
        cfg.out(line)
    if blocked:
        cfg.out("檢查沒過，什麼都沒動。")
        return EXIT_UNTOUCHED
    old_image = _image_id(_ask(cfg, _inspect("{{.Image}}", cfg.service)))
    if not old_image:
        cfg.out(f"讀不到 {cfg.service} 容器現在用的映像，沒辦法留住舊版。什麼都沒動。")
        return EXIT_UNTOUCHED
    try:
        owner = cfg.owner(cfg.data_dir)
    except OSError:
        cfg.out(f"讀不到 {cfg.data_dir} 的擁有者。什麼都沒動。")
        return EXIT_UNTOUCHED
    run = _Run(stamp=stamp, folder=cfg.backup_root / stamp, old_image=old_image,
               old_version=hermes_version(cfg), owner=owner)
    run.rollback = rollback_lines(cfg, stamp, run.old_version, owner)
    return run


def _fetch(cfg: Config, run: _Run, force: bool) -> Optional[int]:
    """拉映像到建好備份資料夾：Hermes 一直在跑。回到此為止的 exit code；None＝可以往下停 Hermes。"""
    cfg.out("拉新映像（這段時間 Hermes 照常在跑）…")
    if _do(cfg, _pull(cfg), PULL_TIMEOUT_S).code != 0:
        cfg.out("新映像沒拉成，什麼都沒動。")
        return EXIT_UNTOUCHED
    new_image = _image_id(_ask(cfg, _local_image(cfg)))
    if not new_image:
        cfg.out("讀不到剛拉下來的映像，沒有動 Hermes。")
        cfg.out(f"這次要是拉到了新映像：{_no_plain_up(cfg)}")
        return EXIT_UNTOUCHED
    if new_image == run.old_image:
        version = f"（Hermes {run.old_version}）" if run.old_version else ""
        cfg.out(f"已經是最新的映像{version}，沒有動 Hermes。")
        return EXIT_OK

    cfg.out("再檢查一次（拉映像要一陣子，情況可能變了）…")
    if _report(cfg, check(cfg), force):
        cfg.out("新映像已經拉好、還沒換上；條件好了再跑一次就會從這裡接。")
        cfg.out(_no_plain_up(cfg))
        return EXIT_UNTOUCHED
    # 拉映像那段時間容器被重建過的話，一開始記下的舊映像就不是它了：標籤會打錯、備份到的也不是舊版的資料
    using = _image_id(_ask(cfg, _inspect("{{.Image}}", cfg.service)))
    if not using:
        cfg.out(f"讀不到 {cfg.service} 容器現在用的映像，沒有動 Hermes。新映像已經拉好。")
        cfg.out(_no_plain_up(cfg))
        return EXIT_UNTOUCHED
    if using != run.old_image:
        cfg.out(f"{cfg.service} 容器在拉映像這段時間被重建過（用的已經不是一開始那個映像），沒有動 Hermes。"
                "先跑一次 check 看現在的情況。")
        return EXIT_UNTOUCHED
    cfg.out(f"留住舊映像：{_old_tag(cfg, run.stamp)}")
    if _do(cfg, _tag(cfg, run), TAG_TIMEOUT_S).code != 0:
        cfg.out("舊映像的標籤沒打成（退回要靠它），沒有動 Hermes。新映像已經拉好、還沒換上。")
        cfg.out(_no_plain_up(cfg))
        return EXIT_UNTOUCHED
    try:
        cfg.backup_root.mkdir(exist_ok=True)
        run.folder.mkdir()
    except OSError as exc:
        cfg.out(f"備份資料夾 {run.folder} 建不起來（{exc.strerror or type(exc).__name__}），沒有動 Hermes。"
                "新映像已經拉好、還沒換上。")
        cfg.out(_no_plain_up(cfg))
        return EXIT_UNTOUCHED
    run.new_image = new_image
    return None


def _local_image(cfg: Config) -> list[str]:
    return ["docker", "image", "inspect", "--format", "{{.Id}}", f"{cfg.image}:{cfg.tag}"]


def _plan(cfg: Config, run: _Run) -> int:
    """`--dry-run`：會改東西的每一步只印出來。"""
    part = run.folder / f"{ARCHIVE}.part"

    def would(text: str) -> None:
        cfg.out(f"會執行：{text}")

    would(shlex.join(_pull(cfg)))
    cfg.out("（拉完之後，容器在用的映像跟拉到的一樣就到這裡為止，不動 Hermes。不一樣才往下，往下之前會再檢查一次。）")
    would(f"{shlex.join(_tag(cfg, run))}，再建資料夾 {run.folder}（只有自己讀得到）")
    would(shlex.join(_stop(cfg)))
    would(f"{shlex.join(_pack(cfg, part))}，再用 {shlex.join(_verify(cfg, part))} 檢查，過了改名成 {ARCHIVE}")
    would(f"寫 {run.folder / ROLLBACK}（退回的指令）")
    would(shlex.join(_up(cfg)))
    cfg.out("（--dry-run：上面標「會執行」的都沒有執行，也沒有建任何東西。）")
    return EXIT_OK


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


#: Ctrl-C、被要求結束、終端機斷線：Hermes 停下之後都要走同一條路，把下一步講完
_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _trap(handler) -> dict:
    """換掉這幾個訊號的處理方式，回原本的；不在主執行緒時換不了，回空的。"""
    previous = {}
    for number in _SIGNALS:
        try:
            previous[number] = signal.signal(number, handler)
        except ValueError:
            break
    return previous


def _untrap(previous: dict) -> None:
    for number, handler in previous.items():
        if handler is not None:
            signal.signal(number, handler)


def _swap_guarded(cfg: Config, run: _Run) -> int:
    """停 Hermes 到新版站穩這一段：怎麼離開都要把現況與下一步講清楚。"""
    previous = _trap(_interrupt)
    code, why = EXIT_BROKEN, ""
    try:
        try:
            code = _swap(cfg, run)
        except KeyboardInterrupt:
            _trap(signal.SIG_IGN)       # 下面那幾行不能再被打斷
            why = "中斷了。"
        except Exception as exc:        # 程式自己的錯也一樣：Hermes 可能停著，不能只丟一段堆疊就走
            _trap(signal.SIG_IGN)
            why = f"升級腳本自己出錯（{type(exc).__name__}：{exc}）。"
        finally:
            if code != EXIT_OK and not run.restored:
                _trap(signal.SIG_IGN)
                _tell_failure(cfg, run, why)
    finally:
        _untrap(previous)
    return code


def _swap(cfg: Config, run: _Run) -> int:
    cfg.out(f"停 {cfg.service}…")
    if _do(cfg, _stop(cfg), cfg.stop_seconds + STOP_MARGIN_S).code != 0:
        cfg.out(f"{cfg.service} 沒停成。")
        return EXIT_BROKEN
    cfg.out(f"備份 {cfg.data_dir}（只讀它，不改它）…")
    if not _archive(cfg, run):
        cfg.out("備份沒做成，把舊的 Hermes 開回來、不升")
        if _do(cfg, _start(cfg), START_TIMEOUT_S).code == 0:
            run.restored = True
            _leave_note(cfg, run, ["備份沒做成，舊的 Hermes 已經開回來，這次沒有升級。",
                                   f"沒做成的備份留在 {run.folder}，不能拿來退回。",
                                   "新映像已經拉好、還沒換上：找出 tar 失敗的原因之後再跑一次。",
                                   _no_plain_up(cfg)])
        return EXIT_BROKEN
    _write_new(run.folder / ROLLBACK, run.rollback)
    run.rollback_written = True
    cfg.out(f"用新映像把 {cfg.service} 開起來…")
    if _do(cfg, _up(cfg), UP_TIMEOUT_S).code != 0:
        cfg.out("新版沒開成。")
        return EXIT_BROKEN
    cfg.out(f"等 Hermes 起來（最多 {_minutes(cfg.start_wait_seconds)}）…")
    version = _wait_up(cfg)
    if not version:
        cfg.out(f"Hermes {_minutes(cfg.start_wait_seconds)}內沒起來：docker logs --tail 50 {cfg.service} 看原因。")
        return EXIT_BROKEN
    # 起得來不等於換過了：compose 沒重建容器的話，跑起來的還是原本那個
    using = _image_id(_ask(cfg, _inspect("{{.Image}}", cfg.service)))
    if using and using != run.new_image:
        cfg.out(f"{cfg.service} 容器用的不是剛拉的映像：這次沒有換成新版。")
        return EXIT_BROKEN
    run.swapped = bool(using)
    run.new_version = version
    return EXIT_OK


def _minutes(seconds: int) -> str:
    return f"{seconds // 60} 分鐘" if seconds % 60 == 0 else f"{seconds} 秒"


def _archive(cfg: Config, run: _Run) -> bool:
    """整個資料夾打包成 .part，檢查過才改成正式的名字；沒過改名成 .FAILED。"""
    part = run.folder / f"{ARCHIVE}.part"
    packed = _do(cfg, _pack(cfg, part), TAR_TIMEOUT_S).code == 0
    if packed and _ask(cfg, _verify(cfg, part), VERIFY_TIMEOUT_S).code == 0:
        os.rename(part, run.folder / ARCHIVE)
        run.archive_ok = True
        return True
    if part.exists():
        os.rename(part, run.folder / f"{ARCHIVE}.FAILED")
    return False


def _write_new(path: Path, lines: list[str]) -> None:
    with open(path, "x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def _wait_up(cfg: Config) -> str:
    """等容器站穩：連兩次都在跑、重啟次數沒變，而且問得到版本。回版本；等不到回空字串。"""
    seen = None
    waited = 0
    while True:
        state = _ask(cfg, _inspect("{{.State.Running}} {{.RestartCount}}", cfg.service))
        words = state.out.split() if state.code == 0 else []
        restarts = words[1] if len(words) == 2 and words[0] == "true" else None
        if restarts is not None and restarts == seen:
            version = hermes_version(cfg)
            if version:
                return version
        seen = restarts
        if waited >= cfg.start_wait_seconds:
            return ""
        cfg.sleep(POLL_SECONDS)
        waited += POLL_SECONDS


def _owner_note(cfg: Config, run: _Run) -> None:
    """映像啟動時會照設定把資料夾改成指定的帳號；新版沒照做的話退回前要先改回來。"""
    try:
        now = cfg.owner(cfg.data_dir)
    except OSError:
        return
    if tuple(now) != tuple(run.owner):
        before = f"{run.owner[0]}:{run.owner[1]}"
        cfg.out(f"注意：{cfg.data_dir} 的擁有者從 {before} 變成 {now[0]}:{now[1]}（Hermes 新版沒照 HERMES_UID 跑）；"
                f"退回時先 sudo chown -R {before} {shlex.quote(str(cfg.data_dir))}。")


# ---------- 沒做完時 ----------

def _tell_failure(cfg: Config, run: _Run, why: str = "") -> None:
    _leave_note(cfg, run, ([why] if why else []) + failure_lines(cfg, run))


def _leave_note(cfg: Config, run: _Run, lines: list[str]) -> None:
    """Hermes 停下之後沒升成：同樣的幾行寫進備份資料夾、印上畫面。"""
    try:
        _write_new(run.folder / FAILURE_NOTE, lines)
    except OSError:
        pass                # 寫不進去也要把畫面上那幾行印完
    try:
        for line in lines:
            cfg.out(line)
    except OSError:
        pass                # 終端機已經不在了：資料夾裡有同樣的幾行


def failure_lines(cfg: Config, run: _Run) -> list[str]:
    """Hermes 停下之後沒做完：現況、備份能不能用、下一步（照容器現在是哪個映像決定）。"""
    usable = "已經做好、檢查過" if run.archive_ok else "還沒做完，不能拿來退回"
    lines = ["⚠️ 升級沒做完，Hermes 現在可能是停著的。", f"備份資料夾：{run.folder}（備份{usable}）"]
    here = shlex.quote(str(cfg.repo))
    # 會走到這裡，新映像一定已經拉好：舊容器開回來之後，一般的 up -d 還是會把它換掉
    start = [f"    cd {here} && {shlex.join(_start(cfg))}", _no_plain_up(cfg)]
    if run.archive_ok:
        where = f"照 {run.folder / ROLLBACK} 退回" if run.rollback_written else "照這幾行退回"
        back = [f"{where}（下面這幾行）："] + [f"    {line}" for line in run.rollback]
    else:
        # 備份沒做好就不會起新版：資料還是舊版的樣子，把舊映像換回來重建容器就好
        back = [f"{cfg.service} 容器已經不是升級前那個，備份又還沒做好。這支腳本沒動過 {cfg.data_dir} 裡的東西，"
                "把舊映像換回來重建容器：",
                f"    cd {here}",
                f"    docker tag {_old_tag(cfg, run.stamp)} {cfg.image}:{cfg.tag}",
                f"    {shlex.join(_up(cfg))}"]
    query = _inspect("{{.Image}}", cfg.service)
    current = _ask(cfg, query)
    if current.code == 0 and current.out.strip() == run.old_image:
        return lines + ["容器還是舊的，資料沒動過，開回來就回到升級前：", *start]
    if current.code == 0 or "no such" in current.err.lower():
        return lines + back
    return lines + [f"查不到 {cfg.service} 容器現在用哪個映像，先自己看一次：{shlex.join(query)}",
                    f"印出 {run.old_image} 的話，容器還是舊的，資料沒動過，開回來就回到升級前：", *start,
                    "印出別的，或說沒有這個容器的話："] + back


def rollback_lines(cfg: Config, stamp: str, old_version: str, owner: tuple) -> list[str]:
    """退回舊版的指令：只印出來、寫進 ROLLBACK.txt。資料夾本身留著，只把裡面的東西搬到這次的備份資料夾。"""
    folder = _shown(cfg, cfg.backup_root / stamp)
    data = _shown(cfg, cfg.data_dir)
    failed = f"{folder}/{FAILED_DATA}"
    old_tag = _old_tag(cfg, stamp)
    what = f"Hermes {old_version}" if old_version else "升版前的 Hermes"
    return [
        f"# 退回 {what}（{stamp} 升版前）。升級後 Hermes 的資料庫退不回舊版，所以資料也要換回備份。",
        f"# 一行一行貼；{data} 這個資料夾本身要留著（bot 掛著它），只把裡面的東西搬開。",
        f"# 這幾行只做一次：備份解開（tar 那一行）之後再跑搬檔那一行，會把先前搬進 {FAILED_DATA} 的東西蓋掉。",
        f"# 遇到 Permission denied：先 sudo chown -R {owner[0]}:{owner[1]} {data} 再從那一行接著做。",
        f"cd {shlex.quote(str(cfg.repo))}",
        shlex.join(_stop(cfg)),
        f"mkdir {failed}",
        f"find {data} -mindepth 1 -maxdepth 1 -exec mv -t {failed} {{}} +",
        f"tar -C {_shown(cfg, cfg.data_dir.parent)} -xpzf {folder}/{ARCHIVE}",
        f"docker tag {old_tag} {cfg.image}:{cfg.tag}",
        shlex.join(_up(cfg)),
        "# 這個資料夾裡有金鑰，還有升級當下 Hermes 還沒刪的對話。確認不用再退回之後（7 天內）整個刪掉，",
        f"# 連同舊映像的標籤：docker rmi {old_tag}",
    ]


def _shown(cfg: Config, path: Path) -> str:
    """指令裡的路徑：repo 底下的寫相對路徑（那幾行第一步就 cd 到 repo），其他寫完整路徑。"""
    try:
        return shlex.quote(Path(path).relative_to(cfg.repo).as_posix())
    except ValueError:
        return shlex.quote(str(path))


# ---------- 做完時 ----------

#: bot 的轉送端點記的兩句話：對話工作的請求少了授權給那件的工具、之後又帶回來。做完那幾行叫群主 grep 它們：
#: bot 改了這兩句 grep 就永遠是空的、會當成沒事，所以測試核對 bot 的原始碼裡還有
CHAT_TOOL_GAP_LOG = "少了授權給這件的工具"
CHAT_TOOL_BACK_LOG = "請求又帶了"


def after_lines(cfg: Config) -> list[str]:
    """做完之後請群主自己看的幾樣：新版哪裡不對，最先在這幾處看得出來。腳本只印出來，不替他看。

    在乾爹串問一題之後看的是 Hermes 有沒有把工具給她：bot log 的「工具=[…]」只記她叫了哪些，新版把工具全拿掉時
    她不叫、那裡也只是空的，看不出差別。少了的工具 bot 只在開始少時記一次、帶回來再記一次，只 grep「少了」會把已經
    好了的舊警告當成還壞著，所以兩句一起印、看先後。"""
    chat_log = shlex.quote(str(cfg.data_dir / "profiles" / "chat" / "logs" / "agent.log"))
    gaps = shlex.quote(f"{CHAT_TOOL_GAP_LOG}|{CHAT_TOOL_BACK_LOG}")
    return [
        "升級完自己看這幾樣：",
        f"  1. docker logs {cfg.service} --since 5m：有沒有錯誤，或設定遷移的訊息。",
        "  2. 主控台「機器人狀態」按「全部重測」：「Claude API」要是綠的。",
        "  3. 在乾爹串問一題要查資料的，答完看下面兩處（bot log 的「工具=[…]」是她叫了哪些、不是 Hermes 給了哪些，"
        "不能拿來判斷）：",
        f"     docker logs {cfg.bot} --since 30m 2>&1 | grep -E {gaps}：某個工具記了「少了」、後面沒有它的「又帶了」，"
        "就是 Hermes 沒把它給她。沒印東西不算沒事：升級前就少了的不會再記，要再看下一處。",
        f"     grep 'tool mcp__' {chat_log} | tail -5：要有你問完之後的 mcp__ 開頭的工具 completed 紀錄。",
        "  4. 看私訊有沒有「認不出是哪件工作」這類通知。",
    ]


def summary_lines(cfg: Config, run: _Run) -> list[str]:
    archive = run.folder / ARCHIVE
    old_tag = _old_tag(cfg, run.stamp)
    image = f"映像 {run.new_image}" if run.swapped else f"容器用的映像讀不到（剛拉的是 {run.new_image}）"
    return [
        f"舊：Hermes {run.old_version or '（版本讀不到）'}　映像 {run.old_image}（留成 {old_tag}，約 3 GB）",
        f"新：Hermes {run.new_version}　{image}",
        f"備份：{archive}（{_size(archive)}）。裡面有金鑰，還有升級當下 Hermes 還沒刪的對話：不要外傳。",
        f"確認新版沒問題之後（7 天內）刪掉：{run.folder}，以及 docker rmi {old_tag}。",
        "在那之前不要跑 docker image prune -a：它會把舊映像一起刪掉，就退不回去了。",
        f"要退回舊版，照 {run.folder / ROLLBACK}：",
        *(f"    {line}" for line in run.rollback),
        *after_lines(cfg),
    ]


def _size(path: Path) -> str:
    try:
        size = path.stat().st_size
    except OSError:
        return "大小讀不到"
    if size >= GB:
        return f"{size / GB:.1f} GB"
    return f"{size / 1024 ** 2:.1f} MB"


# ---------- 入口 ----------

#: 打錯指令時跟在 argparse 的英文訊息後面
USAGE = ("用法：python3 scripts/hermes_upgrade.py check，"
         "或 python3 scripts/hermes_upgrade.py upgrade [--force] [--dry-run]，"
         "或 python3 scripts/hermes_upgrade.py test（只跑自己的測試）")


class _Parser(argparse.ArgumentParser):
    def error(self, message: str):
        # argparse 預設用 2 結束；2 在這裡的意思是「Hermes 停下之後才失敗」，打錯指令不能跟它混在一起
        self.exit(EXIT_UNTOUCHED, f"{self.prog}: {message}\n{USAGE}\n")


def _parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="hermes_upgrade.py", description="Hermes 升版：檢查、拉新映像、備份 data/hermes、換上新版。")
    commands = parser.add_subparsers(dest="command", required=True, metavar="check｜upgrade｜test")
    commands.add_parser("check", help="只檢查能不能升，什麼都不改")
    up = commands.add_parser("upgrade", help="升級；沒做完會說下一步，做完印怎麼退回")
    up.add_argument("--force", action="store_true", help="夜間或維護時段、有工作在跑、每日備份在跑（或查不出來）時照樣升")
    up.add_argument("--dry-run", action="store_true", help="只印會做什麼，會改東西的指令一個都不跑")
    commands.add_parser("test", help="只跑這支腳本自己的測試（check、upgrade 一開始也會先跑）")
    return parser


def main(argv: Optional[list[str]] = None, config: Optional[Config] = None) -> int:
    args = _parser().parse_args(argv)
    cfg = config or Config.for_repo(REPO_ROOT)
    if args.command == "upgrade":
        return upgrade(cfg, force=args.force, dry_run=args.dry_run)
    try:
        if args.command == "test":
            return EXIT_OK if own_tests(cfg) else EXIT_UNTOUCHED
        return run_check(cfg)
    except KeyboardInterrupt:
        # check 與 test 只查不改：講一句就好，不丟一段堆疊
        cfg.out("中斷了，什麼都沒動。")
        return EXIT_UNTOUCHED


if __name__ == "__main__":
    sys.exit(main())
