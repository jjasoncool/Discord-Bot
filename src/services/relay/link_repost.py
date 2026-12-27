"""群友貼 X 多圖時回覆原圖附件，影片與限制級貼文回覆替代網址。確認轉貼成功才壓掉原預覽。

架構定位：功能層（`services/relay`），吃 Discord 訊息物件。
  - 上層（誰呼叫）：`discord_bot.on_message`（每則訊息丟背景跑 `repost_fixed_links`）。
  - 下層（呼叫誰）：`utils.link_fix`（挑網址、預檢、組內文）；Discord（回覆、等訊息更新、壓預覽、刪訊息）。

介面：
- `repost_fixed_links(bot, message)`：整段流程；沒有要轉的連結就什麼都不做、也不連網。

規則：
- 轉貼用回覆送出、不 @ 原貼者：大家看得出是誰的影片，程式也靠這個回覆關係找回原訊息（`chat_line`、插話），不另存。
- 一篇多圖一次回覆全部附件，原文網址用尖括號包住，不再嵌入合併圖。附件沒送齊整篇改用 FixupX，
  預檢與 Discord 轉貼都要有足夠的獨立圖片才算成功。原連結有暴雷時，來源與每個檔案都遮住。
- 影片轉貼長出影片、圖片或縮圖的預覽才壓原訊息的預覽；`PREVIEW_WAIT_SECONDS` 內沒長出來就刪掉轉貼、原預覽留著。
  同一則送出多個影片連結時，有任何一個媒體預覽就算。
- 壓別人的預覽要「管理訊息」權限；缺權限只記 warning，轉貼照樣留著。
- X 限制級貼文的轉貼：限制級頻道照常貼，其他頻道（含沒有限制級設定的頻道型別）一律包暴雷 `||`，不把限制級內容
  直接攤在一般頻道；包在暴雷裡預覽照樣長出來、被模糊蓋住，點開能看。
- 限制級的連結拿不到內容（替代網址都做不出預覽，或轉貼等不到預覽被收回）就回原訊息 `RESTRICTED_NOTICE` 那一句：
  不 @ 原貼者、一則訊息只回一句、不叫模型；送不出去只記 warning。限制級的原預覽只有一行「需要登入」，不講的話
  群友什麼都看不到也不知道為什麼。一般貼文的轉貼被收回不講話：原預覽還在。
- 那一句另外送，不夾在轉貼裡：連結轉貼的內文只能有替代網址，程式靠這個認出自動轉貼（`is_repost_text`）。

例外與決策：
- 不加固定延遲：查過的轉貼，原預覽每次都壓成功、log 也沒有限流；出問題的是替代服務做不出那篇影片，那時原預覽
  已經被壓掉，群友什麼都看不到。改成等新的長出來才壓舊的，新的做不出來時至少還留著原預覽。
- 等預覽靠 Discord 抓完預覽後送來的訊息更新事件；時間到還沒等到就向 API 再讀一次那則（事件可能在開始等之前就到了）。
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import ExitStack
from dataclasses import replace
from io import BytesIO

import discord

from llm.preprocess.image_slices import decode
from services.relay.base_monitor import image_ext
from utils.discord_content import (
    DISCORD_IO_ERRORS, FILES_PER_MESSAGE, MESSAGE_UPLOAD_LIMIT, reply_target_gone, upload_limit,
)
from utils.link_fix import FixedLink, PhotoPost, is_photo_url, probe_preview, repost_text, select_fixed_links
from utils.safe_fetch import fetch, public_only_session

logger = logging.getLogger(__name__)

#: 轉貼送出後最多等幾秒讓 Discord 長出預覽；Discord 抓替代服務通常一兩秒內就好
PREVIEW_WAIT_SECONDS = 10

#: 限制級的連結拿不到內容時回原訊息的一句
RESTRICTED_NOTICE = "這篇是限制級，我拿不到內容，沒辦法幫你轉成看得到的版本；想看就自己點原連結吧。"

_MEDIA_PARTS = ("video", "image", "thumbnail")


def _preview_ready(embeds, photos: int) -> bool:
    """送出與重讀拿到 Embed，更新事件拿到字典。多圖備援不能拿頭像或同一張重複的圖湊數。"""
    images = set()
    for embed in embeds:
        for part in ("image",) if photos else _MEDIA_PARTS:
            if isinstance(embed, dict):
                media = embed.get(part)
                url = media.get("url") if isinstance(media, dict) else None
            else:
                url = getattr(getattr(embed, part, None), "url", None)
            if isinstance(url, str) and url:
                if not photos:
                    return True
                images.add(url)
    return bool(photos) and len(images) == photos


async def _wait_for_preview(bot, repost: discord.Message, photos: int = 0) -> bool:
    """等轉貼長出影片或圖片預覽；`PREVIEW_WAIT_SECONDS` 內沒有就回 False。"""
    if _preview_ready(repost.embeds, photos):
        return True

    def _updated(payload) -> bool:
        return payload.message_id == repost.id and _preview_ready(payload.data.get("embeds") or [], photos)

    try:
        await bot.wait_for("raw_message_edit", check=_updated, timeout=PREVIEW_WAIT_SECONDS)
        return True
    except asyncio.TimeoutError:
        pass
    try:
        fresh = await repost.channel.fetch_message(repost.id)
    except DISCORD_IO_ERRORS as exc:
        logger.warning("讀不到剛送出的轉貼 %s，當成沒有預覽：%s", repost.id, exc)
        return False
    return _preview_ready(fresh.embeds, photos)


async def _suppress_original(message: discord.Message) -> None:
    try:
        await message.edit(suppress=True)
    except discord.Forbidden:
        logger.warning("壓制原訊息預覽失敗：缺少「管理訊息」權限")
    except DISCORD_IO_ERRORS as exc:
        logger.warning("壓制原訊息預覽失敗：%s", exc)


def _is_nsfw_channel(channel) -> bool:
    """討論串由 discord.py 看上層頻道；私訊這類沒有限制級設定的頻道型別當成不是。"""
    is_nsfw = getattr(channel, "is_nsfw", None)
    return bool(is_nsfw()) if callable(is_nsfw) else False


def _spoil_restricted(fixed: tuple[FixedLink, ...], channel) -> list[FixedLink]:
    if _is_nsfw_channel(channel):
        return list(fixed)
    return [replace(f, spoiler=True) if f.restricted else f for f in fixed]


async def _tell_restricted(message: discord.Message) -> None:
    try:
        await message.reply(RESTRICTED_NOTICE, mention_author=False)
    except DISCORD_IO_ERRORS as exc:
        logger.warning("回覆限制級拿不到內容的說明失敗：%s", exc)


async def _send_repost(message: discord.Message, fixed: list[FixedLink]) -> discord.Message | None:
    try:
        return await message.reply(repost_text(fixed), mention_author=False)
    except DISCORD_IO_ERRORS as exc:
        logger.warning("轉貼替代網址失敗：%s", exc)
        return None


async def _withdraw(repost: discord.Message) -> None:
    try:
        await repost.delete()
    except DISCORD_IO_ERRORS as exc:
        logger.warning("收回不完整的轉貼 %s 失敗：%s", repost.id, exc)


async def _check_preview(bot, repost: discord.Message, *, photos: int = 0) -> bool:
    if await _wait_for_preview(bot, repost, photos):
        return True
    logger.warning("轉貼 %s 等了 %d 秒仍沒有完整預覽，收回轉貼、保留原預覽", repost.id, PREVIEW_WAIT_SECONDS)
    await _withdraw(repost)
    return False


# 同時只保留少量整篇圖檔，避免群友連貼多篇時解圖與上傳一起佔滿記憶體。
_photo_slots = asyncio.Semaphore(2)
_PHOTO_MAX_PIXELS = 20_000_000


def _valid_photo(data: bytes) -> bool:
    """攔下錯誤頁與破圖，驗完仍用原來的位元組上傳。"""
    result = decode(data, max_pixels=_PHOTO_MAX_PIXELS)
    if result.image is None:
        return False
    result.image.close()
    return True


async def _send_photos(session, message: discord.Message, post: PhotoPost) -> bool:
    """照片按原文順序下載，拿齊才回覆。一篇放不進同一則就交給連結備援。"""
    if (len(post.urls) > FILES_PER_MESSAGE or not all(post.urls)
            or len(set(post.urls)) != len(post.urls)):
        logger.warning("X 多圖網址不齊或附件太多：%s", post.source)
        return False
    limit = upload_limit(message.channel)
    left = MESSAGE_UPLOAD_LIMIT
    tweet_id = post.source.rsplit("/", 1)[-1]
    with ExitStack() as stack:
        files = []
        for index, url in enumerate(post.urls, 1):
            got = await fetch(session, url, allowed=is_photo_url, max_bytes=min(limit, left), timeout=10)
            if (not got.data or not got.content_type.startswith("image/")
                    or not await asyncio.to_thread(_valid_photo, got.data)):
                logger.warning("X 多圖第 %d 張下載失敗（%s）：%s", index, got.reason or "圖片無效", post.source)
                return False
            left -= len(got.data)
            fp = stack.enter_context(BytesIO(got.data))
            name = f"x_{tweet_id}_{index}{image_ext(got.content_type)}"
            file = discord.File(fp, filename=name, spoiler=post.spoiler)
            stack.callback(file.close)
            files.append(file)

        source = repost_text([FixedLink(f"<{post.source}>", post.spoiler)])
        reply = await message.reply(source, files=files, mention_author=False)
    if len(reply.attachments) == len(post.urls):
        return True
    logger.warning("X 多圖只收到 %d/%d 張附件：%s", len(reply.attachments), len(post.urls), post.source)
    await _withdraw(reply)
    return False


async def _repost_photos(bot, message: discord.Message, post: PhotoPost) -> bool:
    async with public_only_session() as session:
        try:
            async with _photo_slots:
                if await _send_photos(session, message, post):
                    return True
        except discord.HTTPException as exc:
            if reply_target_gone(exc):
                return False
            logger.warning("X 多圖附件送出失敗，改試替代網址：%s", exc)
        except DISCORD_IO_ERRORS as exc:
            # Discord 可能已經收到，不能再轉一份。
            logger.warning("X 多圖無法確認附件是否送達，保留原預覽：%s", exc)
            return False
        if not await probe_preview(session, post.fallback, photos=len(post.urls)):
            return False
    repost = await _send_repost(message, [FixedLink(post.fallback, post.spoiler)])
    return repost is not None and await _check_preview(bot, repost, photos=len(post.urls))


async def repost_fixed_links(bot, message: discord.Message) -> None:
    """一篇多圖回一則附件，影片合在一則。原訊息的預覽只能一起壓，全部轉好才壓。"""
    selection = await select_fixed_links(message.content or "")
    fixed = _spoil_restricted(selection.fixed, message.channel)
    repost = await _send_repost(message, fixed) if fixed else None
    told = bool(selection.restricted_unavailable)
    if told:
        await _tell_restricted(message)
    complete = not selection.keep_preview
    if fixed:
        if repost is None:
            complete = False
        elif not await _check_preview(bot, repost):
            complete = False
            if not told and any(f.restricted for f in fixed):
                await _tell_restricted(message)
    for post in selection.photos:
        if not await _repost_photos(bot, message, post):
            complete = False
    if complete and (fixed or selection.photos):
        await _suppress_original(message)
