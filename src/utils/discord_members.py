"""Discord 的人與權限：取伺服器成員（快取沒有再問 API）、找能收訊息的對象、誰是群主、指令與按鈕的權限檢查。

架構定位：基礎層（utils）裡的 Discord 工具（登記在 `test_layering.DISCORD_HELPERS_IN_BASE`），只依賴 discord.py 與
  `utils.utils`（安全回覆、config.json 的位置）。
  上層：各指令模組（權限檢查）、交易與商品（身分組、顯示暱稱）、關鍵字清單、供應方的價格表、論壇貼文擁有者、私訊通知、插話的被罵應對（群主 id）。
  下層：discord.py 的快取與 REST；`config.json` 的 `role_mapping`。

介面：
- `resolve_member(guild, user_id)`：先查成員快取、沒有再 `fetch_member`；不在伺服器（已離開）、沒權限、其他 HTTP 錯誤都回 None。
- `resolve_user(bot, user_id, guild=)`：先當成員找（上面那支），不是成員再查 bot 的使用者快取、最後 `fetch_user`；都沒有回 None。
- `bot_owner_id()`：群主的使用者 id（環境變數 `OWNER_ID`；沒設是 0，誰都不是）。
- `guild_allowed(guild)`：bot 能不能在這個伺服器做事（擁有者是群主才算；沒設群主一律算可以；剛連上、資料還沒到的空殼算不行）。
- `guild_loading(guild)`：快取裡的伺服器還是空殼（剛連上、資料還沒到）：分不出是誰的，「別人的伺服器」那套流程也要跳過它。
- `interaction_refusal(interaction)`：這次互動（斜線指令、按鈕、表單）不能處理時回給對方的那句，能處理回 None：私訊放行；
  在伺服器裡要 bot 真的在那個伺服器（快取查得到）、而且擁有者是群主，不行回 `FOREIGN_GUILD`；快取裡那個伺服器還是空殼
  時回 `GUILD_LOADING`。`discord_bot.GuardedTree` 與 `require_access` 都用它。
- `FOREIGN_GUILD_IDLE`、`GUILD_ACCESS_CHOICES`：給群主看的，機器人在別人的伺服器做什麼、「留著」「退出」各是什麼
  （私訊通知與主控台的「別人的伺服器」共用）。
- `served_guilds(client)`：bot 服務的伺服器；跑遍伺服器、拿主伺服器的地方用它，不直接用 `client.guilds`。
- `main_guild(client)`：主伺服器（`served_guilds` 的第一個，沒有回 None）：每天的維護、夜間資料庫用它。
- `check_role(user, required_role)`：使用者有沒有 `config.json` `role_mapping` 裡那個身分組；群主自動通過。
- `require_access(interaction, owner_only=, admin_only=, required_role=, permission=, allow_dm=, sponsor_only=)`：這個人能不能在這裡做這個操作；
  不行就自己回一則只有本人看得到的訊息、回 False，呼叫端直接 return。不帶參數＝最低要求：在伺服器裡、不是私訊、
  不是別人的伺服器（`interaction_refusal`）。
  `allow_dm=True` 只放行私訊裡的群主（`owner_only`）：管理主控台的按鈕與指令在私訊裡用；其他條件要看身分組與頻道權限，私訊裡沒有這些。
- `is_sponsor(member)`：是不是乾爹（加成伺服器乾爹專屬功能的資格）：正在加成伺服器，或是群主。
  `require_access(sponsor_only=True)` 用它，不是乾爹就回「這是加成伺服器乾爹專屬功能」。
- `visible_channel_ids(guild, member)`：這個人看得到的頻道與討論串 id（字串）。給「只能轉述對方看得到的內容」的地方用
  （/askai 的聊天紀錄搜尋）：bot 看得到全部頻道，但不能替看不到的人轉述。
- `home_guild(interaction)`：這次操作指的是哪個伺服器：在伺服器裡就是那個；私訊裡用 bot 服務的唯一伺服器，不只一個就回 None。
  回 None 時給使用者的那句用 `no_home_guild_reason(client)`（剛連上、資料還沒到時是請稍等，不是 `NO_HOME_GUILD`）。
- 身分組清單（面板上「選幾個身分組加進或拿掉某個設定」共用）：`role_name(guild, id)`（不存在的印「未知（ID: …）」）、
  `roles_by_position(guild, ids)`（照高低排、不存在的最後）、`addable_role_ids(guild, current)`（還沒設定的、由高到低、@everyone 不算）、
  `role_select_options(guild, ids)`（選單選項）、`role_ids_changed(current, picked, mode)`（送出時真的會變的那些）、
  `role_ids_after(ids, mode, picked)`（加進或拿掉之後的清單）。
  全專案的管理員限制都走它（守衛擋 `has_permissions`：它擋下時回英文錯誤還記一筆 ERROR）。
  `require_` 表示不符合會擋下並告訴對方；`check_` 留給只回是或否的 `check_role`。

規則：
- 全專案取成員只走這裡（守衛擋自己 `guild.fetch_member`）：快取偶爾拿不到人（接單曾因此失敗），快取沒有不等於不在伺服器，
  一定要再問一次 API。點名刻意只用 API（快取漏人會把還在的人誤判成離開而踢掉），是合理例外。

例外與決策：
- 只服務群主擁有的伺服器（`guild_allowed`）：權限都看「在這個伺服器」的身分，別人把 bot 拉進他的伺服器，在那裡就是
  管理員，限管理員的指令、從我們聊天整理出來的東西都會被他拿到。被拉進別人的伺服器不自動退出：私訊群主、由群主按
  「留著」或「退出」（`commands.owner_alert_commands`）；留著也一樣不服務。事件在 `discord_bot.MyBot.dispatch` 就丟掉、
  斜線指令在 `discord_bot.GuardedTree` 擋，這裡再擋一次按鈕與指令（各功能的權限檢查都走這支）。不另外設白名單：
  群主擁有的伺服器就是自己的。
- 互動的伺服器照 bot 的快取認（`interaction_refusal`），不看互動帶的 `interaction.guild`：只裝了指令、bot 本人不在的
  伺服器，互動照樣進得來，那時的 `interaction.guild` 是 Discord 給的部分資料、沒有擁有者，`guild_allowed` 會當成可以。
- 剛連上 Discord（READY 到各伺服器的資料送到之間的幾秒）快取裡的伺服器是空殼：`unavailable` 是 True、擁有者是 None。
  這時分不出是誰的伺服器，`guild_allowed` 先算不行（事件、跑遍伺服器、主伺服器都不碰它）；互動回「請過幾秒再試」，
  不說成別人的伺服器：自己的伺服器這幾秒也是空殼。
- `is_sponsor` 看成員的 `premium_since` 與 Discord 管理的加成身分組（`guild.premium_subscriber_role`），不看身分組名字：
  管理員改名、或手動發一個同名的身分組都會判錯。每次用到都現查，取消加成就自動失去資格。群主也算乾爹（測得到、
  花費記在自己名下）。
- `visible_channel_ids` 只看快取：封存的討論串不在快取裡、算不出誰看得到，一律不算；私人討論串只算開串的人與能管理
  討論串的人（被邀請進去的成員要另外抓名單，寧可少給）。不是成員物件（例如私訊裡的使用者）回空集合。
- 快取優先而不是 API 優先：bot 開著 members intent，成員改暱稱、離開都會經 gateway 事件更新快取，資料不會舊；
  快取命中就省兩次 API，沒命中走的 API 和 API 優先一樣。
"""
from __future__ import annotations

