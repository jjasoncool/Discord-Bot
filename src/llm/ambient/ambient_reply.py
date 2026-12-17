"""AI 偶爾插話／閒聊：看群裡最新的對話，決定要不要開口、開口說什麼、回到哪一則。

架構定位：功能層（`llm/ambient`）。上層：介面層的 `discord_bot.on_message`（背景 task 執行，不阻塞訊息處理）。
下層：`services.llm_service.LLMService`（生成）、`llm.prompt.prompt_builder.persona_system`（疊 system 的人設各層與模型補丁）、
`ambient_hooks`（鉤子閘）、`ambient_memory`（偏好與招牌梗召回）、
`ambient_insult`（被罵的應對與記仇名單）、`ambient_search`（判斷時可以先查一次遊戲情報、網路或這個頻道的聊天紀錄）、
`llm.retrievers.chat_search`（建出只查這個頻道的聊天紀錄搜尋，交給 `ambient_search`）、
`ambient_style_lines`（語氣參考句）、
`llm.preprocess`（聊天行格式、人名錨點、貼文與表情描述）、`llm.storage.ai_interactions_store`（互動紀錄）、
`llm.client.gpu_gate`（前景讓位）、`utils.discord_content`（回覆太長時切段、認出被回覆的那則已刪、讀回覆指到的那則）、
`utils.owner_alerts`（生成連續失敗時通知群主）。

介面：
- `maybe_ambient_reply(bot, message)`：入口。硬過濾、暫停、靜默期合併 burst、判斷被點名／接續，然後交給單次評估。
- `note_typing(channel_id, user_id)`：有人在打字，靜默期據此等一下。
- `ALERT_KIND`、`failure_status()`、`not_running()`、`PAUSED`、`probe_generation()`：生成連續失敗時通知群主用的種類、
  狀態面板讀的現況（連續幾輪、最近一次的原因、幾秒前；插話沒在運作的原因，暫停時回 `PAUSED`）、重測（照插話的模型與
  思考強度送一題短的，回 `RetestResult`）。
- `_run_one_ambient_pass(bot, message, model, directed, burst, followup)`：單次評估，依序六段，任一段回 None 就不開口：
  `_pass_gates`（暫停、內容、冷卻、每小時上限、讓位、記仇）→ `_gather_inputs`（等剛貼的預覽、近期脈絡、降溫硬閘、鉤子閘、
  圖、被回覆的訊息、召回；最新一則怎麼包見 `_frame_latest`）→ `_generate`（叫模型、判讀 reply／pass／insult／error）→
  `_react_to_insult` 或 `_deliver`（被點名 reply 回去、自發錨定模型選的那一則、失效就裸送）→ `_bookkeep`
  （冷卻與額度、武裝接續）→ `_record_ambient_interaction`。

規則：
- 觸發由便宜到貴：零成本的閘門先擋，多數訊息連模型都不勞動；插不插最終由模型的 `[PASS]` 說了算，鉤子閘只管
  「要不要喚醒它」，`hook_threshold` 是話多話少的主旋鈕，冷卻是防洗版的安全網。
- 三種來源閘門不同：自發走全部；被 @／reply 只走 must-reply；接續（它自己起的頭）仍要過讓位、降溫硬閘、每小時
  上限，不吃冷卻。只有自發計入冷卻與額度，接續只計額度。
- 生成走 `LLMService.generate_reply(model=ambient_model)`，與 /askai 共用 `stream_exclusive` 序列化；/askai 活躍
  窗口內背景插話讓位，避免換模型 ping-pong。
- 模型判定被惡意辱罵：不回文字、按表情、記仇；標記夾在文字裡則整則不送。
- 回答連改稿過程寫了兩版（`has_redraft`）整則不送，被 @ 也一樣：不能把草稿貼進群裡。
- 查詢工具（`ambient_search`）三種來源都給同一份宣告與規則，提示詞快取才穩；今天的日期放 user 段、不放 system 段
  （system 段一變整份快取都可能重讀）。輸出夾著工具呼叫的原文一律當 [PASS]，不會貼進群裡。
- 自發與接續時，寫出回答的那次思考想好的是不開口、輸出卻寫了話，照思考當 [PASS]（`_thought_settles_on_pass`）；
  被 @／reply 不套用（規則要她一定回），被思考預算切掉的思考也不套用（沒想完）。
- 被 @、接續時給輸出上限，想太久撞到就關掉思考再答一次（點名的人一定收得到回覆）。自發插話的上限較寬，撞到或逾時就
  略過這輪、不重答（沒人在等）；撞到上限那次的思考照樣寫進紀錄檔。自發插話可帶思考預算（開關 `ambient_reasoning_budget`），
  被點名不帶。
- 生成失敗那一輪就略過、不重試；連續失敗到 `failure_alert_after` 輪通知群主一次，成功一次就解除（逾時與撞長度上限不算）。
- 開關 `ambient_reply_mode` 是 off 時暫停（`switches.ambient_paused`）：被 @、自發都不叫模型、不回，不算失敗；
  同一段暫停只記一行 log。
- 回覆超過 Discord 一則的上限：被點名（含接續）切成幾則接著發，有人在等這個回答、長度已有輸出上限擋著；只有第一則
  掛回覆，來源小字在最後一則；插話紀錄（按讚、接話）照第一則，她講完話的時刻照最後一則（`_fetch_after` 才補抓得到
  送到一半進來的 @ 之後她講的）。自發插話只送第一段、來源小字接在後面：沒人問卻寫到超過一則，多半是模型在打轉，
  連發會洗版；截在送出之前，插話紀錄記的就是貼出去的那段。用回覆送出時也不 @ 任何人。
- 回 bot 的自動轉貼不算在叫它（那是群友對影片、對原貼者的反應）；內文真的打了 @ 它才算。
- 這一輪的觸發那則可能是一陣子以前的（排隊等著回的 @、上一輪生成時進來的那則）：那則之後她又講過話、或那則已經
  過了一段時間，就再抓它之後的訊息接在聊天紀錄後面（`_fetch_after`），她才看得到自己剛說的話。
- 自發插話時最新那則用回覆功能回了別人：觸發那行照樣標 `↩`，<reply_to> 的說明句改成中性的（那不是對她說的）。
- 回憶對象只認發話者自己打的 @（`_typed_mentions`）；人物卡另外連回覆時 Discord 自動 @ 的人一起算。
- 自發插話掛回覆前，看她句首句尾叫的人是不是那則的發話者（`_check_target`，開關 `ambient_target_check_mode`）。
  叫的人用 Discord 名字加上自介、印象的暱稱比（`_names_of`），她照聊天紀錄寫的「@名字」「名字#尾碼」也認。
- 模型每一輪的思考內容跟 prompt、原樣輸出一起寫進 ambient_prompt.txt（`services.llm_service.collect_reasoning`）。
- 被回覆的那則、最新那則有連結時補上 Discord 抓到的預覽與縮圖；被轉過的原訊息預覽在轉貼上，從 bot 的訊息快取找。
  讀聊天紀錄前先等最新那則與它前面幾秒內剛貼的長出預覽：從 Discord 讀回來的訊息之後不會再變，等晚了聊天紀錄裡
  那幾行就沒有預覽，貼成網址的圖也認不得（要等 Discord 長出嵌入才認得）。從最新那則貼出算起最多等幾秒：放了一陣子
  還沒長的就不會長了，再等只會拖住同頻道排在後面的 @。
- 有附圖就給圖片清單（`_picture_list`，放 user 段的 <image_instruction>）：每張是誰、在哪一則貼的，聊天紀錄裡哪幾行的圖
  沒附。圖另外送，文字裡看不出哪張對哪一行，不講模型會把圖安到別人頭上。
- 圖照收圖表的順序收（`gather_pictures`），收滿就停：最新那則 → 被回覆那則 → 回覆鏈再往前（時限與層數有上限；
  鏈上是它自己的話，先收它當時對著講的那一則）→ 這則打了 @ 別人（不算 bot、自己）、而且被點名或在問圖時，那些人
  時限內貼的圖（聊天紀錄裡、前面收到的都沒有他的圖，就再往前讀一次，則數有上限）→ 發話的人緊接在前面連著貼的圖
  （bot 替他轉的連結不算換人）→ 聊天紀錄裡被人回覆過的圖 → 聊天紀錄裡的行回覆的、已經捲出聊天紀錄的圖（時限內；只看
  Discord 跟著回覆附上的那則，不另外讀），都是近的優先；同一則裡群友自己貼的圖（附件與貼成網址的圖）先、貼文表情與
  預覽上的圖後。捲出去的那張也收：幾個人拿各自的圖互相比時手上只有其中一張，模型會把那張安到回覆它的人頭上。
- 聊天紀錄裡被人回覆過的圖只收發話的人有參與的（他貼的，或他用回覆接著講過）：別人在講、他沒參與的圖一旦在手上，
  回他的話就會混進那張圖的內容。被點名時多一種算數：他這句話在問圖（「上面那張是什麼」，常常沒用回覆功能），
  而且前面沒收到任何圖（他這則、他回覆的那則、回覆鏈上的；沒抓到也算沒有），他剛貼的、他 @ 的人在聊天紀錄裡貼的
  也都沒有圖（這兩種看有沒有貼，沒抓到也算有）；往前讀到的他 @ 的人的圖不擋，抓到的話名額內兩張都附。捲出聊天紀錄的
  那幾張一律要他有參與。一張都沒附、聊天紀錄裡卻有圖時，在最新那則後面講明那些圖沒看到；聊天紀錄外那幾則（回覆鏈
  再往前的、被 @ 的人更早貼的、聊天紀錄裡的行回覆的）的圖沒抓到也在那裡講。被回覆那則不在聊天紀錄裡、貼的圖這次
  沒附時，在它後面講明沒看到：那則的字在提示詞裡，不講的話模型以為看過那張圖。
  一輪最多 `image_max_pictures` 張，動圖算一張、最多 `image_max_animated` 張；抓不到 `image_max_misses` 張就不再抓，
  之後沒去抓的也照沒抓到講。

例外與決策：靜默期依對話節奏切換（熱聊等不到安靜，而且插話本來就不需要空檔）；純機率的減壓閥已被鉤子閘取代
（隨機丟棄會丟掉好時機、留下爛時機，鉤子有判斷依據）。
"""
from __future__ import annotations

import asyncio
import functools
import logging
import math
import random
import re
import time
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import AsyncIterator, Optional

import discord

from llm.storage.ai_interactions_store import (
    fetch_similar_positive,
    is_tracked_reply,
    mark_got_reply,
    record_interaction,
    trigger_message_id,
)
from llm.ambient import ambient_insult, ambient_knowledge, ambient_search, ambient_style_lines
from llm.storage import deleted_and_edited
from llm.ambient.ambient_hooks import HookDecision, evaluate as evaluate_hook
from llm.ambient.ambient_memory import enqueue_for_memory, recall_lines, recall_signature_tags
from llm.preprocess.chat_line import (
    asks_about_a_picture,
    await_link_previews,
    bot_anchor,
    continue_thread_lines,
    fetch_recent_lines,
    format_chat_line,
    image_marker,
    is_link_repost,
    link_previews,
    mentions_to_names,
    name_with_anchor,
    picture_log,
    posted_by,
    preview_images,
    reply_suffix,
    repost_note,
    said_clue,
    semantic_message_text,
    speaker_label,
    unseen_line,
    unseen_note,
)
from llm.persona.member_names import strip_reply_anchors
from llm.preprocess import person_anchor
from llm.preprocess.external_emoji import external_emoji_context
from llm.preprocess.tweet_context import expand_tweets
from llm.preprocess.emoji_text_utils import (
    is_emoji_or_symbol_only,
    is_link_only,
    preview_marker,
    strip_preview_markers,
)
from llm.client.gpu_gate import foreground_recently_active, stream_busy
from llm.client.tool_calls import has_tool_call_text
from sys_settings import switches
from sys_settings.time_settings import APP_TZ
from llm.preprocess.vision_image import (
    ATTACHED,
    EMBEDDED,
    PREVIEW,
    Gathered,
    Picture,
    PictureBudget,
    PictureGroup,
    PictureSource,
    RemoteImage,
    attached_source,
    gather_pictures,
    missed_note,
    moving_note,
    own_run,
    partly_attached,
    picture_frames,
    picture_list,
    posted_pictures,
    posts_by,
    preview_note,
    unseen_pictures,
    vision_attachments,
)
from llm.logger_factory import get_or_create_file_logger
from llm.prompt.answer_line import has_redraft
from llm.prompt.prompt_builder import persona_system, today_label
from llm.retrievers.chat_search import ChatSearchTools
from llm.retrievers.web import fallback_sources, source_note
from services.llm_service import LLMService, TRUNCATED_NOTE, collect_reasoning, thought_cut_by_budget
from utils import owner_alerts
from sys_settings.llm_settings import AmbientChatSettings, AskAIChatSearchSettings
from utils.utils import ChannelConfig
from utils.background_tasks import spawn
from utils.chinese_text import model_text
from utils.discord_content import (DISCORD_IO_ERRORS, DISCORD_MESSAGE_LIMIT, message_by_id, referenced_message,
                                   reply_target_gone, send_model_text, split_message)

logger = logging.getLogger(__name__)

_SETTINGS = AmbientChatSettings()


_DEFAULT_AMBIENT_PROMPT = (
    "你是 Discord 群裡的一位群友，個性溫和、偶爾俏皮。"
    "你不是被點名回答問題，而是『剛好想插一句嘴』。"
    "請用一兩句簡短口語的繁體中文回應當下對話。"
    f"如果這則訊息沒什麼好接的、或不適合插話，就只輸出 {_SETTINGS.silence_sentinel}（不要多寫任何字）。"
)

# 共用一個無狀態 LLMService（與 /askai cog 各自持有亦可，因模型協調走的是 module-level 鎖/時間戳）
_LLM_SERVICE: Optional[LLMService] = None

# Phase B：per-channel persona card 召回的短 TTL 快取 {channel_id: (mono_ts, persona_context)}
_PERSONA_CACHE: dict = {}


def _get_llm() -> LLMService:
    global _LLM_SERVICE
    if _LLM_SERVICE is None:
        _LLM_SERVICE = LLMService()
    return _LLM_SERVICE


def _load_ambient_prompt(model: Optional[str]) -> str:
    """插話的 system：共用的身分與守則、插話規則、範例卡，再接這次用的模型的補丁（層次見 `persona_system`）。

    身分與守則跟 /askai、日記是同一份檔，三個場合才是同一個角色；每個檔改了下一次就生效。
    `model` 由這一輪插話一路傳進來、就是等一下送請求的那一顆：這裡再讀一次設定，中途換模型時補丁會對到別顆。
    """
    text = persona_system(
        identity=_SETTINGS.identity_path if _SETTINGS.use_shared_identity else None,
        guardrails=_SETTINGS.guardrails_path,
        rules=_SETTINGS.prompt_path,
        examples=_SETTINGS.examples_path if _SETTINGS.use_examples else None,
        model=model,
    )
    return text or _DEFAULT_AMBIENT_PROMPT


def _is_command_like(stripped: str) -> bool:
    """像指令的訊息（! 前綴或誤打的 / 斜線）不插。"""
    return stripped.startswith("!") or stripped.startswith("/")


def _replied_bot_message(bot, message: discord.Message) -> Optional[discord.Message]:
    """這則訊息用 Discord 回覆功能回了機器人的哪一則；回的不是機器人（或解析不到）就是 None。"""
    ref = message.reference
    resolved = getattr(ref, "resolved", None) if ref is not None else None
    if isinstance(resolved, discord.Message) and bot.user is not None and resolved.author.id == bot.user.id:
        return resolved
    return None


def _replied_bot_message_id(bot, message: discord.Message) -> Optional[str]:
    replied = _replied_bot_message(bot, message)
    return str(replied.id) if replied is not None else None


def _mentions_bot_in_text(bot, message: discord.Message) -> bool:
    """內文真的打了 @ 機器人（`<@id>`）。"""
    uid = bot.user.id
    content = message.content or ""
    return f"<@{uid}>" in content or f"<@!{uid}>" in content


def _is_directed(bot, message: discord.Message) -> bool:
    """是否被點名：內文 @ 機器人，或用回覆功能回它自己講的話。

    回它的自動轉貼不算：那是群友對影片、對原貼者的反應，以前一律被當成在叫它、每次都回，還回成像是它自己貼的。
    Discord 回覆預設會把被回覆的人放進 mentions，所以回轉貼時只看內文有沒有真的打 @。
    被回覆的訊息解析不到時照舊看 mentions。
    """
    if bot.user is None:
        return False
    if _mentions_bot_in_text(bot, message):
        return True
    replied = _replied_bot_message(bot, message)
    if replied is not None:
        return not is_link_repost(replied)
    return bot.user in message.mentions


def _get_tracker(bot, channel_id: int) -> dict:
    """取得（或建立）某頻道的插話冷卻/計數狀態（仿 echo_tracker）。"""
    tracker = bot.ambient_tracker.get(channel_id)
    if tracker is None:
        tracker = {"last_ts": 0.0, "hour_start": time.monotonic(), "hour_count": 0}
        bot.ambient_tracker[channel_id] = tracker
    return tracker


def _write_ambient_debug(
    *, trace_id: str, prompt_record_log: str, outcome: str, reply: str, reasoning: Optional[list[str]] = None,
) -> None:
    """把實際送進模型的完整 prompt（含三層 context）、它的思考內容與原樣輸出寫進 ambient_prompt.txt，供 debug。

    outcome: reply | pass | error:<kind>。看這個檔就能確認「上下文有沒有被組進去」；思考內容看得出它把誰當成誰，
    回錯人時不必拿同一份 prompt 重跑十幾次去猜。工具輪每一輪的思考各一段。
    """
    if not _SETTINGS.debug_log:
        return
    try:
        dbg = get_or_create_file_logger(
            name="ambient_prompt_trace",
            log_path=Path(_SETTINGS.debug_prompt_log_path),
            mode="size",
            max_bytes=_SETTINGS.debug_log_max_bytes,
            backup_count=_SETTINGS.debug_log_backup_count,
        )
        line = "=" * 24
        rounds = reasoning or []
        thinking = ("\n---- (下一輪) ----\n".join(t or "(這一輪沒有思考)" for t in rounds)
                    if any(rounds) else "(無)")
        dbg.info(
            f"\n{line} AMBIENT trace={trace_id} outcome={outcome} {line}\n"
            f"{prompt_record_log}\n"
            f"---- thinking ----\n{thinking}\n"
            f"---- reply ----\n{reply or '(無)'}\n"
            f"{line} END {line}\n"
        )
    except Exception as exc:
        logger.warning("寫入 ambient debug prompt 失敗 trace=%s：%s", trace_id, exc)


def _note_sent(tracker: dict, *, cooldown: bool = True) -> None:
    """送出插話後更新每小時計數（滾動 1 小時窗口）；cooldown=True 才一併重設冷卻起點。

    接續（followup）計入每小時額度但**不吃冷卻**——來回對話本該連貫，但總量仍要受控，
    否則一問一答可以繞過所有節流。
    """
    now = time.monotonic()
    if cooldown:
        tracker["last_ts"] = now
    if now - tracker["hour_start"] >= 3600:
        tracker["hour_start"] = now
        tracker["hour_count"] = 0
    tracker["hour_count"] += 1


def _self_id(guild) -> Optional[int]:
    """bot 在這個伺服器的 id（聊天行的「(你自己)」、@ 名單去掉自己都照它）；不在伺服器裡回 None。"""
    return getattr(getattr(guild, "me", None), "id", None)


