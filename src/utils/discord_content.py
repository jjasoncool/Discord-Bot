"""Discord 的共用工具：發文、切長文、換畫面、論壇標籤、上傳上限這類各功能都要用、跟功能本身無關的寫法。

架構定位：基礎層（`utils/`），列在分層守衛的 `DISCORD_HELPERS_IN_BASE`，可以 import discord，不依賴其他層。
  - 上層（誰呼叫）：轉發來源（官網、巴哈、PTT、FB、Telegram）、交易與商品市集、社群查詢、AI 插話與日記、
    /askai（回答、高階做檔的交檔處）、乾爹串、主控台與各種面板（`commands/`）、面板置底（`utils.panel_bump`）。
  - 下層（呼叫誰）：discord.py；aiohttp 只拿來認連線錯誤。

介面：
  - `attachment_files`：依序將檔名與內容轉成交付用的附件，每次交付都可重建。
  - 發文：`post_to_channel`（論壇／文字頻道自動分流、附件分批、失敗退純文字）、`send_model_text`（模型寫的文字：切段、不 @ 任何人，要 @ 的人由呼叫端指定）。
  - 長文：`split_message`、`DISCORD_MESSAGE_LIMIT`。
  - 回覆：`ReplySender(channel, targets, log=)`（回覆一串回覆對象中第一則還在的，可當 `send_model_text` 的送出函式）、
    `reply_target_gone(exc)`（Discord 說要回覆的那則不在了）、`sent_ids(messages)`（送出去的那幾則的 id）。
  - 讀訊息：`referenced_message(channel, reference, cached=, what=, log=)`（回覆指到的那則：Discord 一起附上的、呼叫端
    手上的（`cached(id)`），都沒有才讀一次；已刪、讀不到回 None）、`message_by_id(channel, message_id, cached=, what=,
    log=)`（只有 id 時）。
  - 畫面：`edit_screen`、`guarded_screen`、`layout_text`、`message_custom_ids`。
  - 刪訊息：`delete_message(channel, message_id, what=, log=)` → `Deletion`（照 id 刪一則：找不到算已經刪了，
    其他錯誤（Discord 回錯、連線斷、逾時）記警告、回 `failed`，不往外丟）；`sweep_bot_messages(channel, pick, what=,
    limit=, pins=, skip=, me=, log=)` → `Swept`（翻一個頻道最近的訊息或釘選，bot 自己貼、`pick` 認得的照 id 刪掉），
    幾次的結果用 `merge_swept` 合起來；`DISCORD_IO_ERRORS`：讀頻道（最近的訊息、釘選）時算讀不到的錯誤，跟刪不掉的是
    同一組；`missing_read_permission(channel, me)`：讀之前先看缺不缺「檢視頻道」（`READ_NO_VIEW`）、「讀取訊息歷史」
    （`READ_NO_HISTORY`）；`read_failure(exc)`：讀的時候出錯是缺「檢視頻道」還是別的錯（`READ_FAILED`）；
    `MISSING_PERMISSION`：缺權限的種類對到 Discord 介面上的權限名稱；認不出哪些是 bot 貼的是 `UNRECOGNIZED`，
    `merge_read_failures(*種類)` 把幾次的合成一個。
  - 論壇標籤：`find_forum_tags`（照快取找）、`ensure_forum_tags`（沒有就建）、`get_forum_tags`（找一個，舊介面）。
  - 連結：`channel_url(guild_id, channel_id, message_id=)`（只有 id 時組頻道、thread、訊息的網址）、
    `masked_link(label, url)`（`[字](網址)`，字裡的方括號與 markdown 符號先處理掉）。
  - 上傳上限：`upload_limit`（頻道或伺服器的單檔上限，照加成）、`DM_UPLOAD_LIMIT`（私訊的單檔上限，用不到加成）。
  - 其他：`chunk_discord_files`、`sanitize_forum_thread_title`、`linkify_image_urls`、`content_hash`。

規則：
  - 這裡只放機制，訊息長什麼樣子由呼叫端決定。
  - 建論壇標籤只走 `ensure_forum_tags`（守衛擋直接 `create_tag`）。
  - 回覆一則又要求它還在（`fail_if_not_exists=True`）只走 `ReplySender`（守衛擋別處寫）：那則不在時要接著試下一則、
    附件要重做一份，各寫一份時總有一份漏掉。
  - 照 id 刪一則訊息只走 `delete_message`（守衛擋自己寫 `get_partial_message(…).delete()`、先 `fetch_message` 再刪）：
    各寫一份時總有一份漏接找不到或連線錯誤其中一種；先讀一次再刪也多打一次 API。
  - 翻頻道找 bot 自己的某種訊息再逐則刪只走 `sweep_bot_messages`（守衛擋自己寫翻 `history`／`pins` 再刪的迴圈，
    含先存成變數、先收進清單再刪，以及 `purge`）：頻道不在、讀不到、缺權限、沒有成員快取、刪不掉各有各的意思，
    各寫一份時總有一份接錯。
  - 讀回覆指到的那則只走 `referenced_message`（守衛擋同一個檔又讀 `reference.resolved` 又自己 `fetch_message`）：
    各寫一份時，有的漏看 Discord 已經附上的那份、多打一次 API，有的漏接連線錯誤，已刪的也白讀一次。
  - 讀頻道讀不到跟刪不掉分開回：讀不到時不知道有沒有舊的，講成「沒刪掉」會讓人去找已經刪掉的訊息。沒有成員快取
    （`guild.me` 是 None）時認不出哪些是 bot 貼的，也算沒辦法確認（`UNRECOGNIZED`），不算刪不掉。
  - 讀頻道之前先看權限：缺「讀取訊息歷史」時 Discord 讀最近的訊息與釘選不報錯、回空清單，不先看就會當成本來就沒有；
    缺「檢視頻道」才回 403。私訊沒有權限這回事，不看。
  - Discord 網址只由 `channel_url` 組（守衛擋別處寫 `discord.com/channels/`）；手上有物件就用它的 `jump_url`。
  - 給人點的 thread 連結，讀的地方在私訊裡、或那個 thread 可能已封存（交易對話、論壇貼文）時，用網址不用 `<#id>`：
    用戶端只認得自己載入過的頻道，封存的 thread 不會載入，`<#id>` 會顯示成「# 不明」而且點不進去；
    網址點下去用戶端會向伺服器要那個頻道，讀者有權限就進得去。

例外與決策：
  - 論壇標籤不用 `ForumChannel.create_tag`：它拿快取的標籤清單整份覆寫，建完又不更新快取（要等 Discord 推送頻道更新），
    連著建兩個，後一個會把前一個蓋掉。`ensure_forum_tags` 在快取缺標籤時先向 Discord 讀一次最新的清單，缺的一次送出；
    快取齊全時不多打 API。
"""
import asyncio
import hashlib
import io
import logging
import re
from typing import Any, Awaitable, Callable, Collection, Iterable, List, NamedTuple, Optional, Sequence

