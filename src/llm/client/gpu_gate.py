"""GPU 獨佔閘門：對話、向量、重排與產圖共用優先佇列與跨行程鎖，長工作用租約加心跳。

架構定位：技術層（llm/client），只依賴標準庫；不認得後端是哪家（鎖的是顯示卡，不是某個推論伺服器）。
  上層：LLMService（對話）、SafeLLMEmbedding 與聊天寫入（embedding）、HttpReranker（重排）、LlmProxy、產圖排程，
  插話與記憶靠 `stream_busy`／`foreground_recently_active` 讓路；search-mcp 容器裡的批次算向量用同步版。
  下層：asyncio、fcntl。

介面：
- `gpu_priority(level)`／`current_priority()`：設定與讀取這份工作的排隊順序。優先等級只影響等待者，不打斷持有者。
- `gpu_exclusive(owner, lease_seconds)`／`stream_exclusive()`：async 區段，`lease_seconds` 給長工作（產圖）開 watchdog。
- `gpu_exclusive_sync(max_wait_seconds)`：沒有 event loop 的同步程式（批次算向量、MCP）用。
- `wait_at_most(gate, seconds)`：限時進入 async 閘門區段：等超過 `seconds` 丟 `GpuBusy`，進去之後跑多久不限。
- `stream_busy()`／`current_owner()`／`imagegen_busy()`：有沒有人拿著、誰拿著。
- `note_foreground_activity()`／`foreground_recently_active(grace_seconds)`：前景（/askai）最近有沒有在用，背景工作據此讓路。
- `yield_to_foreground(label, grace_seconds=, max_wait=, poll=)`：半夜的批次（人格 agent、夜間資料庫的本地補寫）每一步
  開始前等前景用完，回實際等了幾秒；等到 `max_wait` 還沒空就照常進行。
- `GpuBusy`：等不到的例外；`GpuLease.renew()`：長工作的心跳。

規則：
- 跨容器要排同一隊：compose 把同一個主機資料夾（repo 的 `run/gpu_lock/`）掛成兩邊的 /gpu_lock、用 LEMONADE_GPU_LOCK_PATH
  指過去；各容器的 /tmp 是分開的，用預設值會各排各的隊。單元測試由 test/__init__.py 換成暫存檔，不跟執行中的 bot 搶。
- 看時間、睡覺都經過 `_clock`／`_async_sleep`，測試換成假時鐘（`test.fake_clock.FakeClock`），不真的等。
- 呼叫端拿著閘門時不可再呼叫會回頭要同一把鎖的東西（例：Hermes 會回打 bot 的 /v1）。

例外與決策：
- 推論伺服器一次只算一個請求，對話串流中插進向量請求可能讓連線中斷。等到上限丟 GpuBusy，不能繞過鎖。
- 同一行程、同一優先等級依到達順序。同步與非同步工作排同一隊，每次試鎖前重看隊首，等別的容器時仍可讓位。
- 每個優先等級用共享鎖表示有人等。取得獨佔鎖後若還有更優先的等待者就讓出，關檔或行程退出自動解除。
  同級跨行程靠剛放鎖的行程先讓一拍，避免連續取用。無法檢查鎖檔時停止請求並記錄錯誤。
- 為什麼用租約、不用固定 timeout 也不用 checker task：短工作持鎖幾秒到幾分鐘不需要保護；長工作（產圖）卡死的話裸 Lock
  永遠不放，bot 的 LLM 功能會全部靜默死掉。固定 timeout 分不出「跑很久」和「卡死」；另開 checker 多一個會自己掛的元件、
  最後還是得去輪詢。所以持有者拿短期租約、每有可觀測的進展就 `renew()`（產圖本來就要輪詢進度，輪詢成功就是心跳）；
  到期由 watchdog 直接 cancel 持有它的 task，`async with` 的 finally 自然放鎖，不另外管鎖的所有權。
  `lease_seconds=None`（預設）不開 watchdog，短工作的呼叫端完全不用改。
"""
from __future__ import annotations