async def _fetch_recent(
    message: discord.Message, thread_map: Optional[dict] = None
) -> tuple[Optional[list[str]], list[int]]:
    """抓近期頻道訊息：回 (對話脈絡行[舊→新], 近期發言者 user_id)。

    thread_map：傳 dict 進來會被填成 `{行編號: discord.Message}`——鉤子閘靠它拿到 Message
    物件算結構特徵。

    對話脈絡含機器人自己的話以維持連續性；participant_ids 只收非 bot，給 persona 召回用。
    bot 自己的行會被標「(你自己)」（self_id），讓模型在混合脈絡裡認得哪幾行是自己講的，
    不致把自己的話當別人（gate #4「我剛插過沒」也靠這個認）。
    """
    self_id = _self_id(message.guild)
    collected, participant_ids = await fetch_recent_lines(
        message.channel,
        tz=APP_TZ,
        limit=_SETTINGS.history_limit,
        before=message,
        max_len=200,
        collect_participant_ids=True,
        self_id=self_id,
        thread_replies=True,  # 每行加編號（#N / ↩#M）：指代有錨，也讓鉤子拿得到訊息物件
        thread_map=thread_map,
        on_error=lambda exc: logger.debug("ambient 抓取頻道歷史失敗：%s", exc),
        annotate=deleted_and_edited.edit_notes,   # 改過的那行附原文，好笑的錯字她才拿來虧
    )
    if message.author.id not in participant_ids:
        participant_ids.append(message.author.id)
    return (collected or None, participant_ids)


async def _fetch_after(message: discord.Message, thread_map: dict, directed: bool) -> list[str]:
    """觸發那則之後又出現的訊息，前面加一行說明，編號接在聊天紀錄後面；沒有就回空串列。

    處理器忙的時候，這一輪的觸發那則可能是一陣子以前的（排隊等著回的 @、上一輪生成時進來的最新一則）。聊天紀錄
    只抓到它為止，她就看不到自己上一輪剛講的話、也看不到後來的人說了什麼，回出跟現場對不上的話（重複自己、
    順著別人的否認改怪另一個人）。抓的條件：觸發那則已經過了 `catchup_after_seconds`，或她在那則之後送出過話
    （那則才幾秒前、她的話剛好在這幾秒內送出時，光看時間抓不到）。都不是就不多打這次 API。
    被點名時全都接上（回觸發那則的標成指向 <latest_user_message>）；自發時只接她自己的話：群友後來的訊息有自己的
    一輪，接上的話她可能掛在排隊中的 @ 上、下一輪又回一次。抓最新的 `catchup_limit` 則，更多的話標中間沒列。"""
    age = (datetime.now(timezone.utc) - message.created_at).total_seconds()
    spoke_at = _get_proc_state(message.channel.id).get("last_reply_at")
    spoke_since = spoke_at is not None and spoke_at > message.created_at
    if age < _SETTINGS.catchup_after_seconds and not spoke_since:
        return []
    msgs: list = []
    try:
        async for msg in message.channel.history(after=message, limit=_SETTINGS.catchup_limit + 1, oldest_first=False):
            msgs.append(msg)
    except discord.HTTPException as exc:
        logger.debug("ambient 補抓觸發那則之後的訊息失敗：%s", exc)
        return []
    left_out = len(msgs) > _SETTINGS.catchup_limit   # 多抓一則才分得出「剛好這麼多」和「還有更早的」
    msgs = list(reversed(msgs[: _SETTINGS.catchup_limit]))
    self_id = _self_id(message.guild)
    if not directed:
        msgs = [msg for msg in msgs if msg.author.id == self_id]
    lines = continue_thread_lines(msgs, tz=APP_TZ, thread_map=thread_map, self_id=self_id, max_len=200,
                                  pointers={message.id: "(<latest_user_message> 那則)"} if directed else None)
    if not lines:
        return []
    note = _after_header(directed, pictures=any(image_marker(msg) for msg in msgs))
    return [note, *(["（…中間還有幾則沒列出…）"] if left_out and directed else []), *lines]


def _after_header(directed: bool, *, pictures: bool = False) -> str:
    """補抓的那幾行前面的說明：它們排在要回的那則之後，標 (你自己) 的是她剛說的；裡面有圖的話，那些圖沒附。"""
    unseen = "這幾行裡標 (圖) 的圖這次沒附，你沒看到。" if pictures else ""
    if directed:
        return ("（以下幾則是在 <latest_user_message> 那則之後才出現的：你排隊等著回它的時候群裡又講了這些，"
                f"標 (你自己) 的是你剛說的。你要回的仍是 <latest_user_message> 那則。{unseen}）")
    return f"（以下是觸發這一輪的那則之後你自己講的話。{unseen}）"


def _cut_at_boundary(text: str, max_chars: int) -> str:
    """截到上限內最後一個「；」或「。」——不切半句；分隔符太前面（不到一半）才硬切。

    persona 卡這一行是「自介：…。印象：…。AI觀察：條目；條目；…」。硬切會把最後一條切成
    半句，意思可能整個變掉（「不再是主力」切成「不再」）。退到分隔符最多少一條，比留半句好。
    精簡版在發布時就照這一行的上限算好預算（`llm.persona.agent.publish`）；這裡是白天新增
    自介／印象、或還沒改用精簡版的人描述太長時的安全網。
    """
    cut = text[:max_chars]
    k = max(cut.rfind("；"), cut.rfind("。"))
    return cut[:k] if k >= max_chars // 2 else cut


def _rag_to_persona_lines(rag_context: Optional[list]) -> Optional[list[str]]:
    """把 retrieve_rag_context_sync 的結果轉成 persona_context 文字行（認得人）。

    截斷每行、限制行數——persona card 偏長會吃掉插話模型的 context，也拉長每次插話的 prompt 處理時間。
    """
    if not rag_context:
        return None
    max_chars = _SETTINGS.persona_line_max_chars
    lines: list[str] = []
    for item in rag_context:
        content = item.get("content")
        if not content or item.get("metadata") == "persona_card_header":
            continue
        text = " ".join(str(content).split())
        if len(text) > max_chars:
            text = _cut_at_boundary(text, max_chars) + "…"
        lines.append(text)
        if len(lines) >= _SETTINGS.persona_max_lines:
            break
    return lines or None


def _mentioned_user_ids(message: discord.Message) -> list[str]:
    """最新這則 @ 了誰（去掉 bot 自己）：從原文的 <@id> 抽，Discord 解析好的 mentions 也算。
    給模型看的文字已經把 @ 換成名字，從那裡抽不到。人物卡檢索、名字檢查用這份：用回覆功能時 Discord 自動 @ 的
    被回的人也在 mentions 裡，他在這段對話裡，卡片要有。"""
    bot_id = str(me) if (me := _self_id(message.guild)) is not None else None
    ids = [*_typed_mentions(message), *(str(m.id) for m in (getattr(message, "mentions", None) or []))]
    return [uid for uid in dict.fromkeys(ids) if uid != bot_id]


def _typed_mentions(message: discord.Message) -> list[str]:
    """發話者自己在句子裡打的 @（原文的 <@id>，去掉 bot 自己）。回覆時 Discord 自動 @ 被回的人不在原文裡，不算。

    回憶對象用這份：自動 @ 只表示「回的是他那則」，不表示在講他；算進去的話，回覆某人的圖問一句別的事，
    撈回來的十句舊話全是被回的那個人的。"""
    from llm.persona.persona_card_builder import extract_mentioned_user_ids

    bot_id = str(me) if (me := _self_id(message.guild)) is not None else None
    return [uid for uid in extract_mentioned_user_ids(message.content or "") if uid != bot_id]


async def _build_persona_context(
    message: discord.Message, query: str, participant_ids: list[int], mentioned_ids: Optional[list[str]] = None,
) -> Optional[list[str]]:
    """Phase B：召回在場成員 persona card（intro/impression/auto_personality）。

    走既有 `retrieve_rag_context_sync`（吃純 id、不需 interaction）；sync LlamaIndex 放 executor。
    embedding 走 Lemonade 獨立 port（不卸載插話模型）。per-channel 短 TTL 快取避免每則打 pgvector；
    被 @ 的人不同就另算一份（被 @ 的人一定要拿到卡）。
    best-effort：任何失敗回退到舊快取或 None，不影響插話本體。
    """
    mentioned_ids = list(mentioned_ids or [])
    now = time.monotonic()
    cache_key = (message.channel.id, tuple(mentioned_ids))
    cached = _PERSONA_CACHE.get(cache_key)
    if cached and (now - cached[0]) < _SETTINGS.persona_cache_seconds:
        return cached[1]

    persona_context: Optional[list[str]] = None
    try:
        from llm.persona.member_names import member_names_from_guild, name_map_lines
        from llm.retrievers.context_retriever import retrieve_rag_context_sync

        loop = asyncio.get_running_loop()
        names = member_names_from_guild(message.guild)
        rag_context, _meta = await loop.run_in_executor(
            None,
            functools.partial(
                retrieve_rag_context_sync,
                query,
                message.guild.id if message.guild else None,
                message.author.id,
                participant_ids,
                logger,
                _SETTINGS.persona_top_k,
                # 檢索字串裡的 @ 已經換成名字，被 @ 的人要明說，檢索端才找得到他的卡
                mentioned_user_ids=mentioned_ids,
                member_names=names,
            ),
        )
        persona_context = _rag_to_persona_lines(rag_context)
        # 名字對照：在場的人＋有卡的人，誰還有別的叫法（「一野」就是糯糯）。人物卡最多 3 張、
        # 在場的人常有 6 個以上，只放卡上會漏掉一半
        if message.guild:
            people = [message.author.id, *participant_ids,
                      *(item.get("person_id") for item in rag_context or [])]
            name_map = await loop.run_in_executor(
                None, name_map_lines, message.guild.id, people, names,
            )
            if name_map:
                persona_context = [*(persona_context or []), *name_map]
    except Exception as exc:
        logger.debug("ambient persona 召回失敗：%s", exc)
        return cached[1] if cached else None

    _PERSONA_CACHE[cache_key] = (now, persona_context)
    return persona_context


# ─────────────────────────────────────────────────────────────────────────────
# Phase D（實驗，預設關）：chat 歷史 callback
# 撈「這個頻道」過去語意相關的舊訊息，relevance×importance×recency 三因子 gate 後，
# 當「模糊印象」折進 persona_context。研究依據：Generative Agents 的 recency/importance/
# relevance 檢索 + episodic/semantic 之分（避免精確複述瑣事＝避免 uncanny）。
# importance 不另算，接 raw_message_store 已收集、沒人讀的 reaction salience。
# ─────────────────────────────────────────────────────────────────────────────
def _minmax(values: list[float]) -> list[float]:
    """min-max 正規化到 [0,1]；全相同回 0.5（中性，不讓單因子主導）。"""
    if not values:
        return []
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return [0.5 for _ in values]
    return [(v - lo) / (hi - lo) for v in values]


def _callback_heuristic_salience(text: str) -> float:
    """便宜的 salience 先驗（給沒 reaction 的訊息兜底）→ [0,1]。長度 + 問號 + 連結/實體感。"""
    t = (text or "").strip()
    if not t:
        return 0.0
    score = min(len(t) / 80.0, 1.0) * 0.5
    if "?" in t or "？" in t:
        score += 0.25
    if re.search(r"https?://|@\w|[A-Za-z0-9]{4,}", t):
        score += 0.25
    return min(score, 1.0)


def _callback_age_hours(ts_str: Optional[str], now: datetime) -> Optional[float]:
    """ISO 時間字串 → 距今小時數；解析失敗回 None。"""
    if not ts_str:
        return None
    try:
        return max(0.0, (now - datetime.fromisoformat(ts_str)).total_seconds() / 3600.0)
    except Exception:
        return None