import aiohttp
import discord

logger = logging.getLogger(__name__)

# 常見圖片副檔名（各 monitor 共用）
IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")

#: Discord 一則訊息的字數上限
DISCORD_MESSAGE_LIMIT = 2000


def sanitize_forum_thread_title(title: str, content: str = "", fallback: str = "（無標題）") -> str:
    """清理 forum thread 標題（Discord 上限 100 字元）。
    若 title 為空，嘗試從 content 取前 20 字作為替代。
    """
    sanitized = (title or "").replace("\n", " ").replace("\r", " ").strip()
    sanitized = re.sub(r"\s+", " ", sanitized)
    if not sanitized:
        content_preview = (content or "").replace("\n", " ").replace("\r", " ").strip()
        content_preview = re.sub(r"\s+", " ", content_preview)
        sanitized = content_preview[:20] if content_preview else fallback
    return sanitized[:100]


def linkify_image_urls(text: str) -> str:
    """將文字中的裸圖片 URL 轉為 markdown 連結 [🖼 圖片](url)。"""
    def _replace(match):
        url = match.group(0)
        lower = url.lower().split("?")[0]  # 去掉 query string 再判斷
        if any(lower.endswith(ext) for ext in IMAGE_EXTENSIONS):
            return f"[🖼 圖片]({url})"
        return url
    return re.sub(r'https?://[^\s<>"]+', _replace, text)


#: 遮罩連結的字裡要拿掉的網址開頭
_URL_SCHEME = re.compile(r"https?://", re.IGNORECASE)


def channel_url(guild_id: int, channel_id: int, message_id: Optional[int] = None) -> str:
    """頻道、thread 或其中一則訊息的網址。只有 id、手上沒有物件時用（例：資料庫裡記的交易對話）。"""
    url = f"https://discord.com/channels/{guild_id}/{channel_id}"
    return f"{url}/{message_id}" if message_id else url


def masked_link(label: str, url: str) -> str:
    """`[字](網址)`。字通常是群友取的名字或商品標題：方括號換成全形、markdown 符號跳脫，
    不然名字裡有 `]` 連結就斷在那裡、有 `*` `_` 會把後面的字變粗體或斜體。
    字裡的網址拿掉 `http(s)://`：Discord 為了防釣魚，不顯示字裡帶網址的遮罩連結。"""
    text = _URL_SCHEME.sub("", label)
    text = discord.utils.escape_markdown(text).replace("[", "［").replace("]", "］")
    return f"[{text}]({url})"


