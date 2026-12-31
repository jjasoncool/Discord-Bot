import argparse
import os
import sys
import time
import logging
import asyncio
import json
from datetime import datetime
import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from utils.logger_config import configure_logging  # import 即套用 settings/logging.json
from sys_settings.paths import LOGS_DIR
from sys_settings.time_settings import TIME_SETTINGS
from utils.media_probe import run_process
from utils.utils import CONFIG_FILE, safe_send_interaction_message
from utils.discord_members import guild_allowed, interaction_refusal, served_guilds
from llm.sponsor.thread_chat import hand_to_sponsor
from llm.storage.sponsor_store import is_sponsor_thread
from services.relay.telegram_relay_service import (
    DiscordMessagePublisher,
    MessageRelayWorker,
    MessageRouteResolver,
    TelegramMessageRepository,
    TelegramRenderAdapter,
    build_telegram_pg_dsn_from_env,
)
from utils.background_tasks import cancel_other_tasks, periodic, spawn, supervise

# 載入環境變數
load_dotenv()
TOKEN = os.getenv('DISCORD_TOKEN')

# 設置日誌系統（使用統一配置）
configure_logging()
# 主程式以 `python discord_bot.py` 執行，__name__ 會是 __main__，所以這裡明確命名
logger = logging.getLogger("discord_bot")

# 記錄環境變數和系統信息（安全方式）
logger.info(f"Discord 機器人啟動於 {time.strftime('%Y-%m-%d %H:%M:%S')}")
logger.info(f"Python 版本: {sys.version}")
logger.info(f"日誌文件位置: {LOGS_DIR / 'discord_bot.log'}")
logger.info(f"環境變數中的 DISCORD_TOKEN: {'已設置' if TOKEN else '未設置'}")
logger.info(f"當前工作目錄: {os.getcwd()}")
logger.info(f"當前目錄內容: {os.listdir('.')}")
logger.info(f"日誌目錄內容: {os.listdir(LOGS_DIR) if LOGS_DIR.exists() else '日誌目錄不存在'}")

# 設定意圖
intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True
intents.members = True  # 啟用成員意圖以獲取成員信息
intents.presences = True  # 啟用狀態意圖以獲取用戶狀態信息
intents.voice_states = True

# 指令模組清單
COMMAND_MODULES = [
    'commands.article_commands',
    'commands.community_lookup_commands',
    'commands.forum_monitor',
    'commands.llm_commands',
    'commands.management_commands',
    'commands.music_commands',
    'commands.owner_alert_commands',
    'commands.periodic_reminder_commands',
    'commands.personality_commands',
    'commands.rollcall_commands',
    'commands.shop_commands',
    'commands.sponsor_commands',
    'commands.telegram_quarantine_commands',
    'commands.trade_commands',
    'commands.test_commands',
    'commands.user_commands'
]

#: 伺服器本身的進出事件：別人的伺服器也要照常收到，群主才收得到「被拉進去了」的私訊、退出後才清得掉紀錄
_GUILD_LIFECYCLE_EVENTS = frozenset({"guild_join", "guild_remove", "guild_available", "guild_unavailable", "guild_update"})


def _event_guild(bot, args) -> "discord.Guild | None":
    """事件來自哪個伺服器：訊息、成員、頻道帶 `.guild`，raw 事件帶 `guild_id`；都沒有（私訊、全域事件）回 None。"""
    for arg in args:
        if isinstance(arg, discord.Guild):
            return arg
        guild = getattr(arg, "guild", None)
        if isinstance(guild, discord.Guild):
            return guild
        guild_id = getattr(arg, "guild_id", None)
        if isinstance(guild_id, int):
            found = bot.get_guild(guild_id)
            if found is not None:
                return found
    return None


class GuardedTree(app_commands.CommandTree):
    """斜線指令與右鍵選單的總入口：別人的伺服器一律不處理（那裡的管理員不是我們的管理員）。伺服器照 bot 的快取認
    （`interaction_refusal`）：只裝了指令、bot 不在的伺服器，互動帶的伺服器沒有擁有者。"""

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        refusal = interaction_refusal(interaction)
        if refusal is None:
            return True
        if getattr(interaction, "type", None) == discord.InteractionType.autocomplete:
            return False      # 打字時的自動完成不能回訊息，安靜擋掉就好
        logger.warning("伺服器 %s 有人用指令 %s，已擋下：%s",
                       getattr(interaction, "guild_id", None) or getattr(interaction.guild, "id", None),
                       getattr(interaction.command, "qualified_name", None), refusal)
        await safe_send_interaction_message(interaction, refusal, ephemeral=True)
        return False


