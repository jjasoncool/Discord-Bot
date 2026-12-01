"""頻道功能的登記表：哪個功能綁哪種頻道、存到 config.json 的哪個 key、綁定後要做什麼；綁定與解除的唯一寫入點。

架構定位：基礎層（settings）裡的 Discord 工具（登記在 `test_layering.DISCORD_HELPERS_IN_BASE`），依賴 discord.py、
  `utils.utils`（config.json 讀寫）、`shared.telegram`（Telegram 來源名稱正規化）。
  上層：`commands.channel_panel`（頻道綁定面板）、`commands.management_commands`（/server_manager）；各功能的設定模組只讀這裡登記的 key。
  下層：`ChannelConfig`；綁定後動作透過 `ctx.bot.get_cog(...)` 叫各 cog（寫在各功能的登記旁邊）。

介面：
- `register_channel(label, channel_type, config_key, *, color, desc, on_unbind=None)`：登記一個「選頻道」功能；當裝飾器用就把下方函式
  設成綁定後動作；`on_unbind` 是解除綁定後要做的事（例：收掉綁定時發的面板）。
- `register_custom(label, *, color, desc, describe=, input=)`：登記一個「先輸入一段文字、再選一個頻道」的功能（例：Telegram 路由先輸入來源）；
  `input` 是表單欄位怎麼長（`InputSpec`），裝飾的函式吃 (輸入的文字, 頻道 id) 做寫入、回結果一句；`describe(config)` 回面板上「現在設了什麼」的一行。
- `register_list(label, config_key, *, pick_types, color, desc) -> ChannelSetting`：登記一個「頻道清單」（例：夜間不讀的頻道）：
  存成 config.json 裡一串 id（`list_key`），選一個就加進、選清單裡已有的就拿掉；`pick_types` 是能選的種類（可以含分類）。
- `all_settings()`／`get_setting(label)`／`display_order()`（面板的順序：論壇、文字、語音分組，表單類與清單類最後）。
- `bound_channel_id(setting)`／`telegram_routes(config=None)`／`listed_channel_ids(setting, config=None)`：現在綁哪裡
  （沒綁回 None／空 dict／空 list）。
- `KNOWLEDGE_EXCLUDE_KEY`／`knowledge_excluded_ids(config=None) -> Optional[set[int]]`：夜間資料庫不讀的頻道與分類
  （缺 key 回 None＝還沒設；空清單回空 set＝設了、全部都讀）；`knowledge_channel_excluded(guild, channel_id, ids)`：
  這個頻道算不算不讀（私人討論串、頻道本身、它的分類、討論串的上層頻道與其分類在清單裡，或頻道已經不在）。
- `apply(setting, *, bot, guild, channel) -> str`：寫進 config.json、跑綁定後動作，回要附在成功訊息後的附註；寫不進去丟 `ConfigWriteError`。
- `unbind(setting, *, bot, guild) -> Unbound`：刪掉那個 key、本來有綁就跑解除後動作；回原本的頻道 id（本來就沒綁是 None）
  與解除後動作回的一句（沒有動作是 None）。
- `type_icon(channel_type)`／`type_name(channel_type)`：面板與選單用的圖示與名稱（認文字、公告、論壇、語音、舞台、分類，
  其他都是「其他設定」）。

規則：
- 綁頻道寫 config.json 只走 `apply`／`unbind`／登記的 `apply_input`（守衛擋別處直接寫登記過的 key）；UI 只管畫面。
- 這裡只有登記表與寫入，不碰互動：表單、頻道清單、畫面都在 `commands.channel_panel`（頻道清單由 bot 自己列——Discord 原生的頻道選單
  在私訊裡列不出伺服器的頻道，而主控台在私訊裡）。
- 四種登記方式：純綁頻道直接呼叫 `register_channel(...)`；綁頻道＋後續動作用 `@register_channel(...)` 裝飾 on_set；
  不是「選一個頻道存 id」的（Telegram 路由要先輸入來源）用 `@register_custom(..., input=InputSpec(...))` 裝飾寫入函式；
  存一串頻道的用 `register_list(...)`（寫入函式由它自己做：切換有沒有在清單裡）。
- 清單類的 `config_key` 是 None、key 放在 `list_key`：讀單一頻道的地方（`bound_channel_id`、解除綁定、狀態面板的權限檢查）
  靠 `config_key` 篩，清單放在 `config_key` 會被當成一個頻道 id 讀而出錯。
- 登記順序＝組內顯示順序。

例外與決策：
- 綁定後動作可能失敗（cog 沒載入、沒權限發面板）：寫入已經完成，動作失敗只回附註、不回滾——頻道綁好是主要目的。
- 解除綁定預設只刪 key、不刪已發出去的面板訊息：那些訊息要不要留由人決定。登記了 `on_unbind` 的才收（乾爹頻道：
  面板與置頂說明留在解除的頻道，會讓人以為還能用；說明改了不用先解除，直接再綁同一個頻道也會換新）。
  解除後動作跟綁定後動作一樣，失敗只回附註、不回滾。
- 清單拿到最後一個也留下空清單、不刪 key：「設了、全部都讀」和「還沒設」要分得出來，讀的一方才知道群主看過這一項。
- 夜間不讀的判斷把找不到的頻道當成不讀：頻道被刪了就查不到它在哪個分類，寧可少讀也不要讀到原本排除的分類。
  私人討論串一律不讀（只有被邀的人看得到，內容不該進全群的資料庫）。討論串傳討論串本身的 id，才看得到它是不是私人的；
  封存的討論串不在快取裡，會因為找不到而被當成不讀（寧可少讀）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Collection, Iterable, NamedTuple, Optional

import discord

from utils.utils import ChannelConfig, ConfigWriteError
from shared.telegram import normalize_channel_identifier

logger = logging.getLogger(__name__)


@dataclass
class ChannelSetContext:
    """傳給 on_set hook 的情境，包含設定頻道後可能需要的一切。"""

    guild: discord.Guild
    channel: discord.abc.GuildChannel
    config: dict                  # 寫入後的設定（複本；頻道已經先寫進檔案，hook 讀設定檔就拿得到新頻道）
    bot: Any                      # commands.Bot；避免額外 import 用 Any


# on_set 簽名：吃 ctx，回傳要附加到成功訊息後面的 note（沒有就回 None）
OnSet = Callable[[ChannelSetContext], Awaitable[Optional[str]]]
# 表單類與清單類的寫入：吃 (表單輸入、正規化過的文字, 選的頻道 id)，回要顯示在面板上的結果一句；寫不進去丟 ConfigWriteError。
# 清單類沒有表單，文字那一格是面板要顯示的名稱
ApplyInput = Callable[[str, int], Awaitable[str]]


@dataclass
class ChannelUnbindContext:
    """傳給 on_unbind 的情境：key 已經刪掉了，原本的頻道從這裡拿。"""

    guild: discord.Guild
    channel_id: int               # 原本綁的頻道 id（頻道本身可能已經被刪了）
    bot: Any                      # commands.Bot；避免額外 import 用 Any


# on_unbind 簽名：吃 ctx，回面板上要講的一句（取代「已發出去的面板訊息不會刪」）
OnUnbind = Callable[[ChannelUnbindContext], Awaitable[str]]


class Unbound(NamedTuple):
    """解除綁定的結果。"""

    previous: Optional[int]       # 原本綁的頻道 id；本來就沒綁是 None
    note: Optional[str] = None    # 解除後動作回的一句；沒有那個動作（或本來就沒綁）是 None


@dataclass(frozen=True)
class InputSpec:
    """表單類功能的那一格文字欄位長什麼樣，以及輸入完要選哪種頻道。"""

    label: str                                  # 欄位名稱
    placeholder: str
    pick_type: discord.ChannelType              # 輸入完要選的頻道種類
    max_length: int = 100
    normalize: Callable[[str], str] = str.strip  # 送出時先正規化；回空字串＝輸入無效


# describe 簽名：吃 config.json 的內容，回面板上「現在設了什麼」的一行（custom 類用；選頻道類顯示綁的頻道）
Describe = Callable[[dict], str]


@dataclass
class ChannelSetting:
    label: str                                  # 選單顯示名稱，例："音樂語音頻道"
    channel_type: Optional[discord.ChannelType] # 要綁的頻道型別；表單類為 None（面板上排在最後一組）
    config_key: Optional[str]                   # 存到 config.json 的 key；表單類為 None
    color: discord.Color                        # 選單 / embed 用色
    desc: str                                   # 選單說明
    on_set: Optional[OnSet] = None              # 設定完成後要做的事，沒有就 None
    on_unbind: Optional[OnUnbind] = None        # 解除綁定後要做的事，沒有就 None
    input: Optional[InputSpec] = None           # 表單類：先輸入文字、再選頻道
    apply_input: Optional[ApplyInput] = None    # 表單類的寫入；清單類是切換有沒有在清單裡
    describe: Optional[Describe] = None         # 表單類在面板上顯示現況的一行
    list_key: Optional[str] = None              # 清單類存到 config.json 的 key（一串 id）；其他類為 None
    pick_types: tuple[discord.ChannelType, ...] = ()  # 清單類能選的種類（可以含分類）；其他類看 channel_type／input


_REGISTRY: list[ChannelSetting] = []

#: 面板的分組順序與圖示（圖示沿用選頻道清單的那三個）；不在表裡的（表單類、清單類）排最後
TYPE_ORDER: tuple[discord.ChannelType, ...] = (discord.ChannelType.forum, discord.ChannelType.text, discord.ChannelType.voice)
#: 公告、舞台、分類只出現在清單類的選頻道畫面
_TYPE_LABELS: dict[Optional[discord.ChannelType], tuple[str, str]] = {
    discord.ChannelType.forum: ("📌", "論壇頻道"),
    discord.ChannelType.text: ("📝", "文字頻道"),
    discord.ChannelType.voice: ("🔊", "語音頻道"),
    discord.ChannelType.news: ("📢", "公告頻道"),
    discord.ChannelType.stage_voice: ("🎙️", "舞台頻道"),
    discord.ChannelType.category: ("📁", "分類"),
}

#: 夜間資料庫不讀的頻道與分類（一串 id）；面板上的「夜間不讀的頻道」寫它
KNOWLEDGE_EXCLUDE_KEY = "knowledge_exclude_channel_ids"


def type_icon(channel_type: Optional[discord.ChannelType]) -> str:
    return _TYPE_LABELS.get(channel_type, ("⚙️", "其他設定"))[0]


def type_name(channel_type: Optional[discord.ChannelType]) -> str:
    return _TYPE_LABELS.get(channel_type, ("⚙️", "其他設定"))[1]


def register_channel(
    label: str,
    channel_type: discord.ChannelType,
    config_key: str,
    *,
    color: discord.Color,
    desc: str,
    on_unbind: Optional[OnUnbind] = None,
) -> Callable[[OnSet], OnSet]:
    """登記一個「選頻道」功能。

    可當一般函式呼叫（無 hook），也可當裝飾器用（把下方函式設為 on_set）；`on_unbind` 是解除綁定後要做的事。
    """
    setting = ChannelSetting(label, channel_type, config_key, color, desc, on_unbind=on_unbind)
    _REGISTRY.append(setting)

    def deco(fn: OnSet) -> OnSet:
        setting.on_set = fn
        return fn

    return deco


def register_custom(
    label: str,
    *,
    color: discord.Color,
    desc: str,
    input: InputSpec,
    describe: Optional[Describe] = None,
) -> Callable[[ApplyInput], ApplyInput]:
    """登記一個「先輸入文字、再選頻道」的功能（裝飾它的寫入函式）；`describe` 回面板上現況的一行。"""
    setting = ChannelSetting(label, None, None, color, desc, input=input, describe=describe)
    _REGISTRY.append(setting)

    def deco(fn: ApplyInput) -> ApplyInput:
        setting.apply_input = fn
        return fn

    return deco


def register_list(
    label: str,
    config_key: str,
    *,
    pick_types: Iterable[discord.ChannelType],
    color: discord.Color,
    desc: str,
) -> ChannelSetting:
    """登記一個「頻道清單」：選一個就加進、選清單裡已有的就拿掉。

    寫入函式吃 (顯示用的名稱, 頻道 id)：清單類沒有表單，文字那一格放面板要顯示的名稱（頻道的提及、分類名）；空的就用提及。
    回結果一句（已加進／已拿掉、目前幾個）；寫不進去丟 `ConfigWriteError`。"""
    setting = ChannelSetting(label, None, None, color, desc, list_key=config_key, pick_types=tuple(pick_types))

    async def toggle(name: str, channel_id: int) -> str:
        channel_id = int(channel_id)
        state = {}

        def flip(config: dict) -> None:
            # 在寫檔的那一份上重讀：面板畫出來之後清單可能被別處改過
            ids = _clean_ids(config.get(config_key))
            state["added"] = channel_id not in ids
            ids = ids + [channel_id] if state["added"] else [cid for cid in ids if cid != channel_id]
            state["count"] = len(ids)
            config[config_key] = ids

        await ChannelConfig.update_config(flip, caller="channel_registry")
        shown = name or f"<#{channel_id}>"
        logger.info("%s %s %s（目前 %s 個）", label, "加入" if state["added"] else "移除", channel_id, state["count"])
        return f"✅ {'已加進' if state['added'] else '已拿掉'} {shown}（目前 {state['count']} 個）"

    setting.apply_input = toggle
    _REGISTRY.append(setting)
    return setting


def all_settings() -> list[ChannelSetting]:
    return list(_REGISTRY)


def get_setting(label: str) -> Optional[ChannelSetting]:
    return next((s for s in _REGISTRY if s.label == label), None)


def display_order() -> list[ChannelSetting]:
    """面板的順序：依 `TYPE_ORDER` 分組、組內照登記順序；表單類與清單類（沒有頻道型別）排最後。"""
    grouped = [s for channel_type in TYPE_ORDER for s in _REGISTRY if s.channel_type == channel_type]
    return grouped + [s for s in _REGISTRY if s.channel_type not in TYPE_ORDER]


async def bound_channel_id(setting: ChannelSetting) -> Optional[int]:
    """這一項現在綁的頻道 id；沒綁（缺 key 或佔位符）回 None。"""
    if not setting.config_key:
        return None
    return await ChannelConfig.get_configured_id(setting.config_key, caller="channel_registry")


def _clean_ids(raw: Any) -> list[int]:
    """config.json 裡一串頻道 id 的清理：轉成整數、略過壞掉的與 0 以下的、去重、照原本順序；單一個值當一個、空值當沒有。"""
    if isinstance(raw, list):
        candidates = raw
    elif raw in (None, ""):
        candidates = []
    else:
        candidates = [raw]
    ids: list[int] = []
    for rid in candidates:
        try:
            rid_int = int(rid)
        except (TypeError, ValueError):
            continue
        if rid_int > 0 and rid_int not in ids:
            ids.append(rid_int)
    return ids


def telegram_routes(config: Optional[dict] = None) -> dict[str, list[int]]:
    """config.json 的 Telegram 路由：來源 → Discord 頻道 id 清單（壞掉的值略過、去重）。"""
    if config is None:
        config = ChannelConfig.load_config(caller="channel_registry")
    routes = config.get("telegram_channel_routes")
    if not isinstance(routes, dict):
        return {}
    return {str(source): _clean_ids(raw) for source, raw in routes.items()}


def listed_channel_ids(setting: ChannelSetting, config: Optional[dict] = None) -> list[int]:
    """清單類現在清單裡的 id（清理過）；不是清單類或還沒設回空 list。"""
    if not setting.list_key:
        return []
    if config is None:
        config = ChannelConfig.load_config(caller="channel_registry")
    return _clean_ids(config.get(setting.list_key))


def knowledge_excluded_ids(config: Optional[dict] = None) -> Optional[set[int]]:
    """夜間資料庫不讀的頻道與分類 id；缺 key 回 None（群主還沒設），空清單回空 set（設了、全部都讀）。"""
    if config is None:
        config = ChannelConfig.load_config(caller="channel_registry")
    if KNOWLEDGE_EXCLUDE_KEY not in config:
        return None
    return set(_clean_ids(config[KNOWLEDGE_EXCLUDE_KEY]))


def knowledge_channel_excluded(guild: discord.Guild, channel_id: int, ids: Collection[int]) -> bool:
    """這個頻道夜間不讀嗎：私人討論串、頻道本身、它所在的分類、討論串的上層頻道或上層頻道的分類在清單裡，或頻道已經找不到。
    `ids` 是 `knowledge_excluded_ids` 的結果；還沒設（None）要怎麼辦由呼叫端決定，這裡不收 None。
    討論串傳討論串本身的 id：這裡自己往上找上層頻道與分類，也要看得到它是不是私人的。"""
    lookup = getattr(guild, "get_channel_or_thread", None) or guild.get_channel
    channel = lookup(int(channel_id))
    if channel is None or getattr(channel, "type", None) == discord.ChannelType.private_thread:
        return True
    chain = [int(channel_id)]
    parent_id = getattr(channel, "parent_id", None)
    if parent_id is not None:
        # 討論串：分類跟著上層頻道走（discord.py 的 Thread.category_id 在上層沒快取時會丟例外，自己查）
        channel = guild.get_channel(int(parent_id))
        if channel is None:
            return True
        chain.append(int(parent_id))
    category_id = getattr(channel, "category_id", None)
    if category_id:
        chain.append(int(category_id))
    return any(cid in ids for cid in chain)


async def apply(setting: ChannelSetting, *, bot: Any, guild: discord.Guild, channel: discord.abc.GuildChannel) -> str:
    """把頻道寫進 config.json（只改這一個 key），再跑綁定後動作；回要附在成功訊息後面的附註（沒有就空字串）。
    寫不進去丟 `ConfigWriteError`，什麼都沒改。"""
    if not setting.config_key:
        raise ValueError(f"「{setting.label}」不是選頻道的設定")
    config = await ChannelConfig.update_config(
        lambda c: c.__setitem__(setting.config_key, int(channel.id)), caller="channel_registry")
    logger.info("%s 已設定為 %s (ID: %s)", setting.label, getattr(channel, "name", "?"), channel.id)
    if setting.on_set is None:
        return ""
    note = await setting.on_set(ChannelSetContext(guild=guild, channel=channel, config=config, bot=bot))
    return note or ""


async def unbind(setting: ChannelSetting, *, bot: Any, guild: discord.Guild) -> Unbound:
    """解除綁定：刪掉那個 key（各功能讀到沒綁就靜默），本來有綁、登記了 on_unbind 就接著跑它。
    回原本的頻道 id 與解除後動作的一句；寫不進去丟 `ConfigWriteError`，什麼都沒改。"""
    if not setting.config_key:
        return Unbound(None)
    previous = await bound_channel_id(setting)
    await ChannelConfig.update_config(lambda c: c.pop(setting.config_key, None), caller="channel_registry")
    logger.info("%s 已解除綁定（原本 %s）", setting.label, previous)
    if previous is None or setting.on_unbind is None:
        return Unbound(previous)
    return Unbound(previous, await setting.on_unbind(ChannelUnbindContext(guild=guild, channel_id=previous, bot=bot)))


# ════════════════════════════ 功能登記 ════════════════════════════
# 順序即選單顯示順序，與重構前一致。

register_channel(
    "交易頻道",
    discord.ChannelType.forum,
    "trade_forum_channel_id",
    color=discord.Color.blue(),
    desc="交易記錄頻道",
)

register_channel(
    "交易紀錄封存",
    discord.ChannelType.forum,
    "archive_channel_id",
    color=discord.Color.dark_grey(),
    desc="交易紀錄封存頻道",
)

register_channel(
    "論壇文章頻道",
    discord.ChannelType.forum,
    "forum_article_channel_id",
    color=discord.Color.gold(),
    desc="自動發布論壇文章的論壇頻道",
)

register_channel(
    "購物車交付",
    discord.ChannelType.text,
    "cart_delivery_channel_id",
    color=discord.Color.green(),
    desc="購物車交付通知頻道",
)


# ── 商品上架論壇：設定完自動發置頂的上架說明（行為依賴 ShopCommands cog）──
@register_channel(
    "商品上架論壇",
    discord.ChannelType.forum,
    "shop_forum_channel_id",
    color=discord.Color.gold(),
    desc="觀星者上架商品的論壇（綁定後自動發置頂的上架說明）",
)
async def _on_set_shop(ctx: ChannelSetContext) -> Optional[str]:
    cog = ctx.bot.get_cog("ShopCommands")
    shop = getattr(cog, "shop", None)
    if shop is None:
        return "\n⚠️ 商品上架模組尚未載入，置頂的上架說明沒有發"
    try:
        return "\n" + await shop.ensure_guide(ctx.channel)
    except Exception as e:
        logger.error(f"設定商品上架論壇後發置頂上架說明失敗: {e}", exc_info=True)
        return "\n⚠️ 置頂的上架說明發送失敗，請確認 bot 在這個論壇有發文、管理貼文的權限後再綁定一次。"

# ── 乾爹頻道：綁定後自動發面板與置頂的說明、解除後收掉（行為依賴 SponsorCommands cog；key 跟 sponsor_store 的
#    SPONSOR_CHANNEL_KEY 同一個，測試對過）──
async def _on_unbind_sponsor(ctx: ChannelUnbindContext) -> str:
    cog = ctx.bot.get_cog("SponsorCommands")
    if cog is None:
        return "⚠️ 乾爹功能模組尚未載入，面板與置頂的說明沒有刪。"
    try:
        return await cog.remove_panel(ctx.guild, ctx.channel_id)
    except Exception as e:   # 邊界：key 已經刪了，收面板失敗只回附註、不讓解除綁定失敗
        logger.error(f"解除乾爹頻道後刪面板失敗: {e}", exc_info=True)
        return "⚠️ 面板與置頂的說明沒有刪掉，請到原本的頻道手動刪除。"


@register_channel(
    "乾爹頻道",
    discord.ChannelType.text,
    "sponsor_channel_id",
    color=discord.Color.magenta(),
    desc="加成伺服器乾爹專屬功能：放面板、開私人討論串的頻道（綁定後自動發面板與置頂的說明，解除時刪掉）",
    on_unbind=_on_unbind_sponsor,
)
async def _on_set_sponsor(ctx: ChannelSetContext) -> Optional[str]:
    cog = ctx.bot.get_cog("SponsorCommands")
    if cog is None:
        return "\n⚠️ 乾爹功能模組尚未載入，面板沒有發"
    try:
        return "\n" + await cog.post_panel(ctx.channel)
    except Exception as e:
        logger.error(f"設定乾爹頻道後發面板失敗: {e}", exc_info=True)
        return "\n⚠️ 面板發送失敗，請確認 bot 在這個頻道有檢視頻道、發送訊息、讀取訊息歷史、釘選訊息、建立私人討論串的權限後再綁定一次。"


register_channel(
    "官方文章更新",
    discord.ChannelType.text,
    "article_monitor_channel_id",
    color=discord.Color.orange(),
    desc="自動發送官方最新文章的頻道",
)


# ── Telegram 路由：先輸入來源，再選目標頻道（表單與頻道清單在 commands.channel_panel，這裡只管寫入）──
async def _add_telegram_route(source_key: str, channel_id: int) -> str:
    """把一個目標頻道加進這個來源的路由；同一個頻道不重複。回面板上要講的結果；寫不進去丟 ConfigWriteError。"""
    def add_route(config: dict) -> None:
        routes = telegram_routes(config)
        ids = routes.get(source_key, [])
        if channel_id not in ids:
            ids.append(channel_id)
        routes[source_key] = ids
        config["telegram_channel_routes"] = routes

    config = await ChannelConfig.update_config(add_route, caller="channel_registry")
    count = len(config["telegram_channel_routes"][source_key])
    logger.info("Telegram 路由 %s 加入頻道 %s（目前 %s 個）", source_key, channel_id, count)
    return f"✅ 已新增 Telegram 路由：`{source_key}` → <#{channel_id}>（目前目標頻道數：{count}）"


def _describe_telegram_routes(config: dict) -> str:
    """面板上的現況：每條來源轉到哪些頻道。"""
    routes = telegram_routes(config)
    if not routes:
        return "（還沒有路由）"
    return "、".join(f"{source} → " + ("、".join(f"<#{cid}>" for cid in ids) or "（沒有頻道）")
                     for source, ids in routes.items())


register_custom(
    "Telegram 路由設定",
    color=discord.Color.teal(),
    desc="先輸入 Telegram 來源（名稱/chat_id），再選要轉發到的 Discord 文字頻道；同一個來源再設一次就多一個頻道",
    describe=_describe_telegram_routes,
    input=InputSpec(
        label="Telegram 來源（名稱或 chat_id）",
        placeholder="例如：Seele_WW_leak、@Seele_WW_leak、-1001234567890",
        pick_type=discord.ChannelType.text,
        max_length=128,
        normalize=lambda text: normalize_channel_identifier(text.strip()).lower(),
    ),
)(_add_telegram_route)

# 夜間資料庫收集問答時跳過的頻道（成人、管理頻道）；私人討論串由 knowledge_channel_excluded 一律擋、乾爹串在收的那一頭擋，
# 不用列在這裡。
register_list(
    "夜間不讀的頻道",
    KNOWLEDGE_EXCLUDE_KEY,
    pick_types=(discord.ChannelType.text, discord.ChannelType.news, discord.ChannelType.forum,
                discord.ChannelType.voice, discord.ChannelType.stage_voice, discord.ChannelType.category),
    color=discord.Color.dark_grey(),
    desc="夜間資料庫收集問題時不讀這些頻道；選分類＝整個分類都不讀，再選一次就拿掉",
)


# ── 自我介紹頻道：設定完自動發填寫面板（行為依賴 ManagementCommands cog）──
@register_channel(
    "自我介紹頻道",
    discord.ChannelType.text,
    "intro_channel_id",
    color=discord.Color.purple(),
    desc="使用者填寫自我介紹的頻道",
)
async def _on_set_intro(ctx: ChannelSetContext) -> Optional[str]:
    cog = ctx.bot.get_cog("ManagementCommands")
    if cog is None:
        return "\n⚠️ ManagementCommands Cog 尚未載入，面板未自動發送"
    try:
        panel_message, deleted_old = await cog.intro_panel.bump(ctx.channel)
        note = f"\n🤖 已自動發送填寫面板:{panel_message.jump_url}"
        if deleted_old:
            note += "\n🧹 舊頻道面板已刪除。"
        return note
    except Exception as e:
        logger.error(f"設定自我介紹頻道後自動發送面板失敗: {e}", exc_info=True)
        return "\n⚠️ 自動發送面板失敗，系統會在下一次有人送出表單時自動重新 bump。"


register_channel(
    "音樂語音頻道",
    discord.ChannelType.voice,
    "music_voice_channel_id",
    color=discord.Color.red(),
    desc="音樂機器人掛機與點歌的語音頻道",
)

register_channel(
    "幽靈點名頻道",
    discord.ChannelType.text,
    "rollcall_channel_id",
    color=discord.Color.dark_orange(),
    desc="幽靈點名訊息發到的文字頻道（管理面板在群主私訊）",
)


# 有後續動作：設定完自動部署社群查詢面板（行為就寫在它旁邊）。
@register_channel(
    "社群查詢頻道",
    discord.ChannelType.text,
    "community_lookup_channel_id",
    color=discord.Color.teal(),
    desc="社群 ID 查詢（PTT / 巴哈）的面板頻道",
)
async def _on_set_community_lookup(ctx: ChannelSetContext) -> Optional[str]:
    community_cog = ctx.bot.get_cog("CommunityLookupCommands")
    if community_cog is None:
        return "\n⚠️ CommunityLookupCommands Cog 尚未載入，面板未自動部署"
    try:
        # 頻道在呼叫 hook 之前就已寫進設定檔，cog 內 get_panel_channel 讀得到新頻道
        panel_message, deleted_old = await community_cog.panel.bump(ctx.channel)
        note = f"\n🤖 已自動部署社群查詢面板：{panel_message.jump_url}"
        if deleted_old:
            note += "\n🧹 舊頻道面板已刪除。"
        return note
    except Exception as e:
        logger.error(f"設定社群查詢頻道後自動部署面板失敗: {e}", exc_info=True)
        return "\n⚠️ 自動部署面板失敗，可稍後手動重發"


# 純綁定文字頻道（無後續動作）；爬蟲本體之後讀這個 key 發送。
# key 用「主題（硬體）」而非站名，之後可再接多個硬體新聞來源共用同一頻道。
register_channel(
    "系統設備新知",
    discord.ChannelType.text,
    "hardware_news_channel_id",
    color=discord.Color.blue(),
    desc="自動發送IT快訊（系統設備／硬體新知）的文字頻道",
)


# 功能二「AI 偶爾插話 / 閒聊」白名單頻道（純綁定）；ambient_reply 之後讀這個 key。
# 只在此頻道內 AI 才會自發冒泡 + @ 必回；未設定則整個功能靜默。
register_channel(
    "AI 插話頻道",
    discord.ChannelType.text,
    "ambient_chat_channel_id",
    color=discord.Color.magenta(),
    desc="AI 會在此頻道偶爾插話閒聊；被 @ 一定回（功能二）",
)

# AI 每日日記頻道（純綁定）；ambient_diary 每天 00:00 在此頻道用琇紫口吻寫一段當天感想。
# 回顧的社交來源預設＝上面的插話頻道；未設定則整個日記功能靜默。
register_channel(
    "AI 日記頻道",
    discord.ChannelType.text,
    "ai_diary_channel_id",
    color=discord.Color.dark_purple(),
    desc="AI 每天凌晨在此頻道寫一段當天的日記感想",
)

# 新成員歡迎訊息（純綁定）；member_welcome 在有人加入時讀這個 key 發送。
# 未設定則整個功能靜默。
register_channel(
    "歡迎頻道",
    discord.ChannelType.text,
    "welcome_channel_id",
    color=discord.Color.green(),
    desc="新成員加入時自動發送歡迎訊息的文字頻道",
)


# 週期活動提醒（深塔／海墟）；綁定當下自動建立訂閱身份組並發出訂閱面板。
# 未設定則整個提醒功能靜默（排程照跑但不發）。
@register_channel(
    "週期提醒頻道",
    discord.ChannelType.text,
    "periodic_reminder_channel_id",
    color=discord.Color.gold(),
    desc="深塔／海墟重置提醒與訂閱面板的文字頻道",
)
async def _on_set_periodic_reminder(ctx: ChannelSetContext) -> Optional[str]:
    cog = ctx.bot.get_cog("PeriodicReminderCommands")
    if cog is None:
        return "\n⚠️ PeriodicReminderCommands Cog 尚未載入，面板未自動部署"
    try:
        role = await cog.ensure_role(ctx.guild)
        panel_message, deleted_old = await cog.panel.bump(ctx.channel)
        note = f"\n🔔 訂閱身份組：{role.mention}\n🤖 已發出訂閱面板：{panel_message.jump_url}"
        if deleted_old:
            note += "\n🧹 舊面板已刪除。"
        return note
    except Exception as e:
        logger.error(f"設定週期提醒頻道後部署面板失敗: {e}", exc_info=True)
        return "\n⚠️ 建立身份組或發送面板失敗，下一次發提醒時會再試一次。"