def layout_text(view: "discord.ui.LayoutView") -> str:
    """新版版面（LayoutView）上所有文字接成一段（log、測試比對用；Discord 端怎麼排不管）。"""
    return "\n".join(item.content for item in view.walk_children() if isinstance(item, discord.ui.TextDisplay))


async def edit_screen(interaction: discord.Interaction, *, view, embed: Optional[discord.Embed] = None,
                      content: Optional[str] = None) -> None:
    """換畫面一律改互動所在的那一則訊息：還沒回應就用回應改；回應過（已切成「處理中」、或 defer 了）就改原訊息。

    新版版面（LayoutView）的畫面只給 view：content／embed 明確清成 None，舊的 embed 版訊息按下去才換得過去，
    本來就是新版版面的多帶無害。embed 版面板給 embed＋view。表單送出的互動（從按鈕或選單開的表單）也能這樣改。"""
    kwargs = dict(content=content, embed=embed, view=view)
    if interaction.response.is_done():
        await interaction.edit_original_response(**kwargs)
    else:
        await interaction.response.edit_message(**kwargs)


async def guarded_screen(interaction: discord.Interaction, label: str, run: Callable[[], Awaitable[None]], *,
                         rescue: Callable[[str], Awaitable[None]], log: logging.Logger = logger) -> None:
    """面板上一次操作的外殼：做壞了把畫面換回 `rescue(notice)` 給的那個並記 ERROR（不能停在「處理中」全灰、沒按鈕）；
    救援畫面也改不了（訊息在做的途中被刪）只記一行 WARNING，不讓例外再往外丟。log 給呼叫端自己的 logger，才看得出是哪個面板。"""
    try:
        await run()
    except Exception as exc:  # 邊界：面板按鈕的一次互動；要把畫面從「處理中」救回來，細節進 log
        log.error("%s 失敗：%s", label, exc, exc_info=True)
        try:
            await rescue(f"❌ 操作失敗（{type(exc).__name__}），請再試一次；細節在 log。")
        except discord.HTTPException as rescue_exc:
            log.warning("%s：救援畫面也改不了（面板可能已被刪）：%s", label, rescue_exc)


def message_custom_ids(message) -> set[str]:
    """一則訊息上所有按鈕與選單的 custom_id（新版版面的容器、區段與區段右邊的按鈕都走進去；最多三層）。"""
    found: set[str] = set()

    def walk(node, depth: int) -> None:
        custom_id = getattr(node, "custom_id", None)
        if isinstance(custom_id, str):
            found.add(custom_id)
        if depth >= 3:
            return
        children = getattr(node, "children", None)
        for child in children if isinstance(children, (list, tuple)) else ():
            walk(child, depth + 1)
        accessory = getattr(node, "accessory", None)
        if accessory is not None and isinstance(getattr(accessory, "custom_id", None), str):
            found.add(accessory.custom_id)

    components = getattr(message, "components", None)
    for component in components if isinstance(components, (list, tuple)) else ():
        walk(component, 0)
    return found


#: 跟 Discord 讀寫時算失敗、不往外丟的錯誤：Discord 回錯、連線斷、逾時
DISCORD_IO_ERRORS = (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError)

#: 讀頻道（最近的訊息、釘選）讀不到的原因：缺「檢視頻道」（讀的時候 Discord 回 403）、缺「讀取訊息歷史」（Discord
#: 不報錯、回空清單，只能讀之前先看權限）、其他（Discord 出錯、連線斷、逾時，晚點再試）
READ_NO_VIEW, READ_NO_HISTORY, READ_FAILED = "no_view", "no_history", "failed"
#: 缺權限的種類 → 要補的權限（Discord 介面上的名稱）；不在裡面的種類補權限沒用
MISSING_PERMISSION = {READ_NO_VIEW: "檢視頻道", READ_NO_HISTORY: "讀取訊息歷史"}
#: 讀得到、卻認不出哪些是 bot 貼的（沒有成員快取）：一樣沒辦法確認有沒有舊的
UNRECOGNIZED = "unrecognized"


def missing_read_permission(channel, me) -> str:
    """讀頻道之前先看 `me`（伺服器裡是成員 `guild.me`）缺不缺讀要的權限：缺「檢視頻道」回 `READ_NO_VIEW`、缺「讀取訊息
    歷史」回 `READ_NO_HISTORY`、都有回空字串。私訊（沒有伺服器）與沒有 `permissions_for` 的頻道物件不看。"""
    guild = getattr(channel, "guild", None)
    permissions_for = getattr(channel, "permissions_for", None)
    if guild is None or permissions_for is None:
        return ""
    if isinstance(me, discord.user.BaseUser):
        me = guild.me   # 給的是使用者（client.user）：伺服器的權限要照成員算
        if me is None:
            return ""
    try:
        perms = permissions_for(me)
    except discord.ClientException:
        return ""   # 討論串的上層頻道不在快取裡算不出權限：照舊讀，讀的時候出錯再照錯誤講
    if not getattr(perms, "view_channel", True):
        return READ_NO_VIEW
    return "" if getattr(perms, "read_message_history", True) else READ_NO_HISTORY