# 建立機器人實例
class MyBot(commands.Bot):
    def __init__(self):
        # 指令一律用斜線（app_commands）：前綴指令是一般訊息，會被當聊天存進向量庫，也和群友的感嘆「!?」撞在一起。
        # Bot 必填 command_prefix，給一個只有 @bot 才會觸發的；內建的 !help 一起關掉。
        # 提及的全域預設：沒指定的送出一律不 @everyone、不 @身分組（轉貼的外站內容、模型寫的字都可能夾帶），
        # @ 人照舊放行（交易、點名、自介的通知靠它）；要 @ 身分組的地方（週期提醒）自己明確指定。
        super().__init__(
            command_prefix=commands.when_mentioned, help_command=None, intents=intents,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=True),
            tree_cls=GuardedTree,
        )
        self.echo_tracker = {}
        self.ambient_tracker = {}  # 功能二：per-channel 插話冷卻/計數狀態
        self.failed_extensions: list[str] = []   # 載不起來的指令模組（機器人狀態面板列出來）
        # 面板的「重測」要能再啟動一次 Telegram 轉發：掛在 bot 上給介面層呼叫，別處不 import 這個模組（它是 __main__，再 import 會重跑一遍）
        self.start_telegram_relay = lambda: auto_start_telegram_relay(self)
        self.telegram_relay_worker = None
        self._shutdown_started = False

    def dispatch(self, event_name: str, /, *args, **kwargs) -> None:
        """事件的總入口：別人把 bot 拉進去的伺服器來的事件（訊息、反應、成員進出、語音…）整個丟掉，
        `on_message` 與各 cog 的監聽都收不到：那邊的訊息不讀、不存、不叫模型。只放行伺服器本身的進出事件。"""
        if event_name not in _GUILD_LIFECYCLE_EVENTS:
            try:
                guild = _event_guild(self, args)
            except Exception:  # 邊界：認不出伺服器就照常分派；總入口出錯整個 bot 會收不到任何事件
                logger.exception("事件 %s 認不出是哪個伺服器，照常分派", event_name)
                guild = None
            if guild is not None and not guild_allowed(guild):
                return
        super().dispatch(event_name, *args, **kwargs)

    async def setup_hook(self):
        logger.info("正在載入指令模組...")

        # 載入所有指令模組
        for module in COMMAND_MODULES:
            try:
                await self.load_extension(module)
                logger.info(f"已載入指令模組: {module}")
            except Exception as e:
                self.failed_extensions.append(module)
                logger.error(f"載入指令模組 {module} 時發生錯誤: {str(e)}", exc_info=True)

        # 只同步全域指令；sync 回傳的就是 Discord 上現在的清單，照它印，不另外再抓一次
        try:
            cmds = await self.tree.sync()
            for line in _command_summary(cmds):
                logger.info(line)
        except Exception as e:
            logger.error(f"應用程式指令同步失敗: {str(e)}", exc_info=True)

    async def close(self):
        """停機收尾：docker stop 送 SIGINT 後由 discord.py 呼叫。

        順序：先把 raw 備份寫進資料庫（資料最要緊）→ 停掉接新工作的入口（爬蟲通知、Hermes 的工具端點、Telegram 轉發）→ discord.py 的關閉
        （卸載 cog、斷語音、關 Discord 連線）→ 停掉還在跑的工作 → 同時關共用的 StateDB 與市集資料庫（aiosqlite 的執行緒
        不關，行程退不出去）→ 補寫這段期間進來的 raw。前面幾步共用一個總期限、每步各有上限，卡住或失敗的那步不擋後面；
        關資料庫另外保留時間。
        聊天記憶的緩衝不在這裡寫（要算 embedding，停機的時間不夠），由 `chat_index_backfill` 從 raw 補寫（開關切到 on 才補）。
        """
        if self._shutdown_started:
            return await super().close()
        self._shutdown_started = True
        from llm.storage.raw_message_store import flush_raw_buffer
        from services.market_db import close_shared_market_db
        from services.state_db import close_shared_state_db

        loop = asyncio.get_running_loop()
        deadline = loop.time() + _SHUTDOWN_BUDGET

        def limit(step: str) -> float:
            return max(0.0, min(_SHUTDOWN_TIMEOUTS[step], deadline - loop.time()))

        logger.info("停機收尾開始")
        raw_done = await _shutdown_step("raw 訊息備份寫入", flush_raw_buffer(), limit("raw"))
        notify_server = getattr(self, "_notify_server", None)
        if notify_server is not None:
            await _shutdown_step("停止 Notify Server", notify_server.stop(), limit("intake"))
        # Hermes 叫的工具要用 Discord 的資料：在 discord.py 關之前停，關到一半時不會有工具還在跑
        hermes_tools = getattr(self, "_hermes_tools", None)
        if hermes_tools is not None:
            await _shutdown_step("停止 Hermes 的 bot 工具端點", hermes_tools.stop(), limit("intake"))
        if self.telegram_relay_worker is not None:
            await _shutdown_step("停止 Telegram Relay Worker", self.telegram_relay_worker.stop(), limit("intake"))
        await _shutdown_step("discord.py 的關閉（卸載 cog、斷語音、關 Discord 連線）", super().close(), limit("discord"))
        stopped = await cancel_other_tasks(limit("tasks"))
        # 兩個資料庫同時關：共用同一段保留時間，一個卡住或失敗不擋另一個
        databases = asyncio.gather(close_shared_state_db(), close_shared_market_db(), return_exceptions=True)
        await _shutdown_step("關閉共用資料庫（StateDB、市集）", databases, _SHUTDOWN_TIMEOUTS["statedb"])
        # 第一次逾時的話那批還在執行緒裡寫，再排一次只會多卡一條執行緒
        if raw_done and limit("raw") > 0:
            await _shutdown_step("raw 訊息備份補寫", flush_raw_buffer(), limit("raw"))
        logger.info("停機收尾完成（停掉 %d 個還在跑的工作）", stopped)


# 停機收尾的時間：Docker 從送出停止訊號起只給 10 秒，超過就強制結束。前面幾步共用 _SHUTDOWN_BUDGET 秒、每步最多用到
# 自己的上限；關 StateDB 另外保留（沒關的話行程退不出去）；剩下的留給 asyncio.run 收尾（等執行緒、關 event loop）
_SHUTDOWN_BUDGET = 7.0
_SHUTDOWN_TIMEOUTS = {"raw": 3.0, "intake": 1.0, "discord": 4.0, "tasks": 1.0, "statedb": 1.0}


async def _shutdown_step(name: str, awaitable, timeout: float) -> bool:
    """停機的一步：放進自己的 task、最多等 `timeout` 秒；回傳有沒有在時限內做完。

    逾時或失敗只記 log，不擋後面的步驟。不用 wait_for：它時間到後還要等裡面的程式自己結束，而 discord.py 斷語音
    這類程式會吞掉取消、再等一個不會來的回報。
    """
    task = asyncio.ensure_future(awaitable)
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        task.cancel()   # 讓它自己收尾；停不下來的交給後面的 cancel_other_tasks 與 asyncio.run
        task.add_done_callback(_ignore_result)
        logger.warning("停機收尾：%s 超過 %g 秒，不再等", name, timeout)
        return False
    if task.cancelled():
        logger.warning("停機收尾：%s 被取消", name)
        return False
    exc = task.exception()
    if exc is not None:
        logger.warning("停機收尾：%s 失敗：%s: %s", name, type(exc).__name__, exc)
        return False
    return True


