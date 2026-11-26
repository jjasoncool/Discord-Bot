from pathlib import Path
from typing import Optional
import copy
import logging
import math
import json
import os
import asyncio
import threading
import discord

from sys_settings.paths import APP_ROOT, LOGS_DIR
from utils.safe_write import replace_text
from utils import hot_files
from utils.discord_content import split_message

# 獲取 logger
logger = logging.getLogger(__name__)


async def safe_send_interaction_message(
    interaction: discord.Interaction,
    content: str = None,
    *,
    ephemeral: bool = True,
    prefer_followup: bool = False,
    defer_first: bool = False,
    max_retries: int = 2,
    retry_base_delay: float = 0.8,
    **kwargs
):
    """
    安全回覆 Interaction（含基礎 retry/backoff）：
    - 若尚未回覆，使用 interaction.response.send_message
    - 若已回覆，改用 interaction.followup.send
    - 對 Discord API 的 429 / 5xx 做有限次重試
    """
    data = interaction.data if isinstance(interaction.data, dict) else {}
    custom_id = data.get("custom_id")
    command_name = data.get("name")
    guild_id = interaction.guild.id if interaction.guild else None
    channel_id = interaction.channel.id if interaction.channel else None

    for attempt in range(max_retries + 1):
        try:
            # 長任務場景可先 defer，後續統一走 followup
            if defer_first and not interaction.response.is_done():
                await interaction.response.defer(ephemeral=ephemeral)

            if prefer_followup:
                return await interaction.followup.send(content=content, ephemeral=ephemeral, **kwargs)

            if interaction.response.is_done():
                return await interaction.followup.send(content=content, ephemeral=ephemeral, **kwargs)
            return await interaction.response.send_message(content=content, ephemeral=ephemeral, **kwargs)
        except discord.InteractionResponded:
            # 競態下 response 可能剛被其他流程回覆，改走 followup
            return await interaction.followup.send(content=content, ephemeral=ephemeral, **kwargs)
        except discord.HTTPException as e:
            status = getattr(e, "status", None)
            retryable = status == 429 or (isinstance(status, int) and 500 <= status < 600)
            is_last_attempt = attempt >= max_retries

            # 10062 Unknown interaction 多半是 token 已失效，直接停止重試
            error_code = getattr(e, "code", None)
            if status == 404 and error_code == 10062:
                logger.error(
                    "safe_send_interaction_message 互動已失效(10062): attempt=%s/%s user_id=%s guild_id=%s channel_id=%s command=%s custom_id=%s",
                    attempt + 1,
                    max_retries + 1,
                    interaction.user.id if interaction.user else None,
                    guild_id,
                    channel_id,
                    command_name,
                    custom_id,
                )
                raise

            if not retryable or is_last_attempt:
                logger.error(
                    "safe_send_interaction_message 失敗: status=%s retryable=%s attempt=%s/%s user_id=%s guild_id=%s channel_id=%s command=%s custom_id=%s error=%s",
                    status,
                    retryable,
                    attempt + 1,
                    max_retries + 1,
                    interaction.user.id if interaction.user else None,
                    guild_id,
                    channel_id,
                    command_name,
                    custom_id,
                    str(e),
                )
                raise

            delay = retry_base_delay * (2 ** attempt)
            logger.warning(
                "safe_send_interaction_message 遇到可重試錯誤，將重試: status=%s attempt=%s/%s delay=%.2fs user_id=%s guild_id=%s channel_id=%s command=%s custom_id=%s",
                status,
                attempt + 1,
                max_retries + 1,
                delay,
                interaction.user.id if interaction.user else None,
                guild_id,
                channel_id,
                command_name,
                custom_id,
            )
            await asyncio.sleep(delay)


async def safe_send_interaction_text(interaction: discord.Interaction, text: str, *, ephemeral: bool = True) -> None:
    """回一段長度不限的純文字：切成放得下的幾則，第一則回應互動、其餘接續送（都照同一個 ephemeral）。

    清單類的回覆（頻道、身分組、狀態詳細）長度跟伺服器大小走，塞進 embed 欄位會撞 1024 字上限被退件；
    純文字切段才不會因為多了幾個頻道就整則送不出去。切段規則用 split_message（換行優先、不切壞暴雷標記）。
    """
    for chunk in split_message(text) or ["（沒有內容）"]:
        await safe_send_interaction_message(interaction, chunk, ephemeral=ephemeral)


class ConfigWriteError(RuntimeError):
    """設定檔讀不到或格式壞掉，這次沒有寫入（避免把整份檔寫成只剩這次改的那一項）。"""


#: 主設定檔的位置；呼叫端沒指定就用它（在容器裡＝/app/config.json）
CONFIG_FILE = str(APP_ROOT / "config.json")