def read_failure(exc: BaseException) -> str:
    """讀的時候出錯是哪一種：403 是缺「檢視頻道」（缺「讀取訊息歷史」不會報錯，由 `missing_read_permission` 先看），
    其他的請人晚點再試。"""
    return READ_NO_VIEW if isinstance(exc, discord.Forbidden) else READ_FAILED


def merge_read_failures(*kinds: str) -> str:
    """幾次沒辦法確認的原因（`missing_read_permission`、`read_failure`、`UNRECOGNIZED` 或空字串＝確認得了）合成一個：
    缺權限的優先（補了權限才讀得到；缺「檢視頻道」再優先，看不到頻道就談不上讀歷史），其次是其他讀不到的、
    認不出來的；都確認得了回空字串。"""
    failed = set(kinds) - {""}
    for kind in (READ_NO_VIEW, READ_NO_HISTORY, READ_FAILED, UNRECOGNIZED):
        if kind in failed:
            return kind
    return READ_FAILED if failed else ""


async def message_by_id(channel, message_id, *, cached: Optional[Callable[[int], Any]] = None, what: str,
                        log: logging.Logger = logger):
    """`channel` 裡的某一則：先看 `cached(id)`（呼叫端手上的，例如 bot 的訊息快取、讀到的前文），沒有才讀一次。
    讀不到（找不到、沒權限、Discord 出錯、連線斷、逾時）記 INFO（`log` 給呼叫端自己的 logger）、回 None，不往外丟。"""
    found = cached(message_id) if cached is not None else None
    if found is not None:
        return found
    try:
        return await channel.fetch_message(message_id)
    except DISCORD_IO_ERRORS as e:
        log.info("讀不到%s message_id=%s：%s", what, message_id, str(e) or type(e).__name__)
        return None


async def referenced_message(channel, reference, *, cached: Optional[Callable[[int], Any]] = None, what: str,
                             log: logging.Logger = logger):
    """一則訊息用 Discord 的回覆（`reference`）指到的那則：Discord 一起附上的那份優先，沒有再照 `message_by_id`
    （`cached`、讀一次）。沒有回覆關係、讀不到回 None；Discord 附上的是「那則已刪」的記號時不讀（讀了也是找不到）。
    只在 `channel` 裡找：回覆指到別的頻道時要不要找由呼叫端先看 `reference.channel_id`。"""
    message_id = getattr(reference, "message_id", None)
    if message_id is None:
        return None
    resolved = getattr(reference, "resolved", None)
    if isinstance(resolved, discord.Message):
        return resolved
    if isinstance(resolved, discord.DeletedReferencedMessage):
        return None
    return await message_by_id(channel, message_id, cached=cached, what=what, log=log)


class Deletion(NamedTuple):
    """照 id 刪一則訊息的結果；本來就不在（頻道或那則已經不見）兩個都是 False。"""

    deleted: bool   # 這次刪掉了
    failed: bool    # 刪不掉（沒權限、Discord 出錯、連線斷、逾時），訊息還在


async def delete_message(channel, message_id, *, what: str, log: logging.Logger = logger) -> Deletion:
    """照 id 刪一則訊息：找不到算已經刪了；其他錯誤記 WARNING（`log` 給呼叫端自己的 logger）、回 `failed`，不往外丟。
    `channel` 是 None 或沒有 id 都當成本來就不在。"""
    if channel is None or not message_id:
        return Deletion(False, False)
    try:
        await channel.get_partial_message(int(message_id)).delete()
    except discord.NotFound:
        return Deletion(False, False)  # 已經被刪掉了
    except DISCORD_IO_ERRORS as e:
        log.warning("%s刪不掉 message_id=%s: %s", what, message_id, str(e) or type(e).__name__)
        return Deletion(False, True)
    return Deletion(True, False)


class Swept(NamedTuple):
    """清一種舊訊息（翻一個頻道、或照 id 刪一則）的結果；全是否（0、空字串）就是本來就不在。"""

    deleted: int = 0           # 這次刪掉幾則
    left: bool = False         # 有刪不掉的（沒權限、Discord 出錯、連線斷、逾時），訊息還在
    unread: str = ""           # 沒辦法確認有沒有（缺權限、`read_failure` 的種類或 `UNRECOGNIZED`）；確認得了是空字串
    no_channel: bool = False   # 所在的頻道已經不在，訊息跟著不見

    @classmethod
    def of(cls, deletion: Deletion) -> "Swept":
        """照 id 刪一則（`delete_message`）的結果換成這個樣子，才能跟翻頻道的合起來。"""
        return cls(int(deletion.deleted), deletion.failed)