def _ignore_result(task: asyncio.Task) -> None:
    """不再等的那步之後才結束：取走結果，Python 才不會另外抱怨「例外沒人取」。"""
    if not task.cancelled():
        task.exception()


bot = MyBot()

@bot.event
async def on_ready():
    """連上 Discord 後把該啟動的東西依序掛上。

    這裡只決定「什麼時候跑什麼、順序、接線」；每一步的實作在各自的模組（維護六步在
    `llm.persona.daily_maintenance`、日記在 `llm.ambient.ambient_diary`、三個定期寫入在各自的 store）。
    on_ready 在 reconnect 時會再觸發，長跑迴圈與背景工作都只掛一次。
    """
    logger.info(f'機器人 {bot.user.name} 已連接到 Discord!')
    logger.info(f'機器人 ID: {bot.user.id}')
    _refresh_person_anchors()
    _log_invite_url()
    await _preload_stickers()
    _start_background_loops()
    _prime_delete_audit()
    await _ensure_tables()
    _start_embedding_backfill()
    await auto_start_article_monitor(bot)
    await auto_start_telegram_relay(bot)
    await auto_start_notify_server(bot)   # 接收 Scraper webhook 通知
    await auto_start_hermes_tools(bot)    # Hermes 的對話工作叫的聊天搜尋、讀圖、做檔


def _log_invite_url() -> None:
    permissions = discord.Permissions(
        send_messages=True,
        read_messages=True,
        add_reactions=True,
        embed_links=True,
        attach_files=True,
        read_message_history=True,
        connect=True,
        speak=True,
    )
    invite_url = discord.utils.oauth_url(
        bot.user.id,
        permissions=permissions,
        scopes=("bot", "applications.commands"),  # 要含 applications.commands，斜線指令與右鍵選單才會出現
    )
    logger.info(f"邀請連結（斜線指令或右鍵選單沒出現時用它重新邀請）: {invite_url}")


async def _preload_stickers() -> None:
    """預載貼圖描述快取：向 Discord 要清單是介面層的事，快取本身（技術層）不認 Discord。"""
    from llm.preprocess.sticker_cache import remember as remember_stickers
    loaded = 0
    for guild in served_guilds(bot):
        try:
            loaded += remember_stickers(await guild.fetch_stickers())
        except Exception as exc:
            logger.warning("載入伺服器 %s 的貼圖失敗: %s", guild.id, exc)
    logger.info("已載入 %d 個貼圖描述", loaded)


def _prime_delete_audit() -> None:
    """記下審核日誌的基準，之後才分得出刪除是作者自己刪的、還是管理員刪的（記好了就不再記）。"""
    from llm.storage.raw_message_store import prime_delete_audit
    for guild in served_guilds(bot):
        spawn(prime_delete_audit(guild), name="審核日誌基準")


def _start_once(task_attr: str, name: str, factory, started_log: str) -> None:
    """掛一個該一直跑的迴圈，只掛一次：task 記在 `bot.<task_attr>`、旗標記在 `bot.<task_attr>_started`。"""
    flag = f"{task_attr}_started"
    if getattr(bot, flag, False):
        return
    setattr(bot, task_attr, supervise(factory, name=name))
    setattr(bot, flag, True)
    logger.info(started_log)


def _start_background_loops() -> None:
    """十個該一直跑的迴圈：七個定期工作（三個定期寫入、從 raw 補寫聊天向量庫、給 search-mcp 匯出群友名字片段、
    更新線上模型、看主機每日備份的狀態檔）用 `periodic`，三個要算時刻的排程（每日維護、日記、夜間資料庫的早晚兩輪）在各自的模組。"""
    from commands import admin_status
    from llm.ambient import ambient_diary, ambient_knowledge, ambient_memory
    from llm.persona import daily_maintenance
    from llm.storage import chat_index_backfill, raw_message_store, store_chat
    from sys_settings.llm_settings import AmbientChatSettings

    from services import model_updates

    _start_once("_cloud_models_task", "線上模型清單",
                lambda: periodic(86400, lambda: model_updates.check_daily(bot), name="線上模型清單", first_after=1),
                "每日核對線上模型清單已啟動")
    chat_every = store_chat.FLUSH_INTERVAL_SECONDS
    raw_every = raw_message_store.RAW_FLUSH_INTERVAL_SECONDS
    memory_every = AmbientChatSettings().memory_flush_interval_seconds
    _start_once("_chat_persist_task", "聊天記憶定期寫入",
                lambda: periodic(chat_every, store_chat.flush_buffer, name="聊天記憶定期寫入"),
                "聊天訊息定期持久化已啟動（每 %d 秒）" % chat_every)
    _start_once("_raw_persist_task", "原始訊息備份定期寫入",
                lambda: periodic(raw_every, raw_message_store.flush_raw_buffer, name="原始訊息備份定期寫入"),
                "raw 訊息備份定期 flush 已啟動（每 %d 秒）" % raw_every)
    _start_once("_ambient_memory_task", "插話記憶定期抽取",
                lambda: periodic(memory_every, ambient_memory.maybe_flush, name="插話記憶定期抽取"),
                "插話記憶定期抽取已啟動（每 %.0f 秒檢查）" % memory_every)
    backfill_every = chat_index_backfill.INTERVAL_SECONDS
    _start_once("_chat_backfill_task", "聊天向量庫補寫",
                lambda: periodic(backfill_every, chat_index_backfill.run_once, name="聊天向量庫補寫",
                                 first_after=chat_index_backfill.FIRST_RUN_AFTER_SECONDS),
                "聊天向量庫補寫已啟動（每 %d 秒，開關 chat_index_backfill_mode）" % backfill_every)
    _start_once("_personality_task", "每日維護排程", lambda: daily_maintenance.schedule_loop(bot),
                "每日維護排程已啟動（每日 04:00 UTC+8，含啟動補跑檢查）")
    _start_once("_diary_task", "日記排程", lambda: ambient_diary.schedule_loop(bot),
                "AI 日記定期排程已啟動（每日 00:00 UTC+8）")
    _start_once("_knowledge_task", "夜間資料庫排程", lambda: ambient_knowledge.schedule_loop(bot),
                "夜間資料庫排程已啟動（晚上與早上各一個時段，開關 knowledge_mode）")
    _start_once("_name_parts_task", "群友名字片段匯出",
                lambda: periodic(_NAME_PARTS_EVERY, _export_member_name_parts, name="群友名字片段匯出",
                                 first_after=_NAME_PARTS_FIRST_AFTER),
                "群友名字片段匯出已啟動（每 %d 秒）" % _NAME_PARTS_EVERY)
    # 備份在主機上跑，bot 只看它寫的狀態檔：紅了私訊群主一次、回到綠解除
    _start_once("_backup_watch_task", "每日備份檢查",
                lambda: periodic(admin_status.BACKUP_CHECK_SECONDS, admin_status.check_backup, name="每日備份檢查",
                                 first_after=admin_status.BACKUP_CHECK_FIRST_AFTER),
                "每日備份檢查已啟動（每 %d 秒讀一次主機備份的狀態檔）" % admin_status.BACKUP_CHECK_SECONDS)