import asyncio
import contextlib
import fcntl
import logging
import os
import stat
import threading
import time
from collections import deque
from contextvars import ContextVar
from enum import IntEnum


logger = logging.getLogger(__name__)


class Priority(IntEnum):
    INTERACTIVE = 0
    DIRECT = 1
    AMBIENT = 2
    BACKGROUND = 3


_priority = ContextVar("gpu_priority", default=Priority.BACKGROUND)


@contextlib.contextmanager
def gpu_priority(level: Priority):
    """設定這段工作及其子任務的排隊順序。離開或被取消都還原外層等級。"""
    token = _priority.set(Priority(level))
    try:
        yield
    finally:
        _priority.reset(token)


def current_priority() -> Priority:
    return _priority.get()


# 同步工作也可能從執行緒排隊。只在檢查隊首及非阻塞試鎖時持有這把鎖。
_queue_lock = threading.Lock()
_waiting: dict[Priority, deque[object]] = {level: deque() for level in Priority}
_holder: str | None = None

#: watchdog 的檢查間隔上限；租約剩餘時間比這短時會提早醒來。
_WATCHDOG_TICK_S = 5.0

#: 看時間、睡覺都經過這兩個名字：正式執行就是 time.monotonic 與 asyncio.sleep；測試換成假時鐘
#: （`test.fake_clock.FakeClock`），租約到期、排隊上限這類判斷就不必真的等、也不會被機器忙碌影響。
_clock = time.monotonic
_async_sleep = asyncio.sleep

#: 跨行程的鎖檔。同一個容器的行程共用 /tmp；跨容器（discord-bot 與 search-mcp）由 docker-compose 把同一個
#: 主機資料夾（repo 的 `run/gpu_lock/`）掛成兩邊的 /gpu_lock、用 LEMONADE_GPU_LOCK_PATH 指過去——各容器的 /tmp 是分開的，
#: 用預設值會各排各的隊。
#: 單元測試由 test/__init__.py 換成暫存檔，不跟執行中的 bot 搶
CROSS_PROCESS_LOCK_PATH = os.getenv("LEMONADE_GPU_LOCK_PATH", "/tmp/lemonade_gpu.lock")
#: 別的行程拿著鎖時，多久再試一次
_CROSS_PROCESS_POLL_S = 0.1
#: 剛放掉鎖後讓一拍的長度（要比別人的輪詢間隔長，別的行程才碰得到空檔）
_CROSS_PROCESS_YIELD_S = 2 * _CROSS_PROCESS_POLL_S
_CROSS_PROCESS_WARN_S = 30.0
_CROSS_PROCESS_MAX_WAIT_S = 15 * 60.0
#: 本行程上次放掉鎖檔的時刻（monotonic）
_last_release: float | None = None


class GpuLease:
    """租約把手：長工作每完成一次可觀測的進展就呼叫 `renew()`。

    `lease_seconds=None` 時所有方法都是 no-op（永不到期），讓短工作沿用同一個介面
    而不必分兩套程式碼。
    """

    def __init__(self, owner: str, lease_seconds: float | None) -> None:
        self.owner = owner
        self.lease_seconds = lease_seconds
        self._deadline = (
            _clock() + lease_seconds
            if lease_seconds is not None
            else float("inf")
        )

    def renew(self) -> None:
        """證明還活著，把到期時間往後推。"""
        if self.lease_seconds is not None:
            self._deadline = _clock() + self.lease_seconds

    @property
    def remaining(self) -> float:
        """距離到期還有幾秒（無租約模式回 inf）。"""
        return max(0.0, self._deadline - _clock())

    @property
    def expired(self) -> bool:
        return self.remaining <= 0.0