class ChannelConfig:
    """讀寫 config.json（綁頻道、綁身分組、Telegram 路由等）。

    **讀**：依檔案修改時間快取，手改後下一次讀就生效（以前是 5 分鐘 TTL）。回傳的是複本，呼叫端改了也不會
    影響別人。檔案壞掉（JSON 寫錯）時沿用上一次讀到的正確內容並記 error，不會讓所有綁頻道的功能一起停。

    **寫**：一律 `update_config`。寫入前重讀磁碟上最新的內容、只套用這次的變動、安全寫入（暫存檔換名，每天第一次
    改寫前備份到 `/logs/config_backup`）。以前是拿 5 分鐘快取裡的整份設定寫回：使用者手改後 5 分鐘內有人從
    Discord 存任何設定，手改的內容就被舊快取蓋掉；檔案壞掉時更會寫成只剩一個 key。
    """
    DEFAULT_ID = 1234567890  # 預設佔位符 ID
    #: {config_file: (修改時間 ns, 設定)}
    #: 同一個行程裡的寫入排隊（讀檔、改、寫回這三步不能交錯）
    _write_lock = threading.Lock()
    BACKUP_DIR = str(LOGS_DIR / "config_backup")
    BACKUP_KEEP = 14

    @staticmethod
    def load_config(config_file=CONFIG_FILE, caller="unknown") -> dict:
        """讀取完整設定檔（檔案沒改就用快取）；回傳複本。讀不到時回上次的正確內容，從來沒讀到過就回空 dict。

        快取與「壞檔沿用上次」在 `utils.hot_files`（和 prompt、字典、開關同一份機制）；這裡只負責驗證最外層是物件、
        附上呼叫者記 log、回複本。"""
        if not os.path.exists(config_file):
            logger.warning(f"配置文件 {config_file} 不存在，回傳空設定 (調用者: {caller})")
            return {}

        def parse(raw: str) -> dict:
            config = json.loads(raw)
            if not isinstance(config, dict):
                raise ValueError("最外層不是 JSON 物件")
            logger.debug(f"從磁碟讀取設定檔: {config_file} (調用者: {caller})")
            return config

        config = hot_files.read_parsed(
            config_file, parse=parse, label="設定檔", missing_ok=True,
            on_error=lambda exc: logger.error(f"無法讀取 {config_file}（沿用上次讀到的內容）：{exc} (調用者: {caller})"))
        return copy.deepcopy(config) if config is not None else {}

    @staticmethod
    def _update_sync(apply, config_file: str, caller: str) -> dict:
        with ChannelConfig._write_lock:
            path = Path(config_file)
            # 檔案不見（被刪、編輯器存檔換名的瞬間）也拒絕：當成空的寫回去，整份設定就只剩這次改的那一項
            if not path.exists():
                raise ConfigWriteError(f"{config_file} 不存在，沒有寫入")
            try:
                config = json.loads(path.read_text(encoding="utf-8"))
            except Exception as e:
                raise ConfigWriteError(f"{config_file} 格式錯誤，沒有寫入：{e}") from e
            if not isinstance(config, dict):
                raise ConfigWriteError(f"{config_file} 最外層不是 JSON 物件，沒有寫入")
            apply(config)
            try:
                replace_text(path, json.dumps(config, indent=2), backup_dir=ChannelConfig.BACKUP_DIR,
                             keep=ChannelConfig.BACKUP_KEEP)
            except OSError as e:
                # 備份目錄不能寫、磁碟滿：原檔不動，讓呼叫端回覆使用者（不然按了沒反應）
                raise ConfigWriteError(f"{config_file} 寫入失敗，沒有寫入：{e}") from e
            hot_files.forget(config_file)   # 剛寫的內容下次讀一定重新載入（修改時間解析度不夠時的保險）
            logger.info(f"設定檔已寫入: {config_file} (調用者: {caller})")
            return copy.deepcopy(config)

    @staticmethod
    async def update_config(apply, config_file=CONFIG_FILE, caller="unknown") -> dict:
        """改設定檔：`apply(config)` 直接改傳進來的 dict（磁碟上最新的內容），回傳寫入後的複本。

        `apply` 會在執行緒裡跑，只能改 dict，不要在裡面呼叫 Discord。檔案讀不到或格式錯誤時拋 `ConfigWriteError`，
        檔案不動。
        """
        return await asyncio.to_thread(ChannelConfig._update_sync, apply, config_file, caller)

    @staticmethod
    async def get_channel_id(config_key, config_file=CONFIG_FILE, caller="unknown"):
        """從配置文件中讀取指定鍵的頻道 ID（使用快取）"""
        config = ChannelConfig.load_config(config_file, caller)
        channel_id = config.get(config_key, ChannelConfig.DEFAULT_ID)
        if channel_id != ChannelConfig.DEFAULT_ID:
            logger.debug(f"取得頻道 ID: {channel_id} (鍵: {config_key}，調用者: {caller})")
        else:
            logger.warning(f"頻道 ID 未設定，使用預設佔位符 (鍵: {config_key}，調用者: {caller})")
        return channel_id

    @staticmethod
    async def get_configured_id(config_key, config_file=CONFIG_FILE, caller="unknown") -> Optional[int]:
        """有設定才回頻道 id；沒設定（佔位符或缺 key）回 None，不記警告。

        給「頻道可以不綁」的功能用：呼叫端拿到 None 就自己決定要不要記 log，
        不用各自再比一次 DEFAULT_ID（以前全專案有八份這種比對）。"""
        return ChannelConfig.configured_id(config_key, config_file, caller)

    @staticmethod
    def configured_id(config_key, config_file=CONFIG_FILE, caller="unknown") -> Optional[int]:
        """`get_configured_id` 的同步版：每則訊息都要問的判斷（例：是不是乾爹串）不能每次排一個協程。"""
        channel_id = ChannelConfig.load_config(config_file, caller).get(config_key)
        if not channel_id or channel_id == ChannelConfig.DEFAULT_ID:
            return None
        return int(channel_id)