#: 給 search-mcp 的群友名字片段多久重新匯出一次（改暱稱、改自介最慢這麼久跟上），與啟動後多久做第一次（等成員快取）
_NAME_PARTS_EVERY = 3600
_NAME_PARTS_FIRST_AFTER = 30


async def _export_member_name_parts() -> None:
    """search-mcp 檢查網搜查詢字裡的群友名字要用：每個伺服器全體成員的 Discord 名字加上自介、印象裡的暱稱
    （跟插話同一份 `name_parts_for`），寫成 member_name_parts.json。"""
    from llm.ambient.ambient_search import name_parts_for
    from llm.persona.member_names import export_name_parts
    from sys_settings.time_settings import APP_TZ
    parts: set[str] = set()
    for guild in served_guilds(bot):
        parts |= await name_parts_for(guild, [member.id for member in guild.members])
    await asyncio.to_thread(export_name_parts, parts, updated_at=datetime.now(APP_TZ).isoformat())


async def _ensure_tables() -> None:
    """建表都是 idempotent、失敗只記 log：寫入功能不該拖垮 bot 啟動。"""
    try:
        # 插話寫入 + 日記讀取都靠它
        from llm.storage.ai_interactions_store import ensure_table as ensure_ai_interactions
        await asyncio.to_thread(ensure_ai_interactions)
    except Exception as exc:
        logger.error("ai_interactions 建表啟動失敗: %s", exc, exc_info=True)
    try:
        from llm.persona.agent.store import ensure_table as ensure_persona_agent
        await asyncio.to_thread(ensure_persona_agent)
    except Exception as exc:
        logger.warning("persona agent 資料表初始化失敗（agent 將無法寫入）: %s", exc)
    # 乾爹串的 id 載回記憶體：封存的串在訊息、刪除、表情事件裡拿不到上層頻道，只靠這份認（讀不到它自己記警告）
    from llm.storage.sponsor_store import load_thread_ids
    await asyncio.to_thread(load_thread_ids)


def _start_embedding_backfill() -> None:
    """v2 風格召回：背景回填既有互動紀錄的 embedding（idempotent，embed 端就緒後逐批做，不阻塞啟動）。"""
    if getattr(bot, "_ai_emb_backfill_started", False):
        return
    bot._ai_emb_backfill_started = True
    try:
        from llm.storage.ai_interactions_store import backfill_embeddings
        spawn(asyncio.to_thread(backfill_embeddings), name="ai_interactions 向量回填")
        logger.info("ai_interactions embedding 背景回填已排程")
    except Exception as exc:
        logger.error("ai_interactions embedding 回填啟動失敗: %s", exc, exc_info=True)


_COMMAND_KINDS = (
    (discord.AppCommandType.chat_input, "斜線", "/"),
    (discord.AppCommandType.message, "右鍵訊息", ""),
    (discord.AppCommandType.user, "右鍵成員", ""),
)


def _command_summary(cmds) -> list[str]:
    """同步結果的 log：總數一行、每種一行列名字。右鍵選單沒有說明、也不是打 / 叫出來的，分開列才不會被當成斜線指令。"""
    groups = [
        (label, sorted(prefix + c.name for c in cmds if c.type == kind))
        for kind, label, prefix in _COMMAND_KINDS
    ]
    groups = [(label, names) for label, names in groups if names]
    counts = "、".join(f"{label} {len(names)}" for label, names in groups)
    lines = [f"已同步 {len(cmds)} 個全域指令" + (f"（{counts}）" if counts else "")]
    lines += [f"  {label}：{'、'.join(names)}" for label, names in groups]
    return lines


# 添加斜線命令交互回應處理
@bot.tree.error
async def on_app_command_error(interaction: discord.Interaction, error):
    """處理斜線命令錯誤"""
    logger.error(f"斜線命令錯誤: {str(error)}")

    if isinstance(error, app_commands.errors.CommandOnCooldown):
        await safe_send_interaction_message(
            interaction,
            f"請稍等片刻再使用此命令。剩餘冷卻時間: {error.retry_after:.2f}秒",
            ephemeral=True
        )
    else:
        await safe_send_interaction_message(
            interaction,
            f"執行命令時發生錯誤: {str(error)}",
            ephemeral=True
        )

