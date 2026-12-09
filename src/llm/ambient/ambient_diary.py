"""AI 每日日記：每天在日記頻道用 bot 的人格寫一段當天感想——純表達、不改行為。

架構定位：功能層（`llm/ambient`）。
  - 上層（誰呼叫）：`discord_bot` 的 on_ready（用 `supervise` 掛 `schedule_loop`）、指令 /ai_diary（`run_daily_reflection`）。
  - 下層（呼叫誰）：`llm.ambient.ambient_reply._get_llm`（共用插話的 LLMService）、
    `llm.prompt.prompt_builder.persona_system`（和插話同一份身分與守則，場合規則換成日記的、不給範例卡）、
    `llm.storage.ai_interactions_store.fetch_recent`、`llm.preprocess.chat_line.fetch_recent_lines`、
    `utils.utils.ChannelConfig`（頻道設定）、`llm.logger_factory`（日記 debug log）。

介面：
  - `run_daily_reflection(bot)`：跑一次——讀社交頻道過去 24 小時的互動 → 組日記 prompt → 生成 → 發到日記頻道，回傳日記文字。
  - `schedule_loop(bot)`：每天 `DiaryReflectionSettings.schedule_hour:schedule_minute`（本機時區）跑一次，失敗 1 小時後再試。

規則：只反映它對今天的感受，不影響它對任何人的插話態度；社交來源預設是插話頻道（ambient_chat_channel_id）；
  沒設日記頻道就略過。

例外與決策：排程走 `utils.due_loop.run_due_loop`，tick 只決定「今天寫過了沒」；醒來超過排定時刻 10 分鐘就當錯過、等明天，
  不補寫（重啟錯過不會多一篇，也不會一天兩篇）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import discord

from llm.storage.ai_interactions_store import fetch_recent
from llm.ambient.ambient_reply import _get_llm
from llm.preprocess.chat_line import fetch_recent_lines
from llm.logger_factory import get_or_create_file_logger
from llm.persona.member_names import strip_reply_anchors
from llm.prompt.prompt_builder import persona_system
from sys_settings.llm_settings import DiaryReflectionSettings
from sys_settings.time_settings import APP_TZ
from utils.chinese_text import model_text
from utils.discord_content import send_model_text
from utils.due_loop import run_due_loop
from utils.utils import ChannelConfig

logger = logging.getLogger(__name__)

_SETTINGS = DiaryReflectionSettings()

_DEFAULT_DIARY_PROMPT = (
    "你是 Discord 群裡的琇紫，在自己的頻道寫一段今天的日記——第一人稱、以你自己的"
    "感受為主，自然帶到今天群裡從早到晚發生的事與大家的反應。開頭別每天都從「夜深了」"
    "之類的時間天氣起手，換個切入點。一到三小段，口語、不條列、不 markdown，只用繁體中文。"
)


def _load_diary_prompt(model: Optional[str]) -> str:
    """日記的 system：共用的身分與守則、日記規則，再接這次用的模型的補丁（層次見 `persona_system`）。不給範例卡。"""
    text = persona_system(
        identity=_SETTINGS.identity_path if _SETTINGS.use_shared_identity else None,
        guardrails=_SETTINGS.guardrails_path,
        rules=_SETTINGS.prompt_path,
        model=model,
    )
    return text or _DEFAULT_DIARY_PROMPT


def _resolve_channel_id(config: dict, key: str) -> Optional[int]:
    """從 channel config 取一個有效的頻道 id（無效/未設定回 None）。"""
    raw = config.get(key)
    try:
        cid = int(raw)
    except (TypeError, ValueError):
        return None
    if cid <= 0 or cid == ChannelConfig.DEFAULT_ID:
        return None
    return cid


async def _gather_day_transcript(channel: discord.abc.Messageable) -> list[str]:
    """抓社交頻道過去 lookback_hours 的訊息，分時段平均取樣 → 時序 chat_history 行。

    活躍頻道一天上千則，若只抓「最近 max_messages 則」會整段都是深夜、早上中午被截光
    （日記只記得睡前那陣熱鬧）。改成把回顧視窗切成 transcript_buckets 個等長時段，每段
    各取最近 per_bucket 則，確保從早到晚都有代表，再依時序串成一整天。
    """
    now = datetime.now(timezone.utc)
    window_start = now - timedelta(hours=_SETTINGS.lookback_hours)
    n_buckets = max(1, _SETTINGS.transcript_buckets)
    per_bucket = max(1, _SETTINGS.max_messages // n_buckets)
    span = timedelta(hours=_SETTINGS.lookback_hours) / n_buckets

    lines: list[str] = []
    counts: list[int] = []
    for i in range(n_buckets):
        b_start = window_start + span * i
        b_end = now if i == n_buckets - 1 else window_start + span * (i + 1)
        seg, _ = await fetch_recent_lines(
            channel,
            tz=APP_TZ,
            limit=per_bucket,
            before=b_end,
            after=b_start,
            max_len=_SETTINGS.max_chars_per_msg,
            on_error=lambda exc: logger.warning("日記抓取頻道歷史失敗：%s", exc),
        )
        lines.extend(seg)
        counts.append(len(seg))
    logger.info("日記逐字稿分時段取樣（每段最多 %d 則）：%s", per_bucket, counts)
    return lines


def _write_diary_debug(*, trace_id: str, prompt_record_log: str, diary: str) -> None:
    if not _SETTINGS.debug_log:
        return
    try:
        dbg = get_or_create_file_logger(
            name="diary_prompt_trace",
            log_path=Path(_SETTINGS.debug_prompt_log_path),
            mode="size",
            max_bytes=_SETTINGS.debug_log_max_bytes,
            backup_count=_SETTINGS.debug_log_backup_count,
        )
        line = "=" * 24
        dbg.info(
            f"\n{line} DIARY trace={trace_id} {line}\n{prompt_record_log}\n"
            f"---- diary ----\n{diary or '(無)'}\n{line} END {line}\n"
        )
    except Exception as exc:
        logger.warning("寫入日記 debug 失敗 trace=%s：%s", trace_id, exc)


def _format_interactions(interactions: list) -> list[str]:
    """把互動紀錄整理成日記可讀的結構化行：自發/被問 + 當時在聊什麼 + 你說了什麼。"""
    if not interactions:
        return []
    spont = sum(1 for it in interactions if not it.get("directed"))
    asked = len(interactions) - spont
    pos_total = sum(1 for it in interactions if (it.get("positive_reactions") or 0) > 0)
    lines = [
        f"【你今天的插話紀錄：自發 {spont} 次、被問或被回 {asked} 次；"
        f"其中 {pos_total} 句有人給正向反應】"
    ]
    for it in interactions[-30:]:
        tag = "自發" if not it.get("directed") else "被問"
        ctx = " ".join((it.get("trigger_text") or it.get("context_snippet") or "").split())[:60]
        rep = " ".join((it.get("reply_text") or "").split())[:90]
        pos = it.get("positive_reactions") or 0
        react = f"（大家給了 {pos} 個正向反應）" if pos else ""
        lines.append(f"· [{tag}] 當時在聊「{ctx}」→ 你說：{rep}{react}")
    return lines


async def run_daily_reflection(bot) -> Optional[str]:
    """跑一次每日日記：抓社交頻道 24h 互動 → 生成 → po 到日記頻道。回傳發出的日記文字（或 None）。"""
    if not _SETTINGS.enabled:
        return None

    config = ChannelConfig.load_config(caller="diary_reflection")
    diary_cid = _resolve_channel_id(config, _SETTINGS.diary_channel_config_key)
    if diary_cid is None:
        logger.info("日記略過：未設定日記頻道（%s）", _SETTINGS.diary_channel_config_key)
        return None
    diary_channel = bot.get_channel(diary_cid)
    if diary_channel is None:
        logger.warning("日記略過：找不到日記頻道 id=%s（bot 不在該頻道？）", diary_cid)
        return None

    source_cid = _resolve_channel_id(config, _SETTINGS.source_channel_config_key)
    source_channel = bot.get_channel(source_cid) if source_cid else None
    transcript = await _gather_day_transcript(source_channel) if source_channel else []

    # 互動紀錄（結構化）：今天它自己插了哪幾次、自發還是被問、當時在聊什麼、回了什麼
    interactions = (
        await asyncio.to_thread(
            fetch_recent, str(source_cid), hours=_SETTINGS.lookback_hours, limit=80
        )
        if source_cid else []
    )
    # 組合素材：先「你今天的插話紀錄」（結構化），再「今天群裡的對話」（逐字稿）
    combined_context = _format_interactions(interactions)
    if transcript:
        combined_context.append("【今天群裡的對話】")
        combined_context.extend(transcript)

    bot_display_name = None
    guild = getattr(diary_channel, "guild", None)
    if guild is not None and guild.me is not None:
        bot_display_name = guild.me.display_name
    elif bot.user is not None:
        bot_display_name = bot.user.name

    llm = _get_llm()
    # 先解析成實際會送的那一顆：日記與插話的模型都沒設時請求會退到主模型，補丁要對的是它，不是「沒有模型」
    model = llm.resolve_request_model(_SETTINGS.model or llm.resolve_ambient_model())
    trace_id = f"diary-{diary_cid}-{int(time.time())}"
    prompt_text = "（一天到了尾聲，回顧今天群裡從早到晚發生的事，寫一段你自己的日記。）"

    logger.info(
        "日記生成 trace=%s model=%s 來源訊息=%d 互動=%d",
        trace_id, model, len(transcript), len(interactions),
    )
    result = await llm.generate_reply(
        prompt=prompt_text,
        system=_load_diary_prompt(model),
        chat_context=combined_context or None,
        model=model,
        think=_SETTINGS.think,
        bot_display_name=bot_display_name,
        trace_id=trace_id,
    )

    diary = (result.reply or "").strip()
    _write_diary_debug(
        trace_id=trace_id, prompt_record_log=result.prompt_record_log, diary=diary
    )

    if result.error_kind:
        logger.warning("日記生成失敗 kind=%s trace=%s", result.error_kind, trace_id)
        return None
    if not diary:
        logger.info("日記生成為空 trace=%s，不發布", trace_id)
        return None

    # 聊天逐字稿裡的人都掛著「名字#尾碼」，模型照抄的只留名字
    diary = strip_reply_anchors(model_text(diary[: _SETTINGS.max_diary_chars], feature="diary"), guild)
    try:
        await send_model_text(diary_channel.send, diary)
    except discord.HTTPException as exc:
        logger.warning("日記發布失敗 trace=%s：%s", trace_id, exc)
        return None

    logger.info(
        "日記已發布 channel=%s 長度=%d 來源訊息=%d trace=%s",
        diary_cid, len(diary), len(transcript), trace_id,
    )
    return diary

# 排定時刻之後多久內醒來都算當天那一篇；超過就當錯過、等明天（重啟錯過不補寫，和原本一樣，也不會一天寫兩篇）
DIARY_WINDOW = timedelta(minutes=10)
_ran_on: Optional[date] = None   # 這個行程今天寫過了沒


async def schedule_loop(bot) -> None:
    """等 90 秒讓其他服務就緒，之後每天到設定的時刻寫一篇；失敗記 ERROR、1 小時後再試。給 `supervise`，由 `discord_bot` 掛上。

    睡到那個時刻、出錯重試的機制在 run_due_loop；這裡只決定「今天寫過了沒」。
    """
    await asyncio.sleep(90)
    await run_due_loop("AI 日記", lambda now: _tick(bot, now), max_sleep=24 * 3600, retry_after=3600,
                       now=lambda: datetime.now(APP_TZ))


async def _tick(bot, now: datetime) -> datetime:
    """排定時刻到了（且在 DIARY_WINDOW 內、今天還沒寫）就寫一篇；回傳下一次的時刻。"""
    global _ran_on
    target = now.replace(hour=_SETTINGS.schedule_hour, minute=_SETTINGS.schedule_minute, second=0, microsecond=0)
    if now >= target:
        if now < target + DIARY_WINDOW and _ran_on != now.date():
            _ran_on = now.date()
            await run_daily_reflection(bot)
        target += timedelta(days=1)
    logger.info("AI 日記排程：下次 %s", target.isoformat())
    return target