def merge_swept(*results: Swept) -> Swept:
    """同一種舊訊息清了幾次（照 id、翻幾個頻道）合起來：刪掉的加總、有一次刪不掉就算刪不掉、沒辦法確認的原因照
    `merge_read_failures`；每次都是頻道不在才算頻道不在（有一次讀得到，就不能說訊息跟著頻道不見）。沒有結果回全否。"""
    return Swept(sum(r.deleted for r in results), any(r.left for r in results),
                 merge_read_failures(*(r.unread for r in results)), bool(results) and all(r.no_channel for r in results))


async def sweep_bot_messages(channel, pick: Callable[[Any], bool], *, what: str, limit: int = 50, pins: bool = False,
                             skip: Collection[int] = (), me=None, log: logging.Logger = logger) -> Swept:
    """翻一個頻道最近 `limit` 則訊息（`pins=True` 翻釘選），bot 自己貼、`pick` 認得的照 id 刪掉（`delete_message`）。
    `skip` 裡的 id 不動（呼叫端照 id 刪不掉的那則不再刪一次、剛發的那則不刪）；`me` 是 bot 自己，不給就用頻道所在
    伺服器的 `guild.me`（私訊裡沒有，給 `client.user`）。`what` 是記 log 時這種訊息的名字。

    頻道是 None、或讀的時候 Discord 回找不到：頻道已經不在（`no_channel`）。沒有成員快取：認不出哪些是 bot 貼的，
    不刪、回 `UNRECOGNIZED`。缺讀要的權限（`missing_read_permission`）不讀、回那個種類：缺「讀取訊息歷史」時 Discord
    回空清單，讀了會當成本來就沒有。讀不到（Discord 出錯、連線斷、逾時、403）記警告、回 `read_failure` 的種類；
    刪不掉的記警告、回 `left`。都不往外丟。翻到之後、刪之前被別人刪掉的不算刪不掉。"""
    if channel is None:
        return Swept(no_channel=True)
    if me is None:
        me = getattr(getattr(channel, "guild", None), "me", None)
    me_id = getattr(me, "id", None)
    if me_id is None:
        log.warning("沒有成員快取，認不出哪些%s是 bot 貼的，沒刪 channel_id=%s", what, getattr(channel, "id", None))
        return Swept(unread=UNRECOGNIZED)
    where = "釘選" if pins else "最近的訊息"
    missing = missing_read_permission(channel, me)
    if missing:
        log.warning("缺「%s」權限，讀不到%s，不知道有沒有%s channel_id=%s", MISSING_PERMISSION[missing], where, what,
                    channel.id)
        return Swept(unread=missing)
    deleted, left = 0, False
    try:
        messages = channel.pins(limit=limit) if pins else channel.history(limit=limit)
        async for message in messages:
            if message.id in skip or getattr(message.author, "id", None) != me_id or not pick(message):
                continue
            deletion = await delete_message(channel, message.id, what=what, log=log)
            if deletion.deleted:
                log.info("已刪掉%s message_id=%s", what, message.id)
            deleted, left = deleted + deletion.deleted, left or deletion.failed
    except discord.NotFound:
        # 刪不掉的那幾則跟著頻道不見，不算留著
        log.info("頻道已經不在，沒有%s可清 channel_id=%s", what, channel.id)
        return Swept(deleted, no_channel=True)
    except DISCORD_IO_ERRORS as e:
        log.warning("讀不到%s，不知道有沒有%s channel_id=%s: %s", where, what, channel.id, str(e) or type(e).__name__)
        return Swept(deleted, left, read_failure(e))
    return Swept(deleted, left)


def split_message(text: str, limit: int = DISCORD_MESSAGE_LIMIT) -> list[str]:
    """把長文切成多段，每段長度 <= limit（Telegram 轉發的長貼文、/askai 的長回答共用）。

    盡量在換行邊界切（其次空白），避免把句子或段落切斷；
    都太靠前（不到半段）才硬切，以免切出過短的碎段。保留全文不丟內容。

    暴雷標記安全：切點不會落在一對 `||` 中間；切完再平衡每段的 `||`，
    若暴雷段跨越切點，前段補 `||` 收尾、下段補 `||` 開頭，避免標記破掉、暴雷外洩——這時一段最多會比
    limit 多 4 個字（前後各補一組），呼叫端要留餘裕。程式碼裡的 `||`（`a || b`）不算、也不在程式碼裡補。

    程式碼區塊安全：區塊跨過切點時，前段補 ``` 收尾、下段用同一行開頭（含語言）重開，兩段都照程式碼顯示。
    有區塊時先少切一些（`_FENCE_ROOM`），補上的字才放得下。
    """
    if len(text) <= limit:
        return [text]
    fenced = "```" in text
    if fenced:
        limit = max(limit - _FENCE_ROOM, limit // 2)

    chunks: list[str] = []
    remaining = text
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = window.rfind("\n")
        if cut < limit // 2:
            space_cut = window.rfind(" ")
            cut = space_cut if space_cut >= limit // 2 else limit
        # 避免把暴雷標記 || 從兩個 pipe 中間切開（讓整組 || 落到下一段）
        if 0 < cut < len(remaining) and remaining[cut - 1] == "|" and remaining[cut] == "|":
            cut -= 1
        chunks.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()
    if remaining:
        chunks.append(remaining)
    # 先補程式碼區塊：每段的區塊都收好了，暴雷標記才補得在區塊外面
    return _balance_spoilers(_balance_code_fences(chunks) if fenced else chunks)


#: 程式碼（區塊與行內）：裡面的 || 是程式的「或」，Discord 也不照暴雷顯示
_CODE_SPAN = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)