@bot.event
async def on_message(message):
    # 避免機器人回應自己的訊息
    if message.author == bot.user:
        return

    # 私訊不是聊天：不存記憶、不插話、不算 echo（私訊頻道也沒有名稱，下面記 log 那行會出錯）。
    # 私訊裡的文字不回：管理主控台只由 /server_manager 叫出來；AI 私聊第一期在乾爹串（llm.sponsor），不在私訊
    if message.guild is None:
        return

    # 乾爹串的內容不存、不外送、不轉貼、不插話：只交給乾爹功能回話
    if is_sponsor_thread(message.channel.id, getattr(message.channel, "parent_id", None)):
        return hand_to_sponsor(bot, message)

    # X 影片、bilibili 影片貼出能播的版本（背景跑：要查類型、預檢、等預覽，不能卡住這則後面的處理）。
    # 沒有可轉的連結時只付一次 regex 成本、不連網。
    if message.content:
        from services.relay.link_repost import repost_fixed_links
        spawn(repost_fixed_links(bot, message), name="連結轉貼")

    # 記錄接收到的訊息
    if message.content:
        logger.debug(f'收到訊息: {message.content} (來自: {message.author}, 頻道: {message.channel.name} [ID: {message.channel.id}])')

        normalized_content = message.content.strip()
        if normalized_content:
            channel_id = message.channel.id
            tracker = bot.echo_tracker.get(channel_id)

            if not tracker or tracker["content"] != normalized_content:
                tracker = {"content": normalized_content, "user_ids": set()}
                bot.echo_tracker[channel_id] = tracker

            if message.author.id not in tracker["user_ids"]:
                tracker["user_ids"].add(message.author.id)

            if len(tracker["user_ids"]) >= 3:
                await message.channel.send(normalized_content)
                logger.info(
                    "三位不同使用者重複相同訊息，機器人已回覆: %s (頻道: %s [ID: %s], 觸發使用者: %s)",
                    normalized_content,
                    message.channel.name,
                    message.channel.id,
                    message.author.id,
                )
                bot.echo_tracker[channel_id] = {"content": None, "user_ids": set()}

    # 記錄圖片附件
    if message.attachments:
        for attachment in message.attachments:
            logger.debug(f'包含附件: {attachment.url} (類型: {attachment.content_type}, 頻道: {message.channel.name} [ID: {message.channel.id}])')

    # 記錄訊息中的嵌入內容
    if message.embeds:
        for embed in message.embeds:
            logger.debug(f'包含嵌入內容: {embed.url if embed.url else "無URL"} (頻道: {message.channel.name} [ID: {message.channel.id}])')

    # 記錄貼圖訊息
    if message.stickers:
        for sticker in message.stickers:
            logger.debug(f'包含貼圖: {sticker.name} (ID: {sticker.id}, 頻道: {message.channel.name} [ID: {message.channel.id}])')

    # 將訊息加入持久化 buffer（非 bot 訊息、有內容或貼圖）
    if not message.author.bot and (message.content or message.stickers):
        from llm.storage.store_chat import enqueue_message, flush_buffer, should_flush_now
        enqueue_message(message)
        if should_flush_now():
            spawn(flush_buffer(), name="聊天記憶寫入")

    # 同步寫入 raw 備份表（獨立於 pgvector，包含純附件/純 embed 訊息）
    if not message.author.bot:
        from llm.storage.raw_message_store import (
            enqueue_raw_message,
            flush_raw_buffer,
            should_trigger_flush,
        )
        enqueue_raw_message(message)
        if should_trigger_flush():
            spawn(flush_raw_buffer(), name="原始訊息備份寫入")

    # 夜間資料庫的候選：群友問「X 是什麼」。不是問句、開關關著、清單還沒設、不能讀的頻道都在裡面先回，多數訊息不開背景工作
    if not message.author.bot and message.guild is not None and message.content:
        from llm.ambient.ambient_knowledge import collect_asked
        collect_asked(message)

    # 功能二：AI 偶爾插話 / 閒聊（背景判斷，不阻塞訊息處理；自身過濾白名單頻道與 bot 訊息）
    if not message.author.bot and message.guild is not None:
        from llm.ambient.ambient_reply import maybe_ambient_reply
        spawn(maybe_ambient_reply(bot, message), name="插話評估")

    # 沒描述的表情／貼圖：背景讓模型看圖補字典（每個只看一次；節流與錯誤自己處理）
    if not message.author.bot and message.guild is not None and (message.stickers or "<" in (message.content or "")):
        from llm.preprocess.emoji_autofill import observe as observe_emoji
        spawn(observe_emoji(message), name="看圖補表情字典")


@bot.event
async def on_guild_stickers_update(guild, before, after):
    """伺服器貼圖有增刪改 → 更新描述快取。bot 長時間不重啟，不能只在啟動時載入。"""
    from llm.preprocess.sticker_cache import update_guild
    update_guild(before, after)

@bot.event
async def on_typing(channel, user, when):
    """有人正在打字 → 記給插話的靜默期用（等人打完再開口，不搶話）。

    `Intents.default()` 已含 typing（非 privileged），不必額外授權。Discord 沒有「停止打字」
    事件，client 持續打字時每約 9 秒重送一次 → 由 ambient 端以 grace 秒數判定過期。
    """
    if getattr(user, "bot", False):
        return
    try:
        from llm.ambient.ambient_reply import note_typing
        note_typing(channel.id, user.id)
    except Exception:
        pass  # 純訊號，壞掉不該影響任何事（收不到就退化成純時間靜默期）