async def get_trade_forum_channel_id(config_file=CONFIG_FILE, caller="unknown"):
    """從配置文件中讀取交易論壇頻道 ID"""
    return await ChannelConfig.get_channel_id('trade_forum_channel_id', config_file, caller)

async def get_cart_delivery_channel_id(config_file=CONFIG_FILE, caller="unknown"):
    """從配置文件中讀取購物車交付頻道 ID"""
    return await ChannelConfig.get_channel_id('cart_delivery_channel_id', config_file, caller)

async def get_archive_channel_id(config_file=CONFIG_FILE, caller="unknown"):
    """從配置文件中讀取封存頻道 ID"""
    return await ChannelConfig.get_channel_id('archive_channel_id', config_file, caller)

async def get_intro_channel_id(config_file=CONFIG_FILE, caller="unknown"):
    """從配置文件中讀取自我介紹頻道 ID"""
    return await ChannelConfig.get_channel_id('intro_channel_id', config_file, caller)

async def get_forum_article_channel_id(config_file=CONFIG_FILE, caller="unknown"):
    """從配置文件中讀取論壇文章頻道 ID"""
    return await ChannelConfig.get_channel_id('forum_article_channel_id', config_file, caller)

def get_paginated_options(options, page, items_per_page=25):
    """
    獲取指定頁的分頁選項

    Args:
        options: 選項列表
        page: 頁數
        items_per_page: 每頁項目數，預設為25

    Returns:
        list: 指定頁的選項列表
    """
    start_idx = page * items_per_page
    end_idx = start_idx + items_per_page
    return options[start_idx:end_idx]

ITEMS_PER_PAGE = 25


def paginate(items, page, per_page=ITEMS_PER_PAGE):
    """切出第 `page` 頁：回 (這一頁的項目, 夾回合法範圍的頁碼, 總頁數)；空清單也算 1 頁、頁碼負的或超過都夾回來。
    常駐面板的分頁用它：頁碼寫在按鈕的 custom_id，選項每次照現況重列。"""
    per_page = max(1, int(per_page))
    pages = max(1, math.ceil(len(items) / per_page))
    page = min(max(0, int(page)), pages - 1)
    return list(items[page * per_page:(page + 1) * per_page]), page, pages

