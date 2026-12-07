"""群主通知：要人介入的狀況私訊群主、底下一顆「重新偵測」；登記模型後端那項的重測與狀態；「機器人狀態」面板本體在 `admin_status`。

架構定位：介面層（commands）的 cog。
  上層：`discord_bot` 的 COMMAND_MODULES 載入；主控台的「機器人狀態」直接畫 `admin_status.render_status`，重測按鈕才回到這裡；
  `admin_status` 的面板按鈕呼叫 `handle_retest`、`close_resolved_dms`，「別人的伺服器」那項的狀態呼叫 `foreign_guilds`；
  主控台的「別人的伺服器」畫面呼叫 `foreign_guilds`、`decide_guild_access`（都用 `get_cog` 取，不 import 這裡）。
  下層：`utils.owner_alerts`（警報與登記表）、`commands.admin_status`（面板、其餘各項的登記）、`utils.dm_notifier`（私訊）、
  `utils.discord_members`（群主、權限）、`llm.client.lemonade_admin`／`services.llm_service`（Lemonade 的重測）、
  `llm.storage.ai_interactions_store`（重測成功後回填向量）、`bot.telegram_relay_worker`（叫醒補判）、
  /askai 的讀圖核心（`get_cog("LLMCommands").image_reader().watch_ocr`，每分鐘看讀字模型）、`services.model_residency`
  （模型常駐，載完確認讀字模型時借讀圖的 `ocr_probe_messages`）。

介面：
- `OwnerAlertCommands.handle_retest(interaction, kind, key, panel_expanded=None)`：按鈕按下：重測、把結果回寫在同一則訊息上
  （`panel_expanded` 有給＝從面板按的，面板整個重畫）。
- `OwnerAlertCommands.close_resolved_dms()`：把已解除的警報的私訊都標成已恢復（面板全部重測後呼叫）。
- `OwnerAlertCommands.probe_lemonade()`：只探測不清紀錄（面板「全部重測」用；那一列自己的「重測」才清自癒紀錄）。
- `OwnerAlertCommands.check_backend_restarts()`：每分鐘一次：自癒放棄中的模型行程換了（群主重啟了 Lemonade）就自動重新偵測、私訊結果。
- `OwnerAlertCommands.check_ocr()`：每分鐘一次：/askai 的讀圖開著時，請讀圖核心看讀字模型在不在（私訊、開關開著時載回）。
- `OwnerAlertCommands.residency`（`services.model_residency.ModelResidency`）：`check_residency()` 每分鐘一輪、`retest_residency`
  （私訊與狀態面板那一列的重測：停用那一則解除停用、其他只看）、`look_residency()`（「全部重測」只看）；主控台「模型」用的薄方法
  `residency_screen()`（畫面資料）、`role_plan(role, new)`（換角色的確認畫面資料）、`start_residency_op(kind, **args)`
  （`apply` 改常駐、`switch` 換角色；拿操作鎖、背景跑、做完私訊一行）、`resume_residency()`。
- `RetestButton`：DynamicItem，custom_id `owner:retest:<kind>:<key>`，警報私訊上那顆，重啟後照樣能按。
- `OwnerAlertCommands.notify_foreign_guild(guild)`／`foreign_guild_text(guild)`：bot 被拉進別人的伺服器（擁有者不是群主）時
  私訊群主那個伺服器的樣子；`on_guild_join` 與 `on_ready`（還沒按「留著」的，每個行程一次）叫它。
- `GuildAccessButton`：DynamicItem，custom_id `guild_access:<keep|leave>:<伺服器 id>`，那則私訊上的「留著」「退出」；
  `handle_guild_access` 處理。處置紀錄在 `settings/runtime/guild_access.json`（`GUILD_ACCESS_FILE`），bot 離開時拿掉。
- `OwnerAlertCommands.decide_guild_access(action, guild_id) -> GuildAccessResult`：「留著」「退出」本身（記處置、離開），
  回結果那一行與兩顆按鈕還能不能按；私訊的按鈕與主控台都走它，呼叫端先驗群主。
- `OwnerAlertCommands.foreign_guilds() -> list[ForeignGuild]`：bot 所在、不是群主擁有的伺服器與處置，還沒決定的排前面。

規則：
- 按鈕只有群主能用（`_ACCESS`）；要放寬到管理員只改那一行。
- 各種狀況的重測在 `cog_load` 登記：模型後端在這裡（要碰 bot 的東西：轉發 worker），其餘各項在 `admin_status.register_kinds`；
  純後端的探測在 `LLMService.probe`／`probe_backend`。
- 通知文案由發警報的那層寫；這裡只加時間、結果那一行（訊息太長時保留最新那行、截掉前面的）。
- Lemonade 自癒只在 bot 這個行程做：`cog_load` 打開（`lemonade_admin.allow_heal`）、`cog_unload` 關掉——有人收通知、
  有重新偵測、有重開偵測的地方才自癒。

例外與決策：
- 別人的伺服器不自動退出：群主不反對別人邀請，但要知道、由他決定。不管留不留，bot 在那邊都不服務（點歌綁在主伺服器的
  固定語音頻道，別的功能會碰本地模型或我們的資料），「留著」只是不再提醒。邀請的人要對方給了「檢視稽核紀錄」才查得到。
- 私訊會被洗掉，所以主控台另有一個入口看清單、改處置；兩邊共用 `decide_guild_access`，不各寫一份。清單只列 bot 快取裡的
  伺服器：只裝了指令、bot 本人不在的伺服器收不到加入事件，列不出來。剛退出、Discord 還沒送來離開事件的那幾秒先不列
  （`_left`），不然畫面上會留著一個按「退出」只會失敗的伺服器。哪些算別人的伺服器，清單與開機時的私訊提醒共用 `_foreign`。
- 伺服器名稱、對方的帳號名稱是別人取的，放進私訊與結果那一行前先跳脫 markdown（`_md`）。
- 私訊裡的文字不回：管理主控台只由 /server_manager 叫出來（私訊的對話留給之後的 AI 私聊）。
- 解除時回寫原本那則私訊（補一行「已恢復」、按鈕停用）；訊息與最後寫上去的文字記在記憶體，重啟就忘——重啟後舊訊息上的按鈕還是能按。
- 通知一則一則依序送（同一把先「壞了」後「好了」時，回寫才找得到前一則）。
- 從「機器人狀態」按重測：結果寫在面板最上面、整個面板重畫（各項目與按鈕都還在）；從警報私訊按：補在那則底下。
- Lemonade 的重測：群主按的（`retest_lemonade`）先清全部自癒紀錄，向量、聊天兩顆主模型都測，按的是別顆（例如 reranker）
  就再單獨測那顆；各自照自己的結果解除自己的警報，回報照按的那顆。回填向量只看向量模型、叫醒 Telegram 補判只看聊天模型。
- 自動重測（`check_backend_restarts`）不清紀錄：放棄中的模型行程換了才探測一輪，確認好了才只放那幾顆（`release`），
  還是壞就當新的一輪重發警報（不吃一小時去重），群主才知道重啟沒解決；顯示卡被佔著沒測到就下一分鐘再試，不當成壞。
  偵測只在有模型放棄時才打 health。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, NamedTuple, Optional

import discord
from discord.ext import commands

from commands import admin_status
from llm.client import lemonade_admin
from services import model_residency
from services.llm_service import LLMService, ProbeResult
from services.model_residency import ModelResidency
from sys_settings import switches
from sys_settings.paths import runtime_path
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts, runtime_file
from utils.background_tasks import periodic, spawn, supervise
from utils.discord_members import (
    FOREIGN_GUILD_IDLE, GUILD_ACCESS_CHOICES, GUILD_LOADING, bot_owner_id, guild_allowed, guild_loading, require_access,
    resolve_user, served_guilds,
)
from utils.discord_content import edit_screen
from utils.dm_notifier import send_dm
from utils.owner_alerts import Alert, RetestResult, Status
from utils.utils import safe_send_interaction_message

logger = logging.getLogger(__name__)

RETEST_TEMPLATE = r"owner:retest:(?P<kind>[a-z0-9_]+):(?P<key>[A-Za-z0-9._*\-]+)"
#: 誰能按；要放寬到管理員只改這裡（私訊裡只放得了群主）
_ACCESS = dict(owner_only=True, allow_dm=True)
_NOT_LOADED = "狀態功能目前沒有在運作，請看 log。"
#: 自癒放棄期間多久看一次模型行程換了沒（群主重啟 Lemonade 後自動重測）
_RESTART_CHECK_SECONDS = 60
#: 多久看一次讀字模型在不在（它的行程死掉後沒人叫就一直不在，只看讀圖當下的話要等有人問才發現）
_OCR_CHECK_SECONDS = 60
#: Discord 一則訊息的長度上限（留一點餘裕）
_MESSAGE_MAX = 1900

GUILD_TEMPLATE = r"guild_access:(?P<action>keep|leave):(?P<guild_id>[0-9]{1,25})"
#: 別人的伺服器群主怎麼處置（bot 寫）：{"guilds": {"<id>": {"state", "name", "owner_id", "seen_at", "decided_at"}}}
GUILD_ACCESS_FILE = runtime_path("guild_access.json")
#: 群主按了「留著」：bot 待在那邊但不服務，之後不再提醒；沒有紀錄或還沒決定的每次開機提醒一次
GUILD_KEPT = "kept"
GUILD_PENDING = "pending"
#: 私訊裡列出的權限：給了這些，那個伺服器的人能透過 bot 做的事比較多
_NOTABLE_PERMISSIONS = (
    ("administrator", "系統管理員"), ("manage_guild", "管理伺服器"), ("manage_roles", "管理身分組"),
    ("manage_channels", "管理頻道"), ("manage_webhooks", "管理 Webhook"), ("kick_members", "踢出成員"),
    ("ban_members", "封鎖成員"), ("moderate_members", "禁言成員"), ("manage_messages", "管理訊息"),
    ("mention_everyone", "提及 @everyone"), ("view_audit_log", "檢視稽核紀錄"),
)
#: 私訊裡最多列幾位我們的群友
_MEMBERS_LISTED = 10


def _stamp() -> str:
    return datetime.now(APP_TZ).strftime("%H:%M")


def _probe_text(label: str, probe: ProbeResult) -> str:
    if probe.ok:
        return f"{label} {probe.seconds:.1f} 秒"
    return f"{label}{'沒測到' if probe.busy else '失敗'}（{probe.detail}）"


def _append_line(content: str, line: str) -> str:
    """在訊息底下補一行；太長時截掉前面的舊內容，最新那行一定看得到（同一則重測好幾次會一直變長）。"""
    line = line[:_MESSAGE_MAX]
    room = _MESSAGE_MAX - len(line) - 1
    if room <= 0:
        return line
    if len(content) > room:
        content = "…" + content[-(room - 1):] if room > 1 else ""
    return f"{content}\n{line}" if content else line


def _view(*items: discord.ui.Item) -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    for item in items:
        view.add_item(item)
    return view


def _cog(interaction: discord.Interaction) -> Optional["OwnerAlertCommands"]:
    return interaction.client.get_cog("OwnerAlertCommands")


class RetestButton(discord.ui.DynamicItem[discord.ui.Button], template=RETEST_TEMPLATE):
    """「重新偵測」：custom_id 帶狀況種類與那一把的 key。"""

    def __init__(self, kind: str, key: str, *, label: str = "重新偵測", disabled: bool = False,
                 style: discord.ButtonStyle = discord.ButtonStyle.primary):
        super().__init__(discord.ui.Button(label=label, emoji="🔄" if not disabled else "✅", style=style,
                                           custom_id=f"owner:retest:{kind}:{owner_alerts.clean_key(key)}", disabled=disabled))
        self.kind = kind
        self.key = owner_alerts.clean_key(key)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["kind"], match["key"], label=item.label or "重新偵測", disabled=item.disabled, style=item.style)

    async def callback(self, interaction: discord.Interaction):
        cog = _cog(interaction)
        if cog is None:
            await safe_send_interaction_message(interaction, _NOT_LOADED, ephemeral=True)
            return
        await cog.handle_retest(interaction, self.kind, self.key)


class GuildAccessButton(discord.ui.DynamicItem[discord.ui.Button], template=GUILD_TEMPLATE):
    """別人的伺服器那則私訊上的「留著」「退出」：custom_id 帶動作與伺服器 id，重啟後照樣能按。"""

    def __init__(self, action: str, guild_id: int, *, disabled: bool = False):
        label, emoji, style = (("留著", "📌", discord.ButtonStyle.secondary) if action == "keep"
                               else ("退出", "🚪", discord.ButtonStyle.danger))
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, disabled=disabled,
                                           custom_id=f"guild_access:{action}:{int(guild_id)}"))
        self.action = action
        self.guild_id = int(guild_id)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["action"], int(match["guild_id"]), disabled=item.disabled)

    async def callback(self, interaction: discord.Interaction):
        cog = _cog(interaction)
        if cog is None:
            await safe_send_interaction_message(interaction, _NOT_LOADED, ephemeral=True)
            return
        await cog.handle_guild_access(interaction, self.action, self.guild_id)


def _guild_records() -> dict:
    return dict(runtime_file.load(GUILD_ACCESS_FILE).get("guilds") or {})


def _kept(records: dict, guild_id: int) -> bool:
    """群主按過「留著」：之後不再提醒。"""
    return (records.get(str(guild_id)) or {}).get("state") == GUILD_KEPT


def _save_guild_record(guild_id: int, record: Optional[dict]) -> None:
    """寫一個伺服器的處置紀錄；`record` 是 None 就拿掉（bot 已經不在那裡）。"""
    records = _guild_records()
    if record is None:
        if records.pop(str(guild_id), None) is None:
            return
    else:
        records[str(guild_id)] = record
    runtime_file.update(GUILD_ACCESS_FILE, guilds=records)


def _local(when: Optional[datetime]) -> str:
    return when.astimezone(APP_TZ).strftime("%m-%d %H:%M") if when else "不明"


def _md(name: str) -> str:
    """別人取的名字（伺服器、使用者）放進訊息前先跳脫 markdown：遮罩連結、暴雷、粗體會照畫出來。"""
    return discord.utils.escape_markdown(name)


class GuildAccessResult(NamedTuple):
    """按了「留著」或「退出」的結果：給群主看的一行，與之後兩顆按鈕還能不能按。"""
    line: str
    keep_enabled: bool
    leave_enabled: bool


@dataclass(frozen=True)
class ForeignGuild:
    """bot 所在、不是群主擁有的一個伺服器（主控台的清單、狀態面板那一項用）。"""
    guild_id: int
    name: str
    owner_id: Optional[int]
    #: 擁有者的帳號名稱；不在那個伺服器的成員快取裡時是 None
    owner_name: Optional[str]
    member_count: int
    #: 群主按過「留著」；沒有紀錄或還在等群主決定都算沒決定
    kept: bool


class OwnerAlertCommands(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        #: 警報那則私訊與它現在的文字（解除時回寫）；重啟就忘
        self._messages: dict[tuple[str, str], tuple[discord.Message, str]] = {}
        self._llm: Optional[LLMService] = None
        #: 通知一則一則送：同一把先壞後好時，「好了」要在「壞了」那則存起來之後才回寫得到
        self._deliver_lock = asyncio.Lock()
        self._restart_watch: Optional[asyncio.Task] = None
        self._ocr_watch: Optional[asyncio.Task] = None
        self._residency_watch: Optional[asyncio.Task] = None
        #: 模型常駐（每分鐘的檢查、主控台「模型」的操作）；cog_load 建
        self.residency: Optional[ModelResidency] = None
        #: 自動重測時顯示卡被佔著、沒測到的模型：下一分鐘再測
        self._recheck: set[str] = set()
        #: 這個行程已經私訊過的別人的伺服器（on_ready 在重連時會再觸發，不重複私訊）
        self._guild_notified: set[int] = set()
        #: 剛按「退出」成功、離開事件還沒到的伺服器：清單先不列
        self._left: set[int] = set()

    async def cog_load(self):
        self.bot.add_dynamic_items(RetestButton, GuildAccessButton, *admin_status.DYNAMIC_ITEMS)
        owner_alerts.register(lemonade_admin.ALERT_KIND, title="模型後端（Lemonade）",
                              retest=self.retest_lemonade, status=self.lemonade_status)
        self.residency = ModelResidency(self._llm_service(), ocr_probe=self._ocr_probe_messages)
        owner_alerts.register(model_residency.ALERT_KIND, title="模型常駐", retest=self.retest_residency,
                              status=self.residency.status)
        admin_status.register_kinds(self.bot)
        owner_alerts.set_listener(self._on_alert_threadsafe)
        lemonade_admin.allow_heal(True)
        self._restart_watch = supervise(
            lambda: periodic(_RESTART_CHECK_SECONDS, self.check_backend_restarts, name="Lemonade 重開偵測"),
            name="Lemonade 重開偵測",
        )
        self._ocr_watch = supervise(
            lambda: periodic(_OCR_CHECK_SECONDS, self.check_ocr, name="讀字模型檢查"), name="讀字模型檢查")
        self._residency_watch = supervise(
            lambda: periodic(self.residency.settings.check_seconds, self.check_residency, name="模型常駐檢查"),
            name="模型常駐檢查")
        if not bot_owner_id():
            logger.warning("OWNER_ID 沒設定：要人介入的狀況沒人收得到私訊，管理主控台也沒人能用")

    async def cog_unload(self):
        for task in (self._restart_watch, self._ocr_watch, self._residency_watch):
            if task is not None:
                task.cancel()
        self._restart_watch = self._ocr_watch = self._residency_watch = None
        lemonade_admin.allow_heal(False)
        owner_alerts.set_listener(None)
        self.bot.remove_dynamic_items(RetestButton, GuildAccessButton, *admin_status.DYNAMIC_ITEMS)

    # ---------- 通知 ----------

    def _on_alert_threadsafe(self, alert: Alert) -> None:
        """警報可能從算 embedding 的執行緒發出：排回 event loop 再送私訊。"""
        self.bot.loop.call_soon_threadsafe(lambda: spawn(self.deliver(alert), name="群主通知"))

    async def deliver(self, alert: Alert) -> Optional[discord.Message]:
        """把一則警報變成私訊：要人介入的掛「重新偵測」按鈕；一行通知順便把舊警報那則標成已恢復。"""
        owner_id = bot_owner_id()
        if not owner_id:
            logger.warning("OWNER_ID 沒設定，這則群主通知沒送：%s", alert.text[:200])
            return None
        async with self._deliver_lock:
            user = await resolve_user(self.bot, owner_id)
            if alert.severity == "info":
                await self._mark_resolved(alert.kind, alert.key)
                return await send_dm(user, content=alert.text[:1900])
            text = alert.text[:_MESSAGE_MAX]
            message = await send_dm(user, content=text, view=_view(RetestButton(alert.kind, alert.key)))
            if message is not None:
                # 同一把又送了一則（升級成要人處理、重啟後還是壞）：舊那則收掉，按鈕只留在最新那則
                await self._close_message(alert.kind, alert.key, "🔁", "狀況有更新，見下一則", "見下一則",
                                          discord.ButtonStyle.secondary)
                self._messages[(alert.kind, alert.key)] = (message, text)
            return message

    async def _mark_resolved(self, kind: str, key: str, *, note: str = "已恢復") -> None:
        """警報解除：原本那則私訊補一行、按鈕停用。"""
        await self._close_message(kind, key, "✅", note, "已恢復", discord.ButtonStyle.success)

    async def _close_message(self, kind: str, key: str, icon: str, note: str, label: str,
                             style: discord.ButtonStyle) -> None:
        """把記著的那則警報私訊收尾：補一行、按鈕換成停用的 `label`；沒記著就不做。"""
        entry = self._messages.pop((kind, key), None)
        if entry is None:
            return
        message, content = entry
        try:
            await message.edit(content=_append_line(content, f"{icon} {_stamp()} {note}"),
                               view=_view(RetestButton(kind, key, label=label, disabled=True, style=style)))
        except discord.HTTPException as exc:
            logger.warning("回寫警報私訊失敗（%s/%s）：%s", kind, key, exc)

    # ---------- 按鈕 ----------

    async def handle_retest(self, interaction: discord.Interaction, kind: str, key: str, *,
                            panel_expanded: Optional[bool] = None) -> None:
        """按「重新偵測」：跑登記的重測，把結果寫回按的那則訊息。

        警報私訊：先把按鈕換成「偵測中」，結果補在底下，成功就停用按鈕、失敗按鈕留著。
        「機器人狀態」面板（`panel_expanded` 有給）：結果寫在最上面、整個面板重畫，各項目的按鈕都還在。
        """
        if not await require_access(interaction, **_ACCESS):
            return
        message = interaction.message
        if panel_expanded is None and getattr(message, "embeds", None) \
                and not getattr(getattr(message, "flags", None), "components_v2", False):
            panel_expanded = False      # 舊版（embed）狀態面板上的重測按鈕：當面板處理，重畫成新版版面
        on_panel = panel_expanded is not None
        original = (getattr(message, "content", "") or "")
        if on_panel:
            await interaction.response.defer()
        else:
            await interaction.response.edit_message(
                content=original, view=_view(RetestButton(kind, key, label="偵測中…", disabled=True)))
        before = {(a.kind, a.key) for a in owner_alerts.active()}
        try:
            result = await owner_alerts.retest(kind, key)
        except Exception as exc:
            # 互動的邊界：重測函式出錯也要把按鈕還回去，不能停在「偵測中」
            logger.error("重測 %s/%s 出錯：%s", kind, key, exc, exc_info=True)
            result = RetestResult(False, f"重測出錯：{type(exc).__name__}: {exc}"[:300])
        after = {(a.kind, a.key) for a in owner_alerts.active()}
        icon, verdict = ("✅", "正常") if result.ok else ("⏳", "這次沒測到") if result.untested else ("❌", "還是壞")
        line = f"{icon} {_stamp()} 重新偵測：{verdict}" + (f"——{result.text}" if result.text else "")
        try:
            if on_panel:
                await edit_screen(interaction, view=await admin_status.render_status(expanded=bool(panel_expanded), headline=line))
            else:
                content = _append_line(original, line)
                button = (RetestButton(kind, key, label="已恢復", disabled=True, style=discord.ButtonStyle.success)
                          if result.ok else RetestButton(kind, key))
                await interaction.edit_original_response(content=content, view=_view(button))
                if result.ok:
                    self._messages.pop((kind, key), None)
                elif message is not None:
                    # 失敗的那則還要留著：之後後端自己好了（inform）要回寫它
                    self._messages[(kind, key)] = (message, content)
        except discord.HTTPException as exc:
            logger.warning("回寫重測結果失敗（%s/%s）：%s", kind, key, exc)
        # 這次重測解除的警報（含從面板按的那一把、順便解除的另一顆模型），它們的私訊都標成已恢復
        for pair in before - after:
            await self._mark_resolved(*pair)

    # ---------- 別人的伺服器 ----------

    def _still_loading(self) -> bool:
        """快取裡還有伺服器的資料沒到（空殼）：私訊要列擁有者與我們的群友在不在主伺服器，主伺服器還沒到時會寫錯。"""
        return any(guild_loading(guild) for guild in list(self.bot.guilds))

    def _foreign(self) -> list[discord.Guild]:
        """bot 所在、不是群主擁有的伺服器（私訊提醒與清單共用這一份）：資料還沒到的空殼分不出是誰的，不算；剛退出、
        離開事件還沒到的也不算。"""
        return [guild for guild in list(self.bot.guilds)
                if not guild_allowed(guild) and not guild_loading(guild) and guild.id not in self._left]

    async def _remind_all_foreign(self) -> None:
        """別人的伺服器、群主還沒按「留著」的，每個行程私訊一次。快取裡還有空殼就整批先不送：開機時伺服器一個一個到，
        別人的伺服器比主伺服器先到時私訊會寫成擁有者不在主伺服器、群友沒有，送過的又不再送；等最後一個到了
        （`on_guild_available`）再一起判斷。"""
        if self._still_loading():
            return
        records = await asyncio.to_thread(_guild_records)
        for guild in self._foreign():
            if guild.id not in self._guild_notified and not _kept(records, guild.id):
                await self.notify_foreign_guild(guild)

    @commands.Cog.listener()
    async def on_ready(self):
        """開機（與重連）時：bot 在別人的伺服器、群主還沒按「留著」的，每個行程私訊一次（`_remind_all_foreign`）。"""
        await self._remind_all_foreign()

    @commands.Cog.listener()
    async def on_guild_available(self, guild: discord.Guild):
        """一個伺服器的資料到了（開機時一個一個到、斷線後回來）：不論是哪個，全部重新判斷一次。"""
        await self._remind_all_foreign()

    @commands.Cog.listener()
    async def on_guild_join(self, guild: discord.Guild):
        """執行中被拉進別人的伺服器：直接私訊那一個；還有伺服器的資料沒到就交給之後的 `_remind_all_foreign`。"""
        self._left.discard(guild.id)
        if not guild_allowed(guild) and not self._still_loading():
            await self.notify_foreign_guild(guild)

    @commands.Cog.listener()
    async def on_guild_remove(self, guild: discord.Guild):
        """bot 離開（群主按了退出、或被對方踢掉）：紀錄拿掉，下次再被拉進去會重新私訊。"""
        self._guild_notified.discard(guild.id)
        self._left.discard(guild.id)
        if not guild_allowed(guild) and not guild_loading(guild):
            await asyncio.to_thread(_save_guild_record, guild.id, None)
            logger.warning("bot 已離開別人的伺服器 %s（%s）", guild.name, guild.id)

    async def notify_foreign_guild(self, guild: discord.Guild) -> Optional[discord.Message]:
        """被拉進別人的伺服器：記成「等群主決定」、私訊群主那個伺服器的樣子，附「留著」「退出」。

        bot 在那裡什麼都不做（`discord_bot` 的事件與指令總入口擋掉），所以這則私訊只是請群主決定要不要留。群主自己的伺服器、
        資料還沒到分不出是誰的伺服器不送：附的「退出」會真的離開。"""
        if guild_allowed(guild) or guild_loading(guild):
            return None
        self._guild_notified.add(guild.id)
        records = await asyncio.to_thread(_guild_records)
        record = dict(records.get(str(guild.id)) or {})
        if record.get("state") != GUILD_KEPT:
            record.update(state=GUILD_PENDING, name=guild.name, owner_id=guild.owner_id,
                          seen_at=record.get("seen_at") or datetime.now(APP_TZ).isoformat())
            await asyncio.to_thread(_save_guild_record, guild.id, record)
        text = await self.foreign_guild_text(guild)
        logger.warning("bot 在別人的伺服器 %s（%s，擁有者 %s），已私訊群主", guild.name, guild.id, guild.owner_id)
        owner_id = bot_owner_id()
        if not owner_id:
            logger.warning("OWNER_ID 沒設定，別人的伺服器 %s 的通知沒送", guild.id)
            return None
        user = await resolve_user(self.bot, owner_id)
        return await send_dm(user, content=text[:_MESSAGE_MAX],
                             view=_view(GuildAccessButton("keep", guild.id), GuildAccessButton("leave", guild.id)))

    async def foreign_guild_text(self, guild: discord.Guild) -> str:
        """給群主看的那個伺服器：名稱、人數、擁有者、誰什麼時候拉的、給了哪些權限、裡面有哪些我們的群友。"""
        ours = {member.id: member for home in served_guilds(self.bot) for member in home.members}
        humans = [member for member in guild.members if not member.bot]
        owner = guild.get_member(guild.owner_id) if guild.owner_id else None
        owner_home = ours.get(guild.owner_id)
        owner_line = f"{_md(getattr(owner, 'name', None) or '不明')}（{guild.owner_id}）"
        owner_line += f"，在主伺服器的暱稱是「{_md(owner_home.display_name)}」" if owner_home else "，不在主伺服器"
        me = guild.me
        permissions = getattr(me, "guild_permissions", None)
        notable = [label for attr, label in _NOTABLE_PERMISSIONS if permissions and getattr(permissions, attr, False)]
        members = [_md(ours[member.id].display_name) for member in humans if member.id in ours]
        listed = "、".join(members[:_MEMBERS_LISTED]) + (f" 等 {len(members)} 人" if len(members) > _MEMBERS_LISTED else "")
        lines = [
            f"🔔 機器人被拉進別人的伺服器。在你決定之前，它在那邊{FOREIGN_GUILD_IDLE}",
            f"伺服器：{_md(guild.name)}（{guild.id}），{guild.member_count or len(guild.members)} 人"
            f"（真人 {len(humans)}、機器人 {len(guild.members) - len(humans)}）",
            f"擁有者：{owner_line}",
            f"誰拉的：{await self._inviter_line(guild)}",
            f"機器人加入的時間：{_local(getattr(me, 'joined_at', None))}",
            f"給了機器人的權限：{'、'.join(notable) if notable else '只有一般權限'}",
            f"裡面的主伺服器群友：{listed if members else '沒有'}",
            GUILD_ACCESS_CHOICES,
        ]
        return "\n".join(lines)

    async def _inviter_line(self, guild: discord.Guild) -> str:
        """稽核紀錄裡把這個 bot 加進去的那一筆；對方沒給「檢視稽核紀錄」就查不到（只知道擁有者）。"""
        permissions = getattr(guild.me, "guild_permissions", None)
        if not permissions or not permissions.view_audit_log:
            return "查不到（對方沒給機器人看稽核紀錄的權限）"
        try:
            async for entry in guild.audit_logs(limit=20, action=discord.AuditLogAction.bot_add):
                if getattr(entry.target, "id", None) == self.bot.user.id:
                    who = entry.user
                    return f"{_md(getattr(who, 'name', None) or '不明')}（{getattr(who, 'id', '?')}），{_local(entry.created_at)}"
        except discord.HTTPException as exc:
            return f"查不到（讀稽核紀錄失敗：{exc}）"
        return "查不到（稽核紀錄裡沒有這筆）"

    async def handle_guild_access(self, interaction: discord.Interaction, action: str, guild_id: int) -> None:
        """群主在私訊上按「留著」或「退出」：結果補在那則私訊底下；留著之後「退出」照樣能按。"""
        if not await require_access(interaction, **_ACCESS):
            return
        result = await self.decide_guild_access(action, guild_id)
        content = _append_line(getattr(interaction.message, "content", "") or "", result.line)
        try:
            await interaction.response.edit_message(content=content, view=_view(
                GuildAccessButton("keep", guild_id, disabled=not result.keep_enabled),
                GuildAccessButton("leave", guild_id, disabled=not result.leave_enabled)))
        except discord.HTTPException as exc:
            logger.warning("回寫伺服器處置結果失敗（%s）：%s", guild_id, exc)

    async def decide_guild_access(self, action: str, guild_id: int) -> GuildAccessResult:
        """「留著」（記處置，之後不再提醒）或「退出」（離開那個伺服器）。私訊的按鈕與主控台共用這一份；不驗誰按的，
        呼叫端先驗群主。群主自己的伺服器、資料還沒到分不出是誰的伺服器都不退出也不記。"""
        guild = self.bot.get_guild(guild_id)
        if guild is not None and guild_loading(guild):
            # 資料還沒到、分不出是誰的伺服器：不退出也不記，資料到了再按
            return GuildAccessResult(f"⏳ {_stamp()} {GUILD_LOADING}", True, True)
        if guild is not None and guild_allowed(guild):
            # 群主自己的伺服器（舊私訊、或資料晚到時的誤報）：不退出、不改紀錄
            return GuildAccessResult("這是群主自己的伺服器，不會退出", False, False)
        if guild is None or guild.id in self._left:
            return GuildAccessResult("機器人已經不在那個伺服器了", False, False)
        if action == "leave":
            try:
                await guild.leave()
            except discord.HTTPException as exc:
                logger.warning("退出伺服器 %s 失敗：%s", guild_id, exc)
                return GuildAccessResult(f"❌ {_stamp()} 退出失敗：{exc}", True, True)
            self._left.add(guild.id)
            return GuildAccessResult(f"🚪 {_stamp()} 已退出「{_md(guild.name)}」", False, False)
        record = dict((await asyncio.to_thread(_guild_records)).get(str(guild_id)) or {})
        record.update(state=GUILD_KEPT, name=guild.name, owner_id=guild.owner_id,
                      decided_at=datetime.now(APP_TZ).isoformat())
        await asyncio.to_thread(_save_guild_record, guild_id, record)
        return GuildAccessResult(f"📌 {_stamp()} 已留著「{_md(guild.name)}」：機器人待在那邊，但不提供任何服務", False, True)

    async def foreign_guilds(self) -> list[ForeignGuild]:
        """bot 所在、不是群主擁有的伺服器與處置：還沒決定的排前面，再照名稱。資料還沒到的空殼分不出是誰的，不列；
        剛退出、離開事件還沒到的也不列。"""
        records = await asyncio.to_thread(_guild_records)
        found = []
        for guild in self._foreign():
            owner = guild.get_member(guild.owner_id) if guild.owner_id else None
            found.append(ForeignGuild(
                guild_id=guild.id, name=guild.name, owner_id=guild.owner_id, owner_name=getattr(owner, "name", None),
                member_count=guild.member_count or len(guild.members), kept=_kept(records, guild.id)))
        return sorted(found, key=lambda entry: (entry.kept, entry.name.casefold(), entry.guild_id))

    # ---------- 狀態 ----------

    async def close_resolved_dms(self) -> None:
        """已經不在警報裡、但私訊還開著的，都標成已恢復（面板全部重測後）。"""
        still = {(a.kind, a.key) for a in owner_alerts.active()}
        for pair in [pair for pair in self._messages if pair not in still]:
            await self._mark_resolved(*pair)

    async def lemonade_status(self) -> Status:
        # 看紀錄要拿 lemonade_admin 的鎖，別的執行緒正在載入模型時不能卡住 event loop
        gave_up, restarted = await asyncio.to_thread(lemonade_admin.heal_state)
        text = await asyncio.to_thread(lemonade_admin.heal_summary)
        level = "alert" if gave_up else "watch" if restarted else "ok"
        return Status(level, text)

    # ---------- Lemonade 的重測 ----------

    def _llm_service(self) -> LLMService:
        if self._llm is None:
            self._llm = LLMService()
        return self._llm

    async def retest_lemonade(self, key: str) -> RetestResult:
        """群主按的重新偵測：清掉全部自癒紀錄與載入快取（Lemonade 修好、重啟後才會再救、再推載入選項），再探測
        （`_probe_lemonade`，按的是主模型以外的那顆也一起測）。回報的成敗看按的那一把；面板上沒有警報時按的（key＝*）看全部。"""
        await asyncio.to_thread(lemonade_admin.reset_cache)
        results, parts = await self._probe_lemonade(extra=[key])
        mine = results.get(owner_alerts.clean_key(key))
        judged = [mine] if mine is not None else list(results.values())
        failed = [probe for probe in judged if not probe.ok]
        return RetestResult(not failed, "；".join(parts), untested=bool(failed) and all(p.busy for p in failed))

    async def probe_lemonade(self, key: str = "*") -> RetestResult:
        """只探測、不清紀錄（面板「全部重測」用）：兩顆主模型各算一次，能算的照舊解除自己的警報。"""
        results, parts = await self._probe_lemonade()
        failed = [probe for probe in results.values() if not probe.ok]
        return RetestResult(not failed, "；".join(parts), untested=bool(failed) and all(p.busy for p in failed))

    async def check_backend_restarts(self) -> None:
        """自癒放棄中的模型，行程換了（群主重啟了 Lemonade 或手動重載）就自動探測一輪、私訊結果（不清別顆的紀錄）：
        好了用一行通知（順便把舊警報那則標成已恢復）；還是壞就當新的一輪重發警報，群主才知道重啟沒解決；
        顯示卡被佔著沒測到就下一分鐘再測。"""
        replaced = set(await asyncio.to_thread(self._llm_service().replaced_backends)) | self._recheck
        self._recheck = set()
        if not replaced:
            return
        results, parts = await self._probe_lemonade(extra=sorted(replaced))
        summary = "；".join(parts)
        kind = lemonade_admin.ALERT_KIND
        for model in sorted(replaced):
            probe = results.get(owner_alerts.clean_key(model))
            head = f"🔄 偵測到 {model} 的行程換了（Lemonade 重啟或重新載入過），自動重新偵測："
            if probe is None or probe.busy:
                self._recheck.add(model)
                continue
            if probe.ok:
                owner_alerts.inform(kind, model, f"{head}正常——{summary}")
            else:
                owner_alerts.resolve(kind, model)   # 新的一輪：一小時去重不擋這則
                owner_alerts.emit(kind, model, f"{head}還是壞——{summary}。bot 不會再自動重開它，請檢查那張卡或驅動"
                                               "（可能要重開機），修好後按「重新偵測」。")

    async def check_ocr(self) -> None:
        """每分鐘一次：/askai 的讀圖開關開著、/askai 的元件在，就請讀圖核心看讀字模型在不在（記下、私訊、開關
        `ocr_autoload_mode` 開著時載回）。讀圖關著不看：用不到它。"""
        if switches.current().askai_image_read_mode != "on":
            return
        cog = self.bot.get_cog("LLMCommands")
        if cog is None:
            return
        await cog.image_reader().watch_ocr()

    # ---------- 模型常駐 ----------

    async def check_residency(self) -> None:
        """每分鐘一次：模型常駐的檢查（勾著的不在就照守門載回、沒釘就釘）。"""
        if self.residency is not None:
            await self.residency.tick()

    async def retest_residency(self, key: str) -> RetestResult:
        """私訊上的「重新偵測」與狀態面板那一列的重測：停用那一則解除停用、讀一次後端回報；其他幾則只看現況
        （「全部重測」不走這裡，只看）。"""
        return await self.residency.retest(key)

    async def look_residency(self) -> RetestResult:
        """「全部重測」用：只看現況，不解除停用、不載、不補釘。"""
        return await self.residency.look()

    # 主控台「模型」用的薄方法（主控台用 get_cog 叫，不碰服務層物件）

    async def residency_screen(self):
        """「模型」畫面要的資料（`ModelsScreen`）。"""
        return await self.residency.screen()

    def start_residency_op(self, kind: str, **args) -> tuple[bool, str]:
        """試著拿操作鎖（不等）：拿到就背景跑、回 (True, 開始了那句)；拿不到回 (False, 還在做那句)。做完私訊一行
        （key `console`，跟停用警報分開）；等模型可能超過互動 token 的 15 分鐘，畫面不能停在處理中。"""
        if kind == "switch":
            word = model_residency.ROLE_WORDS[args["role"]]
            label = f"換{word} {args.get('expect_old') or '（空）'} → {args.get('new') or '（不用）'}"

            def op():
                return self.residency.switch_role(args["role"], args.get("new"), expect_old=args.get("expect_old"))
        else:
            label = "改常駐模型"

            def op():
                return self.residency.apply_page(args["page_models"], args["picked"])
        if not self.residency.try_start(label):
            busy, at = self.residency.busy_with
            return False, f"上一個操作還在做（{busy}，{at.strftime('%H:%M')} 開始），做完再按"

        async def run_and_tell() -> None:
            line = await self.residency.run_op(label, op)
            owner_alerts.inform(model_residency.ALERT_KIND, model_residency.CONSOLE_KEY, f"🧩 主控台「模型」：{line}")

        spawn(run_and_tell(), name=f"主控台：{label}")
        return True, f"⏳ 開始{label}（通常 1～3 分鐘、最長 10 分鐘），做完會私訊你一行；按「重新整理」看進度"

    async def role_plan(self, role: str, new):
        """換角色的確認畫面資料（`RolePlan`）。"""
        return await self.residency.role_plan(role, new)

    async def resume_residency(self) -> str:
        """主控台的「解除停用」：結果一句。"""
        result = await self.residency.resume()
        return ("✅ " if result.ok else "🔓 ") + result.text

    async def _ocr_probe_messages(self) -> list[dict]:
        """模型常駐驗讀字模型的那題：讀一張小白圖（跟讀圖的重測同一份請求）。哪幾顆要讀圖由模型常駐照 `ocr_load_options` 決定。"""
        from llm.retrievers.images.reader import ocr_probe_messages
        from sys_settings.llm_settings import AskAIImageReadSettings
        return await asyncio.to_thread(ocr_probe_messages, AskAIImageReadSettings())

    async def _probe_lemonade(self, *, extra: Iterable[str] = ()) -> tuple[dict[str, ProbeResult], list[str]]:
        """向量、聊天兩顆主模型各真的算一次，`extra` 裡別的模型再單獨測；回 {模型的警報 key: 結果} 與每顆一行說明。
        測過能算的：解除它的警報、放掉它的自癒紀錄（`release`：還在「放棄」裡的話，之後壞了才會再救）。
        向量模型好了就背景回填沒有向量的互動紀錄，聊天模型好了就叫醒 Telegram 過濾補判。"""
        llm = self._llm_service()
        embed = await llm.probe(embedding=True)
        chat = await llm.probe(embedding=False)
        results = {owner_alerts.clean_key(embed.model): embed, owner_alerts.clean_key(chat.model): chat}
        parts = [_probe_text("向量模型", embed), _probe_text("聊天模型", chat)]
        for model in extra:
            key = owner_alerts.clean_key(model)
            if key == "*" or key in results:
                continue
            results[key] = other = await llm.probe_backend(model)
            parts.append(_probe_text(model, other))
        healthy = [probe.model for probe in results.values() if probe.ok]
        if healthy:
            await asyncio.to_thread(lemonade_admin.release, healthy)
        for alert in owner_alerts.active():
            probe = results.get(alert.key)
            if alert.kind == lemonade_admin.ALERT_KIND and probe is not None and probe.ok:
                owner_alerts.resolve(alert.kind, alert.key)
                await self._mark_resolved(alert.kind, alert.key)   # 它的私訊也收尾（包括這一輪探測途中發的）
        if embed.ok:
            from llm.storage.ai_interactions_store import backfill_embeddings
            spawn(asyncio.to_thread(backfill_embeddings), name="ai_interactions 向量回填")
            parts.append("已開始回填沒有向量的互動紀錄")
        worker = getattr(self.bot, "telegram_relay_worker", None)
        if chat.ok and worker is not None and getattr(worker, "running", False):
            worker.wake_recheck()
            parts.append("已叫醒 Telegram 過濾補判")
        return results, parts


async def setup(bot):
    await bot.add_cog(OwnerAlertCommands(bot))
