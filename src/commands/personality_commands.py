"""人格測試、日記與夜間資料庫的管理指令：/persona_agent_test、/ai_diary，以及主控台「AI」畫面叫的本體。

架構定位：介面層（commands）的 cog。
  上層：`discord_bot` 的 COMMAND_MODULES 載入；主控台 `commands.admin_console` 照 cog 名字（`AI_COG`）用 `get_cog` 取來叫，
  不 import 這裡。
  下層：persona agent（`llm.persona.agent`）、日記（`llm.ambient.ambient_diary`）、夜間資料庫（`llm.storage.knowledge_store`、
  `llm.ambient.ambient_knowledge`）、`utils.discord_members`（權限、私訊裡找伺服器）、
  `utils.dm_notifier`（人格測試的結果）、`utils.owner_alerts`（手動晚上那輪的結果）、`utils.background_tasks`。

介面：
- `PersonalityCommands.start_persona_test(interaction, target, model=, save=) -> str`：在背景對一位成員跑 persona agent、
  結果私訊發起人，回「開始跑了」那段；`run_persona_test` 是 /persona_agent_test 那條路。
- `PersonalityCommands.write_diary_now() -> str`：立即寫今天的日記，回結果一句；`run_diary` 是 /ai_diary 那條路。
- `PersonalityCommands.knowledge_promoted(now=)`：近 `KNOWLEDGE_RECENT_DAYS` 天自動升的詞義（`PromotedSense` 清單）；
  照跑不寫時回 `WouldPromote`，開關都關著或讀不到回一句。
- `PersonalityCommands.knowledge_comparisons()`：讀取本地與線上同題試跑的成對紀錄。
- `PersonalityCommands.revert_knowledge(sense_id) -> str`：群主退回一條，回結果一句。
- `PersonalityCommands.start_knowledge_evening() -> str`：在背景跑一次夜間資料庫晚上那輪（跟 01:00 排程同一個
  `ambient_knowledge.run_evening`），回「開始了」或不跑的原因一句；做完私訊群主一行結果。

規則：
- 權限由呼叫端先查（指令入口要管理員，主控台只放群主）；人格測試的結果送出前再查一次。
- 給主控台的都是「結果一句」或清單，畫面由主控台自己畫。
- 夜間資料庫的開關都關著時不讀、不建表（`ambient_knowledge.switched_off()`）。

例外與決策：
- 人格測試一定跑在 bot 的行程裡：agent 和 /askai、插話靠行程內的鎖輪流，另開行程跑時鎖各自一份，禮讓就失效。
- 人格測試的結果用私訊送：它會禮讓前景、常跑超過互動 token 的 15 分鐘。
- 人格測試指定的模型是從設定檔換下來的就不跑、講明：請求拿到閘門時會被轉給新的主模型，測到的不是指定的那顆。
- 手動跑晚上那輪只能在 bot 的行程裡：它經 Hermes 打線上模型，bot 的轉送端點只認這個行程登記過的工作，另開行程跑會被擋。
  `run_evening` 碰到開關關著、線上模型的總開關關著、夜間不讀的頻道沒設會自己不跑，這裡先擋下、在主控台直接講原因；
  已經有一輪在跑時也不排隊：排在後面的那輪要等幾十分鐘才動，群主看不出為什麼。
- 手動晚上那輪的結果私訊用夜間資料庫那一種（`ambient_knowledge.ALERT_KIND`）、另一把 key：跟晚上那輪失敗的警報同一把的話，
  結果那一行會把還沒處理的失敗警報解除。
"""
import asyncio
import io
import json
import logging
from datetime import datetime, timedelta
from typing import NamedTuple

import discord
from discord import app_commands
from discord.ext import commands

from llm.ambient import ambient_knowledge
from llm.storage.knowledge_store import KnowledgeStore, KnowledgeStoreError
from sys_settings import switches
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts
from utils.background_tasks import spawn
from utils.discord_members import home_guild, no_home_guild_reason, require_access
from utils.dm_notifier import send_dm