@bot.event
async def on_message_edit(before, after):
    if after.author.bot or is_sponsor_thread(after.channel.id, getattr(after.channel, "parent_id", None)):
        return
    from llm.storage.store_chat import enqueue_message_edit
    from llm.storage.raw_message_store import enqueue_raw_edit
    content_changed = before.content != after.content
    embeds_added = not before.embeds and after.embeds

    # 情況 1：使用者修改了訊息內容
    if content_changed:
        if after.content or after.stickers:
            enqueue_message_edit(after)
        enqueue_raw_edit(after)
        return
    # 情況 2：Discord 載入了連結預覽（content 沒變但 embeds 新增了）
    if embeds_added:
        enqueue_message_edit(after)
        enqueue_raw_edit(after)


@bot.event
async def on_raw_message_delete(payload):
    """使用者刪除訊息 → raw 表軟刪標記，連同誰刪的（要等審核日誌，丟到背景）。
    用 raw 版本因為訊息可能不在 bot cache 裡（例如啟動前發的舊訊息）。"""
    if is_sponsor_thread(payload.channel_id):
        return   # 乾爹串的訊息本來就沒存
    from llm.storage.raw_message_store import record_deletion
    cached = payload.cached_message
    if cached is not None and cached.author.bot:
        return   # raw 表不存 bot 的訊息；bot 自己常刪面板、轉貼，不必每次去讀審核日誌
    guild = bot.get_guild(payload.guild_id) if payload.guild_id else None
    author_id = cached.author.id if cached is not None else None
    spawn(record_deletion(guild, payload.message_id, payload.channel_id, author_id), name="原始訊息刪除")


async def _cleanup_created_event(discord_event_id: int, reason: str) -> None:
    """Discord 端刪除/取消伺服器活動 → 在 created_events 立**墓碑**（不是刪掉那一列）。

    原本是實體刪除，理由是「下次重送可重建」。但同一個活動 article 與 FB 相隔 7~28 天
    才會各報一次（實測），列一刪掉指紋就不擋了，那篇晚到的公告會把使用者剛刪掉的活動
    原地復活。改成標記後，兩條比對路徑都還查得到，查到就什麼都不做。
    """
    try:
        from services.state_db import get_shared_state_db
        db = await get_shared_state_db()
        n = await db.mark_created_event_deleted(discord_event_id)
        if n:
            logger.info("[event] Discord 活動%s → 已立墓碑 %s 筆，之後任何來源都不會重建 (event_id=%s)",
                        reason, n, discord_event_id)
    except Exception as e:
        logger.warning("[event] 活動%s立墓碑失敗 (event_id=%s): %s", reason, discord_event_id, e)


@bot.event
async def on_scheduled_event_delete(event):
    """伺服器活動被刪除 → 連動清 created_events。"""
    await _cleanup_created_event(event.id, "刪除")


@bot.event
async def on_scheduled_event_update(before, after):
    """伺服器活動被取消（status→cancelled）→ 連動清 created_events。"""
    if after.status == discord.EventStatus.cancelled:
        await _cleanup_created_event(after.id, "取消")


@bot.event
async def on_raw_reaction_add(payload):
    """Reaction 增加 → 更新 raw 表結構化統計。
    用 raw 版本以涵蓋 bot 啟動前發的舊訊息（非 cache）。"""
    # 跳過 bot 自己點的 reaction；乾爹串的訊息本來就沒存
    if (bot.user and payload.user_id == bot.user.id) or is_sponsor_thread(payload.channel_id):
        return
    from llm.storage.raw_message_store import enqueue_reaction_change
    enqueue_reaction_change(
        message_id=payload.message_id,
        emoji_name=payload.emoji.name,
        emoji_id=payload.emoji.id,
        user_id=payload.user_id,
        action="add",
    )
    # 若被按的是 bot 自己的插話 → 記成正向/負向證據（先查記憶體集合，命中才打 DB）
    try:
        from llm.storage.ai_interactions_store import is_tracked_reply, note_reaction
        mid = str(payload.message_id)
        if is_tracked_reply(mid):
            await asyncio.to_thread(
                note_reaction, mid, payload.emoji.name, payload.emoji.id, "add",
                payload.user_id,
            )
    except Exception as _exc:
        logger.debug("ai_interactions 反應記錄略過(add): %s", _exc)


@bot.event
async def on_raw_reaction_remove(payload):
    """Reaction 移除 → 反向更新 raw 表。"""
    if (bot.user and payload.user_id == bot.user.id) or is_sponsor_thread(payload.channel_id):
        return
    from llm.storage.raw_message_store import enqueue_reaction_change
    enqueue_reaction_change(
        message_id=payload.message_id,
        emoji_name=payload.emoji.name,
        emoji_id=payload.emoji.id,
        user_id=payload.user_id,
        action="remove",
    )
    try:
        from llm.storage.ai_interactions_store import is_tracked_reply, note_reaction
        mid = str(payload.message_id)
        if is_tracked_reply(mid):
            await asyncio.to_thread(
                note_reaction, mid, payload.emoji.name, payload.emoji.id, "remove",
                payload.user_id,
            )
    except Exception as _exc:
        logger.debug("ai_interactions 反應記錄略過(remove): %s", _exc)


def _refresh_person_anchors() -> None:
    """prompt 裡「名字#尾碼」的撞號名單跟著成員名單走（見 `llm.preprocess.person_anchor`）。"""
    from llm.preprocess import person_anchor
    person_anchor.refresh(m.id for g in served_guilds(bot) for m in g.members)


@bot.event
async def on_member_join(member):
    """新成員加入 → 在歡迎頻道發歡迎訊息（未綁歡迎頻道則靜默）。"""
    _refresh_person_anchors()
    spawn(_export_member_name_parts(), name="群友名字片段匯出")
    from services.community.member_welcome import send_welcome
    await send_welcome(member)


@bot.event
async def on_member_remove(member):
    _refresh_person_anchors()
    spawn(_export_member_name_parts(), name="群友名字片段匯出")