async def _watch_lease(lease: GpuLease, holder: asyncio.Task | None) -> None:
    """租約到期就取消持有者的 task，讓它自己的 finally 把閘門放掉。"""
    while True:
        remaining = lease.remaining
        if remaining <= 0.0:
            logger.error(
                "GPU 租約到期未續租（owner=%s，%gs 內無進展）→ 取消持有者、釋放閘門",
                lease.owner, lease.lease_seconds or 0.0,
            )
            if holder is not None and not holder.done():
                holder.cancel()
            return
        await _async_sleep(min(remaining, _WATCHDOG_TICK_S))


class GpuBusy(TimeoutError):
    """排隊超過上限或無法確認 GPU 鎖可用。

    給「等不起」的呼叫用：互動式搜尋算一個問句向量只要零點幾秒，卻可能要等 bot 整段長回答（一兩分鐘）；
    等不到就放棄這一步、退回不用 GPU 的做法，比讓使用者乾等好。"""


@contextlib.contextmanager
def _lock_io():
    """只攔鎖檔操作的錯誤，持有者本身的錯誤照原樣交回。"""
    try:
        yield
    except OSError as exc:
        logger.error("GPU 鎖檔無法使用，已停止本次請求（%s）：%s", CROSS_PROCESS_LOCK_PATH, exc)
        raise GpuBusy("無法確認顯示卡是否空閒，請檢查共用鎖檔") from exc


@contextlib.contextmanager
def _lock_file(path: str, *, create: bool = True):
    """各容器只需讀取。新檔確保其他 UID 可讀，既有檔案的內容及權限都不動。"""
    flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
    created = False
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        if not create:
            raise
        try:
            fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
            created = True
        except FileExistsError:
            fd = os.open(path, flags)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"鎖檔不是一般檔案：{path}")
        if created:
            os.fchmod(fd, 0o644)
        yield fd
    finally:
        os.close(fd)


def _try_lock(fd: int, mode: int) -> bool:
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return True
    except BlockingIOError:
        return False


def _marker_path(level: Priority) -> str:
    return f"{CROSS_PROCESS_LOCK_PATH}.waiting-{level.name.lower()}"


def _try_gpu(fd: int, level: Priority, *, probe: bool = False) -> bool:
    """先拿主鎖再探測高一級以上的等候者，避免低優先工作趁前景等主鎖的兩次輪詢間插隊。"""
    if not _try_lock(fd, fcntl.LOCK_EX):
        return False
    for higher in Priority:
        if higher >= level:
            break
        try:
            with _lock_file(_marker_path(higher), create=False) as marker:
                # 面板只查鎖檔能否讀取，不能把自己的等待者算成其他行程的持有者。
                if not probe and not _try_lock(marker, fcntl.LOCK_EX):
                    fcntl.flock(fd, fcntl.LOCK_UN)
                    return False
        except FileNotFoundError:
            continue
    return True


def _acquire_steps(ticket: object, owner: str, level: Priority, fd: int, marker: int | None,
                   max_wait: float | None):
    """同步與非同步共用一次試鎖和等待上限，呼叫端只負責依序睡過每次 yield 的秒數。"""
    global _holder
    started = _clock()
    deadline = started + (_CROSS_PROCESS_MAX_WAIT_S if max_wait is None else max_wait)
    next_warn = started + _CROSS_PROCESS_WARN_S
    announced = marker is None
    first = True
    while True:
        now = _clock()
        if not first and now >= deadline:
            raise GpuBusy(f"GPU 被別的工作佔著，等了 {now - started:.1f} 秒還沒輪到")
        first = False
        with _lock_io(), _queue_lock:
            if not announced and marker is not None:
                # 另一行程正探測這個檔案時不能卡住 event loop。
                announced = _try_lock(marker, fcntl.LOCK_SH)
            if announced and _holder is None and next(q[0] for q in _waiting.values() if q) is ticket:
                yielding = _last_release is not None and 0 <= now - _last_release < _CROSS_PROCESS_YIELD_S
                if not yielding and _try_gpu(fd, level):
                    _waiting[level].popleft()
                    _holder = owner
                    return
        if now >= next_warn:
            logger.warning("GPU 排隊等候中（%s，%s），已等 %d 秒", owner, level.name, now - started)
            next_warn += 300
        yield min(_CROSS_PROCESS_POLL_S, max(0.0, deadline - now))


