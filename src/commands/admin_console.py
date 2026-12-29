"""管理主控台：群主的管理操作都在一則訊息上輪流顯示幾個畫面（主選單、機器人狀態、頻道設定、角色管理、伺服器資訊、文章轉發、AI、線上模型用量、交易看板、
別人的伺服器、模型），每個畫面都有「回主控台」，操作結果寫在畫面最上面一行；私訊與伺服器裡同一份，重啟後按鈕照樣能按。

架構定位：介面層（commands）的 view 與流程，沒有自己的 cog。
  上層：`commands.management_commands`（/server_manager、/server_info 進來；`cog_load` 登記這裡的 DynamicItem）。
  下層：各畫面的本體——`commands.admin_status.render_status`、`commands.channel_panel.render`（這兩個模組上有「回主控台」的按鈕、
  是它們 import 這裡；這裡要畫它們時才載入，模組層不互相 import）、各功能的 cog（用 `interaction.client.get_cog` 取，不 import：
  `ManagementCommands.open_roles`、`ArticleCommands` 的 `monitor_status_text`／`api_test_report`／`resend_result`／`baha_sync_result`、
  `RollCallCommands.deliver_admin_panel`、`PersonalityCommands` 的 `write_diary_now`／`start_persona_test`／
  `knowledge_promoted`／`knowledge_comparisons`／`revert_knowledge`／`start_knowledge_evening`、`OwnerAlertCommands` 的 `foreign_guilds`／
  `decide_guild_access`／`residency_screen`／`start_residency_op`／`resume_residency`）、
  `utils.discord_content`（換畫面、錯誤邊界、訊息上的 custom_id、翻私訊清舊主控台）、`utils.discord_members`（群主檢查、私訊裡找伺服器、取成員）。

介面：
- `send_console(interaction, screen="home")`：回一則主控台（伺服器裡只有本人看得到；私訊裡一般訊息，並刪掉私訊裡上一則主控台）。
- `screen_box(title, notice=, colour=)`／`screen_view(box, *rows)`：畫面的外框與按鈕列，別的模組的畫面也用；`back_button()`：回主控台。
- `render_console(notice=, busy=)`：主選單；`render_info`／`render_info_list`／`render_articles`／`render_api_test`／`render_api_result`／
  `render_ai`／`render_knowledge`／`render_comparisons`：各畫面（都回 LayoutView）；`channel_lines(guild)`／`role_lines(guild)`：伺服器資訊的清單內容；
  `model_text_lines()`：AI 畫面上模型回答換字的統計（昨天、近 7 天）；`render_claude`／`claude_usage_lines(summary, budget, provider=)`：
  線上模型用量畫面（這期起訖與還能用幾天、總額已用與兩個工作區各用多少、起點、每人上限、替乾爹留的、夜間今天還能花的、
  各功能、花最多的乾爹、今天的網搜），`BillingDayModal` 設結算日，
  「重發乾爹面板」在綁好的乾爹頻道重發面板與置頂說明（`SponsorCommands.post_panel`）；
  `render_updates`：兩家共用的模型更新畫面。試答、回復和改策略先顯示確認畫面，按下後重查版本與價目；
  `render_guilds(entries, notice=, page=, busy=)`：別人的伺服器（名稱、擁有者、人數、處置，每個一排「留著」「退出」）；
  `render_models(data, notice=, busy=, page=)`／`model_rows(data)`：模型（角色、格子、顯示卡、每顆一行、多選選單 `ResidencySelect`）；
  `render_roles(data)`／`role_candidates(data, role)`：換角色（四個單選選單 `ModelRoleSelect`，向量只顯示）；
  `render_role_plan(plan)`：確認畫面（`ModelOpButton`「確定換」，有 ⛔ 不放）。
- `dispatch(interaction, screen, action=, page=)`：按鈕按下去的入口（檢查群主、找伺服器、換畫面、錯誤邊界）。
- `ConsoleButton`：DynamicItem，custom_id `console:<screen>[:<action>[:<page>]]`；`ResidencySelect`：`models:pick:<頁>`；`ModelRoleSelect`：`models:role:<角色>`；
  `ModelOpButton`：`models:do:<角色>:<新>:<舊>`（模型名稱的短碼，按下時照現況解回、對不到＝畫面過期）；`LegacyMenuButton`：舊版選單（伺服器管理三顆、
  伺服器資訊兩顆、角色管理三顆）的 custom_id，按了把那則訊息換成主控台；`DYNAMIC_ITEMS` 給 cog_load 登記。

規則：
- 入口只有 `/server_manager`（`/server_info` 直接開在伺服器資訊那一頁）：私訊裡傳文字不會叫出選單（私訊的對話留給之後的 AI 私聊）。
- 只有群主能用（`_ACCESS`）；每顆按鈕、每個表單都自己檢查，不信任選單是誰叫出來的。
- 每個操作都改主控台這一則（`edit_screen`），不另發訊息：子畫面有「回主控台」或「回上一層」、結果寫在標題下那一行、
  要等的先切成「處理中」（按鈕全灰）再做；一次互動是錯誤邊界（`guarded_screen`），做壞了換回主選單並標錯誤。
- 需要伺服器的操作在私訊裡用 bot 唯一的伺服器（`home_guild`）；bot 不只在一個伺服器就請到伺服器裡操作。
- 要輸入東西的（重送文章、人格測試）開表單，送出後一樣改回主控台那一則（表單從按鈕開的，送出的互動也能改原訊息）。

例外與決策：
- 各功能的本體留在各自的 cog，這裡只負責畫面與接線：斜線指令（/article_manager、/ai_diary、/persona_agent_test、/rollcall_panel）照舊能用。
- 「開始／停止監控」沒放進來：它綁的是「在哪個頻道打指令」，私訊裡沒有這個頻道，仍用 /article_manager。
- 幽靈點名面板是另一則常駐訊息（群主私訊；`RollCallCommands.deliver_admin_panel` 刪舊發新、記位置），主控台只回連結：
  面板常用、要固定找得到；主控台每次 /server_manager 都是新的一則。
- 測 API 的 JSON 檔只有 /article_manager 那條路會附；主控台畫面放文字摘要與截短的預覽（一則新版版面放不下三個檔）。
- 「本週新升的知識」一顆按鈕退回一條、不再確認：退回只改狀態、列還在，按錯了把狀態改回可信就好；
  退回後畫面重列、回第一頁（頁碼欄位放的是詞義 id）。
- 人格 agent 測試、立即寫日記、立即查證新詞、模型的載入與卸載都在背景跑、結果私訊一行（等模型可能超過互動
  token 的 15 分鐘，畫面不能停在「處理中」），主控台只講「開始了」；模型的操作中控制項灰著，再按回「還在做」。
- 「模型」的選單是勾選式（預設勾起、整頁換掉）：常駐只有幾顆，群主要一眼看到勾了哪些；這一頁有哪幾顆只認送出那則訊息上的
  選單選項，畫面開到送出之間清單位移時，沒看到的那顆不會被當成取消。
- 別人的伺服器：「留著」「退出」與那則私訊上的按鈕是同一份處置（`OwnerAlertCommands.decide_guild_access`），這裡只畫畫面；
  按鈕的頁碼欄位放的是伺服器 id，按完重列、回第一頁（還沒決定的排前面，剛處置的那個位置也變了）。
- 同一則訊息的 custom_id 不能重複（Discord 整則退件、錯誤看不出哪兩顆撞）：`screen_view` 組畫面時就擋，翻頁按鈕只在超過一頁時放。
- 私訊裡清舊主控台認的是按鈕的 custom_id：主控台自己的、舊版選單的，和停在子畫面時的頻道綁定／角色管理／機器人狀態按鈕；
  警報私訊（`owner:retest:`）與點名面板（`rollcall:`）是別的訊息，刻意不認。
- 私訊裡每次 /server_manager 會刪掉上一則主控台（翻最近幾則找 bot 自己發、上面有主控台按鈕的），不另記位置；
  伺服器裡的主控台是只有本人看得到的訊息，關掉就沒了，不用清。
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Optional, Sequence

import discord

from sys_settings import switches
from sys_settings.admin_console_settings import ADMIN_CONSOLE_SETTINGS
from sys_settings.llm_settings import KnowledgeJobSettings
from sys_settings.time_settings import APP_TZ
from utils import owner_alerts
from llm.ambient.ambient_knowledge import gist
from llm.storage.sponsor_store import SPONSOR_CHANNEL_KEY
from services import claude_usage, model_updates as updates
from utils.chinese_text import model_text_stats
from utils.background_tasks import spawn
from utils.discord_content import (DISCORD_IO_ERRORS, edit_screen, guarded_screen, message_custom_ids, split_message,
                                   sweep_bot_messages)
from utils.discord_members import (FOREIGN_GUILD_IDLE, GUILD_ACCESS_CHOICES, home_guild, no_home_guild_reason,
                                   require_access, resolve_member)
from utils.utils import ChannelConfig, paginate, safe_send_interaction_message

logger = logging.getLogger(__name__)

#: 畫面、畫面裡的動作、頁碼；動作不能是純數字，純數字那段才會被當成頁碼
CONSOLE_TEMPLATE = r"console:(?P<screen>[a-z_]+)(?::(?P<action>[a-z][a-z0-9_]*))?(?::(?P<page>\d+))?"
LEGACY_TEMPLATE = (r"(?P<action>role_manager|set_channel|bot_status|list_channels|list_roles|"
                   r"set_role_permissions|list_role_permissions|remove_role_permissions)")
#: 日記、人格測試與夜間資料庫的 cog 名稱（`commands.personality_commands` 的 cog）
AI_COG = "PersonalityCommands"
#: 誰能用；要放寬到管理員只改這裡（私訊裡只放得了群主）
_ACCESS = dict(owner_only=True, allow_dm=True)
_NO_COG = "⚠️ 這個功能的模組沒有載入，請看 log。"
#: 一則新版版面的文字總長上限是 4000，清單類的內容留一點給標題與結果那行
_TEXT_LIMIT = 3600
#: 私訊裡找上一則主控台要翻幾則
_DM_SCAN_LIMIT = 25
_AI_DESCRIPTION = "寫日記、測試人格、查證新詞、看本週新升的知識與同題比對"
#: 選單上的每一組：畫面代號、名稱、說明、按鈕文字
ACTIONS: tuple[tuple[str, str, str, str], ...] = (
    ("status", "機器人狀態", "每一項紅黃綠：模型後端、資料庫、爬蟲、Discord 權限、商品市集…，每項可重測", "開啟"),
    ("channels", "頻道設定", "每一項功能綁在哪個頻道、改綁、解除", "開啟"),
    ("roles", "角色管理", "Trader、Moderator 對應哪些身份組", "開啟"),
    ("info", "伺服器資訊", "列出頻道與身份組的 ID（一頁一頁翻）", "開啟"),
    ("articles", "文章轉發", "監控狀態、測 API、重送一篇、同步巴哈最近 3 天", "開啟"),
    ("rollcall", "幽靈點名", "管理面板私訊給你：開關、手動點名、身份組、點名範圍", "私訊面板"),
    ("ai", "AI", _AI_DESCRIPTION, "開啟"),
    ("claude", "線上模型用量", "查看 Claude 和 OpenAI 花費、網搜次數與帳期，管理模型更新和 Claude 結算日", "開啟"),
    ("market", "交易看板", "還沒結束的交易、每位觀星者要處理幾筆、週報沒送到的", "開啟"),
    ("guilds", "別人的伺服器", "別人把機器人拉進去的伺服器：誰的、幾個人、留著或退出", "開啟"),
    ("models", "模型", "哪幾顆一直載著；勾＝現在就載、取消＝現在就卸（設定檔跟著改）", "開啟"),
)
_RESEND_KINDS = (("article", "官網公告（文章 ID）"), ("fb", "FB 貼文（資料庫 ID）"),
                 ("it_article", "IT 文章（hkepc_id）"), ("telegram", "Telegram（db id 或 msg #id）"))


# ────────────────────────────────────────────
#  畫面：只看現況，回 LayoutView
# ────────────────────────────────────────────

_DEFAULT_COLOUR = discord.Color.blurple()


def screen_box(title: str, *, notice: Optional[str] = None,
               colour: discord.Color = _DEFAULT_COLOUR) -> discord.ui.Container:
    """每個畫面的外框：標題（結果那一行接在標題下）加一條分隔線；別的模組畫的畫面（狀態、頻道、角色）也用它。"""
    box = discord.ui.Container(accent_colour=colour)
    box.add_item(discord.ui.TextDisplay(title + (f"\n{notice[:500]}" if notice else "")))
    box.add_item(discord.ui.Separator())
    return box


def screen_view(box: discord.ui.Container, *rows: Sequence[discord.ui.Item]) -> discord.ui.LayoutView:
    """外框加幾排按鈕（一排最多 5 顆、選單一排一個）組成一個畫面。同一則訊息的 custom_id 不能重複（Discord 會整則退件、
    錯誤訊息看不出是哪兩顆撞），這裡先擋下來。"""
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(box)
    for items in rows:
        row = discord.ui.ActionRow()
        for item in items:
            row.add_item(item)
        view.add_item(row)
    ids = [getattr(getattr(c, "item", c), "custom_id", None) for c in view.walk_children()]
    ids = [cid for cid in ids if cid]
    if len(ids) != len(set(ids)):
        raise ValueError(f"同一則訊息的 custom_id 重複：{sorted(cid for cid in set(ids) if ids.count(cid) > 1)}")
    return view


def _clip(text: str) -> str:
    # 從換行處切：清單裡每一行可能是一條連結，切在中間會留下半截網址
    return text if len(text) <= _TEXT_LIMIT else split_message(text, _TEXT_LIMIT)[0] + "\n…（太長，後面截掉）"


def back_button(*, disabled: bool = False) -> "ConsoleButton":
    """各畫面（含別的模組畫的機器人狀態、頻道設定）共用的「回主控台」。"""
    return ConsoleButton("home", label="↩️ 回主控台", disabled=disabled)


def render_console(*, notice: Optional[str] = None, busy: bool = False) -> discord.ui.LayoutView:
    """主選單：一段標題、每組一段說明加一顆按鈕；busy 時全灰（處理中，防再按一次）。"""
    box = screen_box("## 伺服器管理\n-# 只有群主能用；私訊裡打 /server_manager 也能叫出來", notice=notice)
    for screen, title, desc, label in ACTIONS:
        style = discord.ButtonStyle.primary if screen == "status" else discord.ButtonStyle.secondary
        box.add_item(discord.ui.Section(discord.ui.TextDisplay(f"**{title}**\n-# {desc}"),
                                        accessory=ConsoleButton(screen, label=label, style=style, disabled=busy)))
    return screen_view(box)


# ── 伺服器資訊 ──

def channel_lines(guild: discord.Guild) -> list[tuple[str, str]]:
    """(分組, 一行)：頻道依類別與位置排、照型別分組。"""
    groups = {"📁 類別": [], "📝 文字頻道": [], "🔊 語音頻道": [], "📌 論壇頻道": [], "⚪ 其他頻道": []}
    for channel in sorted(guild.channels, key=lambda c: (c.category.position if c.category else -1, c.position)):
        if isinstance(channel, discord.CategoryChannel):
            group = "📁 類別"
        elif isinstance(channel, discord.TextChannel):
            group = "📝 文字頻道"
        elif isinstance(channel, discord.VoiceChannel):
            group = "🔊 語音頻道"
        elif isinstance(channel, discord.ForumChannel):
            group = "📌 論壇頻道"
        else:
            group = "⚪ 其他頻道"
        groups[group].append(f"{channel.name}（ID: {channel.id}）")
    return [(f"{group}（{len(lines)}）", line) for group, lines in groups.items() for line in lines]


def role_lines(guild: discord.Guild) -> list[tuple[str, str]]:
    """(分組, 一行)：身份組由高到低，@everyone 不列。"""
    roles = [r for r in sorted(guild.roles, key=lambda r: r.position, reverse=True) if not r.is_default()]
    return [(f"🎭 身份組（{len(roles)}）", f"{role.name}（ID: {role.id}）") for role in roles]


def _grouped_page(entries: list[tuple[str, str]], page: int) -> tuple[str, int, int]:
    """分頁後這一頁的文字：組別變了就補標題；從上一頁接著的組別標「（續）」。"""
    size = ADMIN_CONSOLE_SETTINGS.list_page_size
    items, page, pages = paginate(entries, page, size)
    carried = entries[page * size - 1][0] if page else None
    lines: list[str] = []
    current = None
    for group, line in items:
        if group != current:
            if lines:
                lines.append("")
            lines.append(f"**{group}**" + ("（續）" if current is None and group == carried else ""))
            current = group
        lines.append(line)
    return _clip("\n".join(lines) or "（沒有）"), page, pages


def render_info(guild: discord.Guild, *, notice: Optional[str] = None) -> discord.ui.LayoutView:
    """伺服器資訊的入口：兩個清單各一顆按鈕。"""
    roles = sum(1 for r in guild.roles if not r.is_default())
    box = screen_box("## 伺服器資訊\n-# 列出頻道與身份組的 ID，一頁一頁翻", notice=notice, colour=discord.Color.greyple())
    box.add_item(discord.ui.TextDisplay(f"**{guild.name}**　頻道 {len(guild.channels)} 個 · 身份組 {roles} 個"))
    return screen_view(box, [
        ConsoleButton("info", "channels", 0, label="📝 列出頻道", style=discord.ButtonStyle.primary),
        ConsoleButton("info", "roles", 0, label="🎭 列出身份組"),
        back_button(),
    ])


def render_info_list(guild: discord.Guild, kind: str, page: int) -> discord.ui.LayoutView:
    """頻道或身份組的清單一頁；超過一頁才有上一頁／下一頁，頁碼夾回合法範圍。"""
    if kind == "channels":
        title, entries = "📝 頻道列表", channel_lines(guild)
        footnote = "-# 綁定功能用的頻道請走主控台的「頻道設定」，不必抄 ID。"
    else:
        title, entries = "🎭 身份組列表", role_lines(guild)
        footnote = "-# Trader、Moderator 對應哪些身份組在「角色管理」設。"
    text, page, pages = _grouped_page(entries, page)
    box = screen_box(f"## {title}\n-# {guild.name} · 共 {len(entries)} 個 · 第 {page + 1}／{pages} 頁", colour=discord.Color.greyple())
    box.add_item(discord.ui.TextDisplay(text))
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay(footnote))
    buttons: list[discord.ui.Item] = []
    if pages > 1:
        buttons.append(ConsoleButton("info", kind, max(page - 1, 0), label="◀ 上一頁", disabled=page <= 0))
        buttons.append(ConsoleButton("info", kind, min(page + 1, pages - 1), label="下一頁 ▶", disabled=page >= pages - 1))
    buttons.append(ConsoleButton("info", label="↩️ 回上一層"))
    return screen_view(box, buttons)


# ── 文章轉發 ──

def render_articles(cog, *, notice: Optional[str] = None, busy: bool = False) -> discord.ui.LayoutView:
    """文章轉發：監控現況直接寫在畫面上；測 API、重送、巴哈同步的結果寫在標題下那一行。"""
    box = screen_box("## 📰 文章轉發\n-# 開始／停止監控要在要發文的頻道用 /article_manager", notice=notice, colour=discord.Color.blue())
    box.add_item(discord.ui.TextDisplay(cog.monitor_status_text()))
    return screen_view(box, [
        ConsoleButton("articles", label="🔄 監控狀態", disabled=busy),
        ConsoleButton("articles", "test", label="🧪 測試 API", disabled=busy),
        ConsoleButton("articles", "resend", label="📨 重送一篇", style=discord.ButtonStyle.primary, disabled=busy),
        ConsoleButton("articles", "baha", label="🔁 同步巴哈最近 3 天", disabled=busy),
    ], [back_button(disabled=busy)])


def render_api_test(*, notice: Optional[str] = None, busy: bool = False) -> discord.ui.LayoutView:
    """測哪個 API：單一個或全部。"""
    box = screen_box("## 🧪 測試 API\n-# 測 scraper 服務的健康檢查與資料端點；結果會換成一頁文字", notice=notice, colour=discord.Color.blue())
    return screen_view(box, [
        ConsoleButton("articles", "test_article", label="主要文章 API", disabled=busy),
        ConsoleButton("articles", "test_fb", label="FB API", disabled=busy),
        ConsoleButton("articles", "test_ptt", label="PTT API", disabled=busy),
        ConsoleButton("articles", "test_all", label="全部 API", style=discord.ButtonStyle.success, disabled=busy),
    ], [ConsoleButton("articles", label="↩️ 回上一層", disabled=busy)])


def render_api_result(text: str) -> discord.ui.LayoutView:
    box = screen_box("## 🧪 API 測試結果", colour=discord.Color.blue())
    box.add_item(discord.ui.TextDisplay(_clip(text)))
    return screen_view(box, [ConsoleButton("articles", "test", label="🔁 再測"), ConsoleButton("articles", label="↩️ 回上一層")])


# ── AI ──

#: 回答換字統計裡的功能代號 → 主控台上的叫法（沒列到的照代號顯示）
_MODEL_TEXT_FEATURES = {"askai": "/askai", "ambient": "插話", "diary": "日記", "sponsor_chat": "乾爹串"}


def _model_text_summary(stats: dict[str, dict[str, dict[str, int]]]) -> str:
    """幾天的換字統計加總成一行：每個功能「N 則有 M 則換字、共 K 字」；沒資料回「沒有紀錄」。"""
    totals: dict[str, dict[str, int]] = {}
    for features in stats.values():
        for feature, entry in features.items():
            total = totals.setdefault(feature, {"replies": 0, "fixed": 0, "chars": 0})
            for key in total:
                total[key] += int((entry or {}).get(key, 0))
    if not totals:
        return "沒有紀錄"
    order = list(_MODEL_TEXT_FEATURES)
    parts = []
    for feature in sorted(totals, key=lambda f: (order.index(f) if f in order else len(order), f)):
        total, label = totals[feature], _MODEL_TEXT_FEATURES.get(feature, feature)
        if total["fixed"]:
            parts.append(f"{label} {total['replies']} 則有 {total['fixed']} 則換字、共 {total['chars']} 字")
        else:
            parts.append(f"{label} {total['replies']} 則都沒有")
    return "；".join(parts)


def model_text_lines(*, now: Optional[datetime] = None) -> str:
    """AI 畫面的換字統計：昨天、近 7 天（到昨天為止的 7 個整天）。讀不到就說讀不到，不擋畫面。"""
    today = (now or datetime.now(APP_TZ)).date()
    try:
        stats = model_text_stats(8, now=now)
    except Exception as exc:
        logger.warning("主控台：讀模型回答換字統計失敗：%s", exc)
        return "**回答裡換掉的字**：統計讀不到"
    yesterday = (today - timedelta(days=1)).isoformat()
    week = {day: v for day, v in stats.items() if day < today.isoformat()}
    return ("**回答裡換掉的字**（簡體、日文字形，送出前已換成繁體；Big5 裡也有的簡體字只換詞表裡的詞，其他換不到也數不到）\n"
            f"昨天：{_model_text_summary({k: v for k, v in stats.items() if k == yesterday})}\n"
            f"近 7 天：{_model_text_summary(week)}")


def render_ai(*, notice: Optional[str] = None, busy: bool = False) -> discord.ui.LayoutView:
    box = screen_box(f"## AI\n-# {_AI_DESCRIPTION}",
                     notice=notice, colour=discord.Color.purple())
    box.add_item(discord.ui.TextDisplay("「立即寫日記」在背景產生並發到日記頻道（要等模型，幾十秒到幾分鐘），做完私訊你一行。\n"
                                        "「人格 agent 測試」對一個成員跑一次，預設不寫入資料庫，結果私訊給你。\n"
                                        "「本週新升的知識」列出近 7 天夜間查證後自動升成可信的解釋，可以一條一條退回。\n"
                                        "「同題比對」查看本地和線上模型各自查到的解釋與佐證，查看不另計費。\n"
                                        "「立即查證新詞」把聊天裡收集到、還沒查過的詞交給線上模型上網查證（跟每天 01:00 自動跑的同一套；"
                                        "要花線上模型的錢，從今天夜間的額度扣），做完私訊你結果。"))
    box.add_item(discord.ui.TextDisplay(model_text_lines()))
    return screen_view(box, [
        ConsoleButton("ai", "diary", label="🖊️ 立即寫日記", style=discord.ButtonStyle.primary, disabled=busy),
        ConsoleButton("ai", "persona", label="🔬 人格 agent 測試", disabled=busy),
    ], [
        ConsoleButton("ai", "knowledge", label="📚 本週新升的知識", disabled=busy),
        ConsoleButton("ai", "evening", label="🔎 立即查證新詞", disabled=busy),
        ConsoleButton("ai", "compare", label="📊 同題比對", disabled=busy),
        back_button(disabled=busy),
    ])


#: 本週新升的知識一頁幾條（兩排退回鈕；一則最多 5 排，另外留翻頁與回去）
KNOWLEDGE_PAGE_SIZE = 10


def render_knowledge(entries, *, notice: Optional[str] = None, page: int = 0, dry_run: bool = False) -> discord.ui.LayoutView:
    """本週新升的知識：一條一行加一顆「退回」（custom_id 帶詞義 id）；超過一頁才放翻頁。`entries` 是
    `PersonalityCommands.knowledge_promoted` 回的清單（每條 (詞義 id, 詞, 一行說明)），或要原樣顯示的一句（開關關著、讀不到、
    照跑不寫時記下的會升條目）。`dry_run` 只改說明那一行。"""
    caption = ("照跑不寫中：近 7 天晚上那輪查證後「會升」的解釋，還沒寫進資料庫、不會帶進她的對話" if dry_run
               else "近 7 天夜間查證後自動升成可信、會帶進她對話的解釋；按「退回」那條就不再帶")
    box = screen_box(f"## 本週新升的知識\n-# {caption}", notice=notice, colour=discord.Color.purple())
    message = entries if isinstance(entries, str) else None
    shown, page, pages = paginate([] if message else list(entries), page, KNOWLEDGE_PAGE_SIZE)
    first = page * KNOWLEDGE_PAGE_SIZE
    if message:
        text = message
    elif not entries:
        text = "這週沒有新升的。"
    else:
        text = "\n".join(f"{first + n}. {line}" for n, (_sid, _term, line) in enumerate(shown, start=1))
    box.add_item(discord.ui.TextDisplay(_clip(text)))
    buttons = [ConsoleButton("ai", "revert", sense_id, label=f"退回 {first + n}. {term}"[:80],
                             style=discord.ButtonStyle.danger)
               for n, (sense_id, term, _line) in enumerate(shown, start=1)]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    return _knowledge_view(box, "knowledge", page, pages, rows)


def _knowledge_view(box, action: str, page: int, pages: int, rows: list) -> discord.ui.LayoutView:
    if pages > 1:
        rows.append([ConsoleButton("ai", action, max(page - 1, 0), label="◀ 上一頁", disabled=page == 0),
                     ConsoleButton("ai", action, min(page + 1, pages - 1), label=f"下一頁 ▶（{page + 1}/{pages}）",
                                   disabled=page == pages - 1)])
    rows.append([ConsoleButton("ai", label="↩️ 回 AI"), back_button()])
    return screen_view(box, *rows)


def _comparison_text(value: str, limit: int) -> str:
    # 未通過核對的回答可能夾帶提及與格式符號，兩邊各自限長才不會擠掉另一邊。
    text = discord.utils.escape_markdown(discord.utils.escape_mentions(" ".join(value.split())))
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _comparison_decision(item: dict) -> str:
    if item.get("decision") == "skip":
        return "跳過"
    return "通過核對" if item.get("promote") else "未通過核對"


def _comparison_side(side: str, item: dict) -> str:
    model = _comparison_text(item.get("model") or "未記錄型號", 70)
    elapsed = item.get("elapsed_seconds")
    duration = f" · {elapsed:.1f} 秒" if isinstance(elapsed, (float, int)) else ""
    lines = [f"**{side} · {_comparison_decision(item)}** · {model}{duration}"]
    if item.get("decision") == "skip":
        lines.append(_comparison_text(item.get("skip_reason") or "未記錄原因", 220))
    else:
        lines.append(_comparison_text(gist(item.get("meaning", ""), item.get("usage", "")), 260))
        if item.get("reasons"):
            lines.append(_comparison_text("、".join(item["reasons"]), 200))
        sites = sorted({c["site"] for c in item.get("web", []) if c.get("ok") and c.get("site") and not c.get("member_link")})
        evidence = [_comparison_text("、".join(sites), 120)] if sites else []
        messages = sum(1 for c in item.get("messages", []) if c.get("ok"))
        if messages:
            evidence.append(f"群內訊息 {messages} 則")
        if evidence:
            lines.append("-# 通過核對的佐證有 " + "、".join(evidence))
    return "\n".join(lines)


def render_comparisons(entries: list[dict] | str, page: int = 0) -> discord.ui.LayoutView:
    """優先列出一邊通過或一邊跳過的詞，讓群主檢查誤收與漏收。"""
    box = screen_box("## 同題比對\n-# 本地試跑只留紀錄。兩邊決策一致，仍要核對原文是否支持解釋。", colour=discord.Color.purple())
    if isinstance(entries, str):
        box.add_item(discord.ui.TextDisplay(entries))
        return _knowledge_view(box, "compare", 0, 1, [])
    results = [(entry, _comparison_decision(entry) != _comparison_decision(entry["online"])) for entry in reversed(entries)]
    results.sort(key=lambda pair: not pair[1])
    differences = sum(diff for _, diff in results)
    local_only = sum(bool(item.get("promote")) and not item["online"].get("promote") for item in entries)
    online_only = sum(bool(item["online"].get("promote")) and not item.get("promote") for item in entries)
    target = KnowledgeJobSettings().local_compare_target
    progress = (f"已比對 {len(entries)}/{target} 組 · 決策不同 {differences} 組\n"
                f"僅本地通過 {local_only} 組 · 僅線上通過 {online_only} 組")
    if len(entries) >= target:
        progress += "\n已達試跑上限，等待檢視。正式知識仍由線上查證。"
    elif switches.current().knowledge_local_compare_mode != "on":
        progress += "\n同題試跑已關閉。"
    elif not results:
        progress += "\n還沒有完成比對的新詞。"
    box.add_item(discord.ui.TextDisplay(progress))
    shown, page, pages = paginate(results, page, 2)
    for item, different in shown:
        box.add_item(discord.ui.Separator())
        label = "決策不同" if different else "決策相同"
        box.add_item(discord.ui.TextDisplay(f"### {_comparison_text(item['term'], 70)} · {label}"))
        box.add_item(discord.ui.TextDisplay(_comparison_side("線上", item["online"])))
        box.add_item(discord.ui.TextDisplay(_comparison_side("本地", item)))
    return _knowledge_view(box, "compare", page, pages, [])


# ── 線上模型用量 ──

#: 用量帳裡的功能代號 → 主控台上的叫法（沒列到的照代號顯示）
_CLAUDE_FEATURES = {"sponsor_chat": "乾爹串", "askai_premium": "/askai 高階", "research": "交辦研究",
                    "nightly": "夜間工作", "knowledge_evening": "夜間資料庫（晚上）", "knowledge_morning": "夜間資料庫（早上）",
                    "web_fallback": "付費網搜備援", "claude_document": "Claude 做檔", claude_usage.FEATURE_MODEL_TRIAL: "新版試答",
                    claude_usage.FEATURE_OPENAI_IMAGE: "OpenAI 產圖", claude_usage.FEATURE_OPENAI_DOCUMENT: "OpenAI 做檔"}


def claude_usage_lines(summary: claude_usage.Summary, budget, *, provider: str = "claude") -> str:
    """線上模型用量畫面的內容：這期起訖、總額已用（兩個工作區各多少）、起點、每人上限、替乾爹留的、夜間今天還能花的、
    各功能、花最多的乾爹、今天的網搜次數。`budget` 是設定檔的額度分配（`ClaudeBudget`：起點、基本的每人上限）。"""
    last_day = summary.period_end - timedelta(days=1)
    today = summary.budget
    relaxed = "（這期最後幾天，放寬了）" if today.relaxed else ""
    label = updates.PROVIDER_LABELS[provider]
    if provider == "openai":
        period = (f"這期：{summary.period_start:%m/%d}～{last_day:%m/%d}，下次重算 {summary.period_end:%m/%d}"
                  if summary.period_known else "尚未設定結算日，跨月不重置，夜間自動工作暫停。")
    else:
        period = (f"這期：{summary.period_start:%m/%d}～{last_day:%m/%d}（結算日每月 {claude_usage.billing_day()} 號；"
                  f"最後一天不算，還能用 {today.days_left} 天）")
    lines = [f"### {label}", period,
             f"總額度：已用 ${today.spent_usd:.2f}／${today.total_usd:g}（乾爹 ${summary.workspace_usd.get(claude_usage.SPONSOR, 0.0):.2f}、"
             f"夜間 ${summary.workspace_usd.get(claude_usage.NIGHTLY, 0.0):.2f}），剩餘 ${max(0.0, today.total_usd - today.spent_usd):.2f}",
             f"起點：乾爹 ${budget.sponsor_share_usd:g}、夜間 ${budget.nightly_share_usd:g}（不是上限，每天照帳重算）",
             f"乾爹：每人上限 ${today.person_usd:.2f}{relaxed}；替乾爹留著 ${today.sponsor_reserve_usd:.2f}",
             f"夜間工作今天還能花 ${today.nightly_usd:.2f}"]
    if summary.by_feature:
        # 一次試答可能不到一美分，顯示成零會誤以為這項免費。
        amounts = []
        for _ws, feature, usd in summary.by_feature:
            amount = f"${usd:.6f}" if feature == claude_usage.FEATURE_MODEL_TRIAL else f"${usd:.2f}"
            amounts.append(f"{_CLAUDE_FEATURES.get(feature, feature)} {amount}")
        lines.append("各功能：" + "；".join(amounts))
    else:
        lines.append("各功能：這期還沒有用量")
    if summary.top_users:
        lines.append("花最多的乾爹：" + "；".join(f"<@{uid}> ${usd:.2f}" for uid, usd in summary.top_users))
    web = summary.web_searches_today
    lines.append(f"今天 {label} 網搜：白天 {web.day}／{today.web_day_limit} 次、夜間工作 {web.night}／{today.web_night_limit} 次"
                 f"（基本 {budget.web_day_limit}、{budget.web_night_limit} 次，錢多時放寬）")
    return "\n".join(lines)


def render_claude(text: str, *, notice: Optional[str] = None) -> discord.ui.LayoutView:
    box = screen_box("## 線上模型用量\n-# 兩家分開計算，乾爹共用個人基本額度。金額含預扣，實際帳單請到各家平台核對。", notice=notice,
                     colour=discord.Color.orange())
    box.add_item(discord.ui.TextDisplay(_clip(text)))
    return screen_view(box, [
        ConsoleButton("updates", label="模型更新", style=discord.ButtonStyle.primary),
        ConsoleButton("claude", "billing", label="📅 設定結算日（Claude）"),
        ConsoleButton("claude", "panel", label="📌 重發乾爹面板"),
        ConsoleButton("claude", label="🔁 重新整理"),
        back_button(),
    ])


async def _claude_text() -> str:
    """畫面內容；帳讀不到時照實說，不擋畫面。"""
    ledger = claude_usage.get_ledger()
    current = switches.current()
    provider = switches.web_fallback_provider(current)
    state = "只記錄，不扣款" if current.claude_web_fallback_mode == "record" else updates.PROVIDER_LABELS.get(provider or "", "關閉")
    sections = [f"付費網搜備援目前為 **{state}**。免費搜尋優先。"]
    for key, label in updates.PROVIDER_LABELS.items():
        try:
            summary = await ledger.asummary(provider=key)
        except claude_usage.LedgerError as exc:
            logger.warning("主控台：讀 %s 用量帳失敗：%s", label, exc)
            sections.append(f"⚠️ {label} 用量帳讀不到：{exc}")
            continue
        sections.append(claude_usage_lines(summary, ledger.budget_config(provider=key), provider=key))
    sections.append("[查看 OpenAI 贈額和到期日](https://platform.openai.com/settings/organization/billing/credit-grants)"
                    " · [核對各專案用量](https://platform.openai.com/usage)")
    return "\n".join(sections)


# ── 線上模型更新 ──

_UPDATE_MODES = {
    "smart": ("智慧更新", "同價或降價自動試答，漲價需群主核准。"),
    "auto": ("全自動", "漲價也會自動試答，任一單價漲至原價三倍以上仍需群主核准。"),
    "manual": ("手動核准", "每次由群主確認才試答。"),
}
_NEED_CONFIRMATION = {"approve", "rollback", *_UPDATE_MODES}


def _update_button(data: updates.Overview, op: str, label: str, index: int = 0, *,
                   style: discord.ButtonStyle = discord.ButtonStyle.secondary, disabled: bool = False,
                   confirmed: bool = False) -> ConsoleButton:
    # 頁碼欄位借放列號，從 1 起算。0 留給整頁操作。列號只在同一份快照裡有效。
    verb = f"ask{op}" if op in _NEED_CONFIRMATION and not confirmed else op
    return ConsoleButton("updates", f"{data.provider}_{verb}_{data.token}", index, label=label, style=style,
                         disabled=disabled or not data.enabled)


def _model_actions(row: updates.Row) -> dict[str, str]:
    """候選版本可以暫緩或恢復，核價通過才有付費試答。回復永遠針對現行版。"""
    actions = {}
    if row.candidate:
        if row.deferred:
            actions["resume"] = "恢復更新"
        else:
            if row.ready:
                actions["approve"] = "試答並上線"
            actions["defer"] = "暫緩"
    if row.previous:
        actions["rollback"] = f"回復至 {row.previous}"
    return actions


def _update_rows(data: updates.Overview, op: str, index: int) -> tuple[updates.Row, ...]:
    """只准操作畫面上符合條件的列，尤其不能將過期的單筆核准當成整頁核准。"""
    if index == 0 and op == "approve":
        return tuple(row for row in data.rows if op in _model_actions(row))
    if 1 <= index <= len(data.rows):
        row = data.rows[index - 1]
        if op in _model_actions(row):
            return (row,)
    return ()


def render_updates(data: updates.Overview, *, notice: Optional[str] = None) -> discord.ui.LayoutView:
    """每頁一家，工作區的勾表示有列出模型，實際可用性另看試答結果。"""
    mode, detail = _UPDATE_MODES[data.mode]
    caption = f"{mode} · {detail}試答通過才上線。" if data.enabled else "已停用，無法更新。"
    box = screen_box(f"## 模型更新 · {updates.PROVIDER_LABELS[data.provider]}\n-# {caption}", notice=notice)
    if data.note or not data.rows:
        box.add_item(discord.ui.TextDisplay(data.note[:400] or "還沒有模型資料。"))
    for i, row in enumerate(data.rows, 1):
        version = f"`{row.current}`" + (f" → `{row.candidate}`" if row.candidate else "")
        status = "候選版" if row.candidate else "現行版"
        listed = f"乾爹 {'✅' if row.sponsor else '未確認'} · 夜間 {'✅' if row.nightly else '未確認'}"
        lines = [f"**{version}**" + (" · 已暫緩" if row.deferred else ""), f"-# {status}清單　{listed}"]
        if row.price:
            lines.append(row.price[:500])
        if row.result:
            lines.append(row.result[:300])
        elif row.automatic:
            lines.append("已核價，排程會自動試答。")
        box.add_item(discord.ui.TextDisplay("\n".join(lines)))
        controls = discord.ui.ActionRow()
        for op, label in _model_actions(row).items():
            style = discord.ButtonStyle.primary if op == "approve" else discord.ButtonStyle.secondary
            controls.add_item(_update_button(data, op, label, i, style=style))
        if controls.children:
            box.add_item(controls)
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay(
        f"-# 重新檢查免費。試答每款最多 US${updates.TRIAL_MAX_USD:.2f}，計入乾爹工作區，不扣個人額度。"))
    actions = [_update_button(data, "refresh", "重新檢查")]
    if len(_update_rows(data, "approve", 0)) > 1:
        actions.append(_update_button(data, "approve", "全部試答並上線", style=discord.ButtonStyle.primary))
    modes = [_update_button(data, key, name, disabled=key == data.mode) for key, (name, _) in _UPDATE_MODES.items()]
    links = [ConsoleButton("updates", key, label=f"查看 {name}") for key, name in updates.PROVIDER_LABELS.items() if key != data.provider]
    return screen_view(box, actions, modes, [*links, ConsoleButton("claude", label="回線上模型用量"), back_button()])


def _confirm_update(data: updates.Overview, op: str, index: int, rows: tuple[updates.Row, ...]) -> discord.ui.LayoutView:
    if op == "approve":
        title = "確認付費試答並上線"
        lines = [f"`{r.current}` → `{r.candidate}`\n{r.price}" for r in rows]
        lines.append(f"共 {len(rows)} 款，試答最多 US${updates.TRIAL_MAX_USD * len(rows):.2f}。"
                     "計入乾爹工作區，試答失敗也可能產生費用。每款通過才替換。")
    elif op == "rollback":
        title = "確認回復上一版"
        lines = [f"`{rows[0].current}` → `{rows[0].previous}`", "回復後會自動暫緩剛退下的版本。"]
    else:
        mode, detail = _UPDATE_MODES[op]
        title = f"確認改用{mode}"
        lines = [f"{detail}從下次排程生效，試答通過才上線。", f"付費試答每款最多 US${updates.TRIAL_MAX_USD:.2f}。"]
    box = screen_box(f"## {updates.PROVIDER_LABELS[data.provider]} · {title}", colour=discord.Color.orange())
    box.add_item(discord.ui.TextDisplay(_clip("\n\n".join(lines))))
    return screen_view(box, [_update_button(data, op, title, index, style=discord.ButtonStyle.danger, confirmed=True),
                             ConsoleButton("updates", data.provider, label="取消")])


async def _open_updates(interaction, guild, action, page) -> None:
    provider, _, rest = (action or "claude").partition("_")
    if provider not in updates.PROVIDER_LABELS:
        await edit_screen(interaction, view=render_console(notice="⚠️ 找不到這家供應商。"))
        return
    data = updates.snapshot(provider)
    if not rest:
        if not action and not data.enabled:
            data = updates.snapshot("openai")
        await edit_screen(interaction, view=render_updates(data))
        return
    verb, _, token = rest.partition("_")
    op = verb.removeprefix("ask")
    rows = _update_rows(data, op, page)
    valid = bool(rows) or (not page and (op == "refresh" or op in _UPDATE_MODES))
    if verb.startswith("ask") and op not in _NEED_CONFIRMATION:
        valid = False
    if not data.enabled or token != data.token or not valid:
        await edit_screen(interaction, view=render_updates(data, notice="⚠️ 畫面過期，請核對最新內容後再操作。"))
        return
    if verb.startswith("ask"):
        await edit_screen(interaction, view=_confirm_update(data, op, page, rows))
        return
    model = ""
    if page:
        model = rows[0].current if op == "rollback" else rows[0].candidate
    await interaction.response.defer()
    box = screen_box(f"## 模型更新 · {updates.PROVIDER_LABELS[provider]}\n⏳ 處理中，請稍候…")
    await edit_screen(interaction, view=screen_view(box, [back_button(disabled=True)]))
    notice = await updates.execute(interaction.client, provider, op, token, model)
    await edit_screen(interaction, view=render_updates(updates.snapshot(provider), notice=notice))


async def _repost_sponsor_panel(bot, guild) -> str:
    """在綁好的乾爹頻道重發面板與置頂說明；回畫面上那一行。"""
    cog = bot.get_cog("SponsorCommands")
    if cog is None:
        return "⚠️ 乾爹功能模組沒有載入，面板沒有發"
    channel_id = ChannelConfig.configured_id(SPONSOR_CHANNEL_KEY, caller="admin_console")
    channel = guild.get_channel(channel_id) if guild is not None and channel_id else None
    if channel is None:
        return "⚠️ 還沒綁乾爹頻道（主控台的「頻道設定」），面板沒有發"
    try:
        return "📌 " + await cog.post_panel(channel)
    except DISCORD_IO_ERRORS as exc:   # 連線斷、逾時也照實講，不讓整個畫面變成「操作失敗」
        logger.warning("主控台：重發乾爹面板失敗：%s", str(exc) or type(exc).__name__)
        if isinstance(exc, discord.Forbidden):
            return "⚠️ 面板發送失敗：bot 在乾爹頻道沒有「檢視頻道」或「發送訊息」的權限，補了再重發一次"
        return "⚠️ 面板發送失敗，晚點再重發一次"


async def _open_claude(interaction, guild, action, page) -> None:
    if action == "billing":
        await interaction.response.send_modal(BillingDayModal())
        return
    notice = await _repost_sponsor_panel(interaction.client, guild) if action == "panel" else None
    await edit_screen(interaction, view=render_claude(await _claude_text(), notice=notice))


class BillingDayModal(discord.ui.Modal, title="設定 Claude 結算日"):
    """結算日＝訂閱附送 API 額度的帳單日（claude.ai 網頁版 Settings → Billing 看得到）；每月這天 00:00 換新的一期。"""

    def __init__(self):
        super().__init__(timeout=600)
        self.day = discord.ui.TextInput(label="每月幾號（1～31）", placeholder=f"現在是 {claude_usage.billing_day()} 號",
                                        min_length=1, max_length=2)
        self.add_item(self.day)

    async def on_submit(self, interaction: discord.Interaction):
        if await _ready(interaction) is None:
            return

        async def run() -> None:
            raw = self.day.value.strip()
            if not raw.isdigit() or not 1 <= int(raw) <= 31:
                notice = f"⚠️ 「{raw}」不是 1 到 31 的數字，結算日沒改。"
            else:
                claude_usage.set_billing_day(int(raw))
                notice = f"📅 Claude 結算日改成每月 {int(raw)} 號（那個月沒有這天就用月底）。兩家的個人額度同日重算，OpenAI 總額帳期不變。"
            await edit_screen(interaction, view=render_claude(await _claude_text(), notice=notice))

        await guarded_screen(interaction, "主控台：設定結算日", run, log=logger,
                             rescue=lambda notice: edit_screen(interaction, view=render_console(notice=notice)))


# ────────────────────────────────────────────
#  入口與互動：每個操作都改主控台這一則
# ────────────────────────────────────────────

def _cog(interaction: discord.Interaction, name: str):
    return interaction.client.get_cog(name)


async def _ready(interaction: discord.Interaction) -> Optional[discord.Guild]:
    """群主、找得到伺服器兩樣都齊才回伺服器；少一樣就自己回話。"""
    if not await require_access(interaction, **_ACCESS):
        return None
    guild = home_guild(interaction)
    if guild is None:
        await safe_send_interaction_message(interaction, no_home_guild_reason(interaction.client), ephemeral=True)
    return guild


#: 停在子畫面的主控台上只有這幾種按鈕（頻道綁定、角色管理、機器人狀態的子畫面），也要認得；
#: 警報私訊的 `owner:retest:`、點名面板的 `rollcall:`／`rollcall_admin_` 是別的訊息，刻意不認
_SUBSCREEN_PREFIXES = ("chpanel:", "roles:", "owner:status:", "owner:panel:", "models:")


def _is_console(message) -> bool:
    ids = message_custom_ids(message)
    return any(re.fullmatch(CONSOLE_TEMPLATE, cid) or re.fullmatch(LEGACY_TEMPLATE, cid) or cid.startswith(_SUBSCREEN_PREFIXES)
               for cid in ids)


async def _delete_old_consoles(interaction: discord.Interaction, *, keep: Optional[int]) -> None:
    """私訊裡只留最新的一則主控台：翻最近幾則，bot 自己發、上面有主控台按鈕的都刪（`keep` 是剛發的那則）；
    讀不到、刪不掉只記一行。私訊裡沒有 `guild.me`，bot 自己用 `client.user` 認。"""
    me = interaction.client.user
    channel = interaction.channel
    if me is None or channel is None or not hasattr(channel, "history"):
        return
    await sweep_bot_messages(channel, _is_console, what="私訊裡的舊主控台", limit=_DM_SCAN_LIMIT,
                             skip=(keep,) if keep else (), me=me, log=logger)


async def send_console(interaction: discord.Interaction, *, screen: str = "home") -> None:
    """回一則主控台：伺服器裡只有本人看得到；私訊裡是一般訊息，發完刪掉上一則（私訊裡永遠只有一則主控台）。"""
    guild = await _ready(interaction)
    if guild is None:
        return
    view = render_info(guild) if screen == "info" else render_console()
    in_dm = interaction.guild is None
    await safe_send_interaction_message(interaction, view=view, ephemeral=not in_dm)
    if in_dm:
        # 先回應再清舊的：翻歷史與刪訊息要幾百毫秒，不能擠在回應的 3 秒裡
        sent = await interaction.original_response()
        await _delete_old_consoles(interaction, keep=sent.id)


async def dispatch(interaction: discord.Interaction, screen: str, action: Optional[str] = None, page: int = 0) -> None:
    """按鈕按下去：檢查群主、找得到伺服器，再換到那個畫面；做壞了換回主選單並標錯誤。"""
    guild = await _ready(interaction)
    if guild is None:
        return
    handler = _SCREENS.get(screen)
    label = f"主控台：{screen}" + (f":{action}" if action else "")

    async def run() -> None:
        if handler is None:
            await edit_screen(interaction, view=render_console(notice=f"⚠️ 沒有「{screen}」這個功能。"))
            return
        await handler(interaction, guild, action, page)

    await guarded_screen(interaction, label, run, log=logger,
                         rescue=lambda notice: edit_screen(interaction, view=render_console(notice=notice)))


async def _no_cog(interaction: discord.Interaction) -> None:
    await edit_screen(interaction, view=render_console(notice=_NO_COG))


async def _open_home(interaction, guild, action, page) -> None:
    await edit_screen(interaction, view=render_console())


async def _open_status(interaction, guild, action, page) -> None:
    # 狀態面板上有「回主控台」、是它 import 這裡；用到才載入，模組層不互相 import
    from commands import admin_status
    await edit_screen(interaction, view=await admin_status.render_status())


async def _open_channels(interaction, guild, action, page) -> None:
    from commands import channel_panel
    view, _ = await channel_panel.render(guild, 0)
    await edit_screen(interaction, view=view)


async def _open_roles(interaction, guild, action, page) -> None:
    cog = _cog(interaction, "ManagementCommands")
    if cog is None:
        await _no_cog(interaction)
        return
    await cog.open_roles(interaction, guild)


async def _open_info(interaction, guild, action, page) -> None:
    view = render_info_list(guild, action, page) if action in ("channels", "roles") else render_info(guild)
    await edit_screen(interaction, view=view)


async def _open_articles(interaction, guild, action, page) -> None:
    cog = _cog(interaction, "ArticleCommands")
    if cog is None:
        await _no_cog(interaction)
        return
    if action in (None, "status"):
        await edit_screen(interaction, view=render_articles(cog))
    elif action == "test":
        await edit_screen(interaction, view=render_api_test())
    elif action.startswith("test_"):
        # 打 scraper 服務要幾秒：先切成「處理中」再測
        await edit_screen(interaction, view=render_api_test(notice="⏳ 正在測試…", busy=True))
        report = await cog.api_test_report(action[len("test_"):])
        await edit_screen(interaction, view=render_api_result(report.text()))
    elif action == "resend":
        await interaction.response.send_modal(ResendModal())
    elif action == "baha":
        await edit_screen(interaction, view=render_articles(cog, notice="⏳ 正在抓最近 3 天的巴哈討論串…", busy=True))
        text = await cog.baha_sync_result()
        await edit_screen(interaction, view=render_articles(cog, notice=text))
    else:
        await edit_screen(interaction, view=render_articles(cog, notice=f"⚠️ 沒有「{action}」這個操作。"))


async def _open_rollcall(interaction, guild, action, page) -> None:
    cog = _cog(interaction, "RollCallCommands")
    if cog is None:
        await _no_cog(interaction)
        return
    # 面板私訊給按的人（只有群主會走到這）；刪舊發新要幾個 API 呼叫，先切成「處理中」。沒綁點名頻道也發，面板上會標「未綁定」
    await edit_screen(interaction, view=render_console(notice="⏳ 正在把點名管理面板私訊給你…", busy=True))
    text = await cog.deliver_admin_panel(interaction.user, guild)
    await edit_screen(interaction, view=render_console(notice=text))


async def _open_ai(interaction, guild, action, page) -> None:
    cog = _cog(interaction, AI_COG)
    if cog is None:
        await _no_cog(interaction)
        return
    if action == "diary":
        # 等模型可能超過互動 token 的 15 分鐘（排隊等顯示卡、模型重載）：在背景寫、做完私訊一行，畫面不留在「處理中」
        async def write_and_tell() -> None:
            owner_alerts.inform("ai_diary", "manual", await cog.write_diary_now())

        spawn(write_and_tell(), name="主控台手動日記")
        await edit_screen(interaction, view=render_ai(notice="🖊️ 開始寫今天的日記了（要等模型，幾十秒到幾分鐘），做完會私訊你一行。"))
    elif action == "persona":
        await interaction.response.send_modal(PersonaTestModal())
    elif action == "evening":
        # 一輪要跑幾分鐘到幾十分鐘：cog 在背景跑、做完私訊一行，這裡只講開始了或為什麼不跑
        await edit_screen(interaction, view=render_ai(notice=await cog.start_knowledge_evening()))
    elif action == "compare":
        await edit_screen(interaction, view=render_comparisons(await cog.knowledge_comparisons(), page))
    elif action in ("knowledge", "revert"):
        # 退回的按鈕頁碼欄位放的是詞義 id；退回後重列、回第一頁
        notice = await cog.revert_knowledge(page) if action == "revert" else None
        entries = await cog.knowledge_promoted()
        # 照跑不寫看清單本身：開關是 on、開寫入的守門還在照跑不寫時，回的也是照跑不寫的結果
        await edit_screen(interaction, view=render_knowledge(entries, notice=notice,
                                                             page=page if action == "knowledge" else 0,
                                                             dry_run=getattr(entries, "dry_run", False)))
    else:
        await edit_screen(interaction, view=render_ai())


#: 交易看板一頁幾位觀星者（兩列「查看」；一則最多 5 列，另外留翻頁與回去的按鈕）
MARKET_PAGE_SIZE = 10


def render_market(text: str, sellers: Sequence[tuple[int, str]] = (), *, title: str = "## 交易看板",
                  notice: Optional[str] = None, busy: bool = False, detail: bool = False,
                  page: int = 0) -> discord.ui.LayoutView:
    """交易看板：總表＋每位觀星者一顆「查看」（照名字排、一頁 MARKET_PAGE_SIZE 位、超過就翻頁）；
    清單畫面多一顆回看板。"""
    box = screen_box(title, notice=notice)
    box.add_item(discord.ui.TextDisplay(_clip(text)))
    ordered = sorted(sellers, key=lambda seller: seller[1])
    shown, page, pages = paginate(ordered, page, MARKET_PAGE_SIZE)
    buttons = [ConsoleButton("market", "seller", supplier_id, label=f"查看 {name}"[:80], disabled=busy)
               for supplier_id, name in shown]
    rows = [buttons[i:i + 5] for i in range(0, len(buttons), 5)]
    if pages > 1:
        # 只有一頁時不放：兩顆的 custom_id 會撞
        rows.append([ConsoleButton("market", "page", max(page - 1, 0), label="◀ 上一頁", disabled=busy or page == 0),
                     ConsoleButton("market", "page", min(page + 1, pages - 1), label=f"下一頁 ▶（{page + 1}/{pages}）",
                                   disabled=busy or page == pages - 1)])
    last = [ConsoleButton("market", label="↩️ 回交易看板", disabled=busy)] if detail else []
    rows.append(last + [back_button(disabled=busy)])
    return screen_view(box, *rows)


async def _open_market(interaction, guild, action, page) -> None:
    cog = _cog(interaction, "ShopCommands")
    if cog is None:
        await _no_cog(interaction)
        return
    # 每筆進行中的交易都要整理一次，交易多時要幾秒：先切成「處理中」
    await edit_screen(interaction, view=render_market("⏳ 整理中…", busy=True))
    if action == "seller":
        text, _ = await cog.dashboard(page)
        await edit_screen(interaction, view=render_market(text, title="## 交易看板・觀星者的清單", detail=True))
    else:
        text, sellers = await cog.dashboard()
        await edit_screen(interaction, view=render_market(text, sellers, page=page if action == "page" else 0))


# ── 別人的伺服器 ──

#: 別人的伺服器一頁幾個（每個一段文字加一排兩顆按鈕＝4 個元件；一則最多 40 個，另外留翻頁與回去）
GUILDS_PAGE_SIZE = 5
#: 清單與處置在這個 cog 身上（私訊上的「留著」「退出」也走它）
_GUILDS_COG = "OwnerAlertCommands"
_GUILDS_FOOTNOTE = (f"-# 機器人在這些伺服器{FOREIGN_GUILD_IDLE}{GUILD_ACCESS_CHOICES}"
                    "只裝了指令、機器人本人不在的伺服器列不出來。")


def _guild_line(entry) -> str:
    """一個伺服器的一段：名稱與 id、擁有者、人數、處置。名稱是對方取的，markdown 符號先跳脫。"""
    owner = f"{discord.utils.escape_markdown(entry.owner_name or '不明')}（{entry.owner_id or '?'}）"
    state = "📌 留著" if entry.kept else "🟡 還沒決定"
    return (f"**{discord.utils.escape_markdown(entry.name)}**（{entry.guild_id}）\n"
            f"-# 擁有者 {owner} · {entry.member_count} 人 · {state}")


def render_guilds(entries, *, notice: Optional[str] = None, page: int = 0, busy: bool = False) -> discord.ui.LayoutView:
    """別人的伺服器：每個一段加一排「留著」「退出」（custom_id 帶伺服器 id），照 `foreign_guilds` 的順序（還沒決定的在前）；
    超過一頁才放翻頁。已經留著的「留著」灰掉，「退出」照樣能按；busy 時按鈕全灰。"""
    pending = sum(1 for entry in entries if not entry.kept)
    shown, page, pages = paginate(list(entries), page, GUILDS_PAGE_SIZE)
    caption = (f"共 {len(entries)} 個，還沒決定 {pending} 個" + (f" · 第 {page + 1}／{pages} 頁" if pages > 1 else "")
               if entries else "機器人被別人拉進去的伺服器")
    box = screen_box(f"## 別人的伺服器\n-# {caption}", notice=notice,
                     colour=discord.Color.gold() if pending else discord.Color.greyple())
    if not entries:
        box.add_item(discord.ui.TextDisplay("沒有：機器人只在群主自己的伺服器裡。"))
    for entry in shown:
        box.add_item(discord.ui.TextDisplay(_guild_line(entry)))
        row = discord.ui.ActionRow()
        row.add_item(ConsoleButton("guilds", "keep", entry.guild_id, label="📌 留著", disabled=busy or entry.kept))
        row.add_item(ConsoleButton("guilds", "leave", entry.guild_id, label="🚪 退出", style=discord.ButtonStyle.danger,
                                   disabled=busy))
        box.add_item(row)
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay(_GUILDS_FOOTNOTE))
    rows = []
    if pages > 1:
        # 只有一頁時不放：兩顆的 custom_id 會撞
        rows.append([ConsoleButton("guilds", "page", max(page - 1, 0), label="◀ 上一頁", disabled=busy or page == 0),
                     ConsoleButton("guilds", "page", min(page + 1, pages - 1), label=f"下一頁 ▶（{page + 1}/{pages}）",
                                   disabled=busy or page == pages - 1)])
    rows.append([ConsoleButton("guilds", label="🔁 重新整理", disabled=busy), back_button(disabled=busy)])
    return screen_view(box, *rows)


async def _open_guilds(interaction, guild, action, page) -> None:
    cog = _cog(interaction, _GUILDS_COG)
    if cog is None:
        await _no_cog(interaction)
        return
    notice = None
    if action in ("keep", "leave"):
        # 頁碼欄位放的是伺服器 id；先在那個伺服器所在的那一頁切成「處理中」，做完重列、回第一頁
        entries = await cog.foreign_guilds()
        index = next((n for n, entry in enumerate(entries) if entry.guild_id == page), None)
        name = discord.utils.escape_markdown(entries[index].name) if index is not None else str(page)
        verb = "退出" if action == "leave" else "留著"
        await edit_screen(interaction, view=render_guilds(
            entries, notice=f"⏳ 正在{verb}「{name}」…", page=(index or 0) // GUILDS_PAGE_SIZE, busy=True))
        notice = (await cog.decide_guild_access(action, page)).line
        page = 0
    elif action != "page":
        page = 0
    await edit_screen(interaction, view=render_guilds(await cog.foreign_guilds(), notice=notice, page=page))


# ── 模型 ──

#: 模型常駐所在的 cog（`commands.owner_alert_commands`）
_MODELS_COG = "OwnerAlertCommands"
MODELS_SELECT_TEMPLATE = r"models:pick:(?P<page>\d+)"
_TYPE_WORD = {"llm": "對話", "embedding": "向量", "reranking": "重排"}


def _role_line(cfg) -> str:
    """角色一行：主模型／插話／人格、讀字、向量、重排、審核。"""
    if cfg is None:
        return "角色：設定檔讀不到"
    from sys_settings.llm_settings import model_key
    main = cfg.model
    ambient = "插話關著" if not (cfg.ambient_model or "").strip() else \
        ("插話" if model_key(cfg.ambient_model) == model_key(main) else f"插話：{cfg.ambient_model}")
    persona = "人格跟主模型" if not (cfg.personality_model or "").strip() or \
        model_key(cfg.personality_model) == model_key(main) else f"人格：{cfg.personality_model}"
    parts = [f"主模型：{main}（{ambient}、{persona}）", f"讀字：{cfg.ocr_model or '（不用：讀圖由主模型代讀）'}",
             f"向量：{cfg.embed_model}", f"重排：{cfg.rerank_model or '（沒有）'}",
             f"審核：{cfg.moderation_model or '（用主模型）'}（用時才換進來）"]
    return "**角色**　" + " · ".join(parts)


def _slots_line(inventory) -> str:
    if inventory is None or inventory.max_models is None:
        return "**格子**　讀不到"
    from services.model_residency import KNOWN_TYPES
    parts = []
    for kind in KNOWN_TYPES:
        live = [e for e in inventory.loaded.values() if e.alive and e.standard and e.type == kind]
        limit = inventory.max_models.get(kind)
        if not live:
            continue
        names = "、".join(f"{e.name}{'📌' if e.pinned else ''}" for e in live)
        parts.append(f"{_TYPE_WORD[kind]} {len(live)}/{'不限' if limit is None or limit < 0 else limit}：{names}")
    return "**格子**　" + (" · ".join(parts) or "沒有載著的模型")


def _gpu_line(inventory) -> str:
    if inventory is None:
        return ""
    if not inventory.gpus_supported:
        return "**顯示卡**　這版後端不提供，不看顯示卡"
    if not inventory.gpus:
        return "**顯示卡**　讀不到"
    return "**顯示卡**　" + " · ".join(f"第 {n} 張 {g.used_gb:.1f}／{g.total_gb:.1f} GiB（剩 {g.free_gb:.1f}）"
                                    for n, g in enumerate(inventory.gpus, 1))


def model_rows(data) -> list[tuple[str, str, Optional[discord.SelectOption]]]:
    """每顆一行與它在選單上的選項：(名稱, 一行, 選項或 None)。Lemonade 清單上的、加上設定檔勾著但清單上沒有的；
    換入用的、類型不認得的不能常駐（勾著的才列成選項，好讓群主取消）。"""
    from services.llm_service import options_match
    from services.model_residency import KNOWN_TYPES
    from sys_settings.llm_settings import MODEL_ROLE_LABELS, model_key
    cfg, inventory = data.config, data.inventory
    resident = {model_key(n) for n in data.resident}
    roles = cfg.model_roles() if cfg is not None else {}
    profile = cfg.backends.get(cfg.backend) if cfg is not None else None
    swap = {model_key(n) for n in profile.swap_in_models} if profile is not None else set()
    listed = dict((inventory.available or {}) if inventory is not None else {})
    names = sorted(listed) + [model_key(n) for n in data.resident if model_key(n) not in listed]
    rows = []
    for name in names:
        item = listed.get(name)
        entry = inventory.live(name) if inventory is not None else None
        kind = item.type if item is not None else (entry.type if entry is not None else "")
        role = "／".join(MODEL_ROLE_LABELS[f] for f in roles.get(name, ()))
        mark = "☑" if name in resident else "☐"
        word = _TYPE_WORD.get(kind, kind or "?")
        head = f"{mark} **{name}**　{word}" + (f"・{role}" if role and role != word else "")
        if entry is not None:
            state = f"載著{'・📌' if entry.pinned else ''}（行程 {entry.pid}）"
        else:
            state = "沒載"
        footprint = data.footprints.get(name)
        if isinstance(footprint, dict) and isinstance(footprint.get("gpus"), dict):
            size = f"佔 {'＋'.join(f'{gb:.1f}' for gb in footprint['gpus'].values())} GiB（量過）"
        elif item is not None and item.size_gb is not None:
            size = f"檔案 {item.size_gb:.1f} GB（沒量過）"
        else:
            size = ""
        able = item is not None and kind in KNOWN_TYPES and name not in swap
        why = "換入用（用時才換進來），不能常駐" if name in swap else \
            "Lemonade 清單上沒有" if item is None else "" if kind in KNOWN_TYPES else "類型不認得，不能常駐"
        line = "　".join(part for part in (head, state, size, why) if part)
        option = None
        if able or name in resident:
            desc = "不能常駐，取消勾選" if not able else \
                (f"{role}：要先換角色才能取消" if role and set(roles.get(name, ())) != {"ocr_model"} else (role or "勾＝載著、釘選"))
            if able and name not in resident and entry is not None and cfg is not None and \
                    not options_match(entry.options, cfg.load_options_for(name)):
                # 勾一顆載著、參數跟設定檔不同的會照設定檔重載：先講，群主才不會以為只是釘住
                desc = "勾了會照設定檔的參數重載（載著的參數不同）"
            option = discord.SelectOption(label=name[:100], value=name[:100], description=desc[:100],
                                          default=name in resident)
        rows.append((name, line, option))
    return rows


def render_models(data, *, notice: Optional[str] = None, busy: bool = False, page: int = 0) -> discord.ui.LayoutView:
    """「模型」畫面：說明、正在做的操作、停用中、角色、格子、顯示卡、每顆一行，一個多選選單（這一頁的）。"""
    box = screen_box("## 模型\n-# 勾了的 bot 會載著、釘選，不見了滿 2 分鐘自己載回（一次一顆、04:00～07:30 不載）；"
                     "勾＝現在就載、取消＝現在就卸；設定檔會跟著改", notice=notice, colour=discord.Color.teal())
    locked = busy or data.busy is not None
    lines = []
    if data.busy:
        lines.append(f"⏳ {data.busy}")
    if data.stopped:
        lines.append(f"⛔ 自動載入停用中：{data.stopped}")
    if data.problem:
        lines.append(f"⚠️ {data.problem}")
    lines += [_role_line(data.config), _slots_line(data.inventory)]
    gpu = _gpu_line(data.inventory)
    if gpu:
        lines.append(gpu)
    box.add_item(discord.ui.TextDisplay(_clip("\n".join(lines))))
    rows = model_rows(data)
    items, page, pages = paginate(rows, page, ADMIN_CONSOLE_SETTINGS.models_page_size)
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay(_clip("\n".join(line for _, line, _ in items) or "（Lemonade 清單上沒有模型）")
                                        + (f"\n-# 第 {page + 1}／{pages} 頁" if pages > 1 else "")))
    option_rows = [option for _, _, option in items if option is not None]
    action_rows: list[list[discord.ui.Item]] = []
    if option_rows:
        action_rows.append([ResidencySelect(page, options=option_rows, disabled=locked)])
    buttons: list[discord.ui.Item] = [ConsoleButton("models", label="🔁 重新整理"),
                                      ConsoleButton("models", "roles", label="🧩 換角色", disabled=locked)]
    if data.stopped:
        buttons.append(ConsoleButton("models", "resume", label="🔓 解除停用", disabled=locked))
    buttons.append(back_button())
    action_rows.append(buttons)
    if pages > 1:
        action_rows.append([
            ConsoleButton("models", "list", max(page - 1, 0), label="◀ 上一頁", disabled=page <= 0),
            ConsoleButton("models", "list", min(page + 1, pages - 1), label="下一頁 ▶", disabled=page >= pages - 1)])
    return screen_view(box, *action_rows)


def render_models_loading(*, notice: Optional[str] = None) -> discord.ui.LayoutView:
    box = screen_box("## 模型\n-# ⏳ 讀取 Lemonade…", notice=notice, colour=discord.Color.teal())
    return screen_view(box, [ConsoleButton("models", label="🔁 重新整理", disabled=True), back_button(disabled=True)])


MODEL_ROLE_TEMPLATE = r"models:role:(?P<role>main|ocr|rerank|moderation)"
MODEL_OP_TEMPLATE = r"models:do:(?P<role>main|ocr|rerank|moderation):(?P<new>[0-9a-f]{10}|-):(?P<old>[0-9a-f]{10}|-)"
#: 換角色畫面四個選單：角色代號、標題、設定檔欄位、可以選「不用」的那句
_ROLE_MENUS = (("main", "主模型（插話、人格跟著換）", "model", None),
               ("ocr", "讀字模型", "ocr_model", "（不用讀字模型：讀圖由主模型代讀）"),
               ("rerank", "重排模型", "rerank_model", None),
               ("moderation", "審核模型", "moderation_model", "（不用：審核用主模型）"))


def role_candidates(data, role: str) -> tuple[list[tuple[str, str]], list[str]]:
    """換角色選單上能選的（名稱, 說明）與不能選的原因（每顆一句）。只列合格的：選了也會被擋的不列，原因寫在畫面上。"""
    from sys_settings.llm_settings import model_key
    cfg, inventory = data.config, data.inventory
    if cfg is None or inventory is None:
        return [], []
    roles = cfg.model_roles()
    profile = cfg.backends.get(cfg.backend)
    swap = {model_key(n) for n in profile.swap_in_models} if profile is not None else set()
    normal_opts = {model_key(n) for n in profile.model_load_options} if profile is not None else set()
    resident = {model_key(n) for n in data.resident}
    field = dict((r, f) for r, _, f, _ in _ROLE_MENUS)[role]
    ok, refused = [], []
    for name, item in sorted((inventory.available or {}).items()):
        mine = [f for f in roles.get(name, ()) if f != field and not (role == "main" and f in ("ambient_model", "personality_model"))]
        why = None
        if role == "main":
            if item.type != "llm":
                continue
            if name in swap:
                why = "換入用"
            elif name == model_key(cfg.ocr_model) or cfg.loads_as_ocr(name):
                why = "讀字模型的載法"
        elif role == "ocr":
            if item.type != "llm":
                continue
            if "vision" not in item.labels:
                why = "Lemonade 沒標看圖"
            elif name in swap:
                why = "換入用"
            elif mine:
                why = "已經是別的角色"
            elif name in normal_opts:
                why = "在 model_load_options 有參數"
        elif role == "rerank":
            if item.type != "reranking":
                continue
        else:
            if item.type != "llm":
                continue
            if mine:
                why = "已經是別的角色"
            elif name in resident:
                why = "勾了常駐"
        if why:
            refused.append(f"{name}（{why}）")
            continue
        footprint = data.footprints.get(name)
        measured = f"・量過 {sum(footprint['gpus'].values()):.1f} GiB" if isinstance(footprint, dict) and \
            isinstance(footprint.get("gpus"), dict) else ""
        size = f"檔案 {item.size_gb:.1f} GB" if item.size_gb is not None else "大小不知道"
        ok.append((name, f"{size}{measured}"))
    return ok, refused


def render_roles(data, *, notice: Optional[str] = None) -> discord.ui.LayoutView:
    """換角色：每個角色一行現況、四個單選選單（現在的那顆預設選起）；向量只顯示、不給選單。"""
    cfg = data.config
    box = screen_box("## 換角色\n-# 設定檔裡每件工作用哪顆模型；選了先給你看會改什麼，按「確定」才換；換的時候拿著顯示卡"
                     "（通常 1～3 分鐘、最長 10 分鐘），AI 的請求排隊", notice=notice, colour=discord.Color.teal())
    lines = [_role_line(cfg)]
    if cfg is not None:
        lines.append(f"向量：{cfg.embed_model}（這裡不換：換了聊天、人物、情報搜尋的向量全部要重算）")
    rows: list[list[discord.ui.Item]] = []
    locked = data.busy is not None
    if data.busy:
        lines.insert(0, f"⏳ {data.busy}")
    for role, title, field, none_label in _ROLE_MENUS:
        ok, refused = role_candidates(data, role)
        current = getattr(cfg, field) if cfg is not None else None
        options = []
        if none_label:
            options.append(discord.SelectOption(label=none_label[:100], value="-", default=not current))
        from sys_settings.llm_settings import model_key
        for name, desc in ok[:25 - len(options)]:
            options.append(discord.SelectOption(label=name[:100], value=name[:100], description=desc[:100],
                                                default=model_key(current) == name))
        hidden = len(ok) - (len(options) - (1 if none_label else 0))
        if refused:
            lines.append(f"不能當{title.split('（')[0]}的：{'、'.join(refused)}")
        if hidden > 0:
            lines.append(f"{title.split('（')[0]}：還有 {hidden} 顆沒列")
        if options:
            rows.append([ModelRoleSelect(role, title=title, options=options, disabled=locked)])
    box.add_item(discord.ui.TextDisplay(_clip("\n".join(lines))))
    rows.append([ConsoleButton("models", label="↩️ 回模型"), back_button()])
    return screen_view(box, *rows)


def render_role_plan(plan, *, notice: Optional[str] = None) -> discord.ui.LayoutView:
    """確認畫面：現在 → 換成、會改設定檔的哪幾行、⚠️ 提醒、⛔ 擋下（有 ⛔ 不放「確定」）、怎麼換。"""
    from services.model_residency import ROLE_WORDS, digest
    word = ROLE_WORDS[plan.role]
    box = screen_box(f"## 換{word}\n-# 現在：{plan.old or '（空）'} → 換成：{plan.new or '（不用）'}", notice=notice,
                     colour=discord.Color.red() if plan.blocks else discord.Color.teal())
    lines = []
    if plan.lines:
        lines.append("**會改設定檔**\n" + "\n".join(f"- {line}" for line in plan.lines))
    lines += [f"⛔ {b}" for b in plan.blocks]
    lines += [w if w.startswith("⚠️") else f"⚠️ {w}" for w in plan.warns]
    if plan.steps:
        lines.append(f"**怎麼換**：{plan.steps}")
    box.add_item(discord.ui.TextDisplay(_clip("\n".join(lines))))
    buttons: list[discord.ui.Item] = []
    if not plan.blocks:
        buttons.append(ModelOpButton(plan.role, digest(plan.new), digest(plan.old)))
    buttons.append(ConsoleButton("models", "roles", label="取消"))
    return screen_view(box, buttons)


async def _models_cog(interaction):
    cog = _cog(interaction, _MODELS_COG)
    if cog is None or getattr(cog, "residency", None) is None:
        await _no_cog(interaction)
        return None
    return cog


async def models_role_picked(interaction: discord.Interaction, role: str, value: str) -> None:
    """換角色的選單選了一顆：跟現在一樣回「沒有變」，不一樣換成確認畫面。"""
    guild = await _ready(interaction)
    if guild is None:
        return

    async def run() -> None:
        cog = await _models_cog(interaction)
        if cog is None:
            return
        await edit_screen(interaction, view=render_models_loading())     # 先回應（三秒內），再讀 Lemonade
        data = await cog.residency_screen()
        field = dict((r, f) for r, _, f, _ in _ROLE_MENUS)[role]
        from sys_settings.llm_settings import model_key
        new = None if value == "-" else value
        if data.config is None or model_key(getattr(data.config, field)) == model_key(new):
            await edit_screen(interaction, view=render_roles(data, notice="沒有變"))
            return
        await edit_screen(interaction, view=render_role_plan(await cog.role_plan(role, new)))

    await guarded_screen(interaction, f"主控台：models:role:{role}", run, log=logger,
                         rescue=lambda notice: edit_screen(interaction, view=render_console(notice=notice)))


async def models_op(interaction: discord.Interaction, role: str, new_digest: str, old_digest: str) -> None:
    """確認畫面的「確定換」：照現在的清單與設定檔把短碼解回名稱（對不到＝畫面過期），開始背景換、畫面回「開始了」。"""
    guild = await _ready(interaction)
    if guild is None:
        return

    async def run() -> None:
        cog = await _models_cog(interaction)
        if cog is None:
            return
        from services.model_residency import digest
        await edit_screen(interaction, view=render_models_loading())     # 先回應（三秒內），再讀 Lemonade
        data = await cog.residency_screen()
        field = dict((r, f) for r, _, f, _ in _ROLE_MENUS)[role]
        old = getattr(data.config, field) if data.config is not None else None
        names = list((data.inventory.available or {}) if data.inventory is not None else {})
        new = None if new_digest == "-" else next((n for n in names if digest(n) == new_digest), None)
        if digest(old) != old_digest or (new_digest != "-" and new is None):
            await edit_screen(interaction, view=render_roles(data, notice="⚠️ 畫面過期，請重新整理"))
            return
        _, line = cog.start_residency_op("switch", role=role, new=new, expect_old=old)
        await edit_screen(interaction, view=render_models(await cog.residency_screen(), notice=line))

    await guarded_screen(interaction, f"主控台：models:do:{role}", run, log=logger,
                         rescue=lambda notice: edit_screen(interaction, view=render_console(notice=notice)))


class ModelRoleSelect(discord.ui.DynamicItem[discord.ui.Select], template=MODEL_ROLE_TEMPLATE):
    """換角色畫面的單選選單（一個角色一個）：選了換成確認畫面。"""

    def __init__(self, role: str, *, title: str = "", options=(), disabled: bool = False):
        opts = list(options) or [discord.SelectOption(label="-", value="-")]
        super().__init__(discord.ui.Select(custom_id=f"models:role:{role}", placeholder=f"{title}…"[:150],
                                           min_values=1, max_values=1, options=opts, disabled=disabled))
        self.role = role

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match, /):
        return cls(match["role"], options=item.options)

    async def callback(self, interaction: discord.Interaction):
        await models_role_picked(interaction, self.role, self.item.values[0] if self.item.values else "-")


class ModelOpButton(discord.ui.DynamicItem[discord.ui.Button], template=MODEL_OP_TEMPLATE):
    """確認畫面的「確定換」：custom_id 帶角色與新、舊模型的短碼，按下時照現況解回名稱。"""

    def __init__(self, role: str, new_digest: str, old_digest: str, *, disabled: bool = False):
        super().__init__(discord.ui.Button(label="✅ 確定換", style=discord.ButtonStyle.danger,
                                           custom_id=f"models:do:{role}:{new_digest}:{old_digest}", disabled=disabled))
        self.role, self.new_digest, self.old_digest = role, new_digest, old_digest

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["role"], match["new"], match["old"])

    async def callback(self, interaction: discord.Interaction):
        await models_op(interaction, self.role, self.new_digest, self.old_digest)


async def _open_models(interaction, guild, action, page) -> None:
    cog = _cog(interaction, _MODELS_COG)
    if cog is None or getattr(cog, "residency", None) is None:
        await _no_cog(interaction)
        return
    notice = None
    await edit_screen(interaction, view=render_models_loading())
    if action == "roles":
        await edit_screen(interaction, view=render_roles(await cog.residency_screen()))
        return
    if action == "resume":
        notice = await cog.resume_residency()
    elif action != "list":
        page = 0
    await edit_screen(interaction, view=render_models(await cog.residency_screen(), notice=notice, page=page))


async def models_pick(interaction: discord.Interaction, page: int, page_models: list[str], picked: list[str]) -> None:
    """選單送出：開始背景改（勾＝載入、取消＝卸載），畫面回「開始了」並灰掉控制項；上一個操作還在做就講還在做。"""
    guild = await _ready(interaction)
    if guild is None:
        return

    async def run() -> None:
        cog = _cog(interaction, _MODELS_COG)
        if cog is None or getattr(cog, "residency", None) is None:
            await _no_cog(interaction)
            return
        if not page_models:
            line = "⚠️ 畫面過期，請按重新整理"
        else:
            _, line = cog.start_residency_op("apply", page_models=page_models, picked=picked)
        # 先回應（Discord 三秒內要回），讀 Lemonade 要好幾支請求
        await edit_screen(interaction, view=render_models_loading(notice=line))
        await edit_screen(interaction, view=render_models(await cog.residency_screen(), notice=line, page=page))

    await guarded_screen(interaction, "主控台：models:pick", run, log=logger,
                         rescue=lambda notice: edit_screen(interaction, view=render_console(notice=notice)))


class ResidencySelect(discord.ui.DynamicItem[discord.ui.Select], template=MODELS_SELECT_TEMPLATE):
    """「模型」畫面的多選選單：選項是這一頁可以常駐的（加上勾著但不能常駐的）；這一頁有哪幾顆只認送出那則訊息上的選項。"""

    def __init__(self, page: int, *, options=(), disabled: bool = False):
        opts = list(options)
        super().__init__(discord.ui.Select(
            custom_id=f"models:pick:{int(page)}", placeholder="勾＝現在就載、取消＝現在就卸…",
            min_values=0, max_values=max(1, len(opts)), options=opts or [discord.SelectOption(label="-", value="-")],
            disabled=disabled))
        self.page = int(page)

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Select, match, /):
        return cls(int(match["page"]), options=item.options)

    async def callback(self, interaction: discord.Interaction):
        page_models = [option.value for option in self.item.options if option.value != "-"]
        await models_pick(interaction, self.page, page_models, list(self.item.values))


_SCREENS: dict[str, Callable[..., Awaitable[None]]] = {
    "home": _open_home, "status": _open_status, "channels": _open_channels, "roles": _open_roles, "info": _open_info,
    "articles": _open_articles, "rollcall": _open_rollcall, "ai": _open_ai, "market": _open_market,
    "claude": _open_claude, "updates": _open_updates, "guilds": _open_guilds, "models": _open_models,
}


class ConsoleButton(discord.ui.DynamicItem[discord.ui.Button], template=CONSOLE_TEMPLATE):
    """主控台上的一顆按鈕：custom_id 帶畫面、動作、頁碼，重啟後照樣能按。"""

    def __init__(self, screen: str, action: Optional[str] = None, page: Optional[int] = None, *, label: str,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, disabled: bool = False):
        parts = ["console", screen] + ([action] if action else []) + ([str(int(page))] if page is not None else [])
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=":".join(parts), disabled=disabled))
        self.screen, self.action = screen, action
        self.page = int(page) if page is not None else 0

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["screen"], match["action"], match["page"], label=item.label or "開啟", style=item.style,
                   disabled=item.disabled)

    async def callback(self, interaction: discord.Interaction):
        await dispatch(interaction, self.screen, self.action, self.page)


class ResendModal(discord.ui.Modal, title="重送一篇"):
    """重送文章的表單：類型用選單、ID 用文字；送出後結果寫回主控台那一則。"""

    def __init__(self):
        super().__init__(timeout=600)
        self.kind = discord.ui.Select(
            options=[discord.SelectOption(label=label, value=value) for value, label in _RESEND_KINDS],
            min_values=1, max_values=1)
        self.add_item(discord.ui.Label(text="類型", component=self.kind))
        self.ident = discord.ui.TextInput(label="ID", placeholder="文章 ID、資料庫 ID 或 msg #id", max_length=40)
        self.add_item(self.ident)

    async def on_submit(self, interaction: discord.Interaction):
        guild = await _ready(interaction)
        if guild is None:
            return
        cog = _cog(interaction, "ArticleCommands")
        if cog is None:
            await _no_cog(interaction)
            return
        kind = self.kind.values[0] if self.kind.values else "article"
        ident = self.ident.value.strip()

        async def run() -> None:
            await edit_screen(interaction, view=render_articles(cog, notice=f"⏳ 正在重送 {kind} {ident}…", busy=True))
            text = await cog.resend_result(ident, kind)
            await edit_screen(interaction, view=render_articles(cog, notice=text))

        await guarded_screen(interaction, f"主控台：重送 {kind} {ident}", run, log=logger,
                             rescue=lambda notice: edit_screen(interaction, view=render_articles(cog, notice=notice)))


class PersonaTestModal(discord.ui.Modal, title="人格 agent 測試"):
    """選一個成員跑 persona agent：私訊裡沒有成員選單，用名稱或 ID 找；送出後主控台只講「開始跑了」，結果私訊。"""

    def __init__(self):
        super().__init__(timeout=600)
        self.target = discord.ui.TextInput(label="成員（名稱或 ID）", placeholder="顯示名稱、帳號名稱或數字 ID", max_length=100)
        self.add_item(self.target)
        self.model = discord.ui.TextInput(label="模型（可不填）", required=False, max_length=120,
                                          placeholder="不填就跟夜間批次一樣")
        self.add_item(self.model)
        self.save = discord.ui.Select(options=[
            discord.SelectOption(label="否：只看結果不留痕", value="no", default=True),
            discord.SelectOption(label="是：寫入版本表（和夜間批次一樣）", value="yes"),
        ], min_values=1, max_values=1)
        self.add_item(discord.ui.Label(text="寫入資料庫", component=self.save))

    async def on_submit(self, interaction: discord.Interaction):
        guild = await _ready(interaction)
        if guild is None:
            return
        cog = _cog(interaction, AI_COG)
        if cog is None:
            await _no_cog(interaction)
            return

        async def run() -> None:
            member = await find_member(guild, self.target.value)
            if member is None:
                await edit_screen(interaction, view=render_ai(
                    notice=f"⚠️ 找不到「{self.target.value.strip()}」這個成員，或有好幾個人叫這個名字；可以改填數字 ID。"))
                return
            save = bool(self.save.values) and self.save.values[0] == "yes"
            text = await cog.start_persona_test(interaction, member, self.model.value.strip() or None, save)
            await edit_screen(interaction, view=render_ai(notice=text))

        await guarded_screen(interaction, "主控台：人格 agent 測試", run, log=logger,
                             rescue=lambda notice: edit_screen(interaction, view=render_ai(notice=notice)))


async def find_member(guild: discord.Guild, text: str) -> Optional[discord.Member]:
    """用數字 ID、`<@id>`、顯示名稱、帳號名稱或全域名稱找成員；名字只認完全相同（不分大小寫），對到好幾個人回 None。"""
    raw = (text or "").strip()
    digits = raw.strip("<@!>")
    if digits.isdigit():
        return await resolve_member(guild, int(digits))
    wanted = raw.casefold()
    if not wanted:
        return None
    hits = [m for m in getattr(guild, "members", []) if wanted in {
        (getattr(m, "display_name", "") or "").casefold(), (getattr(m, "name", "") or "").casefold(),
        (getattr(m, "global_name", "") or "").casefold()}]
    return hits[0] if len(hits) == 1 else None


class LegacyMenuButton(discord.ui.DynamicItem[discord.ui.Button], template=LEGACY_TEMPLATE):
    """舊版選單的按鈕（伺服器管理三顆、伺服器資訊兩顆、角色管理三顆；私訊裡那些訊息還在）：按了把那則訊息換成主控台，
    不讓它變成「此互動失敗」。"""

    def __init__(self, action: str, *, label: str = "開啟主控台"):
        super().__init__(discord.ui.Button(label=label, style=discord.ButtonStyle.secondary, custom_id=action))
        self.action = action

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["action"], label=item.label or "開啟主控台")

    async def callback(self, interaction: discord.Interaction):
        await dispatch(interaction, "home")


DYNAMIC_ITEMS = (ConsoleButton, LegacyMenuButton, ResidencySelect, ModelRoleSelect, ModelOpButton)
