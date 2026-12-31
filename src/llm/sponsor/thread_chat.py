"""乾爹串只回開串的人，每則現查加成、讀這串最近幾則，帶 /askai 高階同一套工具叫他選的模型。
一般對話在線上模型沒答時由本地接手。送出後記最後活動，開著的串超過上限就封存最久沒動的。

架構定位：AI 功能（`llm.sponsor`）。依賴 discord（讀串、送出、封存、鎖）、`llm.storage.sponsor_store`（這串是誰的）、
  `services.claude_usage`（算誰的、門檻提醒）、`services.llm_service`（`ClaudeCall`）、`services.claude_documents`（這一輪
  開的做檔單、交檔的介面）、`services.openai_outputs`（兩家附件的需求與交付）、`llm.prompt.prompt_builder`（人設、發問者資料）、
  `llm.retrievers`（人物卡、網搜來源）、`llm.persona`（人物卡分段、名字對照）、`llm.preprocess`（名字錨點、圖、等預覽）、
  `utils.discord_members`（是不是乾爹）、`utils.discord_content`（切段送出、回覆還在的那則、讀他回覆的那則、上傳上限）、
  `utils.chinese_text`（換字形）、`sys_settings`。
  工具輪、需求判斷與製作附件由上層交進來（`ReplyEngine`），這裡不認 commands。
  上層：`commands.sponsor_commands`（乾爹串的訊息交給 `ThreadChat.handle`；開串後叫 `archive_extra_threads`；成員更新與
  啟動時叫 `sync_owner_locks`、`reconcile_locks`；把 `ThreadDocumentDesk` 登記成乾爹串交檔的地方）。

介面：
- `ThreadChat(engine, client, store=, settings=, now=)`：`handle(message)` 處理乾爹串裡的一則訊息。
- `hand_to_sponsor(bot, message)`：訊息事件的入口碰到乾爹串時用（`return hand_to_sponsor(...)`）：交給乾爹功能在背景回話，
  入口本身不存、不外送（守衛只放行這個名字）。
- `split_history(messages, *, owner_id, bot_id, tz)`：讀到的訊息（舊到新）→（給模型的聊天行, 還沒回的那幾則）。
- `ThreadDocumentDesk(client, store, now=)`：乾爹串交檔的地方（`services.claude_documents.DocumentDesk`）；
  `delivery_text(order, delivery)` 是交檔那則的字。
- `archive_extra_threads(client, store, owner_id, settings, *, now)`：擁有者開著的串超過上限，封存最久沒動的那幾串。
- `local_reason(result, model=)`：線上模型沒答、要改用本地時的原因（/askai 高階共用）；被擋下或有答回 None。
- `set_thread_lock(thread, locked)`：一串鎖起來或解開（已經是那樣就不動），回有沒有改。
  `sync_owner_locks(client, store, member)`：一位擁有者加成的狀態變了（成員更新），這個伺服器裡他的串照現在的狀態鎖或解。
  `reconcile_locks(store, channel)`：啟動時補做 bot 沒在線時錯過的加成變化（乾爹頻道裡鎖著與開著的串）。
- `LOCKED`、`NOT_BOOSTING`、`PAUSED`、`FAILED`、`LOCAL_FAILED`、`CONTENT_FAILED`：鎖起來時貼的一行、沒鎖成時的回話、
  功能暫停時的回話、這一輪暫時沒回成時的回話（本地接手也沒回成時用 `LOCAL_FAILED`）、這題本身答不出來時的回話；
  `NEW_THREAD_NAME`：新串的名字（擁有者講第一句後改成那句的前 `title_chars` 個字）；`EARLIER_SEEN`、`PICTURE_RULE`：
  給模型的圖片說明裡，前幾輪的圖這次沒附時接的那句、圖片清單的最後一句。

規則：
- 只回開串的人；bot 自己與別人的話不處理。每則現查是不是乾爹。
- 擁有者沒在加成了：他的串鎖起來（還看得到、不能講話，先鎖再貼一行小字 `LOCKED`），重新加成就解開。看到的時機：
  成員更新（`sync_owner_locks`，只看這個伺服器的加成）、他在串裡講話（封存的串講話會解封，那一則進來時鎖）、啟動時
  （`reconcile_locks`）。封存而沒鎖的串不先鎖：封存的串改不了，等他講話解封再鎖。解開封存的串要先解封才改得動，
  改完照原樣封存回去（解開不代表要佔一個開著的位子）。鎖不起來（權限不夠）、或已經鎖著他還講得了話（有管理討論串
  的權限）就回一句「加成後才能繼續」。
- 同一串一次只跑一個請求：跑的時候他又講了話就不另外跑，這一輪跑完再讀一次串、回還沒回的那幾則；跑的期間沒有新訊息
  就不再讀（沒回成的那題等他下次講話）。
- 交給 Hermes 的對話位子都滿了（`HermesSettings.chat_slots`）：串裡貼一行小字「排隊中」（`QUEUED`），開始回答就刪掉；
  沒開成這一輪結束也刪，比這一輪結束還晚送到的那則一送到就刪。
- 讀串前先等上次讀串後他講的那幾則長出預覽（最多 `link_preview_wait_seconds`，等的時候又講的一起等）：貼成網址的圖
  要等 Discord 長出嵌入才認得，讀回來的串之後不會再變。先打字、讀串的那一瞬間才貼的網址圖這一輪看不到，下一輪也不會
  再回那題。
- 帶最近幾則（從 Discord 讀，`SponsorSettings.history_messages`）：擁有者的一般訊息與回覆、bot 的回答；bot 的提示
  （責任聲明、模型選單、報價：有元件（按鈕、新版版面）；排隊中、暫停中、沒回成：整則都是小字）與系統訊息（改串名）
  不帶，回答最後的小字（`-# `）去掉；嵌入不看（回答裡網址自動長出的連結預覽也可能是 rich，分不出是不是 bot 做的），
  串裡 bot 的提示也沒有一則用嵌入。回答用 Discord 的回覆指向這一輪回的最後一則，讀串時照它分：指到的那則與更早的
  算回了，回答途中他又講的、只貼了提示沒回成的都還沒回；整則小字而有回覆指向的也照指向算回過：答不出來、請他換個
  問法的那行去掉小字記號、當成她講的一句放進前文（模型才知道那題沒答出來、不再回它），回答切段後只剩小字的最後一段
  不帶。還沒回的那幾則是這一輪的問題。圖先從這幾則拿（近的優先），還有名額再拿這幾則用回覆指到的那則的圖（在前文裡
  就用、不在照回覆讀一次，只認這串裡的）；張數、動圖、總幀數各有上限，收法與額度跟插話、/askai 同一套。附了哪幾張、
  這一輪與前幾輪哪幾則的圖沒附照圖片清單跟模型講（放 <image_instruction>；前幾輪的另外講她前面的回答是當時看得到的
  圖寫的、講到那些圖只照那些回答講，最後請她先帶到圖的重點：之後幾輪看不到圖），一張都沒附時前幾輪沒附的接在題目
  最後；沒抓到的在那則後面講，抓不到幾張就不再抓（之後沒去抓的也照沒抓到講）。
- 人設：身分＋守則＋乾爹串規則（`sponsor_chat_rules.txt`）＋模型補丁；不含只給本地的守則。擁有者本人的
  人物卡放發問者資料（system 最後）；他 @ 的人、問到的人的卡與名字對照跟 /askai 一樣放對話內容（`split_persona_cards`）；
  夜間資料庫命中的可信條目（開關 `knowledge_inject_mode`）、現在的日期時間也放對話內容；不帶群裡的回憶。
- 舊串只跟著同系列換代，改用另一家要本人在選單上換。線上模型沒答（額度、斷線、開關、帳寫不進去）
  改由本地琇紫接手、最後說明一句。遇到拒答就照原文回覆（算回過），不叫本地代答。
- 沒回成時錯誤訊息不當她的回答送，照原因分兩種。暫時的（沒有結果、逾時、連不上、換模型沒做成、後端 5xx、限流與其他
  4xx（金鑰、權限、端點這類設定問題）、回應格式異常、未預期的錯誤；本地接手也暫時失敗）：貼一整則小字
  `FAILED`／`LOCAL_FAILED`、不帶回覆，那題留到下一輪。這題本身造成的（想太久、工具呼叫漏成文字、後端回 400／413／422
  （不收這個請求，例：解不了的圖、太大））：貼一整則小字 `CONTENT_FAILED` 請他換個問法、回覆那題，那題算回過；留著的話
  之後每一句都帶著它、跟著同一個原因失敗。
- 一輪途中丟例外（讀串、送出、工具輪）：記 ERROR、貼 `FAILED`（不帶回覆；貼不出去只記 log），那題留到下一輪；回答的
  第一段已經帶著回覆送出、後面幾段才出錯時，那題已經算回過（半截回答在前文）。回答已經整個送出之後才出錯就不再貼。
- 串的內容不進任何紀錄：不寫 /askai 的提示詞紀錄與回應歷史，log 只記中繼資料（查詢字不記）。
- 送出：換字形、切段（程式碼區塊不切壞）、每段都回覆這一輪的最後一則、不 @ 任何人（被回的人也不 @）；最後附小字：
  改用本地的原因、本人新跨過的額度門檻、網搜來源。每段都要求被回的那則還在：回答途中被刪了，改回覆這一輪還在的
  最新一則（從新到舊），都不在就回覆讀到的最後一則回答，再退回這一輪讀串時已經在的任何一則 bot 的一般訊息或回覆
  （責任聲明這類擁有者刪不掉的；系統訊息不能回覆），再不行才不帶回覆；後面幾段從前一段指的那則接著找。
- 回完更新最後活動時間；擁有者開著的串超過上限（照資料庫的最後活動時間算，不看 Discord 的 archived）就封存最久沒動的。
- 產圖與做檔只看這一輪新收到、還沒回的本人訊息與參考圖，不讀原稿、人物卡或前文，普通對話也不提供做檔工具。
  追問地點送達後只接受同串、同一模型、本人五分鐘內下一則單獨補的地名。其他缺件請本人重送完整需求。重啟後不從歷史還原。
  付費前重查擁有者與選用的模型。附件或做檔單回覆原題，費用在私人串用小字顯示，下一輪不把它當聊天內容。
  非同步做檔仍由交檔處附成品與原稿，回答沒送成功也要放行已開的單。

例外與決策：
- 串裡的對話當成聊天紀錄（每行「名字#尾碼: 內容」）交給 `generate_reply`，不另做多輪的 messages：工具輪、錯誤處理、
  圖都跟 /askai 同一條路；最近幾則的視窗每則都在滑動，本來就不下快取。
- 被回的那則不在了也不直接改成不帶回覆送：沒有回覆指向的回答，讀串時算回了在它之前的全部，回答途中他又講的會被
  算成回過；所以先找一則還在的回覆。退路裡的訊息都是這一輪讀串時就在的，比回答途中新講的舊，指過去不會把新講的
  算成回過（新串第一句在回答途中被刪掉重打時，指向責任聲明，重打的那句下一輪接著回）。
- 交辦研究的報告與「研究中斷」目前沒有回覆指向，讀串時會把還沒回的話算成回過；研究改版時一起處理。
"""
from __future__ import annotations