async def auto_start_article_monitor(bot):
    """自動啟動官方文章更新功能"""
    try:
        # 等待一下讓所有 Cog 完全載入
        await asyncio.sleep(2)

        # 讀取配置文件
        config_file = CONFIG_FILE
        if not os.path.exists(config_file):
            logger.info("配置文件不存在，跳過自動啟動官方文章更新")
            return

        with open(config_file, 'r', encoding='utf-8') as f:
            config = json.load(f)

        article_monitor_channel_id = config.get('article_monitor_channel_id')
        forum_article_channel_id = config.get('forum_article_channel_id')

        # 獲取 ArticleCommands Cog
        article_commands = bot.get_cog('ArticleCommands')
        if not article_commands:
            logger.error("找不到 ArticleCommands Cog，無法啟動官方文章更新")
            return

        await _auto_start_official_article_monitor(bot, article_commands, article_monitor_channel_id)
        await _auto_start_ptt_forum_monitor(bot, article_commands, forum_article_channel_id)

    except Exception as e:
        logger.error(f"自動啟動官方文章更新時發生錯誤: {e}", exc_info=True)


async def _auto_start_monitor_task(
    *,
    task_owner,
    task_attr: str,
    get_channel_fn,
    channel_id,
    missing_config_log: str,
    invalid_channel_log: str,
    already_running_log: str,
    start_coro_factory,
    success_log_factory,
):
    """通用的監控任務啟動器。"""
    if not channel_id:
        logger.info(missing_config_log)
        return

    channel = get_channel_fn(channel_id)
    if not channel:
        logger.error(invalid_channel_log.format(channel_id=channel_id))
        return

    task = getattr(task_owner, task_attr, None)
    if task and not task.done():
        logger.info(already_running_log)
        return

    new_task = supervise(lambda: start_coro_factory(channel_id), name=task_attr)
    setattr(task_owner, task_attr, new_task)
    logger.info(success_log_factory(channel, channel_id))


async def _auto_start_official_article_monitor(bot, article_commands, article_monitor_channel_id):
    """自動啟動官方文章監控。

    註：article 已改「推送」為主（scraper 爬完打 /notify/article → notify_server._process_relay）。
    此輪詢降為 30 分 fallback safety net（webhook 漏掉時補發；去重靠已送紀錄加上同一篇的送出鎖
    `base_monitor.content_send_lock`，和推送剛好同時找到同一篇時也只送一份）。
    """
    def _get_channel(channel_id):
        return bot.get_channel(channel_id)

    async def _start(channel_id):
        if channel_id not in article_commands.monitored_channels:
            article_commands.monitored_channels.append(channel_id)
        await article_commands.article_monitor.start_monitoring(
            channel_ids=article_commands.monitored_channels,
            check_interval=1800,  # 30 分 fallback（推送為主）
        )

    await _auto_start_monitor_task(
        task_owner=article_commands,
        task_attr="monitoring_task",
        get_channel_fn=_get_channel,
        channel_id=article_monitor_channel_id,
        missing_config_log="配置文件中沒有設定官方文章更新頻道 ID，跳過官方文章自動啟動",
        invalid_channel_log="找不到官方文章更新頻道 ID: {channel_id}",
        already_running_log="官方文章更新已經在運行中",
        start_coro_factory=_start,
        success_log_factory=lambda channel, channel_id: f"✅ 已自動啟動官方文章更新！更新頻道: {channel.name} (ID: {channel_id})",
    )


async def _auto_start_ptt_forum_monitor(bot, article_commands, forum_article_channel_id):
    """自動啟動 PTT 論壇文章監控。"""
    def _get_forum_channel(channel_id):
        channel = bot.get_channel(channel_id)
        return channel if isinstance(channel, discord.ForumChannel) else None

    async def _start(channel_id):
        await article_commands.ptt_monitor.start_ptt_monitoring(
            forum_channel_ids=[channel_id],
            check_interval=600,
        )

    await _auto_start_monitor_task(
        task_owner=article_commands,
        task_attr="ptt_monitoring_task",
        get_channel_fn=_get_forum_channel,
        channel_id=forum_article_channel_id,
        missing_config_log="配置文件中沒有設定論壇文章頻道 ID，跳過 PTT 論壇文章自動啟動",
        invalid_channel_log="找不到論壇文章頻道 ID: {channel_id}，或該頻道不是論壇頻道",
        already_running_log="PTT 論壇文章監控已經在運行中",
        start_coro_factory=_start,
        success_log_factory=lambda channel, channel_id: f"✅ 已自動啟動 PTT 論壇文章監控！論壇頻道: {channel.name} (ID: {channel_id})",
    )


async def auto_start_telegram_relay(bot):
    """自動啟動 Telegram Relay Worker。"""
    try:
        if bot._shutdown_started:
            return  # 啟動沒幾秒就停機：收尾已經跳過這裡了，現在才開就沒人停
        # on_ready 可能因 reconnect 被重複觸發，避免重複建立 worker
        worker = getattr(bot, "telegram_relay_worker", None)
        if worker and worker.running:
            logger.info("Telegram Relay Worker 已在運行中，略過重複啟動")
            return

        dsn = build_telegram_pg_dsn_from_env()
        repository = TelegramMessageRepository(dsn=dsn)
        resolver = MessageRouteResolver()
        adapter = TelegramRenderAdapter()
        publisher = DiscordMessagePublisher()

        from services.relay.telegram_filter import RelayFilter
        from services.relay.telegram_quarantine import RUNTIME_PATH, QuarantineThreads

        # 隔離區面板（commands.telegram_quarantine_commands）：隔離區有變動時置底重畫，放回也經過它
        panel_cog = bot.get_cog("TelegramQuarantineCommands")
        quarantine = QuarantineThreads(
            bot, RUNTIME_PATH, on_change=panel_cog.on_quarantine_change if panel_cog is not None else None,
        )
        worker = MessageRelayWorker(
            bot=bot,
            repository=repository,
            route_resolver=resolver,
            render_adapter=adapter,
            publisher=publisher,
            dsn=dsn,
            notify_channel=os.getenv("TELEGRAM_PG_NOTIFY_CHANNEL", "telegram_new_message"),
            poll_interval_sec=3600,
            # 過濾關掉（mode=off）時也要有隔離區：之前被隔離的相簿，晚到的圖才會跟著進 thread
            content_filter=RelayFilter(),
            quarantine=quarantine,
        )
        if panel_cog is not None:
            panel_cog.worker = worker

        await worker.start()
        bot.telegram_relay_worker = worker
        logger.info("Telegram Relay Worker 啟動流程完成")

    except Exception as e:
        logger.error(f"自動啟動 Telegram Relay Worker 時發生錯誤: {e}", exc_info=True)


