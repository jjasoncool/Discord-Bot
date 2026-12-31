"""/askai 附件的私人追問、公開成品與本人通知。製作成功才把問題、最後補充、回答和附件一起公開。

架構定位：介面層（`commands`），可以 import discord。依賴 `services.claude_documents`（一輪的單、交檔的介面、交檔那則
  的字、取消一輪）、`services.claude_usage`（本人新跨過的門檻）、`utils.discord_content`（回覆還在的那則、上傳上限、
  連結）、`utils.dm_notifier`（私訊）、`utils.discord_members`（找人、主伺服器）、`utils.background_tasks`。
  上層：`commands.llm_commands`（/askai 一題：照 `files_postable` 決定要不要建一輪、`document_round` 建、結束時
  交給 `DocumentRound.finish(on_complete=...)` 或 `end_round`；`LLMCommands.__init__` 登記交檔處。這位乾爹自己額度的門檻、
  開單時跟錢有關的拒絕用 `tell_privately` 只對本人講，私訊開頭照 `channel_pointer`）。
  下層：`services.claude_documents.get_document_orders()`（做檔服務交檔時叫 `deliver`；這裡叫它取消一輪）、discord.py。

介面：
- `gpu_choice`：保留原順位，輪到即自動判斷。只有本人可在期限內選擇線上代判或取消。
- `ReviseRequest`：只讓原發問者修改補充欄，每份草稿僅能成功提交一次。
- `ReferencePicker`：兩個入口共用選圖、補圖與製作確認，只有本人確認才交回原本的製作流程。
- `post_output`：兩家共用的單則問答與附件。`deliver_output` 收取 OpenAI 成品，Claude 等背景訂單完成。
- `FEATURE`：/askai 高階開單的功能名；`lock_for(user_id)`：一人一次一張的鍵。
- `files_postable(interaction)`：bot 與發問者在下指令的頻道都貼得了檔（不行就不給做檔工具）。
- `document_round(interaction)`：這一題的 `DocumentRound`（交檔在下指令的頻道、開單時沒有回覆對象、一人一把鍵、
  互動放 `origin`、跟錢有關的開單拒絕只給本人，一輪的回答送過之後才來的那句由這裡送）。
- `end_round(interaction, docs, sent)`：這一題結束（同步，在 finally 叫）：有貼出回答就放行交檔，一段都沒貼出去就在
  背景取消這一輪；還沒送的只給本人的那幾句照樣送；bot 停機中不動。
- `cancel_round(client, docs)`：取消這一輪，停在交檔之前、花了錢或跨了門檻的單與這一輪只給本人的那幾句只對本人講。
- `AskaiDocumentDesk(client)`：交檔的地方（`services.claude_documents.DocumentDesk`）：`upload_limit`、`deliver`；
  `tell_asker(order, lines, files=, dm=, posted=, guild=)` 送只給本人的那則（取消一輪也用它）。
- `tell_privately(client, origin, user_id, lines, what=, files=, dm=, guild=, pointer=)`：只給本人的一則怎麼送（不綁
  做檔單）：互動沒過期用只有本人看得到的一則，不然私訊。
- `channel_pointer(channel_id, head=)`：交給 `tell_privately(pointer=)` 的那一行，私訊開頭指回問那題的頻道。
- `TOO_BIG_TAIL`、`INTERRUPTED_PUBLIC`、`SPENT`、`INTERRUPTED_SPENT`、`CANCELLED_SPENT`、`NOT_POSTED`、`DM_TOO_BIG`：
  給人看的字。

規則：
- 新訂單沒有公開回覆對象。取消、重啟、未完成或驗檔失敗只通知本人；留有舊回答編號的訂單沿用原回覆方式。
- 花費、公開那則拿掉的原因、本人新跨過的門檻只給本人：互動還沒過期用只有本人看得到的一則；過期、送不出去、重啟後
  （沒有互動）改私訊。私訊送不到只記一行、不重試（額度在乾爹面板看得到）。
- 開單時跟錢有關的拒絕（剩多少、最少要多少）也只給本人：這一輪開 `private_money`，模型只拿到「這次做不了」；那句跟
  回答一起送（`take_private_notes`），回答沒送成的在 `end_round`、`cancel_round` 送，那之後才來的由這一輪的
  `on_private_note` 送。不論哪條路送，每行都跟回答後面那則一樣用小字（`-# `）。
- 沒有回答可以回覆（重啟時那題還沒回答）或公開那則貼不出去：做好的檔私訊給本人，先送文字（為什麼沒貼在頻道、做好了
  哪些、花費），再送放得進私訊上限的檔，放不進的寫在文字裡。`deliver` 回的是公開那則貼出去了沒。
- 交給背景製檔前取消或出錯就取消這一輪：已開的單停下、照已花的結算，只對停在交檔之前、
  花了錢或跨了門檻的講。bot 停機中（`client.is_closed()`）不動：單留在表上給重啟收尾。
- 交檔與取消後的告知都是邊界：Discord 的錯接住、記一行，不讓例外回到做檔服務。

例外與決策：
- 交檔的頻道 id 放在做檔單原本的 `thread_id`（欄與表都不改名）；一次一張的鍵另給（`lock_for`）：同一人的 /askai 一次
  一張，不擋他自己乾爹串裡的單。
- 找頻道用 `get_partial_messageable`，不另外向 Discord 讀：一般頻道、討論串都送得進去，封存而沒鎖的討論串送出時
  Discord 會自己解封；鎖住的在 `files_postable` 就擋了。
- 表上沒有伺服器 id：重啟後用 `main_guild`（bot 只服務一個伺服器）。
- 發問者自己在那個頻道不能附加檔案就不給做檔工具：頻道不讓他貼檔的地方也不替他貼（他可以到乾爹串做）。
"""
from __future__ import annotations