import asyncio
import functools
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable, Optional, Protocol, Sequence

import discord

from llm.ambient.ambient_knowledge import knowledge_for_reply
from llm.client.gpu_gate import Priority, gpu_priority
from llm.persona.member_names import member_names_from_guild, name_map_lines, strip_reply_anchors
from llm.persona.persona_card_builder import extract_mentioned_user_ids, mention_hints, split_persona_cards
from llm.preprocess.chat_line import (await_link_previews, bot_anchor, image_marker, mentions_to_names, name_with_anchor,
                                     picture_log, posted_by, said_clue, unseen_line, unseen_note)
from llm.preprocess.vision_image import (Gathered, Picture, PictureBudget, PictureGroup, gather_pictures, missed_note,
                                         moving_note, partly_attached, picture_frames, picture_list, unseen_pictures)
from llm.prompt.prompt_builder import PROMPTS_DIR, asker_profile_block, persona_system, today_label
from llm.retrievers.context_retriever import retrieve_rag_context_sync
from llm.retrievers.web import fallback_sources, source_note
from llm.storage.sponsor_store import SponsorStore, SponsorStoreError, SponsorThread
from services import openai_images, openai_outputs as outputs
from services.claude_documents import Delivery, DocFile, DocOrder, DocumentRound, delivery_lines
from services.claude_usage import RELAXED_RULE, SPONSOR, Charge, notice_lines
from services.llm_service import ClaudeCall
from sys_settings import switches
from sys_settings.llm_settings import AskAICommandSettings, is_openai_model
from sys_settings.sponsor_settings import SponsorSettings, available_models, resolve_model
from sys_settings.time_settings import APP_TZ
from utils.chinese_text import model_text
from utils.discord_content import (DISCORD_IO_ERRORS, ReplySender, attachment_files, message_by_id, referenced_message, send_model_text, sent_ids,
                                   upload_limit as discord_upload_limit)
from utils.discord_members import is_sponsor, resolve_member
from utils.background_tasks import spawn
from utils.discord_threads import fetch_thread, reopen_thread

logger = logging.getLogger(__name__)

# 串裡貼的提示都是整則小字：讀串時當成 bot 的提示、不帶給模型。沒帶回覆指向的不算回答過他前面的話（那幾則下一輪
# 接著回）；帶回覆指向的（答不出來的那行）照指向把那題算成回過

#: 沒在加成、串卻沒鎖成時的回話：鎖不起來（權限不夠），或已經鎖著他還講得了話（有管理討論串的權限）
NOT_BOOSTING = "-# 加成後才能繼續。"
#: 擁有者沒在加成了、串鎖起來時貼的一行
LOCKED = "-# 你現在沒有加成，這串先鎖起來（還看得到，不能講話）；重新加成後會自動解開。"
#: 開關 sponsor_chat_mode 關著時的回話（面板開串時也回這句；串裡貼成小字）
PAUSED = "AI 對話暫停中，晚點再來。"
#: 這一輪暫時沒回成（沒有結果、逾時、連不上…，或途中出錯）、沒經過本地接手時貼的一行，那題留到下一輪
FAILED = "-# ⚠️ 這次沒有順利回答，再講一句就會接著回。"
#: 本地接手也暫時沒回成時貼的一行；`reason` 是 `local_reason` 的原因
LOCAL_FAILED = "-# ⚠️ {reason}，本地的琇紫也沒回成，再講一句就會接著回。"
#: 這題本身答不出來時貼的一行（回覆那題、那題算回過）：`who` 是「這題」或「原因，本地的琇紫」，`what` 是卡在哪裡
CONTENT_FAILED = "-# ⚠️ {who}{what}，換個問法再問一次。"
_CONTENT_WHAT = {"length": "想太久，沒整理出答案", "tool_text": "查到一半，沒整理出答案"}
_CONTENT_WHAT_OTHER = "沒答出來"
#: 讀串時認那行的頭尾（跟著 `CONTENT_FAILED` 走）：回答切段後只剩小字的最後一段也是帶回覆指向的整則小字，不是那行
_CONTENT_FAILED_HEAD = CONTENT_FAILED.split("{", 1)[0]
_CONTENT_FAILED_TAIL = CONTENT_FAILED.rsplit("}", 1)[1]
#: 這題本身造成的錯誤種類（再帶同一題也一樣失敗）：想太久、工具呼叫漏成文字
_CONTENT_KINDS = frozenset({"length", "tool_text"})
#: 後端不收這個請求的狀態碼（例：解不了的圖、太大、格式不對）；其他 4xx 是金鑰、權限、端點這類設定問題或逾時、限流，
#: 換個問法也沒用，算暫時的
_CONTENT_STATUSES = frozenset({400, 413, 422})
#: 交給 Hermes 的對話位子都滿了時貼的一行，開始回答就刪掉
QUEUED = "-# 排隊中…線上模型這時候比較忙，輪到你就回。"
#: 新串的名字：擁有者講第一句後改成那句的前幾個字（串名就是第一句，不另存）
NEW_THREAD_NAME = "新的對話"
#: 發問者資料裡的頻道名稱（不用串名：串名會改）
SPONSOR_THREAD_LABEL = "乾爹串"
#: 乾爹串的場合規則
SPONSOR_RULES_PATH = PROMPTS_DIR / "sponsor_chat_rules.txt"
_ASKAI = AskAICommandSettings()

