"""Discord 訊息組成給模型看的聊天行：「[時間] 顯示名#XXXX: 內容」。

架構定位：技術層（`llm/preprocess`），只吃 Discord 訊息物件的欄位（執行時不 import discord）。
  - 上層（誰呼叫）：/askai 的上下文（`llm.retrievers.context_retriever`）與圖片清單（`commands.llm_commands`）、
    插話（`llm.ambient.ambient_reply`）、乾爹串（`llm.sponsor.thread_chat`：名字、圖的標記與清單、讀串前等預覽）、
    日記（`llm.ambient.ambient_diary`）、看圖補字典（`llm.preprocess.emoji_autofill`）。
  - 下層（呼叫誰）：`person_anchor`（名字錨點）、`emoji_text_utils`（表情語意化、預覽標記）、`sticker_cache`、
    `vision_image.posted_pictures`（這則貼了哪些圖）、`vision_image.is_linked_picture`／`embed_media`／`is_tweet_embed`／
    `has_spoiler_marks`（哪個嵌入就是貼的圖、嵌入上的那張圖、X 的預覽、暴雷：跟收圖同一份）、`utils.link_fix`（認出 bot 的
    自動轉貼、X 貼文的網址）。

介面：
- `format_chat_line(msg, tz, …)`：一行聊天紀錄（參數見函式說明）；`fetch_recent_lines(channel, …)`：抓近期訊息組成行。
- `semantic_message_text(msg)`：發話者自己的內容（文字、表情、@、貼圖），不含預覽與標記。
- `name_with_anchor(author)`、`resolve_user_mentions(text, msg)`（手上只有字串時用 `mentions_to_names(text, guild)`）、
  `image_marker(msg)`。
- `speaker_label(author, self_id=)`：發話者「名字#尾碼」，bot 自己加「(你自己)」；`posted_by(msg, tz, self_id=)`：誰幾點貼的；
  `line_label(msg, tz, time_only=, self_id=)`：那一行的行首「[時間] 名字#尾碼」（沒有編號的聊天紀錄用它指出是哪一行）。
- `asks_about_a_picture(text)`：這句話是不是在問某張圖（插話、/askai 照它決定要不要收沒人點名的圖）。
- 圖的說明（收圖本身在 `vision_image`）：`picture_log(pictures, tz)` 是 log 用的每張出處；`said_clue(text)` 是清單上
  「那則寫「…」」；`unseen_line(labels)`、`unseen_note(labels, then=)` 是聊天紀錄裡標 `(圖)` 卻沒附的那幾行的說明
  （有附其他圖時、一張都沒附時）。
- `reply_suffix(msg, thread_map)`：呼叫端自己組的那一行的回覆標記；`continue_thread_lines(msgs, …)`：接在已編號的
  聊天紀錄後面再編幾則。
- `is_link_repost(msg)`、`repost_poster(msg)`、`repost_original(msg)`、`repost_note(target)`：bot 的自動轉貼、它替誰轉的、
  它轉的那則原訊息、它的標記。
- `askai_asker(msg)`、`interaction_id(msg)`：bot 貼的 /askai 回答第一段是回誰的（貼的樣子 `ASKAI_QUESTION_LINE`／
  `ASKAI_ANSWER_LINE`）、訊息是哪一次互動貼的（同一題切成幾則的回答湊在一起用）。
- `askai_exchange_text(text)`：/askai 回答的問題、回答兩行開頭換成「問：」「答：」（放進前文時用，免得被照抄）。
- `link_previews(msg, skip_tweets=)`、`preview_images(msg, …)`：Discord 抓到的連結預覽文字與預覽上的圖。
- `await_link_previews(messages, seconds=, reposted=)`：剛貼的連結 Discord 還沒長出預覽時，等它長出來（回等了幾秒）。

規則：
- 發話者打的字一字不改；圖、自動轉貼、連結預覽都用標記接在後面（`(圖)`、`（自動轉貼 #N 的連結）`、`[預覽：…]`），
  模型靠標記分得出哪些不是他說的。標記的意思寫在共用的 `system_safety_prompt`。
- 預覽放在 Discord 實際顯示它的那一則：被 bot 轉過的原訊息預覽已被壓掉，預覽在轉貼那行。
- 群友的訊息全部預覽都收，預覽就是那張圖本身的除外（貼成網址的圖：算貼的圖、標 `(圖)`，預覽的文字照給）；bot 自己的
  訊息只收自動轉貼的（其他是 bot 自己組的 embed，不是連結預覽）。
- 有暴雷 `||…||` 的訊息不給預覽與縮圖（`vision_image.has_spoiler_marks`，跟貼成網址的圖同一份）：群友遮起來的東西不先講
  給模型聽。
- 等預覽等的是 bot 快取裡那個訊息物件：Discord 的更新事件會就地改掉它，從 Discord 讀回來的那份之後不會再變。
  睡覺經過 `_async_sleep`，測試換成假的。
- 句子裡提到（@）的人寫成 `@顯示名#XXXX`，跟行首的發話者分得開；回覆視窗外的那則寫 `↩(較早：誰)`（回的是圖加「貼的圖」），
  模型才分得出句子裡的「你」在指誰。
- 預覽裡的 markdown 連結只留文字、方括號換成全形：fixupx 的描述夾著一串按讚轉推的連結，`[`、`]` 也會讓
  `strip_preview_markers` 切錯位置。存進向量庫的預覽不做這些（`store_chat` 的寫法不動）。
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import tzinfo
from typing import TYPE_CHECKING, Awaitable, Callable, Optional

from llm.preprocess import person_anchor
from llm.preprocess.emoji_text_utils import preview_marker, preview_text, replace_custom_emoji_with_description
from llm.preprocess.sticker_cache import get_sticker_text
from llm.preprocess.vision_image import (RemoteImage, embed_media, has_spoiler_marks, is_linked_picture,
                                         is_photo_repost, is_tweet_embed, photo_repost_previews, posted_pictures,
                                         remote_image)
from utils.link_fix import TWEET_LINK_RE, WRAPPED_URL_RE, is_repost_text

if TYPE_CHECKING:  # 僅型別註解用；runtime 不依賴 discord（保持 leaf 輕量）
    import discord

logger = logging.getLogger(__name__)

# Discord 原始 mention：<@123>、<@!123>（舊版帶暱稱的寫法）
_MENTION_RE = re.compile(r"<@!?(\d+)>")


def name_with_anchor(author) -> str:
    """顯示名稱 + #尾碼（見 `person_anchor`），跟人物卡、名字對照對齊，穩定分辨同名/相似的人。"""
    name = getattr(author, "display_name", None) or author.name
    return person_anchor.label(name, getattr(author, "id", "") or "")