def _balance_spoilers(chunks: list[str]) -> list[str]:
    """每段程式碼以外的 || 要成對；落單代表暴雷段跨過切點，前段尾巴補收尾、下段開頭補開頭。"""
    balanced: list[str] = []
    carry_open = False
    for chunk in chunks:
        if carry_open:
            chunk = "||" + chunk
        carry_open = _CODE_SPAN.sub("", chunk).count("||") % 2 == 1
        if carry_open:
            chunk += "||"
        balanced.append(chunk)
    return balanced


#: 有程式碼區塊時切段先少切幾個字：收尾的 ``` 與下段重開的那一行（含語言）
_FENCE_ROOM = 24
_FENCE_LINE = re.compile(r"^```[^`\n]*$", re.MULTILINE)


def _balance_code_fences(chunks: list[str]) -> list[str]:
    """程式碼區塊跨過切點：前段補 ``` 收尾，下段用原本那一行（例：```python）重開。"""
    out: list[str] = []
    reopen: Optional[str] = None
    for chunk in chunks:
        if reopen is not None:
            chunk = f"{reopen}\n{chunk}"
        open_line: Optional[str] = None
        for match in _FENCE_LINE.finditer(chunk):
            open_line = match.group(0) if open_line is None else None
        if open_line is not None:
            chunk = f"{chunk}\n```"
        reopen = open_line[:_FENCE_ROOM - 5] if open_line is not None else None
        out.append(chunk)
    return out


async def send_model_text(
    send: Callable[..., Awaitable[Any]],
    text: str,
    *,
    mention_users: Sequence[discord.abc.Snowflake] = (),
    limit: int = DISCORD_MESSAGE_LIMIT - 10,
) -> list[Any]:
    """把模型寫的文字送到 Discord：切成放得下的幾段，預設不提及任何人。

    模型的輸出不可信：被聊天內容誘導寫出 @everyone、身分組或 <@某人> 時，送出去也不能真的通知到；
    要 @ 的人（例：/askai 的發問者）由呼叫端用 mention_users 指定，只放在第一段。reply 也不 @ 被回的人。
    send 是呼叫端的送出函式（channel.send、message.reply、interaction.followup.send），回到哪裡由它決定；
    整段放得進一則就不切；要切時才照 limit（預設留 10 字餘裕，給暴雷標記跨切點時補 ||）。回傳各段送出的訊息（照 send 的回傳值）。
    /askai、插話、日記都走這裡，新的送出路徑也一樣，擋提及的規則只有這一份。
    """
    parts = [text] if len(text) <= DISCORD_MESSAGE_LIMIT else split_message(text, limit)
    sent: list[Any] = []
    for index, part in enumerate(parts):
        users: Any = list(mention_users) if index == 0 and mention_users else False
        mentions = discord.AllowedMentions(everyone=False, roles=False, users=users, replied_user=False)
        sent.append(await send(part, allowed_mentions=mentions))
    return sent


def reply_target_gone(exc: discord.HTTPException) -> bool:
    """送出時 Discord 說要回覆的那則不在了：表單錯誤（50035）落在 message_reference（「Unknown message」）；
    10008（Unknown Message）也算。"""
    return exc.code == 10008 or (exc.code == 50035 and "message_reference" in (exc.text or ""))


def sent_ids(messages) -> list[int]:
    """送出去的那幾則的 id（送出函式回的訊息；沒有整數 id 的略過）。"""
    return [message.id for message in messages or [] if isinstance(getattr(message, "id", None), int)]