@contextlib.contextmanager
def _queued(owner: str, max_wait: float | None = None):
    """從排隊到工作結束持有檔案描述子。取消也會撤回本行程的排隊位置及跨行程的優先標記。"""
    global _holder, _last_release
    level = current_priority()
    ticket = object()
    with contextlib.ExitStack() as files:
        with _lock_io():
            fd = files.enter_context(_lock_file(CROSS_PROCESS_LOCK_PATH))
            # 沒有更低的等級需要對背景工作讓位。
            marker = None if level == Priority.BACKGROUND else files.enter_context(_lock_file(_marker_path(level)))
        with _queue_lock:
            _waiting[level].append(ticket)
        try:
            yield _acquire_steps(ticket, owner, level, fd, marker, max_wait)
        finally:
            with _queue_lock:
                if ticket in _waiting[level]:
                    _waiting[level].remove(ticket)
                else:
                    _holder = None
                    _last_release = _clock()


@contextlib.contextmanager
def gpu_exclusive_sync(max_wait_seconds: float | None = None):
    """同步批次及搜尋用，與非同步工作排同一隊。可指定排隊上限，逾時丟 GpuBusy。

    不在 event loop 執行緒或已拿著閘門的區段內使用，避免擋住持有者釋放閘門。
    """
    with _queued("sync", max_wait_seconds) as steps:
        for delay in steps:
            time.sleep(delay)
        yield


@contextlib.asynccontextmanager
async def gpu_exclusive(owner: str = "llm", lease_seconds: float | None = None):
    """獨佔 GPU 的區段；其他競爭者（chat / embedding / 產圖）必須等。

    用法（長工作，要續租）：

        async with gpu_exclusive("imagegen", lease_seconds=120) as lease:
            ...
            lease.renew()   # 每次輪詢成功就續，證明還活著

    用法（短工作，不需租約）：`stream_exclusive()` 就是 `gpu_exclusive("llm")`。

    ⚠️ **不可重入**：區段內不要再呼叫任何會取用本閘門的東西（例如 `chat_raw`），
    會死鎖。要在區段內打後端就直接用 `LlmHttpClient`。
    """
    with _queued(owner) as steps:
        for delay in steps:
            await _async_sleep(delay)
        lease = GpuLease(owner, lease_seconds)
        watchdog = (
            asyncio.create_task(_watch_lease(lease, asyncio.current_task()))
            if lease_seconds is not None
            else None
        )
        try:
            yield lease
        finally:
            if watchdog is not None:
                # 只 cancel 不 await：這裡本身可能正在被取消，await 會立刻再拋
                # CancelledError，反而跳過後面的 _holder 清理。
                watchdog.cancel()


@contextlib.asynccontextmanager
async def wait_at_most(gate: contextlib.AbstractAsyncContextManager, seconds: float):
    """限時進入閘門區段：`gate` 是還沒進入的區段（`gpu_exclusive(...)`、`stream_exclusive()`，或測試換的假閘門），
    等超過 `seconds` 秒丟 `GpuBusy`；進去之後區段跑多久不限。

    只限制「等」：把整段包進 timeout 的話，時間到會在做到一半時取消——閘門先放掉、執行緒裡的同步 HTTP 卻還在跑
    （重開模型做到一半就讓別的工作上顯示卡）。"""
    async with contextlib.AsyncExitStack() as stack:
        try:
            async with asyncio.timeout(seconds):
                entered = await stack.enter_async_context(gate)
        except GpuBusy:
            raise
        except TimeoutError as exc:
            raise GpuBusy(f"等 GPU 閘門超過 {seconds:g} 秒") from exc
        yield entered