import asyncio
import functools
import logging
import time
from dataclasses import replace
from typing import Any, Awaitable, Callable, Optional, Sequence

import discord

from services import openai_images, openai_outputs
from services.claude_documents import (MONEY_REASONS, Delivery, DocFile, DocOrder, DocumentRound, delivery_lines,
                                       get_document_orders, withheld_lines)
from services.claude_usage import notice_lines
from utils.background_tasks import spawn
from utils.discord_content import (DISCORD_IO_ERRORS, DM_UPLOAD_LIMIT, ReplySender, attachment_files, channel_url, masked_link,
                                   send_model_text, sent_ids, upload_limit as discord_upload_limit)
from utils.discord_members import main_guild, resolve_user
from utils.dm_notifier import send_dm
from utils.output_intent import GPU_RETRY_SECONDS, GPU_WAIT_SECONDS, REFERENCE_QUERY_LIMIT, PendingGpu

logger = logging.getLogger(__name__)

#: /askai 高階開的單（授權表、開關、做檔的格式、位子、交檔處都照這個名字）
FEATURE = "askai_premium"

#: 太大的檔那一行最後接的：/askai 不能改上一份，請他精簡後重問
TOO_BIG_TAIL = "，可以請她精簡一點、再問一次"
#: 重啟時做到一半：公開那則只講這句，記了多少私下講
INTERRUPTED_PUBLIC = "檔沒做完：做到一半時 bot 重新啟動了，要的話再問一次"
#: 只給本人的那則開頭：這份的花費
SPENT = "這份檔花了 ${cost:.2f}（記在你的乾爹額度）"
INTERRUPTED_SPENT = "做檔中斷（bot 重新啟動），這份{capped}記 ${cost:.2f}"
CANCELLED_SPENT = "這題取消了，檔也不貼了；這份記 ${cost:.2f}"
#: 公開那則沒貼成：只給本人的那則改寫做好了哪些、沒做成的原因（跟錢有關的也寫）
NOT_POSTED = "檔沒貼在頻道裡（{why}）"
_NO_ANSWER = "那題的回答沒貼出來"
_POST_FAILED = "貼不進那個頻道"
#: 私訊附不上的檔（私訊用不到伺服器的加成上限）
DM_TOO_BIG = "{name} 太大（{size:.1f} MB），私訊放不下（上限 {limit:.1f} MB）"
#: 私訊開頭指回那題的那一行
_DM_HEAD = "/askai 做檔：{link}"
_MB = 1024 * 1024

_THREAD_TYPES = frozenset({discord.ChannelType.public_thread, discord.ChannelType.private_thread,
                           discord.ChannelType.news_thread})


class _ScopedRequest(discord.ui.View):
    """本人、原頻道、固定期限。另開的指令與過期表單不能拿走這份草稿。"""

    closed_notice = "這份需求已送出、取消或逾時，請重新提問。"

    def __init__(self, scope, *, private_thread=False, timeout=300):
        super().__init__(timeout=timeout)
        self.scope = scope
        self.private_thread = private_thread
        self.deadline = time.monotonic() + timeout
        self.busy = False
        self.message: discord.Message | None = None

    @staticmethod
    def _scope(interaction):
        return interaction.guild.id if interaction.guild else None, interaction.channel_id, interaction.user.id

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self._scope(interaction) != self.scope:
            error = "只有原發問者能在原頻道操作這一題。"
        elif self.is_finished() or time.monotonic() >= self.deadline:
            error = self.closed_notice
        else:
            return True
        await interaction.response.send_message(error, ephemeral=True)
        return False

    def notice(self, text: str) -> str:
        # 私人串有回覆指向的小字能標記原題已處理，不把操作說明當模型的回答。
        return "-# " + text if self.private_thread else text

    def _button(self, label, action, *, primary=False):
        style = discord.ButtonStyle.primary if primary else discord.ButtonStyle.secondary
        button = discord.ui.Button(label=label, style=style)

        async def handle(interaction):
            if not await self.interaction_check(interaction):
                return
            if button not in self.children or self.busy:
                await interaction.response.send_message("正在處理或選項已更新，請看最新畫面。", ephemeral=True)
                return
            await action(interaction)

        button.callback = handle
        self.add_item(button)

    async def _close_message(self, text: str) -> None:
        if self.message is not None:
            try:
                await self.message.edit(content=self.notice(text), view=None, attachments=[], embeds=[])
            except DISCORD_IO_ERRORS:
                logger.debug("本題操作按鈕已無法更新")

    async def on_timeout(self) -> None:
        self.stop()
        await self._close_message("操作時間已過，已取消這次需求。")