def create_paginated_view(
    options,
    placeholder_text,
    embed_title,
    embed_description,
    embed_color,
    on_select_callback,
    custom_id_prefix: str = "paginated",
    max_values: int = 1,
):
    """
    創建分頁視圖

    Args:
        options: 選項列表
        placeholder_text: 選擇框的佔位符文本
        embed_title: 嵌入訊息的標題
        embed_description: 嵌入訊息的描述
        embed_color: 嵌入訊息的顏色
        on_select_callback: 選擇回調函數；單選收到選到的值，多選（max_values > 1）收到值的 list
        max_values: 這一頁最多選幾個；大於 1 就是多選（一次送出一頁，翻頁不保留勾選）

    Returns:
        tuple: (current_page, view)
    """
    current_page = 0

    def update_view(page):
        safe_prefix = (custom_id_prefix or "paginated").replace(" ", "_")
        if callable(placeholder_text):
            placeholder = placeholder_text(page)
        else:
            placeholder = placeholder_text + (f" (第 {page + 1} 頁)" if len(options) > ITEMS_PER_PAGE else "")

        page_options = get_paginated_options(options, page, ITEMS_PER_PAGE)
        channel_select = discord.ui.Select(
            placeholder=placeholder,
            custom_id=f"{safe_prefix}_select_{page}",
            options=page_options,
            max_values=max(1, min(max_values, len(page_options))),
        )

        async def channel_select_callback(interaction: discord.Interaction):
            try:
                logger.info(
                    "interaction_start source=paginated_select custom_id=%s user_id=%s guild_id=%s channel_id=%s",
                    getattr(channel_select, "custom_id", None),
                    interaction.user.id if interaction.user else None,
                    interaction.guild.id if interaction.guild else None,
                    interaction.channel.id if interaction.channel else None,
                )
                selected_value = list(channel_select.values) if max_values > 1 else channel_select.values[0]
                await on_select_callback(interaction, selected_value)
            except Exception as e:
                logger.error(
                    "interaction_error source=paginated_select custom_id=%s user_id=%s guild_id=%s channel_id=%s error=%s",
                    getattr(channel_select, "custom_id", None),
                    interaction.user.id if interaction.user else None,
                    interaction.guild.id if interaction.guild else None,
                    interaction.channel.id if interaction.channel else None,
                    str(e),
                    exc_info=True,
                )
                await safe_send_interaction_message(interaction, "操作時發生錯誤，請稍後再試。", ephemeral=True)

        channel_select.callback = channel_select_callback

        view = discord.ui.View()
        view.add_item(channel_select)

        if len(options) > ITEMS_PER_PAGE:
            prev_button = discord.ui.Button(
                label="上一頁",
                style=discord.ButtonStyle.primary,
                disabled=page <= 0,
                custom_id=f"{safe_prefix}_prev_{page}",
            )
            next_button = discord.ui.Button(
                label="下一頁",
                style=discord.ButtonStyle.primary,
                disabled=(page + 1) * ITEMS_PER_PAGE >= len(options),
                custom_id=f"{safe_prefix}_next_{page}",
            )

            async def prev_button_callback(interaction: discord.Interaction):
                try:
                    logger.info(
                        "interaction_start source=paginated_prev custom_id=%s user_id=%s guild_id=%s channel_id=%s",
                        getattr(prev_button, "custom_id", None),
                        interaction.user.id if interaction.user else None,
                        interaction.guild.id if interaction.guild else None,
                        interaction.channel.id if interaction.channel else None,
                    )
                    nonlocal current_page
                    current_page -= 1
                    new_view = update_view(current_page)
                    if callable(embed_description):
                        desc = embed_description(current_page)
                    else:
                        desc = embed_description + (f" (第 {current_page + 1} 頁)" if len(options) > ITEMS_PER_PAGE else "")
                    embed = discord.Embed(
                        title=embed_title,
                        description=desc,
                        color=embed_color
                    )
                    await interaction.response.edit_message(embed=embed, view=new_view)
                except Exception as e:
                    logger.error(
                        "interaction_error source=paginated_prev custom_id=%s user_id=%s guild_id=%s channel_id=%s error=%s",
                        getattr(prev_button, "custom_id", None),
                        interaction.user.id if interaction.user else None,
                        interaction.guild.id if interaction.guild else None,
                        interaction.channel.id if interaction.channel else None,
                        str(e),
                        exc_info=True,
                    )
                    await safe_send_interaction_message(interaction, "切換頁面時發生錯誤，請稍後再試。", ephemeral=True)

            async def next_button_callback(interaction: discord.Interaction):
                try:
                    logger.info(
                        "interaction_start source=paginated_next custom_id=%s user_id=%s guild_id=%s channel_id=%s",
                        getattr(next_button, "custom_id", None),
                        interaction.user.id if interaction.user else None,
                        interaction.guild.id if interaction.guild else None,
                        interaction.channel.id if interaction.channel else None,
                    )
                    nonlocal current_page
                    current_page += 1
                    new_view = update_view(current_page)
                    if callable(embed_description):
                        desc = embed_description(current_page)
                    else:
                        desc = embed_description + (f" (第 {current_page + 1} 頁)" if len(options) > ITEMS_PER_PAGE else "")
                    embed = discord.Embed(
                        title=embed_title,
                        description=desc,
                        color=embed_color
                    )
                    await interaction.response.edit_message(embed=embed, view=new_view)
                except Exception as e:
                    logger.error(
                        "interaction_error source=paginated_next custom_id=%s user_id=%s guild_id=%s channel_id=%s error=%s",
                        getattr(next_button, "custom_id", None),
                        interaction.user.id if interaction.user else None,
                        interaction.guild.id if interaction.guild else None,
                        interaction.channel.id if interaction.channel else None,
                        str(e),
                        exc_info=True,
                    )
                    await safe_send_interaction_message(interaction, "切換頁面時發生錯誤，請稍後再試。", ephemeral=True)

            prev_button.callback = prev_button_callback
            next_button.callback = next_button_callback

            view.add_item(prev_button)
            view.add_item(next_button)

        return view

    return current_page, update_view(current_page)
