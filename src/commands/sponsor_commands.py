"""加成伺服器乾爹專屬功能的介面：乾爹頻道的面板（三顆按鈕）、開私人討論串、過往對話、額度，串裡第一則的模型選單；
乾爹串裡的訊息交給 `llm.sponsor.thread_chat.ThreadChat`。

架構定位：介面層（`commands`）。依賴 `llm.sponsor.thread_chat`（串裡怎麼回、封存多開的串、交檔的地方）、
  `llm.storage.sponsor_store`（登記、查串）、`services.claude_usage`（已用多少、每串花費、這一期）、
  `services.claude_documents`（做檔單：登記交檔的地方、重啟收尾、清殘檔、刪串取消）、`commands.admin_console`（畫面外框）、
  `utils.discord_members`（是不是乾爹）、`utils.discord_threads`、`utils.panel_bump`（面板記在哪、刪舊發新）、
  `utils.discord_content`（照 id 刪一則、翻頻道清舊訊息、沒辦法確認的種類、送模型寫的字）、`sys_settings`。
  工具輪借 `LLMCommands`（`askai_tools`、`tool_reply`），用到時才向 bot 要。
  上層：`discord_bot`（載入；乾爹串的訊息交給 `chat.handle`）、`settings.channel_registry`（綁乾爹頻道時叫 `post_panel`、
  解除時叫 `remove_panel`）。

介面：
- `SponsorCommands` cog：`chat`（`ThreadChat`）、`research`（`Research`）、`post_panel(channel)`（發面板、置頂說明，
  刪掉這次的釘選通知；舊的面板、說明照紀錄刪完，舊的與這次的頻道都再翻一次清掉殘留，換了頻道連舊頻道的一起刪；
  說明發不出去、釘不上、這次的通知與舊的刪不掉都照實講）、
  `remove_panel(guild, channel_id)`（解除綁定時刪面板、說明與舊的釘選通知，照 id 刪完再翻一次釘選與最近的訊息；
  分開講刪掉了（釘選通知講幾則）、本來就不在、刪不掉、沒辦法確認）；兩個排隊做，不會同時跑，輪到發面板時頻道已經不是
  乾爹頻道（排在解除或換頻道後面）就不發。說明的頻道、id、有沒有釘上自己記；紀錄不見時到釘選裡認 bot 自己貼的說明；
  bot 貼的舊釘選通知（以前的說明留下的）綁定與解除時都清掉。翻頻道時讀不到（缺「檢視頻道」或「讀取訊息歷史」、Discord 出錯）、
  認不出哪些是 bot 貼的（沒有成員快取）跟刪不掉分開講：不知道有沒有舊的，只講沒辦法確認；缺權限才叫人補權限，
  再綁一次也不會回去翻的頻道（換頻道時原本的）請人自己去看；
  `/research 題目`：在自己的乾爹串交辦研究（回報價與確認、取消按鈕）。載入時收掉上次跑到一半的研究、開研究的工作者，
  清掉 Hermes 對話 profile 上次留下的 session。`documents`（做檔單，bot 共用的那一份）：建立時把乾爹串交檔的地方
  （`ThreadDocumentDesk`）登記上去；連上 Discord 後（伺服器資料到了，上傳上限才讀得到）收上次沒做完、沒交的單，
  之後每小時清一次留在 Anthropic 的檔。
- `SponsorButton`（面板與過往對話的按鈕）、`ModelSelect`（串裡的模型選單）、`ResearchButton`（報價上的確認、取消）：
  DynamicItem，重啟後照樣能按。
- `render_panel()`、`render_history(...)`、`render_confirm(...)`、`first_message(thread_id)`、`quota_text(...)`：畫面。
- `USAGE_NOTE`：置頂的使用說明（面板三顆按鈕怎麼用、做檔另外算額度）。

規則：
- 擁有者取消加成：他的乾爹串鎖起來（還看得到、不能講話），重新加成就解開（`thread_chat.sync_owner_locks`；
  bot 沒在線時錯過的，連上 Discord 後 `reconcile_locks` 補）。
- 按鈕的回覆只有按的人看得到；不是乾爹按任何按鈕都只回「這是加成伺服器乾爹專屬功能」（`require_access(sponsor_only=True)`）。
  面板上的按鈕回一則新的（只有本人看得到）；過往對話裡的按鈕改那一則。
- 開串：開關 `sponsor_chat_mode` 開著、個人額度與這期總額都還有才開（每人上限照今天的額度，這期最後幾天會放寬）；
  私人討論串、關邀請、閒置後 Discord 自動封存；第一則是
  責任聲明加模型選單（預設 `SPONSOR_MODELS` 的第一個）；登記不進去就把串刪掉；開完封存多開的串。
- 過往對話：只列自己的、最近動過的在前、一頁 `page_size` 串；每串一行（開串日期、串名、這串花了多少、連結）加「刪除」；
  刪除要再按一次確認，刪 Discord 的串和登記那一列（那串還沒開始的研究取消、跑著的叫停、做到一半的檔停下來、照已花的
  結算），花費紀錄留在用量帳。只有開串的人刪得掉。
- 額度：這期已用與上限、大約還能聊幾則或問幾題（`SponsorSettings` 的平均花費估，總額剩得比個人少時照總額算）、
  哪天重置；放寬的最後幾天講今天的已用與上限、明天怎麼算（`relaxed_next`），不講重置日。不列這期總額（乾爹與夜間共用）。
- 模型選單只有開串的人能改；之後的回答照新的模型。
- 交辦研究：`/research` 先回應（只有本人看得到）再查額度；報價貼在串裡（有按鈕，串裡的 AI 不會把它當成對話），貼不出去
  就取消那張單。按確認或取消後，有結果的那一則換成結果、按鈕拿掉；暫停、出錯、不是下單的人只回按的人、按鈕留著。
  報告由工作者貼回同一串（`utils.discord_content.send_model_text`，不 @ 任何人）。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Optional

import discord
from discord import app_commands
from discord.ext import commands

from commands.admin_console import screen_box, screen_view
from llm.sponsor.research import Quote, Research
from llm.sponsor.thread_chat import (
    NEW_THREAD_NAME, PAUSED, ThreadChat, ThreadDocumentDesk, archive_extra_threads, reconcile_locks, sync_owner_locks,
)
from llm.storage.sponsor_store import SPONSOR_CHANNEL_KEY, SponsorStore, SponsorStoreError, SponsorThread
from services.claude_documents import DocumentOrders, get_document_orders
from services.claude_usage import RELAXED_RULE, SPONSOR, LedgerError, Notice, get_ledger, notice_line, relaxed_next
from services.hermes_jobs import HermesJobs
from sys_settings import switches
from sys_settings.paths import runtime_path
from sys_settings.sponsor_settings import SPONSOR_MODELS, SponsorSettings
from sys_settings.time_settings import APP_TZ
from utils import panel_bump
from utils.background_tasks import periodic, spawn, supervise
from utils.discord_content import (
    DISCORD_IO_ERRORS, MISSING_PERMISSION, UNRECOGNIZED, Swept, delete_message, merge_read_failures, merge_swept,
    send_model_text, sweep_bot_messages,
)
from utils.discord_members import is_sponsor, require_access
from utils.discord_threads import fetch_thread
from utils.utils import ChannelConfig

logger = logging.getLogger(__name__)

SETTINGS = SponsorSettings()
#: 面板、置頂說明記在哪（`utils.panel_bump` 的 runtime 檔）
PANEL_PATH = runtime_path("sponsor_panel.json")
DEFAULT_MODEL = next(iter(SPONSOR_MODELS))

USAGE_NOTE = (
    "**說明**\n"
    "- 按「我要開啟 AI 對話」開一串私人對話，直接在串裡講話就好；串的第一則可以換模型。\n"
    "- 「我的過往對話」看以前開過的串，不要的可以刪掉。\n"
    "- 「我還有多少額度」看還能用多少、大約還能聊幾則。\n"
    "- 想要 Word、PDF 或簡報檔，直接跟她說；做檔另外算額度，做好會附上這份花了多少。"
)
#: 置頂說明那則記在 runtime 檔的欄位；名稱沿用舊的，改了就找不到已經發出去的那則
NOTE_KEY = "privacy_message_id"
#: 說明所在的頻道另外記：面板紀錄先清掉、或面板與說明不在同一處時也找得到說明
NOTE_CHANNEL_KEY = "note_channel_id"
#: 說明有沒有釘上（釘不上說明照樣發）：解除時才講得對是「置頂的說明」還是「說明」；舊紀錄沒有這欄，當成有釘
NOTE_PINNED_KEY = "note_pinned"
#: 紀錄不見時到釘選裡認說明：bot 自己貼、開頭是這幾個（後一個是舊版的說明）
NOTE_PREFIXES = ("**說明**", "**隱私說明**")
#: 釘選後 Discord 貼的通知緊接在說明後面，翻最近幾則就找得到
PIN_NOTICE_SCAN = 5
#: 以前的說明留下的釘選通知往回翻幾則（Discord 一次最多給 100 則，一個請求翻完）
OLD_PIN_NOTICE_SCAN = 100

FIRST_MESSAGE = "這是你的私人 AI 對話，直接在這裡講話就好。"

BUTTON_TEMPLATE = r"sponsor:(?P<action>open|history|quota|delete|confirm)(?::(?P<arg>\d+))?"
MODEL_TEMPLATE = r"sponsor:model:(?P<thread>\d+)"
RESEARCH_TEMPLATE = r"research:(?P<action>confirm|cancel):(?P<job>job-[0-9a-f-]{36})"


def _model_label(model: str) -> str:
    return SPONSOR_MODELS.get(model, (model, ""))[0]


def _text_view(text: str) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay(text))
    return view


# ── 畫面 ──────────────────────────────────────────────────────────────
def render_panel() -> discord.ui.LayoutView:
    box = screen_box("## 加成伺服器乾爹專屬功能\n感謝加成！這裡可以跟高階模型版的琇紫私下聊天。",
                     colour=discord.Color.magenta())
    return screen_view(box, [
        SponsorButton("open", label="我要開啟 AI 對話", style=discord.ButtonStyle.primary),
        SponsorButton("history", 0, label="我的過往對話"),
        SponsorButton("quota", label="我還有多少額度"),
    ])


def first_message(thread_id: int) -> discord.ui.LayoutView:
    box = discord.ui.Container(accent_colour=discord.Color.magenta())
    box.add_item(discord.ui.TextDisplay(FIRST_MESSAGE))
    box.add_item(discord.ui.TextDisplay("**模型**（之後的回答照這裡選的）"))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    row = discord.ui.ActionRow()
    row.add_item(ModelSelect(thread_id))
    view.add_item(row)
    return view


def render_history(threads: list[SponsorThread], names: dict[int, str], costs: dict[str, float], *, page: int,
                   total: int, page_size: int, notice: Optional[str] = None) -> discord.ui.LayoutView:
    box = screen_box("## 我的過往對話", notice=notice, colour=discord.Color.magenta())
    if not threads:
        box.add_item(discord.ui.TextDisplay("還沒有開過對話。"))
    for thread in threads:
        line = (f"{thread.created_at.astimezone(APP_TZ):%m/%d} · {names.get(thread.thread_id, '（找不到這串）')} · "
                f"${costs.get(str(thread.thread_id), 0.0):.2f} · <#{thread.thread_id}>")
        box.add_item(discord.ui.Section(discord.ui.TextDisplay(line),
                                        accessory=SponsorButton("delete", thread.thread_id, label="刪除",
                                                                style=discord.ButtonStyle.danger)))
    pages = max(1, -(-total // page_size))
    box.add_item(discord.ui.TextDisplay(f"-# 第 {page + 1}／{pages} 頁，共 {total} 串"))
    return screen_view(box, [
        SponsorButton("history", max(page - 1, 0), label="上一頁", disabled=page == 0),
        SponsorButton("history", page + 1, label="下一頁", disabled=page + 1 >= pages),
    ])


def render_confirm(thread_id: int, name: str) -> discord.ui.LayoutView:
    box = screen_box(f"## 刪掉「{name}」？", notice="刪了 Discord 上的串就不見了，只留花費紀錄。", colour=discord.Color.red())
    return screen_view(box, [
        SponsorButton("confirm", thread_id, label="確定刪除", style=discord.ButtonStyle.danger),
        SponsorButton("history", 0, label="取消"),
    ])


def quota_text(*, used: float, limit: float, pool_used: float, pool_limit: float, period_start: datetime,
               period_end: datetime, settings: SponsorSettings = SETTINGS, relaxed: bool = False, last_day: bool = False,
               base_usd: float = 0.0) -> str:
    """額度那則：`limit` 是這位乾爹今天的上限，`pool_used`／`pool_limit` 是這期總額（乾爹與夜間共用）。放寬的最後幾天
    （`relaxed`）上限每天重算：講「今天的」與 `relaxed_next`（跟提醒、開串同一個說法），不講重置日。"""
    pool_left = max(0.0, pool_limit - pool_used)
    left = min(max(0.0, limit - used), pool_left)
    room = (f"大約還能聊 {int(left / settings.chat_usd_estimate)} 則，"
            f"或問 {int(left / settings.askai_usd_estimate)} 題 /askai 高階。\n")
    if relaxed:
        return (f"你今天的乾爹額度已用 ${used:.2f}／${limit:.2f}（{RELAXED_RULE}），{room}"
                f"{relaxed_next(last_day, base_usd)}")
    return (f"這期（{period_start:%m/%d} 起）你用了 ${used:.2f}／${limit:.2f}，{room}"
            f"{period_end:%m/%d} 重置。")


# ── 按鈕與選單 ────────────────────────────────────────────────────────
class SponsorButton(discord.ui.DynamicItem[discord.ui.Button], template=BUTTON_TEMPLATE):
    """面板與過往對話的按鈕：custom_id 帶動作與頁碼或串的 id，重啟後照樣能按。"""

    def __init__(self, action: str, arg: Optional[int] = None, *, label: str,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, disabled: bool = False):
        custom_id = f"sponsor:{action}" + (f":{int(arg)}" if arg is not None else "")
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=custom_id, disabled=disabled))
        self.action, self.arg = action, int(arg) if arg is not None else None

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["action"], int(match["arg"]) if match["arg"] else None,
                   label=item.label or "…", style=item.style, disabled=item.disabled)

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("SponsorCommands")
        if cog is None or not await require_access(interaction, sponsor_only=True):
            return
        await cog.press(interaction, self.action, self.arg)


class ModelSelect(discord.ui.DynamicItem[discord.ui.Select], template=MODEL_TEMPLATE):
    """串裡第一則的模型選單：只有開串的人能改。"""

    def __init__(self, thread_id: int):
        options = [discord.SelectOption(label=label, value=model, description=extra, default=(model == DEFAULT_MODEL))
                   for model, (label, extra) in SPONSOR_MODELS.items()]
        super().__init__(discord.ui.Select(custom_id=f"sponsor:model:{int(thread_id)}", options=options,
                                           placeholder="選模型"))
        self.thread_id = int(thread_id)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match, /):
        return cls(int(match["thread"]))

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("SponsorCommands")
        if cog is None:
            return
        await cog.choose_model(interaction, self.thread_id, self.item.values[0])


class ResearchButton(discord.ui.DynamicItem[discord.ui.Button], template=RESEARCH_TEMPLATE):
    """報價上的確認、取消：custom_id 帶工作編號；只有下單的人按得動。"""

    def __init__(self, action: str, job_id: str, *, label: str,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary):
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=f"research:{action}:{job_id}"))
        self.action, self.job_id = action, job_id

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["action"], match["job"], label=item.label or "…", style=item.style)

    async def callback(self, interaction: discord.Interaction):
        cog = interaction.client.get_cog("SponsorCommands")
        if cog is None or not await require_access(interaction, sponsor_only=True):
            return
        await cog.press_research(interaction, self.action, self.job_id)


def render_quote(quote: Quote) -> discord.ui.LayoutView:
    box = discord.ui.Container(accent_colour=discord.Color.magenta())
    box.add_item(discord.ui.TextDisplay(quote.text))
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    row = discord.ui.ActionRow()
    row.add_item(ResearchButton("confirm", quote.job_id, label="確認交辦", style=discord.ButtonStyle.primary))
    row.add_item(ResearchButton("cancel", quote.job_id, label="取消"))
    view.add_item(row)
    return view


DYNAMIC_ITEMS = (SponsorButton, ModelSelect, ResearchButton)


# ── cog ──────────────────────────────────────────────────────────────
def _joined(names: list[str], last: str = "與") -> str:
    names = list(dict.fromkeys(names))
    return names[0] if len(names) == 1 else "、".join(names[:-1]) + last + names[-1]


def _place(channel_ids: set[int], here: int) -> str:
    """舊訊息在哪：`here` 是這次綁的頻道。"""
    if channel_ids == {here}:
        return "這個頻道"
    return "原本的頻道" if here not in channel_ids else "原本的頻道與這個頻道"


def _unsure_head(kind: str, place: str) -> str:
    """沒辦法確認的那句開頭：讀不到講是哪個頻道、缺權限才講缺哪個（「檢視頻道」或「讀取訊息歷史」）；認不出哪些是
    bot 貼的（沒有成員快取）只講沒辦法確認。"""
    if kind == UNRECOGNIZED:
        return f"沒辦法確認{place}"
    permission = MISSING_PERMISSION.get(kind)
    why = f"（缺「{permission}」權限）" if permission else ""
    return f"讀不到{place}的訊息{why}，沒辦法確認"


def _old_lines(olds: list[tuple[str, int, Swept]], here: int) -> list[str]:
    """綁定時舊訊息（名稱, 所在頻道, 結果）沒清乾淨的幾行：刪不掉的請人去刪，沒辦法確認的照實講，都講在哪個頻道。
    沒辦法確認的只在這個頻道、而且是讀不到時，補了權限或晚點再綁一次就會再翻；有別的頻道的，再綁也不會回去翻，
    請人去那裡看。"""
    lines = []
    left = [(name, at) for name, at, cleared in olds if cleared.left]
    if left:
        lines.append(f"⚠️ 舊的{_joined([n for n, _ in left])}沒刪掉，請到{_place({at for _, at in left}, here)}手動刪除。")
    unsure = [(name, at, cleared.unread) for name, at, cleared in olds if cleared.unread]
    if unsure:
        place = _place({at for _, at, _ in unsure}, here)
        names = _joined([n for n, _, _ in unsure], "或")
        kind = merge_read_failures(*(kind for _, _, kind in unsure))
        if place != "這個頻道" or kind == UNRECOGNIZED:
            then = f"請到{place}看一下，有的話手動刪除。"
        else:
            then = "補了權限再綁一次。" if kind in MISSING_PERMISSION else "晚點再綁一次。"
        lines.append(f"⚠️ {_unsure_head(kind, place)}有沒有舊的{names}；{then}")
    return lines


def _removed_lines(items: tuple[tuple[str, Swept], ...], notices: Swept) -> str:
    """解除時的回報：面板與說明（`items`：名稱, 結果）分開講刪掉了、本來就不在、所在的頻道不在；釘選通知刪掉的講幾則、
    沒有就不提；刪不掉的請人去刪，沒辦法確認的照實講。"""
    every = (*items, ("釘選通知", notices))
    # 釘選通知永遠排最後，數字前的空格接在「與」或「已刪掉」後面
    deleted = [name for name, r in items if r.deleted] + ([f" {notices.deleted} 則釘選通知"] if notices.deleted else [])
    absent = [name for name, r in items if not (r.deleted or r.left or r.unread or r.no_channel)]
    gone_with = [name for name, r in items if r.no_channel]
    left = [name for name, r in every if r.left]
    unsure = [(name, r.unread) for name, r in every if r.unread]
    lines = []
    if deleted:
        lines.append(f"已刪掉{_joined(deleted)}。")
    if absent:
        lines.append(f"{_joined(absent)}本來就不在了。")
    if gone_with:
        lines.append("原本的頻道已經不在，紀錄清掉了。" if len(gone_with) == len(items)
                     else f"{_joined(gone_with)}所在的頻道已經不在，紀錄清掉了。")
    if left:
        more = "還有" if any(r.deleted and r.left for _, r in every) else ""
        lines.append(f"⚠️ {more}{_joined(left)}沒有刪掉，請到原本的頻道手動刪除。")
    if unsure:
        kind = merge_read_failures(*(kind for _, kind in unsure))
        lines.append(f"⚠️ {_unsure_head(kind, '原本的頻道')}還有沒有{_joined([n for n, _ in unsure], '或')}；"
                     "請到原本的頻道看一下，有的話手動刪除。")
    return "\n".join(lines)


def _is_note(message) -> bool:
    return (message.content or "").startswith(NOTE_PREFIXES)


def _pin_notice_for(message) -> Optional[int]:
    """釘選通知指向哪一則；不是釘選通知回 None。"""
    if message.type != discord.MessageType.pins_add:
        return None
    return getattr(message.reference, "message_id", None)


async def _delete_note(channel, message_id) -> Swept:
    """照紀錄的 id 刪上一則說明；頻道已經不在算跟著不見，沒有 id 算本來就不在。"""
    if channel is None:
        return Swept(no_channel=True)
    return Swept.of(await delete_message(channel, message_id, what="乾爹頻道的舊說明", log=logger))


async def _delete_pinned_notes(channel, *, skip: Optional[int] = None) -> Swept:
    """到釘選裡找 bot 自己貼、開頭是 `NOTE_PREFIXES` 的說明刪掉（舊程式漏刪的、紀錄不見的）；`skip` 是剛照 id 刪不掉的
    那則，不再刪一次。"""
    return await sweep_bot_messages(channel, _is_note, what="乾爹頻道釘選的舊說明", pins=True,
                                    skip=(int(skip),) if skip else (), log=logger)


async def _delete_old_pin_notices(channel, *, keep: Optional[int] = None) -> Swept:
    """刪掉以前的說明留下的釘選通知（翻最近 `OLD_PIN_NOTICE_SCAN` 則）。bot 在這個頻道只釘說明，所以 bot 貼、
    指向的不是 `keep`（現在這則說明；解除時沒有）的釘選通知都是舊的。"""
    return await sweep_bot_messages(
        channel, lambda m: m.type == discord.MessageType.pins_add and (keep is None or _pin_notice_for(m) != keep),
        what="乾爹頻道的舊釘選通知", limit=OLD_PIN_NOTICE_SCAN, log=logger)


async def _delete_pin_notice(channel, note_id: int) -> bool:
    """釘選後 Discord 會在頻道貼一則 bot 釘選了訊息的通知：刪掉，頻道裡只留面板與說明。回刪掉了沒有；找不到、讀不到、
    刪不掉記警告、回 False，由呼叫端請群主手動刪（說明已經釘好了）。"""
    swept = await sweep_bot_messages(channel, lambda m: _pin_notice_for(m) == note_id, what="乾爹頻道的釘選通知",
                                     limit=PIN_NOTICE_SCAN, log=logger)
    if swept.left or swept.unread:
        return False
    if not swept.deleted:
        logger.warning("乾爹頻道：最近 %d 則裡找不到釘選通知，沒刪", PIN_NOTICE_SCAN)
        return False
    return True


def _present(*channels) -> list:
    """幾個頻道去掉不在的（None）與重複的。"""
    return list(dict.fromkeys(c for c in channels if c is not None))


async def _post_note(channel, *, old_left: bool) -> tuple[Optional[discord.Message], str]:
    """發說明、釘上、刪掉這次的釘選通知，記下說明在哪、有沒有釘上；回 (說明, 綁定畫面的第一行)。
    說明發不出去回 (None, …)：面板已經發了，再綁一次就補發；舊的說明還在（`old_left`）時紀錄留著指向舊的，下次再刪。"""
    try:
        note = await channel.send(USAGE_NOTE)
    except DISCORD_IO_ERRORS as exc:   # 邊界：面板已經發了，說明發不出去只回報
        logger.warning("乾爹頻道：說明發不出去：%s", str(exc) or type(exc).__name__)
        if not old_left:
            panel_bump.update_runtime(PANEL_PATH, **{NOTE_KEY: None, NOTE_CHANNEL_KEY: channel.id, NOTE_PINNED_KEY: None})
        return None, "已發面板；⚠️ 置頂的說明沒發出去，晚點再綁一次就會補發。"
    panel_bump.update_runtime(PANEL_PATH, **{NOTE_KEY: note.id, NOTE_CHANNEL_KEY: channel.id, NOTE_PINNED_KEY: False})
    try:
        await note.pin()
    except DISCORD_IO_ERRORS as exc:   # 邊界：釘不上時面板與說明照樣能用
        logger.warning("乾爹頻道：說明置頂失敗：%s", str(exc) or type(exc).__name__)
        if isinstance(exc, discord.Forbidden):
            return note, "已發面板與說明；⚠️ 置頂失敗，請給 bot 在這個頻道「釘選訊息」的權限後再綁定一次。"
        return note, "已發面板與說明；⚠️ 置頂失敗，晚點再綁定一次。"
    panel_bump.update_runtime(PANEL_PATH, **{NOTE_PINNED_KEY: True})
    if not await _delete_pin_notice(channel, note.id):
        return note, "已發面板與置頂的說明。\n⚠️ 這次的釘選通知沒刪掉，請到這個頻道手動刪除。"
    return note, "已發面板與置頂的說明。"


class _Engine:
    """把 `LLMCommands` 的工具輪交給 `ThreadChat`；用到時才向 bot 要（載入順序不用管）。"""

    def __init__(self, bot):
        self.bot = bot

    def _cog(self):
        cog = self.bot.get_cog("LLMCommands")
        if cog is None:
            raise RuntimeError("LLMCommands 沒有載入，乾爹串借不到工具輪")
        return cog

    @property
    def llm_service(self):
        return self._cog().llm_service

    async def askai_tools(self, **kwargs):
        return await self._cog().askai_tools(**kwargs)

    async def tool_reply(self, tools, **kwargs):
        return await self._cog().tool_reply(tools, **kwargs)


class SponsorCommands(commands.Cog):
    def __init__(self, bot, *, store: Optional[SponsorStore] = None, settings: SponsorSettings = SETTINGS,
                 documents: Optional[DocumentOrders] = None):
        self.bot = bot
        self.store = store or SponsorStore()
        self.settings = settings
        self.chat = ThreadChat(_Engine(bot), bot, store=self.store, settings=settings)
        # 做檔單是 bot 共用的那一份（建做檔工具的 /askai 工具組也用它）：乾爹串的檔交到這裡
        self.documents = documents or get_document_orders()
        self.documents.set_desk("sponsor_chat", ThreadDocumentDesk(bot, self.store))
        self._doc_sweep = None
        self.research = Research(runner=HermesJobs(), threads=self.store, post=self._post_to_thread, settings=settings)
        self._research_task = None
        #: 啟動時補做錯過的加成變化只做一次（on_ready 在重新連線時會再觸發）
        self._locks_checked = False
        self._bumper = panel_bump.PanelBumper(PANEL_PATH, lambda channel: channel.send(view=render_panel()),
                                              custom_ids={"sponsor:open", "sponsor:history:0", "sponsor:quota"})
        #: 發面板（綁定、主控台重發）與收面板排隊做：同時跑時兩邊讀到同一份舊紀錄，會多留一則說明
        self._panel_lock = asyncio.Lock()
        bot.add_dynamic_items(*DYNAMIC_ITEMS)

    @staticmethod
    def _now() -> datetime:
        return datetime.now(APP_TZ)

    async def cog_load(self) -> None:
        # 上次跑到一半的研究先收掉，再開工作者（收的時候要查資料庫、叫 Hermes，丟背景做，不擋載入）
        spawn(self._start_research(), name="交辦研究啟動")
        # 對話（乾爹串、/askai 高階）的 Hermes session 不記在工作表：上次當掉或重啟時跑到一半的，題目與對話還留在 Hermes
        spawn(HermesJobs().purge_chat_sessions(), name="清掉 Hermes 對話上次留下的 session")

    async def _start_research(self) -> None:
        try:
            await self.research.recover()
        finally:
            # 收不掉上次的也要開工作者：不然之後確認的研究都不會跑
            self._research_task = supervise(self.research.run_forever, name="交辦研究")

    @commands.Cog.listener()
    async def on_member_update(self, before, after) -> None:
        """加成的狀態變了：這個伺服器裡他的乾爹串鎖起來或解開。"""
        if is_sponsor(before) != is_sponsor(after):
            spawn(sync_owner_locks(self.bot, self.store, after), name="乾爹串的鎖")

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if not self._locks_checked:
            self._locks_checked = True
            spawn(self._reconcile_locks(), name="乾爹串的鎖（啟動時）")
            # 上次沒做完、沒交的檔：伺服器資料到了才收（交檔要讀伺服器的上傳上限），之後每小時清一次留在 Anthropic 的檔
            spawn(self.documents.recover(), name="Claude 做檔重啟收尾")
            self._doc_sweep = supervise(lambda: periodic(3600, self.documents.sweep, name="Claude 做檔清殘檔"),
                                        name="Claude 做檔清殘檔")

    async def _reconcile_locks(self) -> None:
        """bot 沒在線時有人取消或重新加成：照現在的狀態補鎖、補解（乾爹頻道沒綁就不做）。"""
        channel_id = await ChannelConfig.get_configured_id(SPONSOR_CHANNEL_KEY, caller="sponsor_commands")
        channel = self.bot.get_channel(channel_id) if channel_id else None
        if channel is not None:
            await reconcile_locks(self.store, channel)

    async def cog_unload(self) -> None:
        if self._research_task is not None:
            self._research_task.cancel()
        if self._doc_sweep is not None:
            self._doc_sweep.cancel()

    async def _post_to_thread(self, thread_id: int, text: str) -> None:
        thread = await fetch_thread(self.bot, thread_id)
        if thread is None:
            raise LookupError(f"找不到串 {thread_id}")
        await send_model_text(thread.send, text)

    @app_commands.command(name="research", description="加成伺服器乾爹專屬：交辦研究（在自己的乾爹串裡用）")
    @app_commands.describe(topic="想查的題目，寫清楚想知道什麼")
    async def research_cmd(self, interaction: discord.Interaction, topic: str):
        if not await require_access(interaction, sponsor_only=True):
            return
        # 查額度、佇列要幾次資料庫往返：先回應，免得超過三秒互動失效
        await interaction.response.defer(ephemeral=True, thinking=True)
        result = await self.research.order(interaction.user.id, interaction.channel_id, topic)
        if isinstance(result, str):
            await interaction.followup.send(result, ephemeral=True)
            return
        try:
            await interaction.channel.send(view=render_quote(result))     # 報價貼在串裡（有按鈕，串裡的 AI 不當成對話）
        except discord.HTTPException as exc:
            logger.warning("交辦研究：報價貼不出去：%s", exc)
            await self.research.drop(result.job_id)
            await interaction.followup.send("⚠️ 報價貼不出去，這張單取消了，請稍後再試。", ephemeral=True)
            return
        await interaction.followup.send("報價貼在串裡了，按「確認交辦」才開始。", ephemeral=True)

    async def press_research(self, interaction: discord.Interaction, action: str, job_id: str) -> None:
        if action == "confirm":
            reply = await self.research.confirm(job_id, interaction.user.id)
        else:
            reply = await self.research.cancel(job_id, interaction.user.id)
        if not reply.final:
            # 暫停、出錯、不是下單的人：只回按的人，報價與按鈕留著可以再按
            await interaction.response.send_message(reply.text, ephemeral=True)
            return
        await interaction.response.edit_message(view=_text_view(reply.text))

    def _note_channel_id(self, fallback: int) -> int:
        """說明在哪個頻道：先看說明自己的紀錄，舊紀錄沒有這欄就看面板紀錄，都沒有用 `fallback`（綁的頻道）。"""
        recorded = panel_bump.load_runtime(PANEL_PATH).get(NOTE_CHANNEL_KEY)
        return int(recorded) if recorded else (self._bumper.recorded_channel_id() or int(fallback))

    async def post_panel(self, channel) -> str:
        """綁乾爹頻道時：發面板與置頂的說明，舊的兩則（換頻道時在原本的頻道）與舊的釘選通知刪掉；照紀錄刪完，舊的與
        這次的頻道都再翻一次，清掉舊程式漏刪的殘留面板與說明。回給綁定畫面的幾行：發了什麼；舊的刪不掉、沒辦法確認的
        照實講，講在哪個頻道。"""
        async with self._panel_lock:
            # 主控台重發可能排在解除或換頻道後面：輪到時這裡已經不是乾爹頻道就不發
            if await ChannelConfig.get_configured_id(SPONSOR_CHANNEL_KEY, caller="sponsor_commands") != channel.id:
                return "這個頻道已經不是乾爹頻道（剛解除或換了頻道），面板沒有發。"
            # 置底會改掉面板紀錄：舊面板與舊說明在哪先讀；舊紀錄沒記說明的頻道就先記下，舊說明刪不掉、新的又發不出去時
            # 下次才找得到它
            runtime = panel_bump.load_runtime(PANEL_PATH)
            note_channel_id = self._note_channel_id(channel.id)
            if not runtime.get(NOTE_CHANNEL_KEY):
                panel_bump.update_runtime(PANEL_PATH, **{NOTE_CHANNEL_KEY: note_channel_id})
            guild = channel.guild
            old_channel = channel if note_channel_id == channel.id else guild.get_channel(note_channel_id)
            recorded = self._bumper.recorded_channel_id()
            panel_at = recorded or channel.id
            panel_channel = channel if panel_at == channel.id else guild.get_channel(panel_at)
            # 置底有紀錄只照 id 刪、沒紀錄只翻這次的頻道：其他頻道（有紀錄時連這次的）的殘留先翻出來清掉，
            # 紀錄那一則留給置底照 id 刪
            olds = [("面板", where.id, await self._bumper.sweep(where))
                    for where in _present(channel, panel_channel, old_channel) if recorded or where is not channel]
            bumped = await self._bumper.bump_report(channel)
            olds.append(("面板", panel_at, Swept(int(bumped.deleted_old), bumped.old_left, bumped.unread)))
            note_id = runtime.get(NOTE_KEY)
            by_id = await _delete_note(old_channel, note_id) if note_id else Swept()
            # 照 id 刪完再翻釘選（新頻道以前綁過留下的也算）；照 id 刪不掉的那則不再刪一次
            skip = int(note_id) if by_id.left else None
            notes = [("說明", note_channel_id, by_id)] + [
                ("說明", where.id, await _delete_pinned_notes(where, skip=skip)) for where in _present(old_channel, channel)]
            note, head = await _post_note(channel, old_left=any(cleared.left for _, _, cleared in notes))
            olds += notes
            # 新頻道也清：以前綁過這裡留下的；這則說明的通知交給 _post_note
            for where in _present(old_channel, channel):
                olds.append(("釘選通知", where.id,
                             await _delete_old_pin_notices(where, keep=note.id if note is not None else None)))
            return "\n".join([head, *_old_lines(olds, channel.id)])

    async def remove_panel(self, guild, channel_id: int) -> str:
        """解除乾爹頻道時：刪面板、說明與舊的釘選通知，照 id 刪完再翻一次釘選與最近的訊息（舊程式可能漏刪），清掉紀錄；
        頻道已經不在就只清紀錄。回給綁定畫面的幾行，分開講刪掉了（釘選通知講幾則）、本來就不在、所在的頻道不在、
        刪不掉、沒辦法確認。"""
        async with self._panel_lock:
            runtime = panel_bump.load_runtime(PANEL_PATH)
            note_channel = guild.get_channel(self._note_channel_id(channel_id))
            # 有面板紀錄照紀錄刪（綁的頻道不在了也刪得到），再把綁的頻道、面板與說明所在的頻道都翻一次找殘留
            panel = await self._bumper.remove(guild.get_channel(int(channel_id)),
                                              guild.get_channel(self._bumper.recorded_channel_id() or 0), note_channel)
            note_id = runtime.get(NOTE_KEY)
            by_id = await _delete_note(note_channel, note_id) if note_id else None
            # 照 id 刪完再翻釘選；照 id 刪不掉的那則不再刪一次
            pinned = await _delete_pinned_notes(note_channel, skip=int(note_id) if by_id and by_id.left else None)
            note = merge_swept(by_id, pinned) if by_id else pinned
            notices = await _delete_old_pin_notices(note_channel)
            # 說明或通知可能還在：記下說明在哪個頻道，面板紀錄清掉後下次才找得到；照 id 刪不掉的那則紀錄留著
            unsure = note.left or note.unread or notices.left or notices.unread
            fields = {NOTE_CHANNEL_KEY: note_channel.id if unsure else None}
            if not (by_id and by_id.left):
                fields.update({NOTE_KEY: None, NOTE_PINNED_KEY: None})
            panel_bump.update_runtime(PANEL_PATH, **fields)
            note_name = ("置頂的說明" if runtime.get(NOTE_PINNED_KEY) is not False or pinned.deleted or pinned.left
                         else "說明")
            return _removed_lines((("面板", panel), (note_name, note)), notices)

    async def _show(self, interaction: discord.Interaction, view: discord.ui.LayoutView, *, in_place: bool) -> None:
        if in_place:
            await interaction.edit_original_response(view=view)
        else:
            await interaction.followup.send(view=view, ephemeral=True)

    async def press(self, interaction: discord.Interaction, action: str, arg: Optional[int]) -> None:
        """面板上的按鈕回一則新的（只有本人看得到）；過往對話裡的按鈕改那一則。"""
        in_place = bool(getattr(getattr(interaction.message, "flags", None), "ephemeral", False))
        if in_place:
            await interaction.response.defer()
        else:
            await interaction.response.defer(ephemeral=True, thinking=True)
        if action == "open":
            view = _text_view(await self.open_thread(interaction))
        elif action == "quota":
            view = _text_view(await self.quota(interaction.user.id))
        elif action == "history":
            view = await self.history(interaction.user.id, arg or 0)
        elif action == "delete":
            view = await self.ask_delete(interaction.user.id, arg)
        else:
            view = await self.delete(interaction.user.id, arg)
        await self._show(interaction, view, in_place=in_place)

    async def open_thread(self, interaction: discord.Interaction) -> str:
        user, channel = interaction.user, interaction.channel
        if switches.current().sponsor_chat_mode != "on":
            return PAUSED
        ledger = get_ledger()
        try:
            today = await ledger.abudget_today()
            used = await ledger.aspent(SPONSOR, str(user.id))
        except LedgerError as exc:
            logger.warning("乾爹串：讀不到 %s 用了多少，這次不開串：%s", user.id, exc)
            return "⚠️ 額度暫時查不到，請稍後再試。"
        if used >= today.person_usd:
            if today.relaxed:
                # 放寬的最後幾天上限每天照帳重算：跟結算時給本人的提醒同一句（明天重算），不講重置日
                return notice_line(Notice(f"user:{user.id}", 1.0, used, today.person_usd, relaxed=True,
                                          last_day=today.last_day, base_usd=today.base_person_usd)) + \
                    "今天可以先用本地的 /askai。"
            return (f"你這期的乾爹額度用完了（${used:.2f}／${today.person_usd:.2f}），{ledger.period()[1]:%m/%d} 重置；"
                    "期間可以用本地的 /askai。")
        if today.spent_usd >= today.total_usd:
            return f"這期的 Claude 總額度用完了，{ledger.period()[1]:%m/%d} 重置；期間可以用本地的 /askai。"
        thread = await channel.create_thread(name=NEW_THREAD_NAME, type=discord.ChannelType.private_thread,
                                             invitable=False, auto_archive_duration=self.settings.idle_archive_minutes)
        now = self._now()
        try:
            await asyncio.to_thread(self.store.add, SponsorThread(thread.id, interaction.guild.id, user.id, DEFAULT_MODEL,
                                                                  now, now))
        except SponsorStoreError as exc:
            logger.error("乾爹串：登記不進去，刪掉剛開的串 thread=%s：%s", thread.id, exc)
            await thread.delete()
            return "⚠️ 這次沒開成，請稍後再試。"
        await thread.add_user(user)
        await thread.send(view=first_message(thread.id))
        await archive_extra_threads(self.bot, self.store, user.id, self.settings, now=now)
        logger.info("乾爹串：%s 開了 %s", user.id, thread.id)
        return f"開好了：{thread.mention}"

    async def quota(self, user_id: int) -> str:
        ledger = get_ledger()
        try:
            today = await ledger.abudget_today()
            used = await ledger.aspent(SPONSOR, str(user_id))
        except LedgerError as exc:
            logger.warning("乾爹額度：讀不到用量帳：%s", exc)
            return "⚠️ 額度暫時查不到，請稍後再試。"
        start, end = ledger.period()
        return quota_text(used=used, limit=today.person_usd, pool_used=today.spent_usd, pool_limit=today.total_usd,
                          period_start=start, period_end=end, settings=self.settings, relaxed=today.relaxed,
                          last_day=today.last_day, base_usd=today.base_person_usd)

    async def history(self, user_id: int, page: int, notice: Optional[str] = None) -> discord.ui.LayoutView:
        size = self.settings.page_size
        try:
            total = await asyncio.to_thread(self.store.owner_count, user_id)
            page = min(max(page, 0), max(0, (total - 1) // size))
            threads = await asyncio.to_thread(self.store.owner_threads, user_id, limit=size, offset=page * size)
            costs = await get_ledger().aspent_by_refs([str(t.thread_id) for t in threads])
        except (SponsorStoreError, LedgerError) as exc:
            logger.warning("過往對話：讀不到 %s 的串：%s", user_id, exc)
            return _text_view("⚠️ 過往對話暫時讀不到，請稍後再試。")
        names = {}
        for thread in threads:
            found = await fetch_thread(self.bot, thread.thread_id)
            if found is not None:
                names[thread.thread_id] = found.name
        return render_history(threads, names, costs, page=page, total=total, page_size=size, notice=notice)

    async def _own_thread(self, user_id: int, thread_id: Optional[int]) -> Optional[SponsorThread]:
        if thread_id is None:
            return None
        thread = await asyncio.to_thread(self.store.get, thread_id)
        return thread if thread is not None and thread.owner_id == user_id else None

    async def ask_delete(self, user_id: int, thread_id: Optional[int]) -> discord.ui.LayoutView:
        thread = await self._own_thread(user_id, thread_id)
        if thread is None:
            return await self.history(user_id, 0, notice="找不到這串，或這串不是你開的。")
        found = await fetch_thread(self.bot, thread.thread_id)
        return render_confirm(thread.thread_id, found.name if found is not None else "（找不到這串）")

    async def delete(self, user_id: int, thread_id: Optional[int]) -> discord.ui.LayoutView:
        thread = await self._own_thread(user_id, thread_id)
        if thread is None:
            return await self.history(user_id, 0, notice="找不到這串，或這串不是你開的。")
        await self.research.stop_for_thread(thread.thread_id)      # 這串的研究：沒開始的取消、跑著的叫停
        await self.documents.cancel_thread(thread.thread_id)       # 這串做到一半的檔：停下來、照已花的結算、刪檔
        try:
            found = await fetch_thread(self.bot, thread.thread_id, raise_errors=True)
            if found is not None:
                await found.delete()
        except discord.HTTPException as exc:   # 邊界：Discord 那邊沒刪成就不刪登記，免得串還在、卻認不出是乾爹串
            logger.warning("乾爹串：刪除 %s 失敗：%s", thread.thread_id, exc)
            return await self.history(user_id, 0, notice="⚠️ 這次沒刪成，請稍後再試。")
        await asyncio.to_thread(self.store.delete, thread.thread_id)
        logger.info("乾爹串：%s 刪了 %s", user_id, thread.thread_id)
        return await self.history(user_id, 0, notice="已刪除（只留花費紀錄）。")

    async def choose_model(self, interaction: discord.Interaction, thread_id: int, model: str) -> None:
        thread = await self._own_thread(interaction.user.id, thread_id)
        if thread is None or model not in SPONSOR_MODELS:
            await interaction.response.send_message("只有開這串的人能改模型。", ephemeral=True)
            return
        await asyncio.to_thread(self.store.set_model, thread_id, model)
        await interaction.response.send_message(f"之後用 {_model_label(model)} 回答。", ephemeral=True)


async def setup(bot):
    await bot.add_cog(SponsorCommands(bot))