_CHOICE_SECONDS = 60


class _GpuChoiceView(_ScopedRequest):
    closed_notice = "這些選項已關閉，請看本題的最新狀態。"

    async def on_timeout(self) -> None:
        # 原本的排隊可能還在繼續。由 gpu_choice 依最終狀態更新同一則提示。
        self.stop()


async def gpu_choice(*, scope: tuple, send: Callable[..., Awaitable[Any]], model: str | None,
                     remaining: float, rounds: int, private_thread: bool, busy: bool,
                     pending: PendingGpu | None = None) -> str:
    """排隊期間輪到就收按鈕。只有本人成功退出本地排隊且 Discord 確認收件，才能改用線上。"""
    if pending is not None and pending.ready.done():
        return "local"
    view = _GpuChoiceView(scope, private_thread=private_thread, timeout=_CHOICE_SECONDS)
    choice = None
    local_status = "已輪到這一題，正由本地模型判斷需求。"

    def local_ready(_):
        view.stop()

    async def select(value, status, interaction):
        nonlocal choice
        # 先定下哪一邊取得這題，不能在 Discord 確認按鈕期間同時啟動兩邊。
        view.busy = True
        if pending is not None and (pending.ready.done() or (value != "wait" and not pending.withdraw())):
            choice = "local"
            view.stop()
            await interaction.response.send_message(local_status, ephemeral=True)
            return
        # 繼續排隊不需要額外授權，回執失敗仍照沒按按鈕的預設行為。
        keep_waiting = pending is not None and value == "wait"
        choice = "wait" if keep_waiting else "cancel"
        try:
            if keep_waiting:
                # 回應期間也可能已輪到。由下面同一處更新狀態，避免蓋掉已開始的提示。
                receipt = await interaction.response.defer()
            else:
                receipt = await interaction.response.edit_message(content=view.notice(status), view=None)
        except (*DISCORD_IO_ERRORS, discord.InteractionResponded):
            receipt = None
        if receipt is not None and not view.is_finished() and time.monotonic() < view.deadline:
            choice = value
        view.stop()
        if receipt is None and not keep_waiting and not (pending is not None and pending.ready.done()):
            await view._close_message("無法確認選擇，已取消。")

    reason = f"顯示卡忙碌，已等候至少 {GPU_WAIT_SECONDS} 秒。" if busy else "本地模型暫時無法判斷需求。"
    if pending is not None:
        wait_status = "已保留原順位，輪到會自動由本地模型判斷。"
        text = f"{reason}{wait_status}不必按「繼續等待」。{_CHOICE_SECONDS} 秒後按鈕會關閉，排隊繼續。"
    else:
        wait_status = "繼續等候本地模型。"
        text = (f"{reason}請在 {_CHOICE_SECONDS} 秒內選擇，逾時會取消。"
                f"按「繼續等待」會重試本地判斷，再排隊 {GPU_RETRY_SECONDS} 秒仍未輪到就顯示選項，原順位會保留。")
    view._button("繼續等待", functools.partial(select, "wait", wait_status), primary=True)
    if model and remaining > 0 and rounds > 0:
        text += (f" 選「線上代判」會將原題及補充交給 {model} 判斷需求，最多 {rounds} 輪，"
                 f"預扣估計上限 US${remaining:.6f}，按實際用量計入乾爹額度。回答與製作費用另計。")
        view._button("線上代判", functools.partial(select, "online", "已選擇線上代判，將重新核對權限及額度。"))
    view._button("取消", functools.partial(select, "cancel", "已取消這一題。"))
    if pending is not None:
        pending.ready.add_done_callback(local_ready)
    try:
        # Discord 會在收到點擊時重設 View 的計時器。用固定期限限制整次等待。
        async with asyncio.timeout(_CHOICE_SECONDS):
            view.message = await send(view.notice(text), view=view)
            if view.message is None:
                choice = "cancel"
            else:
                await view.wait()
    except asyncio.CancelledError:
        view.stop()
        if pending is not None:
            pending.withdraw()
        await view._close_message("本次需求已取消。")
        raise
    except (*DISCORD_IO_ERRORS, discord.InteractionResponded):
        if view.message is None:
            choice = "cancel"
    finally:
        if pending is not None:
            pending.ready.remove_done_callback(local_ready)
        view.stop()
    if choice == "local" or (pending is not None and pending.ready.done()):
        await view._close_message(local_status)
        return "local"
    if choice is None or (pending is not None and choice == "wait"):
        await view._close_message(wait_status if pending is not None else "未能在期限內確認，已取消。")
        if pending is not None and pending.ready.done():
            await view._close_message(local_status)
            return "local"
        return "wait" if pending is not None else "cancel"
    return choice