import json
import logging
import os
from typing import Optional

import discord

from utils.utils import CONFIG_FILE, safe_send_interaction_message

logger = logging.getLogger(__name__)


async def resolve_member(guild, user_id, *, raise_errors: bool = False) -> discord.Member | None:
    """伺服器成員：先查快取、沒有再向 API 查；不在、沒權限、出錯都回 None。
    raise_errors=True：只有「不在伺服器」回 None，沒權限與 5xx 往外丟（呼叫端要分得出「不在了」和「晚點再試」時用）。"""
    if guild is None or not user_id:
        return None
    member = guild.get_member(int(user_id))
    if member is not None:
        return member
    try:
        return await guild.fetch_member(int(user_id))
    except discord.NotFound:
        logger.warning("成員 %s 不在伺服器（可能已離開）", user_id)
    except discord.Forbidden:
        if raise_errors:
            raise
        logger.warning("沒有權限查成員 %s", user_id)
    except discord.HTTPException as exc:
        if raise_errors:
            raise
        logger.warning("向 API 查成員 %s 失敗：%s", user_id, exc)
    return None


async def resolve_user(bot, user_id: int, *, guild: discord.Guild = None):
    """任何能收訊息的對象（Member 或 User）：先當伺服器成員找，不是成員才退到 bot 的使用者快取與 API。"""
    user = await resolve_member(guild, user_id)
    if user is None:
        user = bot.get_user(user_id)
    if user is None:
        try:
            user = await bot.fetch_user(user_id)
        except (discord.NotFound, discord.Forbidden):
            pass
        except discord.HTTPException as exc:
            logger.warning("fetch_user 錯誤，ID: %s：%s", user_id, exc)

    if user is None:
        logger.warning("所有方法均無法取得使用者，ID: %s", user_id)
    return user