def speaker_label(author, self_id: int | None = None) -> str:
    """發話者的「名字#尾碼」；是 bot 自己（`self_id`）就加「(你自己)」：模型在混合的聊天紀錄裡才認得哪幾句是它講的。"""
    label = name_with_anchor(author)
    return label + "(你自己)" if self_id is not None and getattr(author, "id", None) == self_id else label


def posted_by(msg, tz: tzinfo, self_id: int | None = None) -> str:
    """「名字#尾碼 HH:MM」：圖片清單、log 講一張圖是誰幾點貼的。"""
    return f"{speaker_label(msg.author, self_id)} {msg.created_at.astimezone(tz).strftime('%H:%M')}"


def line_label(msg, tz: tzinfo, *, time_only: bool = False, self_id: int | None = None) -> str:
    """聊天行的行首「[時間] 名字#尾碼」（`format_chat_line` 同一個寫法）：沒有編號的聊天紀錄（/askai）照它指出是哪一行。"""
    ts = msg.created_at.astimezone(tz).strftime("%H:%M" if time_only else "%Y-%m-%d %H:%M")
    return f"[{ts}] {speaker_label(msg.author, self_id)}"


def bot_anchor(guild, client) -> Optional[str]:
    """bot 自己的「名字#尾碼」：伺服器暱稱優先 → 全域 username → None（僅極端情境）。跟聊天紀錄各行同一個寫法，
    模型才對得上哪幾行是它自己說的。"""
    if guild is not None and getattr(guild, "me", None):
        return name_with_anchor(guild.me)
    client_user = getattr(client, "user", None)
    return name_with_anchor(client_user) if client_user else None


def mentions_to_names(text: str, guild=None, users=()) -> str:
    """把字串裡的 `<@id>` 換成 `@顯示名#XXXX`（規則見 `resolve_user_mentions`）。

    手上沒有訊息物件時用（/askai 的問題、回憶撈回來的舊話）：`users` 是已經解析好的使用者，其他的查 `guild` 的成員快取，
    都查不到就寫 `@某人#XXXX`。"""
    if "<@" not in text:
        return text  # fast path：絕大多數訊息沒有 mention
    by_id = {str(getattr(u, "id", "")): u for u in users or ()}

    def _sub(m: re.Match) -> str:
        uid = m.group(1)
        user = by_id.get(uid)
        if user is None and guild is not None:
            try:
                user = guild.get_member(int(uid))
            except (ValueError, TypeError, AttributeError):
                user = None
        if user is not None:
            return "@" + name_with_anchor(user)
        return "@" + person_anchor.label("某人", uid)

    return _MENTION_RE.sub(_sub, text)


