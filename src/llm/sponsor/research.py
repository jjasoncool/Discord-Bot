"""交辦研究：乾爹在自己的乾爹串下單（題目）→ bot 報價 → 乾爹按確認 → 排隊交給 Hermes（一次一件，排在夜間工作前面）
→ 報告照原樣貼回那一串，加一行標題。

架構定位：AI 功能（`llm.sponsor`）。依賴 `services.hermes_jobs`（工作表、跑一件）、`services.claude_usage`（已用多少、
  每件花費、門檻的話）、`services.llm_service`（Claude 用不用得了）、`llm.storage.sponsor_store`（這串是誰的、用哪顆模型）、
  `llm.retrievers.web`（來源那一行）、`utils.hot_files`（給 Hermes 的規則）、`utils.discord_members`（誰是群主）、
  `sys_settings`（含授權表 `tool_access`）。貼回串裡由上層交進來（`post(thread_id, text)`），這裡不認 Discord 物件。
  上層：`commands.sponsor_commands`（`/research` 指令、確認與取消按鈕、刪串、啟動時叫 `recover` 並開工作者）。

介面：
- `Research(runner=, jobs=, threads=, ledger=, post=, settings=, now=)`：
  - `order(user_id, thread_id, topic)` → `Quote`（工作編號與報價的話）或 str（不收的原因）。
  - `confirm(job_id, user_id)`、`cancel(job_id, user_id)` → `Reply`（回給按的人的話、`final`：報價那一則要不要換成結果、
    拿掉按鈕；暫停、資料庫出錯、不是下單的人都不是 final，按鈕留著可以再按）。
  - `drop(job_id)`：報價貼不出去時把那張單取消、清題目。
  - `stop_for_thread(thread_id)`：串刪掉時，那串還沒開始的研究取消、清題目，跑著的叫停。
  - `run_forever()`：工作者，一次一件、跑完再拿下一件；`kick()` 叫醒它。
  - `recover()`：啟動時把上次跑到一半的標成中斷、在那一串說已花多少、收掉 Hermes 那邊；排著的照排。
- `Quote`、`Reply`；`RULES_PATH`：給 Hermes 的規則（`hermes_rules.txt`，每件當 instructions 交出去）。
- `research_tools(user_id)`：這件研究放行的工具（授權表 research 那列，Hermes 那邊的名字）。

規則：
- 收單與開跑都要：`claude_mode` 開著、最近十分鐘打 Claude 沒有失敗（連不上就不收單、排著的先不跑）；
  收單另外要 `sponsor_research_mode` 開著（關了不收新單，排著的照跑）。只在自己的乾爹串下單。
- 額度：剩的＝min(這位乾爹今天的上限−這期已用−自己的預留, 這期總額−這期全部已用−所有研究的預留)（上限與總額照
  `ClaudeLedger.budget_today`：總額是乾爹與夜間共用的，每人上限這期最後幾天會放寬）；預留＝還沒過期的報價與排著的研究
  算整個預算，跑著的算「預算−用量帳上這件已花的」（已花的已經在「已用」裡）。剩的不到 `research_min_usd` 就不收；
  預算＝min(`research_budget_usd`, 剩的)。確認時扣掉別人的預留再算一次，不夠就取消、夠但變少就把預算降下來。
- 狀態只往前走、用比對後更新（`HermesJobStore.update(expect=)`）：報價→排著（確認）、報價或排著→取消、排著→跑著
  （工作者搶到才跑）、跑著→做完／失敗／中斷。確認、取消、工作者撞在一起時只有一個成功。
- 報價 `research_quote_minutes` 分鐘內有效；過期沒確認的在收單、工作者每一輪、啟動時取消並清題目。
- 開跑前再看一次這一串還在、還是同一個人的（串刪了就取消、不跑）。給 Hermes 的題目前面加今天的日期，「最近」「上週」
  照今天換成日期範圍（表上的題目與報告標題照原樣）。放行的工具照授權表的 research 那列（下單的是群主算 owner、其他算
  sponsor）登記給轉送端點。
- 一次一件（Hermes 那邊夜間工作另外一件）；交辦研究排在夜間前面、先來先跑。開跑後出了任何錯（不是取消）都盡力收掉
  Hermes 那邊、標成失敗、在串裡說一句，不讓那件卡在「跑著」。
- 報告：只有 `JobResult.answered` 的才是報告（Hermes 說做完、有字、轉送端點沒記沒送成的原因、也沒被 Claude 擋下），
  照原樣貼、加一行標題；其他的說一句為什麼、已花多少。Hermes 遇到錯誤（額度用完、暫停、連不上）會自己收尾成一般的
  回答，只看狀態會把那段英文的錯誤說明當成報告貼出去；被叫停的 run 沒有報告。最後附本人新跨過的額度門檻、用到的 Claude 網搜來源。花費照 Hermes 那件記到的；結算沒寫完時
  改讀用量帳（以用量帳為準）。
- 題目只在跑完前留在表上（做完、失敗、中斷、取消、過期都清掉）；題目與報告都不進 log。
- 重啟：跑到一半的標成中斷（錢可能已經花了，所以不重跑），花多少從用量帳讀；排著的照排（還沒花錢）。
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

from llm.prompt.prompt_builder import today_label
from llm.retrievers.web import source_note
from llm.storage.sponsor_store import SponsorStore, SponsorStoreError
from llm.sponsor.thread_chat import REASON_PERSON_DAY_QUOTA, REASON_PERSON_QUOTA
from services.claude_usage import (SPONSOR, BudgetToday, Charge, LedgerError, get_ledger, notice_line, personal_notices,
                                   relaxed_next)
from services.hermes_jobs import (HermesJob, HermesJobs, HermesJobStore, HermesStoreError, JobSpec, interrupt_running,
                                  unspent_promises)
from sys_settings import switches, tool_access
from sys_settings.paths import PROMPTS_DIR
from sys_settings.sponsor_settings import SponsorSettings
from sys_settings.time_settings import APP_TZ
from utils import hot_files
from utils.discord_members import bot_owner_id

logger = logging.getLogger(__name__)

RULES_PATH = PROMPTS_DIR / "hermes_rules.txt"
#: 報告標題裡題目最多幾個字
_TITLE_CHARS = 30
#: 「最近」往回算幾天
_RECENT_DAYS = 14
#: 工作者暫停時（線上模型用不了）多久再看一次
_PAUSE_RECHECK_SECONDS = 60
#: 沒做完時跟乾爹說的原因（照 hermes_jobs 的結果狀態）
_UNFINISHED = {
    "timeout": "超過時間上限，被叫停了",
    "failed": "Hermes 沒做完（可能是花費到了上限，或線上模型連不上）",
    "cancelled": "被叫停了",
    "interrupted": "被叫停了",
    "lost": "Hermes 那邊斷線或重開了",
    "start_failed": "Hermes 沒能開始",
    "error": "bot 這邊出了錯",
}
#: Hermes 收尾了、但轉送端點記了沒送成的原因時跟乾爹說的（種類, 細節）；細節是 None 的那條是那個種類的預設
_FAILURE_REASONS = {
    ("claude_quota", "user"): REASON_PERSON_QUOTA,
    ("claude_quota", "user_today"): REASON_PERSON_DAY_QUOTA,
    ("claude_quota", None): "這期的 Claude 額度用完了",
    ("claude_unavailable", "job_budget"): "這件研究的預算用完了",
    ("claude_off", None): "線上模型暫停了",
}
_FAILURE_DEFAULT = "線上模型那邊出了錯"


def _unfinished_reason(status: str, failure: Optional[tuple[str, Optional[str]]], refusal: Optional[str]) -> str:
    """沒交出報告的原因：逾時、被叫停、斷線這類照狀態講；Hermes 自己收尾（做完或失敗）時看轉送端點記的被擋下與
    沒送成的原因，最能說明為什麼。"""
    if status not in ("completed", "failed"):
        return _UNFINISHED.get(status, "沒做完")
    if refusal is not None:
        return "被 Claude 的安全規則擋下了"
    if failure is not None:
        kind, detail = failure
        return _FAILURE_REASONS.get((kind, detail)) or _FAILURE_REASONS.get((kind, None)) or _FAILURE_DEFAULT
    return _UNFINISHED["failed"] if status == "failed" else "Hermes 沒交出報告"

Post = Callable[[int, str], Awaitable[Any]]


@dataclass(frozen=True)
class Quote:
    job_id: str
    text: str


@dataclass(frozen=True)
class Reply:
    text: str
    #: 報價那一則要不要換成這句、拿掉按鈕（暫停、出錯、不是下單的人都不是：按鈕留著可以再按）
    final: bool


def research_tools(user_id: Optional[str]) -> frozenset[str]:
    """交辦研究放行的工具（Hermes 那邊的名字）：授權表 research 那列，下單的是群主照 owner、其他照 sponsor（下單時已經確認
    是乾爹）。"""
    owner = bot_owner_id()
    who = tool_access.audience(owner=bool(owner) and str(user_id) == str(owner), sponsor=True)
    return tool_access.wire_names(tool_access.allowed_tools("research", who))


def dated_topic(topic: str, now: datetime) -> str:
    """交給 Hermes 的題目：前面加今天的日期，題目裡有「最近」「上週」就換成日期範圍（Hermes 不知道今天幾號）。"""
    lines = [f"今天是 {today_label(now)}。"]
    if "最近" in topic:
        lines.append(f"「最近」指 {(now - timedelta(days=_RECENT_DAYS)):%Y-%m-%d}～{now:%Y-%m-%d}。")
    if "上週" in topic or "上周" in topic:
        monday = (now - timedelta(days=now.weekday() + 7)).date()
        lines.append(f"「上週」指 {monday:%Y-%m-%d}～{monday + timedelta(days=6):%Y-%m-%d}。")
    return "\n".join(lines) + "\n\n" + topic


class Research:
    def __init__(self, *, runner: HermesJobs, jobs: Optional[HermesJobStore] = None,
                 threads: Optional[SponsorStore] = None, ledger: Any = None, post: Post,
                 settings: Optional[SponsorSettings] = None, now: Callable[[], datetime] = lambda: datetime.now(APP_TZ)):
        self.runner = runner
        self.jobs = jobs or HermesJobStore()
        self.threads = threads or SponsorStore()
        self._ledger = ledger
        self.post = post
        self.settings = settings or SponsorSettings()
        self.now = now
        self._wake = asyncio.Event()

    @property
    def ledger(self):
        return self._ledger or get_ledger()

    def kick(self) -> None:
        self._wake.set()

    # ── 能不能用 ──
    @staticmethod
    def _claude_blocked() -> Optional[str]:
        """線上模型用不了的原因（收單與開跑都看）；用得了回 None。"""
        from services import llm_service       # 用到才載：只要看 Claude 能不能送、最近連不連得上
        kind = llm_service.claude_ready_kind()
        if kind == "claude_off":
            return "線上模型暫停中，交辦研究先不收單。"
        if kind is not None:
            return "線上模型暫時用不了，交辦研究先不收單。"
        if llm_service.claude_unreachable():
            return "線上模型暫時連不上，交辦研究先不收單。"
        return None

    def _paused_reason(self) -> Optional[str]:
        if switches.current().sponsor_research_mode != "on":
            return "交辦研究暫停收單中。"
        return self._claude_blocked()

    # ── 額度 ──
    async def _reservations(self, *, exclude: Optional[str] = None) -> dict[Optional[str], float]:
        """每位乾爹的預留（還沒過期的報價、排著的算整個預算；跑著的算預算減掉用量帳上已花的）。夜間正在跑的那批也算進
        總額的預留（鍵是 None）：兩邊從同一個這期總額拿錢，不扣的話確認時看起來夠、跑到一半被總額擋下。"""
        fresh = self.now() - timedelta(minutes=self.settings.research_quote_minutes)
        return await unspent_promises(self.jobs, self.ledger, kinds=("research", "nightly"), quoted_after=fresh,
                                      exclude=exclude)

    async def _room(self, user_id: str, *, exclude: Optional[str] = None) -> tuple[float, float, BudgetToday]:
        """（這位乾爹還能用的, 這期總額還能用的, 今天的額度）：都扣掉排著、跑著的研究與夜間那批還沒花完的預留。"""
        today = await self.ledger.abudget_today()
        reserved = await self._reservations(exclude=exclude)
        mine = today.person_usd - await self.ledger.aspent(SPONSOR, user_id) - reserved.get(user_id, 0.0)
        pool = today.total_usd - today.spent_usd - sum(reserved.values())
        return mine, pool, today

    async def _available(self, user_id: str, *, exclude: Optional[str] = None) -> float:
        mine, pool, _today = await self._room(user_id, exclude=exclude)
        return min(mine, pool)

    async def _expire_quotes(self) -> None:
        before = self.now() - timedelta(minutes=self.settings.research_quote_minutes)
        try:
            await asyncio.to_thread(self.jobs.expire_quotes, before, self.now())
        except HermesStoreError as exc:
            logger.warning("交辦研究：過期的報價清不掉：%s", exc)

    # ── 下單 ──
    async def order(self, user_id: int, thread_id: int, topic: str) -> Quote | str:
        topic = (topic or "").strip()
        if not topic:
            return "題目是空的。"
        paused = self._paused_reason()
        if paused:
            return paused
        try:
            thread = await asyncio.to_thread(self.threads.get, thread_id)
        except SponsorStoreError as exc:
            logger.warning("交辦研究：查不到 %s 是誰的串：%s", thread_id, exc)
            return "⚠️ 暫時查不到這一串，請稍後再試。"
        if thread is None or thread.owner_id != user_id:
            return "交辦研究要在你自己的乾爹串裡下單。"
        uid = str(user_id)
        await self._expire_quotes()
        try:
            mine, pool, today = await self._room(uid)
            available = min(mine, pool)
            ahead = len(await asyncio.to_thread(self.jobs.with_status, "queued"))
        except (LedgerError, HermesStoreError) as exc:
            logger.warning("交辦研究：讀不到額度或佇列：%s", exc)
            return "⚠️ 額度暫時查不到，請稍後再試。"
        if available < self.settings.research_min_usd:
            left = (f"剩 ${max(available, 0.0):.2f}，排著、還沒確認的研究已經先預留；"
                    f"一件至少要 ${self.settings.research_min_usd:.2f}")
            if today.relaxed and mine < self.settings.research_min_usd <= pool:
                # 放寬的最後幾天上限每天重算：只有個人上限擋住、這期總額還夠一件時，跟提醒、開串同一個說法；
                # 兩邊都不夠時是這期的錢不夠，講這期
                return f"你今天的乾爹額度不夠交辦研究了（{left}）。{relaxed_next(today.last_day, today.base_person_usd)}"
            return f"這期的額度不夠交辦研究了（{left}）。"
        budget = min(self.settings.research_budget_usd, available)
        job_id = f"job-{uuid.uuid4()}"
        job = HermesJob(job_id=job_id, kind="research", workspace=SPONSOR, user_id=uid, thread_id=thread_id,
                        model=thread.model, status="quoted", topic=topic, budget_usd=budget,
                        max_seconds=self.settings.research_max_seconds, created_at=self.now())
        try:
            await asyncio.to_thread(self.jobs.add, job)
        except HermesStoreError as exc:
            logger.warning("交辦研究：工作表寫不進去：%s", exc)
            return "⚠️ 這次沒收到單，請稍後再試。"
        minutes = self.settings.research_max_seconds // 60
        text = (f"交辦研究：一般花 {self.settings.research_estimate} 美元，這件最多 ${budget:.2f}、{minutes} 分鐘"
                f"（照實際用量扣）。前面還有 {ahead} 件。按「確認交辦」才開始，{self.settings.research_quote_minutes} 分鐘內有效。")
        return Quote(job_id=job_id, text=text)

    async def drop(self, job_id: str) -> None:
        try:
            await asyncio.to_thread(self.jobs.update, job_id, expect="quoted", status="cancelled", topic=None,
                                    finished_at=self.now())
        except HermesStoreError as exc:
            logger.warning("交辦研究：%s 的報價取消不了：%s", job_id, exc)

    async def _own(self, job_id: str, user_id: int) -> Optional[HermesJob]:
        job = await asyncio.to_thread(self.jobs.get, job_id)
        return job if job is not None and job.user_id == str(user_id) and job.kind == "research" else None

    async def confirm(self, job_id: str, user_id: int) -> Reply:
        try:
            job = await self._own(job_id, user_id)
            if job is None:
                return Reply("只有下單的人能確認。", final=False)
            if job.status != "quoted":
                return Reply("這張單已經確認或取消過了。", final=True)
            if self.now() - job.created_at > timedelta(minutes=self.settings.research_quote_minutes):
                await asyncio.to_thread(self.jobs.update, job_id, expect="quoted", status="cancelled", topic=None,
                                        finished_at=self.now())
                return Reply("這張報價過期了，請重新下單。", final=True)
            paused = self._paused_reason()
            if paused:
                return Reply(paused, final=False)
            available = await self._available(str(user_id), exclude=job_id)
            if available < self.settings.research_min_usd:
                await asyncio.to_thread(self.jobs.update, job_id, expect="quoted", status="cancelled", topic=None,
                                        finished_at=self.now())
                return Reply(f"額度不夠了（剩 ${max(available, 0.0):.2f}），這張單取消了，沒有扣額度。", final=True)
            fields: dict[str, Any] = {"status": "queued"}
            if available < job.budget_usd:
                fields["budget_usd"] = available
            if not await asyncio.to_thread(self.jobs.update, job_id, expect="quoted", **fields):
                return Reply("這張單已經確認或取消過了。", final=True)
            ahead = await asyncio.to_thread(self.jobs.queued_before, job_id)
        except (HermesStoreError, LedgerError) as exc:
            logger.warning("交辦研究：確認時讀寫失敗 job=%s：%s", job_id, exc)
            return Reply("⚠️ 這次沒確認成，請稍後再按一次。", final=False)
        self.kick()
        lowered = f"（額度變少了，這件最多 ${available:.2f}）" if "budget_usd" in fields else ""
        return Reply(f"已排進去{lowered}，前面還有 {ahead} 件；做完會把報告貼在這一串。", final=True)

    async def cancel(self, job_id: str, user_id: int) -> Reply:
        try:
            job = await self._own(job_id, user_id)
            if job is None:
                return Reply("只有下單的人能取消。", final=False)
            done = await asyncio.to_thread(self.jobs.update, job_id, expect=("quoted", "queued"), status="cancelled",
                                           topic=None, finished_at=self.now())
        except HermesStoreError as exc:
            logger.warning("交辦研究：取消時讀寫失敗 job=%s：%s", job_id, exc)
            return Reply("⚠️ 這次沒取消成，請稍後再按一次。", final=False)
        if not done:
            return Reply("已經開始或結束了，取消不了。", final=True)
        return Reply("已取消，沒有扣額度。", final=True)

    async def stop_for_thread(self, thread_id: int) -> None:
        """串刪掉時：還沒開始的取消、清題目；跑著的叫停（工作者收尾時串已經不在，結果只寫表）。"""
        try:
            running = await asyncio.to_thread(self.jobs.cancel_for_thread, thread_id, self.now())
        except HermesStoreError as exc:
            logger.warning("交辦研究：串 %s 刪掉時，它的研究取消不了：%s", thread_id, exc)
            return
        for job in running:
            await self.runner.stop(job.job_id)

    # ── 工作者 ──
    async def run_forever(self) -> None:
        while True:
            # 先清再查：查的時候有人確認（kick）就會留著，查完沒有也不會漏掉
            self._wake.clear()
            await self._expire_quotes()
            try:
                job = await asyncio.to_thread(self.jobs.next_queued)
            except HermesStoreError as exc:
                logger.warning("交辦研究：讀不到佇列，一分鐘後再試：%s", exc)
                await asyncio.sleep(60)
                continue
            if job is None or job.kind != "research":
                await self._wake.wait()
                continue
            blocked = self._claude_blocked()
            if blocked:
                logger.info("交辦研究：線上模型用不了，排著的先不跑")
                try:
                    await asyncio.wait_for(self._wake.wait(), _PAUSE_RECHECK_SECONDS)
                except asyncio.TimeoutError:
                    pass
                continue
            try:
                await self.run_one(job)
            except HermesStoreError as exc:
                logger.warning("交辦研究：%s 開始前工作表寫不進去，一分鐘後再試：%s", job.job_id, exc)
                await asyncio.sleep(60)

    async def run_one(self, job: HermesJob) -> None:
        try:
            thread = await asyncio.to_thread(self.threads.get, job.thread_id) if job.thread_id is not None else None
        except SponsorStoreError as exc:
            raise HermesStoreError(f"查不到串：{exc}") from exc
        if thread is None or str(thread.owner_id) != job.user_id:
            # 串刪了（或換人了）：不跑、不扣錢
            await asyncio.to_thread(self.jobs.update, job.job_id, expect="queued", status="cancelled", topic=None,
                                    finished_at=self.now())
            logger.info("交辦研究 %s 的串不在了，取消", job.job_id)
            return
        if not await asyncio.to_thread(self.jobs.update, job.job_id, expect="queued", status="running",
                                       started_at=self.now()):
            return    # 被取消了，或別的工作者拿走了
        run_id: list[str] = []

        async def save_run_id(value: str) -> None:
            run_id.append(value)
            try:
                await asyncio.to_thread(self.jobs.update, job.job_id, run_id=value)
            except HermesStoreError as exc:   # 只有重啟時收掉 Hermes 那邊要用；記不進去不影響這一件
                logger.warning("交辦研究：%s 的 run id 記不進工作表：%s", job.job_id, exc)

        try:
            spec = JobSpec(job_id=job.job_id, charge=Charge(SPONSOR, "research", user_id=job.user_id, ref=job.job_id),
                           model=job.model, budget_usd=job.budget_usd, max_seconds=job.max_seconds,
                           input=dated_topic(job.topic or "", self.now()),
                           instructions=hot_files.read_text(RULES_PATH, label="交辦研究規則") or None,
                           allowed_tools=research_tools(job.user_id))
            result = await self.runner.run(spec, on_started=save_run_id)
            spent = result.spent_usd if result.cost_complete else await self._ledger_spent(job.job_id, result.spent_usd)
            done = result.answered
            report = self._report(job, result.output if done else None,
                                  _unfinished_reason(result.status, result.failure, result.refusal), spent,
                                  result.notices, result.sources)
            status, outcome = ("done" if done else "failed"), result.status
        except asyncio.CancelledError:
            raise
        except Exception:  # 邊界：開跑後出了任何錯都要收尾，不讓這件卡在「跑著」、額度一直被預留
            logger.exception("交辦研究 %s 跑的時候出錯", job.job_id)
            await self.runner.cleanup(job.job_id, run_id=run_id[0] if run_id else None)
            spent = await self._ledger_spent(job.job_id, 0.0)
            report = self._report(job, None, _UNFINISHED["error"], spent, [], [])
            status, outcome = "failed", "error"
        try:
            await asyncio.to_thread(self.jobs.update, job.job_id, expect="running", status=status, topic=None,
                                    spent_usd=spent, result=outcome, finished_at=self.now())
        except HermesStoreError as exc:   # 報告照貼；這一列留在 running，下次重啟會標成中斷
            logger.warning("交辦研究：%s 的結果寫不進工作表：%s", job.job_id, exc)
        logger.info("交辦研究 %s 結束 status=%s usd=%.4f", job.job_id, outcome, spent)
        await self._post(job, report)

    def _report(self, job: HermesJob, output: Optional[str], reason: str, spent: float, notices, sources) -> str:
        """貼回串裡的那則：`output` 是報告（能當報告的才給），None 就說 `reason` 與已花多少。"""
        title = (job.topic or "").strip().splitlines()[0][:_TITLE_CHARS] if job.topic else ""
        if output is not None:
            body = f"**交辦研究：{title}**\n{output.strip()}"
        else:
            body = f"**交辦研究：{title}**\n這次研究沒做完：{reason}。已花 ${spent:.2f}。"
        notes = [notice_line(n) for n in personal_notices(notices, job.user_id)]
        if sources:
            notes.append(source_note(sources))
        return body + "".join(f"\n-# {note}" for note in notes)

    async def _ledger_spent(self, job_id: str, fallback: float) -> float:
        try:
            return (await self.ledger.aspent_by_refs([job_id])).get(job_id, fallback)
        except LedgerError as exc:
            logger.warning("交辦研究：讀不到 %s 的花費：%s", job_id, exc)
            return fallback

    async def _post(self, job: HermesJob, text: str) -> None:
        if job.thread_id is None:
            return
        try:
            await self.post(job.thread_id, text)
        except Exception as exc:  # 邊界：串被刪了、沒權限都只記一筆，工作表已經記好結果
            logger.warning("交辦研究：%s 的結果貼不回串 %s：%s", job.job_id, job.thread_id, exc)

    # ── 重啟 ──
    async def recover(self) -> None:
        try:
            interrupted = await interrupt_running(self.jobs, self.runner, kind="research", now=self.now(),
                                                  spent=lambda job: self._ledger_spent(job.job_id, job.spent_usd))
        except HermesStoreError as exc:
            logger.warning("交辦研究：啟動時讀不到工作表：%s", exc)
            interrupted = []
        for job, spent in interrupted:
            logger.info("交辦研究 %s 因為重啟中斷 usd=%.4f", job.job_id, spent)
            await self._post(job, f"研究中斷（bot 重新啟動），已花 ${spent:.2f}。")
        await self._expire_quotes()
        self.kick()