def bot_owner_id() -> int:
    """擁有者（群主）的 Discord 使用者 ID：環境變數 `OWNER_ID`；沒設是 0，誰都不是擁有者。"""
    return int(os.getenv('OWNER_ID', '0'))


#: 別人的伺服器裡用指令、按按鈕時回的那句
FOREIGN_GUILD = "這個機器人只在群主的伺服器提供服務。"
#: 給群主看的：機器人在別人的伺服器裡做什麼、「留著」「退出」各是什麼（私訊通知與主控台的清單共用，說法才不會分岔）
FOREIGN_GUILD_IDLE = f"什麼都不做：指令一律回「{FOREIGN_GUILD}」，訊息不讀、不存。"
GUILD_ACCESS_CHOICES = "「留著」：機器人待在那邊，但一樣不提供任何服務，之後不再提醒。「退出」：機器人離開那個伺服器。"
#: 剛連上、伺服器的資料還沒到時（快取裡是空殼）回的那句：自己的伺服器這幾秒也是空殼，不能說成別人的
GUILD_LOADING = "機器人剛連上伺服器，請過幾秒再試。"


def guild_loading(guild) -> bool:
    """快取裡的伺服器還是空殼：剛連上時 Discord 先只給 id，`unavailable` 是 True、擁有者是 None，資料晚幾秒才到。
    只認真的 True：測試的假物件沒有這個欄位（或是 Mock），照舊不算空殼。"""
    return getattr(guild, "unavailable", False) is True and getattr(guild, "owner_id", None) is None


def guild_allowed(guild) -> bool:
    """bot 能不能在這個伺服器做事：伺服器的擁有者是群主才算。

    權限檢查看的是「在這個伺服器」的身分，別人把 bot 拉進自己的伺服器，在那裡就是管理員，限管理員的指令、
    人格整理的結果都會被他拿到，所以別人的伺服器一律不服務。沒設群主（`OWNER_ID` 是 0）時分不出誰的伺服器，
    一律算可以：不然每個伺服器都會被當成別人的。私訊（None）不在這裡管。

    擁有者是 None 的有三種：剛連上、資料還沒到的空殼（`unavailable` 是 True）算不行，分不出是誰的；互動帶的伺服器
    （Discord 給的部分資料，只裝了指令、bot 不在的伺服器也是這種）與測試的假物件算可以。所以互動不拿
    `interaction.guild` 來問這裡，一律走 `interaction_refusal`。
    """
    owner_id = bot_owner_id()
    if guild is None or not owner_id:
        return True
    guild_owner = getattr(guild, "owner_id", None)
    if guild_owner is None:
        return not guild_loading(guild)
    return guild_owner == owner_id


def interaction_refusal(interaction) -> Optional[str]:
    """這次互動（斜線指令、按鈕、表單）不能處理時回給對方的那句，能處理回 None。私訊放行；在伺服器裡要 bot 真的在
    那個伺服器（`client.get_guild` 查得到），而且那個伺服器的擁有者是群主（`guild_allowed`），不然回 `FOREIGN_GUILD`；
    快取裡那個伺服器還是空殼（剛連上）時回 `GUILD_LOADING`。

    不拿互動帶的 `interaction.guild` 判斷：只裝了指令、bot 本人不在的伺服器，那是 Discord 給的部分資料建出來的，沒有
    擁有者，`guild_allowed` 會當成可以，那邊的人就能用 /askai、帶出這裡的人設與知識。
    """
    guild_id = getattr(interaction, "guild_id", None)
    if not isinstance(guild_id, int):
        # 私訊：沒有伺服器 id，互動上也沒有伺服器（`guild_allowed(None)` 放行）
        return None if guild_allowed(getattr(interaction, "guild", None)) else FOREIGN_GUILD
    guild = interaction.client.get_guild(guild_id)
    if guild is not None and guild_allowed(guild):
        return None
    return GUILD_LOADING if guild is not None and guild_loading(guild) else FOREIGN_GUILD