logger = logging.getLogger(__name__)


#: 主控台「本週新升的知識」往回看幾天、每條的內文（解釋接群裡的用法）截幾個字。250 字放得下兩欄各自的上限加接句的字：
#: 群主要看得完才判斷得了退不退回。一頁 10 條、每條連開頭最長約 310 字，合起來約 3100 字，在主控台一段文字的上限
#: （3600 字，新版版面一則 4000 字）以內
KNOWLEDGE_RECENT_DAYS = 7
KNOWLEDGE_LINE_CHARS = 250
KNOWLEDGE_OFF = "夜間資料庫的開關都關著，還沒有會升級的條目。"
#: 手動晚上那輪的結果私訊那一行的 key（夜間資料庫那一種；晚上那輪失敗的警報是 evening）
KNOWLEDGE_EVENING_KEY = "manual_evening"
#: 執行紀錄的開始時刻是資料庫的時鐘、`RoundOutcome.at` 是 bot 的：往前多抓一點才不會因為兩邊差幾秒找不到那一列
_RUN_LOOKBACK = timedelta(minutes=5)
_MODE_WORD = {"on": "寫入", "dry_run": "照跑不寫"}


class PromotedSense(NamedTuple):
    """主控台清單的一條：詞義 id（退回用）、詞、一行說明（類別、幾點升的、解釋與群裡的用法）。"""
    sense_id: int
    term: str
    line: str


def _knowledge_text(meaning: str, group_usage: str) -> str:
    """清單上一條的內文：跟白天帶進對話的同一個組法（`ambient_knowledge.gist`：解釋在前、群裡的用法在後），群主看到的
    就是模型先讀到的那段；超過 `KNOWLEDGE_LINE_CHARS` 字截掉。"""
    text = ambient_knowledge.gist(meaning, group_usage)
    return text if len(text) <= KNOWLEDGE_LINE_CHARS else text[:KNOWLEDGE_LINE_CHARS].rstrip() + "…"


class WouldPromote(str):
    """照跑不寫時晚上那輪記下「會升」的那段文字（沒寫進資料庫，沒有退回鈕）。主控台看 `dry_run` 換說明那一行：開關是 on、
    但開寫入的守門還在照跑不寫時，畫面也要說是照跑不寫（主控台不 import 這裡，照屬性認）。"""
    dry_run = True


