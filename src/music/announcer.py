"""音樂面板：語音頻道裡的控制面板、點歌視窗與選歌清單，換歌時把面板移到最底下。

架構定位：介面層（`music/`）。上層：`music.cog`（建 `Announcer`、登記常駐的 `MusicControlView`）、
`music.player`（換歌、跳過時叫 `Announcer`）。下層：`music.player`（點歌、跳過、重播）、`music.ytdl`（搜尋、抓不到的原因）、
`music.config`（面板位置）、`utils.discord_content`、`utils.dm_notifier`。

介面：
- `Announcer`：`send_now_playing`／`send_idle_panel`／`send_skipped_notice`／`refresh_panel`／`cleanup_old_panel`。
- `MusicControlView`：常駐面板的按鈕（點歌、歌單、收藏、跳過、編輯歌單、重播、隨機）。
- `SongRequestModal`：點歌視窗；貼網址直接加，打歌名先搜尋、用 `SongPickView` 列前幾筆讓本人選一首。
- `CLARIFY_HINT`：搜不到、或清單上都不是時，請點歌的人把歌手講清楚或貼連結的那句。

規則：
- 點歌只給待在音樂語音頻道的人：按點歌、送出視窗、從清單選歌時各看一次，抓完那首、加進去之前再看一次
  （抓歌要幾秒，人在這段時間離開，離開時的移除比這首早跑完）。
- 點歌失敗只回給本人看，所以每次都記一行 log（誰、打了什麼、哪種失敗、原始錯誤），群主才查得到：
  只是人不在語音頻道記 INFO，搜尋或抓歌出錯、搜不到記 WARNING。
- 一張清單只加得進一首：抓歌時又選的等前一次做完，加成功就收掉清單；選的那首放不了，清單留著讓他改選。
- 加進去了一定發公開那則：改清單那則失敗只記 WARNING，不擋公開那則；排第幾在加進去那一刻讀，不等 Discord 回應之後才讀。

例外與決策：
- 打歌名不直接加第一筆：沒登入的 YouTube 搜尋會濾掉一些詞、第一筆常不是要的那首，列出來讓人自己挑；
  都不是就請他補歌手名或貼連結，不自動改寫查詢字再搜（改寫常點到不相干的歌）。
- 選歌清單是一次性的追問（只有本人看得到、`PICK_TIMEOUT_SECONDS` 秒），用一般的 View 記住這次的結果，bot 重啟後就失效。
"""
import asyncio
import os
import logging
import discord
from .exceptions import YTDLError
from .models import Song
from .ytdl import SearchResult, YTDLSource, unplayable_reason
from .config import read_state, save_state
from utils.discord_content import DISCORD_IO_ERRORS, delete_message
from utils.dm_notifier import notify_song_liked

logger = logging.getLogger(__name__)

#: 搜不到、或清單上都不是時請點歌的人做的事
CLARIFY_HINT = "把歌手講清楚再點一次（例：稻香 周杰倫），或直接貼 YouTube 連結。"
#: 選歌清單等幾秒
PICK_TIMEOUT_SECONDS = 180
#: Discord 下拉選單選項的標籤與說明最多幾個字
_OPTION_TEXT_LIMIT = 100

LEFT_CHANNEL = "🎧 你已不在音樂語音頻道，已取消這次點歌。"
PICK_TIMED_OUT = "⌛ 選歌逾時，要點請再按一次「點歌」。"


def _is_in_music_channel(cog, user) -> bool:
    """檢查使用者是否正待在音樂語音頻道內（沒進來的人不准點歌）"""
    vc_id = cog.config.voice_channel_id if getattr(cog, "config", None) else None
    voice = getattr(user, "voice", None)
    return bool(vc_id and voice and voice.channel and voice.channel.id == vc_id)