class ReviseRequest(_ScopedRequest):
    """每次追問只替換補充欄，沿用原題及模型。"""

    def __init__(self, interaction, question: str, submit: Callable[[discord.Interaction, str], Awaitable[None]],
                 *, supplement: str = "", missing: str = "", limit: int = 4000):
        super().__init__(self._scope(interaction))
        self.question = question
        self.supplement = supplement
        self.missing = missing
        self.limit = limit
        self.submit = submit

    @discord.ui.button(label="補充需求", style=discord.ButtonStyle.primary)
    async def revise(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(_Revision(self))

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="已取消這份需求，未製作附件。", view=None)


class _Revision(discord.ui.Modal):
    def __init__(self, draft: ReviseRequest):
        super().__init__(title="補充這次的製作需求", timeout=max(1, draft.deadline - time.monotonic()))
        self.draft = draft
        preview = draft.question if len(draft.question) <= 900 else draft.question[:899] + "…"
        self.add_item(discord.ui.TextDisplay(f"**原始問題**\n{preview}\n\n{draft.missing}"))
        self.text = discord.ui.TextInput(style=discord.TextStyle.paragraph, default=draft.supplement or None,
                                        max_length=draft.limit)
        self.add_item(discord.ui.Label(text="補充內容", component=self.text,
                                      description="只需補充或修正，保留原模型和附圖。補齊後使用乾爹額度。成功時原題、本欄最後版本、回答和成品會公開。"))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        question = self.text.value.strip()
        if not await self.draft.interaction_check(interaction):
            return
        if not question or question == self.draft.supplement.strip() or len(question) > self.draft.limit:
            await interaction.response.send_message("請按原按鈕補上新內容再送出。", ephemeral=True)
            return
        # 同一按鈕可開出多份表單。驗過身分後先占用，再讓出執行權。
        self.draft.stop()
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.draft._close_message("已收到補充內容。")
        await self.draft.submit(interaction, question)