#: 改用本地時說明的原因（/askai 高階與乾爹串共用；個人上限、這期總額、今天夜間工作的分開講：
#: 總額是乾爹與夜間共用的一個池，不是乾爹自己的總池）
REASON_PERSON_QUOTA = "你這期的乾爹額度不夠"
#: 這期最後幾天放寬時，每人上限每天照帳重算：講「今天的」；隔天重算的上限可能更小、最後一天之後是新的一期，
#: 所以只說明天會重新算，不承諾能再用
REASON_PERSON_DAY_QUOTA = f"你今天的乾爹額度不夠（{RELAXED_RULE}，明天會重新算上限）"
REASON_POOL_QUOTA = "這期的 Claude 總額度不夠"
REASON_NIGHTLY_QUOTA = "今天夜間工作的額度用完了"
REASON_PAUSED = "你選的高階模型目前無法使用"
REASON_UNAVAILABLE = "線上模型暫時用不了"
_QUOTA_REASONS = {"user": REASON_PERSON_QUOTA, "user_today": REASON_PERSON_DAY_QUOTA, "nightly": REASON_NIGHTLY_QUOTA}
#: 個人額度的原因（/askai 高階的回答是公開的，這幾種只給本人看）
PERSONAL_QUOTA_SCOPES = frozenset({"user", "user_today"})


def local_reason(result, *, model: Optional[str] = None) -> Optional[str]:
    """兩家沿用同一組錯誤代碼。模型拒答時保留原答覆，不交給本地代答。"""
    kind = result.error_kind or ""
    if not kind.startswith("claude_") or kind == "claude_refusal":
        return None
    return failure_reason(kind, result.error_detail, model=model) or REASON_UNAVAILABLE


def failure_reason(kind: str, detail: Optional[str], *, model: Optional[str] = None) -> Optional[str]:
    """預扣不足與服務端沒錢分開講。前者可能還夠問短一點的題目。"""
    provider = "GPT" if is_openai_model(model) else "Claude"
    if kind == "claude_quota":
        if detail == "openai_pool" or (detail == "pool" and provider == "GPT"):
            return "GPT 總額度不夠"
        return _QUOTA_REASONS.get(detail or "", REASON_POOL_QUOTA)
    if kind == "claude_off":
        if detail == "permission":
            return "這題的使用資格、模型或工具權限已變更"
        return REASON_PAUSED
    if detail in {"credit", "org_limit", "workspace_limit", "spend_limit", "insufficient_quota"}:
        return f"{provider} 的服務額度不足"
    if detail == "billing":
        return f"{provider} 的帳務異常，暫時不能用"
    if detail in {"auth", "no_key"}:
        return f"{provider} 的授權異常，暫時不能用"
    if detail == "model_not_found":
        return f"{provider} 目前不提供所選的模型"
    if detail == "document_tool":
        return "製檔工具尚未連線，請稍後再試"
    return None


class ReplyEngine(Protocol):
    """上層交進來的工具輪（`commands.llm_commands.LLMCommands` 就是）。"""

    llm_service: Any

    async def askai_tools(self, *, guild, user, model: Optional[str], trace_id: str, mention_ids=(),
                          ref: Optional[str] = None, feature: Optional[str] = None,
                          hermes: bool = False,
                          allow_paid_web: bool = True) -> Any: ...

    async def decide_output(self, question: str, model: str | None, *, attachments: Sequence[discord.Attachment],
                            user, guild, wait_channel, feature: str, ref: str, authorize: Callable[[], Awaitable[bool]],
                            notify: Callable[[list[str]], Awaitable[None]],
                            prior: outputs.OutputPlan | None) -> outputs.OutputPlan | None: ...

    async def pick_reference(self, plan: outputs.OutputPlan, **kwargs) -> Any: ...

    async def create_output(self, plan: outputs.OutputPlan, *, user, guild, docs: DocumentRound, trace_id: str,
                            ref: str, feature: str, limit: int,
                            authorize: Callable[[], Awaitable[bool]],
                            reference: discord.Attachment | openai_images.SelectedReference | None = None,
                            ) -> outputs.OutputDelivery: ...

    async def tool_reply(self, tools, *, question: str, claude: Optional[ClaudeCall], cancel_event, trace_id: str,
                         on_lost=None, log_queries: bool = True, on_queued=None, on_started=None,
                         **reply_kwargs) -> Any: ...


class _QueueNotice:
    """交給 Hermes 的對話位子都滿了：在串裡貼一行「排隊中」，開始回答（或這一輪結束）就刪掉。排隊中是在背景送的，
    Discord 慢的時候收回比送到還早（沒開成、等太久）：收回過就記著，晚到的那則一送到就刪。"""

    def __init__(self, channel) -> None:
        self.channel = channel
        self.message = None
        self.hidden = False

    async def show(self) -> None:
        if self.hidden:
            return
        message = await self.channel.send(QUEUED)
        if self.hidden:
            await self._delete(message)
        else:
            self.message = message

    async def hide(self) -> None:
        self.hidden = True
        message, self.message = self.message, None
        if message is not None:
            await self._delete(message)

    async def _delete(self, message) -> None:
        try:
            await message.delete()
        except discord.HTTPException as exc:   # 邊界：刪不掉只是多一行小字，讀串時本來就不帶
            logger.warning("乾爹串：排隊中的提示刪不掉 thread=%s：%s", getattr(self.channel, "id", None), exc)


def _small_only(message) -> bool:
    return all(line.startswith("-# ") or not line.strip() for line in (message.content or "").splitlines())


def _is_notice(message) -> bool:
    """bot 的提示（責任聲明、模型選單、報價、排隊中、暫停中、沒回成）：有元件（按鈕、新版版面），或整則都是小字。
    嵌入不看：回答裡的網址 Discord 會自動加連結預覽，網頁或推文的預覽也可能是 rich，跟 bot 自己做的分不出來。"""
    return bool(getattr(message, "components", None)) or _small_only(message)


def _answer_text(content: str) -> str:
    """bot 的回答去掉最後的小字（改用本地的原因、額度提醒、來源）。"""
    return "\n".join(line for line in (content or "").splitlines() if not line.startswith("-# ")).strip()


def _content_failed_text(message) -> Optional[str]:
    """答不出來的那行（`CONTENT_FAILED`）去掉小字記號；不是那行回 None。"""
    content = (message.content or "").strip()
    if "\n" in content or not (content.startswith(_CONTENT_FAILED_HEAD) and content.endswith(_CONTENT_FAILED_TAIL)):
        return None
    return content.removeprefix("-# ")


def _owner_words(message) -> str:
    """擁有者打的字（@ 換成名字）。"""
    return mentions_to_names(message.content or "", getattr(message, "guild", None)).strip()


def _owner_text(message) -> str:
    """擁有者的一則話給模型看的樣子：打的字，貼了圖接 `(圖)`／`(圖×N)`，跟聊天紀錄其他地方同一個標記。"""
    return " ".join(part for part in (_owner_words(message), image_marker(message)) if part)


#: 一張圖是哪來的（log 照它寫）
_THIS_ROUND = "pending"     # 這一輪他貼的
_REPLIED = "replied"        # 這一輪他用回覆指到的那則

#: 前幾輪標 (圖) 的行這次沒附時接的一句：那些圖這次看不到，她當時看得到的已經寫進回答，講到那些圖照回答接著聊。
#: 不說「看過那些圖」：當時被額度擠掉、沒抓到的那張她也沒看過，回答裡本來就沒有
EARLIER_SEEN = "你前面的回答是當時看得到的圖寫的，講到那些圖只照那些回答講"
#: 乾爹串圖片清單的最後一句（乾爹串的規則沒有別處講到圖）：之後幾輪只看得到她的回答、看不到圖，回答裡要留下圖的重點
PICTURE_RULE = "回答時先帶到圖裡跟他問的有關的重點：之後再聊到這些圖，你看不到圖，只看得到這次的回答。"


def _earlier_unseen(pictures: list[Picture], earlier) -> list[str]:
    """前幾輪他貼了圖、這次一張都沒附的那幾行（`earlier` 是聊天紀錄裡他的訊息）的稱呼：行首再接那則寫了什麼（他常在
    同一分鐘連貼幾則，光看行首分不出是哪一行）。"""
    def label(message) -> str:
        clue = said_clue(_owner_words(message))
        return _head(message, APP_TZ) + (f"（{clue}）" if clue else "")

    return list(dict.fromkeys(unseen_pictures(((label(m), m) for m in earlier), pictures)))