def served_guilds(client) -> list:
    """bot 服務的伺服器（`guild_allowed` 的那些）：要「跑遍每個伺服器」或「拿主伺服器」的地方一律用它，不直接用
    `client.guilds`（別人把 bot 拉進去的伺服器也在裡面，排第一個時每天的維護會跑在它身上）。"""
    return [guild for guild in (getattr(client, "guilds", None) or []) if guild_allowed(guild)]


def main_guild(client):
    """主伺服器：bot 服務的伺服器（`served_guilds`）的第一個，一個都沒有回 None。每天的維護、夜間資料庫（群內用語的佐證
    只算這裡的訊息）都跑在它身上。私訊裡「這次指的是哪個伺服器」用 `home_guild`：服務的不只一個時那邊不猜。"""
    guilds = served_guilds(client)
    return guilds[0] if guilds else None


async def check_role(user, required_role: str = None) -> bool:
    """
    檢查使用者是否具有特定角色

    Args:
        user: Discord 使用者或成員對象
        required_role: 所需的角色名稱（例如 'Trader' 或 'Moderator'）

    Returns:
        bool: 使用者是否具有所需角色
    """
    if required_role:
        owner_id = bot_owner_id()
        if user.id == owner_id:
            logger.info(f'使用者 {user.name} 是 owner，自動通過角色權限檢查')
            return True
        config_file = CONFIG_FILE
        if os.path.exists(config_file):
            try:
                with open(config_file, 'r') as f:
                    config = json.load(f)
                    allowed_role_ids = config.get("role_mapping", {}).get(required_role, [])
                    if allowed_role_ids:  # 檢查是否有設定任何身份組 ID
                        user_roles = [role.id for role in user.roles] if hasattr(user, 'roles') else []
                        if any(role_id in user_roles for role_id in allowed_role_ids):
                            return True
                        else:
                            logger.info(f'使用者 {user.name} 嘗試使用需要 {required_role} 角色的功能，已被拒絕')
                            return False
            except json.JSONDecodeError as e:
                logger.error(f"無法讀取 {config_file}，JSON 解碼錯誤: {str(e)}")
            except Exception as e:
                logger.error(f"讀取 {config_file} 時發生未知錯誤: {str(e)}")
        return False  # 如果配置文件不存在或角色未定義，則拒絕訪問
    return True

# require_access(permission=...) 不通過時給使用者看的權限名稱
_PERMISSION_NAMES = {"manage_messages": "管理訊息"}
#: require_access(sponsor_only=True) 不是乾爹時的回話
NOT_SPONSOR = "這是加成伺服器乾爹專屬功能：加成這個伺服器之後就能用。"


def is_sponsor(member) -> bool:
    """這個人是不是乾爹：正在加成伺服器（`premium_since`，或身上有 Discord 管理的加成身分組），或是群主。"""
    if not isinstance(member, discord.Member):
        return False
    owner_id = bot_owner_id()
    if owner_id and member.id == owner_id:
        return True
    if member.premium_since is not None:
        return True
    booster_role = getattr(member.guild, "premium_subscriber_role", None)
    return booster_role is not None and booster_role in member.roles


#: home_guild 回 None（私訊裡 bot 不只在一個伺服器）時給使用者的回話；各指令模組經 `no_home_guild_reason` 拿
NO_HOME_GUILD = "bot 不只在一個伺服器裡，請到伺服器裡用 /server_manager 操作。"