class ReferencePicker(_ScopedRequest):
    """每次只看一批縮圖。選中後另驗原圖並顯示實際會送出的版本，不因點了預覽就計費。"""

    def __init__(self, scope, *,
                 lookup: Callable[[str], Awaitable[tuple[str, list[openai_images.Candidate]]]],
                 authorize: Callable[[], Awaitable[bool]],
                 submit: Callable[[discord.Interaction, openai_images.SelectedReference], Awaitable[None]] | None,
                 private_thread: bool = False):
        super().__init__(scope, private_thread=private_thread)
        self.lookup = lookup
        self.subject = ""
        self.remaining: list[openai_images.Candidate] = []
        self.corrections = 0
        self.authorize = authorize
        self.submit = submit
        self.page: list[tuple[openai_images.Candidate, bytes]] = []
        self.selected: openai_images.SelectedReference | None = None

    async def search(self, subject: str) -> bool:
        if not await self.authorize():
            return False
        self.subject, self.remaining = await self.lookup(subject)
        if self.remaining and not await self.authorize():
            return False
        await self.next_page()
        return not self.page or await self.authorize()

    async def on_timeout(self):
        if self.submit:
            await super().on_timeout()
        elif self.message is not None:
            # 只找圖時，縮圖與出處本身就是答案。
            self.stop()
            try:
                await self.message.edit(view=None)
            except DISCORD_IO_ERRORS:
                logger.debug("選圖按鈕已無法更新")

    async def next_page(self):
        self.page = []
        # 有些圖床不接受外部下載。單批失敗仍試下一批，整次等待有上限。
        try:
            async with asyncio.timeout(12):
                while self.remaining and not self.page:
                    batch, self.remaining = self.remaining[:3], self.remaining[3:]
                    previews = await asyncio.gather(*(openai_images.load_candidate(c, preview=True) for c in batch))
                    self.page = [(c, data) for c, data in zip(batch, previews) if data]
        except TimeoutError:
            self.remaining.clear()

    def render(self):
        """回覆對象被刪除時 ReplySender 會重送，附件必須能從頭重建。"""
        self.clear_items()
        embeds: list[discord.Embed] = []
        pictures: dict[str, bytes] = {}
        if self.selected:
            text = "確認後會將本題文字與這張圖交給原模型製作，計入乾爹額度。"
            if self.private_thread:
                text += "成功後在本串附上成品與參考圖。"
            else:
                text += "成功後公開問題、最後補充、回答與成品。"
                text += ("這張網路參考圖也會一起公開。" if self.selected.from_web
                         else "按「確認製作」會保留上傳圖片的隱私。要一併公開，請選「製作並公開參考圖」。")
            pictures["selected.jpg"] = self.selected.data
            embeds.append(discord.Embed(title="確認參考圖").set_image(url="attachment://selected.jpg"))
            self._button("確認製作", self._confirm, primary=True)
            if not self.private_thread and not self.selected.from_web:
                self._button("製作並公開參考圖", functools.partial(self._confirm, share_upload=True))
            if self.page:
                self._button("重新選擇", self._back)
        else:
            text = f"搜尋主體「{self.subject}」。"
            if not self.subject:
                text = "無法確認要搜尋的主體，沒有送出圖片查詢。"
            elif not self.page:
                text += "沒有找到合適或能讀取的參考圖。"
            else:
                text += "點圖片標題可看來源。"
            if self.page and self.submit:
                text += "請於 5 分鐘內選一張，再確認是否製作。"
            for index, (candidate, data) in enumerate(self.page, 1):
                name = f"preview-{index}.jpg"
                pictures[name] = data
                embeds.append(discord.Embed(title=f"參考圖 {index} · 來源", url=candidate.source)
                              .set_image(url=f"attachment://{name}"))
                if self.submit:
                    self._button(f"選擇 {index}", functools.partial(self._select, candidate), primary=True)
            if self.remaining:
                self._button("再找一批", self._more)
            if (self.submit or not self.subject) and self.corrections < 2:
                self._button("更正搜尋名稱" if self.subject else "填寫搜尋名稱", self._rename)
            if self.submit:
                self._button("都不合適，改上傳" if self.page else "上傳參考圖", self._upload)
        if self.submit:
            self._button("取消", self._cancel)

        def files():
            return attachment_files(pictures.items())

        return self.notice(text), embeds, files

    async def _update(self, note=""):
        if self.message is not None and not self.is_finished():
            text, embeds, files = self.render()
            await self.message.edit(content=text + note, embeds=embeds, attachments=files(),
                                    view=self if self.children else None)
            if not self.children:
                self.stop()

    async def _upload(self, interaction):
        await interaction.response.send_modal(_UploadReference(self))

    async def _rename(self, interaction):
        await interaction.response.send_modal(_ReferenceSubject(self))

    async def _cancel(self, interaction):
        self.stop()
        await interaction.response.edit_message(content=self.notice("已取消，未製作圖片。"), attachments=[], embeds=[], view=None)

    async def _confirm(self, interaction, *, share_upload=False):
        if self.selected and self.submit:
            self.stop()
            await interaction.response.defer(ephemeral=True, thinking=True)
            if not await self.authorize():
                await interaction.followup.send("原題或權限已變更，未製作圖片。", ephemeral=True)
                await self._close_message("這次製作已停止。")
                return
            await self._close_message("已收到製作確認。")
            selected = replace(self.selected, share_upload=share_upload or self.private_thread)
            await self.submit(interaction, selected)

    async def _back(self, interaction):
        self.selected = None
        await interaction.response.defer()
        await self._update()

    async def _more(self, interaction):
        await self._select(None, interaction)

    async def _select(self, choice, interaction):
        self.busy = True
        try:
            await interaction.response.defer()
            if not await self.authorize():
                self.stop()
                await self._close_message("原題或權限已變更，請重新提問。")
                return
            if choice is None:
                await self.next_page()
                await self._update()
                return
            online = isinstance(choice, openai_images.Candidate)
            data = (await openai_images.load_candidate(choice) if online
                    else await openai_images.load_reference(choice))
            if data:
                self.selected = openai_images.SelectedReference(data, online)
                await self._update()
                return
            if online:
                self.page = [(c, img) for c, img in self.page if c != choice]
                if not self.page:
                    await self.next_page()
            await self._update(" 這張圖無法使用，請換一張 PNG、JPG 或靜態 WebP。")
        finally:
            self.busy = False


class _ReferenceSubject(discord.ui.Modal):
    """更正名稱不重判製作需求，不再花費線上代判額度。"""

    def __init__(self, draft: ReferencePicker):
        super().__init__(title="搜尋參考圖", timeout=max(1, draft.deadline - time.monotonic()))
        self.draft = draft
        self.name_input = discord.ui.TextInput(default=draft.subject, max_length=REFERENCE_QUERY_LIMIT)
        self.add_item(discord.ui.Label(text="原題中的人物或主體名稱", component=self.name_input,
                                      description="只填原題或補充中連續的名稱，不要填整句、場景或服裝。"))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        draft = self.draft
        if not await draft.interaction_check(interaction):
            return
        if draft.busy or draft.selected or draft.corrections >= 2:
            await interaction.response.send_message("選項已變動，請看最新畫面。", ephemeral=True)
            return
        draft.busy = True
        draft.corrections += 1
        try:
            await interaction.response.defer()
            if await draft.search(self.name_input.value):
                await draft._update()
            else:
                draft.stop()
                await draft._close_message("原題或權限已變更，請重新提問。")
        finally:
            draft.busy = False