class ReplySender:
    """回覆一串回覆對象（`targets`，先試的在前）中第一則還在的；可以直接當 `send_model_text` 的送出函式。
    每次送出都要求被回的那則還在（`fail_if_not_exists=True`）：那則不在了就照順序改回覆下一則，之後的送出從上一次
    指到的那則接著找，都不在才不帶回覆。附件每試一次重做一份（`files_factory`）；Discord 回的別的錯照樣往外丟、
    不換下一則。`log` 給呼叫端自己的 logger，才看得出是哪個功能的回覆。

    不在了不直接改成不帶回覆：呼叫端常靠回覆指向認這則在回哪一則（例：乾爹串讀串時照它分回過與還沒回）。"""

    def __init__(self, channel, targets: Sequence[int], *, log: logging.Logger = logger) -> None:
        self.channel = channel
        self.targets = list(targets)
        self.log = log
        self.index = 0

    async def __call__(self, content, *, files_factory: Optional[Callable[[], list]] = None, **kwargs):
        """送一則。`files_factory`：附件每試一次重做一份：discord.py 送一次就把附件讀到底，換下一個回覆對象重送時是空檔。"""
        def attach() -> dict[str, Any]:
            return {**kwargs, "files": files_factory()} if files_factory is not None else kwargs

        while self.index < len(self.targets):
            target = self.targets[self.index]
            reference = discord.MessageReference(message_id=target, channel_id=self.channel.id, fail_if_not_exists=True)
            try:
                return await self.channel.send(content, reference=reference, **attach())
            except discord.HTTPException as exc:
                if not reply_target_gone(exc):
                    raise
                self.log.info("要回覆的那則不在了 channel=%s message=%s，改回覆下一則", self.channel.id, target)
                self.index += 1
                if self.index == len(self.targets):
                    self.log.warning("要回覆的都不在了 channel=%s，這次不帶回覆", self.channel.id)
        return await self.channel.send(content, **attach())


def content_hash(text: str) -> str:
    """快速 hash，用來比對 embed 內容是否有變化。"""
    return hashlib.md5(text.encode("utf-8")).hexdigest()


#: 離上傳上限留一點餘裕：Discord 算的是整個請求，不只檔案本身
_UPLOAD_MARGIN = 512 * 1024
#: 一則訊息的附件總量另受整個請求的上限約束。拿不到伺服器資訊時也用這個值。
MESSAGE_UPLOAD_LIMIT = 25 * 1024 * 1024 - _UPLOAD_MARGIN
FILES_PER_MESSAGE = 10
#: 私訊的單檔上限：私訊用不到伺服器的加成，照伺服器上限下載的檔放得進頻道不代表放得進私訊
DM_UPLOAD_LIMIT = discord.utils.DEFAULT_FILE_SIZE_LIMIT_BYTES - _UPLOAD_MARGIN


def upload_limit(target) -> int:
    """這個頻道（或伺服器）能傳的單檔上限。每次從伺服器讀，加成等級變了就跟著變。

    私訊用 `DM_UPLOAD_LIMIT`：私訊頻道沒有伺服器，這裡會退回給頻道用的預設值，比私訊的上限大。
    """
    guild = getattr(target, "guild", target)
    limit = getattr(guild, "filesize_limit", None)
    return limit - _UPLOAD_MARGIN if limit else MESSAGE_UPLOAD_LIMIT


def attachment_files(items: Iterable[tuple[str, bytes]]) -> list[discord.File]:
    """每次送出重建串流，避免改回覆對象或改私訊時送出空檔。"""
    return [discord.File(io.BytesIO(data), filename=name) for name, data in items]


def chunk_discord_files(files: List[discord.File], chunk_size: int = FILES_PER_MESSAGE) -> List[List[discord.File]]:
    """將 Discord 附件依 Discord 限制切成多批。"""
    if not files:
        return []
    return [files[i:i + chunk_size] for i in range(0, len(files), chunk_size)]


async def get_forum_tags(channel: discord.ForumChannel, tag_name: str) -> List[discord.ForumTag]:
    """從 forum channel 取得指定名稱的 tag（找不到回空的，不建）。"""
    return list(find_forum_tags(channel, [tag_name]).values())


def find_forum_tags(forum: discord.ForumChannel, names: Iterable[str]) -> dict[str, discord.ForumTag]:
    """論壇上這幾個名字的標籤（照 discord.py 的快取）；沒有的不在結果裡。"""
    wanted = set(names)
    return {tag.name: tag for tag in forum.available_tags if tag.name in wanted}


#: 每個論壇一把：建標籤是整份清單覆寫，同時建的兩次要排隊
_TAG_LOCKS: dict[int, asyncio.Lock] = {}