def _picture_note(pictures: list[Picture], pending, missed: dict, earlier_unseen: list[str]) -> Optional[str]:
    """圖片清單（放 <image_instruction>）：這次附的每一張是他幾點哪一則貼的（他回覆的那則貼的另外講明，寫成那則在
    聊天紀錄裡的行首：常是前幾輪、甚至前幾天的），這一輪、前幾輪還有哪幾則的圖沒附（`earlier_unseen`）。沒附圖回 None。

    題目只有他打的字、沒有時間，所以每張再接那則寫了什麼，模型才對得上是哪一句的圖。沒抓到的那則已經在題目裡講了，
    這裡不再列成沒附。"""
    if not pictures:
        return None

    def origin(position: int, picture: Picture) -> str:
        moving = moving_note(len(picture.frames))
        if picture.role == _REPLIED:
            what = f"他回覆的那則（{_head(picture.source, APP_TZ)}）貼的{moving}"
        else:
            what = f"{posted_by(picture.source, APP_TZ)} 貼的{moving}"
        clues = [clue for clue in (said_clue(_owner_words(picture.source)), partly_attached(pictures, position)) if clue]
        return what + (f"（{'；'.join(clues)}）" if clues else "")

    lines = picture_list(pictures, origin)
    unseen = unseen_pictures(((posted_by(m, APP_TZ), m) for m in pending if m.id not in missed), pictures)
    if unseen:
        lines.append(f"他這一輪貼的其他圖（{'、'.join(unseen)} {'那則' if len(unseen) == 1 else '那幾則'}）這次沒附，"
                     "那些你沒看到。")
    if earlier_unseen:
        lines.append(f"{unseen_line(earlier_unseen)}{EARLIER_SEEN}。")
    lines.append(PICTURE_RULE)
    return "\n".join(lines)


async def _replied_to(channel, history, pending) -> list:
    """這一輪那幾則用 Discord 的回覆指到的訊息（近的優先、不重複；這一輪本身的不算）。Discord 一起附上的、讀到的前文裡
    的就直接用，都沒有才讀一次（`referenced_message`），讀不到略過。只認這串裡的：回覆指到別的頻道的不收。"""
    known = {m.id: m for m in history}
    seen = {m.id for m in pending}
    found = []
    for message in reversed(pending):
        reference = getattr(message, "reference", None)
        target_id = getattr(reference, "message_id", None)
        if (getattr(message, "type", None) != discord.MessageType.reply or target_id is None or target_id in seen
                or getattr(reference, "channel_id", None) != channel.id):
            continue
        seen.add(target_id)
        target = await referenced_message(channel, reference, cached=known.get, what="乾爹串他回覆的那則", log=logger)
        if target is not None:
            found.append(target)
    return found


def _head(message, tz) -> str:
    """聊天紀錄一行的行首「[月/日 時:分] 名字#尾碼」。"""
    return f"[{message.created_at.astimezone(tz):%m/%d %H:%M}] {name_with_anchor(message.author)}"


def _line(message, text: str, tz) -> str:
    return f"{_head(message, tz)}: {text}"


#: 算成一則話的訊息種類；系統訊息（改串名、開串）的作者也可能是 bot 或擁有者，內容卻不是誰講的話
_SPOKEN = (discord.MessageType.default, discord.MessageType.reply)


def _is_answer(message, bot_id: int) -> bool:
    """bot 的回答：bot 講的話、不是提示（讀串時分回過沒有、找回覆的對象都照這個認）。"""
    return (getattr(message, "type", None) in _SPOKEN and getattr(message.author, "id", None) == bot_id
            and not _is_notice(message))


def split_history(messages, *, owner_id: int, bot_id: int, tz=APP_TZ, include_context: bool = True) -> tuple[list[str], list[Any]]:
    """讀到的訊息（舊到新）→（給模型的聊天行, 擁有者還沒被回答的那幾則）。只留擁有者的一般訊息與回覆、bot 的回答
    （提示與系統訊息不留、最後的小字去掉）；別人的話不留。回答用 Discord 的回覆指向它回的最後一則：那則與更早的算回了，
    回答途中他又講的還沒；沒指向的回答（指的那則被刪了、或以前的回答）算回了在它之前的全部。整則小字而有回覆指向的
    也照指向算回過：答不出來、請他換個問法的那行去掉小字記號當成她的一句帶著，回答切段後只剩小字的最後一段不帶。
    做附件只需要分出哪些還沒答，include_context=False 就不組聊天行。"""
    lines: list[str] = []
    pending: list[Any] = []
    for message in messages:
        author_id = getattr(message.author, "id", None)
        if getattr(message, "type", None) not in _SPOKEN:
            continue
        if author_id == bot_id:
            upto = getattr(getattr(message, "reference", None), "message_id", None)
            answer = _is_answer(message, bot_id)
            if not answer and (upto is None or not _small_only(message)):
                continue
            answered = [m for m in pending if upto is None or m.id <= upto]
            pending = [m for m in pending if upto is not None and m.id > upto]
            if not include_context:
                continue
            lines.extend(_line(m, _owner_text(m), tz) for m in answered)
            said = _answer_text(message.content) if answer else _content_failed_text(message)
            if said:
                lines.append(_line(message, said, tz))
        elif author_id == owner_id:
            if not include_context or _owner_text(message):
                pending.append(message)
    return lines, pending


async def archive_extra_threads(client, store: SponsorStore, owner_id: int, settings: SponsorSettings, *,
                                now: datetime) -> list[int]:
    """擁有者開著的串超過上限：照資料庫的最後活動時間，最近的幾串留著，其餘還沒閒置到自動封存的就封存（封存了照樣能
    回去講話，講話就解封）。回封存了哪幾串；Discord 回錯記一筆警告、略過那串。"""
    try:
        threads = await asyncio.to_thread(store.owner_threads, owner_id, limit=settings.max_open_threads + 10)
    except SponsorStoreError as exc:
        logger.warning("乾爹串：讀不到 %s 的串，這次不封存：%s", owner_id, exc)
        return []
    idle = timedelta(minutes=settings.idle_archive_minutes)
    archived: list[int] = []
    for thread in threads[settings.max_open_threads:]:
        if now - thread.last_active_at >= idle:
            continue   # 閒置夠久，Discord 自己封存了
        try:
            channel = await fetch_thread(client, thread.thread_id)
            if channel is None or channel.archived:
                continue
            await channel.edit(archived=True)
            archived.append(thread.thread_id)
        except discord.HTTPException as exc:   # 邊界：封存失敗不影響這一輪的回答
            logger.warning("乾爹串：封存 %s 失敗：%s", thread.thread_id, exc)
    return archived


async def set_thread_lock(thread, locked: bool) -> bool:
    """一串鎖起來（擁有者沒在加成了）或解開（又加成了）；已經是那樣就不動，回有沒有改。鎖只鎖開著的（先鎖再貼
    `LOCKED`，鎖不成就不貼）；封存的不動，擁有者講話解封時再鎖。解開封存的串：解封＋解鎖一起送，再封存回去（解封
    失敗記警告、回 False）。其他 Discord 錯誤往外丟。"""
    if bool(getattr(thread, "locked", False)) == locked:
        return False
    if locked:
        if thread.archived:
            return False
        await thread.edit(locked=True)
        await thread.send(LOCKED)
        return True
    if thread.archived:
        if not await reopen_thread(thread, unlock=True):
            return False
        await thread.edit(archived=True)
    else:
        await thread.edit(locked=False)
    return True


async def sync_owner_locks(client, store: SponsorStore, member) -> int:
    """一位擁有者加成的狀態變了：這個伺服器裡他的串照現在的狀態（`is_sponsor`）鎖起來或解開，回改了幾串。別的伺服器的
    加成不算（成員更新是一個伺服器一個事件）；讀不到、改不了的記警告、略過。"""
    locked = not is_sponsor(member)
    guild_id = getattr(getattr(member, "guild", None), "id", None)
    try:
        count = await asyncio.to_thread(store.owner_count, member.id)
        records = await asyncio.to_thread(store.owner_threads, member.id, limit=max(count, 1))
    except SponsorStoreError as exc:
        logger.warning("乾爹串：讀不到 %s 的串，這次不改鎖：%s", member.id, exc)
        return 0
    changed = 0
    for record in records:
        if record.guild_id != guild_id:
            continue
        thread = await fetch_thread(client, record.thread_id)
        if thread is None:
            continue
        try:
            changed += await set_thread_lock(thread, locked)
        except discord.HTTPException as exc:   # 邊界：一串改不了不擋其他串
            logger.warning("乾爹串：%s 改不了鎖 thread=%s：%s", "鎖" if locked else "解", record.thread_id, exc)
    if changed:
        logger.info("乾爹串：%s %s 了，%s %d 串", member.id, "沒在加成" if locked else "又加成", "鎖起" if locked else "解開",
                    changed)
    return changed