class _UploadReference(discord.ui.Modal):
    def __init__(self, draft: ReferencePicker):
        super().__init__(title="上傳參考圖", timeout=max(1, draft.deadline - time.monotonic()))
        self.draft = draft
        self.file = discord.ui.FileUpload(required=True, min_values=1, max_values=1)
        self.add_item(discord.ui.Label(text="一張 PNG、JPG 或靜態 WebP", component=self.file,
                                      description="保留原題與補充。看過預覽並確認後才製作。"))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.draft.interaction_check(interaction):
            return
        if self.draft.busy or self.draft.selected or len(self.file.values) != 1:
            await interaction.response.send_message("選項已變動或缺少圖片，請看最新畫面。", ephemeral=True)
            return
        await self.draft._select(self.file.values[0], interaction)


def lock_for(user_id: Any) -> str:
    """/askai 一人一次一張的鍵：換個頻道問也是同一把；跟乾爹串的鍵（照串）不同，不互相擋。"""
    return f"askai:{user_id}"


def files_postable(interaction, *, member=None) -> bool:
    """排隊前看互動的權限，付費前再用目前的成員和頻道查一次，避免沿用已失效的權限。

    bot 要：檢視頻道、附加檔案、讀取訊息歷史（回覆指向要它）、送訊息（討論串看在討論串送訊息）；鎖住的討論串另外要
    管理討論串；私人討論串另外要管理討論串或 bot 在串裡。任一項沒有就不給做檔工具：做好了也貼不出去。"""
    app = interaction.app_permissions
    channel = interaction.channel
    if member is not None:
        guild = interaction.guild
        channel = guild.get_channel_or_thread(interaction.channel_id)
        if channel is None or guild.me is None or member.id != interaction.user.id:
            return False
        if not channel.permissions_for(member).attach_files:
            return False
        app = app & channel.permissions_for(guild.me)
    kind = getattr(channel, "type", None)
    in_thread = kind in _THREAD_TYPES
    send = app.send_messages_in_threads if in_thread else app.send_messages
    if not (app.view_channel and app.attach_files and app.read_message_history and send):
        return False
    if in_thread and getattr(channel, "locked", False) and not app.manage_threads:
        return False
    if kind == discord.ChannelType.private_thread and getattr(channel, "me", None) is None and not app.manage_threads:
        return False
    return bool(interaction.permissions.attach_files)


def document_round(interaction) -> DocumentRound:
    """這一題的做檔單一輪：交檔在下指令的頻道；開單時還沒有回覆對象（「思考中」與排隊訊息只有本人看得到，不能回覆），
    回答貼出去後 `end_round` 才接上；一人一把鍵；互動放 `origin`，交檔處拿它找伺服器、送只有本人看得到的那則。
    回答是公開的：跟錢有關的開單拒絕只給本人（`private_money`），回答送過之後才來的那句在背景另送。"""
    docs = DocumentRound(thread_id=interaction.channel_id, reply_targets=[], lock=lock_for(interaction.user.id),
                         origin=interaction, private_money=True)
    client = interaction.client
    docs.on_private_note = lambda text: spawn(_tell_notes(client, docs, [text]), name="/askai 做檔只給本人的一句")
    return docs


def end_round(interaction, docs: DocumentRound, sent: Sequence) -> None:
    """這一題結束了（同步，在處理這題的 finally 叫）。`sent` 是貼出去的回答那幾則：有的話放行交檔，回覆對象從最後一段
    往前排（最後一段被刪了就回覆前一段），跟回答一起送的那則沒送成的只給本人的那幾句在背景另送；一段都沒貼出去（按
    取消、連帶取消、回答前出錯）就在背景取消這一輪，已開的單停下、照已花的結算，之後才開成的撤掉。bot 停機中不動：
    取消會把該留給重啟收尾的單記成取消。"""
    client = interaction.client
    if client.is_closed():
        return
    ids = sent_ids(sent)
    if ids:
        docs.finish(list(reversed(ids)))
        # 回答送到一半出錯：跟回答一起送的那則沒送成
        leftover = docs.take_private_notes()
        if leftover:
            spawn(_tell_notes(client, docs, leftover), name="/askai 做檔只給本人的一句")
        return
    spawn(cancel_round(client, docs), name="/askai 做檔取消這一輪")


async def cancel_round(client, docs: DocumentRound) -> None:
    """取消這一輪；這一輪只給本人的那幾句（開單時跟錢有關的拒絕）照樣只對本人講；這次停在交檔之前的單（已經交過、
    自己收完的不再講一次）花了錢或跨了本人的門檻，只對本人講。"""
    stopped = await get_document_orders().cancel_round(docs)
    notes = docs.take_private_notes()
    if notes:
        await _tell_notes(client, docs, notes)
    desk = AskaiDocumentDesk(client)
    for order in stopped:
        notes = notice_lines(order.notices, order.charge.user_id)
        if order.spent_usd <= 0 and not notes:
            continue
        await desk.tell_asker(order, [CANCELLED_SPENT.format(cost=order.spent_usd), *notes])