def no_home_guild_reason(client) -> str:
    """`home_guild` 回 None 時給使用者的那句：剛連上、伺服器的資料還沒到（有空殼、還沒有服務的伺服器）時請對方稍等
    （`GUILD_LOADING`），其他情況是 `NO_HOME_GUILD`。各指令模組都用這一支，不自己挑。"""
    guilds = list(getattr(client, "guilds", None) or [])
    if not served_guilds(client) and any(guild_loading(guild) for guild in guilds):
        return GUILD_LOADING
    return NO_HOME_GUILD


def visible_channel_ids(guild, member) -> set[str]:
    """這個人看得到的頻道與討論串 id（字串）：頻道看 `view_channel` 權限；討論串要看得到上層頻道，
    私人討論串另外要是開串的人或能管理討論串。只看快取，封存的討論串不算。"""
    if guild is None or not isinstance(member, discord.Member):
        return set()
    visible: set[str] = set()
    for channel in getattr(guild, "channels", None) or []:
        if isinstance(channel, discord.CategoryChannel):
            continue
        if channel.permissions_for(member).view_channel:
            visible.add(str(channel.id))
    for thread in getattr(guild, "threads", None) or []:
        parent = thread.parent
        if parent is None or str(parent.id) not in visible:
            continue
        if thread.type == discord.ChannelType.private_thread and thread.owner_id != member.id \
                and not parent.permissions_for(member).manage_threads:
            continue
        visible.add(str(thread.id))
    return visible


def home_guild(interaction: discord.Interaction) -> discord.Guild | None:
    """這次操作指的是哪個伺服器：在伺服器裡就是那個；私訊裡用 bot 服務的唯一伺服器（`served_guilds`），不只一個就回 None
    （請對方到伺服器裡操作）。別人把 bot 拉進去的伺服器不算，不然私訊裡就分不出是哪個。"""
    if interaction.guild is not None:
        return interaction.guild
    guilds = served_guilds(interaction.client)
    return guilds[0] if len(guilds) == 1 else None


async def require_access(interaction: discord.Interaction, owner_only: bool = False, admin_only: bool = False,
                         required_role: str = None, permission: str = None, allow_dm: bool = False,
                         sponsor_only: bool = False) -> bool:
    """
    這個人能不能在這裡做這個操作：不行就自己回一則只有本人看得到的訊息並回 False。依序看在不在伺服器、群主或管理員、
    這個頻道的 Discord 權限、config.json 對應的身分組。

    Args:
        interaction: Discord 互動物件
        owner_only: 是否僅限擁有者使用
        admin_only: 是否僅限管理員使用
        required_role: 所需的角色名稱（例如 'Trader' 或 'Moderator'）
        permission: 所需的 Discord 權限（例如 'manage_messages'）。看的是**這個頻道**解析過覆寫的權限
            （`interaction.permissions`，thread 繼承母頻道）；`OWNER_ID` 自動通過，跟 check_role 一致
        allow_dm: 私訊裡也放行，但只放群主：私訊裡沒有身分組與頻道權限可看，所以不管原本要求的是群主、管理員還是
            哪個權限，私訊裡一律只有群主過得了（管理主控台的指令與按鈕用）
        sponsor_only: 只給乾爹（`is_sponsor`：正在加成伺服器，或群主）

    Returns:
        bool: 是否通過權限檢查
    """
    # 檢查是否在伺服器中使用
    if not interaction.guild:
        if allow_dm:
            owner_id = bot_owner_id()
            if owner_id and interaction.user.id == owner_id:
                return True
            await safe_send_interaction_message(interaction, "❌ 此命令僅限指定擁有者使用！", ephemeral=True)
            logger.info(f'使用者 {interaction.user} 在私人訊息裡嘗試使用僅限擁有者的命令，已被拒絕')
            return False
        await safe_send_interaction_message(interaction, "此命令只能在伺服器中使用，無法在私人訊息中使用。", ephemeral=True)
        logger.info(f'使用者 {interaction.user} 嘗試在私人訊息中使用命令，已被拒絕')
        return False

    # 別人的伺服器：那裡的管理員不是我們的管理員，按鈕、指令一律不處理（剛連上、伺服器資料還沒到時請對方稍等）
    refusal = interaction_refusal(interaction)
    if refusal is not None:
        await safe_send_interaction_message(interaction, refusal, ephemeral=True)
        logger.warning("使用者 %s 在伺服器 %s 的操作已擋下：%s", interaction.user,
                       getattr(interaction, "guild_id", None) or getattr(interaction.guild, "id", None), refusal)
        return False

    # 檢查擁有者權限（最高優先級）
    if owner_only:
        owner_id = bot_owner_id()
        if interaction.user.id != owner_id:
            await safe_send_interaction_message(interaction, "❌ 此命令僅限指定擁有者使用！", ephemeral=True)
            logger.info(f'使用者 {interaction.user} 嘗試使用僅限擁有者的命令，已被拒絕')
            return False

    # 檢查管理員權限
    elif admin_only:
        if not interaction.user.guild_permissions.administrator:
            await safe_send_interaction_message(interaction, "❌ 此命令僅限管理員使用！", ephemeral=True)
            logger.info(f'使用者 {interaction.user} 嘗試使用僅限管理員的命令，已被拒絕')
            return False

    # 檢查 Discord 權限
    if permission:
        owner_id = bot_owner_id()
        if not (getattr(interaction.permissions, permission, False) or interaction.user.id == owner_id):
            name = _PERMISSION_NAMES.get(permission, permission)
            await safe_send_interaction_message(interaction, f"❌ 需要「{name}」權限才能操作。", ephemeral=True)
            logger.info(f'使用者 {interaction.user} 沒有 {permission} 權限，已被拒絕')
            return False

    # 檢查角色權限
    if required_role:
        if not await check_role(interaction.user, required_role):
            await safe_send_interaction_message(interaction, f"❌ 此命令僅限具有 {required_role} 角色的使用者使用！", ephemeral=True)
            return False

    if sponsor_only and not is_sponsor(interaction.user):
        await safe_send_interaction_message(interaction, NOT_SPONSOR, ephemeral=True)
        logger.info(f'使用者 {interaction.user} 不是乾爹，已被拒絕')
        return False

    return True