def _clock_text(seconds: int) -> str:
    """歌的長度：m:ss，一小時以上 h:mm:ss；不知道長度回空字串。"""
    if not seconds or seconds <= 0:
        return ""
    hours, rest = divmod(int(seconds), 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"


def _log_failure(level: int, user, query: str | None, kind: str, error: BaseException | None = None) -> None:
    """點歌失敗記一行：失敗只回給本人看，群主只能從這行查是誰、打了什麼、為什麼。

    不是 yt-dlp 的錯（程式本身的錯）多附 traceback。
    """
    detail = f"｜{str(error).replace(chr(10), ' ')}" if error is not None else ""
    logger.log(level, "[點歌] %s：%s(%s) 輸入 %r%s", kind, user.display_name, user.id, query, detail,
               exc_info=error if error is not None and not isinstance(error, YTDLError) else None)


def _still_here(cog, user):
    """交給 `request_song` 的檢查：抓完那首、加進去之前再看一次人還在不在音樂語音頻道。"""
    return lambda: _is_in_music_channel(cog, user)


async def _announce_request(interaction: discord.Interaction, song: Song, position: int) -> None:
    """加進點歌後的公開那則：誰點了哪首、排第幾（`position` 由呼叫端在加進去那一刻讀）。"""
    await interaction.followup.send(
        f"<@{interaction.user.id}> 點了 **{discord.utils.escape_markdown(song.title)}**（排隊第 {position} 順位）"
    )


class PlaylistSelect(discord.ui.Select):
    """歌單多選下拉：勾選一個只播該歌單，勾多個則合併播放（全勾＝全部合併）。

    放在「編輯歌單」按鈕彈出的 ephemeral 面板中，不常駐在主控制面板上。
    """

    def __init__(self, cog):
        self.cog = cog
        playlists = cog.config.playlists
        active = set(cog.config.active_keys)
        player = getattr(cog, "player", None)
        options = []
        for i, p in enumerate(playlists):
            # 顯示名稱：自訂 > 自動抓的 YouTube 標題 > 後備
            name = player.display_name(p) if player else (p.name or f"歌單{i + 1}")
            options.append(discord.SelectOption(
                label=name[:100],
                value=p.key[:100],
                default=(p.key in active),
                emoji="🎵",
            ))
        super().__init__(
            placeholder="選擇要播放的歌單（可複選，全選＝合併）",
            min_values=1,                 # 至少留一個，避免清空成沒歌可播
            max_values=max(1, len(options)),  # 可全選＝全部合併播放
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        keys = list(self.values)
        count = await self.cog.player.set_active_playlists(keys)
        # 顯示用名稱（從選單 option 的 label 反查，避免顯示醜醜的 key）
        label_map = {opt.value: opt.label for opt in self.options}
        label = "、".join(label_map.get(k, k) for k in keys)
        if count is None:
            await interaction.followup.send(
                f"⚠️ 已切換為「{label}」，但線上抓取失敗或為空，維持原本播放。",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"🎶 已切換歌單為「{label}」，共 {count} 首。", ephemeral=True
            )


class PlaylistEditView(discord.ui.View):
    """「編輯歌單」彈出的多選面板（ephemeral，短時效，不需 persistent）"""

    def __init__(self, cog):
        super().__init__(timeout=180)
        self.add_item(PlaylistSelect(cog))


class MusicControlView(discord.ui.View):
    """音樂控制面板按鈕（persistent view，重啟後仍可互動）"""

    def __init__(self, cog):
        super().__init__(timeout=None)
        self.cog = cog
        # 根據 shuffle 狀態設定按鈕顏色
        if cog.player and cog.player.queue.shuffle:
            self.toggle_shuffle.style = discord.ButtonStyle.success  # 綠色
        else:
            self.toggle_shuffle.style = discord.ButtonStyle.secondary  # 灰色

    # ─── 第一排：點歌 + 歌單 + 收藏 ───
    @discord.ui.button(label="點歌", style=discord.ButtonStyle.primary, custom_id="music_request", emoji="🎵", row=0)
    async def request_song(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not _is_in_music_channel(self.cog, interaction.user):
            _log_failure(logging.INFO, interaction.user, None, "不在音樂語音頻道")
            await interaction.response.send_message(
                "🎧 請先加入音樂語音頻道才能點歌喔！", ephemeral=True
            )
            return
        await interaction.response.send_modal(SongRequestModal(self.cog))

    @discord.ui.button(label="歌單", style=discord.ButtonStyle.secondary, custom_id="music_queue", emoji="📋", row=0)
    async def show_queue(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        queue = self.cog.player.queue

        lines = []
        if queue.current:
            lines.append(f"▶ **{queue.current.title}**")

        # 插播佇列
        for i, song in enumerate(queue.interrupt_queue):
            lines.append(f"⚡ {i+1}. {song.title}")

        # shuffle 開啟時只顯示下一首
        if queue.shuffle:
            next_song = queue.peek_next()
            if next_song:
                lines.append(f"🔀 下一首：{next_song.title}")
            else:
                lines.append("🔀 隨機播放中")
        else:
            # 主歌單（顯示前 10 首）
            main_list = list(queue.main_queue)[:10]
            for i, song in enumerate(main_list):
                lines.append(f"{i+1}. {song.title}")
            remaining = len(queue.main_queue) - len(main_list)
            if remaining > 0:
                lines.append(f"...還有 {remaining} 首")

        if not lines:
            await interaction.followup.send("📋 歌單是空的", ephemeral=True)
        else:
            await interaction.followup.send("\n".join(lines), ephemeral=True)

    @discord.ui.button(label="收藏", style=discord.ButtonStyle.secondary, custom_id="music_favorite", emoji="⭐", row=0)
    async def favorite_song(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        player = self.cog.player
        if not player.queue.current:
            await interaction.followup.send("目前沒有在播放", ephemeral=True)
            return

        song = player.queue.current
        voice_channel = player.voice_client.channel if player.voice_client else None
        ok = await notify_song_liked(interaction.user, song, voice_channel=voice_channel)
        if ok:
            await interaction.followup.send(f"⭐ 已將 **{song.title}** 寄到你的私訊", ephemeral=True)
        else:
            await interaction.followup.send("⚠️ 無法寄送，請檢查你的私訊是否已開啟", ephemeral=True)

    # ─── 第二排：播放操作 ───
    @discord.ui.button(label="跳過", style=discord.ButtonStyle.secondary, custom_id="music_skip", emoji="⏭", row=1)
    async def skip_song(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        player = self.cog.player
        if player.voice_client and player.voice_client.is_playing():
            player.voice_client.stop()
            await interaction.followup.send("⏭️ 已跳過", ephemeral=True)
        else:
            await interaction.followup.send("目前沒有在播放", ephemeral=True)

    # custom_id 沿用舊的 music_stop 以相容既有面板；
    # 行為：重讀歌單檔 music_playlists.json（套用新增/刪改的歌單，免重啟），
    #       2 個以上歌單→彈出多選清單讓使用者挑；只有 0~1 個→直接重載最新線上歌單。
    @discord.ui.button(label="編輯歌單", style=discord.ButtonStyle.secondary, custom_id="music_stop", emoji="🎚️", row=1)
    async def edit_playlist(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        # 先重讀設定 + 補抓歌單名稱，讓彈出的清單顯示最新歌單與正確名稱
        await self.cog.refresh_playlist_config()
        playlists = self.cog.config.playlists if self.cog.config else []

        if len(playlists) >= 2:
            await interaction.followup.send(
                "🎚️ 選擇要播放的歌單（可複選，全選＝合併播放）：",
                view=PlaylistEditView(self.cog),
                ephemeral=True,
            )
            return

        # 只有 0~1 個歌單，沒得選 → 直接重載套用（等同舊的重置：同步線上加/刪歌）
        count = await self.cog.player.reload_playlist() if self.cog.player else None
        if count is None:
            await interaction.followup.send(
                "⚠️ 目前沒有可用歌單，請先在設定檔 playlist_url 填入歌單連結。",
                ephemeral=True,
            )
        else:
            await interaction.followup.send(
                f"♻️ 已重載最新線上歌單（共 {count} 首）。", ephemeral=True
            )

    @discord.ui.button(label="重播", style=discord.ButtonStyle.secondary, custom_id="music_replay", emoji="🔄", row=1)
    async def replay_song(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        player = self.cog.player
        if not player.queue.current:
            await interaction.followup.send("目前沒有在播放", ephemeral=True)
            return

        song = player.queue.current
        video_id = YTDLSource._extract_video_id(song.webpage_url)
        if video_id:
            cache_path = YTDLSource.get_cache_path(video_id)
            if cache_path:
                try:
                    os.remove(cache_path)
                except OSError:
                    pass

        player._replay = True
        if player.voice_client and player.voice_client.is_playing():
            player.voice_client.stop()
        await interaction.followup.send(f"🔄 重新抓取並播放：**{song.title}**", ephemeral=True)

    @discord.ui.button(label="隨機", style=discord.ButtonStyle.secondary, custom_id="music_shuffle", emoji="🔀", row=1)
    async def toggle_shuffle(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        queue = self.cog.player.queue
        queue.shuffle = not queue.shuffle
        status = "開啟" if queue.shuffle else "關閉"
        await interaction.followup.send(f"🔀 隨機播放已 **{status}**", ephemeral=True)
        # 存檔（重啟後保持狀態）
        self.cog.player._save_shuffle_state(queue.shuffle)
        if self.cog.player.announcer and self.cog.player.announcer._panel_message:
            await self.cog.player.announcer.refresh_panel()


class SongRequestModal(discord.ui.Modal):
    """點歌輸入框：貼網址直接加，打歌名先列搜尋結果讓本人選"""

    def __init__(self, cog):
        super().__init__(title="點歌", timeout=120)
        self.cog = cog
        self.query = discord.ui.TextInput(
            label="歌名或 YouTube 連結",
            placeholder="例如：稻香 周杰倫、https://youtube.com/watch?v=...",
            max_length=200,
            required=True,
        )
        self.add_item(self.query)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        query = self.query.value.strip()
        if not _is_in_music_channel(self.cog, interaction.user):
            _log_failure(logging.INFO, interaction.user, query, "不在音樂語音頻道")
            await interaction.followup.send(LEFT_CHANNEL, ephemeral=True)
            return
        if YTDLSource.is_url(query):
            await self._add_url(interaction, query)
        else:
            await self._offer_results(interaction, query)

    async def _add_url(self, interaction: discord.Interaction, url: str):
        user = interaction.user
        try:
            song = await self.cog.player.request_song(url, user, still_here=_still_here(self.cog, user))
        except Exception as e:  # 邊界：一次點歌的互動，抓不到只回本人一句原因、記 log
            _log_failure(logging.WARNING, user, url, "抓歌失敗", e)
            await interaction.followup.send(f"❌ 點歌失敗：{unplayable_reason(e)}", ephemeral=True)
            return
        if song is None:
            _log_failure(logging.INFO, user, url, "抓歌時離開了音樂語音頻道")
            await interaction.followup.send(LEFT_CHANNEL, ephemeral=True)
            return
        await _announce_request(interaction, song, len(self.cog.player.queue.interrupt_queue))

    async def _offer_results(self, interaction: discord.Interaction, query: str):
        try:
            results = await YTDLSource.search_videos(query)
        except YTDLError as e:
            _log_failure(logging.WARNING, interaction.user, query, "搜尋失敗", e)
            await interaction.followup.send("❌ 點歌失敗：搜尋失敗，晚點再試。", ephemeral=True)
            return
        if not results:
            _log_failure(logging.WARNING, interaction.user, query, "搜不到")
            await interaction.followup.send(
                f"❌ YouTube 沒搜到「{discord.utils.escape_markdown(query)}」。{CLARIFY_HINT}", ephemeral=True
            )
            return
        view = SongPickView(self.cog, query, results)
        view.message = await interaction.followup.send(view.text(), view=view, ephemeral=True)


class SongPickSelect(discord.ui.Select):
    """選歌清單的下拉選單：選項的值是第幾筆（從 0 起）。"""

    def __init__(self, results: list[SearchResult], on_pick):
        self._on_pick = on_pick
        options = []
        for i, result in enumerate(results):
            description = "・".join(part for part in (result.channel, _clock_text(result.duration)) if part)
            options.append(discord.SelectOption(
                label=f"{i + 1}. {result.title}"[:_OPTION_TEXT_LIMIT],
                value=str(i),
                description=description[:_OPTION_TEXT_LIMIT] or None,
            ))
        super().__init__(placeholder="選一首", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await self._on_pick(interaction, int(self.values[0]))


class SongPickView(discord.ui.View):
    """打歌名之後的選歌清單（只有本人看得到）：選了才抓那首加進點歌，一張清單只加一首。"""

    def __init__(self, cog, query: str, results: list[SearchResult]):
        super().__init__(timeout=PICK_TIMEOUT_SECONDS)
        self.cog = cog
        self.query = query
        self.results = results
        self.message: discord.WebhookMessage | None = None  # 清單那則，逾時時改它
        self._notice = ""  # 上一次選的那首放不了的說明，放在清單最上面
        self._lock = asyncio.Lock()  # 抓歌要幾秒，這段時間又選的等前一次做完
        self._done = False  # 已加進一首或取消了，不再收
        self.add_item(SongPickSelect(results, self.pick))

    def text(self) -> str:
        escape = discord.utils.escape_markdown
        lines = [self._notice] if self._notice else []
        lines.append(f"🔎 搜尋「{escape(self.query)}」的前 {len(self.results)} 筆，選一首加進點歌：")
        for i, result in enumerate(self.results):
            fields = [escape(result.title)]
            if result.channel:
                fields.append(escape(result.channel))
            if result.duration:
                fields.append(_clock_text(result.duration))
            lines.append(f"{i + 1}. " + "｜".join(fields))
        lines.append(f"都不是？{CLARIFY_HINT}")
        return "\n".join(lines)

    async def pick(self, interaction: discord.Interaction, index: int):
        await interaction.response.defer()
        user = interaction.user
        async with self._lock:
            if self._done:
                return
            result = self.results[index]
            if not _is_in_music_channel(self.cog, user):
                self._finish()
                _log_failure(logging.INFO, user, self.query, "選歌時已不在音樂語音頻道")
                await self._show(interaction, LEFT_CHANNEL, None)
                return
            try:
                song = await self.cog.player.request_song(result.url, user, still_here=_still_here(self.cog, user))
            except Exception as e:  # 邊界：一次選歌的互動，那首放不了就留著清單讓他改選、記 log
                _log_failure(logging.WARNING, user, self.query, f"抓歌失敗（第 {index + 1} 首 {result.url}）", e)
                self._notice = f"❌ 第 {index + 1} 首放不了：{unplayable_reason(e)}。選別首試試。"
                if self.is_finished():
                    # 抓歌的時候清單已經逾時，選單收不到了，不再擺出來
                    await self._show(interaction, PICK_TIMED_OUT, None)
                else:
                    await self._show(interaction, self.text(), self)
                return
            self._finish()
            if song is None:
                _log_failure(logging.INFO, user, self.query, f"抓歌時離開了音樂語音頻道（第 {index + 1} 首 {result.url}）")
                await self._show(interaction, LEFT_CHANNEL, None)
                return
            position = len(self.cog.player.queue.interrupt_queue)
        await self._show(interaction, f"✅ 已加進點歌：**{discord.utils.escape_markdown(song.title)}**", None)
        await _announce_request(interaction, song, position)

    async def _show(self, interaction: discord.Interaction, content: str, view: discord.ui.View | None):
        """改清單那則；改不成只記一行，不往外丟：歌可能已經加進去了，接著的公開那則要照發。"""
        try:
            await interaction.edit_original_response(content=content, view=view)
        except DISCORD_IO_ERRORS as e:
            logger.warning("[點歌] 選歌清單改不了：%s(%s) 輸入 %r｜%s", interaction.user.display_name,
                           interaction.user.id, self.query, str(e) or type(e).__name__)

    def _finish(self):
        self._done = True
        self.stop()

    async def on_timeout(self):
        if self._done or self._lock.locked() or self.message is None:
            # 加過了、取消了，或正在抓歌（抓完由那一次改清單）
            return
        self._done = True
        try:
            await self.message.edit(content=PICK_TIMED_OUT, view=None)
        except discord.HTTPException as e:
            logger.debug("[點歌] 選歌清單逾時，改不了那則：%s", e)


class Announcer:
    """負責在語音頻道內建聊天發送控制面板，換歌時自動 bump 到底部"""

    def __init__(self, bot: discord.Client, voice_channel_id: int, cog):
        self.bot = bot
        self.voice_channel_id = voice_channel_id
        self.cog = cog
        self._panel_message: discord.Message | None = None

    async def cleanup_old_panel(self):
        """啟動時清理上次殘留的面板訊息"""
        channel = self.bot.get_channel(self.voice_channel_id)
        if not channel:
            return
        old_id = self._load_panel_id()
        if old_id:
            # 刪不掉的只記警告、紀錄照樣清掉：舊面板留在頻道裡要人手動刪
            if (await delete_message(channel, old_id, what="[Announcer] 舊面板訊息", log=logger)).deleted:
                logger.info(f"[Announcer] 已清理舊面板訊息: {old_id}")
            self._save_panel_id(None)

    async def send_now_playing(self, song: Song):
        """換歌時：刪除舊面板 → 發新面板（auto bump）"""
        channel = self.bot.get_channel(self.voice_channel_id)
        if channel is None:
            return

        # 刪除舊面板
        await self._delete_panel()

        # 建立新 embed
        embed = discord.Embed(
            title="🎵 現在播放",
            description=f"**{song.title}**",
            color=0x1DB954
        )
        if song.thumbnail:
            embed.set_thumbnail(url=song.thumbnail)
        if song.duration > 0:
            embed.add_field(
                name="長度",
                value=_clock_text(song.duration),
                inline=True
            )
        embed.add_field(
            name="來源",
            value=f"[YouTube]({song.webpage_url})",
            inline=True
        )
        if song.requested_by_id:
            embed.add_field(
                name="點歌者",
                value=f"<@{song.requested_by_id}>",
                inline=True
            )

        # 發送新面板（含控制按鈕）
        view = MusicControlView(self.cog)
        self._panel_message = await channel.send(embed=embed, view=view)
        self._save_panel_id(self._panel_message.id)

    async def send_idle_panel(self):
        """閒置時顯示待機面板"""
        channel = self.bot.get_channel(self.voice_channel_id)
        if channel is None:
            return

        await self._delete_panel()

        embed = discord.Embed(
            title="🎵 音樂機器人",
            description="目前沒有播放中的歌曲\n點擊下方按鈕來點歌！",
            color=0x808080
        )
        view = MusicControlView(self.cog)
        self._panel_message = await channel.send(embed=embed, view=view)
        self._save_panel_id(self._panel_message.id)

    async def send_skipped_notice(self, song: Song, reason: str):
        """顯示跳過通知（版權、無法播放等），不影響控制面板"""
        channel = self.bot.get_channel(self.voice_channel_id)
        if channel is None:
            return

        embed = discord.Embed(
            title="⚠️ 無法播放，已跳過",
            description=f"**{song.title}**",
            color=0xFF4444
        )
        embed.add_field(name="原因", value=reason, inline=False)
        if song.webpage_url:
            embed.add_field(name="連結", value=f"[YouTube]({song.webpage_url})", inline=False)
        embed.set_footer(text="此歌曲已從歌單中移除")

        # 獨立訊息，5 秒後自動刪除
        try:
            msg = await channel.send(embed=embed, delete_after=15)
        except Exception:
            pass

    async def refresh_panel(self):
        """更新面板按鈕狀態（重新發送）"""
        if self._panel_message:
            try:
                view = MusicControlView(self.cog)
                await self._panel_message.edit(view=view)
            except (discord.NotFound, discord.HTTPException):
                pass

    async def _delete_panel(self):
        """安全刪除舊面板訊息"""
        if self._panel_message:
            try:
                await self._panel_message.delete()
            except (discord.NotFound, discord.HTTPException):
                pass
            self._panel_message = None
            self._save_panel_id(None)

    @staticmethod
    def _save_panel_id(message_id: int | None):
        """把面板訊息 ID 記進狀態檔；None＝面板已刪（明確寫 null，才不會退回讀到舊檔裡過期的 id）"""
        try:
            save_state("panel_message_id", message_id or None)
        except Exception as e:
            logger.warning(f"[Announcer] 儲存面板 ID 失敗: {e}")

    @staticmethod
    def _load_panel_id() -> int | None:
        """從狀態檔讀面板訊息 ID"""
        return read_state().get("panel_message_id")