async def _tell_notes(client, docs: DocumentRound, lines: Sequence[str]) -> None:
    """這一輪只給本人的那幾句（開單時跟錢有關的拒絕），私訊時指回問那題的頻道。每行用小字：跟回答後面那則送的同一句
    長得一樣。"""
    user = getattr(docs.origin, "user", None)
    await tell_privately(client, docs.origin, getattr(user, "id", None), [f"-# {line}" for line in lines],
                         what="/askai 做檔沒開單", pointer=channel_pointer(docs.thread_id))


def channel_pointer(channel_id: Any, head: str = _DM_HEAD) -> Callable[[Any], list[str]]:
    """交給 `tell_privately(pointer=)` 的：私訊開頭指回問那題的頻道的一行，`head` 是那一行的樣子（含 `{link}`）；
    不知道伺服器就不寫。"""
    def pointer(guild) -> list[str]:
        if guild is None:
            return []
        return [head.format(link=masked_link("問那題的頻道", channel_url(guild.id, channel_id)))]
    return pointer


def _origin_guild(client, origin):
    """那題的伺服器：還有互動就照互動，沒有（重啟後）用主伺服器。"""
    guild = getattr(origin, "guild", None)
    return guild if guild is not None else main_guild(client)


async def tell_privately(client, origin, user_id: Any, lines: Sequence[str], *, what: str,
                         files: Sequence[DocFile] = (), dm: bool = False, guild: Any = None,
                         pointer: Optional[Callable[[Any], Sequence[str]]] = None) -> None:
    """只給本人的一則（做檔的花費、開單時跟錢有關的拒絕、/askai 這位乾爹自己額度的門檻都用它）。`origin` 是那題的互動：
    還沒過期、不用附檔（`dm` 是 False）時用只有本人看得到的一則；沒有互動（重啟後）、過期、送不出去、要附檔時私訊：
    開頭接 `pointer(伺服器)` 給的幾行（指回那題），`files` 另送一則。私訊送不到只記一行；`what` 是 log 裡講這是哪件事的
    開頭。Discord 的錯都接住、不往外丟。"""
    text = "\n".join(lines)
    if not dm and origin is not None and not origin.is_expired():
        try:
            await origin.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
            return
        except DISCORD_IO_ERRORS as exc:   # 邊界：剛好過期、互動的 webhook 不在了：改私訊
            logger.info("%s：只有本人看得到的那則送不出去（%s），改私訊", what, type(exc).__name__)
    guild = guild if guild is not None else _origin_guild(client, origin)
    user = None
    if user_id:
        try:
            user = await resolve_user(client, int(user_id), guild=guild)
        except DISCORD_IO_ERRORS as exc:   # 邊界：找不到人就當私訊送不到
            logger.info("%s：找不到本人（%s）", what, type(exc).__name__)
    head = list(pointer(guild)) if pointer is not None else []
    if user is None or await send_dm(user, content="\n".join([*head, text])) is None:
        logger.info("%s：本人那則沒送到", what)
        return
    if files:
        attachments = _attachments(files)
        if await send_dm(user, files=attachments) is None:
            logger.info("%s：私訊的檔沒送到", what)


def _attachments(files: Sequence[DocFile]) -> list[discord.File]:
    return attachment_files((doc.name, doc.data) for doc in files)


def _dm_files(files: Sequence[DocFile], lines: list[str]) -> list[DocFile]:
    lines += [DM_TOO_BIG.format(name=doc.name, size=len(doc.data) / _MB, limit=DM_UPLOAD_LIMIT / _MB)
              for doc in files if len(doc.data) > DM_UPLOAD_LIMIT]
    return [doc for doc in files if len(doc.data) <= DM_UPLOAD_LIMIT]


async def post_output(interaction, public: str, file: DocFile, *, details: str = "", reference: DocFile | None = None):
    """問答與成品只送一次。長文接在同一則訊息的內嵌欄，避免先公開問題才發現附件貼不出去。"""
    if interaction.is_expired():
        return None
    extra = {"embed": discord.Embed(description=details)} if details else {}

    async def send(content, **kwargs):
        return await interaction.followup.send(content, files=_attachments(openai_outputs.output_files(file, reference)),
                                               ephemeral=False, wait=True,
                                               **kwargs, **extra)

    try:
        posted = await send_model_text(send, public, mention_users=[interaction.user])
        return posted[0]
    except DISCORD_IO_ERRORS:
        logger.warning("/askai 附件未能貼到原頻道，改交本人")
        return None


async def deliver_output(interaction, private: Sequence[str], file: DocFile | None = None, *,
                         reference: DocFile | None = None,
                         publish: Callable[[DocFile], Awaitable[Any]] | None = None) -> None:
    """公開送出失敗時改私訊現有檔案，不能重叫模型。"""
    lines = list(private)
    backup = []
    if file is not None and (publish is None or await publish(file) is None):
        lines.insert(0, "原頻道無法貼出附件，改用私訊交付。")
        backup = _dm_files(openai_outputs.output_files(file, reference), lines)
    if lines:
        await tell_privately(interaction.client, interaction, interaction.user.id, lines, what="/askai 生成附件",
                             files=backup, dm=bool(backup), pointer=channel_pointer(interaction.channel_id))