async def reconcile_locks(store: SponsorStore, channel) -> int:
    """啟動時補做 bot 沒在線時錯過的加成變化：乾爹頻道裡鎖著的串（封存的照 Discord 列的看，不一串一串問），擁有者又
    加成了就解開；開著的串，擁有者沒在加成了（或已經不在伺服器）就鎖起來。封存而沒鎖的不看（講話解封時會鎖）。
    回改了幾串；列不出來、查不到擁有者、改不了的記警告、那串不動。"""
    candidates = [thread for thread in getattr(channel, "threads", None) or [] if not thread.archived]
    try:
        async for thread in channel.archived_threads(private=True, limit=None):
            if thread.locked:
                candidates.append(thread)
    except discord.HTTPException as exc:   # 邊界：列不出封存的串，開著的照樣看
        logger.warning("乾爹串：列不出封存的串，這次只看開著的：%s", exc)
    changed = 0
    for thread in candidates:
        try:
            record = await asyncio.to_thread(store.get, thread.id)
        except SponsorStoreError as exc:
            logger.warning("乾爹串：讀不到串的登記，這次不改鎖：%s", exc)
            return changed
        if record is None:
            continue
        try:
            # 查不到（5xx、沒權限）跟不在伺服器要分開：當成沒在加成就把乾爹的串鎖起來，鎖了他也講不了話、等不到下一次
            member = await resolve_member(channel.guild, record.owner_id, raise_errors=True)
        except discord.HTTPException as exc:   # 邊界：一串查不到不擋其他串，下次啟動再補
            logger.warning("乾爹串：查不到擁有者 %s，這串的鎖先不動 thread=%s：%s", record.owner_id, thread.id, exc)
            continue
        try:
            changed += await set_thread_lock(thread, not is_sponsor(member))
        except discord.HTTPException as exc:   # 邊界：一串改不了不擋其他串
            logger.warning("乾爹串：改不了鎖 thread=%s：%s", thread.id, exc)
    if changed:
        logger.info("乾爹串：啟動時照加成的狀態改了 %d 串的鎖", changed)
    return changed


def hand_to_sponsor(bot, message) -> None:
    """乾爹串的訊息交給乾爹功能（`SponsorCommands.chat`）在背景回話；功能沒載入就不處理。"""
    sponsor = bot.get_cog("SponsorCommands")
    if sponsor is not None:
        spawn(sponsor.chat.handle(message), name="乾爹串回話")


def _content_failure(result) -> bool:
    """這一輪的錯誤是這題本身造成的：再帶同一題也一樣失敗，要他換個問法（想太久、工具呼叫漏成文字、後端回 400／413／422
    不收這個請求）。其他（逾時、連不上、換模型沒做成、5xx、其他 4xx、回應格式異常、未預期的錯誤、狀態碼不明）算暫時的。"""
    if result.error_kind in _CONTENT_KINDS:
        return True
    detail = result.error_detail or ""
    return result.error_kind == "http_error" and detail.isdigit() and int(detail) in _CONTENT_STATUSES


def _content_failed_line(kind: Optional[str], reason: Optional[str]) -> str:
    return CONTENT_FAILED.format(who=f"{reason}，本地的琇紫" if reason else "這題",
                                 what=_CONTENT_WHAT.get(kind or "", _CONTENT_WHAT_OTHER))


async def _deliver_files(channel, targets, text: str, files: Sequence[DocFile]):
    """附件只能回覆原題或這一輪已存在的訊息。遇到原題被刪時，Discord 每試一次都要重建附件。"""
    def attachments() -> list[discord.File]:
        return attachment_files((doc.name, doc.data) for doc in files)

    return await ReplySender(channel, targets, log=logger)(
        text, files_factory=attachments if files else None, allowed_mentions=discord.AllowedMentions.none())


def delivery_text(order: DocOrder, delivery: Delivery) -> str:
    """交檔那則的字：`delivery_lines`（一般字：下一輪模型讀得到，知道這份怎麼了；串裡只有本人，跟錢有關的原因也照寫），
    最後小字是這份的花費與本人新跨過的門檻。bot 重新啟動、做到一半的只講中斷與記了多少。"""
    lines: list[str] = []
    if delivery.interrupted:
        lines.append(f"做檔中斷（bot 重新啟動），這份{'照上限' if delivery.reserved_cost else ''}記 ${delivery.cost_usd:.2f}")
    lines += delivery_lines(delivery, too_big_tail="，可以請她精簡一點再做")
    small = [] if delivery.interrupted else [f"這份花了 ${delivery.cost_usd:.2f}"]
    small += notice_lines(delivery.notices, order.charge.user_id)
    return "\n".join([*lines, *(f"-# {line}" for line in small)])


class ThreadDocumentDesk:
    """乾爹串回覆這一輪的問題，交付成品與花費，沒有成品才附原稿。貼好記最後活動。"""

    def __init__(self, client, store: SponsorStore, *, now: Callable[[], datetime] = lambda: datetime.now(APP_TZ)):
        self.client = client
        self.store = store
        self.now = now

    async def upload_limit(self, order: DocOrder) -> Optional[int]:
        try:
            thread = await fetch_thread(self.client, order.thread_id)
        except DISCORD_IO_ERRORS as exc:   # 邊界：問不到串當成不在，服務照樣刪檔、記沒交成
            logger.warning("乾爹串：交檔前找不到串 thread=%s：%s", order.thread_id, type(exc).__name__)
            return None
        return discord_upload_limit(thread) if thread is not None else None

    async def deliver(self, order: DocOrder, delivery: Delivery) -> bool:
        attached = delivery.files or ([delivery.draft] if delivery.draft is not None else [])

        try:
            thread = await fetch_thread(self.client, order.thread_id)
            if thread is None:
                logger.info("乾爹串：交檔時串已經不在了 thread=%s", order.thread_id)
                return False
            await reopen_thread(thread, force=True)
            await _deliver_files(thread, order.reply_targets, delivery_text(order, delivery), attached)
        except DISCORD_IO_ERRORS as exc:   # 邊界：一次交檔；貼不出去回 False，服務照樣刪檔、記沒交成
            logger.warning("乾爹串：交檔貼不出去 thread=%s：%s: %s", order.thread_id, type(exc).__name__, exc)
            return False
        try:
            await asyncio.to_thread(self.store.touch, order.thread_id, self.now())
        except SponsorStoreError as exc:
            logger.warning("乾爹串：交檔後最後活動時間寫不進去 thread=%s：%s", order.thread_id, exc)
        return True


def _attachment_ids(message) -> tuple[int, ...]:
    return tuple(getattr(a, "id", 0) for a in getattr(message, "attachments", ()))


async def _original_message(channel, message_id, owner, question, original_ids):
    """本人可在分類、選圖與製作之間刪改原題，不能沿用已撤回的內容。"""
    latest = await message_by_id(channel, message_id, what="乾爹串改圖原訊息", log=logger)
    if (latest is None or latest.author.id != owner.id or latest.content != question
            or _attachment_ids(latest) != original_ids):
        return None
    return latest


def _location_scope(channel, owner) -> dict[str, Any]:
    return {"feature": "sponsor_chat", "channel_id": channel.id, "user_id": owner.id}


def _private_notes(lines: Sequence[str]) -> str:
    """費用與額度提醒每一行都用小字，避免下一輪當成回答帶給模型。"""
    return "\n".join(f"-# {line}" for note in lines for line in note.splitlines())


@dataclass
class _Turn:
    """一串正在跑的那一輪：跑的時候又有新訊息就記一筆，跑完再跑一輪。`sent`：這一輪的回答已經整個送出（之後才出錯
    就不再貼沒回成）。`arrived`：上次讀串之後進來的他的訊息（讀串前等它們長出預覽）。"""

    again: bool = False
    sent: bool = False
    arrived: list = field(default_factory=list)
    # pending 可能含前幾輪沒回答的題目。只有剛收到的最後一則可以發起這次的付費製作。
    trigger: tuple[int, str, str, tuple[int, ...]] | None = None
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass(frozen=True)
class _Cards:
    """放對話內容的人物卡：他 @ 的人（沒卡的換成一句提示）、其他問到的人加名字對照；沒有是 None。"""

    targets: Optional[list[str]] = None
    others: Optional[list[str]] = None


