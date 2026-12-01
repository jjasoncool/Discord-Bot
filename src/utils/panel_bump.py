"""面板置底：刪掉上一則面板、在頻道最底下發一則新的，並記住它在哪。

架構定位
  層級：基礎層（utils），列在分層守衛的 DISCORD_HELPERS_IN_BASE，可以 import discord；不依賴其他層。
  上層（誰呼叫）：常駐面板（commands/）——自介、社群查詢、週期提醒、Telegram 隔離區、乾爹頻道。
    音樂面板的生命週期不同，暫未接入。
  下層（呼叫誰）：discord.py、utils.discord_content（認面板的 custom_id、照 id 刪一則、翻頻道清殘留、結果型別）、
    utils.runtime_file（記位置）。

介面
  PanelBumper(runtime_path, send, custom_ids=, key_prefix=, scan_limit=)
    bump(channel)            刪舊發新，回 (新面板, 有沒有刪到舊的)
    bump_report(channel)     同上，回 Bumped：多回舊的有沒有刪不掉（old_left）、沒辦法確認有沒有殘留（unread），要跟群主講的呼叫端用
    bump_safe(channel)       同 bump，失敗只記 log（事件觸發用）
    request_bump(channel)    有人講話就置底：同時最多一次在跑、一次排隊
    sweep(channel)           翻一個頻道清掉殘留面板，紀錄那一則不動；回 `Swept`（綁定時用：照紀錄刪之外，舊程式可能漏刪）
    remove(*channels)        解除綁定時拿掉面板、清掉紀錄；回 `Swept`（刪掉幾則、有沒有刪不掉的、有沒有沒辦法確認的、
                             頻道是不是都不在；全否＝本來就不在）。照紀錄刪完，給的頻道每個都再翻一次清殘留
    recorded_channel_id()    紀錄裡面板在哪個頻道（跟面板一起發、沒自己記頻道的訊息退回這裡找）
  load_runtime(path)／update_runtime(path, **fields)   讀、合併寫回面板的 runtime 檔

規則
  1. 面板長什麼樣由呼叫端的 send 決定，這裡只管「在哪、刪舊、發新、記住、同時只做一次」。
  2. 位置記在各自的 runtime 檔（不進版控）：{key_prefix}channel_id／{key_prefix}message_id，寫入時保留檔案裡的其他欄位。
  3. 舊面板刪不掉（沒權限、Discord 出錯、連線斷、逾時）只記警告、照發新的，只在 bump_report／remove 的回傳裡講；
     只用 bump／bump_safe 的面板（自介、社群查詢、週期提醒…）沒有人會被告知，舊的那則留在頻道，要人手動刪。
  4. 翻頻道清殘留時紀錄那一則不動：照 id 刪不掉的不再刪一次（不重複講、不會先說沒刪掉又刪掉），現在的面板也不會被刪。
  5. 翻頻道時頻道回找不到算頻道已經不在（沒有殘留）；缺「檢視頻道」或「讀取訊息歷史」（後者 Discord 回空清單，
     讀之前先看權限）、其他讀不到的錯誤、沒有成員快取認不出自己發的，回在 unread（沒辦法確認有沒有殘留），不算刪不掉，
     不往外丟。機制在 `utils.discord_content.sweep_bot_messages`。

例外與決策
  - 置底時沒有完整紀錄（第一次上線、runtime 檔被刪、舊版只記了訊息 id）才翻頻道最近的訊息，刪掉 bot 自己發、按鈕 custom_id
    屬於這個面板的殘留面板；有紀錄只照 id 刪（有人講話就置底的面板每則訊息都會置底一次，不能每次都翻）。custom_id 用精確比對，
    不會誤刪同一功能的其他按鈕訊息。
  - remove 照紀錄刪完還是翻一次殘留：舊程式可能漏刪，解除後頻道裡不該留任何一則這個面板。紀錄那一則刪不掉時紀錄留著，
    下次置底照 id 再刪；殘留刪不掉或沒辦法確認時紀錄照樣清掉（沒有紀錄時置底會翻那次置底的頻道，其他頻道要人去看）。
  - runtime 檔寫不進去只記 log：面板位置記不住，下次會重掃頻道找回來，不值得讓置底本身失敗。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Awaitable, Callable, Iterable, NamedTuple, Optional

import discord

from utils.discord_content import Swept, delete_message, merge_swept, message_custom_ids, sweep_bot_messages

from utils import runtime_file

logger = logging.getLogger(__name__)

SendPanel = Callable[[discord.abc.Messageable], Awaitable[discord.Message]]


def load_runtime(path: str) -> dict:
    """讀 runtime json；沒有檔案或壞掉都回空 dict（機制在 `utils.runtime_file`）。"""
    return runtime_file.load(path)


def update_runtime(path: str, **fields) -> None:
    """把欄位合併寫回 runtime json（保留檔案裡的其他欄位）；寫失敗記 log、不往外丟——面板位置記不住
    下次會重掃頻道找回來，不值得讓置底本身失敗。"""
    try:
        runtime_file.update(path, **fields)
    except Exception as e:
        logger.error("寫入 runtime 檔失敗 (%s): %s", path, e)


class Bumped(NamedTuple):
    """置底的結果。"""

    message: discord.Message
    deleted_old: bool   # 有沒有刪到舊的
    old_left: bool      # 舊的有刪不掉的（沒權限、Discord 出錯），要人去刪
    unread: str = ""    # 沒辦法確認有沒有殘留（缺權限、翻的時候讀不到，或認不出自己發的；種類同 `Swept.unread`）；確認得了是空字串


class PanelBumper:
    def __init__(self, runtime_path: str, send: SendPanel, *, custom_ids: Iterable[str],
                 key_prefix: str = "panel_", scan_limit: int = 50):
        self.runtime_path = runtime_path
        self._send = send
        self._custom_ids = frozenset(custom_ids)
        self._channel_key = f"{key_prefix}channel_id"
        self._message_key = f"{key_prefix}message_id"
        self._scan_limit = scan_limit
        self._lock = asyncio.Lock()
        self._pending: Optional[discord.abc.Messageable] = None
        self._drain_task: Optional[asyncio.Task] = None

    async def bump(self, channel) -> tuple[discord.Message, bool]:
        """刪舊發新，回傳 (新面板, 有沒有刪到舊的)。發送失敗會往上拋。"""
        bumped = await self.bump_report(channel)
        return bumped.message, bumped.deleted_old

    async def bump_report(self, channel) -> Bumped:
        """刪舊發新，多回舊的有沒有刪不掉、沒辦法確認有沒有殘留（要跟群主講的呼叫端用）。發送失敗會往上拋。"""
        async with self._lock:
            record = self._record()
            old = await self._clear(channel, () if record else (channel,))
            message = await self._send(channel)
            update_runtime(self.runtime_path, **{self._channel_key: channel.id, self._message_key: message.id})
            return Bumped(message, old.deleted > 0, old.left, old.unread)

    async def sweep(self, channel) -> Swept:
        """翻 `channel` 最近的訊息，刪掉 bot 自己發的同款面板；紀錄那一則（現在的面板，或照 id 刪不掉的舊面板）不動。
        綁定時用：置底有紀錄就只照 id 刪，舊程式漏刪的殘留要另外翻。"""
        async with self._lock:
            return await self._sweep(channel)

    async def remove(self, *channels) -> Swept:
        """拿掉面板（解除綁定用）並清掉紀錄。有紀錄先照 id 刪紀錄那一則（紀錄的頻道可以不在 `channels` 裡），再把
        `channels` 每個都翻一次清殘留（綁的頻道與跟面板一起發的訊息所在的頻道可能不同），紀錄那一則不再刪一次。
        是 None 的頻道（已經不在，訊息跟著不見）略過，都是 None 就只清紀錄、回頻道不在。紀錄那一則刪不掉時紀錄留著，
        下次置底照 id 再刪；殘留刪不掉或沒辦法確認時紀錄照樣清掉。"""
        async with self._lock:
            present = list(dict.fromkeys(c for c in channels if c is not None))
            if not present:
                update_runtime(self.runtime_path, **{self._channel_key: None, self._message_key: None})
                return Swept(no_channel=True)
            recorded = await self._delete_recorded(present[0])
            result = merge_swept(recorded, *[await self._sweep(where) for where in present])
            if not recorded.left:
                update_runtime(self.runtime_path, **{self._channel_key: None, self._message_key: None})
            return result

    def recorded_channel_id(self) -> Optional[int]:
        """紀錄裡面板所在的頻道 id；沒有紀錄回 None。和面板一起發的訊息（置頂說明）沒有自己記頻道時退回這裡找。"""
        channel_id = load_runtime(self.runtime_path).get(self._channel_key)
        return int(channel_id) if channel_id else None

    async def bump_safe(self, channel) -> Optional[discord.Message]:
        """事件觸發用：失敗只記 log，不打斷呼叫端。"""
        try:
            message, _ = await self.bump(channel)
            return message
        except Exception as e:
            logger.error("面板置底失敗 (%s): %s", self.runtime_path, e, exc_info=True)
            return None

    def request_bump(self, channel) -> None:
        """立即置底，連發時合併：同時最多一次在跑、一次排隊（有人講話就置底用）。"""
        self._pending = channel
        if self._drain_task is None or self._drain_task.done():
            self._drain_task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        while self._pending is not None:
            channel, self._pending = self._pending, None
            await self.bump_safe(channel)

    def _record(self) -> Optional[tuple[int, int]]:
        """紀錄裡的 (頻道 id, 訊息 id)；兩欄不齊（沒有紀錄、舊版只記了訊息 id）回 None。"""
        runtime = load_runtime(self.runtime_path)
        channel_id, message_id = runtime.get(self._channel_key), runtime.get(self._message_key)
        return (int(channel_id), int(message_id)) if channel_id and message_id else None

    async def _clear(self, channel, places: Iterable) -> Swept:
        """置底前刪掉上一則面板：有紀錄照 id 刪，再翻 `places` 的頻道清殘留（紀錄那一則不動）。"""
        recorded = await self._delete_recorded(channel)
        return merge_swept(recorded, *[await self._sweep(where) for where in places])

    async def _delete_recorded(self, channel) -> Swept:
        """照紀錄刪上一則面板（紀錄的頻道不是 `channel` 就向伺服器拿，拿不到算頻道不在）；沒有紀錄算本來就不在。"""
        record = self._record()
        if record is None:
            return Swept()
        channel_id, message_id = record
        old_channel = channel if channel_id == channel.id else channel.guild.get_channel(channel_id)
        if old_channel is None:
            return Swept(no_channel=True)
        return Swept.of(await delete_message(old_channel, message_id, what=f"舊面板 ({self.runtime_path})", log=logger))

    async def _sweep(self, channel) -> Swept:
        """翻 `channel` 最近的訊息，刪掉 bot 自己發的同款面板；紀錄那一則不動。"""
        record = self._record()
        return await sweep_bot_messages(channel, self._is_panel, what=f"殘留面板 ({self.runtime_path})",
                                        limit=self._scan_limit, skip=(record[1],) if record else (), log=logger)

    def _is_panel(self, message: discord.Message) -> bool:
        return not self._custom_ids.isdisjoint(message_custom_ids(message))