class PersonalityCommands(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._extract_tasks: set[asyncio.Task] = set()
        self.knowledge_store: KnowledgeStore | None = None   # 第一次用到才建；測試換成替身
        self._evening_task: asyncio.Task | None = None       # 手動晚上那輪：連按兩次時第二次看得到第一次還在跑

    def _track_task(self, task: asyncio.Task) -> None:
        self._extract_tasks.add(task)

        def _cleanup(done_task: asyncio.Task) -> None:
            self._extract_tasks.discard(done_task)

        task.add_done_callback(_cleanup)


    @app_commands.command(
        name="persona_agent_test",
        description="測試人格 Agent（管理員限定，只跑一人；預設不寫入資料庫）",
    )
    @app_commands.describe(
        target="要分析的成員",
        model="指定模型（不填則跟夜間批次一樣：personality_model，未設才用主 model）",
        save="是否寫入 persona_agent 版本表（預設否，只看結果不留痕）",
    )
    async def persona_agent_test_cmd(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        model: str | None = None,
        save: bool = False,
    ):
        """對單一成員跑一次 persona agent（除錯入口）。

        **為什麼一定要有這個指令**：agent 走 `stream_exclusive()` 那把 process 內的
        全域鎖來跟 /askai、插話 協調「一次只做一件事」。用 `docker exec` 在旁邊的
        process 跑，鎖是各自一份 → 禮讓機制完全失效、與插話正面對撞（實測：共用 KV
        池被瓜分導致 context 超限、吞吐 33→7 tok/s）。**必須跑在 bot 自己的 process 內**
        才測得到真實行為，這個指令就是那個入口。每晚批次排程上線後也是手動抽查的工具。

        預設只回報與寫 log、不碰任何資料表；`save=True` 時跟夜間批次走同一條路徑，
        寫入版本表與 runs 表。模型不指定時也跟夜間批次用同一個，結果才代表 04:00 的行為。
        """
        if not await require_access(interaction, admin_only=True):   # 不在伺服器、不是管理員都在這裡擋
            return
        await self.run_persona_test(interaction, target, model, save)

    async def run_persona_test(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        model: str | None = None,
        save: bool = False,
    ) -> None:
        """/persona_agent_test 那條路：先 defer 再回「開始跑了」；權限由呼叫端檢查（管理員）。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(await self.start_persona_test(interaction, target, model, save), ephemeral=True)

    async def start_persona_test(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        model: str | None = None,
        save: bool = False,
    ) -> str:
        """對單一成員跑一次 persona agent 的本體：在背景跑、結果私訊發起人；回要給人看的「開始跑了」那段
        （主控台寫在畫面上、指令回訊息）。權限由呼叫端檢查；私訊裡用 bot 唯一的伺服器（主控台從私訊叫）。"""
        guild = home_guild(interaction)
        if guild is None:
            return no_home_guild_reason(interaction.client)

        from llm.persona.agent import agent as persona_agent
        from llm.persona.agent import tools as persona_tools

        from sys_settings.llm_settings import (
            LLMServiceSettings,
            load_llm_runtime_config,
            replaced_model,
        )
        config_path = LLMServiceSettings().llm_runtime_model_path
        runtime_config = load_llm_runtime_config(config_path)
        if model and (retired := replaced_model(model, path=config_path)) is not None:
            # 指定的是換下來的模型：拿到閘門時會被轉給新的主模型（或不送），測到的不是它；只有這裡會明確指定一顆不是角色的對話模型
            where = f"會被轉給 {retired.successor}" if retired.successor else "不會送出"
            return (f"⚠️ {model} 已經換下來（主模型現在是 {runtime_config.model}），測試{where}、測不到它；"
                    "要測它先在主控台「模型」換回來。")
        target_model = model or runtime_config.personality_model or runtime_config.model
        user_id = str(target.id)
        guild_id = guild.id

        async def _run_and_report() -> None:
            from llm.persona.agent.batch import load_nickname_note
            from llm.persona.member_names import member_names_from_guild

            ctx = persona_tools.ToolContext.build(
                guild_id=guild_id,
                allowed_ids=[user_id],   # 白名單只放這一人，工具層會擋掉其他查詢
                # 跟每晚批次附同一份名字表，手動跑的結果才代表晚上會寫出什麼
                nickname_note=await load_nickname_note(
                    guild_id, target_id=user_id,
                    member_names=member_names_from_guild(guild),
                ),
            )
            try:
                run, validated = await persona_agent.run_and_persist(
                    user_id=user_id, guild_id=guild_id, ctx=ctx,
                    model=target_model,
                    run_id=f"test-{interaction.id}",
                    save=save,
                )
            except Exception as exc:
                logger.error("persona_agent_test 失敗: %s", exc, exc_info=True)
                await self._report_agent_result(interaction, target, None, str(exc))
                return

            # 完整結果一律進 log：Discord 有長度限制、followup token 也只有 15 分鐘，
            # 跑久了送不出去也不能讓結果消失
            logger.info(
                "persona_agent_test 結果 target=%s status=%s steps=%d tools=%d "
                "tokens≈%d %.0fs diff=%s",
                user_id, run.status, run.steps, len(run.trace),
                run.estimated_tokens, run.duration_ms / 1000,
                json.dumps(run.diff, ensure_ascii=False) if run.diff else None,
            )
            await self._report_agent_result(
                interaction, target, run, None, validated=validated, saved=save
            )

        task = asyncio.create_task(_run_and_report())
        self._track_task(task)
        return (f"🔬 persona agent 開始跑 **{target.display_name}**（model=`{target_model}`）\n"
                f"會禮讓 /askai 與插話，白天可能要等上一段時間。\n"
                f"**結果會私訊給你** —— interaction token 只有 15 分鐘，這支常跑更久。")

    async def _report_agent_result(
        self,
        interaction: discord.Interaction,
        target: discord.Member,
        run,
        error: str | None,
        *,
        validated=None,
        saved: bool = False,
    ) -> None:
        """把 agent 結果私訊給發起人；送不出去只記 log，不讓例外往外炸。

        **為什麼用 DM 而不是 followup**：interaction token 只有 15 分鐘，而這支 agent
        會禮讓 /askai 與插話，實測跑過 34 分鐘——結果只能吞掉（實際發生過
        `401 Invalid Webhook Token`）。DM 沒有時限，而且同樣只有發起人看得到。

        **為什麼送出前要再驗一次管理員**：權限檢查在指令入口做過，但那是幾十分鐘前的事。
        中間權限被移除的話，結果就不該再送過去——內容含成員的完整發言證據。
        縱深防禦：入口擋一次、出口再擋一次，兩處都用同一支 `require_access`。
        """
        if error is not None:
            summary = f"❌ persona agent 執行失敗：`{error[:300]}`"
            attachment = None
        else:
            icon = {"ok": "✅", "context_exceeded": "🈵", "max_steps": "⏱️"}.get(
                run.status, "⚠️"
            )
            tool_lines = "\n".join(
                f"  step{t.step} {t.tool} {t.arguments[:60]} ({t.elapsed_ms}ms)"
                for t in run.trace
            ) or "  （沒有任何工具呼叫）"
            summary = (
                f"{icon} **{target.display_name}** status=`{run.status}` "
                f"steps={run.steps} 工具={len(run.trace)} "
                f"tokens≈{run.estimated_tokens} 耗時={run.duration_ms / 1000:.0f}s\n"
                f"```\n{tool_lines[:1200]}\n```"
            )
            if run.thinking_exhausted:
                summary += "\n⚠️ thinking 把 context 或輸出上限想光，本次未經深思（品質要打折看）"
            details = ""
            if validated is not None:
                summary += (
                    f"\n驗證：通過 **{len(validated.accepted)}** 項／拒絕 "
                    f"{len(validated.rejected)} 項｜證據 {validated.evidence_claimed} 個、"
                    f"假 {validated.evidence_bogus} 個（幻覺率 {validated.hallucination_rate}）"
                )
                if validated.skip_reason:
                    summary += f"\n未寫入版本：{validated.skip_reason}"
                for rej in validated.rejected[:3]:
                    details += f"\n  ✗ {rej['change'].get('trait')}：{rej['why'][:90]}"
                # 同一項被交代多次時落選／併入的（不算退件，但除錯時要看得到）
                superseded = (validated.ref_accounting or {}).get("superseded") or []
                for sup in superseded[:3]:
                    details += f"\n  ↺ {sup['change'].get('trait')}：{sup['why'][:90]}"
            summary += f"\n寫入版本表：{'是' if saved else '否（dry-run）'}"
            if run.error:
                summary += f"\nerror: `{run.error[:200]}`"
            # 細節放最後：訊息超過私訊上限時是從尾巴截，被切掉的只會是細節、不會是上面的狀態
            summary += details
            attachment = None
            if run.diff is not None:
                payload = json.dumps(run.diff, ensure_ascii=False, indent=2)
                attachment = discord.File(
                    io.BytesIO(payload.encode("utf-8")),
                    filename=f"persona_diff_{target.id}.json",
                )

        # 出口再驗一次管理員（沿用入口那支 require_access，不另寫判斷；從私訊主控台發起的只有群主）
        if not await require_access(interaction, admin_only=True, allow_dm=True):
            logger.warning(
                "persona_agent_test 結果不送出：發起人 %s 已非管理員", interaction.user
            )
            return

        if not await send_dm(interaction.user, content=summary[:1900], file=attachment):
            logger.warning(
                "persona_agent_test 結果無法私訊（可能對方關閉 DM）；結果已寫入 log"
            )

    @app_commands.command(
        name="ai_diary", description="立即產生並發布 AI 今日日記（管理員限定）"
    )
    async def ai_diary_cmd(self, interaction: discord.Interaction):
        """手動觸發每日日記（不必等到午夜）；用來測試與臨時補發。"""
        if not await require_access(interaction, admin_only=True):   # 不在伺服器、不是管理員都在這裡擋，回只有本人看得到的訊息
            return
        await self.run_diary(interaction)

    async def run_diary(self, interaction: discord.Interaction) -> None:
        """/ai_diary 那條路：先 defer 再回結果；權限由呼叫端檢查（管理員）。"""
        await interaction.response.defer(ephemeral=True, thinking=True)
        await interaction.followup.send(await self.write_diary_now(), ephemeral=True)

    async def write_diary_now(self) -> str:
        """立即寫今天日記的本體：產生並發到日記頻道，回要給人看的結果一句（沒寫成的原因在 log）。主控台與指令共用。"""
        from llm.ambient.ambient_diary import run_daily_reflection
        try:
            diary = await run_daily_reflection(self.bot)
        except Exception as exc:  # 邊界：手動觸發的一次日記；失敗要回給人看，不能讓呼叫端等不到結果
            logger.error("手動 AI 日記失敗: %s", exc, exc_info=True)
            diary = None
        return "🖊️ 今天的日記寫好、發到日記頻道了。" if diary else "⚠️ 沒寫成——可能未設定 AI 日記頻道、或生成失敗（看 log）。"

    def _knowledge(self) -> KnowledgeStore:
        if self.knowledge_store is None:
            self.knowledge_store = KnowledgeStore()
        return self.knowledge_store

    async def knowledge_comparisons(self) -> list[dict] | str:
        """只讀兩邊都完成的試跑，查看與翻頁都不重新查證。"""
        if ambient_knowledge.switched_off():
            return "夜間資料庫的開關都關著，暫不讀取試跑結果。"
        try:
            return await ambient_knowledge.comparison_pairs(self._knowledge())
        except KnowledgeStoreError as exc:
            logger.warning("主控台：同題比對讀不到：%s", exc)
            return "⚠️ 同題比對的執行紀錄讀不到，請稍後再試。"

    async def knowledge_promoted(self, *, now: datetime | None = None) -> list[PromotedSense] | str:
        """近 `KNOWLEDGE_RECENT_DAYS` 天夜間查證後自動升成可信的詞義，新的在前；主控台列給群主退回。
        開關都關著（不讀、不建表）或讀不到（原因在 log）時回要顯示的一句。照跑不寫時資料庫裡沒有新升的，改回 `WouldPromote`：
        近幾天晚上那輪記下「會升」的條目（沒寫進去，沒有退回鈕）。照跑不寫的時候有兩種：開關是 dry_run，或開關是 on、但開寫入
        的守門（照跑不寫的晚數不夠）讓最近一輪還在照跑不寫，這時這週也還沒有新升的。"""
        if ambient_knowledge.switched_off():
            return KNOWLEDGE_OFF
        since = (now or datetime.now(APP_TZ)) - timedelta(days=KNOWLEDGE_RECENT_DAYS)
        mode = switches.current().knowledge_mode
        if mode == "dry_run":
            return await self._would_promote(since)
        try:
            rows = await asyncio.to_thread(self._knowledge().promoted_since, since)
            runs = (await asyncio.to_thread(self._knowledge().runs_since, since, kinds=("evening",), detail=True)
                    if not rows and mode == "on" else [])
        except KnowledgeStoreError as exc:
            logger.warning("主控台：本週新升的知識讀不到：%s", exc)
            return "⚠️ 夜間資料庫讀不到（看 log）。"
        if runs and runs[-1].get("mode") == "dry_run":
            return self._would_promote_text(runs)
        entries = []
        for row in rows:
            when = row["promoted_at"].astimezone(APP_TZ)
            label = ambient_knowledge.category_label(row["category"])
            entries.append(PromotedSense(int(row["sense_id"]), str(row["term"]),
                                         f"{row['term']}（{label}，{when:%m/%d %H:%M} 升）："
                                         f"{_knowledge_text(row['meaning'], row['group_usage'])}"))
        return entries

    async def _would_promote(self, since: datetime) -> str:
        """照跑不寫的晚上那輪記在執行紀錄裡「會升」的條目，一條一行。"""
        try:
            runs = await asyncio.to_thread(self._knowledge().runs_since, since, kinds=("evening",), detail=True)
        except KnowledgeStoreError as exc:
            logger.warning("主控台：照跑不寫的結果讀不到：%s", exc)
            return "⚠️ 夜間資料庫讀不到（看 log）。"
        return self._would_promote_text(runs)

    @staticmethod
    def _would_promote_text(runs: list[dict]) -> WouldPromote:
        lines = []
        for run in reversed(runs):
            if run.get("mode") != "dry_run":
                continue
            when = run["started_at"].astimezone(APP_TZ)
            for item in (run.get("detail") or {}).get("items") or []:
                if not isinstance(item, dict) or not item.get("promote"):
                    continue
                text = _knowledge_text(str(item.get("meaning") or ""), str(item.get("usage") or ""))
                label = ambient_knowledge.category_label(str(item.get("category") or ""))
                lines.append(f"{len(lines) + 1}. {item.get('term')}（{label}，{when:%m/%d} 照跑不寫）：{text}")
        if not lines:
            return WouldPromote(f"照跑不寫：近 {KNOWLEDGE_RECENT_DAYS} 天沒有會升的條目。")
        return WouldPromote("照跑不寫的結果（還沒寫進資料庫，所以沒有退回鈕）：\n" + "\n".join(lines))

    async def revert_knowledge(self, sense_id: int) -> str:
        """群主退回一條：只改狀態（列留著，之後也不再當候選重查），白天比對下一則起就不帶；回給人看的結果一句。"""
        if ambient_knowledge.switched_off():
            return KNOWLEDGE_OFF
        try:
            changed = await asyncio.to_thread(self._knowledge().set_sense_status, sense_id, "reverted", actor="manual")
        except KnowledgeStoreError as exc:
            logger.warning("主控台：退回知識 #%s 失敗：%s", sense_id, exc)
            return "⚠️ 退回失敗：資料庫讀寫不到（看 log）。"
        if not changed:
            return "⚠️ 找不到這一條，可能已經不在了。"
        ambient_knowledge.invalidate([sense_id])
        logger.info("主控台：群主退回知識 #%s", sense_id)
        return "↩️ 退回了，下一則訊息起不會再帶這條解釋。"

    async def start_knowledge_evening(self) -> str:
        """主控台「立即查證新詞」：不跑的話回原因；要跑就在背景跑 `run_evening`（不給時段結束，它自己從現在起算兩小時），
        回「開始了」那句，做完私訊群主一行。"""
        if switches.current().knowledge_mode not in ("dry_run", "on"):
            return "⚠️ 夜間資料庫的開關 knowledge_mode 關著，新詞查證不會跑。"
        provider = getattr(switches.current(), "knowledge_provider", "claude")
        if not ambient_knowledge.provider_enabled(provider):
            label = "OpenAI" if provider == "openai" else "Claude"
            return f"⚠️ {label} 的總開關 {provider}_mode 關著，新詞查證不會跑。"
        if ambient_knowledge.collecting() is None:
            return "⚠️ 還沒設夜間不讀的頻道（主控台「頻道設定」），新詞查證不會跑。"
        if ambient_knowledge.round_running() or (self._evening_task is not None and not self._evening_task.done()):
            return "⏳ 夜間資料庫已經有一輪在跑（新詞查證、新聞整理、本地補寫或同題試跑），等它做完再按。"
        self._evening_task = spawn(self._run_evening_and_tell(), name="主控台手動晚上那輪")
        return "🔎 新詞查證開始了（要花線上模型的錢，從今天夜間的額度扣；一輪幾分鐘到幾十分鐘），做完會私訊你一行。"

    async def _run_evening_and_tell(self) -> None:
        try:
            outcome = await ambient_knowledge.run_evening(self.bot)
        except Exception as exc:  # 邊界：手動觸發的一輪；開跑前寫執行紀錄就失敗這類會往外丟，群主還是要收到那一行
            logger.error("主控台：手動晚上那輪出錯：%s", exc, exc_info=True)
            line = f"⚠️ 新詞查證（手動）出錯：{type(exc).__name__}（看 log）。"
        else:
            line = await self._evening_line(outcome)
        owner_alerts.inform(ambient_knowledge.ALERT_KIND, KNOWLEDGE_EVENING_KEY, line)

    async def _evening_line(self, outcome) -> str:
        """晚上那輪的結果一行：模式、挑了幾個詞、查完幾個、寫成可信（照跑不寫是會升）幾個、留到下一晚幾個、花多少；沒跑、
        失敗講原因。查完幾個、寫了幾個只在執行紀錄那一列（`RoundOutcome` 沒有），讀不到就不寫這幾個數。"""
        if outcome.status == "skipped":
            return f"🔎 新詞查證（手動）沒跑：{outcome.note}"
        row = await self._evening_run_row(outcome)
        detail = (row or {}).get("detail") or {}
        mode = _MODE_WORD.get(outcome.mode, outcome.mode)
        if detail.get("mode_note"):
            mode += f"（{detail['mode_note']}）"
        parts = [mode]
        if row is None:
            parts.append("查了幾個詞讀不到")
        else:
            parts.append(f"挑了 {row['candidates']} 個詞、查完 {row['checked']} 個")
            if outcome.mode == "on":
                parts.append(f"寫成可信 {row['written']} 個")
            else:
                would = sum(1 for item in detail.get("items") or [] if isinstance(item, dict) and item.get("promote"))
                parts.append(f"會升 {would} 個（沒寫進資料庫）")
        parts += [f"留到下一晚 {outcome.left_over} 個", f"花 ${outcome.usd:.2f}"]
        summary = "、".join(parts)
        if outcome.status == "failed":
            return f"⚠️ 新詞查證（手動）失敗（{outcome.failure}）：{outcome.note}｜{summary}"
        return f"🔎 新詞查證（手動）做完：{summary}" + (f"｜{outcome.note}" if outcome.note else "")

    async def _evening_run_row(self, outcome) -> dict | None:
        """那一輪在執行紀錄裡的那一列（連 detail）；沒有編號、讀不到、找不到回 None。"""
        if outcome.run_id is None:
            return None
        try:
            rows = await asyncio.to_thread(self._knowledge().runs_since, outcome.at - _RUN_LOOKBACK,
                                           kinds=("evening",), detail=True)
        except KnowledgeStoreError as exc:
            logger.warning("主控台：手動晚上那輪的執行紀錄讀不到：%s", exc)
            return None
        return next((row for row in rows if row.get("id") == outcome.run_id), None)


async def setup(bot):
    await bot.add_cog(PersonalityCommands(bot))