class AskaiDocumentDesk:
    """Claude 背景交檔。公開那則貼不出去時只交本人，費用與門檻一律私下通知。"""

    def __init__(self, client):
        self.client = client

    def _guild(self, order: DocOrder):
        """交檔的伺服器：還有互動就照互動，重啟後（沒有互動）用主伺服器。"""
        return _origin_guild(self.client, order.origin)

    async def upload_limit(self, order: DocOrder) -> Optional[int]:
        guild = self._guild(order)
        return discord_upload_limit(guild) if guild is not None else None

    async def deliver(self, order: DocOrder, delivery: Delivery) -> bool:
        guild = self._guild(order)
        posted, why = None, None
        if order.on_complete is not None:
            posted = await order.post_completed(delivery)
            if posted is None:
                why = _POST_FAILED if delivery.files else "未取得完整成品"
        elif not order.reply_targets:
            why = _NO_ANSWER
        elif guild is None:
            logger.warning("/askai 做檔 %s：找不到伺服器，公開那則不貼", order.order_id)
            why = _POST_FAILED
        else:
            posted = await self._post(order, delivery, guild)
            why = None if posted is not None else _POST_FAILED
        if delivery.interrupted:
            lines = [INTERRUPTED_SPENT.format(capped="照上限" if delivery.reserved_cost else "", cost=delivery.cost_usd)]
            dm_files: list[DocFile] = []
        elif why is not None:
            lines = [NOT_POSTED.format(why=why), *delivery_lines(delivery, too_big_tail=TOO_BIG_TAIL),
                     SPENT.format(cost=delivery.cost_usd)]
            dm_files = list(delivery.files)
        else:
            lines = [SPENT.format(cost=delivery.cost_usd), *withheld_lines(delivery, MONEY_REASONS)]
            dm_files = []
        fitting = _dm_files(dm_files, lines)
        lines += notice_lines(delivery.notices, order.charge.user_id)
        await self.tell_asker(order, lines, files=fitting, dm=bool(dm_files),
                              posted=posted if not delivery.interrupted else None, guild=guild)
        return posted is not None

    async def _post(self, order: DocOrder, delivery: Delivery, guild) -> Any:
        """公開那則：回覆回答的最後一段，附做好的檔（不附原稿），不 @ 任何人；回貼出去的那則，貼不出去回 None。"""
        if delivery.interrupted:
            text = INTERRUPTED_PUBLIC
        else:
            text = "\n".join(delivery_lines(delivery, too_big_tail=TOO_BIG_TAIL, withhold=MONEY_REASONS))
        attached = list(delivery.files)

        def files() -> list:
            return _attachments(attached)

        try:
            channel = self.client.get_partial_messageable(order.thread_id, guild_id=guild.id)
            return await ReplySender(channel, order.reply_targets, log=logger)(
                text, files_factory=files if attached else None, allowed_mentions=discord.AllowedMentions.none())
        except DISCORD_IO_ERRORS as exc:   # 邊界：一次交檔；貼不出去改私訊本人，服務照樣刪檔、記沒交成
            logger.warning("/askai 做檔 %s：公開那則貼不出去 channel=%s：%s: %s", order.order_id, order.thread_id,
                           type(exc).__name__, exc)
            return None

    async def tell_asker(self, order: DocOrder, lines: Sequence[str], *, files: Sequence[DocFile] = (),
                         dm: bool = False, posted: Any = None, guild: Any = None) -> None:
        """只給本人的那則。互動還沒過期、不用附檔（`dm` 是 False）時用只有本人看得到的一則；過期、送不出去、重啟後、
        要附檔時私訊（開頭一行指回那題，`files` 另送一則）。私訊送不到只記一行。"""
        await tell_privately(self.client, order.origin, order.charge.user_id, lines, what=f"/askai 做檔 {order.order_id}",
                             files=files, dm=dm, guild=guild, pointer=lambda where: self._pointer(order, posted, where))

    @staticmethod
    def _pointer(order: DocOrder, posted: Any, guild: Any) -> list[str]:
        """私訊開頭指回那題的一行：貼出去的那則，沒貼成就指回答（回覆對象最後一個是回答的第一段，問題在那裡），
        沒有回答就指頻道；不知道伺服器就不寫。"""
        if posted is not None:
            return [_DM_HEAD.format(link=masked_link("做好的檔", posted.jump_url))]
        if guild is None:
            return []
        if order.reply_targets:
            url = channel_url(guild.id, order.thread_id, order.reply_targets[-1])
            return [_DM_HEAD.format(link=masked_link("那題的回答", url))]
        return channel_pointer(order.thread_id)(guild)