# ── 身分組清單：點名的目標／排除身分組、角色管理的 Trader／Moderator 都是「一個設定對應幾個身分組」，畫面與寫法共用這幾支 ──

def role_name(guild, role_id: int) -> str:
    """身分組名稱；已經不存在的印「未知（ID: …）」（設定檔裡留著被刪掉的身分組是常態）。"""
    role = guild.get_role(int(role_id)) if guild is not None else None
    return role.name if role else f"未知（ID: {role_id}）"


def roles_by_position(guild, role_ids) -> list[int]:
    """照伺服器裡的高低排（高的在前）；已經不存在的排最後。"""
    def position(rid: int) -> int:
        role = guild.get_role(int(rid))
        return role.position if role else -1
    return sorted((int(rid) for rid in role_ids), key=position, reverse=True)


def addable_role_ids(guild, current) -> list[int]:
    """還沒在清單裡的身分組，由高到低；@everyone 不算。"""
    taken = {int(rid) for rid in current}
    return [r.id for r in sorted(guild.roles, key=lambda r: r.position, reverse=True)
            if not r.is_default() and r.id not in taken]


def role_select_options(guild, role_ids) -> list[discord.SelectOption]:
    """身分組選單的選項：名稱當標籤、ID 當說明（私訊裡 Discord 原生的身分組選單列不出東西，清單由 bot 自己列）。"""
    return [discord.SelectOption(label=role_name(guild, rid)[:100], value=str(rid), description=f"ID: {rid}", emoji="🎭")
            for rid in role_ids]


def role_ids_changed(current, picked, mode: str) -> list[int]:
    """勾好送出時真的會變的那些：新增只算還不在清單裡的、移除只算還在的（別人同時改過設定也不會把畫面講錯）。"""
    taken = {int(rid) for rid in current}
    adding = mode == "add"
    return [int(rid) for rid in picked if (int(rid) not in taken) == adding]


def role_ids_after(ids, mode: str, picked) -> list[int]:
    """把這幾個身分組加進或拿掉清單：新增不重複、移除只拿掉指定的、其餘順序照舊；設定檔裡不是清單的值當空清單。"""
    current = [int(rid) for rid in ids] if isinstance(ids, list) else []
    if mode == "add":
        for rid in picked:
            if int(rid) not in current:
                current.append(int(rid))
        return current
    wanted = {int(rid) for rid in picked}
    return [rid for rid in current if rid not in wanted]