def _format_recalled_ts(ts_str: Optional[str]) -> str:
    """ISO 時間字串 → 台北時區「YYYY-MM-DD HH:MM」（舊發言帶完整日期，讓模型知道多久以前）。"""
    if not ts_str:
        return "?"
    try:
        return datetime.fromisoformat(ts_str).astimezone(APP_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return "?"


def _log_callback_debug(
    *, query, candidates, survivors, reactions, rel, imp, rec, scored, chosen_n, target=None, max_dist=None
) -> None:
    """候選級 debug（gated by callback_debug）：每筆候選的作者/距離/反應/三因子分/最終排序分/過哪關。

    純 log、不影響回傳。調參就看這裡的真實距離 d=：相關的米拉舊話落哪、無關的落哪 → 把地板設中間。
    tag：drop:DIST/QUAL（被距離地板/品質閘刷掉；太短的在 SQL 就擋掉、不會出現）｜CHOSEN（採用）｜RANKOUT（過閘但排序輸、超過 top_k）；
    後綴 ·BF＝backfill 補滿進來的（距離其實超地板，因地板內不足 callback_min_results 才補）。
    a=作者 id 後四碼。mode：target:名字＝B（撈本人原話，地板較寬）｜topic（全作者，地板較嚴）。
    合併分只用來排序、不當門檻；相關性閘＝d ≤ 地板（max_dist），但數量不足 min 時會放寬地板 backfill。
    """
    md = max_dist if max_dist is not None else _SETTINGS.callback_max_distance
    survivor_mids = {c["message_id"] for c in survivors}
    backfill_mids = {c["message_id"] for c in survivors if c.get("_backfill")}  # 補滿進來的（距離超地板）
    detail = {survivors[i]["message_id"]: (rel[i], imp[i], rec[i]) for i in range(len(survivors))}
    score_by_mid = {c["message_id"]: s for s, c in scored}
    chosen = {c["message_id"] for _s, c in scored[: _SETTINGS.callback_top_k]}  # 與主流程一致：排序前 top_k

    rows = []
    for c in candidates:
        mid, d = c.get("message_id"), c.get("distance")
        a = (c.get("author_id") or "")[-4:] or "----"
        snippet = " ".join((c.get("text") or "").split())[:30]
        ds = f"{d:.3f}" if isinstance(d, (int, float)) else "None"
        if mid not in survivor_mids:
            text = (c.get("text") or "").strip()
            tag = "DIST" if (d is None or d > md) else "QUAL"   # 太短的在 SQL 就擋掉了（callback_min_chars），不會到這裡
            rows.append(f"  [drop:{tag}] a={a} d={ds} \"{snippet}\"")
        else:
            relv, impv, recv = detail.get(mid, (0.0, 0.0, 0.0))
            sc = score_by_mid.get(mid, 0.0)
            tag = ("CHOSEN" if mid in chosen else "RANKOUT") + ("·BF" if mid in backfill_mids else "")
            rows.append(
                f"  [{tag}] a={a} d={ds} react={reactions.get(mid, 0)} "
                f"rel={relv:.2f} imp={impv:.2f} rec={recv:.2f} sort={sc:.2f} \"{snippet}\""
            )
    logger.info(
        "ambient callback debug query=%r mode=%s | pool=%d survivors=%d (bf=%d) chosen=%d (floor d<=%.2f, min=%d)\n%s",
        query[:60], (f"target:{target}" if target else "topic"),
        len(candidates), len(survivors), len(backfill_mids), chosen_n, md,
        _SETTINGS.callback_min_results, "\n".join(rows) or "  (無候選)",
    )


async def _resolve_callback_target(message: discord.Message, query: str) -> Optional[str]:
    """從 query 解析「在講誰」→ 唯一 target user_id；保守，模糊就回 None（退回 topic 模式）。

    1) 句子裡打的 @（去掉 bot 自己；回覆時的自動 @ 不算，見 `_typed_mentions`）剛好一個 → 用它（最可靠）。
    2) 否則別名解析（expand_alias_candidates → member_profile_store.find_user_ids_by_alias）
       剛好命中一個 → 用它。名字要以詞的邊界對上（`member_names.names_member`）：句子裡的「一個」不算在叫
       暱稱是「一個月亮」這種的人。
    3) 0 / 多個 / 解析失敗 → None：寧缺勿濫，不硬猜、不撈錯人的話安到別人頭上。
    """
    if message.guild is None:
        return None
    from llm.persona.persona_card_builder import expand_alias_candidates

    # 從原訊息抓 @（給模型看的 query 已把 @ 換成名字，從那裡抓不到）
    uniq_mentions = _typed_mentions(message)
    if len(uniq_mentions) == 1:
        return uniq_mentions[0]
    if uniq_mentions:  # 多個 mention → 模糊，不猜
        return None

    # 整句的候選詞都要看：只取前幾個的話，名字落在句子後段就對不到（候選詞照字碼排序，「一」排第一）
    aliases = expand_alias_candidates(query, limit=None)
    if not aliases:
        return None
    from llm.storage.member_profile_store import get_member_profile_store
    try:
        loop = asyncio.get_running_loop()
        uids = await loop.run_in_executor(
            None,
            functools.partial(
                get_member_profile_store().find_user_ids_by_alias,
                guild_id=message.guild.id, aliases=aliases,
            ),
        )
    except Exception as exc:
        logger.debug("callback target 別名解析失敗：%s", exc)
        return None
    # 自介、印象登記的別名查資料庫；Discord 上的名字（伺服器暱稱、全域名稱）查成員快取
    from llm.persona.member_names import match_members, member_names_from_guild

    uids = list(dict.fromkeys([*uids, *match_members(member_names_from_guild(message.guild), aliases)]))
    return uids[0] if len(uids) == 1 else None


async def _build_chat_callback_context(
    message: discord.Message, query: str
) -> Optional[list[str]]:
    """Phase D：撈本頻道語意相關舊訊息，回「模糊印象」行（或 None）。

    閘：① 絕對距離地板（mode-specific：target 寬、topic 嚴）+ ② 品質閘。撈不到就 None。
    候選池本身已經乾淨一半：`search_chat` 在 SQL 擋掉不到 callback_min_chars 字的、同一人同一句只回一則並帶
    repeat_count（注入行尾標「同一人說過 N 次」，口頭禪對模型是訊號）；這裡的品質閘再擋純表情／貼圖／連結。
    relevance×importance×recency 合併分「只拿來排序」決定撈哪 top_k，不當門檻——這修掉了
    舊版「只撈到一條 → min-max 給 0.5 → 被 min_score 拒」的 bug（常常 callback=0 的元兇）。
    有 target → 撈本人原話（author 過濾）；無 → 全作者話題。預設開（callback_enabled）。
    重模組（search_chat / raw_message_store）在此 lazy import——flag 關時零載入。
    """
    if not _SETTINGS.callback_enabled or not query or message.guild is None:
        return None

    from llm.retrievers.context_retriever import search_chat
    from llm.storage.raw_message_store import get_reaction_salience

    # target 解析：在講某人 → B 模式（撈「目標本人」原話，author_id 過濾）；
    # 解析不出唯一目標 → topic 模式（不分作者，現狀）。impression 層另在 Phase B 提供「集體印象」。
    target_id = await _resolve_callback_target(message, query)
    target_name = None
    if target_id and target_id.isdigit():
        m = message.guild.get_member(int(target_id))
        target_name = m.display_name if m else None
    dbg_target = target_name or (f"…{target_id[-4:]}" if target_id else None)  # debug 顯示用

    now = datetime.now(timezone.utc)
    # ⑤ 排除近窗：只取比 (now - gap) 更舊的（chat metadata timestamp 為 isoformat，+00:00）
    before_ts = (now - timedelta(hours=_SETTINGS.callback_recency_gap_hours)).isoformat()

    try:
        loop = asyncio.get_running_loop()
        candidates = await loop.run_in_executor(
            None,
            functools.partial(
                search_chat,
                question=query,
                limit=_SETTINGS.callback_candidate_pool,
                logger=logger,
                candidate_ids=None,                   # 全庫
                channel_id=str(message.channel.id),   # 收斂本頻道（chat 無 guild_id）
                before_timestamp=before_ts,
                author_id=target_id,                  # 有 target → 只撈本人原話；None → 全作者
                return_meta=True,
                min_chars=_SETTINGS.callback_min_chars,   # SQL 就擋掉太短的，候選池不被反應詞佔掉
                timeout_seconds=_SETTINGS.callback_search_timeout_seconds,   # 磁碟忙時不等到天荒地老：沒有回憶照樣能回
            ),
        )
    except Exception as exc:
        logger.debug("ambient chat callback 檢索失敗：%s", exc)
        return None
    if not candidates:
        if _SETTINGS.callback_debug:
            _log_callback_debug(query=query, candidates=[], survivors=[], reactions={},
                                rel=[], imp=[], rec=[], scored=[], chosen_n=0, target=dbg_target)
        return None

    # ① 絕對相關性地板（mode-specific：target 撈本人原話、低風險 → 放寬）+ ② 品質閘。
    # 這個「絕對距離」是相關性閘；importance/recency 只拿來排序（見下），不用 min-max 合併分當
    # 硬門檻——那會讓「只撈到一條」必被 0.5<門檻 坑掉。
    # 補滿（backfill）：地板內過閘的不足 callback_min_results 時，用「過品質閘但距離超地板」的
    # 最近候選兜底湊數，刻意放寬距離換數量；是否真的引用仍由模型端「不貼切就忽略」把關。
    max_dist = (
        _SETTINGS.callback_target_max_distance if target_id
        else _SETTINGS.callback_max_distance
    )
    survivors: list[dict] = []
    backfill: list[dict] = []   # 過品質閘但距離 > 地板：補滿用（之後按距離近→遠取）
    for c in candidates:
        dist = c.get("distance")
        text = (c.get("text") or "").strip()
        if dist is None:
            continue
        if is_emoji_or_symbol_only(text) or is_link_only(text):
            continue
        (survivors if dist <= max_dist else backfill).append({**c, "text": text})
    if len(survivors) < _SETTINGS.callback_min_results and backfill:
        backfill.sort(key=lambda c: c["distance"])  # 最近的先補
        need = _SETTINGS.callback_min_results - len(survivors)
        for c in backfill[:need]:
            survivors.append({**c, "_backfill": True})
    if not survivors:
        if _SETTINGS.callback_debug:
            _log_callback_debug(query=query, candidates=candidates, survivors=[], reactions={},
                                rel=[], imp=[], rec=[], scored=[], chosen_n=0,
                                target=dbg_target, max_dist=max_dist)
        return None

    # salience：reactions（主，接 raw_message_store）+ heuristic（兜底）
    try:
        reactions = await loop.run_in_executor(
            None,
            functools.partial(get_reaction_salience, [c["message_id"] for c in survivors]),
        )
    except Exception as exc:
        logger.debug("ambient callback salience 讀取失敗：%s", exc)
        reactions = {}

    half_life = max(1.0, _SETTINGS.callback_recency_half_life_hours)
    rel_raw, imp_raw, rec_raw = [], [], []
    for c in survivors:
        rel_raw.append(max(0.0, 1.0 - (c["distance"] / 2.0)))          # cosine 距離→相似度
        react_score = 1.0 - math.exp(-reactions.get(c["message_id"], 0) / 2.0)
        imp_raw.append(0.7 * react_score + 0.3 * _callback_heuristic_salience(c["text"]))
        age_h = _callback_age_hours(c.get("timestamp"), now)
        rec_raw.append(0.5 ** (age_h / half_life) if age_h is not None else 0.0)

    rel, imp, rec = _minmax(rel_raw), _minmax(imp_raw), _minmax(rec_raw)
    wr, wi, wc = (
        _SETTINGS.callback_w_relevance,
        _SETTINGS.callback_w_importance,
        _SETTINGS.callback_w_recency,
    )
    # 合併分只拿來「排序」決定撈哪幾條，不再當 pass/fail 門檻（門檻＝上面的絕對距離）。
    scored = sorted(
        ((wr * rel[i] + wi * imp[i] + wc * rec[i], c) for i, c in enumerate(survivors)),
        key=lambda x: x[0],
        reverse=True,
    )

    # 撈回的舊發言用標準 chat 行格式 `[時間] 作者#XXXX: 內容`——讓模型清楚「誰、何時」說的。
    # 框架說明（依稀印象、別精確複述）改放 <recalled_context> 區塊的固定 header（見 llm_service）。
    lines: list[str] = []
    for _score, c in scored[: _SETTINGS.callback_top_k]:
        # 存進向量庫的是原文，句子裡的 @ 還是 <@id>：先換成名字再截，不然模型只看到一串數字、也可能截在半個 <@ 上
        gist = " ".join(mentions_to_names(c["text"], message.guild).split())[: _SETTINGS.callback_line_max_chars]
        aid = c.get("author_id") or ""
        member = message.guild.get_member(int(aid)) if aid.isdigit() else None
        author = name_with_anchor(member) if member else person_anchor.label("某人", aid)
        repeat = int(c.get("repeat_count") or 1)
        note = f"（同一人說過 {repeat} 次）" if repeat > 1 else ""
        lines.append(f"[{_format_recalled_ts(c.get('timestamp'))}] {author}: {gist}{note}")

    if _SETTINGS.callback_debug:
        _log_callback_debug(query=query, candidates=candidates, survivors=survivors,
                            reactions=reactions, rel=rel, imp=imp, rec=rec, scored=scored,
                            chosen_n=len(lines), target=dbg_target, max_dist=max_dist)
    return lines or None


def _resolve_target_channel_id() -> Optional[int]:
    """讀白名單頻道 id（ChannelConfig 內含 5 分鐘快取，逐則呼叫成本低）。"""
    config = ChannelConfig.load_config(caller="ambient_reply")
    raw = config.get(_SETTINGS.channel_config_key)
    try:
        cid = int(raw)
    except (TypeError, ValueError):
        return None
    if cid <= 0 or cid == ChannelConfig.DEFAULT_ID:
        return None
    return cid


# 一張圖是哪一則訊息帶來的
_TRIGGER = "trigger"    # 觸發這次評估的那則
_REPLIED = "replied"    # 它直接回覆的那則
_CHAIN = "chain"        # 回覆鏈再往前的
_SEEN = "seen"          # 回覆鏈上它自己的話，當時是看了這則才講的
_TAGGED = "tagged"      # 這則打了 @ 的人貼的
_OWN = "own"            # 發話的人緊接在前面連著貼的（先貼圖、下一則才打字）
_WINDOW = "window"      # 聊天紀錄視窗裡被人回覆過的，與聊天紀錄裡的行回覆的、在聊天紀錄之前的


def _new_budget() -> PictureBudget:
    return PictureBudget(pictures=_SETTINGS.image_max_pictures, animated=_SETTINGS.image_max_animated,
                         frames=_SETTINGS.image_max_count, misses=_SETTINGS.image_max_misses)


def _missed_of(source: Optional[PictureSource]) -> str:
    return missed_note(source.missed) if source is not None else ""


def _replied_unseen(replied: PictureSource, pics: list[Picture], thread_map: dict) -> str:
    """被回覆那則不在聊天紀錄裡、貼的圖這次一張都沒附（名額滿了、動圖名額用完）時，接在它後面的說明。

    那則的字在 <reply_to> 裡，不講的話模型以為看過那張圖。在聊天紀錄裡的由圖片清單講「這次沒附」，沒抓到的已經標了
    「沒抓到」，這裡都不重複。"""
    if replied.missed or replied.message.id in {m.id for m in thread_map.values()}:
        return ""
    return "（這則貼的圖這次沒附，你沒看到）" if unseen_pictures([("", replied.message)], pics) else ""


def _picture_list(pics: list[Picture], trigger: discord.Message, thread_map: dict, directed: bool) -> Optional[str]:
    """圖片清單：這次附的每一張是誰、在哪一則貼的，聊天紀錄裡還有哪幾行的圖沒附。沒附圖回 None。

    圖是另外送的，文字裡看不出哪張對哪一行。聊天紀錄常常不只一行標著 `(圖)`，不講清楚模型會把手上的圖當成別行的
    （實例：甲後來貼的哭臉被當成乙回覆的那張，拿去虧乙）。張數照送出去的算：動圖拆成幾幀就佔幾張。
    """
    if not pics:
        return None
    line_of = {m.id: no for no, m in thread_map.items()}
    lines = picture_list(pics, lambda position, pic: _picture_origin(pic, pics, position, trigger, thread_map, line_of,
                                                                      directed))
    unseen = unseen_line(_unseen(pics, thread_map))
    if unseen:
        lines.append(unseen)
    if directed:
        # 這些圖是為了發問的人收的（他貼的、他回覆的、沿著他回覆的那串找到的、他 @ 的人貼的、他在問的）：不能叫模型避開他
        lines.append("講圖裡的東西之前，先對一下那張是誰貼的、誰回覆過它。發問的人問的是哪一張就講哪一張；跟他問的無關的圖，不要拿來回他。")
    else:
        # 自發插話也會收他 @ 的人貼的圖：不列進去的話，模型會照這句避開正是為他收的那張
        lines.append("講圖裡的東西之前，先對一下那張是誰貼的、誰回覆過它：一張圖只拿來回貼它的人、回覆過它、沿著回覆接著講的人，"
                     "或 @ 了貼它的人；接別人的話就不講那張圖裡的東西。")
    return "\n".join(lines)


def _unseen(pics: list[Picture], thread_map: dict) -> list[str]:
    """聊天紀錄裡貼了圖、這次卻沒附的那幾行的編號（`#N`）。"""
    return unseen_pictures(((f"#{no}", m) for no, m in sorted(thread_map.items())), pics)


def _unseen_pictures_note(pics: list[Picture], thread_map: dict) -> str:
    """一張圖都沒附、聊天紀錄裡卻有標 `(圖)` 的行時，接在最新那則後面的說明（見 `chat_line.unseen_note`）。"""
    return "" if pics else unseen_note(_unseen(pics, thread_map))


def _picture_origin(
    pic: Picture, pics: list[Picture], position: int, trigger: discord.Message, thread_map: dict, line_of: dict,
    directed: bool,
) -> str:
    """清單裡一張圖的那一行：在哪一則、誰幾點貼的、是哪一種圖，以及認得出它的線索（誰回覆它、那則寫了什麼）。"""
    source = pic.source
    number = line_of.get(source.id)
    in_latest = directed and source.id == trigger.id
    if in_latest:
        where = "發問的這則"
    elif number:
        where = f"聊天紀錄 #{number}"
    else:
        where = "更早的一則（不在上面的聊天紀錄裡）"

    posted = posted_by(source, APP_TZ, _self_id(trigger.guild))
    frames = len(pic.frames)
    if pic.kind == ATTACHED:
        what = f"{posted} 貼的{moving_note(frames)}"
    elif pic.kind == PREVIEW:
        what = f"{posted} 那則的連結預覽{preview_note(frames)}"
    else:
        what = f"{posted} 那則裡 X 貼文或表情貼圖的圖"

    clues: list[str] = [pic.clue] if pic.clue else []
    replied_by = _replied_by(source.id, thread_map)
    if directed and getattr(getattr(trigger, "reference", None), "message_id", None) == source.id:
        replied_by.append("發問的這則")
    if replied_by and pic.kind == ATTACHED:
        clues.append(f"{'、'.join(replied_by)} 回覆的就是這張")
    found_by = _found_by(pic.role, directed)
    if found_by:
        clues.append(found_by)
    if not number and not in_latest:
        said = said_clue(semantic_message_text(source))
        if said:
            clues.append(said)
    partly = partly_attached(pics, position)
    if partly:
        clues.append(partly)
    return f"{where}，{what}" + (f"（{'；'.join(clues)}）" if clues else "")


def _replied_by(message_id: int, thread_map: dict) -> list[str]:
    """聊天紀錄裡用回覆指到這則的那幾行的編號（`#N`），舊到新。"""
    return [f"#{no}" for no, m in sorted(thread_map.items()) if _reference_id(m) == message_id]


def _found_by(role: str, directed: bool) -> str:
    """這張是怎麼找到的那句線索（回覆鏈、@ 的人、他剛貼的）；其他回空字串。"""
    if role == _CHAIN:
        return "沿著這串回覆往前找到的"
    if role == _TAGGED:
        return f"{'發問的這則' if directed else '最新那則'} @ 了貼的人"
    if role == _OWN:
        return "貼的人接著講的那幾則就在它後面"
    return ""


def _missed_earlier(got: Gathered, trigger: discord.Message, thread_map: dict, directed: bool) -> list[str]:
    """聊天紀錄外那幾則（回覆鏈再往前的、被 @ 的人更早貼的、聊天紀錄裡的行回覆的）有圖沒抓到時，接在最新那則後面的說明，
    一則一句。

    那幾則不在提示詞裡，沒抓到又不講，模型不知道有這張圖，會把手上別的圖當成他問的那張，或自己編。最新那則、被回覆
    那則的沒抓到各自標在後面，聊天紀錄裡的照「這次沒附」講，這裡不重複。
    """
    in_window = {m.id for m in thread_map.values()}
    self_id = _self_id(trigger.guild)
    notes = []
    for source in got.sources:
        if not source.missed or source.role in (_TRIGGER, _REPLIED) or source.message.id in in_window:
            continue
        replied_by = _replied_by(source.message.id, thread_map)
        clues = [clue for clue in (source.clue, _found_by(source.role, directed),
                                   f"聊天紀錄 {'、'.join(replied_by)} 回覆的就是這張" if replied_by else "",
                                   said_clue(semantic_message_text(source.message))) if clue]
        count = "圖" if source.missed == 1 else f" {source.missed} 張圖"
        notes.append(f"（更早的一則（不在上面的聊天紀錄裡），{posted_by(source.message, APP_TZ, self_id)} 貼的{count}"
                     f"沒抓到，你沒看到" + (f"：{'；'.join(clues)}" if clues else "") + "）")
    return notes


async def _media_context(msg: discord.Message) -> tuple[list[str], list[str]]:
    """訊息裡模型原本看不懂的東西 → `(說明行, 圖 base64)`：

    - X 貼文連結（含 bot 轉發的 fixupx）：作者、內文、影片縮圖或圖片。實例：群友回覆 bot 轉發的影片說
      「肛塞？」，模型只看得到網址，回「你怎麼從我發的連結跳到肛塞」——其實是一支花瓶影片。
    - 別的伺服器的表情與貼圖：字典查不到描述，附上圖片。
    只用在最新那則與被回覆的那則；任何失敗都回空的那一份，不擋住回覆。
    """
    content = msg.content or ""
    tweet_notes, tweet_imgs = await expand_tweets(content)
    emoji_notes, emoji_imgs = await external_emoji_context(content, getattr(msg, "stickers", None) or (),
                                                           guild=getattr(msg, "guild", None))
    return tweet_notes + emoji_notes, tweet_imgs + emoji_imgs


def _cached_message(bot, message_id: int) -> Optional[discord.Message]:
    for m in reversed(getattr(bot, "cached_messages", None) or ()):
        if m.id == message_id:
            return m
    return None


def _repost_of(bot, msg: discord.Message) -> Optional[discord.Message]:
    """bot 對這則的自動轉貼（還在訊息快取裡的）。原訊息的預覽被壓掉之後，預覽只剩在轉貼上。"""
    me = getattr(bot, "user", None)
    if me is None:
        return None
    for m in reversed(getattr(bot, "cached_messages", None) or ()):
        ref = getattr(m, "reference", None)
        if (getattr(ref, "message_id", None) == msg.id and getattr(m.author, "id", None) == me.id
                and is_link_repost(m)):
            return m
    return None


def _just_posted(bot, message: discord.Message) -> list[discord.Message]:
    """bot 訊息快取裡，群友在同一個頻道、觸發那則之前 `link_preview_wait_seconds` 秒內貼的訊息。

    先貼連結、一兩秒內再 @ 她時，那則的預覽常常還沒長出來；聊天紀錄是從 Discord 讀的，讀的時候還沒有就一直沒有，
    要在讀之前等快取裡這份（Discord 的更新事件會就地改掉它）。
    """
    since = message.created_at - timedelta(seconds=_SETTINGS.link_preview_wait_seconds)
    return [m for m in getattr(bot, "cached_messages", None) or ()
            if m.channel.id == message.channel.id and not m.author.bot
            and since <= m.created_at < message.created_at]


def _utcnow() -> datetime:
    """現在的時刻（UTC）；測試換成固定的時刻。"""
    return datetime.now(timezone.utc)


def _preview_wait_left(message: discord.Message) -> float:
    """等預覽還能等幾秒：從觸發那則貼出算起最多 `link_preview_wait_seconds`。

    Discord 抓預覽要一兩秒：那則放了一陣子還沒長的（自發插話等過靜默期、排隊等著回的 @）就不會長了，從現在起再等
    只會拖住同頻道排在後面的 @。主機的時鐘比 Discord 慢、那則看起來在未來時，照設定的秒數算。
    """
    limit = _SETTINGS.link_preview_wait_seconds
    age = (_utcnow() - message.created_at).total_seconds()
    return min(limit, max(0.0, limit - age))


async def _referenced_message(bot, msg: discord.Message) -> Optional[discord.Message]:
    """這則用回覆功能指向的那則訊息：被回覆的訊息、自動轉貼的原訊息（轉貼是回覆原訊息送出的）。

    依序看 Discord 一起送來的那份、bot 的訊息快取，都沒有才問一次 API；沒有回覆關係、已刪或抓不到回 None。
    """
    return await referenced_message(msg.channel, getattr(msg, "reference", None),
                                    cached=lambda mid: _cached_message(bot, mid), what="回覆指到的那則", log=logger)


async def _message_by_id(bot, channel, message_id: int) -> Optional[discord.Message]:
    """這個頻道的某一則訊息：先看 bot 的訊息快取，沒有才問一次 API；已刪或抓不到回 None。"""
    return await message_by_id(channel, message_id, cached=lambda mid: _cached_message(bot, mid),
                               what="插話要補的那則", log=logger)


async def _seen_by_bot(bot, said: discord.Message) -> Optional[discord.Message]:
    """它自己的這句話當時是對著哪一則講的（互動紀錄記著觸發訊息）；不是它的插話、查不到、那則已刪回 None。"""
    me = getattr(bot, "user", None)
    if me is None or said.author.id != me.id or is_link_repost(said):
        return None
    trigger_id = await asyncio.to_thread(trigger_message_id, str(said.id))
    if not trigger_id:
        return None
    return await _message_by_id(bot, said.channel, int(trigger_id))


async def _link_preview_context(bot, msg: discord.Message) -> tuple[str, list[RemoteImage]]:
    """這則訊息上的連結 → (接在它文字後面的標記, 預覽上的圖)。圖還沒抓：收不收、抓不到怎麼標由收圖那邊決定。

    - bot 的自動轉貼標「（自動轉貼 原貼者 的連結）」：被回覆的是轉貼時，模型才知道影片是誰貼的、不是它自己分享的。
    - 預覽用 `[預覽：…]`（跟聊天行同一個標記）；原訊息的預覽被壓掉了就拿 bot 轉貼上的。
    - X 的預覽跳過：`_media_context` 另外查 X，內容比預覽完整。
    - 預覽的圖最多看 `link_preview_max_previews` 個預覽，算個數不算張數（會動的幾幀全帶上）；預覽就是那張圖本身的
      算貼的圖，不在這裡。
    """
    note = ""
    if is_link_repost(msg):
        origin = await _referenced_message(bot, msg)
        note = repost_note(name_with_anchor(origin.author) if origin is not None else None)
    source = msg
    if not is_link_repost(msg) and not link_previews(msg, skip_tweets=True):
        source = _repost_of(bot, msg) or msg
    previews = link_previews(source, skip_tweets=True)
    suffix = note + (f" {preview_marker(previews)}" if previews else "")
    return suffix, preview_images(source, limit=_SETTINGS.link_preview_max_previews)


async def _reply_chain(bot, trigger: discord.Message, replied: discord.Message) -> AsyncIterator[PictureSource]:
    """沿回覆鏈往前，一則給一個出處，近的優先；收圖表上輪到它、額度還沒滿才開始，每收完一則執行器就看額度，收滿就不再
    往下要，也就不再往回讀。被回覆那則自己的圖表上前面已經收了，這裡從它開始往前走。

    - 鏈上是它自己的插話：收它當時對著講的那一則的圖（它的插話本身不帶圖）。它回話是用回覆指向模型選的那一句，
      不一定是觸發它的那則，順著回覆走會走到別張圖去；而它不記得上一輪看了什麼，有人追問「你看清楚」時手上得是同一張。
    - 其他訊息：收它自己貼的圖。追問到第二層以後，圖不在觸發那則、也不在它直接回的那則，模型手上沒圖卻不知道
      （會編「看不清楚」）。話題可能早就換了，所以只看觸發前 `reply_chain_image_max_age_seconds` 內的訊息；回覆只會
      指向更早的訊息，碰到一則太舊的就停。層數上限只防一直往回讀（觸發那則回的算第 1 則）。
    只認貼的圖（附件與貼成網址的圖）：X 貼文、連結預覽的圖要另外下載或打外部服務。收過的那則、沒圖的那則由執行器跳過。
    """
    max_age = timedelta(seconds=_SETTINGS.reply_chain_image_max_age_seconds)
    msg: Optional[discord.Message] = replied
    for hop in range(1, _SETTINGS.reply_chain_image_max_hops + 1):
        if hop > 1:
            msg = await _referenced_message(bot, msg)
            if msg is None or trigger.created_at - msg.created_at > max_age:
                return
        seen = await _seen_by_bot(bot, msg)
        if seen is not None:
            said_at = msg.created_at.astimezone(APP_TZ).strftime("%H:%M")
            yield attached_source(seen, _SEEN, clue=f"你 {said_at} 那句就是看了這張講的")
        elif hop > 1:
            yield attached_source(msg, _CHAIN)


def _reference_id(message: discord.Message) -> Optional[int]:
    return getattr(getattr(message, "reference", None), "message_id", None)


def _thread_newest(thread_map: dict) -> list[discord.Message]:
    """聊天紀錄裡的訊息，新的在前（編號照時序舊到新）。"""
    return [m for _no, m in sorted(thread_map.items(), reverse=True)]


def _newest_first(trigger: discord.Message, thread_map: dict) -> list[discord.Message]:
    """這次她看到的訊息，新的在前；觸發那則不在編號裡就放最前面。"""
    messages = _thread_newest(thread_map)
    return messages if any(m.id == trigger.id for m in messages) else [trigger, *messages]


async def _tagged_posts(trigger: discord.Message, newest: list[discord.Message], directed: bool,
                        since: datetime, trace_id: str, so_far: Gathered) -> AsyncIterator[discord.Message]:
    """這則打了 @ 的人（不算 bot、不算發話者自己、不算回覆時 Discord 自動加的）在 `since` 之後貼的，近的優先；
    被點名、或這則在問圖時才收（「@乙 你那張是哪裡」）。只收貼的圖（含貼成網址的圖）：預覽跟聊天紀錄其他圖一樣不收。`newest` 是聊天紀錄，
    新到舊；`so_far` 是收圖表前面收到的。

    @ 了人又在問圖，多半問的就是那個人的圖；他沒用回覆功能，照「被人回覆過」找不到。自發又沒在問圖時 @ 人只是在叫他，
    不收。他的圖常常是一陣子前貼的，聊天紀錄只有最近幾則：聊天紀錄裡和前面收到的（沒抓到也算）都沒有他的圖，才往前
    讀一次（`_before_window`），只找這幾個人的；前面有他的圖時問的多半是那張，再找會收進他別張不相干的。聊天紀錄裡的
    先給：收滿了執行器不再往下要，就不讀 Discord。聊天紀錄裡收到候選就不再收「有人回覆過、他沒參與」的圖（見
    `_discussed`）：「@乙 你看上面那張」而上面那張是別人的時，那張會被乙的圖擠掉；這是取捨：別人的圖混進來比沒附糟。
    往前讀到的不擠：「上面那張」通常指看得到的那張，抓到的話名額內兩張都附。
    """
    me = str(trigger.author.id)
    tagged = [uid for uid in _typed_mentions(trigger) if uid != me]
    if not tagged or not (directed or asks_about_a_picture(trigger.content or "")):
        return
    posts = posts_by(newest, tagged, since=since)
    held = [source.message for source in so_far.sources if source.kind == ATTACHED and source.message is not None]
    # 看有沒有貼圖、不看有沒有講話：他在聊天紀錄裡只講了話的話，圖還是要往前找
    missing = [uid for uid in tagged
               if not posts_by(held, [uid]) and not any(posted_pictures(m) for m in posts_by(posts, [uid]))]
    for post in posts:
        yield post
    if not missing:
        return
    earlier = await _before_window(trigger, newest, since, trace_id)
    if earlier is None:
        return
    found = posts_by(earlier, missing)
    logger.info("ambient 往前找被 @ 的人貼的圖 trace=%s：讀了 %d 則，%d 則是他們貼的圖", trace_id, len(earlier),
                sum(1 for m in found if posted_pictures(m)))
    for post in found:
        yield post


async def _before_window(trigger: discord.Message, newest: list[discord.Message],
                         since: datetime, trace_id: str) -> Optional[list[discord.Message]]:
    """聊天紀錄再往前、`since` 之後的訊息，新到舊；連聊天紀錄算進去最多到觸發那則之前第 `tagged_history_limit` 則。

    只讀一次 Discord。聊天紀錄已經到上限、最舊那則已經超過時限就不讀，回 None。讀不到記一行、也回 None：
    少一張圖照樣回話。
    """
    limit = _SETTINGS.tagged_history_limit - len(newest)
    start = newest[-1] if newest else trigger
    if limit <= 0 or start.created_at < since:
        return None
    earlier: list[discord.Message] = []
    try:
        # 明講新到舊：discord.py 只給 before 又要舊到新時，會從頻道最早的訊息開始讀
        async for msg in trigger.channel.history(limit=limit, before=start, oldest_first=False):
            if msg.created_at < since:
                break
            earlier.append(msg)
    except DISCORD_IO_ERRORS as exc:
        logger.warning("ambient 往前找被 @ 的人貼的圖時讀不到頻道 trace=%s：%s", trace_id, str(exc) or type(exc).__name__)
        return None
    return earlier


def _took_part(person_id: int, picture: discord.Message, trigger: discord.Message, thread_map: dict) -> bool:
    """這個人有沒有參與這張圖的討論：圖是他貼的，或他用回覆接著它講過（回覆它的、再回覆那些回覆的都算）。"""
    if picture.author.id == person_id:
        return True
    thread = {picture.id}
    for _number, m in (*sorted(thread_map.items()), (0, trigger)):   # 回覆只會指向更早的訊息，照時間走一遍就夠
        if _reference_id(m) in thread:
            thread.add(m.id)
            if m.author.id == person_id:
                return True
    return False


def _discussed(trigger: discord.Message, thread_map: dict, got: Gathered, *, asking: bool,
               since: datetime) -> list[discord.Message]:
    """聊天紀錄視窗裡被人回覆過的訊息，近的優先，再接聊天紀錄裡的行回覆的、在聊天紀錄之前的那幾則
    （`_replied_before_window`）；收圖表上排在發話的人剛貼的那組後面，輪到才算。收過的、沒圖的由執行器跳過。

    有人回覆代表大家正在講它；沒人理的圖不收，洗版的圖才不會佔掉名額。自發插話時，被回覆過的圖還要發話的人有參與
    才收（見 `_took_part`）：實例是甲貼圖、乙回覆它，五分鐘後丙自己貼了一張再講兩句，手上卻只有甲那張，
    回丙的話講的是甲那張圖的內容。`asking`（被點名、字面在問圖）：他是專程來問某張圖、手上卻還沒有任何一張他的圖
    （專程問它的人常常沒用回覆功能就問上面那張），這時別人在講的圖也收；前面收到了圖（他這則、他回覆的那則、回覆鏈上的；
    沒抓到不算），或他 @ 的人在聊天紀錄裡、他剛貼的那幾則有圖（沒抓到也算），問的就是那一張，不算。沒抓到也算：再去收
    別人在講的，回答反而可能把別人那張講成他問的那張；沒抓到的那幾行照「這次沒附」講。往前讀到的他 @ 的人的圖（抓到、
    沒抓到都一樣）不擋別人在講的：「上面那張」通常指聊天紀錄裡看得到的那張，往前找到的只是推測；抓到的話名額內兩張
    都附、清單寫明各是誰的、怎麼找到的，比猜錯一張好；沒抓到時別人在講的那張照收，照樣講更早那張沒看到。
    聊天紀錄之前的那幾則排在聊天紀錄裡的後面、`asking` 也不放寬：「上面那張」指的是看得到的那張。
    """
    in_window = {m.id for m in thread_map.values()}

    def found_earlier(role: str, message) -> bool:
        return role == _TAGGED and message.id not in in_window

    pictures = [pic for pic in got.pictures if not found_earlier(pic.role, pic.source)]
    sources = [source for source in got.sources if not found_earlier(source.role, source.message)]
    asking = asking and not pictures and not any(source.role in (_TAGGED, _OWN) for source in sources)
    replied_to = {_reference_id(m) for m in (*thread_map.values(), trigger)}
    in_view = [m for m in _thread_newest(thread_map)
               if m.id in replied_to and (asking or _took_part(trigger.author.id, m, trigger, thread_map))]
    return [*in_view, *_replied_before_window(trigger, thread_map, since)]


def _replied_before_window(trigger: discord.Message, thread_map: dict, since: datetime) -> list[discord.Message]:
    """聊天紀錄裡的行用回覆指到、在聊天紀錄之前的訊息，近的優先；只收 `since` 之後、發話的人有參與的（`_took_part`）。

    實例：幾個人各貼自己的統計卡，一人回覆別人那張講自己，自己那張已經捲出聊天紀錄；手上只有別人那張時，模型把那張的
    數字講成他的。兩張都在手上才比得出各是誰的。要他有參與，理由同 `_discussed`：別人在講的舊圖混進來比沒附糟。
    只看 Discord 跟著回覆一起附上的那則（`reference.resolved`），不另外讀：沒附上的、已刪的（只剩 id）就不收。
    bot 的自動轉貼也是用回覆送的，但不是有人在講那則，不算。
    """
    in_window = {m.id for m in thread_map.values()}
    earlier: dict[int, discord.Message] = {}
    for m in thread_map.values():
        if is_link_repost(m):
            continue
        target = getattr(getattr(m, "reference", None), "resolved", None)
        posted_at = getattr(target, "created_at", None)
        if posted_at is None or posted_at < since or target.id in in_window:
            continue
        if _took_part(trigger.author.id, target, trigger, thread_map):
            earlier[target.id] = target
    return sorted(earlier.values(), key=lambda m: m.created_at, reverse=True)


# per-channel 序列處理狀態：同頻道同時只有一個 ambient 在跑。生成期間進來的訊息不平行觸發，
# 只更新 latest / 標 pending；等這次跑完，再用「最新」對話狀態重新評估要不要插（@ 走 directed 優先答）。
#   debouncing   靜默期等待中（等的人只有一個，其餘訊息只更新狀態）
#   last_msg_mono 最後一則訊息的時刻（靜默期判準）
#   typing_at    {user_id: 最後一次 typing 事件時刻}
#   msg_times    近期訊息時刻（判斷對話節奏快/慢）
#   burst        靜默期累積的訊息（內容閘改看整段，不是只看最後一則）
_PROC_STATE: dict = {}


def _get_proc_state(channel_id: int) -> dict:
    st = _PROC_STATE.get(channel_id)
    if st is None:
        st = {
            "running": False, "pending": False, "latest": None, "directed": None,
            "debouncing": False, "last_msg_mono": 0.0, "typing_at": {},
            "msg_times": deque(maxlen=12), "burst": deque(maxlen=40),
            "followup_armed": False, "last_reply_mono": 0.0, "followup_chain": 0,
        }
        _PROC_STATE[channel_id] = st
    return st


def _is_followup_to_bot(state: dict, message: discord.Message) -> bool:
    """這則是不是在接它剛講的話 → 視為半 directed，允許馬上接下去。

    沒有這個機制的話是「講完就跑」：除非被 @，否則不管別人怎麼回它都要等下一個冷卻週期。

    三道判準（缺一不可）：
      ① `followup_armed`——只認它發言後的**第一則**真人訊息，用完即熄。
      ② window 內——`followup_window_seconds`。
      ③ **發話者就是它剛才回的那個人**。這條最關鍵：少了它，「它插完話、群裡繼續聊自己的」
         也會被當成「有人在接我」，實測 15 次插話裡 9 次是這樣來的。被它 reply 錨定的人接著
         講，才真的是一來一回。
    reply/@ 機器人走既有 directed 路徑，不經過這裡。防自循環：同一串上限 followup_max_chain。
    """
    if not _SETTINGS.followup_enabled or not state.get("followup_armed"):
        return False
    state["followup_armed"] = False  # 只給一次機會
    last = state.get("last_reply_mono") or 0.0
    if last <= 0 or (time.monotonic() - last) > _SETTINGS.followup_window_seconds:
        return False
    target = state.get("last_anchor_author_id")
    if target is None or message.author.id != target:
        return False  # 不是它剛才在對話的那個人 → 只是群裡在聊別的
    return state.get("followup_chain", 0) < _SETTINGS.followup_max_chain


def note_typing(channel_id: int, user_id: int) -> None:
    """記下「某人正在這個頻道打字」（discord_bot.on_typing 呼叫）。零 I/O，只寫 dict。

    只追白名單頻道，避免全伺服器每個頻道都佔記憶體。Discord 沒有「停止打字」事件，
    靠 typing_grace_seconds 自然過期。
    """
    if not _SETTINGS.enabled:
        return
    target = _resolve_target_channel_id()
    if target is None or channel_id != target:
        return
    state = _get_proc_state(channel_id)
    now = time.monotonic()
    typing_at = state["typing_at"]
    typing_at[user_id] = now
    if len(typing_at) > 8:  # 順手清過期（人數少，成本可忽略）
        cutoff = now - _SETTINGS.typing_grace_seconds
        for uid in [u for u, t in typing_at.items() if t < cutoff]:
            typing_at.pop(uid, None)


def _someone_typing(state: dict, now: float) -> bool:
    """頻道裡還有人在打字嗎（最後一次 typing 事件在 grace 秒內）。"""
    return any(
        now - t < _SETTINGS.typing_grace_seconds
        for t in (state.get("typing_at") or {}).values()
    )


def _is_hot_conversation(state: dict) -> bool:
    """對話是不是正熱：最近幾則擠在 `hot_window_seconds` 內。"""
    times = state.get("msg_times") or ()
    n = _SETTINGS.hot_min_messages
    if len(times) < n:
        return False
    recent = list(times)[-n:]
    return (recent[-1] - recent[0]) < _SETTINGS.hot_window_seconds


async def _wait_for_quiet(state: dict) -> None:
    """靜默期：依對話節奏切換等法（不搶話）。

    **慢節奏**：等到「距最後一則夠久（`quiet_seconds`）」**且**「沒人在打字」才返回——
    打字不是講話，有人正在打一段長的可能要 20~30 秒，純時間 debounce 會切在半途。
    typing 是加分訊號，收不到（手機/貼圖/第三方 client）就退化成純時間靜默期。

    **熱聊**：只等 `hot_quiet_seconds`，而且**忽略 typing**。熱聊時永遠等不到靜默（一直有人
    在講、在打字），用慢節奏那套只會被 `max_wait` 硬拖、而那時對話又前進了一段；何況熱聊
    插話本來就不需要空檔，真人也是直接接話。留一個很短的間隔只是避免切在某人連發的中間。

    directed（被 @/reply）不等；等待期間被 @ 也立刻打斷。
    """
    if state.get("directed") is not None:
        if _SETTINGS.quiet_directed_seconds > 0:
            await asyncio.sleep(_SETTINGS.quiet_directed_seconds)
        return
    started = time.monotonic()
    while True:
        now = time.monotonic()
        if state.get("directed") is not None:
            return  # 等待中被 @ → 立刻處理
        if now - started >= _SETTINGS.quiet_max_wait_seconds:
            return  # 總上限：一直有人打字也不能無限等
        idle = now - state.get("last_msg_mono", 0.0)
        if _is_hot_conversation(state):
            if idle >= _SETTINGS.hot_quiet_seconds:
                return
        elif idle >= _SETTINGS.quiet_seconds and not _someone_typing(state, now):
            return
        await asyncio.sleep(0.5)


#: 暫停中記過 log 了沒：同一段暫停只記一次，恢復時記一次
_pause_noted = False


def _paused() -> bool:
    """暫停中（`switches.ambient_paused`）：這次不叫模型。進入暫停與恢復時各記一行 log。"""
    global _pause_noted
    paused = switches.ambient_paused()
    if paused != _pause_noted:
        _pause_noted = paused
        logger.info("插話暫停中（開關 ambient_reply_mode 是 off）：被點名、自發都不叫模型" if paused
                    else "插話恢復（開關 ambient_reply_mode 是 on）")
    return paused


async def maybe_ambient_reply(bot, message: discord.Message) -> None:
    """on_message 背景進入點：硬過濾 + 記憶沉澱 + per-channel 序列協調。整段包 try 防炸 event loop。"""
    try:
        # ── 零成本硬性過濾（連協調都不用進）──
        if not _SETTINGS.enabled:
            return
        if message.author.bot or message.guild is None:
            return  # 不回 bot/自己、不處理 DM
        ambient_model = _get_llm().resolve_ambient_model()
        if not ambient_model:
            return  # 未設定 ambient_model → 整個功能靜默
        target_channel_id = _resolve_target_channel_id()
        if target_channel_id is None or message.channel.id != target_channel_id:
            return  # 非白名單頻道

        # 記憶沉澱：每則（非指令、有內容）都收進緩衝（不受序列協調影響）
        stripped = (message.content or "").strip()
        if stripped and not _is_command_like(stripped):
            enqueue_for_memory(message)
        if _paused():
            return

        # ── per-channel 序列協調（以下到設旗標之間無 await → 原子）──
        state = _get_proc_state(message.channel.id)
        state["latest"] = message
        _now_mono = time.monotonic()
        state["last_msg_mono"] = _now_mono
        state["msg_times"].append(_now_mono)    # 對話節奏（快/慢）→ 決定靜默期怎麼等
        state["burst"].append(message)          # 內容閘改看整段 burst
        state["typing_at"].pop(message.author.id, None)  # 送出了 → 清掉他的打字戳記
        if _is_directed(bot, message):
            # 被點名也算「它發言後的第一則真人訊息」，接話判定的機會用掉——否則對方用回覆罵完、
            # 下一句跟別人聊，會被當成在接它的話，被罵的那次插話反而記成「有人接」（10-06 實際發生）。
            state["followup_armed"] = False
            state["directed"] = message
            state["directed_kind"] = "directed"
            # 用回覆功能回它的話，是最直接的「話被接下去了」，鉤子學習少了這些正標籤會低估約三成。
            # 模型判定成辱罵會翻回 FALSE；沒判到的（生成逾時、排隊時被下一則蓋掉、辱罵開關關著）就留著，量很少。
            # 回的不是插話（轉發、/askai）標不到，不必重試。
            replied_mid = _replied_bot_message_id(bot, message)
            if replied_mid:
                spawn(asyncio.to_thread(mark_got_reply, replied_mid,
                                        attempts=4 if is_tracked_reply(replied_mid) else 1),
                      name="插話互動標記")
        elif _is_followup_to_bot(state, message):   # 它剛回的那個人接話了
            state["directed"] = message
            state["directed_kind"] = "followup"
            state["followup_chain"] = state.get("followup_chain", 0) + 1
            # 「話被接下去了」＝鉤子學習的正標籤（比 reaction 準：reaction 負向樣本只有個位數）。
            # create_task 不 await → 不破壞這段的原子性。
            last_mid = state.get("last_reply_message_id")
            if last_mid:
                spawn(asyncio.to_thread(mark_got_reply, last_mid), name="插話互動標記")
            if _SETTINGS.debug_log:
                logger.info(
                    "ambient 接續 channel=%s：有人接了它的話（chain=%d）",
                    message.channel.id, state["followup_chain"],
                )
        if state["running"] or state["debouncing"]:
            state["pending"] = True   # 已有處理器在跑/在等 → 只記新動靜，由它回來重評估
            if _SETTINGS.debug_log:
                logger.info("ambient 吸收 channel=%s：處理器忙，待這輪跑完用最新狀態重評估", message.channel.id)
            return
        state["debouncing"] = True
    except Exception as exc:
        logger.warning("ambient 入口例外：%s", exc, exc_info=True)
        return

    # 靜默期 + 處理迴圈包在同一個 try/finally：兩個旗標**一定**要被清乾淨。
    # 分成兩段 try 會埋地雷——靜默期若收到 CancelledError（BaseException，不被
    # `except Exception` 攔），內層 finally 會把 running 設成 True，然後例外繼續往外拋、
    # 迴圈那段的 finally 永遠不執行 → running 永久卡住，該頻道插話從此靜音且無聲無息。
    try:
        # ── 靜默期：等對話停一下再開跑（不搶話 + 讓擷取到的脈絡完整）──
        # 例外也要往下走：寧可用當下狀態評估一次，也不要白白放掉這一輪。
        try:
            await _wait_for_quiet(state)
        except Exception as exc:
            logger.warning("ambient 靜默期例外 channel=%s：%s", message.channel.id, exc)
        finally:
            # 兩個旗標之間無 await → 不留空隙給其他 task 插進來搶
            state["debouncing"] = False
            state["running"] = True

        # ── 序列處理迴圈（同頻道唯一）：跑完一輪後若有新動靜/待答的 @ 就用最新狀態再跑一輪 ──
        passes = 0
        while True:
            state["pending"] = False
            directed_msg = state["directed"]
            if directed_msg is not None:
                state["directed"] = None
                # followup（有人接它的話）借用 directed 的「優先答 + reply 回去」路徑，
                # 但**不是**被 @——它仍要過讓位/降溫/每小時上限，見 _run_one_ambient_pass。
                current_followup = state.pop("directed_kind", "directed") == "followup"
                current, current_directed = directed_msg, True   # @ 優先答
            else:
                current, current_directed, current_followup = state["latest"], False, False
            if current is None:
                break
            burst = list(state["burst"])
            state["burst"].clear()
            try:
                # 不外包 watchdog：生成逾時改由 generate_reply 的 timeout 控（只算「鎖內生成」、
                # 不含「等鎖排隊」）→ 排在 /askai 後面時不會被誤砍。其餘 await（抓歷史 / 召回 /
                # 送出）各自有 http/API 逾時，不會無限卡。
                await _run_one_ambient_pass(
                    bot, current, ambient_model, current_directed, burst,
                    followup=current_followup,
                )
            except Exception as exc:
                logger.warning("ambient pass 例外 channel=%s：%s", message.channel.id, exc, exc_info=True)
            # passes 只計「自發」輪次——max_passes_per_burst 是節制自發重評估用的額度，
            # 被 @／接續是必答的，不該被它吃掉。（`max_passes_per_burst` 降成 1 之後這件事會變
            # 致命：生成那 ~120 秒內進來的 @ 會在跑完當下直接被 break 掉，要等下一則訊息
            # 才處理；沒有下一則就永遠不回。）
            if not current_directed:
                passes += 1
            # 還有待答的 @／接續 → 一定要處理完再走。directed 每取用一次就清空，只有新的
            # @ 才會再設 → 不會空轉；followup 另有 followup_max_chain 把關。
            if state["directed"] is not None:
                continue
            # 沒有新動靜 → 收手；自發輪次達上限也收手（避免超活躍頻道空燒模型）
            if not state["pending"] or passes >= _SETTINGS.max_passes_per_burst:
                break
    finally:
        state["running"] = False
        state["debouncing"] = False


def _log_skip(channel_id: int, reason: str) -> None:
    """記一則被跳過的原因（gated by debug_log）；幫忙 debug『為什麼沒插話』。"""
    if _SETTINGS.debug_log:
        logger.info("ambient 跳過 channel=%s：%s", channel_id, reason)


# 對「插話本身」的不滿訊號——抓到就收手（自發插話）。只收高把握、明顯針對插話的字眼，
# 寧可偶爾誤收（多安靜一下沒差），也別漏掉群友已經喊停的情況。
_CHIME_BACKOFF_WORDS = (
    "尬聊", "閉嘴", "別吵", "話太多", "沒人問你", "你很煩", "吵死", "又是你", "別一直",
)


def _has_chime_backoff_signal(message: discord.Message, chat_context: Optional[list]) -> bool:
    """近期對話是否出現對『插話本身』的不滿 → 自發插話該收手。掃觸發訊息 + 近期 chat_history。"""
    blob = message.content or ""
    if chat_context:
        # 連結預覽是網頁上的標題，不是群友說的話：影片標題裡有「閉嘴」不代表有人嫌它吵
        blob += " " + strip_preview_markers(" ".join(chat_context))
    return any(w in blob for w in _CHIME_BACKOFF_WORDS)


# style_refs（v2）：避免同一句「好回答」連續幾則都被當靈感 → 跳針。記最近注入過的 reply，下次優先避開。
_RECENT_STYLE_REFS: "deque[str]" = deque(maxlen=40)
_RECENT_STYLE_SET: set[str] = set()


def _remember_style_ref(reply_text: str) -> None:
    if not reply_text or reply_text in _RECENT_STYLE_SET:
        return
    if len(_RECENT_STYLE_REFS) == _RECENT_STYLE_REFS.maxlen:
        _RECENT_STYLE_SET.discard(_RECENT_STYLE_REFS[0])  # 即將被擠出的最舊一筆
    _RECENT_STYLE_REFS.append(reply_text)
    _RECENT_STYLE_SET.add(reply_text)


async def _build_style_refs(situation: str) -> Optional[list]:
    """召回「與當下情境語意相近、且被群裡按過讚」的舊插話，抽樣成 <style_refs> 靈感行。

    純風格參考（學味道、別照抄）；shadow 模式（style_refs_enabled=False）只記 log、不注入。
    best-effort：任何失敗都回 None，不影響插話主流程。
    """
    if not situation or not situation.strip():
        return None
    try:
        rows = await asyncio.to_thread(
            fetch_similar_positive,
            situation,
            k=_SETTINGS.style_refs_top_k,
            max_distance=_SETTINGS.style_refs_max_distance,
            min_positive=_SETTINGS.style_refs_min_positive,
        )
    except Exception as exc:
        logger.debug("style_refs 召回失敗：%s", exc)
        return None
    if not rows:
        if _SETTINGS.style_refs_debug:
            logger.info("ambient style_refs：無相近的高讚舊回覆（情境=%r）", situation[:40])
        return None

    # 先避開最近注入過的（壓跳針）；都用過了就退回全部，再抽樣 → 每次選到的不同、有變化
    fresh = [r for r in rows if r["reply_text"] not in _RECENT_STYLE_SET]
    pool = fresh or rows
    n = min(_SETTINGS.style_refs_inject_count, len(pool))
    picked = random.sample(pool, n) if n > 0 else []

    if _SETTINGS.style_refs_debug:
        logger.info(
            "ambient style_refs 召回=%d 抽樣=%d enabled=%s | %s",
            len(rows), len(picked), _SETTINGS.style_refs_enabled,
            " ‖ ".join(
                f"d={p['distance']:.2f}讚{p['positive_reactions']}「{p['reply_text'][:30]}」"
                for p in picked
            ),
        )
    if not _SETTINGS.style_refs_enabled or not picked:
        return None  # shadow：只看 log、不真的注入

    lines: list = []
    for p in picked:
        sit = " ".join((p.get("trigger_text") or p.get("context_snippet") or "").split())[:60]
        rep = " ".join((p.get("reply_text") or "").split())
        lines.append(f"・當時情境「{sit}」→ 你回了:「{rep}」")
        _remember_style_ref(p["reply_text"])
    return lines


async def _build_style_lines(message: discord.Message, participant_ids: list[int]) -> Optional[list]:
    """這次的語氣參考句（句庫）。壞掉就當這次沒有參考句，不影響插話。"""
    people = [*participant_ids, *_mentioned_user_ids(message)]
    try:
        return await ambient_style_lines.pick(
            names=functools.partial(ambient_search.name_parts_for, message.guild, people))
    except Exception as exc:  # 邊界：一次插話的輸入準備；參考句壞掉不該擋住開口
        logger.warning("語氣參考句失敗，這次不帶：%s: %s", type(exc).__name__, exc)
        return None


async def _record_ambient_interaction(
    *, message: discord.Message, directed: bool, stripped: str, has_image: bool,
    chat_context: Optional[list], reply: str, sent_msg, trace_id: str,
    explore_sample: bool = False, followup: bool = False,
) -> None:
    """把這次插話寫進 ai_interactions（best-effort；sync DB → to_thread 不阻塞 loop）。

    三種來源在 DB 裡分開記：`directed`（被 @/reply）／`followup`（接續）／兩者皆 F（自發）——
    接續在 code 裡借用 directed 路徑，不獨立記一欄的話 DB 就分不出來。
    explore_sample＝這筆是 ε-greedy 探索放行的（鉤子分數沒過但硬放行），訓練時要分層。
    自發與接續會把 `got_reply` 初始化成 FALSE＝納入「有沒有人接」的觀測；被 @ 的不納入
    （對方本來就在跟它講話）。純自發才會進鉤子的 k-NN 統計，見 fetch_reply_rate_stats。
    """
    db_directed = directed and not followup
    try:
        if stripped:
            trigger_kind = "text"
        elif has_image:
            trigger_kind = "image"
        else:
            trigger_kind = "mention"
        # 它實際在回的那段對話：取 chat_history 末幾行（自發時末行已含觸發那句）
        snippet = "\n".join(chat_context[-8:]) if chat_context else None
        await asyncio.to_thread(
            record_interaction,
            guild_id=str(message.guild.id) if message.guild else "",
            channel_id=str(message.channel.id),
            directed=db_directed,
            trigger_kind=trigger_kind,
            trigger_author_id=str(message.author.id),
            trigger_message_id=str(message.id),
            trigger_text=stripped or None,
            context_snippet=snippet,
            reply_text=reply,
            reply_message_id=str(sent_msg.id) if sent_msg is not None else None,
            trace_id=trace_id,
            explore_sample=explore_sample,
            followup=followup,
            observe_reply=not db_directed,
        )
    except Exception as exc:
        logger.debug("ambient 互動紀錄寫入略過 trace=%s：%s", trace_id, exc)


# 選行的編號：`#N`，偶爾多一對方括號 `[#N]`
_LINE_CHOICE = r"(?:#(\d{1,3})|\[#(\d{1,3})\])"
_LINE_CHOICE_RE = re.compile(rf"^{_LINE_CHOICE}[ \t]*\r?\n?")
# 開頭不是編號時，只認前幾個非空行裡「整行只有 `#N`」的那一行：句中的 `#1`、更後面的行多半是正文
_LINE_CHOICE_ALONE_RE = re.compile(_LINE_CHOICE)
_LINE_CHOICE_SEARCH_LINES = 3


def _choice_number(m: re.Match) -> int:
    return int(m.group(1) or m.group(2))


def _split_line_choice(text: str) -> tuple[Optional[int], str, str]:
    """同 `_parse_line_choice`，多回編號前面被丟掉的那段旁白：(編號或 None, 旁白, 其餘內容)。"""
    m = _LINE_CHOICE_RE.match(text)
    if m:
        return (_choice_number(m), "", text[m.end():].strip())
    offset = 0
    seen = 0
    for line in text.splitlines(keepends=True):
        if line.strip():
            seen += 1
            if seen > _LINE_CHOICE_SEARCH_LINES:
                break
            alone = _LINE_CHOICE_ALONE_RE.fullmatch(line.strip())
            if alone:
                return (_choice_number(alone), text[:offset].strip(), text[offset + len(line):].strip())
        offset += len(line)
    return (None, "", text)


def _parse_line_choice(text: str) -> tuple[Optional[int], str]:
    """從模型輸出剝出開頭的 `#N`（它宣告要接的那一則），回 (編號或 None, 其餘內容)。

    容錯 `#12`、`#12\\n內容`、`#12 內容` 三種寫法，編號多一對方括號（`[#12]`）也一樣；開頭不是編號、但前 3 個非空行
    裡有一行整行只有 `#N`（例：「掛在最新那則：\\n\\n#15\\n內容」）時照那行當選行，那行之前的字全部丟掉：
    那是模型交代它要接哪則的旁白，貼出去就是把格式說明講給群友聽。沒給編號就回 (None, 原文)——
    模型偶爾會忘記格式，不該因此丟棄整則回覆，退回舊的裸送行為即可。
    """
    choice, _preamble, rest = _split_line_choice(text)
    return (choice, rest)


# 沉默哨符的寬鬆比對：方括號、全形方括號、圓括號裡同一行 40 字內有 pass 這個字就算，大小寫不拘。
# 漏判一次就是把標記當成回覆送進頻道（[Pass]、[I PASS] 都貼出去過）；前後緊接英文字母的（bypass、passive）不算，
# 緊接中文的照算（[先pass]）。
_PASS_SENTINEL_RE = re.compile(
    r"[\[\［(](?=[^\[\]［］()\n]{0,40}[\]\］)])[^\[\]［］()\n]*?(?<![a-z])pass(?![a-z])[^\[\]［］()\n]*[\]\］)]",
    re.IGNORECASE)
# 思考裡只認括號裡就只有 pass 的記號：否定與條件是在記號外面找的，寬鬆版會把「(not pass)」整段吞成記號
_THOUGHT_PASS_MARK_RE = re.compile(r"[\[\［(]\s*pass\s*[\]\］)]", re.IGNORECASE)


def _is_silence(reply: str, sentinel: str) -> bool:
    """模型是否表示「這則不開口」。"""
    if not reply:
        return True
    if sentinel.lower() in reply.lower() or _PASS_SENTINEL_RE.search(reply):
        return True
    # 連括號都忘了打的裸寫法（整則就只有這個字才算，避免誤殺「我這局先 pass」）
    return reply.strip().strip("。．.!！?？ ").lower() == "pass"


#: 思考最後一個 [PASS] 之後不超過這麼多字，才算想好的結論是不開口：想完的多半停在記號上（「Output: [PASS]」）或再補一兩句
#: 理由；想過不開口、後來改成要講的，後面都接著打草稿、檢查用字，離結尾上千字
_THOUGHT_PASS_TAIL_CHARS = 300
#: 記號那一句往前看這麼多字找否定與條件
_THOUGHT_PASS_LOOKBACK = 40
#: 句子的邊界；箭頭與破折號也算：「no hook → [PASS]」「…就別接 — [PASS]」前面是理由，裡面的 no、別不是在否定 [PASS]
_THOUGHT_CLAUSE_END = re.compile(r"[.!?。！？;；\n—–]|→|->|⇒")
#: 記號同一句裡出現就不算結論：否定、條件、二選一（「not [PASS]」「instead of [PASS]」「否則 [PASS]」「[PASS] or reply」）
_THOUGHT_PASS_HEDGE = re.compile(
    r"\b(?:not|no|never|cannot|instead\s+of|rather\s+than|without|if|unless|otherwise|else|whether|or|avoid)\b|n't\b"
    r"|不要|不用|不必|別|别|而不是|而非|與其|如果|若是|否則|要不然|或",
    re.IGNORECASE)
#: 記號後面出現就是又改了主意（「[PASS]. Wait, actually…」）
_THOUGHT_CHANGED_MIND = re.compile(r"\b(?:wait|actually|but|however|reconsider|instead|hmm)\b|等等|不過|但是|其實|改成|改口",
                                   re.IGNORECASE)


def _thought_settles_on_pass(thought: str) -> bool:
    """這次回應的思考，最後想好的是不是不開口（[PASS]）。

    模型偶爾在思考裡想好不開口，輸出卻寫了一句話（照抄規則的「[I'll follow these instructions.]」、或想到一半的草稿），
    只看輸出就會貼進群裡。判斷刻意保守，只認想完的結論：最後一個記號（`_THOUGHT_PASS_MARK_RE`）要離結尾
    `_THOUGHT_PASS_TAIL_CHARS` 字內、那一句不是問句、同一句裡沒有否定或條件、記號後面沒有改主意的字。"""
    marks = list(_THOUGHT_PASS_MARK_RE.finditer(thought or ""))
    if not marks:
        return False
    mark = marks[-1]
    after = thought[mark.end():]
    if len(after.strip()) > _THOUGHT_PASS_TAIL_CHARS or _THOUGHT_CHANGED_MIND.search(after):
        return False
    before = _THOUGHT_CLAUSE_END.split(thought[max(0, mark.start() - _THOUGHT_PASS_LOOKBACK):mark.start()])[-1]
    end = _THOUGHT_CLAUSE_END.search(after)
    rest = after[:end.start()] if end else after
    if end is not None and end.group() in "?？":
        return False
    return not (_THOUGHT_PASS_HEDGE.search(before) or _THOUGHT_PASS_HEDGE.search(rest))


def _message_text(message: discord.Message) -> str:
    """最新這則訊息給模型看的文字：貼圖、自訂表情、@ 都轉成看得懂的字。

    不能直接用 `message.content`：Discord 貼圖不在 content 裡，只回貼圖的訊息會變成空字串，
    被 @／reply 時模型就以為「被點名卻沒說話」（6/22 起 16 次只回貼圖，都被回「怎麼突然點我名」這類話）。
    貼圖描述來自既有的 `sticker_cache`（啟動時預載「名稱｜描述」），`semantic_message_text` 會帶出來；
    自訂表情留著 `<:name:id>` 原始代碼，拿去當檢索詞會召回一堆內容只有 `<@數字>` 的舊訊息。
    別的伺服器的表情會留名稱（`:名稱:`）；本伺服器還沒填描述的表情會被整段拿掉，至少留個標記讓模型知道對方回了東西。
    「有沒有可聊的內容」的閘（`_passes_content_gate`）刻意仍看原文——純貼圖不該讓它自己插話。
    """
    text = semantic_message_text(message).strip()
    if not text and (message.content or "").strip():
        return "(一個表情符號)"
    return text


def _passes_content_gate(msg: discord.Message) -> bool:
    """單則有沒有「可聊的內容」：非指令、非空、非純連結、非純表情、長度在區間內。有附件的圖直接放行；貼成網址的圖
    不算：多半是 GIF 面板與收藏的反應 GIF，跟純貼圖一樣不該讓它自己插話。"""
    stripped = (msg.content or "").strip()
    if _is_command_like(stripped):
        return False
    if vision_attachments(msg):
        return True  # 有附件的圖，圖就是內容
    if not stripped or is_link_only(stripped):
        return False
    if is_emoji_or_symbol_only(stripped):
        return False
    return _SETTINGS.min_chars <= len(stripped) <= _SETTINGS.max_chars


@dataclass
class _Gate:
    """閘門放行後往下帶的狀態：這頻道的節流計數器、記仇名單（整張與只要 id 的集合）。"""
    tracker: dict
    grudges: dict
    cold_ids: set


@dataclass
class _Inputs:
    """交給模型的所有材料；`_gather_inputs` 組好，生成與送出只讀不改。"""
    trace_id: str
    system_prompt: str
    prompt_text: str
    chat_context: Optional[list]
    thread_map: dict
    hook: Optional[HookDecision]
    image_payload: Optional[list]
    # 圖片清單（每張圖是誰、在哪一則貼的）；沒附圖是 None
    image_note: Optional[str]
    replied_msg: Optional[discord.Message]
    replied_to_from: Optional[str]
    replied_to_text: Optional[str]
    asker_for_bundle: Optional[str]
    bot_display_name: Optional[str]
    persona_context: Optional[list]
    recalled_context: Optional[list]
    style_refs: Optional[list]
    grudge: object
    # style_refs 的開頭說明：語氣參考句來自句庫時才有，None＝撈被讚過的舊插話那段說明
    style_note: Optional[str] = None
    # 這次插話給模型的查詢工具（開關關、額度用完就 None）與今天的日期
    search_tools: Optional[object] = None
    today: str = ""
    # 被點名時：這個頻道最近群友自己刪掉的訊息與前後文（有人問才講）
    deleted_messages: Optional[list] = None
    knowledge: Optional[list] = None          # 夜間資料庫：觸發那則、它回覆的、之前兩則碰到的詞的可信解釋
    # 觸發那則之後補抓的訊息（含前面那行說明）；送給模型時接在 chat_context 後面
    later_lines: Optional[list] = None
    # 只給 debug 摘要用的計數
    persona_count: int = 0
    memory_count: int = 0


#: 夜間資料庫的條目除了觸發那則與它回覆的那則，再往前比對幾則（她自己的不算）
_KNOWLEDGE_EARLIER = 2


def _knowledge_scans(message: discord.Message, text: str, replied: Optional[discord.Message],
                     earlier: list[discord.Message]) -> list:
    """要比對夜間資料庫的幾段，照順序：觸發那則、它回覆的那則、它之前 `_KNOWLEDGE_EARLIER` 則（`earlier` 是讀到的聊天紀錄，
    新的在前；她自己的不算，回覆的那則已經比過就不再比）。都是手上已經有的訊息，不為了這個再讀 Discord。觸發那則另附
    Discord 原文：`text` 裡 @ 已經換成名字與尾碼、表情換成描述，在問哪個詞要照原文認。"""
    ak = ambient_knowledge
    scans = [ak.Scan(ak.FROM_TRIGGER, f"觸發那則 {message.id}", text, message.content)]
    seen = {message.id}
    if replied is not None:
        scans.append(ak.Scan(ak.FROM_REPLIED, f"回覆的那則 {replied.id}", semantic_message_text(replied)))
        seen.add(replied.id)
    self_id = _self_id(message.guild)
    before = [m for m in earlier if m.id != message.id and m.author.id != self_id][:_KNOWLEDGE_EARLIER]
    scans += [ak.Scan(ak.FROM_EARLIER, f"前 {i} 則 {m.id}", semantic_message_text(m))
              for i, m in enumerate(before, start=1) if m.id not in seen]
    return scans


async def _knowledge_for(message: discord.Message, text: str, replied: Optional[discord.Message],
                         earlier: list[discord.Message]) -> Optional[list[str]]:
    """觸發那則、它回覆的那則、之前幾則碰到夜間資料庫的詞：回可信解釋的幾行（開關關著、沒碰到回 None）。比哪幾則見
    `_knowledge_scans`；同一個詞只帶一次、排序與總字數在 `ambient_knowledge`。群友的名字不算詞。"""
    from llm.persona.member_names import member_names_from_guild, name_parts
    try:
        parts = name_parts(name for names in member_names_from_guild(message.guild).values() for name in names)
        return await ambient_knowledge.knowledge_lines(_knowledge_scans(message, text, replied, list(earlier)),
                                                       now=datetime.now(APP_TZ), member_parts=parts, feature="插話")
    except Exception as exc:  # 邊界：資料庫的事不擋插話
        logger.warning("ambient 夜間資料庫比對失敗：%s", exc)
        return None


async def _run_one_ambient_pass(
    bot, message: discord.Message, ambient_model: str, directed: bool,
    burst: Optional[list] = None, followup: bool = False,
) -> None:
    """單一插話評估：閘門（內容/冷卻/讓位/記仇）→ 蒐集脈絡（降溫、鉤子、圖、被回覆、召回）
    → 生成與判讀 → 送出 → 記帳。每段各一個函式，任一段回 None 就是這次不開口。

    message 已通過入口硬過濾（功能開、非 bot、白名單頻道、ambient_model 有設）；
    directed 由入口判好傳入。記憶沉澱也已在入口做過。
    burst＝靜默期累積的整段訊息（內容閘看它，不是只看最後一則）。

    三種來源，閘門不同：
      - 自發（directed=False）：全部閘門
      - 被 @/reply（directed=True, followup=False）：使用者主動找它 → 只走 must-reply
      - 接續（directed=True, followup=True）：借用「優先答 + reply 回去」路徑，但它畢竟是
        自己起的頭，仍要過**讓位、降溫硬閘、每小時上限**——否則會繞過防 model swap
        ping-pong 的保護，也會在群裡已經喊停時還一路接下去。不吃冷卻（來回對話本該連貫）。
    """
    stripped = _message_text(message)
    has_image = bool(posted_pictures(message))

    gate = await _pass_gates(bot, message, directed, followup, burst)
    if gate is None:
        return
    inputs = await _gather_inputs(bot, message, directed, followup, gate, stripped, has_image, ambient_model)
    if inputs is None:
        return
    outcome, line_choice, reply = await _generate(inputs, ambient_model, directed, followup=followup)
    # 夜間資料庫的候選：這次查過、而且在她看到的訊息裡原樣出現的詞（不管最後有沒有開口：查了就代表群裡在講）
    ambient_knowledge.collect_lookups(ambient_search.looked_up(getattr(inputs.search_tools, "records", None)),
                                      _newest_first(message, inputs.thread_map), guild=message.guild)
    if outcome == "insult":
        await _react_to_insult(bot, message, directed, followup, inputs)
        return
    if outcome != "reply":
        return
    # 送出與記進插話紀錄的都是換過字形、拿掉照抄的「名字#尾碼」（只留名字）的：參考句與日記從紀錄裡挑，
    # 留簡體、留錨點都會被學回去；錨點是給她認人的，貼出去群友看不懂
    reply = strip_reply_anchors(model_text(reply, feature="ambient"), message.guild)
    # 用到 Claude 網搜的回答要附來源：只加在送出的那則，插話紀錄留原句（參考句從紀錄裡挑）
    sources = fallback_sources(getattr(inputs.search_tools, "web_calls", None))
    footer = f"-# {source_note(sources)}" if sources else None
    if not directed:
        # 在送出之前截：插話紀錄（參考句從那裡挑）與掛錯人檢查都只看貼出去的那段
        reply = _spontaneous_first_part(reply, footer, inputs.trace_id)
    sent = await _deliver(message, directed, inputs, gate, line_choice, reply, footer=footer)
    if sent is None:
        return
    parts, anchor = sent
    _bookkeep(message, directed, followup, gate.tracker, inputs, line_choice, anchor, parts)
    await _record_ambient_interaction(
        message=message, directed=directed, stripped=stripped, has_image=has_image,
        chat_context=inputs.chat_context, reply=reply, sent_msg=parts[0], trace_id=inputs.trace_id,
        explore_sample=bool(inputs.hook is not None and inputs.hook.explore),
        followup=followup,
    )


def _roll_hour(tracker: dict, now: float) -> None:
    """每小時額度是滾動一小時的窗口：過了一小時就從頭數。"""
    if now - tracker["hour_start"] >= 3600:
        tracker["hour_start"] = now
        tracker["hour_count"] = 0


async def _pass_gates(bot, message, directed: bool, followup: bool, burst: Optional[list]) -> Optional[_Gate]:
    """零成本的閘門：暫停、內容、冷卻、每小時上限、讓位、記仇。擋下就記 log（方便查「為什麼沒插話」）回 None。"""
    cid = message.channel.id
    if _paused():
        return None   # 暫停前就排進來的那輪
    tracker = _get_tracker(bot, cid)
    if not directed:
        # 內容閘看「整段 burst」：靜默期會把一串訊息合併成一次評估，若只看最後一則，
        # 剛好收尾是貼圖或「笑死」就會把整段有料的對話一起刷掉。任一則有料就放行。
        candidates = burst or [message]
        if not any(_passes_content_gate(m) for m in candidates):
            _log_skip(cid, f"整段 burst（{len(candidates)} 則）都沒有可聊的內容")
            return None
        now = time.monotonic()
        if now - tracker["last_ts"] < _SETTINGS.cooldown_seconds:
            remain = _SETTINGS.cooldown_seconds - (now - tracker["last_ts"])
            _log_skip(cid, f"冷卻中（剩 {remain:.0f}s）")
            return None
        _roll_hour(tracker, now)
        if tracker["hour_count"] >= _SETTINGS.hourly_cap:
            _log_skip(cid, f"已達每小時上限（{_SETTINGS.hourly_cap}）")
            return None
        # foreground（/askai、功能一）正在用模型或剛用過 → 讓位，避免換模型 ping-pong
        if stream_busy() or foreground_recently_active(_SETTINGS.askai_grace_seconds):
            _log_skip(cid, "前景活躍/串流忙，讓位")
            return None
    elif followup:
        # 接續是它自己起的頭，不是使用者主動要的 → 不能拿 must-reply 的免死金牌繞過
        # 讓位與每小時上限（降溫硬閘在 chat_context 取得後一起判）。不吃冷卻。
        if stream_busy() or foreground_recently_active(_SETTINGS.askai_grace_seconds):
            _log_skip(cid, "前景活躍/串流忙，讓位（接續）")
            return None
        _roll_hour(tracker, time.monotonic())
        if tracker["hour_count"] >= _SETTINGS.hourly_cap:
            _log_skip(cid, f"已達每小時上限（{_SETTINGS.hourly_cap}），接續收手")
            return None

    # 最近點名罵過它的人（記仇中）：不主動接他的話——這裡擋「最新一則是他的」，生成後再擋「模型選了
    # 他的那一則來接」。他點名照回，但帶著心情（疊進 system prompt）。見 ambient_insult。
    grudges = await ambient_insult.grudges(message.guild.id)
    cold_ids = set(grudges)
    if (not directed or followup) and message.author.id in cold_ids:
        _log_skip(cid, f"最新一則是最近罵過它的人（{_SETTINGS.insult_cold_days} 天內），不主動接")
        return None
    return _Gate(tracker=tracker, grudges=grudges, cold_ids=cold_ids)


#: 判斷「有沒有人在問被刪的訊息」時，往回看幾行聊天：問的人常常沒有 @ 她，是下一個人才叫她
_DELETED_ASK_LINES = 5


def _chat_search_here(message: discord.Message) -> ChatSearchTools:
    """只查這個頻道的聊天紀錄搜尋。插話是在公開頻道回話，全庫搜回來的東西會帶出別的頻道的名稱與原文，所以鎖在這一個。"""
    from llm.persona.member_names import member_names_from_guild
    from llm.storage.raw_message_store import pending_deleted_ids

    channel = message.channel
    return ChatSearchTools(
        member_names=member_names_from_guild(message.guild),
        channel_names={channel.id: getattr(channel, "name", None) or "這個頻道"},
        self_id=_self_id(message.guild),
        fixed_channel_id=channel.id, instructions="",
        settings=AskAIChatSearchSettings(phrase_min_chars=ambient_search.chat_phrase_min_chars()),
        pending_deleted=pending_deleted_ids,
    )


async def _prepare_search_tools(message: discord.Message, stripped: str, participant_ids: list[int], trace_id: str):
    """這次插話要不要給查詢工具（開關、額度在 ambient_search 判）；名字檢查用的名單、聊天紀錄搜尋都是第一次要用時才去拿。"""
    # 名單要含被 @ 的人：他近期沒發言就不在參與者裡，但他的自介、印象暱稱會隨人物卡進 prompt、最容易被拿去查
    people = [*participant_ids, *_mentioned_user_ids(message)]
    return await ambient_search.prepare(
        stripped or "", now=lambda: datetime.now(APP_TZ),
        names=functools.partial(ambient_search.name_parts_for, message.guild, people),
        trace_id=trace_id,
        chat=functools.partial(_chat_search_here, message),
    )


async def _gather_inputs(
    bot, message: discord.Message, directed: bool, followup: bool, gate: _Gate,
    stripped: str, has_image: bool, ambient_model: str,
) -> Optional[_Inputs]:
    """把要給模型看的材料全部備齊；途中的降溫硬閘、鉤子閘、「沒東西可接」擋下就回 None。"""
    cid = message.channel.id
    # 帶 #XXXX 錨點（與 chat_history 裡 bot 自己的行同一個寫法）→ 讓模型能精準認出 chat_history 裡哪幾行是自己講的
    bot_display_name = bot_anchor(message.guild, bot)
    # 讓琇紫知道「當下是誰在跟它講話」——帶發話者顯示名稱 + #XXXX 錨點（跟 chat_history、
    # persona card 對齊，多人也分得清）。guardrails 已說明 #XXXX 是內部碼、不可對外講出。
    asker_display_name = name_with_anchor(message.author)

    # 被 @ 時最新那則、或它前面剛貼的訊息常常還沒長出預覽：先等再讀聊天紀錄，從 Discord 讀回來的那份之後不會再變
    # （貼成網址的圖也要等預覽長出來才認得）。bot 已經轉貼的不等：原訊息的預覽會被壓掉
    await await_link_previews([message, *_just_posted(bot, message)], seconds=_preview_wait_left(message),
                              reposted=lambda m: _repost_of(bot, m) is not None)
    thread_map: dict = {}
    chat_context, participant_ids = await _fetch_recent(message, thread_map)

    # 降溫硬閘：自發插話時，若近期對話出現對「插話本身」的不滿（尬聊/閉嘴/話太多…），直接收手，
    # 不勞動模型。沿用 chat_history 滑動視窗——抱怨滾出視窗後自然恢復，不需額外狀態。
    # （被 @/reply 的 directed 不受影響：對方主動找它仍照常回。）
    # （接續也要判：群裡已經喊停時，不該因為「有人接了它的話」就一路聊下去。）
    if (not directed or followup) and _has_chime_backoff_signal(message, chat_context):
        _log_skip(cid, "偵測到降溫訊號（尬聊/叫停）→ 收手")
        return None

    # 鉤子閘：值不值得花那 ~120s 去想。零成本結構演算法 + 少量 regex + k-NN，不動 LLM。
    # 位置在這裡＝已有完整脈絡可算特徵，但還沒付出生成代價。開不開口最終仍由模型 [PASS] 決定，
    # 所以門檻可以寬鬆；ε-greedy 探索比例會無視分數放行，避免鉤子偏好自我強化。
    hook = None
    if not directed:
        recent_msgs = [m for _no, m in sorted(thread_map.items()) if not m.author.bot]
        recent_msgs.append(message)  # thread_map 是 before=message，觸發訊息本身要補上
        hook = await evaluate_hook(recent_msgs, situation=stripped)
        if not hook.passed:
            reason = hook.veto or f"p={hook.prob:.2f}<{_SETTINGS.hook_threshold}"
            _log_skip(cid, f"鉤子閘未過（{reason}）")
            return None

    system_prompt = _load_ambient_prompt(ambient_model)
    grudge = gate.grudges.get(message.author.id) if (directed and not followup) else None
    if grudge is not None:
        # 記仇中的人點名：照回，但帶著心情（怎麼回寫在插話 prompt 的「被 @ 或被回覆時」）
        system_prompt = f"{system_prompt}\n\n{ambient_insult.mood_note(grudge, datetime.now(timezone.utc))}"
    trace_id = f"amb-{cid}-{int(time.time() * 1000)}"

    # 看圖（插話模型本身支援 vision，不必換模型）：照收圖表的順序收進同一份額度，每張都記著是哪一則帶來的。
    # 分兩次收：先只收最新那則貼的圖，沒字又沒圖就不往下做；後面那張表接著收，收過的照樣跳過
    got = Gathered(_new_budget())
    own = attached_source(message, _TRIGGER)
    await gather_pictures(got, [own])
    if not stripped and not got.pictures and not directed:
        return None  # 圖沒抓成功又沒文字 → 沒東西可接

    # 被回覆訊息（Discord 原生 reply）：把指涉對象明確帶進 prompt，避免「他/這個」無錨點亂答。
    # directed（@/reply 機器人）與自發插話都適用；best-effort，抓不到就略過。
    replied_to_from: Optional[str] = None
    replied_to_text: Optional[str] = None
    replied_msg = await _referenced_message(bot, message)
    replied_att: Optional[PictureSource] = None
    replied_preview: Optional[PictureSource] = None
    if replied_msg is not None:
        replied_att = attached_source(replied_msg, _REPLIED)
        rtext = semantic_message_text(replied_msg)
        if not rtext and posted_pictures(replied_msg):
            rtext = "(一張圖)"
        if rtext:
            if len(rtext) > 200:
                rtext = rtext[:200] + "…"
            # 連結預覽、自動轉貼的標記接在截斷之後：網址再長也不能把影片內容截掉
            reply_link_note, reply_previews = await _link_preview_context(bot, replied_msg)
            replied_preview = PictureSource(replied_msg, _REPLIED, PREVIEW, remote=reply_previews)
            # 是她自己那句就標「(你自己)」：跟聊天紀錄裡她自己那幾行同一個標記，不然要自己對尾碼才知道是在回她
            replied_to_from = speaker_label(replied_msg.author, _self_id(message.guild))
            replied_to_text = rtext + reply_link_note
            misread = await _misread_note(message, replied_msg, thread_map) if directed else ""
            if misread:
                replied_to_text += "\n" + misread

    # 模型原本看不懂的東西：X 貼文連結、別的伺服器的表情與貼圖（見 `_media_context`）
    reply_notes, reply_imgs = await _media_context(replied_msg) if replied_msg is not None else ([], [])
    latest_notes, latest_imgs = await _media_context(message)
    # 最新那則的連結預覽（開頭已經等過它長出來）
    latest_link_note, latest_previews = await _link_preview_context(bot, message)
    latest_preview = PictureSource(message, _TRIGGER, PREVIEW, remote=latest_previews)
    # 先收最新那則的（貼的圖已經收了），再收被回覆那則的；同一則裡群友自己貼的圖先、貼文表情與預覽上的圖後。
    # 還有名額再補跟這則有關的圖：沿回覆鏈往前，再來是他 @ 的人貼的（聊天紀錄裡、前面都沒有就往前讀一次）、
    # 發話的人剛貼的、聊天紀錄裡被人回覆過的、聊天紀錄裡的行回覆的舊圖。是哪一則的圖由圖片清單講。回覆鏈、他 @ 的人貼的、
    # 他剛貼的、舊圖只看時限內的：話題可能早就換了
    since = message.created_at - timedelta(seconds=_SETTINGS.reply_chain_image_max_age_seconds)
    newest = _thread_newest(thread_map)
    # 等完才長出來的貼成網址的圖：前面沒收到就在這裡收（收過的照同一個鍵跳過）
    own_late = attached_source(message, _TRIGGER)
    await gather_pictures(got, [
        own_late,
        PictureSource(message, _TRIGGER, EMBEDDED, ready=latest_imgs),
        latest_preview,
        replied_att,
        PictureSource(replied_msg, _REPLIED, EMBEDDED, ready=reply_imgs) if replied_msg is not None else None,
        replied_preview,
        PictureGroup(_CHAIN, lambda _so_far: _reply_chain(bot, message, replied_msg)) if replied_msg is not None else None,
        # 可能要讀 Discord：輪到才叫，聊天紀錄裡的收完還有名額才讀
        PictureGroup(_TAGGED, lambda so_far: _tagged_posts(message, newest, directed, since, trace_id, so_far)),
        # 先貼圖、下一則才打字的人，圖在這裡：他沒用回覆功能，照「被人回覆過」找不到，手上就只有別人的圖。
        # 照原貼者認人：bot 替他轉的連結不算有人插話
        PictureGroup(_OWN, own_run(newest, message.author.id, since=since)),
        # 被點名、字面在問圖、前面沒收到圖、他 @ 的人在聊天紀錄裡與他剛貼的也都沒有圖：他問的多半是聊天紀錄裡別人正在講的那張
        # （見 `_discussed`）。聊天紀錄裡的行回覆的、已經捲出去的圖接在後面
        PictureGroup(_WINDOW, lambda so_far: _discussed(
            message, thread_map, so_far, asking=directed and asks_about_a_picture(message.content or ""), since=since)),
    ])
    pics = got.pictures

    # 圖沒抓到要講：模型手上沒有圖卻不知道，會自己編看不到的理由
    if own.missed + own_late.missed:
        latest_notes = [*latest_notes, missed_note(own.missed + own_late.missed)]
    latest_link_note += missed_note(latest_preview.missed)
    if replied_to_text is not None:
        replied_to_text += _missed_of(replied_preview) + _missed_of(replied_att)
        if replied_att is not None:
            replied_to_text += _replied_unseen(replied_att, pics, thread_map)
        if reply_notes:
            replied_to_text = replied_to_text + "\n" + "\n".join(reply_notes)
    latest_notes = [*latest_notes, *_missed_earlier(got, message, thread_map, directed)]
    unseen_note = _unseen_pictures_note(pics, thread_map)
    if unseen_note:
        latest_notes = [*latest_notes, unseen_note]
    if pics:
        logger.info("ambient 附圖 trace=%s：%s", trace_id, picture_log(pics, APP_TZ))
    image_payload: Optional[list[str]] = picture_frames(pics) or None

    prompt_text, chat_context, asker_for_bundle = _frame_latest(
        message, directed, stripped, any(pic.source.id == message.id and pic.kind == ATTACHED for pic in pics),
        latest_notes, chat_context, thread_map, asker_display_name, latest_link_note,
    )
    # 補抓的另外放、送給模型時才接在聊天紀錄後面：互動紀錄的情境、被刪訊息的「有沒有人問」都要看觸發那則和它前面
    later_lines = await _fetch_after(message, thread_map, directed)
    trigger_no = next((no for no, msg in thread_map.items() if msg is message), None)
    if later_lines and not directed and trigger_no is not None:
        # 「最新一則是群友彼此在講話」：她自己剛講的話接在後面之後，最新一則變成她的，要指明觸發的是哪一號
        prompt_text += f"\n（觸發這一輪的是 #{trigger_no} 那則；它後面標 (你自己) 的幾行是你剛講的。）"

    # 認得人——召回在場成員 persona card（best-effort；用真正的觸發文字當檢索 query）
    retrieval_query = stripped or "(圖片或無文字)"
    persona_cards = await _build_persona_context(message, retrieval_query, participant_ids, _mentioned_user_ids(message))
    # 發話者的 trusted 偏好事實（best-effort）
    memory_lines = await recall_lines(message.guild.id, message.author.id, name=asker_display_name)
    # 招牌梗：在場成員的 trusted 標籤（衰減+三道閘；spicy 在 dark-launch 期間不召回）
    tag_lines = await recall_signature_tags(message.guild.id, participant_ids, message.guild)
    # 本頻道歷史 callback（實驗，預設關；三因子 gate 後的模糊印象）→ 獨立 <recalled_context>
    callback_lines = await _build_chat_callback_context(message, stripped)
    # 語氣參考：開關開著用句庫；否則撈「被群裡按過讚、語意相近」的舊插話當靈感（學味道別照抄；shadow 可關）
    use_style_lines = ambient_style_lines.enabled()
    style_ref_lines = (await _build_style_lines(message, participant_ids) if use_style_lines
                       else await _build_style_refs(stripped))
    persona_context = (
        (persona_cards or []) + (memory_lines or []) + (tag_lines or [])
    ) or None
    search_tools = await _prepare_search_tools(message, stripped, participant_ids, trace_id)
    # 被刪的訊息只在被點名、而且有人問到的時候帶（最新那句、它回覆的那句、最近幾行聊天裡有沒有問）：
    # 沒人問就不必給，自發插話也不該主動翻出來
    deleted_messages = (await deleted_and_edited.deleted_context(
        message.guild, message.channel, tz=APP_TZ,
        asked=[stripped, replied_to_text, *(chat_context or [])[-_DELETED_ASK_LINES:]],
    ) if directed else None)
    # 夜間資料庫：比觸發那則、它回覆的那則、之前兩則的本文（不比名字）；碰到群友名字的詞不算。`newest` 是觸發那則
    # 之前的聊天紀錄（補抓的與觸發那則本身是之後才加進 thread_map 的）
    knowledge = await _knowledge_for(message, stripped, replied_msg, newest)

    return _Inputs(
        trace_id=trace_id, system_prompt=system_prompt, prompt_text=prompt_text,
        chat_context=chat_context, thread_map=thread_map, hook=hook, image_payload=image_payload,
        image_note=_picture_list(pics, message, thread_map, directed),
        replied_msg=replied_msg, replied_to_from=replied_to_from, replied_to_text=replied_to_text,
        asker_for_bundle=asker_for_bundle, bot_display_name=bot_display_name,
        search_tools=search_tools, today=today_label(datetime.now(APP_TZ)),
        persona_context=persona_context, recalled_context=callback_lines, style_refs=style_ref_lines,
        style_note=ambient_style_lines.NOTE if use_style_lines else None, deleted_messages=deleted_messages,
        knowledge=knowledge,
        grudge=grudge, persona_count=len(persona_cards or []), memory_count=len(memory_lines or []),
        later_lines=later_lines or None,
    )


def _frame_latest(
    message, directed: bool, stripped: str, posted_picture: bool, latest_notes: list,
    chat_context: Optional[list], thread_map: dict, asker_display_name: str, link_note: str = "",
) -> tuple[str, Optional[list], Optional[str]]:
    """「最新訊息」怎麼包：被點名與自發分開。回 (prompt_text, chat_context, asker_for_bundle)。

    posted_picture：最新這則自己貼的圖有沒有送到模型手上。附的圖也可能是別則的（被回覆的、聊天紀錄裡的），
    那種不能說成「對方貼了一張圖」。

    被 @/reply：對方真的在跟你說話 → 維持 <latest_user_message from=發話者>。
    自發插話：把觸發訊息併進「你旁觀到的對話」，latest 換成中性自我提示、且不帶 from——
    否則結構上會把「別人對別人說的話」（尤其含「你」）誤讀成在問機器人本人（→ 答非所問/尬聊）。
    """
    if directed:
        if stripped:
            prompt_text = stripped + link_note
        elif posted_picture:
            prompt_text = "(對方貼了一張圖)"
        else:
            prompt_text = "(對方只 @ 了我，沒有文字)"
        if latest_notes:
            prompt_text = prompt_text + "\n" + "\n".join(latest_notes)
        return prompt_text, chat_context, asker_display_name

    # 觸發訊息附在脈絡末尾時也要給編號並登記進 thread_map——否則模型想接「最新這一則」
    # 卻指不到它（reply 錨定就落空）。編號接續 _fetch_recent 已用掉的最大號。
    next_no = (max(thread_map) if thread_map else 0) + 1
    if stripped or posted_picture:
        # 觸發訊息本體不截斷（time_only 不帶日期，與近期視窗一致）；compact=False 保留原貌。
        # 只有圖的那一行跟聊天紀錄其他行同一個標記 `(圖)`：圖片清單與插話規則都是照這個標記講的
        self_id = _self_id(getattr(message, "guild", None))
        chat_context = (chat_context or []) + [
            # 預覽由 link_note 給（原訊息的預覽被壓掉時，那份是從轉貼拿的），這裡不再自己讀。
            # 回覆標記跟聊天紀錄其他行一樣：沒有它，她看不出最新這則在回誰、句子裡的「你」指誰
            format_chat_line(message, APP_TZ, time_only=True, compact=False, prefix=f"#{next_no} ", previews=[],
                             note=link_note + "".join(f" {n}" for n in latest_notes),
                             suffix=reply_suffix(message, thread_map, self_id))
        ]
        thread_map[next_no] = message
    prompt_text = (
        "（以上是你在群裡旁觀到的最新對話。最新一則是群友彼此在講話、不一定是對你說的——"
        "先判斷適不適合插話；要插就接整段對話裡的具體一點，否則只輸出 [PASS]。）"
    )
    return prompt_text, chat_context, None


#: `_judge` 判成不送的原因 → log 那一行的說法。沒有原因的 pass 是她自己寫了 [PASS]，不記
_QUIET_REASONS = {
    "tool_text": "回答夾著工具呼叫的原文，整則不送",
    "truncated": "回答被長度上限切斷，整則不送",
    "redraft": "回答寫了兩版（改稿過程一起寫出來），整則不送",
    "insult_mention": "回答夾著 [INSULT] 標記，整則不送",
    "thought": "思考的結論是不開口、回答卻寫了話，整則不送",
    "bracket_only": "回答整則只是一個括號標記，整則不送",
}

#: 整則一行、被一對方括號包住：是標記或後設的話（[System: …]、[I'll follow these instructions.]），不是要講的話。
#: 整行全形圓括號是動作描述（「（輕笑）」），不算
_BRACKET_ONLY_RE = re.compile(r"[\[［][^\[\]［］\n]*[\]］]")


def _judge(raw_reply: str, reply: str, thought: str, *, error_kind: Optional[str], directed: bool,
           followup: bool) -> tuple[str, str]:
    """這輪的輸出算什麼：回 (outcome, 不送的原因)；outcome ∈ reply／pass／insult／error:<kind>，原因是 `_QUIET_REASONS`
    的鍵、沒有是空字串。`raw_reply` 是原樣輸出、`reply` 是剝掉行號的那段話、`thought` 是寫出這則回答的那次回應的思考。
    重播工具（`scripts.replay_ambient_rounds`）也照這份判。

    自發與接續時，思考的結論是不開口（`_thought_settles_on_pass`），就當成 [PASS]：兩種都是她自己起的頭，不開口本來就
    可以。被 @／reply 不套用：規則要她一定回，思考想著不開口、輸出照規則回了，回出去才對。不套用的思考還有兩種，都是
    沒想完、結尾不是結論：關掉思考重答的那次沒有思考（`collect_reasoning` 收空字串），被切掉的那段已經交給重答照著寫；
    被思考預算切掉的（`thought_cut_by_budget`），預算那句已經叫她照想到的寫，輸出寫什麼就是她的決定。"""
    if error_kind:
        return f"error:{error_kind}", ""
    if has_tool_call_text(raw_reply):
        # 工具呼叫漏成文字：不能貼進群裡（`generate_reply` 在工具輪之後也會擋，這裡擋沒帶工具的那幾次）
        return "pass", "tool_text"
    if raw_reply.endswith(TRUNCATED_NOTE):
        return "pass", "truncated"   # 關掉思考重答後仍被上限切斷：半句話與那行註記都不能貼進群裡
    if has_redraft(reply):
        return "pass", "redraft"     # 草稿、更正過程連第二版一起寫出來：被點名也一樣，那段字不能貼進群裡
    if _is_silence(reply, _SETTINGS.silence_sentinel):
        return "pass", ""
    if ambient_insult.is_marker(reply):
        return "insult", ""
    if ambient_insult.mentions_marker(reply):
        return "pass", "insult_mention"   # 標記夾在文字裡：拿不定主意 → 不送、不按表情、不記仇
    if (not directed or followup) and not thought_cut_by_budget(thought) and _thought_settles_on_pass(thought):
        return "pass", "thought"
    if _BRACKET_ONLY_RE.fullmatch(reply.strip()):
        # 排在 [INSULT] 之後：那個標記要照舊判成被罵；排在思考之後：兩條都中時記思考那條。被點名也不送，那段字不能貼進群裡
        return "pass", "bracket_only"
    return "reply", ""


async def _generate(
    inputs: _Inputs, ambient_model: str, directed: bool, *, followup: bool = False,
) -> tuple[str, Optional[int], str]:
    """叫模型，判讀它說了什麼（`_judge`）。回 (outcome, 它宣告要接的行號, 要講的話)；
    outcome ∈ reply／pass／insult／error:<kind>，prompt 與原樣輸出一律寫進 debug 檔。"""
    hook = inputs.hook
    # debug 摘要（discord_bot.log）：一眼看出各層 context 各抓到幾筆 + 有沒有圖 + 有沒有接到被回覆訊息
    tools = inputs.search_tools
    logger.info(
        "ambient 生成 trace=%s directed=%s model=%s | chat=%d persona=%d memory=%d "
        "callback=%d style=%d signals=%d img=%d reply_to=%d mood=%d search=%s tools=%d deleted=%d",
        inputs.trace_id, directed, ambient_model,
        len(inputs.chat_context or []), inputs.persona_count, inputs.memory_count,
        len(inputs.recalled_context or []), len(inputs.style_refs or []),
        len(hook.signals) if hook is not None else 0,
        len(inputs.image_payload or []), 1 if inputs.replied_to_text else 0, 1 if inputs.grudge is not None else 0,
        getattr(tools, "mode", "off"), len(tools.tools) if tools is not None else 0,
        len(inputs.deleted_messages or []),
    )
    with collect_reasoning() as thoughts:
        result = await _call_model(inputs, ambient_model, directed)

    # 模型第一行宣告「我在接第幾則」→ 剝出來當 reply 錨點，其餘才是要講的話
    raw_reply = (result.reply or "").strip()
    line_choice, preamble, reply = _split_line_choice(raw_reply)
    if preamble:
        # 編號前面夾了旁白：已經丟掉，記下來看模型多常這樣寫
        logger.info("ambient 選行編號不在開頭，丟掉前面的字 trace=%s #%s：%r",
                    inputs.trace_id, line_choice, preamble[:80])
    thought = thoughts[-1] if thoughts else ""
    outcome, quiet = _judge(raw_reply, reply, thought, error_kind=result.error_kind, directed=directed,
                            followup=followup)
    if quiet:
        logger.info("ambient %s trace=%s：%r", _QUIET_REASONS[quiet], inputs.trace_id, reply[:80])
    if thought_cut_by_budget(thought):
        # 開了預算之後看正式插話多常被切
        logger.info("ambient 思考被預算切掉 trace=%s 思考 %d 字，照輸出判讀：%s", inputs.trace_id, len(thought), outcome)

    # 把完整 prompt（含三層 context）寫進 ambient_prompt.txt，reply/pass/error 都記，方便 debug
    # （reply 記模型原樣輸出＝含 `#N`，才看得出它到底選了哪一條線、選得對不對；思考內容看得出它把誰當成誰）
    # 自發輪撞到上限不重答時，寫到一半的回答也記：看得出她是在打草稿還是在繞圈
    written = getattr(result, "error_detail", None) if result.error_kind == "length" and not directed else None
    _write_ambient_debug(
        trace_id=inputs.trace_id, prompt_record_log=result.prompt_record_log, outcome=outcome,
        reply=f"{raw_reply}\n---- 寫到一半被切的回答 ----\n{written}" if written else raw_reply, reasoning=thoughts,
    )
    if result.error_kind == "length" and not directed:
        logger.info("ambient 自發插話撞到輸出上限 %d，這輪略過、不重答 trace=%s 思考 %d 字（全文在 ambient_prompt.txt）",
                    _SETTINGS.spontaneous_max_tokens, inputs.trace_id, len(thought))
    elif result.error_kind:
        logger.info("ambient 生成失敗 kind=%s trace=%s，略過", result.error_kind, inputs.trace_id)
    _note_generation(result.error_kind, getattr(result, "error_detail", None), ambient_model)
    return outcome, line_choice, reply


#: 群主通知的種類與 key（狀態面板「AI 插話」那一項）
ALERT_KIND = "ambient"
_FAILURE_KEY = "generate"
#: `not_running` 回的暫停原因：狀態面板認這句標黃（暫停是臨時的，忘了開回來被 @ 也不回）
PAUSED = "插話暫停中（switches.json 的 ambient_reply_mode 是 off）"
#: 不算進「連續失敗」的結果：逾時是太慢、撞長度上限是想太久，都不是請求送不成
_SLOW_KINDS = frozenset({"timeout", "length"})
#: 警報裡照失敗的種類補的一句：去哪裡看原因
_FAILURE_HINTS = {
    "http_error": "後端回了錯誤碼，多半是送出的設定跟現在的模型對不上（設定檔或模型換過之後）；錯誤原文在 log 的「LLM 回應失敗」那行。",
    "connection": "連不上模型後端，先看狀態面板「模型後端」那一項。",
}
_OTHER_HINT = "每一輪的原因在 log 的「ambient 生成失敗」那幾行。"
#: 記「最近一次失敗是幾秒前」用的時鐘（測試換掉）
_clock = time.monotonic
#: 連續幾輪生成失敗（成功一次歸零）、最近一次的原因與時刻；只在 event loop 上讀寫
_failure_streak = 0
_last_failure: Optional[tuple[str, float]] = None


def _failure_reason(kind: str, detail: Optional[str]) -> str:
    return f"{kind} {detail}" if detail else kind


def _note_generation(error_kind: Optional[str], detail: Optional[str], model: str) -> None:
    """記這一輪生成成不成功：連續失敗到 `failure_alert_after` 輪通知群主（每輪都只記 log 的話，她一直不開口也沒人知道），
    成功一次就歸零並解除。逾時與撞長度上限不算、也不歸零。"""
    global _failure_streak, _last_failure
    if error_kind in _SLOW_KINDS:
        return
    if error_kind is None:
        if _failure_streak >= _SETTINGS.failure_alert_after:
            owner_alerts.inform(ALERT_KIND, _FAILURE_KEY, "💬 插話恢復正常：這一輪生成成功")
        _failure_streak, _last_failure = 0, None
        return
    _failure_streak += 1
    reason = _failure_reason(error_kind, detail)
    _last_failure = (reason, _clock())
    if _failure_streak >= _SETTINGS.failure_alert_after:
        owner_alerts.emit(
            ALERT_KIND, _FAILURE_KEY,
            f"💬 插話連續 {_failure_streak} 輪生成失敗（最近一次：{reason}，模型 {model}），這段時間她該開口都沒開口。"
            + _FAILURE_HINTS.get(error_kind, _OTHER_HINT) + "按重新偵測會照插話的模型與思考強度送一題短的。")


def failure_status() -> tuple[int, Optional[str], Optional[float]]:
    """狀態面板用：連續失敗幾輪、最近一次的原因、那是幾秒前（沒有失敗時後兩項是 None）。只讀現況。"""
    if _last_failure is None:
        return _failure_streak, None, None
    return _failure_streak, _last_failure[0], _clock() - _last_failure[1]


def not_running() -> Optional[str]:
    """插話現在沒在運作的原因（功能關著、開關暫停、設定檔沒有 ambient_model、沒綁插話頻道）；在運作回 None。
    只讀設定（都有快取），不打網路。"""
    if not _SETTINGS.enabled:
        return "插話功能關著"
    if switches.ambient_paused():
        return PAUSED
    if not _get_llm().resolve_ambient_model():
        return "設定檔沒有 ambient_model"
    if _resolve_target_channel_id() is None:
        return "還沒綁插話頻道"
    return None


async def probe_generation() -> owner_alerts.RetestResult:
    """重測：照插話的模型、思考設定與強度送一題短的（`LLMService.probe_reply`：拿顯示卡等有上限、不重試、不自癒）。
    不帶人設、聊天紀錄、工具與圖，只驗這顆模型收不收這組設定、寫不寫得出字。成功就把連續失敗歸零；插話沒在運作、
    等不到顯示卡、太慢（逾時、撞長度上限：跟真的插話一樣不算壞）都算這次沒測到，計數不動。"""
    global _failure_streak, _last_failure
    off = not_running()
    model = _get_llm().resolve_ambient_model()
    if off is not None or not model:
        return owner_alerts.RetestResult(False, f"{off or '設定檔沒有 ambient_model'}，沒有測", untested=True)
    result = await _get_llm().probe_reply(
        model, messages=[{"role": "user", "content": "回一個字：好"}], max_tokens=_SETTINGS.directed_max_tokens,
        reasoning_effort=switches.ambient_reasoning_effort(), timeout=_SETTINGS.probe_timeout_seconds)
    if result.busy:
        return owner_alerts.RetestResult(False, result.detail, untested=True)
    if result.kind in _SLOW_KINDS:
        return owner_alerts.RetestResult(
            False, f"模型 {model} 這一題寫太久（{result.kind}），這次判斷不了收不收這組設定；看下一輪插話", untested=True)
    if not result.ok:
        return owner_alerts.RetestResult(False, f"照插話的設定送一題失敗（模型 {model}）：{result.detail}"[:300])
    _failure_streak, _last_failure = 0, None
    return owner_alerts.RetestResult(
        True, f"模型 {model} 照插話的思考強度答得出來（{result.seconds:.1f} 秒）；只驗了模型與強度，人設、聊天紀錄、"
              "工具與圖要看下一輪插話")


#: 自發插話時 <reply_to> 下面那句：最新那則是群友在回別人，不是對她說的（共用的那句會叫她「以它為對象回應」）
_SPONTANEOUS_REPLY_NOTE = (
    "（↑ 這是觸發這一輪的那則群友訊息用「回覆」指著的那一句（聊天紀錄裡那一行行尾的 ↩ 就是指它）。"
    "那是群友之間的對話、不是對你說的；他句中的「他／這個／那個」多半指 <reply_to> 的內容或它的發話者。）"
)


async def _call_model(inputs: _Inputs, ambient_model: str, directed: bool):
    """把材料交給 `generate_reply`。"""
    hook = inputs.hook
    tools = inputs.search_tools
    return await _get_llm().generate_reply(
        prompt=inputs.prompt_text,
        system=inputs.system_prompt,
        chat_context=[*(inputs.chat_context or []), *(inputs.later_lines or [])] or None,
        persona_context=inputs.persona_context,
        recalled_context=inputs.recalled_context,
        style_refs=inputs.style_refs,
        style_refs_note=inputs.style_note,
        reasoning_effort=switches.ambient_reasoning_effort(),
        # 鉤子量到的事實（誰問了沒人回、誰連講沒人接、誰跟誰在來回）→ 卸掉模型自己推導
        # 時間關係的負擔，判斷仍歸它。directed 時 hook 為 None，不帶（對方在直接跟它說話）。
        situation_signals=(hook.signals if hook is not None else None) or None,
        images=inputs.image_payload,
        image_note=inputs.image_note,
        model=ambient_model,
        bot_display_name=inputs.bot_display_name,
        asker_display_name=inputs.asker_for_bundle,
        replied_to_from=inputs.replied_to_from,
        replied_to_text=inputs.replied_to_text,
        reply_to_note=None if directed else _SPONTANEOUS_REPLY_NOTE,
        # 生成 timeout＝鎖內生成的上限（chat_raw 的 timeout 在 stream_exclusive 取得後才開始算，
        # 天生不含「等鎖排隊」時間）→ 取代外層 watchdog，避免排在 /askai 後面被誤砍。
        timeout=int(_SETTINGS.pass_timeout_seconds),
        trace_id=inputs.trace_id,
        today=inputs.today,
        deleted_messages=inputs.deleted_messages,
        knowledge_context=inputs.knowledge,
        # 查詢工具：三種來源同一份宣告（快取才穩）；一輪只查一次、查滿的提醒用插話的口吻、不退回不帶工具的呼叫
        tool_runner=tools,
        max_tool_rounds=ambient_search.max_tool_rounds(),
        tool_nudge=ambient_search.NUDGE,
        tools_plain_fallback=False,
        # 被點名（含接續）撞到上限就關掉思考再答一次，點名的人一定收得到回覆；自發的上限較寬，撞到就略過這輪
        max_tokens=_SETTINGS.directed_max_tokens if directed else _SETTINGS.spontaneous_max_tokens,
        retry_without_thinking=directed,
        reasoning_budget=None if directed else switches.ambient_reasoning_budget(),
    )


async def _react_to_insult(bot, message, directed: bool, followup: bool, inputs: _Inputs) -> None:
    """模型判定被惡意辱罵 → 不回文字，按嘲諷表情、記下這個人（見 ambient_insult）。

    規則只講被點名的情況；自發、接續時冒出這個標記，或開關沒開，一樣不把它當文字送出去。"""
    if not (directed and not followup and ambient_insult.enabled()):
        return
    replied_msg = inputs.replied_msg
    to_bot = (replied_msg is not None and bot.user is not None and replied_msg.author.id == bot.user.id)
    await ambient_insult.respond(message, insulted_reply_id=str(replied_msg.id) if to_bot else None)


#: 句首、句尾叫人時夾著的標點與空白
_CLAUSE_SPLIT = re.compile(r"[，,。．.！!？?～~…、；;：:「」『』（）()\s]+")
#: 她照聊天紀錄的寫法叫人時帶的錨點尾碼（「阿明#1234」）：比名字前拿掉，句尾的「…對吧阿明#1234」才對得上
_ANCHOR_TAIL = re.compile(r"[#＃]\d+")


def _ascii_edge(text: str, i: int) -> bool:
    """`text[i-1]` 與 `text[i]` 之間能不能斷開：兩邊都是英數字才不行（「li」不算在叫「lisa」）；中文名字後面接著講話照常。"""
    if i <= 0 or i >= len(text):
        return True
    left, right = text[i - 1], text[i]
    return not (left.isascii() and left.isalnum() and right.isascii() and right.isalnum())


def _addressed(text: str, people: dict) -> Optional[int]:
    """這句話句首或句尾叫的是誰（「阿明你這張…」「…對吧阿明」「@阿明#1234 你看」）：`people` 是 {user_id: 他的各種名字}，
    回叫到的那個人；沒叫人、叫到兩個人都回 None。"""
    from llm.persona.member_names import name_parts

    clauses = [_ANCHOR_TAIL.sub("", c).lstrip("@＠") for c in _CLAUSE_SPLIT.split(text.strip())]
    clauses = [c for c in clauses if c]
    if not clauses:
        return None
    first, last = clauses[0].lower(), clauses[-1].lower()
    hits = set()
    for uid, names in people.items():
        for part in (p.lower() for p in name_parts(names)):
            if ((first.startswith(part) and _ascii_edge(first, len(part)))
                    or (last.endswith(part) and _ascii_edge(last, len(last) - len(part)))):
                hits.add(uid)
                break
    return next(iter(hits)) if len(hits) == 1 else None


def _discord_names(author) -> list:
    return [getattr(author, key, None) for key in ("display_name", "global_name", "name")]


def _aliases_of(guild_id: int, user_ids: list) -> dict:
    """這些人在自介、印象裡登記的名字（{user_id 字串: [欄位原樣…]}，一欄多個的由 `merge_names` 拆）。同步，呼叫端丟執行緒。"""
    from llm.storage.member_profile_store import get_member_profile_store

    return get_member_profile_store().aliases_for_users(guild_id=guild_id, user_ids=[str(u) for u in user_ids])


async def _names_of(guild_id: Optional[int], authors: dict) -> dict:
    """{user_id: 他的各種名字}：Discord 名字（顯示名稱、全域名稱、帳號名）加上自介、印象登記的暱稱。
    群友多半用暱稱叫人，只比 Discord 名字的話，她用暱稱叫的那些全部認不出來。暱稱查不到（資料庫出錯）時只用 Discord 名字。"""
    from llm.persona.member_names import merge_names

    aliases = await asyncio.to_thread(_aliases_of, guild_id, list(authors)) if guild_id is not None and authors else {}
    return {uid: merge_names([n for n in _discord_names(author) if n], aliases.get(str(uid), []))
            for uid, author in authors.items()}


async def _addressed_author(guild_id: Optional[int], reply: str, thread_map: dict):
    """她句首或句尾叫的是聊天紀錄裡哪一位群友；沒叫人、叫了兩個人都回 None。

    名字用 `_names_of`（含暱稱）。暱稱可能剛好是常用詞，或兩個人登記了同一個：撞到兩個人時算兩個都叫到、回 None，
    不會因此改掛；常用詞造成的誤判看 dry_run 的紀錄再決定要不要開 on。"""
    authors = {msg.author.id: msg.author for msg in thread_map.values() if not getattr(msg.author, "bot", False)}
    named = _addressed(reply, await _names_of(guild_id, authors))
    return authors.get(named) if named is not None else None


async def _misread_note(message: discord.Message, replied_msg, thread_map: dict) -> str:
    """群友回的是她自己那句、他正是那句當時掛著的人，而那句叫的是另一個人：寫明這件事，接在 <reply_to> 後面。

    她掛錯人時（內容在對甲講、句尾也叫甲，卻用回覆掛在乙那則上），乙回「我哪有」，她會照掛著的那則推斷自己剛才在虧乙，
    順著乙的否認繼續虧他。提示詞要她看叫的名字，實測一半的時候照樣看掛在哪；名字比對交給程式，她只要照著講清楚。
    叫的人用 Discord 名字加上自介、印象的暱稱比（群友多半用暱稱叫人）。"""
    me = _self_id(message.guild)
    if me is None or replied_msg.author.id != me or is_link_repost(replied_msg):
        return ""
    anchored = getattr(getattr(getattr(replied_msg, "reference", None), "resolved", None), "author", None)
    if anchored is None or anchored.id != message.author.id:
        return ""
    authors = {msg.author.id: msg.author for msg in thread_map.values() if not getattr(msg.author, "bot", False)}
    authors[message.author.id] = message.author
    named = _addressed(semantic_message_text(replied_msg), await _names_of(message.guild.id, authors))
    if named is None or named == message.author.id:
        return ""
    return (f"（你這句叫的是 {name_with_anchor(authors[named])}，當時卻用回覆掛在 {name_with_anchor(anchored)} 的訊息上，"
            f"他可能以為你在說他）")


async def _check_target(guild_id: Optional[int], anchor, line_choice: int, reply: str, inputs: _Inputs):
    """自發插話要掛的那則，對不對得上她句首句尾叫的人（開關 `ambient_target_check_mode`）。回最後要掛的那則或 None。

    她常常內容是對甲講、句尾也叫甲，第一行卻選了乙那則：Discord 上看起來是在回乙，乙會以為在說他。
    叫的人和那則的發話者不同時，on 改掛叫的那個人在聊天紀錄裡最新的一則（叫的人只從聊天紀錄的發話者裡找，一定有）；
    dry_run 只記一行 log，量提示詞改了之後還錯幾次、會不會誤判，再決定要不要開。"""
    mode = switches.current().ambient_target_check_mode
    if mode == "off" or anchor is None:
        return anchor
    named = await _addressed_author(guild_id, reply, inputs.thread_map)
    if named is None or named.id == anchor.author.id:
        return anchor
    better_no = max(no for no, msg in inputs.thread_map.items() if msg.author.id == named.id)
    logger.info(
        "ambient 掛錯人檢查 trace=%s mode=%s：選了 #%s（%s），句首句尾叫的是 %s → 改掛 #%s",
        inputs.trace_id, mode, line_choice, name_with_anchor(anchor.author), name_with_anchor(named), better_no,
    )
    return inputs.thread_map[better_no] if mode == "on" else anchor


def _spontaneous_first_part(reply: str, footer: Optional[str], trace_id: str) -> str:
    """自發插話連來源小字放不進一則時只留第一段、來源照樣接在後面：沒人問卻寫到超過一則，多半是模型在打轉，連發會洗版。"""
    limit = DISCORD_MESSAGE_LIMIT - (len(footer) + 1 if footer else 0)
    if len(reply) <= limit:
        return reply
    logger.warning("ambient 自發插話 %d 字超過 %d 字上限，只送第一段 trace=%s", len(reply), limit, trace_id)
    return split_message(reply, limit - 10)[0]   # 留餘裕：暴雷標記跨切點時切段會補 ||


async def _deliver(
    message, directed: bool, inputs: _Inputs, gate: _Gate, line_choice: Optional[int], reply: str,
    footer: Optional[str] = None,
) -> Optional[tuple[list[discord.Message], Optional[discord.Message]]]:
    """把話送進頻道。回 (送出的幾則，照順序, 錨定的那則或 None)；一則都沒送出回 None。`footer`（來源）接在最後一行。

    被點名：reply 回觸發訊息；原訊息已刪就直接發頻道。
    自發：錨定到模型宣告要接的那一則（`#N`）。生成要 ~120 秒，活躍頻道早已翻頁，
    裸送必然像亂入；用 reply 指出「我在回這句」，遲到兩分鐘也讀得懂——這正是真人在忙碌群裡的做法。
    錨點失效（訊息被刪／沒給編號）就退回裸送；錨點是最近罵過它的人的話就整則不送。
    超過 Discord 一則的上限就切成幾則（`send_model_text`）：只有第一則掛回覆，其餘接著發在頻道，
    後面幾則送不出去時，前面已經貼出去的照樣算送出。自發的交進來前已截成放得進一則的（`_spontaneous_first_part`）。"""
    trace_id = inputs.trace_id
    anchor = None   # 自發時模型選的那則（reply 錨點）；directed 時維持 None
    if not directed and line_choice is not None:
        guild_id = message.guild.id if message.guild else None
        anchor = await _check_target(guild_id, inputs.thread_map.get(line_choice), line_choice, reply, inputs)
        if anchor is not None and anchor.author.id in gate.cold_ids:
            _log_skip(message.channel.id, f"模型選了 #{line_choice}，是最近罵過它的人的話 → 不送")
            return None
    target = message if directed else anchor
    sent: list = []

    async def _send(content, **kwargs) -> discord.Message:
        # 只有第一則試著回覆；回覆不了就改發頻道，後面幾則已經接在第一則之後，不再掛回覆
        msg = None
        if not sent and target is not None:
            try:
                msg = await target.reply(content, mention_author=False, **kwargs)
            except discord.HTTPException as reply_exc:
                if directed:
                    # 原訊息被刪（Discord 說回覆對象不在了）就直接發到頻道，照樣回得到、只是沒有 reply 串接；
                    # 其他原因一樣退回頻道，但分開記，才看得出不是訊息被刪
                    why = "原訊息已刪" if reply_target_gone(reply_exc) else f"送出失敗 {reply_exc}"
                    logger.info("ambient reply 失敗（%s）trace=%s → 改直接發頻道", why, trace_id)
                else:
                    logger.info("ambient 錨定 #%s 失敗（原訊息可能已刪？）trace=%s：%s → 改直接發頻道",
                                line_choice, trace_id, reply_exc)
        if msg is None:
            msg = await message.channel.send(content, **kwargs)
        sent.append(msg)
        return msg

    text = f"{reply}\n{footer}" if footer else reply
    try:
        await send_model_text(_send, text)
    except DISCORD_IO_ERRORS as exc:   # 連線斷、逾時也算：前面幾則已經貼出去了，照樣要記帳
        logger.warning("ambient 送出回覆失敗（已送出 %d 則）trace=%s：%s", len(sent), trace_id, str(exc) or type(exc).__name__)
        if not sent:
            return None
    if len(sent) > 1:
        logger.info("ambient 回覆 %d 字，切成 %d 則送出 trace=%s", len(reply), len(sent), trace_id)
    return sent, anchor


def _bookkeep(
    message, directed: bool, followup: bool, tracker: dict, inputs: _Inputs,
    line_choice: Optional[int], anchor, parts: list,
) -> None:
    """送出後的記帳：冷卻與每小時額度、武裝「接續」、記一行 log。`parts` 是送出的幾則，照順序。"""
    # 只有「自發插話」才計入冷卻/每小時額度；被 @ 是 user 主動要的，不該吃掉自發的額度（否則
    # 一直 @ 它測試就會把自發插話餓死、整個小時靜默）。
    if not directed:
        _note_sent(tracker)
    elif followup:
        _note_sent(tracker, cooldown=False)  # 接續計入每小時額度，但不重設冷卻

    # 武裝「接續」——它發言後的第一則真人訊息若在 window 內、且來自它剛回的那個人，就當成
    # 在接它的話。只有 followup 會累加 chain；自發或被 @ 都代表新的一串 → 歸零。
    state = _get_proc_state(message.channel.id)
    state["followup_armed"] = True
    state["last_reply_mono"] = time.monotonic()
    # 講完話的時刻照最後一則：切成幾則時，送到一半進來的 @ 在第一則之後、最後一則之前，下一輪拿它當觸發那則時
    # `_fetch_after` 要認得她在那之後還講過話，才補抓後面幾則給她看；接話與按讚照第一則（插話紀錄記的那則）
    state["last_reply_at"] = getattr(parts[-1], "created_at", None) or datetime.now(timezone.utc)
    state["last_reply_message_id"] = str(parts[0].id)
    state["last_anchor_author_id"] = (
        anchor.author.id if (not directed and anchor is not None) else message.author.id
    )
    if not followup:
        state["followup_chain"] = 0

    if directed:
        anchor_desc = "reply觸發訊息"          # 被 @／接續：回叫它的人，不看 #N
    elif line_choice is not None:
        anchor_desc = f"#{line_choice}"        # 自發：模型自己選的線
    else:
        anchor_desc = "無（模型沒給編號→裸送）"
    logger.info(
        "ambient 已插話 trace=%s 頻道=%s kind=%s 錨定=%s",
        inputs.trace_id, message.channel.id,
        ("followup" if followup else ("directed" if directed else "spontaneous")),
        anchor_desc,
    )