def resolve_user_mentions(text: str, msg) -> str:
    """把原始 `<@123456789>` 換成 `@顯示名#XXXX`。

    前面加 `@`：句子裡被提到的人如果跟行首的發話者長得一樣（暱稱又長又帶符號時更像），模型可能把被提到的人當成講話的人、
    把話安反。

    **對照靠的是 `#XXXX`（user_id 後四碼），不是名字**——群友會改暱稱、persona card 又用
    自填別名，唯一穩定的串接點就是這個錨點。所以名字查不到也無妨：輸出 `某人#6490`，
    模型看到 chat_history 別行的 `克羅#6490` 一樣對得上是同一個人。

    解析順序：`msg.mentions`（discord.py 已解析好，連已離開伺服器的 User 都在）→
    guild member cache → 純錨點。全部零 API、零 DB。

    修的是實測 **53% 的 chat_history 含有裸 `<@id>`** ——模型只看到一長串數字，
    完全不知道那是誰，也對不上任何人（emoji_text_utils 的註解早就寫明它不動 mention）。
    """
    return mentions_to_names(text, getattr(msg, "guild", None), getattr(msg, "mentions", None) or ())


def semantic_message_text(msg: discord.Message) -> str:
    """訊息文字 + 語意化自訂表情（<:name:id>→:描述:）+ 人名 mention + 貼圖描述。

    純貼圖（無文字）訊息會回傳貼圖描述而非空字串，避免被當空訊息整則跳過。
    回傳前不壓空白（保留原樣讓 caller 決定）；單行壓縮由 format_chat_line 負責。
    """
    text = replace_custom_emoji_with_description((msg.content or "").strip())
    text = resolve_user_mentions(text, msg)
    if msg.stickers:
        parts = [s for s in (get_sticker_text(st) for st in msg.stickers) if s]
        if parts:
            sticker_part = " ".join(parts)
            text = f"{text} {sticker_part}" if text else sticker_part
    return text


def image_marker(msg) -> str:
    """訊息貼了幾張圖（附件與貼成網址的圖）→ `(圖)` / `(圖×N)`；沒貼就空字串。

    有文字又有圖的訊息本來不會在 chat_history 留下任何痕跡（只印得出文字），模型從
    vision payload 收到圖、卻不知道那張圖掛在哪一行——多人同時貼圖時就會安錯人。
    """
    n = len(posted_pictures(msg))
    if not n:
        return ""
    return "(圖)" if n == 1 else f"(圖×{n})"


def picture_log(pictures, tz: tzinfo) -> str:
    """log 用：每張圖的出處（哪一種、誰幾點、幾幀），查「它到底看了哪張」時不必回頭拼；不是哪一則訊息的寫 `-`。"""
    return "；".join(
        f"{pic.role}/{pic.kind} {posted_by(pic.source, tz) if pic.source is not None else '-'}×{len(pic.frames)}"
        for pic in pictures
    )


#: 要有指著某張圖的寫法才算：單一個「圖」字會把地圖、圖鑑、企圖都算進來，「這張」後面接卡、票的是在講別的東西
_PICTURE_WORDS = re.compile(
    r"[這那哪](?:一)?張(?![卡票牌單])|上一張"
    r"|(?:上面|剛剛|剛才|前面)[^，。？！\s]{0,3}圖"
    r"|[這那]圖|什麼圖|(?<![地拼企意試藍])圖[裡上中片]|看圖|照片|截圖|梗圖"
)
#: 提及與表情的記號：裡面的名字不算他打的字
_ANGLE_TOKENS = re.compile(r"<[^>]*>")


def asks_about_a_picture(text: str) -> bool:
    """這句話是不是在問某張圖（Discord 原文，`<@id>`、`<:表情:id>` 照原樣）。只看字面，認不出來的就當不是：寧可沒附，
    也不要把別人的圖混進回他的話。"""
    return bool(_PICTURE_WORDS.search(_ANGLE_TOKENS.sub("", text or "")))


def said_clue(text: str) -> str:
    """圖片清單上靠那則的字認出是哪一則：「那則寫「…」」（前 60 字、空白壓成一個）；沒有字回空字串。"""
    words = " ".join((text or "").split())[:60]
    return f"那則寫「{words}」" if words else ""


def unseen_line(labels: list[str]) -> str:
    """圖片清單上的一句：聊天紀錄裡其他標 `(圖)` 的行（`labels` 是那幾行的稱呼）這次沒附。沒有就回空字串。"""
    if not labels:
        return ""
    return f"聊天紀錄裡其他標 (圖) 的行（{'、'.join(labels)}）這次沒附，那些圖你沒看到。"