class ThreadChat:
    def __init__(self, engine: ReplyEngine, client, *, store: Optional[SponsorStore] = None,
                 settings: Optional[SponsorSettings] = None, now: Callable[[], datetime] = lambda: datetime.now(APP_TZ)):
        self.engine = engine
        self.client = client
        self.store = store or SponsorStore()
        self.settings = settings or SponsorSettings()
        self.now = now
        self._turns: dict[int, _Turn] = {}
        self._locations = outputs.LocationQuestions()

    async def handle(self, message) -> None:
        """乾爹串裡的一則訊息（呼叫端已確認是乾爹串）。只理開串的人（bot 自己、別人的話都不是）。"""
        scope = _location_scope(message.channel, message.author)
        # 查登記表時可能剛好貼出追問，先記住這則話進來時他還沒看到。
        running = self._turns.get(message.channel.id)
        before_reply = running is not None and not running.sent
        try:
            thread = await asyncio.to_thread(self.store.get, message.channel.id)
        except SponsorStoreError as exc:
            self._locations.discard(**scope)
            logger.warning("乾爹串：查不到 %s 是誰的串，這則不回：%s", message.channel.id, exc)
            return
        if thread is None or message.author.id != thread.owner_id or message.channel.guild.id != thread.guild_id:
            self._locations.discard(**scope)
            return
        if switches.current().sponsor_chat_mode != "on":
            self._locations.discard(**scope)
            await message.channel.send(f"-# {PAUSED}")
            return
        if not is_sponsor(message.author):
            self._locations.discard(**scope)
            await self._lock(message.channel)
            return
        trigger = (message.id, message.content or "", thread.model, _attachment_ids(message))
        turn = self._turns.get(thread.thread_id)
        if before_reply or (turn is not None and turn.trigger is not None):
            self._locations.discard(**scope)
        if turn is not None:
            turn.trigger = trigger
            turn.arrived.append(message)
            turn.again = True     # 正在跑：跑完那一輪會再看一次
            return
        await self._run_turns(message.channel, thread, message.author, _Turn(arrived=[message], trigger=trigger))

    async def _run_turns(self, channel, thread, owner, turn: _Turn, *, first=None) -> None:
        """文字合併成下一輪。確認過的參考圖各自製作，不能和另一題共用原題或圖片。"""
        self._turns[thread.thread_id] = turn
        try:
            while True:
                turn.again = False
                turn.sent = False
                try:
                    with gpu_priority(Priority.DIRECT):
                        if first is None:
                            await self._answer(channel, thread, owner, turn)
                        else:
                            action, first = first, None
                            await action(turn)
                except Exception as exc:  # 邊界：一輪出錯（讀串、送出、工具輪）不讓這串卡住，那題留到下一輪
                    logger.error("乾爹串這一輪出錯 thread=%s：%s: %s", thread.thread_id, type(exc).__name__, exc,
                                 exc_info=True)
                    if not turn.sent:
                        self._locations.discard(**_location_scope(channel, owner))
                        await self._post_failed(channel)
                if not turn.again:
                    break
        finally:
            self._turns.pop(thread.thread_id, None)
            turn.finished.set()

    async def _post_failed(self, channel) -> None:
        """一輪出錯時貼沒回成（不帶回覆：那題留到下一輪）。"""
        try:
            await channel.send(FAILED)
        except DISCORD_IO_ERRORS as exc:   # 邊界：貼不出去只記一筆，他再講一句時照樣會回
            logger.warning("乾爹串：沒回成的提示貼不出去 thread=%s：%s", getattr(channel, "id", None), exc)

    async def _lock(self, channel) -> None:
        """擁有者在串裡講話，但已經沒在加成：鎖起來（貼的那行就是說明）。鎖不起來、或已經鎖著他還講得了話（有管理討論串
        的權限）就回一句，不然他講什麼都沒有回應。"""
        try:
            if await set_thread_lock(channel, True):
                logger.info("乾爹串：擁有者沒在加成了，鎖起來 thread=%s", channel.id)
                return
        except discord.HTTPException as exc:
            logger.warning("乾爹串：鎖不起來 thread=%s：%s", channel.id, exc)
        await channel.send(NOT_BOOSTING)

    async def _answer(self, channel, thread: SponsorThread, owner, turn: _Turn) -> None:
        guild = channel.guild
        # 先等他剛講的那幾則長出預覽再讀串（讀回來的不會再變）；等的時候他又講的一起等，共用一個時限
        left = self.settings.link_preview_wait_seconds
        while turn.arrived and left > 0:
            batch, turn.arrived = turn.arrived, []
            left -= await await_link_previews(batch, seconds=left)
        turn.arrived = []     # 時限到了還沒等完的這次照樣讀進來，下一輪不再等
        trigger, turn.trigger = turn.trigger, None
        history = [m async for m in channel.history(limit=self.settings.history_messages)]
        history.reverse()
        bot_id = guild.me.id
        # 已答過的事件重送時，連可能付費的代判都不能再跑一次。
        _, pending = split_history(history, owner_id=thread.owner_id, bot_id=bot_id, include_context=False)
        if not pending:
            return
        last_answer = next((m for m in reversed(history) if _is_answer(m, bot_id)), None)
        plan = None
        if trigger:
            scope = _location_scope(channel, owner)
            message_id, question, selected, original_ids = trigger
            current = pending[-1]
            if current.id == message_id and current.content == question:
                model = resolve_model(selected, current=switches.current())
                authorize = functools.partial(self._authorize_output, channel, thread, owner, model)
                if original_ids != _attachment_ids(current):
                    self._locations.discard(**scope)
                    plan = outputs.OutputPlan(question, model, "", "這則訊息的附件已變更，請重新送出。這次沒有製作。")
                else:
                    # 事件晚到時照訊息編號判斷先後。併入其他問題、附圖或回覆別人都不能當作補地點。
                    if (turn.again or len(pending) != 1 or current.attachments or current.reference is not None
                            or (last_answer is not None and message_id < last_answer.id)):
                        self._locations.discard(**scope)
                        prior = None
                    else:
                        prior = self._locations.take(**scope)

                    async def notify(lines: list[str]) -> None:
                        if notes := _private_notes(lines):
                            await channel.send(notes, allowed_mentions=discord.AllowedMentions.none())

                    check_access = authorize
                    waited = False

                    async def original_authorized():
                        nonlocal waited
                        waited = True
                        return (await check_access()
                                and await _original_message(channel, message_id, owner, question, original_ids) is not None)

                    plan = await self.engine.decide_output(
                        question, model, attachments=current.attachments, user=owner, guild=guild,
                        wait_channel=channel, feature="sponsor_chat", ref=str(thread.thread_id),
                        authorize=original_authorized, notify=notify, prior=prior)
                    if waited or (plan and plan.find_images):
                        authorize = original_authorized
                    if plan and plan.with_reference and not plan.error:
                        # 等待分類時可能已刪改原圖。只重讀本人這一則，不能從前文補圖。
                        latest = await _original_message(channel, message_id, owner, question, original_ids)
                        if latest is None:
                            plan = outputs.OutputPlan(question, model, "", "原訊息或附圖已變更或讀不到，請重新送出。這次沒有製作。")
                        else:
                            pending[-1] = latest
            else:
                self._locations.discard(**scope)
        if plan is None:
            context, pending = split_history(history, owner_id=thread.owner_id, bot_id=bot_id)
            if not pending:
                return
        # 回覆的對象：這一輪的最後一則；回答途中被刪了從新到舊找還在的，都不在就回覆讀到的最後一則回答，再退回這一輪
        # 讀到的任何一則 bot 講的（責任聲明這類擁有者刪不掉的；系統訊息不能回覆）：都比回答途中新講的舊
        said = [m.id for m in reversed(history)
                if getattr(m.author, "id", None) == bot_id and getattr(m, "type", None) in _SPOKEN]
        candidates: list[int] = [m.id for m in reversed(pending)]
        if last_answer is not None:
            candidates.append(last_answer.id)
        targets = list(dict.fromkeys(candidates + said))
        trace = f"sp-{str(owner.id)[-4:]}-{int(time.time() * 1000)}"
        if plan is not None:
            await self._output(channel, thread, owner, turn, pending[-1], plan, targets, trace, authorize)
            return
        await self._round(channel, thread, owner, turn, history=history, pending=pending, context=context,
                          targets=targets, trace=trace)

    async def _authorize_output(self, channel, thread: SponsorThread, owner, model: str | None) -> bool:
        """代判及製作都要在付費前重查，避免把這次要求送給剛換上的另一家。"""
        guild = channel.guild
        try:
            latest = await asyncio.to_thread(self.store.get, thread.thread_id)
        except SponsorStoreError:
            return False
        if latest is None or latest.owner_id != owner.id or latest.guild_id != guild.id:
            return False
        member = await resolve_member(guild, owner.id)
        switch = switches.current()
        if (not member or not is_sponsor(member) or switch.sponsor_chat_mode != "on" or channel.locked
                or not model or resolve_model(latest.model, current=switch) != model):
            return False
        return all(channel.permissions_for(who).attach_files for who in (member, guild.me))

    async def _output(self, channel, thread: SponsorThread, owner, turn: _Turn, message, plan: outputs.OutputPlan,
                      targets: Sequence[int], trace: str, authorize: Callable[[], Awaitable[bool]],
                      selected: openai_images.SelectedReference | None = None) -> None:
        """只讓這次的提問產生附件。保留對原題的回覆指向，模型沒答或做檔失敗也不交給本地重做。"""
        guild = channel.guild
        if plan.find_images and not plan.error:
            async def resume(event, confirmed, picture):
                await event.followup.send("已確認，將依序處理並回覆串內原題。", ephemeral=True)
                # 表單開著時同一串可能已在回下一題。只限制等候，不取消已送出的製作。
                try:
                    async with asyncio.timeout(300):
                        while current := self._turns.get(thread.thread_id):
                            await current.finished.wait()
                except TimeoutError:
                    await event.followup.send("等候逾時，這次沒有製作圖片。", ephemeral=True)
                    return

                async def start(active):
                    await self._output(channel, thread, owner, active, message, confirmed, targets, trace,
                                       authorize, selected=picture)

                await self._run_turns(channel, thread, owner, _Turn(), first=start)

            await self.engine.pick_reference(plan, user=owner, guild=guild, channel_id=channel.id,
                                             feature="sponsor_chat", send=ReplySender(channel, targets, log=logger),
                                             authorize=authorize, resume=resume)
            turn.sent = True
            await self._after_reply(channel, thread, owner, message, self.now())
            return
        docs = DocumentRound(thread_id=thread.thread_id, reply_targets=list(targets))
        answered: list[int] = []
        try:
            error = plan.error
            ask_location = False
            if not error or plan.needs_location or plan.clarify:
                if not plan.model:
                    error = outputs.CHOOSE_MODEL
                elif not message.attachments and image_marker(message):
                    error = outputs.TEXT_ONLY
                elif plan.needs_location:
                    ask_location = True
                    error += "請在 5 分鐘內於本串下一則只回地名，例如「台北市」。收到地名後會使用乾爹額度查資料並做檔。"
                elif plan.clarify:
                    error += "請在下一則訊息重送完整需求和需要的附件。"
            if error:
                result = outputs.OutputDelivery(public=error)
            else:
                async with channel.typing():
                    result = await self.engine.create_output(
                        plan, user=owner, guild=guild, docs=docs, trace_id=trace, ref=str(thread.thread_id),
                        feature="sponsor_chat", limit=discord_upload_limit(guild), authorize=authorize,
                        reference=selected or (message.attachments[0] if plan.with_reference else None))
            notes = _private_notes(result.private)
            files = outputs.output_files(result.file, result.reference)
            text = f"{result.public}\n{notes}".strip() or "這次沒有製作附件。"
            try:
                posted = await _deliver_files(channel, targets, text, files)
            except DISCORD_IO_ERRORS:
                if not files:
                    raise
                posted = await _deliver_files(channel, targets, f"附件無法送出，沒有重新製作。\n{notes}".strip(), [])
            answered.extend(sent_ids([posted]))
            turn.sent = True
            if ask_location and not turn.trigger and answered:
                self._locations.remember(plan, **_location_scope(channel, owner))
        finally:
            # 即使回答貼不出去也要放行已經交給背景的單，避免它一直等回覆編號。
            docs.finish(answered)
        await self._after_reply(channel, thread, owner, message, self.now())

    async def _round(self, channel, thread: SponsorThread, owner, turn: _Turn, *, history, pending, context: list[str],
                     targets: Sequence[int], trace: str) -> None:
        """一般聊天才讀取前文與檢索資料。"""
        guild = channel.guild
        now = self.now()
        # 人物卡、夜間資料庫、串名照他打的；給模型的題目另外在沒抓到圖的那則後面講明（不然模型會自己編看不到的理由）
        question = "\n".join(_owner_text(m) for m in pending)
        own_card, cards = await self._cards(guild, owner, question, pending)
        profile = asker_profile_block(
            display_name=name_with_anchor(owner), user_id=owner.id, persona_text=own_card,
            # 串名在第一則回答後會改成問題，寫固定的名字，發問者資料才不會因此讓提示詞快取對不上
            guild_name=guild.name, channel_name=SPONSOR_THREAD_LABEL)
        pictures, missed = await self._pictures(channel, history, pending, trace)
        waiting = {m.id for m in pending}
        said_before = [m for m in history if m.id not in waiting and getattr(m.author, "id", None) == thread.owner_id
                       and getattr(m, "type", None) in _SPOKEN]
        earlier = _earlier_unseen(pictures, said_before)
        prompt = "\n".join(_owner_text(m) + missed.get(m.id, "") for m in pending)
        if earlier and not pictures:
            # 一張都沒附就沒有圖片清單：前幾輪沒附的圖接在題目最後講
            prompt += f"\n{unseen_note(earlier, then=EARLIER_SEEN)}"
        images = picture_frames(pictures)
        image_note = _picture_note(pictures, pending, missed, earlier)
        # 本地接手時兩次用同一份，決策紀錄也只記一行。
        knowledge = await self._knowledge(guild, question, now, raw="\n".join(m.content or "" for m in pending))
        queue = _QueueNotice(channel)
        # 等預覽時本人可能換了供應商又多問一句。等這一輪的問題收齊才決定交給哪家。
        latest = await asyncio.to_thread(self.store.get, thread.thread_id)
        if latest is None or latest.owner_id != owner.id:
            return
        thread = latest
        model = resolve_model(thread.model, current=switches.current())
        notes: list[str] = []
        if model and model != thread.model:
            changed = await asyncio.to_thread(self.store.set_model, thread.thread_id, model, expected=thread.model)
            if changed:
                label = available_models(current=switches.current()).get(model, (model, ""))[0]
                notes.append(f"原本的模型已更新，這串改用 {label}。")
            else:
                # 本人也正在改模型，不能沿用舊的選擇把這句送錯家。
                latest = await asyncio.to_thread(self.store.get, thread.thread_id)
                if latest is None or latest.owner_id != owner.id:
                    return
                model = resolve_model(latest.model, current=switches.current())
        reply_once = functools.partial(self._reply, channel, owner, thread, question=question, prompt=prompt,
                                        context=context, profile=profile, cards=cards, images=images, image_note=image_note,
                                        trace=trace, now=now, knowledge=knowledge)
        async with channel.typing():
            result = tools = None
            claude = None
            reason = f"{REASON_PAUSED}，可在這串第一則更新選單、另選模型"
            if model is not None:
                claude = ClaudeCall(charge=Charge(SPONSOR, "sponsor_chat", user_id=str(owner.id), ref=str(thread.thread_id)),
                                    effort=self.settings.effort, max_tokens=self.settings.max_tokens)
                try:
                    result, tools = await reply_once(model=model, claude=claude, queue=queue)
                finally:
                    await queue.hide()      # 沒開成、被取消時「開始」不會來
                reason = local_reason(result, model=model) if result is not None else None
                if reason and result is not None:
                    logger.warning("乾爹串高階沒答 trace=%s kind=%s detail=%s，改由本地接手", trace, result.error_kind,
                                   result.error_detail)
            # 本地接手時保留線上那次的個人提醒。
            attempt = claude
            if reason:
                notes.append(f"{reason}，這次由本地的琇紫接手。")
                claude = None
                result, tools = await reply_once(model=self.engine.llm_service.resolve_request_model(), claude=None)
        if result is not None and _content_failure(result):
            # 這題本身答不出來：請他換個問法，回覆那題讓它算回過（不然之後每一句都帶著它、跟著失敗）
            logger.warning("乾爹串這題答不出來 trace=%s thread=%s kind=%s detail=%s", trace, thread.thread_id,
                           result.error_kind, result.error_detail)
            await ReplySender(channel, targets, log=logger)(_content_failed_line(result.error_kind, reason),
                                                            allowed_mentions=discord.AllowedMentions.none())
            return
        if result is None or (result.error_kind and result.error_kind != "claude_refusal"):
            # 暫時的：錯誤訊息不當她的回答送（送了會帶回覆、那題算回過），貼一整則小字、不帶回覆，那題下一輪接著回
            logger.warning("乾爹串這一輪沒回成 trace=%s thread=%s kind=%s", trace, thread.thread_id,
                           result.error_kind if result is not None else "none")
            await channel.send(LOCAL_FAILED.format(reason=reason) if reason else FAILED)
            return
        if attempt is not None:
            notes += notice_lines(attempt.notices, owner.id)
        # 網搜來源：bot 自己的網搜記在呼叫紀錄，交給 Hermes 的記在 claude（本地接手時 claude 已經換成 None）
        sources = [] if result.error_kind else fallback_sources(
            tools.web.calls if tools is not None and tools.web is not None else [],
            also=claude.sources if claude is not None else ())
        if sources:
            notes.append(source_note(sources))
        # 模型照抄的「名字#尾碼」只留名字（錨點是給它認人的）；跟換字形一樣只處理回答，錯誤、拒絕的那句與後面的小字不動
        reply = result.reply if result.error_kind else strip_reply_anchors(
            model_text(result.reply, feature="sponsor_chat"), channel.guild)
        # 回覆指向這一輪回的最後一則：回答途中他又講的，讀串時才分得出還沒回
        await send_model_text(ReplySender(channel, targets, log=logger),
                              reply + "".join(f"\n-# {note}" for note in notes))
        turn.sent = True
        logger.info("乾爹串回答 trace=%s thread=%s model=%s error=%s usd=%s", trace, thread.thread_id,
                    model if claude is not None else "local", result.error_kind,
                    f"{claude.spent_usd:.4f}" if claude is not None else "-")
        await self._after_reply(channel, thread, owner, pending[0], now)

    async def _after_reply(self, channel, thread: SponsorThread, owner, first, now: datetime) -> None:
        if getattr(channel, "name", None) == NEW_THREAD_NAME:
            title = _owner_text(first).splitlines()[0][: self.settings.title_chars] or NEW_THREAD_NAME
            try:
                await channel.edit(name=title)
            except discord.HTTPException as exc:   # 邊界：改名失敗不影響回答
                logger.warning("乾爹串：改名失敗 thread=%s：%s", thread.thread_id, exc)
        try:
            await asyncio.to_thread(self.store.touch, thread.thread_id, now)
        except SponsorStoreError as exc:
            logger.warning("乾爹串：最後活動時間寫不進去 thread=%s：%s", thread.thread_id, exc)
            return
        await archive_extra_threads(self.client, self.store, owner.id, self.settings, now=now)

    async def _reply(self, channel, owner, thread: SponsorThread, *, model: str, claude: Optional[ClaudeCall],
                     question: str, prompt: str, context: list[str], profile: str, cards: _Cards, images: list[str],
                     image_note: Optional[str], trace: str, now: datetime, knowledge: Optional[list[str]] = None,
                     queue: Optional[_QueueNotice] = None):
        """帶 /askai 同一套工具叫模型一次。本地接手時不帶只給本地的守則。`question` 是他打的
        （查情報用），`prompt` 是給模型的題目，`image_note` 是圖片清單，`knowledge` 是這一輪比對好的夜間資料庫條目
        （`_round` 算一次，接手的那次用同一份）。`queue`：交給 Hermes 時位子都滿了就貼排隊中、開始就刪。"""
        guild = channel.guild
        system = persona_system(identity=_ASKAI.identity_file_path, guardrails=_ASKAI.guardrails_file_path,
                                rules=SPONSOR_RULES_PATH, model=model, local_layer=False)
        # 工具照授權表的乾爹串那列（本地接手時也是）
        tools = await self.engine.askai_tools(guild=guild, user=owner, model=model, trace_id=trace,
                                              ref=str(thread.thread_id), feature="sponsor_chat",
                                              hermes=claude is not None, allow_paid_web=claude is not None)
        result = await self.engine.tool_reply(
            tools, question=question, claude=claude, cancel_event=None, trace_id=trace, log_queries=False,
            on_queued=queue.show if queue is not None else None, on_started=queue.hide if queue is not None else None,
            prompt=prompt, system=system, chat_context=context or None, images=images or None, image_note=image_note,
            model=model,
            target_profiles=cards.targets, persona_context=cards.others,
            knowledge_context=knowledge,
            think=self.engine.llm_service.resolve_request_think(), asker_profile=profile,
            asker_display_name=name_with_anchor(owner), bot_display_name=bot_anchor(guild, None),
            today=today_label(now, with_time=True),
            max_tokens=claude.max_tokens if claude is not None else _ASKAI.answer_max_tokens,
            timeout=_ASKAI.answer_timeout_seconds,
        )
        return result, tools

    async def _knowledge(self, guild, question: str, now: datetime, *, raw: Optional[str] = None) -> Optional[list[str]]:
        """命中的可信條目（夜間資料庫；開關關著、沒碰到回 None）。群友的名字不算詞。`raw` 是這一輪他每則訊息的原文
        （一則一行）：在問哪個詞照原文認，`question` 裡 @ 已經換成名字、貼圖接了 (圖)。"""
        return await knowledge_for_reply(question, guild=guild, now=now, feature="乾爹串", raw=raw, log=logger)

    async def _cards(self, guild, owner, question: str, pending) -> tuple[Optional[str], _Cards]:
        """人物卡，分法跟 /askai 一樣：回（擁有者本人的卡, 他這一輪 @ 的人與問到的人的卡＋名字對照）。讀不到卡照樣回答。"""
        mentioned = list(dict.fromkeys(
            uid for message in pending for uid in extract_mentioned_user_ids(message.content or "")
            if uid not in (str(owner.id), str(guild.me.id))))
        names = member_names_from_guild(guild)
        loop = asyncio.get_running_loop()
        try:
            rag_context, _meta = await loop.run_in_executor(None, functools.partial(
                retrieve_rag_context_sync, question, guild.id, owner.id, [owner.id], logger, 5,
                mentioned_user_ids=mentioned, member_names=names))
        except Exception as exc:  # 邊界：人物卡讀不到照樣回答
            logger.warning("乾爹串：讀不到 %s 的人物卡：%s", owner.id, exc)
            rag_context = []
        own, targets, others, matched = split_persona_cards(rag_context, str(owner.id), mentioned)
        targets += mention_hints([uid for uid in mentioned if uid not in matched], guild)
        name_map = await loop.run_in_executor(None, name_map_lines, guild.id, [
            owner.id, *mentioned, *(item.get("person_id") for item in rag_context or [])], names)
        others = [*(others or []), *name_map] or None
        return own, _Cards(targets=targets or None, others=others)

    async def _pictures(self, channel, history, pending, trace: str) -> tuple[list[Picture], dict[int, str]]:
        """這一輪的圖（張數、動圖、總幀數各有上限，抓不到幾張就不再抓）→（收到的圖, 這一輪的訊息 id → 那則沒抓到的
        說明）。收圖表：這一輪他貼的（近的優先）→ 這一輪那幾則用回覆指到的那則貼的：他回覆舊圖來問，問的就是那張
        （輪到這組、名額還沒滿才叫 `_replied_to`，名額滿了就不去讀那則）。log 只記每張是誰幾點貼的（串的內容不進紀錄）。"""
        got = Gathered(PictureBudget(pictures=self.settings.history_images, animated=self.settings.image_max_animated,
                                     frames=self.settings.image_max_count, misses=self.settings.image_max_misses))
        await gather_pictures(got, [
            PictureGroup(_THIS_ROUND, list(reversed(pending))),
            PictureGroup(_REPLIED, lambda _got: _replied_to(channel, history, pending)),
        ])
        if got.pictures:
            logger.info("乾爹串附圖 trace=%s：%s", trace, picture_log(got.pictures, APP_TZ))
        return got.pictures, {source.message.id: missed_note(source.missed) for source in got.sources
                              if source.role == _THIS_ROUND and source.missed}