@contextlib.asynccontextmanager
async def stream_exclusive():
    """短工作（chat / batch embedding）的獨佔區段——不設租約，行為同擴充前。

    用法：
        async with stream_exclusive():
            ... # chat_completion 或 batch embedding
    """
    async with gpu_exclusive("llm"):
        yield


def cross_process_status() -> dict[str, object]:
    """只試拿不等。自己持有或無法開啟鎖檔時，無法判定其他行程的狀態。"""
    holder = _holder
    status: dict[str, object] = {"holder": holder, "locked_here": holder is not None, "other_process": None}
    if status["locked_here"]:
        return status      # 自己拿著鎖檔時再開一個 fd 也會被擋，分不出是不是別人
    try:
        with _lock_io(), _lock_file(CROSS_PROCESS_LOCK_PATH) as fd:
            status["other_process"] = not _try_gpu(fd, Priority.BACKGROUND, probe=True)
    except GpuBusy:
        pass
    return status


def stream_busy() -> bool:
    """目前是否有人佔著 GPU（chat / embedding / 產圖都算）。

    供背景插話（功能二）判斷「現在有人在用」→ 讓位、不硬擠。
    """
    with _queue_lock:
        return _holder is not None or any(_waiting.values())


def current_owner() -> str | None:
    """目前是誰佔著 GPU。沒人持有回 None。"""
    return _holder


def imagegen_busy() -> bool:
    """目前是不是「產圖」佔著 GPU。

    跟 `stream_busy()` 的差別：後者只回答「有沒有人在用」，本函式回答「是不是那個
    會持有數十分鐘的工作」。前景路徑（/askai）用它決定要照常排隊、還是直接回一句
    「正在產圖」——差別是使用者看到「機器人壞了」還是「機器人在忙」。
    """
    return _holder == "imagegen"


# ── 前景活動標記：協調「只有 P0 觸發換模型」的依據 ──────────────────────
# 背景插話/傾聽（功能二，跑小模型）在前景（/askai、功能一，跑大模型）活躍窗口內
# 必須暫停，否則會把大模型卸載換成小模型，下次 /askai 又換回去 → swap ping-pong。
# 用 monotonic 時間戳；只有前景路徑呼叫 note_foreground_activity()。
_LAST_FOREGROUND_ACTIVITY_MONO: float = 0.0


def note_foreground_activity() -> None:
    """前景（/askai、功能一）開始/進行時呼叫，記錄活躍時刻。"""
    global _LAST_FOREGROUND_ACTIVITY_MONO
    _LAST_FOREGROUND_ACTIVITY_MONO = _clock()


def foreground_recently_active(grace_seconds: float) -> bool:
    """前景是否在 grace_seconds 內活躍過（背景插話據此讓位）。"""
    if _LAST_FOREGROUND_ACTIVITY_MONO <= 0.0:
        return False
    return (_clock() - _LAST_FOREGROUND_ACTIVITY_MONO) < grace_seconds


async def yield_to_foreground(label: str, *, grace_seconds: float, max_wait: float = 600.0, poll: float = 2.0) -> float:
    """前景（/askai、插話）在用模型就等，回實際等了幾秒；等超過 `max_wait` 記一行、照常進行。

    給半夜的批次用：慢幾分鐘無所謂，群友在等人回話。刻意不叫 `note_foreground_activity()`：那會把插話壓住一段時間。
    """
    waited = 0.0
    while stream_busy() or foreground_recently_active(grace_seconds):
        if waited >= max_wait:
            logger.warning("%s 禮讓超過 %.0f 秒，仍照常進行", label, waited)
            break
        await _async_sleep(poll)
        waited += poll
    if waited:
        logger.info("%s 禮讓前景 %.0f 秒", label, waited)
    return waited