def unseen_note(labels: list[str], *, then: str = "不要講圖裡的東西") -> str:
    """一張圖都沒附、聊天紀錄裡卻有標 `(圖)` 的行時，接在最新那則（問題）後面的說明。沒有就回空字串。`then` 是最後
    那句要她怎麼做（乾爹串前幾輪的圖：她當時的回答還在，改成只照那些回答講）。

    圖片清單只在有附圖時才給；沒附的時候模型照樣看得到「回覆那張圖」的對話，卻不知道自己沒看到圖，會照著講圖裡的東西。
    """
    if not labels:
        return ""
    return f"（聊天紀錄裡標 (圖) 的行（{'、'.join(labels)}）這次都沒附，那些圖你沒看到，{then}）"


# markdown 連結 `[文字](網址)`：fixupx 的描述用它放按讚、轉推的連結
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\(https?://[^)\s]*\)")


def is_link_repost(msg) -> bool:
    """bot 的自動轉貼，包含替代網址和附圖回覆的 X 貼文。"""
    if is_photo_repost(msg):
        return True
    author = getattr(msg, "author", None)
    return bool(getattr(author, "bot", False)) and is_repost_text(getattr(msg, "content", "") or "")


def repost_original(msg):
    """bot 的自動轉貼轉的那則原訊息（Discord 一起附上的那份）；不是轉貼、沒附上、或原訊息已刪回 None。"""
    if not is_link_repost(msg):
        return None
    original = getattr(getattr(msg, "reference", None), "resolved", None)
    # 原訊息已刪時 Discord 附上的是只有 id 的空殼，沒有作者也沒有時刻
    return original if getattr(original, "author", None) is not None else None


def repost_poster(msg):
    """bot 的自動轉貼是替誰轉的：Discord 一起附上的原訊息的作者；不是轉貼、或沒附上原訊息回 None。"""
    return getattr(repost_original(msg), "author", None)


def repost_note(target: Optional[str] = None) -> str:
    """自動轉貼那行的標記；`target` 是原訊息的編號（`#15`）或原貼者（`名字#尾碼`），不知道就不寫。"""
    return f"（自動轉貼 {target} 的連結）" if target else "（自動轉貼的連結）"


#: /askai 回答第一段裡問題、回答兩行的開頭：`commands.llm_commands._askai_send` 照這兩個貼，`askai_asker` 照這兩個認
ASKAI_QUESTION_LINE = "❓ **問題：**"
ASKAI_ANSWER_LINE = "💬 **回答"


def askai_asker(msg) -> Optional[int]:
    """bot 貼的這則是 /askai 回答的第一段時，回發問者的 id；不是回 None。

    是不是 /askai 看內容有沒有問題、回答兩行（別的斜線指令的回覆沒有）。發問者先看 Discord 附在訊息上的互動資料
    （`interaction_metadata.user`：回答是那次互動的後續訊息），沒有才看開頭 @ 的那個人。回答超過一則時後面幾段沒有
    這兩行，跟第一段湊成一題看 `interaction_id`。"""
    if not getattr(getattr(msg, "author", None), "bot", False):
        return None
    content = getattr(msg, "content", "") or ""
    if ASKAI_QUESTION_LINE not in content or ASKAI_ANSWER_LINE not in content:
        return None
    user = getattr(getattr(msg, "interaction_metadata", None), "user", None)
    if user is not None:
        return user.id
    match = _MENTION_RE.match(content)
    return int(match.group(1)) if match else None


#: 回答那行從開頭到「：**」（高階題中間夾著模型名稱）
_ASKAI_ANSWER_HEAD_RE = re.compile(re.escape(ASKAI_ANSWER_LINE) + r"[^：\n]*：\*\*")


def askai_exchange_text(text: str) -> str:
    """/askai 回答裡問題、回答兩行的開頭換成「問：」「答：」。原樣的表情符號與粗體標頭放進模型看的前文時，她會照抄進
    自己的回答（貼出去又被 `_askai_send` 包一層，變成兩層標頭）。不是 /askai 回答的字原樣回傳。"""
    return _ASKAI_ANSWER_HEAD_RE.sub("答：", text.replace(ASKAI_QUESTION_LINE, "問："))


def interaction_id(msg) -> Optional[int]:
    """這則是哪一次互動（斜線指令、按鈕）貼的：Discord 附在訊息上的互動 id；不是互動貼的回 None。
    同一次 /askai 切成幾則的回答都帶同一個 id。"""
    return getattr(getattr(msg, "interaction_metadata", None), "id", None)


def _preview_source_ok(msg) -> bool:
    """這則的預覽能不能給模型看：bot 的只收自動轉貼，有暴雷的不給。"""
    author = getattr(msg, "author", None)
    if getattr(author, "bot", False) and not is_link_repost(msg):
        return False
    return not has_spoiler_marks(msg)


def _plain(text: Optional[str]) -> Optional[str]:
    if not text:
        return text
    text = _MD_LINK_RE.sub(r"\1", text).replace("**", "")
    text = " ".join(text.split())
    return text.replace("[", "［").replace("]", "］")


def link_previews(msg, *, skip_tweets: bool = False) -> list[str]:
    """Discord 抓到的連結預覽（標題 - 描述前 100 字），一個 embed 一筆。

    `skip_tweets=True` 跳過 X 的預覽：被回覆的、最新那則另外用 `tweet_context` 查 X，內容比預覽完整，不重複給。
    """
    if not _preview_source_ok(msg):
        return []
    out: list[str] = []
    for embed in getattr(msg, "embeds", None) or []:
        if skip_tweets and is_tweet_embed(embed):
            continue
        text = preview_text(_plain(getattr(embed, "title", None)), _plain(getattr(embed, "description", None)))
        if text:
            out.append(text)
    return out


def preview_images(msg, *, limit: int, skip_tweets: bool = True) -> list[RemoteImage]:
    """連結預覽上的圖，一個預覽取一張（縮圖優先，沒有才拿大圖），最多 `limit` 個預覽；X 預設跳過（理由同上）。
    /askai 讀聊天紀錄時不另外查 X，圖片轉貼上的附件就當作 X 預覽。
    預覽就是那張圖本身的（`is_linked_picture`）不給、不佔個數：那是貼的圖，收圖那邊照貼的圖收。

    代理與原檔網址都交出去，先抓哪個由 `fetch_for_vision` 決定。
    """
    if not _preview_source_ok(msg):
        return []
    if is_photo_repost(msg):
        return [] if skip_tweets else photo_repost_previews(msg, limit=limit)
    images: list[RemoteImage] = []
    for embed in getattr(msg, "embeds", None) or []:
        if is_linked_picture(msg, embed) or (skip_tweets and is_tweet_embed(embed)):
            continue
        image = remote_image(embed_media(embed))
        if image is not None:
            images.append(image)
        if len(images) >= limit:
            break
    return images


_URL_RE = re.compile(r"https?://\S+")
#: 等連結長出預覽時多久看一次（訊息物件會被 Discord 的更新事件就地改掉，只要重看）
_PREVIEW_POLL_SECONDS = 0.5
_async_sleep = asyncio.sleep


def _waits_for_preview(msg, reposted: Optional[Callable[[object], bool]]) -> bool:
    """這則有（X 以外的）連結、Discord 卻還沒長出預覽。暴雷的不等：本來就不給預覽；按掉預覽的、`<網址>` 包起來的
    不等：Discord 不會替它們長，等了只是白等到時限。"""
    content = getattr(msg, "content", "") or ""
    if (has_spoiler_marks(msg) or getattr(msg, "embeds", None)
            or getattr(getattr(msg, "flags", None), "suppress_embeds", False)):
        return False
    urls = _URL_RE.findall(WRAPPED_URL_RE.sub(" ", content))
    if not urls or all(TWEET_LINK_RE.match(u) for u in urls):
        return False
    return not (reposted is not None and reposted(msg))


async def await_link_previews(messages: list, *, seconds: float,
                              reposted: Optional[Callable[[object], bool]] = None) -> float:
    """這幾則裡還有（X 以外的）連結、Discord 卻還沒長出預覽的，等到都長出來或 `seconds` 秒（共用一個時限，不是每則
    各等）；回等了幾秒。Discord 抓預覽要一兩秒，不等的話模型只看得到網址。

    `reposted(msg)` 回 True 的那則不等（插話：bot 的自動轉貼已經出來，原訊息的預覽會被壓掉）。有暴雷記號的、已經有
    預覽的、按掉預覽的（`flags.suppress_embeds`）、`<網址>` 包起來的不等。要等的是 bot 快取裡那個訊息物件（從 Discord
    讀回來的那份不會再變）。
    """
    waited = 0.0
    while waited < seconds and any(_waits_for_preview(m, reposted) for m in messages):
        await _async_sleep(_PREVIEW_POLL_SECONDS)
        waited += _PREVIEW_POLL_SECONDS
    return waited


def format_chat_line(
    msg: discord.Message,
    tz: tzinfo,
    *,
    time_only: bool = False,
    max_len: int | None = None,
    compact: bool = True,
    self_id: int | None = None,
    prefix: str = "",
    suffix: str = "",
    empty_placeholder: str | None = None,
    repost_target: str | None = None,
    previews: list[str] | None = None,
    note: str = "",
) -> str:
    """組一行聊天紀錄：`[時間] 顯示名#XXXX: 內容`。

    - time_only=True → 時間只標 `HH:MM`（日期交給 caller 以換日 header 處理）；
      False → 完整 `YYYY-MM-DD HH:MM`。
    - max_len 設定時，內容超過長度截斷補「…」（時間 / 名字不計入）。
    - compact=True（預設，/askai 既有行為）→ 內容壓成單行（換行 / 多空白合一），
      避免單則內換行破壞 `[時間] 名: 內容` 行結構。compact=False → 保留原始空白
      （ambient / 日記既有行為；嚴格等價用）。
    - self_id 設定且該則作者＝self_id（bot 自己）→ 名字後標「(你自己)」，讓模型在
      混合的 chat_history 裡認得哪幾行是自己講的，不致把自己的話當成別人的。
    - prefix / suffix：在 `[時間]…內容` 前後接字串（給 reply threading 用：prefix 放被回覆
      訊息的編號錨 `#N `、suffix 放回覆指標 ` ↩#M`）；預設空＝不影響既有 caller。
    - 帶圖的訊息會在內容尾端補 `(圖)` / `(圖×N)`（見 `image_marker`），純圖訊息則整行內容
      就是那個標記。圖是走 vision payload 另外送的，文字裡沒有痕跡的話模型對不出「哪張圖
      是哪一行的」。
    - empty_placeholder：內容為空（純附件等）時改用此字串當內容，讓「被回覆的空訊息」也能
      成行被 ↩#N 指到（caller 仍可選擇對非目標的空訊息直接跳過、不傳此參數）。
    - bot 的自動轉貼接「（自動轉貼 {repost_target} 的連結）」（見 `repost_note`）。
    - 連結預覽接在最後 `[預覽：…]`（見 `link_previews`）；`previews` 給了就用它（呼叫端已經另外處理預覽時給空 list）。
      標記都接在截斷之後：內容再長也不能把它們截掉。
    - note：再接在最後的說明（插話給改過的訊息附「（改過，原本打：…）」）。
    """
    text = semantic_message_text(msg)
    if compact:
        text = " ".join(text.split())
    if max_len is not None and len(text) > max_len:
        text = text[:max_len] + "…"
    # 圖片標記接在截斷之後：內容再長也不能把「這則有圖」這件事截掉
    marker = image_marker(msg)
    if marker:
        text = f"{text} {marker}" if text else marker
    if is_link_repost(msg):
        text = f"{text}{repost_note(repost_target)}"
    shown = link_previews(msg) if previews is None else previews
    if shown:
        text = f"{text} {preview_marker(shown)}" if text else preview_marker(shown)
    if note:
        text = f"{text}{note}" if text else note
    if not text and empty_placeholder is not None:
        text = empty_placeholder
    return f"{prefix}{line_label(msg, tz, time_only=time_only, self_id=self_id)}: {text}{suffix}"


# 已警告過的撞號組合（避免同一組每次組 prompt 都洗一次 log）
_WARNED_ANCHOR_COLLISIONS: set = set()


def _check_anchor_collision(msgs: list) -> None:
    """偵測「兩個人的錨點相同」→ prompt 裡的 `#尾碼` 會同時指向兩個人。

    錨點是模型辨認「這幾行是同一個人」的依據，撞號等於讓它把兩個人當成一個。現有成員撞號時
    `person_anchor` 會自動加長；這裡抓的是剩下的情況——已經離開伺服器的人不在成員名單裡，
    一律 4 碼，可能跟現有成員撞。
    """
    seen: dict = {}
    for m in msgs:
        uid = str(getattr(getattr(m, "author", None), "id", "") or "")
        anchor = person_anchor.suffix(uid)
        if not anchor:
            continue
        prev = seen.setdefault(anchor, uid)
        if prev == uid:
            continue
        key = (anchor, *sorted((prev, uid)))
        if key in _WARNED_ANCHOR_COLLISIONS:
            continue
        _WARNED_ANCHOR_COLLISIONS.add(key)
        logger.warning(
            "chat_line 錨點撞號：user_id %s 與 %s 的錨點都是 #%s → prompt 裡的 #%s 會指向"
            "兩個人，模型可能把他們當同一人（多半是其中一人已離開伺服器，不在自動加長的名單裡）。",
            prev, uid, anchor, anchor,
        )


def _reply_target_placeholder(msg) -> str:
    """被回覆、但本身無文字的訊息，給個佔位內容讓它能成行被 ↩#N 指到。

    圖片已由 `image_marker` 標掉（純圖訊息的整行內容就是那個標記），這裡只剩其餘附件與空訊息。
    """
    return "(附件)" if (getattr(msg, "attachments", None) or []) else "(訊息)"


def _earlier_reply_suffix(msg, self_id: int | None) -> str:
    """回覆的是視窗外更早的一則：寫出那則是誰說的（bot 自己的標「(你自己)」），回的是圖再加「貼的圖」：
    寫「誰的圖」會讀成圖裡的東西是他的。
    被回那則 Discord 有一起附上（`reference.resolved`）才寫得出來，不另外查；被刪了、沒附上就只寫 `↩(較早)`。"""
    target = getattr(getattr(msg, "reference", None), "resolved", None)
    author = getattr(target, "author", None)
    if author is None:
        return " ↩(較早)"
    who = speaker_label(author, self_id)
    return f" ↩(較早：{who}{' 貼的圖' if image_marker(target) else ''})"


def _ref_id(msg) -> Optional[int]:
    ref = getattr(msg, "reference", None)
    return getattr(ref, "message_id", None) if ref is not None else None


def reply_suffix(msg, thread_map: dict, self_id: int | None = None) -> str:
    """這則是回覆時接在行尾的標記：被回的那則有編號寫 ` ↩#M`，沒有（視窗外）寫 ` ↩(較早：誰)`，不是回覆回空字串。

    `thread_map` 是 `{編號: 訊息}`（`fetch_recent_lines(thread_map=)` 填好的那份）。給呼叫端自己組的那一行用
    （插話把觸發的那則另外接在聊天紀錄最後），標法和其他行一樣。"""
    rid = _ref_id(msg)
    if rid is None:
        return ""
    numbers = {m.id: no for no, m in thread_map.items()}
    return f" ↩#{numbers[rid]}" if rid in numbers else _earlier_reply_suffix(msg, self_id)


def continue_thread_lines(
    msgs: list, *, tz: tzinfo, thread_map: dict, self_id: int | None = None, max_len: int | None = None,
    pointers: Optional[dict] = None,
) -> list[str]:
    """接在已經編好號的聊天紀錄後面的幾則（時序舊→新）：編號從 `thread_map` 最大號的下一號起，回覆前面的行照樣寫
    ` ↩#M`，新編的號也登記進 `thread_map`。插話排隊時補抓觸發那則之後的訊息用。

    `pointers`：{訊息 id: 標記} 給不在編號裡、但 prompt 別處有的那幾則（被點名時要回的那則在 <latest_user_message>），
    回覆它們寫 ` ↩標記`，不寫成「較早」。"""
    start = (max(thread_map) if thread_map else 0) + 1
    known = {m.id: no for no, m in thread_map.items()}
    lines, no_to_msg = _thread_render(msgs, tz, max_len, self_id, start=start, known=known, pointers=pointers)
    thread_map.update(no_to_msg)
    return lines


def _thread_render(
    msgs: list, tz: tzinfo, max_len: int | None, self_id: int | None, notes: Optional[dict] = None,
    *, start: int = 1, known: Optional[dict] = None, pointers: Optional[dict] = None,
) -> tuple[list[str], dict]:
    """把時序訊息渲染成帶編號的行；回 (行, {編號: 訊息})。

    - **每一行都給編號**（前綴 `#N `，N 從 1 依序遞增、只算實際成行的訊息）。
      舊版只編「被回覆過」的訊息，但多數人聊天不按 reply → 大部分行沒編號；模型要表態
      「我這句在接哪一條線」時無錨可指。多組人各聊各的時，這個編號就是唯一的指線方式。
    - 是回覆的行加後綴 ` ↩#M`（M＝被回那則的編號）；被回的在視窗外 → ` ↩(較早：誰)`，回的是圖再加「貼的圖」
      （`_earlier_reply_suffix`）。只寫 `↩(較早)` 時模型看不出這句的「你」在指誰，容易挑旁邊正在講話的人安上去。
      bot 的自動轉貼也是用回覆送出的，但它不是在回話：改標「（自動轉貼 #M 的連結）」、不加 ↩。
    - 純圖訊息成行顯示 `(圖)`：圖是另外送給模型的，聊天紀錄裡沒有這一行，模型就不知道那段時間有人貼過圖，
      也對不出手上的圖是誰貼的。其他沒有文字的訊息（純附件等）照舊跳過、不佔編號，被回覆過的才成行（才指得到）。
    回覆只會指向更早的訊息 → 目標必在其回覆者之前出現，編號無前向引用問題。
    `start`／`known`：接在別處已經編好號的行後面（`continue_thread_lines`）——編號從 `start` 起，`known` 是前面那些
    {訊息 id: 編號}，回覆它們的照樣寫 ` ↩#M`。
    """
    in_window = {m.id for m in msgs}

    referenced = {rid for m in msgs if (rid := _ref_id(m)) is not None and rid in in_window}

    # 文字只算一次（semantic_message_text 有 regex 替換成本），過濾與渲染共用
    texts = {m.id: semantic_message_text(m) for m in msgs}
    # 先決定哪些會成行，再依序編號 → 編號連續、不因跳過的空訊息而跳號
    rendered = [m for m in msgs if texts[m.id] or m.id in referenced or image_marker(m)]
    new_no = {m.id: start + i for i, m in enumerate(rendered)}
    thread_no = {**(known or {}), **new_no}

    lines: list[str] = []
    for m in rendered:
        rid = _ref_id(m)
        suffix = ""
        target = None
        if is_link_repost(m):
            target = f"#{thread_no[rid]}" if rid is not None and rid in thread_no else None
        elif rid is not None:
            if rid in thread_no:
                suffix = f" ↩#{thread_no[rid]}"
            elif rid in (pointers or {}):
                suffix = f" ↩{pointers[rid]}"
            else:
                suffix = _earlier_reply_suffix(m, self_id)
        lines.append(
            format_chat_line(
                m, tz, time_only=True, max_len=max_len, compact=False, self_id=self_id,
                prefix=f"#{thread_no[m.id]} ",
                suffix=suffix,
                empty_placeholder=(None if texts[m.id] else _reply_target_placeholder(m)),
                repost_target=target,
                note=(notes or {}).get(m.id, "") if texts[m.id] else "",
            )
        )
    return lines, {thread_no[m.id]: m for m in rendered}


async def fetch_recent_lines(
    channel,
    *,
    tz: tzinfo,
    limit: int,
    before=None,
    after=None,
    max_len: int | None = None,
    collect_participant_ids: bool = False,
    self_id: int | None = None,
    thread_replies: bool = False,
    thread_map: Optional[dict] = None,
    on_error: Optional[Callable[[Exception], None]] = None,
    annotate: Optional[Callable[[list], Awaitable[dict]]] = None,
) -> tuple[list[str], Optional[list[int]]]:
    """抓近期頻道訊息 → 時序（舊→新）的 `[HH:MM] 名#XXXX: 內容` 行（time_only）。

    ambient 與日記共用：兩者都「撈近窗 + 即時格式化 + 空訊息整則跳過 + 反轉成時序」，
    只差視窗界（before 一則訊息 vs after 一個時間）與長度上限。/askai 不走這裡——它撈
    raw 訊息物件、排序後才格式化，形狀不同。

    - before / after：對應 discord channel.history 的視窗界（after 模式內部用
      oldest_first=False 抓最新、最後統一反轉，與既有行為一致）。
    - collect_participant_ids=True 時，回傳 (lines, 非 bot 發話者 id[出現序])；否則第二項為 None。
      lines 含 bot 自己的話以維持對話連續性；participant_ids 只收非 bot。
    - thread_replies=True → 每行加編號（見 _thread_render）；預設 False＝既有扁平輸出。
    - thread_map：傳一個 dict 進來，thread_replies 模式下會被填成 `{編號: discord.Message}`。
      out-param 而非改回傳簽章＝不動既有 caller 的 unpack。caller 拿它把模型回的 `#N`
      還原成真正的訊息物件（reply 錨定用）。
    - on_error：抓取失敗時呼叫（讓 caller 決定 log 等級/訊息）；失敗仍回已收集到的部分。
    - annotate：收齊訊息後叫一次，回 {訊息 id: 接在那一行最後的說明}（插話的「改過，原本打」；要讀資料庫的事
      由呼叫端做，這裡不碰）。
    """
    pids: Optional[list[int]] = [] if collect_participant_ids else None
    hist_kwargs: dict = {"limit": limit}
    if before is not None:
        hist_kwargs["before"] = before
    if after is not None:
        hist_kwargs["after"] = after
        hist_kwargs["oldest_first"] = False  # 抓最新，最後反轉成時序（與舊行為一致）
    msgs: list = []
    try:
        async for msg in channel.history(**hist_kwargs):
            if pids is not None and not msg.author.bot and msg.author.id not in pids:
                pids.append(msg.author.id)
            msgs.append(msg)
    except Exception as exc:  # noqa: BLE001 — best-effort，失敗回部分結果
        if on_error is not None:
            on_error(exc)
    msgs.reverse()  # newest-first → 時序（舊→新）
    _check_anchor_collision(msgs)  # #XXXX 指向兩個人時出警報（見函式說明）
    notes = await annotate(msgs) if annotate is not None and msgs else {}

    if thread_replies:
        lines, no_to_msg = _thread_render(msgs, tz, max_len, self_id, notes)
        if thread_map is not None:
            thread_map.update(no_to_msg)
    else:
        # compact=False：ambient / 日記歷史上不壓縮空白，保留原貌（嚴格等價）；空訊息整則跳過
        lines = [
            format_chat_line(m, tz, time_only=True, max_len=max_len, compact=False, self_id=self_id,
                             note=notes.get(m.id, "") if notes else "")
            for m in msgs
            if semantic_message_text(m)
        ]
    return lines, pids