async def ensure_forum_tags(forum: discord.ForumChannel, names: Iterable[str]) -> dict[str, discord.ForumTag]:
    """論壇上這幾個名字的標籤，還沒有的先建；建不了（多半缺「管理頻道」權限）的不在結果裡、記 WARNING。

    快取裡都有就直接回；缺的話先向 Discord 讀一次最新的標籤清單（剛建好的快取可能還沒有），再把缺的一次送出。"""
    names = list(dict.fromkeys(names))
    found = find_forum_tags(forum, names)
    if len(found) == len(names):
        return found
    async with _TAG_LOCKS.setdefault(forum.id, asyncio.Lock()):
        try:
            fresh = await forum.guild.fetch_channel(forum.id)
        except discord.HTTPException:
            logger.warning("論壇標籤：讀不到論壇 %s 最新的標籤清單", forum.id, exc_info=True)
            return found
        found = find_forum_tags(fresh, names)
        missing = [name for name in names if name not in found]
        if not missing:
            return found
        try:
            edited = await fresh.edit(available_tags=[*fresh.available_tags,
                                                      *(discord.ForumTag(name=name) for name in missing)])
        except discord.HTTPException:
            logger.warning("論壇標籤：在論壇 %s 建 %s 失敗（缺「管理頻道」權限？）", forum.id, missing, exc_info=True)
            return found
        logger.info("論壇標籤：在論壇 %s 建了 %s", forum.id, missing)
        return find_forum_tags(edited, names) if edited is not None else found


async def post_to_channel(
    channel: discord.abc.GuildChannel,
    *,
    content: Optional[str] = None,
    embed: Optional[discord.Embed] = None,
    embeds: Optional[List[discord.Embed]] = None,
    files: Optional[List[discord.File]] = None,
    thread_title: Optional[str] = None,
    tags: Optional[List[discord.ForumTag]] = None,
    follow_up_label: Optional[str] = None,
    files_per_message: int = FILES_PER_MESSAGE,
    view: Optional[discord.ui.View] = None,
    allowed_mentions: Optional[discord.AllowedMentions] = None,
) -> Optional[discord.Message]:
    """依「綁定的頻道型別」自動決定發文方式，並穩健處理附件：

      - ForumChannel          → create_thread()，每則開一個新 thread
        （thread_title 當標題，空時自動從 content 取前 20 字；tags 會帶成 applied_tags）。
      - TextChannel / Thread  → send()，直接發一則訊息。

    附件處理（兩種型別一致）：
      - 第一則最多帶 files_per_message 張附件，其餘自動分批以後續訊息補送。
      - 若「帶附件的第一則」因 HTTPException 失敗（多半是檔案太大/上傳失敗），
        自動退成純文字重發，並把所有附件改走後續批次補送。
      - follow_up_label 當第一個補送批次的說明文字（例：「本文附圖（後續補送）」）。
      - view（按鈕、選單）只掛在第一則；退成純文字重發時也會帶著。
      - allowed_mentions 給轉貼別人訊息的呼叫端用（例：封存對話），免得內容裡的 @ 又通知一次。

    回傳首則 discord.Message（forum 為 thread 首則）；呼叫端可用 msg.channel
    取得 thread / 文字頻道繼續發後續內容（留言等），forum / text 寫法一致。

    這是給「要同時支援論壇或文字頻道」的功能用的共用入口；
    現有只發單一型別的程式可逐步改用它，但不是必須。
    """
    files = list(files or [])
    initial_files = files[:files_per_message]
    remaining_files = files[files_per_message:]

    async def _post_initial(attachments: List[discord.File]) -> Optional[discord.Message]:
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if embed is not None:
            kwargs["embed"] = embed
        if embeds is not None:
            kwargs["embeds"] = embeds
        if attachments:
            kwargs["files"] = attachments
        if view is not None:
            kwargs["view"] = view
        if allowed_mentions is not None:
            kwargs["allowed_mentions"] = allowed_mentions
        if isinstance(channel, discord.ForumChannel):
            if tags:
                kwargs["applied_tags"] = tags
            title = sanitize_forum_thread_title(thread_title or "", content or "")
            created = await channel.create_thread(name=title, **kwargs)
            # discord.py 2.x 的 create_thread 回傳 ThreadWithMessage(.thread/.message)
            return getattr(created, "message", None)
        return await channel.send(**kwargs)

    try:
        starter = await _post_initial(initial_files)
    except discord.HTTPException:
        if not initial_files:
            raise  # 不是附件造成的失敗，往上拋給呼叫端處理
        logger.error(
            "post_to_channel 帶附件發文失敗，改用純文字 fallback，附件改走後續批次補送",
            exc_info=True,
        )
        starter = await _post_initial([])
        remaining_files = files  # 全部附件都改後送

    target = getattr(starter, "channel", None)
    if target is not None and remaining_files:
        for idx, chunk in enumerate(chunk_discord_files(remaining_files, files_per_message)):
            if idx == 0 and follow_up_label:
                await target.send(follow_up_label, files=chunk)
            else:
                await target.send(files=chunk)
            await asyncio.sleep(0.5)

    return starter
