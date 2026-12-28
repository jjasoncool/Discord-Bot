"""機器人狀態面板：每一項紅黃綠、每項旁邊一顆重測、全部重測、重新整理、看詳細、補跑今天的 04:00 維護；私訊與伺服器裡同一份。

架構定位：介面層（commands）的 view、各項狀況的狀態與重測函式，沒有自己的 cog。
  上層：`commands.owner_alert_commands`（`cog_load` 呼叫 `register_kinds`、登記這裡的 DynamicItem；按鈕的重測交回它的
  `handle_retest`）、`commands.admin_console`（主控台的「機器人狀態」）。
  下層：`utils.owner_alerts`（登記表、燈號）、各功能自己暴露的現況：`services.notify_server.last_notify_at`、
  `llm.retrievers.intel.client.last_blocked_engines`／`last_browser_status`（search-mcp 回報的引擎暫避、瀏覽器備援現況）、`llm.client.gpu_gate.cross_process_status`、
  `llm.storage.raw_message_store.flush_health`、`llm.storage.store_chat.buffer_status`、Telegram worker 的 `status()`
  與 repository 的 `latest_message_time()`、`llm.retrievers.intel.prepare_intel_session`、`settings.channel_registry`、
  `services.events.event_scheduler.schedule_flags`、`llm.persona.daily_maintenance.run_once`、
  `llm.ambient.ambient_reply.failure_status`（插話的生成連續失敗幾輪）、`not_running`（插話沒在運作的原因）與重測才送的
  `probe_generation`、
  `llm.ambient.ambient_knowledge.snapshot`（白天比對手上的發布清單）與 `last_outcomes`（這個行程裡早晚兩輪的結果）、`llm.storage.knowledge_store`（重測才讀早晚與本地補寫各自最近一輪、照跑不寫幾晚、近 7 晚花費、各狀態數量）、
  `services.llm_service.claude_status`（Claude 的金鑰與轉送端點記的上次結果）、`services.llm_proxy.CHAT_TOOL_GAPS`（Hermes 對話
  工作的請求少了哪些授權的工具）與 `HEADER_NOTICES`（工作標頭算不出來的那三種提醒）、
  重測才連的 `services.llm_proxy.ClaudeRelay.probe_keys`
  與 `services.hermes_jobs.HermesJobs.probe_chat`、`services.claude_documents`（做檔的開關、兩個功能各自正在做幾張、
  /askai 高階給不給做檔工具的 `document_offer`、重測時查設定、用量帳與做檔單的表）、`sys_settings.tool_access`
  （`table_problem` 工具授權表的問題、`allowed_tools` 授權表給不給 /askai 高階做檔）、
  主機上跑的每日備份（`scripts/backup_daily.py`）寫的狀態檔 `LOGS_DIR/backup_status.json`、
  `OwnerAlertCommands.foreign_guilds`（別人的伺服器與處置；用 `get_cog` 取，它 import 這裡）、
  `utils.link_fix.lookup_health`（X 貼文查詢最近問不問得到）與重測才連的 `probe_lookup`。

介面：
- `register_kinds(bot)`：登記除了模型後端以外的十七項（模型後端由 owner_alert_commands 自己登記）。
- `check_backup()`：看一次備份狀態檔，紅了私訊群主一次、回到綠解除（`discord_bot` 用 `periodic` 每 `BACKUP_CHECK_SECONDS` 秒叫一次）。
- `render_status(*, expanded, headline="") -> LayoutView`：面板本體（主控台的「機器人狀態」把它畫在主控台那一則上）；
  `render_details(*, expanded, page)`：每一項的完整說明、還沒解除的警報、最近的探測，分頁；`render_maintenance(*, expanded)`：補跑維護的確認畫面。
- `PanelRetestButton`／`StatusButton`：DynamicItem，custom_id `owner:panel:<expanded>:<kind>:<key>`、`owner:status:<action>[1][:<page>]`
  （動作後面的 1＝面板展開中、頁碼給看詳細）；
  `DYNAMIC_ITEMS` 給 cog_load 登記。`STATUS_REFRESH_ID` 是舊面板上「重新整理」的 custom_id，照樣能按。
- `retest_all(interaction)`、`run_maintenance(interaction, guild, *, expanded)`：底下那排按鈕做的事；都改面板這一則。

規則：
- 狀態函式只讀現有的計數與設定，不打網路、不拿 GPU：面板要能秒開。會打網路的（爬蟲 health、網路搜尋、情報搜尋）只在重測時做，
  結果記在 `_LAST_PROBE`，狀態列顯示「上次探測幾點、結果」。
- 只有群主能按（`_ACCESS`）；要放寬只改那一行。面板上一次操作走 `_guarded`（`guarded_screen`）：做壞了換成只剩「重新整理」「回主控台」的畫面並標錯誤。
- 每個操作都改面板這一則（`utils.discord_content.edit_screen`：舊 embed 版面板上的按鈕按下去也換得成新版版面）：看詳細、補跑維護的確認
  都是面板上的子畫面，有「回上一層」；面板上有「回主控台」（`commands.admin_console.back_button`）。
  元件上限 40、文字總長 4000：每列三個元件，放得下的列數算出來（`_ROW_BUDGET`），多的收成一行文字請按「看詳細」；
  每列文字照剩下的預算截，完整內容在「看詳細」。

例外與決策：
- 紅（alert）＝要人處理，黃（watch）＝自己會好、或剛好過要看一下，綠（ok）＝正常；正常的收成一行、按「展開」才逐項列。
- 「跑今天的 04:00 維護」白天按只會做字典、衰減、發布三步：persona agent 那步有 07:00 的截止，過了就不跑；要先確認才跑，
  因為它會佔模型一段時間。
- Discord 權限只看權限位元，不真的送訊息、不建活動、不跑點名（點名那條會再私訊、再踢人）。
- 別人的伺服器沒有重測：沒有東西可探測，要處置到主控台的「別人的伺服器」；有還沒決定的黃（等群主決定、不是壞了），
  都留著或一個都沒有綠。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional

import aiohttp
import discord

from llm.ambient import ambient_knowledge, ambient_reply
from llm.client import gpu_gate, lemonade_admin
from llm.retrievers.images import reader as image_reader
from llm.retrievers.intel import prepare_intel_session
from llm.retrievers.intel.client import (
    NOT_SEARCHED, WEB_ALERT_KIND, last_blocked_engines, last_browser_status, remote_search_web, search_failure,
)
from llm.storage import raw_message_store, store_chat
from llm.storage.image_text_store import ImageTextStore
from llm.storage.knowledge_store import KnowledgeStore, KnowledgeStoreError
from services import claude_documents, claude_usage, llm_proxy, llm_service, model_residency, model_updates, notify_server
from services.hermes_jobs import HermesJobs
from services.llm_proxy import ClaudeRelay
from services.events import event_scheduler
from services.relay.base_monitor import SCRAPER_API_URL
from services.relay.telegram_filter import other_games_problem
from settings import channel_registry
from sys_settings import switches, tool_access
from sys_settings.hermes_settings import HermesSettings
from sys_settings.llm_settings import LLMServiceSettings
from sys_settings.paths import LOGS_DIR
from sys_settings.time_settings import APP_TZ
from utils import link_fix, owner_alerts
from utils.background_tasks import spawn
from utils.discord_members import bot_owner_id, home_guild, no_home_guild_reason, require_access, served_guilds
from utils.owner_alerts import RetestResult, Status
from utils.discord_content import edit_screen, guarded_screen
from utils.utils import ChannelConfig, safe_send_interaction_message
from commands.admin_console import ConsoleButton, back_button, screen_box, screen_view

logger = logging.getLogger(__name__)

PANEL_RETEST_TEMPLATE = r"owner:panel:(?P<expanded>[01]):(?P<kind>[a-z0-9_]+):(?P<key>[A-Za-z0-9._*\-]+)"
#: 底下那排按鈕：動作後面接 1＝面板展開中（看詳細、確認維護回來時才知道要畫哪一版）；看詳細再接頁碼
STATUS_TEMPLATE = r"owner:status:(?P<action>refresh|expand|collapse|all|details|maintenance|go)(?P<expanded>1?)(?::(?P<page>\d+))?"
STATUS_REFRESH_ID = "owner:status:refresh"
#: 誰能按；要放寬到管理員只改這裡（私訊裡只放得了群主）
_ACCESS = dict(owner_only=True, allow_dm=True)
_NO_COG = "狀態功能目前沒有在運作，請看 log。"
#: 面板上各項的順序（照草稿）；模型後端那項由 owner_alert_commands 登記
KIND_ORDER = ("discord_perm", "scraper", "web_search", lemonade_admin.ALERT_KIND, model_residency.ALERT_KIND, "gpu_lock",
              "pgvector", "telegram_scraper", link_fix.ALERT_KIND,
              "intel", image_reader.ALERT_KIND, "claude_api", claude_documents.ALERT_KIND, "claude_budget", "openai_api",
              ambient_reply.ALERT_KIND, "knowledge", "backup", "foreign_guilds", "settings")
#: 全部重測時排在最後的幾項：它們的重測會拿顯示卡，排在前面的話其他項目都得等（模型後端最後）
_GPU_RETESTS = (image_reader.ALERT_KIND, ambient_reply.ALERT_KIND, lemonade_admin.ALERT_KIND)
_ICON = {"alert": "🔴", "watch": "🟡", "ok": "🟢"}
_LEVEL_WORD = {"alert": "要處理", "watch": "觀察", "ok": "正常"}
#: 爬蟲各來源多久沒推送算有事（秒）：公告每 15 分鐘推一次（0 筆也推），其他每小時
_SCRAPER_QUIET = {"article": 45 * 60}
_SCRAPER_QUIET_DEFAULT = 3 * 3600
#: telegram-scraper 多久沒寫入新列先當觀察（情報頻道平常一天好幾則；真的掛了 worker 那邊也會紅）
_TELEGRAM_QUIET_S = 12 * 3600
#: 探測（會打網路）的結果多久內還算新；密鑰不符被拒也看這段時間
_PROBE_FRESH_S = 3600
#: Hermes 對話工作的請求連著少同一個工具多久才標黃（秒）：bot 重啟後 Hermes 最多約 5 分鐘才接回 bot 的工具端點
_TOOL_GAP_WATCH_S = 600
#: 整則文字的預算（Discord 上限 4000，留餘裕給「…（看詳細）」這類尾巴）
_TEXT_BUDGET = 3700
#: 看詳細一頁放多少字（一則新版版面的文字總長上限 4000）
_DETAILS_PAGE_CHARS = 3400
#: 每列至少留幾個字，再少就看不懂
_ROW_MIN_CHARS = 80
#: 本行程啟動的時刻：啟動後還沒收過推送的來源，從這裡起算安靜多久
_STARTED = time.time()
#: 重測時才打網路的項目，最近一次探測：kind → (time.time(), Status)
_LAST_PROBE: dict[str, tuple[float, Status]] = {}
#: 主機上的每日備份寫的狀態檔；compose 把 ./logs 掛到 LOGS_DIR
BACKUP_STATUS_FILE = LOGS_DIR / "backup_status.json"
BACKUP_ALERT_KIND = "backup"
BACKUP_ALERT_KEY = "daily"
#: 多久沒有成功的備份算紅：照每天備份一次算，30 小時＝昨天成功之後今天還沒成
_BACKUP_STALE_S = 30 * 3600
#: 多久看一次備份狀態檔（只讀一個小 JSON）、啟動後多久看第一次
BACKUP_CHECK_SECONDS = 600
BACKUP_CHECK_FIRST_AFTER = 60
#: 在主機上重跑一次備份的指令（私訊與重測的說明裡給群主照貼）
BACKUP_RERUN = "python3 /home/jason/discord/scripts/backup_daily.py"
#: 發警報時狀態檔是哪一輪（`finished_at`）：重測時還是同一輪，代表主機還沒重跑，不能說成「還是壞」
_backup_alerted_round: Optional[str] = None
#: 每個頻道型別要有的權限：must 缺了就紅，nice 缺了黃
_PERMS_TEXT = {"must": (("view_channel", "檢視頻道"), ("send_messages", "發送訊息"), ("embed_links", "嵌入連結")),
               "nice": (("attach_files", "附加檔案"),)}
_PERMS_FORUM = {"must": (("view_channel", "檢視頻道"), ("send_messages", "發送訊息"), ("send_messages_in_threads", "在討論串發送訊息"),
                         ("embed_links", "嵌入連結")), "nice": (("attach_files", "附加檔案"),)}
_PERMS_VOICE = {"must": (("view_channel", "檢視頻道"), ("connect", "連接"), ("speak", "說話")), "nice": ()}
_PERMS_BY_TYPE = {discord.ChannelType.forum: _PERMS_FORUM, discord.ChannelType.voice: _PERMS_VOICE}
#: 個別功能另外要的權限（頻道登記的 key → 缺了就是紅）：乾爹頻道要開私人討論串、在串裡回話、封存多開的串、釘選說明、
#: 翻最近的訊息與釘選（清殘留面板、舊說明、釘選通知）。釘選只看「釘選訊息」：Discord 已經把它從「管理訊息」拆出來，
#: 只有管理訊息釘不了
_PERMS_EXTRA = {"sponsor_channel_id": (("create_private_threads", "建立私人討論串"), ("send_messages_in_threads", "在討論串發送訊息"),
                                       ("manage_threads", "管理討論串"), ("pin_messages", "釘選訊息"),
                                       ("read_message_history", "讀取訊息歷史"))}


def _stamp(at: Optional[float] = None) -> str:
    return datetime.fromtimestamp(at if at is not None else time.time(), APP_TZ).strftime("%H:%M")


def _ago(seconds: float) -> str:
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f"{seconds} 秒前"
    if seconds < 5400:
        return f"{seconds // 60} 分鐘前"
    return f"{seconds / 3600:.1f} 小時前"


def _only_guild(bot) -> Optional[discord.Guild]:
    """bot 服務的唯一伺服器（`served_guilds`）：群主按「留著」的別人的伺服器不算，不然只要留著一個，主伺服器的權限就不檢查了。"""
    guilds = served_guilds(bot)
    return guilds[0] if len(guilds) == 1 else None


def probe_note(kind: str) -> str:
    """那一項最近一次探測的結果（沒探測過回提示）。"""
    entry = _LAST_PROBE.get(kind)
    if entry is None:
        return "還沒探測過，按重測才會真的連一次"
    at, status = entry
    return f"{_stamp(at)} 探測：{status.text}"


def _remember(kind: str, status: Status) -> Status:
    _LAST_PROBE[kind] = (time.time(), status)
    return status


def _probe_level(kind: str) -> Optional[str]:
    """最近一次探測若失敗且還新，狀態列也要紅。"""
    entry = _LAST_PROBE.get(kind)
    if entry is None or time.time() - entry[0] > _PROBE_FRESH_S:
        return None
    return entry[1].level


# ---------- ① Discord 權限 ----------

async def discord_perm_status(bot) -> Status:
    guild = _only_guild(bot)
    if guild is None:
        return Status("watch", "bot 還沒連上伺服器，或不只在一個伺服器：略過權限檢查")
    me = guild.me
    problems: list[str] = []
    watch: list[str] = []
    checked = 0
    for setting in channel_registry.display_order():
        if not setting.config_key:
            continue
        channel_id = await channel_registry.bound_channel_id(setting)
        if not channel_id:
            continue
        checked += 1
        _check_channel(guild, me, channel_id, setting.label, problems, watch, extra=_PERMS_EXTRA.get(setting.config_key, ()))
    for source, ids in channel_registry.telegram_routes().items():
        for channel_id in ids:
            if channel_id:
                checked += 1
                _check_channel(guild, me, channel_id, f"Telegram {source}", problems, watch, thread_ok=True)
    gp = me.guild_permissions
    enabled, dry_run = event_scheduler.schedule_flags(ChannelConfig.load_config(caller="admin_status"))
    if enabled and not gp.manage_events:
        (watch if dry_run else problems).append("缺「管理活動」，公告裡的活動建不起來" + ("（排程還是 dry_run，先觀察）" if dry_run else ""))
    rollcall = bot.get_cog("RollCallCommands") if hasattr(bot, "get_cog") else None
    runtime = getattr(getattr(rollcall, "service", None), "runtime", None)
    if runtime is not None and getattr(runtime, "enabled", False) and not gp.kick_members:
        problems.append("點名開著但缺「踢出成員」，到期的人踢不掉")
    if problems:
        return Status("alert", "；".join(problems)[:700])
    if watch:
        return Status("watch", "；".join(watch)[:700])
    return Status("ok", f"已綁的 {checked} 個頻道都能發文；管理活動、踢出成員也都有")


def _check_channel(guild, me, channel_id: int, label: str, problems: list[str], watch: list[str], *, thread_ok: bool = False,
                   extra=()) -> None:
    channel = guild.get_channel(channel_id)
    if channel is None:
        problems.append(f"{label}：找不到頻道 <#{channel_id}>（被刪或 bot 看不到）")
        return
    perms = channel.permissions_for(me)
    need = _PERMS_BY_TYPE.get(getattr(channel, "type", None), _PERMS_TEXT)
    missing = [name for attr, name in (*need["must"], *extra) if not getattr(perms, attr, False)]
    if missing:
        problems.append(f"{label}（<#{channel_id}>）缺「{'、'.join(missing)}」")
    soft = [name for attr, name in need["nice"] if not getattr(perms, attr, False)]
    if thread_ok and not getattr(perms, "create_public_threads", False):
        soft.append("建立公開討論串（隔離區用）")
    if soft:
        watch.append(f"{label}（<#{channel_id}>）缺「{'、'.join(soft)}」")


async def discord_perm_retest(bot, key: str) -> RetestResult:
    status = await discord_perm_status(bot)
    return RetestResult(status.level != "alert", status.text)


# ---------- ② scraper ----------

def scraper_status(bot) -> Status:
    if getattr(bot, "_notify_server", None) is None:
        return Status("alert", "通知伺服器沒起來（port 5000 被占？），爬蟲的推送進不來，重啟 bot 才會好")
    now = time.time()
    last = notify_server.last_notify_at()
    problems: list[str] = []
    parts: list[str] = []
    for source, quiet in (("article", _SCRAPER_QUIET["article"]), ("bahamut", _SCRAPER_QUIET_DEFAULT),
                          ("fb", _SCRAPER_QUIET_DEFAULT), ("it_article", _SCRAPER_QUIET_DEFAULT)):
        at = last.get(source)
        silent = now - (at if at is not None else _STARTED)
        parts.append(f"{source} {_ago(now - at) if at is not None else '啟動後還沒推送'}")
        if silent > quiet:
            problems.append(f"{source} {'超過 ' + _ago(silent)[:-1] + '沒推送' if at is not None else '啟動後 ' + _ago(silent)[:-1] + '都沒推送'}")
    level = "ok"
    if problems and any(p.startswith("article") for p in problems):
        level = "alert"
    elif problems:
        level = "watch"
    rejected = notify_server.rejected_count()
    rejected_at = notify_server.last_rejected_at()
    if rejected and now - rejected_at < _PROBE_FRESH_S:
        level = "alert" if level == "alert" else "watch"
        problems.append(f"密鑰不符被拒（最後一次 {_stamp(rejected_at)}，啟動以來 {rejected} 次；兩邊 NOTIFY_SHARED_SECRET 對不上）")
    text = ("；".join(problems) + "。" if problems else "") + "最後推送：" + "、".join(parts) + "。" + probe_note("scraper")
    probe = _probe_level("scraper")
    if probe == "alert":
        level = "alert"
    return Status(level, text[:700])


async def scraper_retest(bot, key: str) -> RetestResult:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8)) as session:
            async with session.get(f"{SCRAPER_API_URL}/health") as response:
                ok = response.status == 200
                status = _remember("scraper", Status("ok" if ok else "alert",
                                                     f"/health 回 {response.status}" if not ok else "容器活著（/health 200）"))
    except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
        status = _remember("scraper", Status("alert", f"連不上爬蟲容器：{type(exc).__name__}"))
    return RetestResult(status.level == "ok", status.text)


# ---------- ③ 網路搜尋 ----------

#: 瀏覽器備援的引擎停用的原因 → 面板上怎麼講
_BROWSER_REASONS = {"blocked": "被要求驗證", "layout": "拆不出結果、可能改版"}


def _browser_note(now: float) -> tuple[str, bool]:
    """瀏覽器備援那一層給面板看的一句，與要不要標黃（有引擎停用、整層用不了）。讀最近一次查詢時 search-mcp 回報的
    現況；還沒查過回空字串。"""
    seen = last_browser_status()
    if seen is None:
        return "", False
    if seen["mode"] != "on":
        return "瀏覽器備援關著。", False
    down = [f"{info['label']} 停用到 {_stamp(info['until'])}（{_BROWSER_REASONS.get(info['reason'], info['reason'])}）"
            for _name, info in sorted(seen["engines"].items()) if info["until"] > now]
    note = f"瀏覽器備援今天開了 {seen['used']}/{seen['limit']} 頁"
    if down:
        note += "，" + "、".join(down)
    if seen["problem"]:
        note += f"；整層先不用：{seen['problem']}"
    return f"{note}（{_stamp(seen['at'])} 看到的）。", bool(down or seen["problem"])


def web_search_status(bot) -> Status:
    """SearXNG 那一段的燈號，後面接瀏覽器備援的一句；備援有引擎停用或整層用不了時，原本是綠的標黃。"""
    status = _searxng_status()
    note, watch = _browser_note(time.time())
    if not note:
        return status
    return Status("watch" if watch and status.level == "ok" else status.level, f"{status.text} {note}")


def _searxng_status() -> Status:
    mode = switches.current().askai_web_search_mode
    if mode == "off":
        return Status("ok", "開關 off：/askai 不查網路")
    # 查 SearXNG 的是 search-mcp，暫避表在它那個行程：這裡讀最近一次查詢時它回報的那份（狀態函式不連線）
    seen = last_blocked_engines()
    now = time.time()
    blocked = {name: until for name, until in (seen[1] if seen else {}).items() if until > now}
    probe = _probe_level("web_search")
    if probe == "alert":
        return Status("alert", probe_note("web_search"))
    if blocked and seen is not None:
        detail = "、".join(f"{name} 暫避到 {_stamp(until)}" for name, until in sorted(blocked.items()))
        return Status("watch", f"{detail}（{_stamp(seen[0])} 看到的，到點自動恢復）。{probe_note('web_search')}")
    quiet = "啟動後還沒查過網路" if seen is None else f"沒有引擎在暫避（{_stamp(seen[0])} 看到的）"
    return Status("ok", f"{quiet}（模式 {mode}）。{probe_note('web_search')}")


async def web_search_retest(bot, key: str) -> RetestResult:
    """請 search-mcp 先清引擎的暫避表再查一次（不帶號碼牌，不接 Claude 網搜備援；也不走瀏覽器備援：要看的是 SearXNG
    本身，備援查到了會把它壞掉蓋過去）。查成沒有照 `search_failure`：search-mcp 那一趟沒走完（金鑰沒設、連不上…）與
    它回了但 SearXNG 壞了（出錯、要用的引擎全沒回應）都是壞的。"""
    try:
        outcome = await remote_search_web(f"鳴潮 {int(time.time())}", reset_blocked=True, browser=False)
    except Exception as exc:  # 邊界：面板的一次探測，任何錯都要回報成「壞」而不是炸掉面板
        status = _remember("web_search", Status("alert", f"查詢出錯：{type(exc).__name__}: {exc}"[:200]))
        return RetestResult(False, status.text)
    failure = search_failure(outcome)
    if failure and (outcome.meta or {}).get(NOT_SEARCHED):
        status = _remember("web_search", Status("alert", f"search-mcp 沒查成：{failure}"))
    elif failure:
        status = _remember("web_search", Status("alert", f"SearXNG 這次壞了：{failure}"))
    else:
        cleared = (outcome.meta or {}).get("cleared_engines") or []
        unresponsive = (outcome.meta or {}).get("unresponsive_engines") or []
        note = f"查到 {len(outcome.results)} 筆" + (f"，{len(unresponsive)} 個引擎沒回應" if unresponsive else "")
        if cleared:
            note += f"；已清掉 {'、'.join(cleared)} 的暫避"
        status = _remember("web_search", Status("ok", note))
    # 重測不走瀏覽器備援，但那一層的現況跟著這次查詢回來了：接在後面，引擎還在停用時看得到
    browser, _watch = _browser_note(time.time())
    return RetestResult(status.level == "ok", f"{status.text} {browser}".strip())


# ---------- ⑤ 顯示卡閘門 ----------

def gpu_lock_status(bot) -> Status:
    state = gpu_gate.cross_process_status()
    if state["skip_remaining_s"] > 0:
        return Status("alert", f"別的行程佔著鎖檔超過 15 分鐘，bot 現在不等、直接打模型（還有 {int(state['skip_remaining_s'] // 60)} 分鐘）；"
                               "看看 search-mcp 的批次或手動腳本有沒有卡住")
    if state["holder"] == "imagegen":
        return Status("watch", "產圖佔著顯示卡（會拿幾十分鐘）")
    if state["other_process"]:
        return Status("watch", "別的行程（search-mcp 批次、手動腳本）正拿著鎖檔；它們做完就好")
    if state["locked_here"]:
        return Status("ok", f"bot 自己正在用（{state['holder']}），正常")
    return Status("ok", "沒有別的行程佔著")


async def gpu_lock_retest(bot, key: str) -> RetestResult:
    status = gpu_lock_status(bot)
    return RetestResult(status.level != "alert", status.text)


# ---------- ⑥ 資料庫 ----------

def pgvector_status(bot) -> Status:
    raw = raw_message_store.flush_health()
    chat = store_chat.buffer_status()
    problems: list[str] = []
    watch: list[str] = []
    if raw["consecutive_failures"] >= 3:
        problems.append(f"原始備份連續 {raw['consecutive_failures']} 輪寫不進去")
    elif raw["consecutive_failures"]:
        watch.append(f"原始備份上一輪寫入失敗（連續 {raw['consecutive_failures']} 次）")
    if raw["buffered"] >= raw_message_store.RAW_FLUSH_THRESHOLD:
        watch.append(f"原始備份積了 {raw['buffered']} 則還沒寫")
    if chat["paused_s"] > 0:
        watch.append(f"聊天寫入上一輪中止、放回 {chat['size']} 則等重試（{int(chat['paused_s'])} 秒後；多半是模型後端的事）")
    if chat["dropped"]:
        problems.append(f"聊天緩衝超過上限丟了 {chat['dropped']} 則")
    last_ok = f"原始備份最後寫入 {_ago(time.time() - raw['last_ok_at'])}" if raw["last_ok_at"] else "原始備份啟動後還沒寫過（沒新訊息就不會寫）"
    probe = _probe_level("pgvector")
    level = "alert" if problems or probe == "alert" else "watch" if watch else "ok"
    text = "；".join(problems + watch)
    text = (text + "。" if text else "") + last_ok + "。" + probe_note("pgvector")
    return Status(level, text[:700])


async def pgvector_retest(bot, key: str) -> RetestResult:
    def query() -> Optional[Any]:
        with LLMServiceSettings().pgvector_cursor() as cur:
            cur.execute("SELECT 1")
            cur.fetchone()
            cur.execute("SELECT max(ingested_at) FROM discord_messages_raw")
            row = cur.fetchone()
            return row[0] if row else None

    try:
        latest = await asyncio.to_thread(query)
    except Exception as exc:  # 邊界：面板的一次探測，連不上要回報成「壞」而不是炸掉面板
        status = _remember("pgvector", Status("alert", f"連不上資料庫：{type(exc).__name__}: {exc}"[:200]))
        return RetestResult(False, status.text)
    stats = await raw_message_store.flush_raw_buffer()
    written = sum(int(v) for k, v in stats.items() if k != "failed")
    when = latest.astimezone(APP_TZ).strftime("%m-%d %H:%M") if isinstance(latest, datetime) else "（表是空的）"
    status = _remember("pgvector", Status("ok", f"連得上；原始備份最新一列 {when}" + (f"，剛寫入 {written} 筆" if written else "")))
    return RetestResult(True, status.text)


# ---------- ⑦ telegram-scraper ----------

def telegram_status(bot) -> Status:
    worker = getattr(bot, "telegram_relay_worker", None)
    if worker is None or not getattr(worker, "running", False):
        return Status("alert", "bot 端的 Telegram 轉發沒在跑（啟動時連不上資料庫或缺設定），按重測會再啟動一次")
    state = worker.status()
    problems: list[str] = []
    watch: list[str] = []
    if not state["listening"]:
        problems.append("LISTEN 連線斷著（5 秒內會自己重連，一直斷就是資料庫的事）")
    if state["queued"] > 100:
        watch.append(f"佇列積了 {state['queued']} 則")
    probe = _probe_level("telegram_scraper")
    if probe == "alert":
        problems.append("最近一次探測失敗")
    elif probe == "watch":
        watch.append("最近一次探測有狀況")
    level = "alert" if problems else "watch" if watch else "ok"
    text = "；".join(problems + watch)
    text = (text + "。" if text else "") + f"轉發 worker 在跑，佇列 {state['queued']} 則。" + probe_note("telegram_scraper")
    return Status(level, text[:700])


async def telegram_retest(bot, key: str) -> RetestResult:
    worker = getattr(bot, "telegram_relay_worker", None)
    if worker is None or not getattr(worker, "running", False):
        starter = getattr(bot, "start_telegram_relay", None)
        if starter is not None:
            await starter()     # bot 自己掛的啟動函式；不在這裡 import discord_bot（它是 __main__，再 import 會把整個模組重跑一遍）
        worker = getattr(bot, "telegram_relay_worker", None)
        if worker is None or not getattr(worker, "running", False):
            status = _remember("telegram_scraper", Status("alert", "再啟動一次還是起不來，請看 log"))
            return RetestResult(False, status.text)
    try:
        latest = await worker.repository.latest_message_time()
    except Exception as exc:  # 邊界：面板的一次探測
        status = _remember("telegram_scraper", Status("alert", f"查 telegram_messages 失敗：{type(exc).__name__}: {exc}"[:200]))
        return RetestResult(False, status.text)
    if latest is None:
        status = _remember("telegram_scraper", Status("watch", "telegram_messages 是空的"))
    else:
        age = time.time() - latest.timestamp()
        when = latest.astimezone(APP_TZ).strftime("%m-%d %H:%M")
        if age > _TELEGRAM_QUIET_S:
            status = _remember("telegram_scraper", Status("watch", f"爬蟲最後寫入 {when}（{_ago(age)}）：超過 {_TELEGRAM_QUIET_S // 3600} 小時沒新訊息，看看 telegram-scraper 容器與 session"))
        else:
            status = _remember("telegram_scraper", Status("ok", f"爬蟲最後寫入 {when}（{_ago(age)}）"))
    return RetestResult(status.level != "alert", status.text, untested=False)


# ---------- X 貼文查詢 ----------

def tweet_lookup_status(bot) -> Status:
    """連結轉貼與模型看貼文共用的那個查詢最近問不問得到；只讀 `link_fix` 記的現況。問不到的還沒到通知門檻先標黃。"""
    health = link_fix.lookup_health()
    if not health.asked:
        return Status("ok", "啟動後還沒查過 X 貼文")
    # 壞掉可能拖好幾天：寫「多久前」，只寫幾點幾分看不出是哪一天
    now = time.time()
    if not health.failed:
        return Status("ok", f"正常，最近一次問到是 {_ago(now - (health.answered_at or now))}")
    level = "alert" if health.failed >= link_fix.LOOKUP_ALERT_AFTER else "watch"
    return Status(level, f"{_ago(now - (health.failed_since or now))}起連續 {health.failed} 篇查不到（最後一次：{health.reason}）；"
                         "這段時間認不出限制級貼文、模型看不到貼文內容。按重測會實際問一篇公開貼文")


async def tweet_lookup_retest(bot, key: str) -> RetestResult:
    ok, reason = await link_fix.probe_lookup()
    if ok:
        return RetestResult(True, f"問得到公開貼文 {link_fix.PROBE_TWEET_ID} 的內容")
    return RetestResult(False, f"問公開貼文 {link_fix.PROBE_TWEET_ID} 沒問到：{reason}")


# ---------- ⑧ 情報搜尋 ----------

def intel_status(bot) -> Status:
    current = switches.current()
    if current.askai_intel_search_mode == "off" and current.ambient_search_mode == "off":
        return Status("ok", "開關都 off：/askai 與插話都不查情報")
    probe = _probe_level("intel")
    if probe == "alert":
        return Status("alert", probe_note("intel"))
    return Status("ok", probe_note("intel"))


async def intel_retest(bot, key: str) -> RetestResult:
    try:
        session = await prepare_intel_session(question="ping")
    except Exception as exc:  # 邊界：面板的一次探測
        session = None
        detail = f"{type(exc).__name__}: {exc}"[:160]
    else:
        detail = "連不上 search-mcp（服務沒開或網路斷）"
    if session is None:
        status = _remember("intel", Status("alert", detail))
    else:
        tools = getattr(session, "tool_names", None) or getattr(session, "tools", None)
        count = len(tools) if hasattr(tools, "__len__") else "?"
        status = _remember("intel", Status("ok", f"search-mcp 連得上，{count} 個工具"))
    return RetestResult(status.level == "ok", status.text)


# ---------- ⑨ 讀圖（讀字模型） ----------

def _askai_cog(bot):
    return bot.get_cog("LLMCommands") if hasattr(bot, "get_cog") else None


def image_read_status(bot) -> Status:
    """只讀現況（開關、設定、讀圖核心手上的停用時間與每分鐘檢查記下的讀字模型），不打網路、不動警報；讀字模型不在、出過錯、
    存放出錯的警報由讀圖那邊發，面板會自動標色；不在時接一句模型常駐的現況（勾了沒、等什麼、停用中）。開關關掉之後留著的警報，在重測或下一次 /askai 時解除。"""
    if switches.current().askai_image_read_mode == "off":
        return Status("ok", "開關 off：/askai 不讀文章裡的圖")
    if switches.current().askai_intel_search_mode != "on":
        return Status("watch", "情報搜尋關著（askai_intel_search_mode）：讀圖用不到，圖來自情報工具讀的文章")
    cog = _askai_cog(bot)
    if cog is None:
        return Status("watch", "找不到 /askai 的元件（LLMCommands 沒有載入），不會讀圖；請看 log")
    model = cog.llm_service.resolve_ocr_model()
    if not model:
        return Status("watch", "沒有設定讀字模型（llm_runtime_config.json 的 ocr_model）：讀圖由主模型代讀，比較慢、一次只讀兩張")
    reader = cog.image_reader_if_built()
    paused = reader.ocr_paused_seconds() if reader is not None else 0.0
    if paused > 0:
        return Status("watch", f"讀字模型 {model} 出錯停用中，還有約 {max(1, round(paused / 60))} 分鐘；"
                               "這段時間由主模型讀（按重測可以提早恢復）")
    watch = reader.ocr_watch() if reader is not None else None
    if watch is None or watch.checked_at is None:
        return Status("ok", f"讀字模型 {model}；每分鐘查一次在不在，這個行程還沒查過")
    if watch.state == "unknown":
        return Status("watch", f"{_stamp(watch.checked_at)} 查不到後端載著哪些模型，不知道讀字模型 {model} 在不在")
    if watch.state == "absent":
        since = watch.missing_since or watch.checked_at
        head = (f"讀字模型 {model} 不在（{_stamp(since)} 起、約 {int(max(0, watch.checked_at - since) // 60)} 分鐘），"
                "讀圖由主模型代讀；")
        owner = bot.get_cog("OwnerAlertCommands") if hasattr(bot, "get_cog") else None
        residency = getattr(owner, "residency", None)
        note = residency.describe(model) if residency is not None else ""
        return Status("watch", head + (note or "模型常駐沒有在運作"))
    pin = {True: "、已釘選", False: "、沒釘選"}.get(watch.pinned, "")
    return Status("ok", f"讀字模型 {model} 在（行程 {watch.pid if watch.pid is not None else '?'}{pin}，{_stamp(watch.checked_at)} 查）")


async def image_read_retest(bot, key: str) -> RetestResult:
    """開關關著：解除讀圖的警報、不探測（不為了關著的功能建元件、拿顯示卡、建表）。開著時存放那一項真的試寫一次
    （交易不提交），讀字模型那一項交給讀圖核心真的讀一張小圖（不重試、不自癒）。"""
    if switches.current().askai_image_read_mode != "on":
        for alert_key in ("ocr", "store"):
            owner_alerts.resolve(image_reader.ALERT_KIND, alert_key)
        return RetestResult(True, "開關 off：/askai 不讀文章裡的圖，不用測")
    cog = _askai_cog(bot)
    if cog is None:
        return RetestResult(False, "找不到 /askai 的元件（LLMCommands 沒有載入）")
    try:
        if key == "store":
            await asyncio.to_thread(ImageTextStore().check_writable)
            owner_alerts.resolve(image_reader.ALERT_KIND, "store")
            return RetestResult(True, "讀圖的存放讀寫得到")
        return await cog.image_reader().probe_ocr()
    except Exception as exc:  # 邊界：面板的一次探測
        return RetestResult(False, f"{type(exc).__name__}: {exc}"[:160])


# ---------- Claude API、Claude 預算 ----------

def _tool_gap_note() -> tuple[bool, str]:
    """Hermes 對話工作的請求少了授權的工具（轉送端點記的）：回（要不要標黃, 一句；沒少回空字串）。同一個工具連著少超過
    `_TOOL_GAP_WATCH_S` 才標黃：bot 重啟後 Hermes 要幾分鐘才接回 bot 的工具端點，這段少了是正常的，標黃就分不出來。"""
    gaps = llm_proxy.CHAT_TOOL_GAPS.current()
    lasting = [gap for gap in gaps if gap.seen - gap.since >= _TOOL_GAP_WATCH_S]
    fresh = [gap for gap in gaps if gap not in lasting]
    parts = []
    if lasting:
        hints = []
        if any(not gap.bot_tool for gap in lasting):
            hints.append("看 Hermes 對話設定（config/hermes/chat/config.yaml）的 include 與 platform_toolsets.api_server "
                         "是不是少了，改了要重啟 hermes")
        if any(gap.bot_tool for gap in lasting):
            hints.append(f"bot 的工具端點（port {HermesSettings().tools_port}）Hermes 一直沒接上、或 include 與 api_server 少了："
                         "看 hermes 的 log，必要時重啟 hermes")
        parts.append(f"Hermes 對話一直少了 {'、'.join(gap.label for gap in lasting)}"
                     f"（{_stamp(min(gap.since for gap in lasting))} 到 {_stamp(max(gap.seen for gap in lasting))} 的請求都沒有）："
                     + "；".join(hints) + "。下一次對話帶齊了就自動解除")
    if fresh:
        why = "bot 剛重啟時 Hermes 要幾分鐘才接回 bot 的工具；" if all(gap.bot_tool for gap in fresh) else ""
        # 最近一次看到還少之後可能一直沒有新的對話：照實寫多久前看到，不說成「剛才」
        parts.append(f"Hermes 對話少了 {'、'.join(gap.label for gap in fresh)}"
                     f"（最近一次是 {_ago(time.time() - max(gap.seen for gap in fresh))}的請求）：{why}"
                     f"連著少超過 {_TOOL_GAP_WATCH_S // 60} 分鐘才標黃")
    return bool(lasting), "；".join(parts)


def claude_api_status(bot) -> Status:
    """金鑰、總開關、上次成功與上次錯誤（轉送端點記的）、對話工作少了的工具、最近一次重測；不打網路（重測才連，不花錢）。"""
    return _api_status("claude_api", "Claude", llm_service.claude_status(), switches.current().claude_mode)


def openai_api_status(bot) -> Status:
    return _api_status("openai_api", "OpenAI", llm_service.openai_status(), switches.current().openai_mode)


def _api_status(kind: str, name: str, state: dict, mode: str) -> Status:
    if not state["keys"]:
        return Status("ok", f"沒設金鑰：不用 {name}（總開關 {mode}）")
    keys = "、".join(state["keys"])
    if state.get("error_kind") and state.get("error_at", 0) > state.get("ok_at", 0):
        level = "alert" if state.get("alert") else "watch"
        text = f"上次請求失敗（{state['error_kind']}，{_ago(time.time() - state['error_at'])}）"
    elif state.get("ok_at"):
        level, text = "ok", f"上次請求成功 {_ago(time.time() - state['ok_at'])}"
    else:
        level, text = "ok", "啟動後還沒有請求"
    gap_watch, gaps = _tool_gap_note()
    if gap_watch and level == "ok":
        level = "watch"
    if gaps:
        text = f"{text}；{gaps}"
    if _probe_level(kind) == "alert":
        level = "alert"
    elif level == "ok" and _probe_level(kind) == "watch":
        level = "watch"
    return Status(level, f"{text}；金鑰：{keys}；總開關 {mode}。{probe_note(kind)}"[:700])


async def claude_api_retest(bot, key: str) -> RetestResult:
    """真的會用到的那條路各連一次、都不花錢：兩把工作區金鑰列 Anthropic 的模型（轉送端點那份連線與金鑰）、
    bot 用對話金鑰列 Hermes 對話 profile 的模型。"""
    return await _api_retest("claude", key)


async def openai_api_retest(bot, key: str) -> RetestResult:
    return await _api_retest("openai", key)


async def _api_retest(provider: str, key: str) -> RetestResult:
    settings = HermesSettings()
    relay = ClaudeRelay(settings)
    if provider == "openai":
        name, state = "OpenAI", llm_service.openai_status()
    else:
        name, state = "Anthropic", llm_service.claude_status()
    pending: list[str] = []
    api_ok, api_text = await relay.probe_keys(provider, refresh=True, pending=pending)
    chat_ok, chat_text = await HermesJobs(settings).probe_chat(required=bool(state["keys"]))
    ok = api_ok and chat_ok
    # 新版待驗收時舊版仍可用，不能顯示 API 斷線，也不能把待驗收的提醒解除。
    issue = model_updates.pricing_problem(provider)
    if issue:
        api_text += f"；{issue}，請到模型更新重新核價"
    level = "alert" if not ok else "watch" if pending or issue else "ok"
    status = _remember(f"{provider}_api", Status(level, f"{name}：{api_text}；Hermes 對話：{chat_text}"))
    if ok and (pending or issue) and key == "catalog":
        return RetestResult(False, status.text, untested=True)
    return RetestResult(ok, status.text)


#: 轉送端點的警報裡，下一件交辦研究或夜間的請求沒問題時會自己解除的那幾把
_RELAY_SELF_CLEARING = ("default_tool_search", "default_tools")


def claude_relay_status(bot) -> Status:
    """做檔的開關、乾爹串與 /askai 高階各自正在做幾張（記憶體裡的數）、/askai 高階給不給做檔工具（開放的格式，或擋在
    哪一道；跟建工具的指令層同一份 `document_offer`）；轉送端點與做檔的警報由 `owner_alerts.status_of` 蓋上去。
    只讀熱讀的本機檔，不打網路。"""
    current = switches.current()
    orders = claude_documents.get_document_orders()
    making = f"乾爹串 {orders.busy('sponsor_chat')} 張、/askai 高階 {orders.busy('askai_premium')} 張"
    try:
        cfg = claude_documents.document_settings()
    except RuntimeError:   # 設定檔讀不到：照實寫出來；其他錯是程式的錯，照樣往外丟，面板把這一項標黃
        cfg = None
    # /askai 高階是給乾爹的功能（群主那列沒寫時也照乾爹），看乾爹那列
    offer = claude_documents.document_offer("askai_premium", tool_access.allowed_tools("askai_premium", "sponsor"),
                                            cfg=cfg, switch=current)
    askai = claude_documents.format_labels(offer.formats) if offer.formats else offer.closed
    return Status("ok", f"做檔開關 {current.claude_document_mode}；正在做：{making}；/askai 高階做檔：{askai}")


async def claude_relay_retest(bot, key: str) -> RetestResult:
    """做檔的三把各自重查：設定（跟開單前同一份檢查）、用量帳（讀一次今天的額度）、做檔單的表（讀一次還沒收完的單）。
    轉送端點那幾把要等 Hermes 再送請求才看得出來，沒辦法主動測：預設 profile 的兩把下一件請求沒問題時自己解除；工作標頭
    算不出來的那三種提醒每次啟動只發一次，按了就解除、照實講不會再通知；其他的按了就解除，再發生會再通知。"""
    orders = claude_documents.get_document_orders()
    if key in ("doc_setup", "*"):
        problems = orders.setup_problems(claude_documents.document_settings())
        return RetestResult(not problems, "；".join(problems) or "做檔的設定齊了")
    if key == "doc_ledger":
        try:
            await claude_usage.get_ledger().abudget_today()
        except claude_usage.LedgerError as exc:
            return RetestResult(False, f"用量帳讀不到：{exc}")
        return RetestResult(True, "用量帳讀得到")
    if key == "doc_store":
        try:
            await asyncio.to_thread(orders.store.unfinished)
        except claude_documents.DocumentStoreError as exc:
            return RetestResult(False, f"做檔單的表讀不到：{exc}")
        return RetestResult(True, "做檔單的表讀得到")
    if key in _RELAY_SELF_CLEARING:
        return RetestResult(False, "要等 Hermes 再送請求才看得出來：下一件交辦研究或夜間的請求沒問題時自動解除",
                            untested=True)
    if key in llm_proxy.HEADER_NOTICES:
        return RetestResult(True, "知道了。這個提醒 bot 每次啟動只發一次；工作照常用題目內容認")
    return RetestResult(True, "要等 Hermes 再送請求才看得出來，沒辦法主動測：先解除，再發生會再通知")


def _budget_line(ledger) -> tuple[str, str]:
    """最近一次結算或重測算到的這期總額已用與今天的額度（不查資料庫）：用到第一個提醒門檻黃、用完紅（門檻照設定檔）。
    夜間今天能花多少每天都變，只列出來、不算燈號。"""
    ratios = ledger.budget_config().notice_ratios
    level, parts = "ok", []
    if "pool" in ledger.last_used:
        used, limit = ledger.last_used["pool"]
        ratio = used / limit if limit else 0.0
        if ratio >= 1.0:
            level = "alert"
        elif ratio >= (ratios[0] if ratios else 1.0):
            level = "watch"
        parts.append(f"Claude 這期總額 ${used:.2f}／${limit:g}")
    if "openai_pool" in ledger.last_used:
        used, limit = ledger.last_used["openai_pool"]
        if used >= limit:
            level = "alert"
        elif level == "ok" and any(used >= threshold * limit for threshold in ledger.budget_config(provider="openai").notice_ratios):
            level = "watch"
        parts.append(f"OpenAI 這期總額 ${used:.2f}／${limit:g}")
    today = ledger.last_budget
    if today is not None:
        parts.append(f"Claude 今天夜間還能花 ${today.nightly_usd:.2f}、替乾爹留 ${today.sponsor_reserve_usd:.2f}、"
                     f"還能用 {today.days_left} 天")
    return level, "；".join(parts)


#: 結算日沒設時那一項的第一句（請群主去主控台設）
NO_BILLING_DAY = "結算日還沒設（帳先照每月 1 號算）：到主控台「線上模型用量」按「設定結算日（Claude）」，設成附送額度的帳單日"


def _with_billing_day(level: str, text: str) -> tuple[str, str]:
    """結算日沒設：至少黃、第一句請群主去設。"""
    if claude_usage.billing_day_set():
        return level, text
    return ("alert" if level == "alert" else "watch"), f"{NO_BILLING_DAY}。{text}"


def claude_budget_status(bot) -> Status:
    """最近一次結算或重測算到的這期總額與今天的額度（不查資料庫）；結算日沒設時至少黃。"""
    level, line = _budget_line(claude_usage.get_ledger())
    return Status(*_with_billing_day(level, (line or "啟動後還沒算過（按重測查一次）") + "。" + probe_note("claude_budget")))


async def claude_budget_retest(bot, key: str) -> RetestResult:
    ledger = claude_usage.get_ledger()
    periods = []
    try:
        summaries = {"Claude": await ledger.asummary()}
        if llm_service.openai_status()["keys"]:
            summaries["OpenAI"] = await ledger.asummary(provider="openai")
    except claude_usage.LedgerError as exc:
        status = _remember("claude_budget", Status("alert", f"用量帳讀不到：{exc}"))
        return RetestResult(False, status.text)
    for name, summary in summaries.items():
        if summary.period_known:
            periods.append(f"{name} {summary.period_start:%m/%d} 起，{summary.period_end:%m/%d} 重算")
        else:
            periods.append(f"{name} 尚未設定結算日")
    level, line = _budget_line(ledger)
    status = _remember("claude_budget", Status(*_with_billing_day(level, "。".join([*periods, line]))))
    # 結算日還沒設就不算好：「結算日沒設」那則通知要設了才解除
    return RetestResult(level != "alert" and claude_usage.billing_day_set(), status.text)


# ---------- 夜間資料庫 ----------

#: 執行紀錄的狀態 → 面板上的字
_RUN_WORD = {"running": "跑中", "done": "完成", "failed": "失敗"}
_RUN_KIND = {"morning": "早上", "evening": "晚上", "local": "本地補寫"}
#: 一輪標著跑中超過這麼久就當中途停掉了（行程重啟不會回頭補記結束）
_RUN_STUCK_S = 2 * 3600
_SENSE_WORD = (("trusted", "可信"), ("pending", "待確認"), ("reverted", "退回"), ("retired", "退役"))


def _outcome_note(level: str) -> tuple[str, list[str]]:
    """這個行程裡早晚與本地補寫各自最近一輪（記憶體，不查資料庫）：失敗的紅、錢用到上限還留下詞的黃。"""
    notes = []
    for kind in ("evening", "morning", "local"):
        outcome = ambient_knowledge.last_outcomes().get(kind)
        if outcome is None or outcome.status == "skipped":
            continue
        when = outcome.at.astimezone(APP_TZ)
        if outcome.status == "failed":
            level = "alert"
            notes.append(f"{_RUN_KIND[kind]}那輪 {when:%m/%d %H:%M} 失敗（{outcome.failure}）：{outcome.note}")
        elif outcome.failure == "money" and outcome.left_over:
            level = "watch" if level == "ok" else level
            notes.append(f"{_RUN_KIND[kind]}那輪 {when:%m/%d %H:%M} 錢用到上限，留下 {outcome.left_over} 個詞")
        else:
            notes.append(f"{_RUN_KIND[kind]}那輪 {when:%m/%d %H:%M} 做完 ${outcome.usd:.2f}")
    return level, notes


def ambient_status(bot) -> Status:
    """插話的生成最近成不成功：連續失敗到通知門檻是紅（警報那邊標），還沒到門檻的失敗先標黃；只讀這個行程記的現況。
    插話沒在運作（功能關著、沒設模型、沒綁頻道）照實寫、標綠：那是設定，頻道與開關在「設定」那一項。
    開關暫停標黃：暫停是騰顯示卡的臨時做法，忘了開回來被 @ 也不回。"""
    off = ambient_reply.not_running()
    if off == ambient_reply.PAUSED:
        return Status("watch", f"{off}：被 @ 也不回；騰完顯示卡記得改回 on")
    if off is not None:
        return Status("ok", f"插話沒在運作（{off}），沒有生成可看")
    streak, reason, seconds = ambient_reply.failure_status()
    if not streak or reason is None or seconds is None:
        return Status("ok", "生成正常（這次啟動以來沒有連續失敗）")
    return Status("watch", f"最近連續 {streak} 輪生成失敗（{reason}，{_ago(seconds)}）；她這幾輪該開口沒開口，"
                           "按重測會照插話的設定送一題短的")


async def ambient_retest(bot, key: str) -> RetestResult:
    return await ambient_reply.probe_generation()


def knowledge_status(bot) -> Status:
    """白天比對開不開、手上的發布清單幾個詞、多久前讀的、上次讀失敗沒有，加上這個行程裡早晚兩輪的結果；不查資料庫
    （重啟後的上一輪與各狀態數量看重測）。讀失敗時白天沿用舊清單、自己會再讀，所以是黃；上一輪失敗不用按重測就是紅。"""
    state = ambient_knowledge.snapshot()
    level = "ok"
    if ambient_knowledge.switched_off():
        text = "開關都關著（knowledge_inject_mode、knowledge_mode）"
    elif switches.current().knowledge_inject_mode != "on":
        text = f"白天比對關著；收集與查證 {switches.current().knowledge_mode}"
    elif state.error is not None:
        level = "watch"
        kept = (f"沿用 {_ago(time.monotonic() - state.loaded_at)}讀到的 {state.count} 個詞" if state.loaded_at is not None
                else "啟動後一次都沒讀到，白天比對沒有東西可帶")
        text = f"發布清單 {_ago(time.monotonic() - state.error_at)}讀不到（{state.error}）；{kept}"
    elif state.loaded_at is None:
        text = "白天比對開著，啟動後還沒比對過"
    else:
        text = f"白天比對開著；發布清單 {state.count} 個詞（{_ago(time.monotonic() - state.loaded_at)}讀的）"
    if switches.current().knowledge_inject_mode == "on":
        text += f"；收集與查證 {switches.current().knowledge_mode}"
    if not ambient_knowledge.switched_off():
        level, notes = _outcome_note(level)
        if notes:
            text += "；" + "；".join(notes)
    probed = _probe_level("knowledge")
    if probed == "alert" or (probed == "watch" and level == "ok"):
        level = probed
    return Status(level, f"{text}。{probe_note('knowledge')}"[:700])


def _week_line(runs: list[dict[str, Any]]) -> str:
    """近 7 晚：每晚（早上加晚上）平均花多少、晚上那輪碰到上限還留下詞的有幾晚。花費只給人看，擋錢照用量帳。"""
    nights: dict[Any, float] = {}
    capped = 0
    for run in runs:
        day = run["started_at"].astimezone(APP_TZ).date()
        nights[day] = nights.get(day, 0.0) + float(run.get("usd") or 0.0)
        detail = run.get("detail") or {}
        if run.get("kind") == "evening" and detail.get("failure") == "money" and detail.get("left_over"):
            capped += 1
    if not nights:
        return ""
    average = sum(nights.values()) / len(nights)
    return f"近 {len(nights)} 晚平均 ${average:.2f}" + (f"、{capped} 晚錢用到上限還留下詞" if capped else "")


async def knowledge_retest(bot, key: str) -> RetestResult:
    """讀早上、晚上、本地補寫各自最近一輪與各狀態的詞義數；上一輪失敗或讀不到就紅、跑中太久黃；照跑不寫的標出第幾晚，
    另一行近 7 晚的平均花費。開關都關著不讀（不為了關著的功能建表）。"""
    if ambient_knowledge.switched_off():
        status = _remember("knowledge", Status("ok", "開關都關著，不用測"))
        return RetestResult(True, status.text)
    store = KnowledgeStore()
    try:
        latest = await asyncio.to_thread(store.last_runs)
        counts = await asyncio.to_thread(store.sense_counts)
        dry_nights = await asyncio.to_thread(ambient_knowledge.dry_run_nights, store)
        week = await asyncio.to_thread(store.runs_since, datetime.now(APP_TZ) - timedelta(days=7),
                                       kinds=("evening", "morning"), detail=True)
    except KnowledgeStoreError as exc:
        status = _remember("knowledge", Status("alert", f"夜間資料庫讀不到：{exc}"[:300]))
        return RetestResult(False, status.text)
    tally = "、".join(f"{word} {counts.get(key_, 0)}" for key_, word in _SENSE_WORD)
    levels, runs = [], []
    for kind in ("evening", "morning", "local"):   # 各看最近一輪：早上那輪不蓋掉晚上的失敗
        last = latest.get(kind)
        if last is None:
            continue
        started = last["started_at"].astimezone(APP_TZ)
        stuck = last["status"] == "running" and (datetime.now(APP_TZ) - started).total_seconds() > _RUN_STUCK_S
        levels.append("alert" if last["status"] == "failed" else "watch" if stuck else "ok")
        word = "跑中太久，可能中途停掉了" if stuck else _RUN_WORD.get(last["status"], last["status"])
        mode = ("照跑不寫、" if kind != "evening" else f"照跑不寫（做完 {dry_nights} 晚）、") if last.get("mode") == "dry_run" else ""
        runs.append(f"{_RUN_KIND.get(kind, kind)} {started:%m/%d %H:%M} {mode}{word}："
                    f"候選 {last['candidates']}、查證 {last['checked']}、寫入 {last['written']}、${last['usd']:.2f}"
                    + (f"（{last['note']}）" if last["note"] else ""))
    level = "alert" if "alert" in levels else "watch" if "watch" in levels else "ok"
    run = "；".join(runs) if runs else "還沒跑過"
    spend = _week_line(week)
    status = _remember("knowledge", Status(level, (f"上一輪 {run}；詞義 {tally}" + (f"；{spend}" if spend else ""))[:700]))
    return RetestResult(level != "alert", status.text)


# ---------- 備份 ----------

def _backup_time(value: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(value).astimezone(APP_TZ) if value else None
    except (TypeError, ValueError):
        return None


def _backup_size(size: Any) -> str:
    if not isinstance(size, (int, float)) or size <= 0:
        return "大小不明"
    return f"{size / 1024 ** 3:.1f} GB" if size >= 1024 ** 3 else f"{size / 1024 ** 2:.0f} MB"


def _backup_state() -> tuple[Optional[dict], Optional[Status]]:
    """讀狀態檔：(內容, None)，或讀不到時 (None, 要顯示的狀態)。"""
    try:
        with open(BACKUP_STATUS_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        return None, Status("watch", "還沒有備份紀錄：主機上還沒跑過備份")
    except (OSError, ValueError) as exc:
        return None, Status("alert", f"備份狀態檔讀不到（{type(exc).__name__}），看不出備份有沒有成功")
    if not isinstance(state, dict):
        return None, Status("alert", "備份狀態檔的內容不對，看不出備份有沒有成功")
    return state, None


def backup_status(bot) -> Status:
    """讀主機上的備份腳本寫的狀態檔（不跑備份、不連資料庫）：30 小時內成功過＝綠；最後一次失敗之後還沒成功、
    或超過 30 小時沒有成功的＝紅；沒有檔（還沒跑過）＝黃。"""
    state, problem = _backup_state()
    if problem is not None:
        return problem
    success = _backup_time(state.get("last_success_at"))
    finished = _backup_time(state.get("finished_at"))
    last_ok = (f"上次成功 {state.get('last_success_date')}（{success:%m-%d %H:%M} 做完，"
               f"{_backup_size(state.get('last_success_size_bytes'))}）" if success else "還沒有成功過")
    if state.get("ok") is not True and (success is None or finished is None or finished > success):
        when = f"{finished:%m-%d %H:%M} " if finished else ""
        return Status("alert", f"{when}那輪失敗：{state.get('error') or '沒寫原因'}；{last_ok}。主機上看 logs/backup.log"[:700])
    if success is None:
        return Status("alert", "狀態檔沒有上次成功的時間，看不出備份有沒有成功")
    age = time.time() - success.timestamp()
    if age > _BACKUP_STALE_S:
        return Status("alert", f"超過 {int(age // 3600)} 小時沒有成功的備份；{last_ok}")
    return Status("ok", last_ok)


async def backup_retest(bot, key: str) -> RetestResult:
    """重讀一次狀態檔（不在這裡跑備份：備份在主機上跑，容器裡碰不到）。狀態檔還是發警報時那一輪，就是主機還沒重跑：
    回「沒測到」並附重跑的指令，不說成「還是壞」。"""
    status = backup_status(bot)
    if status.level == "alert" and _backup_alerted_round is not None:
        state, _ = _backup_state()
        if state is not None and state.get("finished_at") == _backup_alerted_round:
            return RetestResult(False, f"還沒有新的一輪備份，狀態檔還是發警報時那輪：在主機上跑一次 {BACKUP_RERUN}，"
                                       "跑完再按", untested=True)
    return RetestResult(status.level != "alert", status.text)


async def check_backup() -> None:
    """看一次備份狀態檔：紅了私訊群主一次（警報還在就不再送，不跟一小時重送）、回到綠就解除並補一行恢復；
    黃（還沒有檔）不發也不解除。警報只記在記憶體，bot 重啟後還是紅會再私訊一次。"""
    global _backup_alerted_round
    status = backup_status(None)
    raised = any(a.kind == BACKUP_ALERT_KIND and a.key == BACKUP_ALERT_KEY for a in owner_alerts.active())
    if status.level == "alert" and not raised:
        state, _ = _backup_state()
        _backup_alerted_round = state.get("finished_at") if state else None
        owner_alerts.emit(BACKUP_ALERT_KIND, BACKUP_ALERT_KEY,
                          f"💾 每日備份有狀況：{status.text}。修好之後在主機上重跑一次 {BACKUP_RERUN}，再按「重新偵測」。")
    elif status.level == "ok" and raised:
        owner_alerts.inform(BACKUP_ALERT_KIND, BACKUP_ALERT_KEY, f"💾 每日備份恢復正常：{status.text}")


# ---------- 別人的伺服器 ----------

#: 別人的伺服器那一項每種處置最多列幾個名字（完整清單在主控台的「別人的伺服器」）
_FOREIGN_NAMES = 10


def _guild_names(entries) -> str:
    """名稱是對方取的：markdown 符號先跳脫，不然面板上會畫成連結、暴雷或粗體。"""
    names = "、".join(f"{discord.utils.escape_markdown(entry.name)}（{entry.guild_id}）" for entry in entries[:_FOREIGN_NAMES])
    return names + (f" 等 {len(entries)} 個" if len(entries) > _FOREIGN_NAMES else "")


async def foreign_guilds_status(bot) -> Status:
    """bot 所在、不是群主擁有的伺服器（`OwnerAlertCommands.foreign_guilds`，只讀快取與處置紀錄）：有還沒決定的黃、
    都留著或一個都沒有綠；說明列名稱與處置，看詳細就看得到。"""
    cog = bot.get_cog("OwnerAlertCommands") if hasattr(bot, "get_cog") else None
    if cog is None:
        return Status("watch", "找不到通知元件（OwnerAlertCommands 沒有載入），看不出來；請看 log")
    entries = await cog.foreign_guilds()
    if not entries:
        return Status("ok", "沒有：機器人只在群主自己的伺服器裡")
    pending = [entry for entry in entries if not entry.kept]
    kept = [entry for entry in entries if entry.kept]
    parts = []
    if pending:
        parts.append(f"還沒決定 {len(pending)} 個：{_guild_names(pending)}")
    if kept:
        parts.append(f"留著 {len(kept)} 個：{_guild_names(kept)}")
    text = "；".join(parts) + "。在那邊一樣不提供服務；要留著或退出到主控台的「別人的伺服器」"
    return Status("watch" if pending else "ok", text[:700])


# ---------- ⑩ 設定 ----------

async def settings_status(bot) -> Status:
    problems: list[str] = []
    watch: list[str] = []
    notes: list[str] = []
    try:
        owner = bot_owner_id()
    except ValueError:
        owner = 0
    if not owner:
        problems.append("OWNER_ID 沒設：通知送不出去、主控台沒人能用")
    try:
        config = ChannelConfig.load_config(caller="admin_status")
    except Exception as exc:  # 邊界：設定檔壞掉正是這一項要報的事
        problems.append(f"config.json 讀不到：{type(exc).__name__}")
        config = {}
    failed = list(getattr(bot, "failed_extensions", []) or [])
    if failed:
        problems.append(f"指令模組載不起來：{'、'.join(m.rsplit('.', 1)[-1] for m in failed)}")
    access = tool_access.table_problem()
    if access is not None:
        (problems if access.denies_all else watch).append(access.text)
    server = getattr(bot, "_notify_server", None)
    if server is None:
        problems.append("通知伺服器沒起來")
    elif not getattr(server, "model_endpoint_enabled", False):
        notes.append("模型端點關（沒設 HERMES_API_KEY）")
    enabled, dry_run = event_scheduler.schedule_flags(config)
    if not enabled:
        watch.append("活動排程關著（event_schedule_enabled=false）")
    elif dry_run:
        watch.append("活動排程 dry_run：只記 log、不建活動（首批保險，刻意關著）")
    else:
        notes.append("活動排程會建活動")
    other_games = other_games_problem()
    if other_games:
        watch.append(f"別款遊戲名單讀不到（{other_games}）：沿用上次讀到的內容，沒有就全交給模型判")
    ambient = channel_registry.get_setting("AI 插話頻道")
    if ambient is not None and not await channel_registry.bound_channel_id(ambient):
        watch.append("AI 插話頻道沒綁：插話整個靜默")
    unbound = []
    for setting in channel_registry.display_order():
        if setting.config_key and not await channel_registry.bound_channel_id(setting):
            unbound.append(setting.label)
    if unbound:
        notes.append(f"沒綁的頻道：{'、'.join(unbound)}")
    current = switches.current()
    notes.append(f"開關：telegram_filter {current.telegram_filter_mode}、ambient_search {current.ambient_search_mode}、"
                 f"intel {current.askai_intel_search_mode}、web {current.askai_web_search_mode}")
    level = "alert" if problems else "watch" if watch else "ok"
    text = "；".join(problems + watch + notes)
    return Status(level, text[:700] or "OWNER_ID 已設、設定檔讀得到")


async def settings_retest(bot, key: str) -> RetestResult:
    status = await settings_status(bot)
    return RetestResult(status.level != "alert", status.text)


# ---------- 登記 ----------

def register_kinds(bot) -> None:
    """登記模型後端以外的十七項；狀態函式與重測都綁在這個 bot 上（別人的伺服器只有狀態，沒有重測）。"""
    def bind(fn: Callable[..., Any]):
        def status_fn():
            return fn(bot)
        return status_fn

    def bind_retest(fn: Callable[[Any, str], Awaitable[RetestResult]]):
        async def retest_fn(key: str) -> RetestResult:
            return await fn(bot, key)
        return retest_fn

    owner_alerts.register("discord_perm", title="Discord 權限", status=bind(discord_perm_status), retest=bind_retest(discord_perm_retest))
    owner_alerts.register("scraper", title="scraper（爬蟲容器）", status=bind(scraper_status), retest=bind_retest(scraper_retest))
    owner_alerts.register(WEB_ALERT_KIND, title="網路搜尋（SearXNG）", status=bind(web_search_status), retest=bind_retest(web_search_retest))
    owner_alerts.register("gpu_lock", title="顯示卡閘門", status=bind(gpu_lock_status), retest=bind_retest(gpu_lock_retest))
    owner_alerts.register("pgvector", title="資料庫（pgvector）", status=bind(pgvector_status), retest=bind_retest(pgvector_retest))
    owner_alerts.register("telegram_scraper", title="telegram-scraper", status=bind(telegram_status), retest=bind_retest(telegram_retest))
    owner_alerts.register(link_fix.ALERT_KIND, title="X 貼文查詢", status=bind(tweet_lookup_status),
                          retest=bind_retest(tweet_lookup_retest))
    owner_alerts.register("intel", title="情報搜尋（search-mcp）", status=bind(intel_status), retest=bind_retest(intel_retest))
    owner_alerts.register(image_reader.ALERT_KIND, title="讀圖（讀字模型）", status=bind(image_read_status),
                          retest=bind_retest(image_read_retest))
    owner_alerts.register("claude_api", title="Claude API", status=bind(claude_api_status), retest=bind_retest(claude_api_retest))
    owner_alerts.register(claude_documents.ALERT_KIND, title="Claude 轉送與做檔", status=bind(claude_relay_status),
                          retest=bind_retest(claude_relay_retest))
    owner_alerts.register("openai_api", title="OpenAI API", status=bind(openai_api_status), retest=bind_retest(openai_api_retest))
    owner_alerts.register("claude_budget", title="線上模型預算", status=bind(claude_budget_status),
                          retest=bind_retest(claude_budget_retest))
    owner_alerts.register(ambient_reply.ALERT_KIND, title="AI 插話", status=bind(ambient_status),
                          retest=bind_retest(ambient_retest))
    owner_alerts.register("knowledge", title="夜間資料庫", status=bind(knowledge_status), retest=bind_retest(knowledge_retest))
    owner_alerts.register(BACKUP_ALERT_KIND, title="備份", status=bind(backup_status), retest=bind_retest(backup_retest))
    owner_alerts.register("foreign_guilds", title="別人的伺服器", status=bind(foreign_guilds_status))
    owner_alerts.register("settings", title="設定", status=bind(settings_status), retest=bind_retest(settings_retest))


# ---------- 面板 ----------

def _ordered_kinds() -> list[owner_alerts.KindSpec]:
    specs = {spec.kind: spec for spec in owner_alerts.kinds()}
    ordered = [specs.pop(kind) for kind in KIND_ORDER if kind in specs]
    return ordered + list(specs.values())


async def collect() -> list[tuple[owner_alerts.KindSpec, Status, str]]:
    """每一項的 (登記, 燈號, 重測用的 key)：有警報的 key 用最早那把，沒有就 `*`。"""
    alerts = owner_alerts.active()
    rows = []
    for spec in _ordered_kinds():
        status = await owner_alerts.status_of(spec.kind)
        mine = [a for a in alerts if a.kind == spec.kind]
        rows.append((spec, status, mine[0].key if mine else "*"))
    return rows


def _retest_label(level: str) -> str:
    return {"alert": "重測", "watch": "現在試", "ok": "再測"}[level]


async def render_status(*, expanded: bool = False, headline: str = "") -> discord.ui.LayoutView:
    """面板：標題與統計、每一項一段加右邊一顆重測（正常的收成一行，可展開）、底部說明、一排按鈕。"""
    rows = await collect()
    counts = {level: sum(1 for _, s, _ in rows if s.level == level) for level in ("alert", "watch", "ok")}
    worst = "alert" if counts["alert"] else "watch" if counts["watch"] else "ok"
    colour = {"alert": discord.Color.red(), "watch": discord.Color.gold(), "ok": discord.Color.green()}[worst]

    box = discord.ui.Container(accent_colour=colour)
    summary = f"{counts['alert']} 項要你處理、{counts['watch']} 項觀察中、{counts['ok']} 項正常"
    title = f"## 機器人狀態\n-# {_stamp()} 更新 · {summary}" + (f"\n{headline[:500]}" if headline else "")
    footer = "-# 紅＝要你處理、黃＝觀察中、綠＝正常。按右邊的按鈕會重測那一項，結果直接改在這則訊息上。"
    box.add_item(discord.ui.TextDisplay(title))
    box.add_item(discord.ui.Separator())
    shown = [(spec, status, key) for spec, status, key in rows if expanded or status.level != "ok"]
    hidden = [(spec, status, key) for spec, status, key in rows if not expanded and status.level == "ok"]
    # 元件預算：容器 1＋標題 1＋分隔 2＋頁尾 1＋兩排按鈕 2＋最多 7 顆＝14，收合那列 3，每一項（Section＋文字＋按鈕）3
    fixed = 14 + (3 if hidden else 0)

    def cost(plain: set) -> int:
        return fixed + sum(1 if spec.kind in plain else 3 for spec, _, _ in shown)

    # 每項都帶重測按鈕放不下時，正常的那幾項（從後面起）改成只有一行字，按鈕留給要處理、觀察中的；
    # 正常的照樣可以按「全部重測」
    plain: set = set()
    for spec, status, _ in reversed(shown):
        if cost(plain) <= 40:
            break
        if status.level == "ok":
            plain.add(spec.kind)
    if cost(plain) > 40:
        # 要處理的多到還是放不下：後面的收成一行「放不下，按看詳細」
        plain = set()
        room = max(1, (40 - fixed) // 3)
        rest, shown = shown[room - 1:], shown[:room - 1]
    else:
        rest = []
    # 文字預算：整則 4000，扣掉標題、頁尾、收合那行，剩下的平分給每一列（完整文字在「看詳細」）
    collapsed_line = f"🟢 正常 {len(hidden)} 項：{' · '.join(spec.title for spec, _, _ in hidden)}" if hidden else ""
    rest_line = ("-# 還有 " + "、".join(f"{_ICON[s.level]}{spec.title}" for spec, s, _ in rest) + "：放不下，按「看詳細」") if rest else ""
    per_row = max(_ROW_MIN_CHARS, (_TEXT_BUDGET - len(title) - len(footer) - len(collapsed_line) - len(rest_line)) // max(1, len(shown)))
    for spec, status, key in shown:
        head = f"{_ICON[status.level]} **{spec.title}**\n-# {_LEVEL_WORD[status.level]}："
        body = status.text or "—"
        if len(head) + len(body) > per_row:
            body = body[:max(10, per_row - len(head) - 8)] + "…（看詳細）"
        text = head + body
        if spec.retest is not None and spec.kind not in plain:
            box.add_item(discord.ui.Section(discord.ui.TextDisplay(text),
                                            accessory=PanelRetestButton(spec.kind, key, expanded, label=_retest_label(status.level))))
        else:
            box.add_item(discord.ui.TextDisplay(text))
    if rest_line:
        box.add_item(discord.ui.TextDisplay(rest_line))
    if hidden:
        box.add_item(discord.ui.Section(discord.ui.TextDisplay(collapsed_line), accessory=StatusButton("expand", label="展開")))
    if not rows:
        box.add_item(discord.ui.TextDisplay("（還沒有登記任何狀況）"))
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay(footer))

    # 「展開」只在收合那一列右邊（同一則訊息的 custom_id 不能重複，Discord 會整則退件）；展開中底排才多一顆「收合」
    top_row: list[discord.ui.Item] = [
        StatusButton("all", expanded, label="全部重測", style=discord.ButtonStyle.success),
        StatusButton("refresh", expanded, label="重新整理"),
    ]
    if expanded:
        top_row.append(StatusButton("collapse", False, label="收合"))
    return screen_view(box, top_row, [
        StatusButton("details", expanded, label="看詳細"),
        StatusButton("maintenance", expanded, label="跑今天的 04:00 維護"),
        ConsoleButton("models", label="模型"),
        back_button(),
    ])


def _details_pages(rows: list[tuple[owner_alerts.KindSpec, Status, str]]) -> list[str]:
    """看詳細的內容切成幾頁：每一項的完整說明、還沒解除的警報、最近的探測；一行不切、滿了就換頁。"""
    lines = []
    for spec, status, _ in rows:
        lines.append(f"{_ICON[status.level]} **{spec.title}**：{status.text or '—'}")
    alerts = owner_alerts.active()
    if alerts:
        lines += ["", "**還沒解除的警報**"]
        lines += [f"- {owner_alerts.title(a.kind)}／{a.key}：{a.text[:300]}（{_stamp(a.at)} 起）" for a in alerts]
    if _LAST_PROBE:
        lines += ["", "**最近的探測**"]
        lines += [f"- {owner_alerts.title(kind)}：{_stamp(at)} {status.text[:200]}" for kind, (at, status) in _LAST_PROBE.items()]
    pages: list[list[str]] = [[]]
    for line in lines:
        line = line[:_DETAILS_PAGE_CHARS]
        if pages[-1] and sum(len(x) + 1 for x in pages[-1]) + len(line) > _DETAILS_PAGE_CHARS:
            pages.append([])
        pages[-1].append(line)
    return ["\n".join(page) or "（還沒有登記任何狀況）" for page in pages]


async def render_details(*, expanded: bool = False, page: int = 0) -> discord.ui.LayoutView:
    """看詳細：一頁一頁翻（超過一頁才有上一頁／下一頁，頁碼夾回合法範圍），回上一層回到面板。"""
    pages = _details_pages(await collect())
    page = min(max(0, int(page)), len(pages) - 1)
    box = discord.ui.Container(accent_colour=discord.Color.blurple())
    box.add_item(discord.ui.TextDisplay(f"## 機器人狀態詳細\n-# {_stamp()} · 第 {page + 1}／{len(pages)} 頁"))
    box.add_item(discord.ui.Separator())
    box.add_item(discord.ui.TextDisplay(pages[page]))
    buttons: list[discord.ui.Item] = []
    if len(pages) > 1:
        buttons.append(StatusButton("details", expanded, max(page - 1, 0), label="◀ 上一頁", disabled=page <= 0))
        buttons.append(StatusButton("details", expanded, min(page + 1, len(pages) - 1), label="下一頁 ▶",
                                    disabled=page >= len(pages) - 1))
    buttons.append(StatusButton("refresh", expanded, label="↩️ 回上一層"))
    return screen_view(box, buttons)


def render_maintenance(*, expanded: bool = False) -> discord.ui.LayoutView:
    """「跑今天的 04:00 維護」要先確認：它會佔模型一段時間。"""
    now = datetime.now(APP_TZ)
    note = ("現在過了 07:00：persona agent 那步會跳過，只做表情字典、招牌梗衰減、發布精簡版（幾秒到一分鐘）。"
            if now.hour >= 7 else "現在在 07:00 前：四步都會跑，persona agent 會佔模型到 07:00 為止。")
    box = discord.ui.Container(accent_colour=discord.Color.gold())
    box.add_item(discord.ui.TextDisplay(f"## 補跑今天的 04:00 維護\n{note}\n\n要現在跑嗎？做完會私訊你一行。"))
    return screen_view(box, [
        StatusButton("go", expanded, label="確定跑", style=discord.ButtonStyle.danger),
        StatusButton("refresh", expanded, label="取消"),
    ])


async def run_maintenance(interaction: discord.Interaction, guild: discord.Guild, *, expanded: bool = False) -> None:
    """確認後開始跑（背景），面板最上面寫一行；已經有一輪在跑就只講這件事。"""
    from llm.persona import daily_maintenance
    if daily_maintenance.is_running():
        await edit_screen(interaction, view=await render_status(expanded=expanded, headline="⚠️ 已經有一輪維護在跑，等它做完。"))
        return

    async def run_and_tell() -> None:
        ran = await daily_maintenance.run_once(guild)
        owner_alerts.inform("maintenance", "manual",
                            f"🧹 {_stamp()} 手動維護{'做完了' if ran else '沒跑（已有一輪在跑）'}；過了 07:00 的話 persona agent 那步不會跑，其餘三步照做。")

    spawn(run_and_tell(), name="手動每日維護")
    await edit_screen(interaction, view=await render_status(expanded=expanded, headline=f"⏳ {_stamp()} 開始跑維護，做完會私訊你一行。"))


async def _guarded(interaction: discord.Interaction, label: str, run: Callable[[], Awaitable[None]], *, expanded: bool) -> None:
    """面板上一次操作的外殼：先驗群主，做壞了換成只剩「重新整理」「回主控台」的畫面並標錯誤（救援畫面不算狀態，不會再失敗）。"""
    if not await require_access(interaction, **_ACCESS):
        return

    async def rescue(notice: str) -> None:
        box = screen_box("## 機器人狀態", notice=notice, colour=discord.Color.red())
        await edit_screen(interaction, view=screen_view(box, [StatusButton("refresh", expanded, label="重新整理"), back_button()]))

    await guarded_screen(interaction, f"機器人狀態面板：{label}", run, rescue=rescue, log=logger)


class PanelRetestButton(discord.ui.DynamicItem[discord.ui.Button], template=PANEL_RETEST_TEMPLATE):
    """面板上每一項右邊的重測；custom_id 帶種類、那一把的 key、面板現在是不是展開的。"""

    def __init__(self, kind: str, key: str, expanded: bool, *, label: str = "重測"):
        self.kind = kind
        self.key = owner_alerts.clean_key(key)
        self.expanded = bool(expanded)
        super().__init__(discord.ui.Button(
            label=label, style=discord.ButtonStyle.primary,
            custom_id=f"owner:panel:{'1' if self.expanded else '0'}:{kind}:{self.key}"))

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["kind"], match["key"], match["expanded"] == "1", label=item.label or "重測")

    async def callback(self, interaction: discord.Interaction):
        async def run() -> None:
            cog = interaction.client.get_cog("OwnerAlertCommands")
            if cog is None:
                await safe_send_interaction_message(interaction, _NO_COG, ephemeral=True)
                return
            await cog.handle_retest(interaction, self.kind, self.key, panel_expanded=self.expanded)

        await _guarded(interaction, self.custom_id, run, expanded=self.expanded)


class StatusButton(discord.ui.DynamicItem[discord.ui.Button], template=STATUS_TEMPLATE):
    """底下那排：全部重測、重新整理、展開／收合、看詳細、跑今天的 04:00 維護、確認跑（動作後面帶 1＝面板展開中，看詳細帶頁碼）。"""

    def __init__(self, action: str, expanded: bool = False, page: Optional[int] = None, *, label: str,
                 style: discord.ButtonStyle = discord.ButtonStyle.secondary, disabled: bool = False):
        custom_id = f"owner:status:{action}{'1' if expanded else ''}" + (f":{int(page)}" if page is not None else "")
        super().__init__(discord.ui.Button(label=label, style=style, custom_id=custom_id, disabled=disabled))
        self.action, self.expanded = action, bool(expanded)
        self.page = int(page) if page is not None else 0

    @classmethod
    async def from_custom_id(cls, interaction: discord.Interaction, item: discord.ui.Button, match, /):
        return cls(match["action"], match["expanded"] == "1", match["page"], label=item.label or "重新整理",
                   style=item.style, disabled=item.disabled)

    async def callback(self, interaction: discord.Interaction):
        action, expanded = self.action, self.expanded

        async def run() -> None:
            if action in ("refresh", "expand", "collapse"):
                await edit_screen(interaction, view=await render_status(expanded=action == "expand" or (expanded and action != "collapse")))
            elif action == "all":
                await retest_all(interaction, expanded=expanded)
            elif action == "details":
                await edit_screen(interaction, view=await render_details(expanded=expanded, page=self.page))
            elif action == "maintenance":
                await edit_screen(interaction, view=render_maintenance(expanded=expanded))
            elif action == "go":
                guild = home_guild(interaction)
                if guild is None:
                    await safe_send_interaction_message(interaction, no_home_guild_reason(interaction.client), ephemeral=True)
                    return
                await run_maintenance(interaction, guild, expanded=expanded)

        await _guarded(interaction, self.custom_id, run, expanded=expanded)


async def retest_all(interaction: discord.Interaction, *, expanded: bool = False) -> None:
    """每一項都重測一次（會拿顯示卡的排最後：讀圖、AI 插話、模型後端）；結果寫在面板最上面、整個面板重畫。"""
    await interaction.response.defer()
    rows = await collect()
    rows.sort(key=lambda row: _GPU_RETESTS.index(row[0].kind) + 1 if row[0].kind in _GPU_RETESTS else 0)
    summary: dict[str, int] = {"ok": 0, "bad": 0, "untested": 0}
    bad: list[str] = []
    cog = interaction.client.get_cog("OwnerAlertCommands")
    for spec, _, key in rows:
        if spec.retest is None:
            continue
        try:
            if spec.kind == lemonade_admin.ALERT_KIND and cog is not None:
                # 全部重測只是看看：模型後端只探測，不清自癒紀錄與放棄名單（那是它那一列「重測」才做的事）
                result = await cog.probe_lemonade()
            elif spec.kind == model_residency.ALERT_KIND and cog is not None:
                # 模型常駐只看現況、不解除停用：原因還沒排除前又自己載一次，可能再清空全部模型
                result = await cog.look_residency()
            else:
                result = await owner_alerts.retest(spec.kind, key)
        except Exception as exc:  # 邊界：一項重測出錯不能讓整輪停住，寫成那項還是壞
            logger.error("全部重測 %s 出錯：%s", spec.kind, exc, exc_info=True)
            result = RetestResult(False, f"重測出錯：{type(exc).__name__}")
        if result.ok:
            summary["ok"] += 1
        elif result.untested:
            summary["untested"] += 1
        else:
            summary["bad"] += 1
            bad.append(spec.title)
    line = f"🔁 {_stamp()} 全部重測：{summary['ok']} 項正常、{summary['bad']} 項還是壞、{summary['untested']} 項沒測到"
    if bad:
        line += f"（{'、'.join(bad)}）"
    if cog is not None:
        line += "；模型後端只探測、沒清自癒紀錄；模型常駐只看現況、沒解除停用"
        await cog.close_resolved_dms()
    try:
        await edit_screen(interaction, view=await render_status(expanded=expanded, headline=line))
    except discord.HTTPException as exc:
        logger.warning("全部重測後重畫面板失敗：%s", exc)


DYNAMIC_ITEMS = (PanelRetestButton, StatusButton)