async def auto_start_notify_server(bot):
    """啟動 Notify Server（接收 Scraper webhook 通知）。"""
    try:
        if bot._shutdown_started:
            return  # 啟動沒幾秒就停機：收尾已經跳過這裡了，現在才開就沒人停
        # 避免 on_ready reconnect 重複啟動
        if getattr(bot, "_notify_server", None):
            logger.info("Notify Server 已在運行中，略過重複啟動")
            return

        from services.notify_server import NotifyServer
        server = NotifyServer(bot)
        await server.start()
        bot._notify_server = server
        logger.info("✅ 已自動啟動 Notify Server (port 5000)")

    except Exception as e:
        logger.error(f"自動啟動 Notify Server 時發生錯誤: {e}", exc_info=True)


async def auto_start_hermes_tools(bot, *, probes_only=False):
    """先讓 Hermes 能重連，等 on_ready 準備好服務後再讓同一個端點接工作。"""
    try:
        if bot._shutdown_started:
            return  # 啟動沒幾秒就停機：收尾已經跳過這裡了，現在才開就沒人停
        tools = getattr(bot, "_hermes_tools", None)
        if tools is None:
            from llm.retrievers.chat_search import CHAT_SEARCH_TOOL
            from llm.retrievers.images.tools import HERMES_READ_TOOL
            from services.claude_documents import DOCUMENT_TOOL
            from services.hermes_tools import HermesTools

            tools = HermesTools([CHAT_SEARCH_TOOL, HERMES_READ_TOOL, DOCUMENT_TOOL])
            if not await tools.start():
                logger.info("沒設 HERMES_TOOLS_KEY，不開 Hermes 的 bot 工具端點")
                return
            bot._hermes_tools = tools
            logger.info("Hermes 工具端點開始接受連線探測 (port %d)", tools.settings.tools_port)
        if not probes_only:
            tools.enable_calls()
            logger.info("✅ 已啟動 Hermes 的 bot 工具端點 (port %d)", tools.settings.tools_port)
    except Exception as e:
        logger.error(f"啟動 Hermes 的 bot 工具端點時發生錯誤: {e}", exc_info=True)


async def _run_startup_gate() -> bool:
    """測試會替換資料庫與金鑰，必須在獨立行程跑，主迴圈同時回應 MCP 探測。"""
    logger.info("開始執行啟動檢查")
    result = await run_process(
        [sys.executable, "-m", "test.gate"], timeout=TIME_SETTINGS.startup_gate_timeout_seconds,
        env={**os.environ, "APP_STARTUP_GATE": "1"}, capture_output=False,
    )
    return result.ok


async def _run_bot(client, token, *, startup_gate):
    """工具端點與 Discord 共用同一個事件迴圈。檢查失敗時只收掉提早開的端點。"""
    if startup_gate:
        passed = False
        try:
            await auto_start_hermes_tools(client, probes_only=True)
            passed = await _run_startup_gate()
        except Exception:
            logger.exception("無法執行啟動檢查")
        finally:
            if not passed and (tools := getattr(client, "_hermes_tools", None)) is not None:
                await tools.stop()
        if not passed:
            logger.error("啟動檢查未通過，停止啟動")
            raise SystemExit(1)

    async with client:
        await client.start(token)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--startup-gate", action="store_true", help="登入前在獨立行程執行啟動檢查")
    args = parser.parse_args()

    def run(token):
        try:
            asyncio.run(_run_bot(bot, token, startup_gate=args.startup_gate))
        except KeyboardInterrupt:
            pass  # asyncio.run 已取消主工作並等完收尾

    if not TOKEN or TOKEN == 'your_discord_token_here':
        logger.error("錯誤：找不到有效的 DISCORD_TOKEN 環境變數")
        logger.error("請確保您已正確設置 .env 文件中的 DISCORD_TOKEN")

        # 無限循環以保持容器運行
        while True:
            logger.warning("等待有效的 Discord 令牌...（60秒後重試）")
            time.sleep(60)  # 每60秒檢查一次

            # 重新嘗試載入令牌
            load_dotenv(override=True)  # 添加 override=True 確保重新加載
            new_token = os.getenv('DISCORD_TOKEN')
            if new_token and new_token != 'your_discord_token_here':
                logger.info("檢測到新的令牌，嘗試啟動機器人...")
                try:
                    run(new_token)
                    break  # 如果成功啟動，跳出循環
                except Exception as e:
                    logger.error(f"啟動失敗: {str(e)}")
    else:
        try:
            logger.info("嘗試啟動 Discord 機器人...")
            run(TOKEN)
        except discord.errors.LoginFailure as e:
            logger.error(f"登錄失敗: {str(e)}")
            logger.error("請確保您提供了正確的 Discord 令牌")
            # 進入無限循環以保持容器運行
            while True:
                logger.warning("等待有效的 Discord 令牌...（60秒後重試）")
                time.sleep(60)
        except Exception as e:
            logger.error(f"發生未預期的錯誤: {str(e)}")
            # 進入無限循環以保持容器運行
            while True:
                logger.warning("機器人因錯誤停止...（60秒後重試）")
                time.sleep(60)

# 運行機器人
if __name__ == '__main__':
    logger.info("Discord 機器人程序啟動")
    main()
