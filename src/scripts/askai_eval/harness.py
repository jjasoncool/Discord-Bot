"""/askai 本地模型那條路的多輪對話評估：照劇本連續問，照正式流程組上下文、叫工具、叫模型；不送 Discord、不寫紀錄與資料庫。

架構定位：容器裡手動跑的工具（`src/scripts/`），在 discord-bot 容器跑（要專案模組、資料庫、search-mcp、SearXNG、模型後端）。
上層：沒有程式呼叫，群主或 agent 手動跑。下層：`commands.llm_commands` 的收上下文（`LLMCommands._askai_gather`）與工具組法、
`LLMService.generate_reply`、`llm.retrievers` 的情報、網路、聊天搜尋，同資料夾的 `common`。

介面（指令）：
    docker exec -w /app discord-bot python -m scripts.askai_eval.harness --scenario scenario50 --label v4 --rounds 1-5
- `--scenario`：劇本（`private/<名字>.json` 或絕對路徑）。`--label`：輸出 `reports/<標籤>.jsonl`，同一份已有的輪跳過。
- `--rounds 1-5,8`／`--only N`：跑哪幾輪；`--only` 跑一輪，前幾輪的回答照下面兩個選項重建。
- `--history-from 份`：這份輸出沒有的輪從那份拿（自己已有的優先）。`--history-only-from 份`：每輪的前文都只從那份拿，
  這次跑出來的也不接給後面幾輪（A/B 一輪一輪補跑用）。「份」是標籤或 jsonl 的絕對路徑，不存在或沒有任何一輪就停。
  只有寫進頻道的回答才進前文（出錯、逾時的輪不算）；用了哪份記在每輪的 `variant`。
- `--drop-thinking`：工具輪要叫工具的 assistant 訊息不帶那一步的思考（對照組；正式的工具輪會帶）。帶了的輪在 `variant`
  記 `carry_thinking`，沒帶的不記（跟舊紀錄同一個意思）。
- `--system-file`／`--extra-system`／`--evidence-file`（路徑，變體的檔放 `private/`）／`--no-tools`／`--max-tokens`：
  換提示詞、加佐證、拿掉工具、換輸出上限。
- `--dry-run`：不叫主模型、不算向量與重排（相關訊息只剩 BM25），只看組出來的提示詞；`--snapshot`、`--round-timeout`（一輪的上限）。
輸出（都在 `reports/`）：`<標籤>.jsonl` 每輪一行；`<標籤>-r<輪>-prompt.txt`（送出的 system＋user＋工具輪）、
`-messages.json`（最後一次送出的 messages，圖換成張數）、`-tools.json`（給模型的工具宣告，重放用）；這個行程的 log 在 `reports/logs/`。

規則：
- 04:00～07:30 是維護時段（會叫模型與重排）：開跑時在時段裡就停，跑到一半碰到就等它結束再接著跑；dry-run 不擋。
- 模型呼叫的時限跟正式的 /askai 一樣（`answer_timeout_seconds`）。
- 第 1 段（收上下文）直接叫 `_askai_gather`，交給它假的 interaction／guild／channel：channel.history() 吐出「真實頻道在劇本
  開始前的最後一段訊息（`private/snapshot.json`）＋劇本的種子、各輪插入的訊息＋前幾輪的 /askai 回答」；相關訊息的
  BM25／向量／重排照樣對真實的聊天向量庫跑。
- 第 2 段（工具與模型）照 `askai_tools`／`tool_reply` 本地那條重寫一份：授權表、情報、網路搜尋（不給 Claude 網搜備援）、
  聊天紀錄搜尋；讀圖只附資料庫裡已經讀好的字（不讀新圖、不寫資料庫）。
- 前幾輪的回答照 `_askai_send` 的樣子變成 bot 自己的訊息（@發問者＋❓問題＋💬回答，超過 2000 字切段），每一則帶那次互動的
  資料（`interaction_metadata`），跟真的後續訊息一樣。
- 不叫：回應紀錄、夜間資料庫候選、note_foreground_activity、Claude／Hermes。

例外與決策：
- 快照第一次跑時從資料庫與正式 log 讀（只讀），之後照檔：同一份劇本每次的頻道內容一樣，結果才比得起來；
  快照的開始時刻跟劇本對不上就停，換一個 `--snapshot` 路徑讓它重建。
- 這份是 `_askai_gather` 之後那段的複本：正式流程改了工具怎麼組，這裡要跟著改，不然量到的不是正式的行為。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import glob
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import discord

from scripts.askai_eval import common

# 一定要在 import 其他專案模組之前：log 不寫進正式的 log
PROD_LOGS = str(common.redirect_logs())   # 正式 log：只讀（名字對照、今天的 /askai 回答）

from commands import llm_commands as LC  # noqa: E402
from commands.llm_commands import (  # noqa: E402
    ASKAI_SETTINGS, CHAT_SEARCH_SETTINGS, IMAGE_SETTINGS, INTEL_SETTINGS, WEB_SETTINGS, LLMCommands,
    _CHAT_SEARCH, _INTEL_TOOLS, _READ_IMAGES, _askai_budget, _offers, _tool_audience,
)
from llm.ambient.ambient_search import name_parts_for  # noqa: E402
from llm.persona.member_names import exported_name_parts, member_names_from_guild, query_names_member, strip_reply_anchors  # noqa: E402
from llm.preprocess import person_anchor, sticker_cache  # noqa: E402
from llm.preprocess.chat_line import ASKAI_ANSWER_LINE, ASKAI_QUESTION_LINE, asks_about_a_picture, bot_anchor  # noqa: E402
from llm.preprocess.emoji_text_utils import preview_marker, preview_text  # noqa: E402
from llm.prompt.prompt_builder import today_label  # noqa: E402
from llm.retrievers import context_retriever  # noqa: E402
from llm.retrievers.chat_search import ChatSearchTools  # noqa: E402
from llm.retrievers.images.tools import ImageReadSession, _reading_record  # noqa: E402
from llm.retrievers.intel import FETCH_TOOL, run_with_intel  # noqa: E402
from llm.retrievers.web import WebSearchTools  # noqa: E402
from llm.storage.deleted_and_edited import asks_about_deleted  # noqa: E402
from llm.storage.raw_message_store import pending_deleted_ids  # noqa: E402
from services.llm_proxy import remote_web_search  # noqa: E402
from services.llm_service import GenerateReplyResult, LLMService, collect_reasoning  # noqa: E402
from sys_settings import switches, tool_access  # noqa: E402
from sys_settings.llm_settings import LLMServiceSettings  # noqa: E402
from sys_settings.search_settings import INTERNET_SEARCH_TOOL  # noqa: E402
from sys_settings.time_settings import APP_TZ  # noqa: E402
from utils.chinese_text import model_glyphs  # noqa: E402
from utils.discord_content import DISCORD_MESSAGE_LIMIT, split_message  # noqa: E402

log = logging.getLogger(__name__)

DISCORD_EPOCH_MS = 1420070400000
BOT_ID = 1385591938438135848             # bot 自己（聊天紀錄裡 <@…5848> 對到的 id；伺服器暱稱 Violette）
BOT_NAME = "Violette"
GUILD_NAME = "漂泊者觀星台 - WutheringWaves"
#: 頻道名稱：只有主頻道查得到（askai_prompt.txt 的 asker_profile）；其他頻道聊天搜尋會標「未知頻道」
KNOWN_CHANNEL_NAMES = {"1276158258503094414": "🌸祕密花園"}
#: 答案貼出去的時刻＝提問時刻＋實際秒數，但最多 90 秒（劇本每輪至少隔 2 分鐘）
POST_DELAY_CAP = 90


# ── 假的 Discord 物件（只放流程讀得到的屬性） ─────────────────────────────────────
class FakeUser:
    # 名字只有顯示名稱（快照從 log 對回來的）；`member_names_from_guild` 也讀這兩個
    nick = None
    global_name = None

    def __init__(self, uid, display_name, *, bot=False):
        self.id = int(uid)
        self.display_name = display_name
        self.name = display_name
        self.bot = bot
        self.premium_since = None
        self.roles = []

    @property
    def mention(self):
        return f"<@{self.id}>"


class FakeGuild:
    def __init__(self, gid, name, members, me):
        self.id = int(gid)
        self.name = name
        self.members = members
        self.me = me
        self._by_id = {m.id: m for m in [*members, me]}
        self.channels = []
        self.threads = []
        self.stickers = []
        self.emojis = []
        self.premium_subscriber_role = None

    def get_member(self, uid):
        return self._by_id.get(int(uid))


class FakeChannel:
    def __init__(self, cid, name, guild):
        self.id = int(cid)
        self.name = name
        self.guild = guild
        self.parent_id = None
        self._messages: list = []     # 新到舊

    def set_messages(self, newest_first):
        self._messages = newest_first

    async def history(self, limit=100, **_):
        for msg in self._messages[:limit]:
            yield msg


class FakeClient:
    def __init__(self, user):
        self.user = user


class FakeInteraction:
    def __init__(self, *, user, guild, channel, client, created_at, iid):
        self.user = user
        self.guild = guild
        self.guild_id = guild.id
        self.channel = channel
        self.channel_id = channel.id
        self.client = client
        self.created_at = created_at
        self.id = iid


class FakeMedia:
    def __init__(self, url, content_type=""):
        self.url = url
        self.proxy_url = url
        self.width = 498
        self.height = 280
        self.content_type = content_type
        self.flags = None


class FakeEmbed:
    def __init__(self, *, kind, title=None, description=None, url=None, thumbnail=None):
        self.type = kind
        self.title = title
        self.description = description
        self.url = url
        self.thumbnail = thumbnail
        self.image = None
        self.video = None
        self.provider = None
        self.author = None
        self.fields = []


class FakeAttachment:
    """raw 表只記「有附件」，當成一張圖（模型看得到 (圖) 標記；附件是影片時會多標一張）。"""

    def __init__(self, mid):
        self.id = mid
        self.filename = "image.png"
        self.url = f"https://cdn.discordapp.com/attachments/0/{mid}/image.png"
        self.proxy_url = self.url
        self.content_type = "image/png"
        self.size = 100_000
        self.width = 800
        self.height = 600
        self.flags = None

    def is_spoiler(self):
        return False


class FakeSticker:
    def __init__(self, sid, name):
        self.id = int(sid)
        self.name = name


class FakeInteractionMetadata:
    """Discord 附在互動貼的訊息上的互動資料（`Message.interaction_metadata`）：/askai 的回答是那次互動的後續訊息，
    切成幾則的每一則都帶同一份；`original_response_message_id` 是排隊提示那則（只有本人看得到）。"""

    def __init__(self, *, iid, user, original_response_message_id=None):
        self.id = int(iid)
        self.type = discord.InteractionType.application_command
        self.user = user
        self.original_response_message_id = original_response_message_id
        self.interacted_message_id = None
        self.modal_interaction = None
        self.target_user = None
        self.target_message_id = None


class FakeMessage:
    def __init__(self, *, mid, content, author, created_at, channel, mentions=(), stickers=(), attachments=(),
                 embeds=(), interaction_metadata=None):
        self.id = int(mid)
        self.content = content
        self.author = author
        self.created_at = created_at
        self.channel = channel
        self.guild = channel.guild
        self.mentions = list(mentions)
        self.stickers = list(stickers)
        self.attachments = list(attachments)
        self.embeds = list(embeds)
        self.reference = None
        self.edited_at = None
        self.webhook_id = None
        self.flags = None
        self.interaction_metadata = interaction_metadata


def snowflake(dt: datetime, seq: int) -> int:
    """假訊息的 id：照時刻組、低位放固定的高序號，跟真的訊息撞號的機會可忽略；同一份劇本每次組出一樣的 id。"""
    return ((int(dt.timestamp() * 1000) - DISCORD_EPOCH_MS) << 22) | (0x3F0000 + seq % 0xFFFF)


# ── 真實頻道的快照（第一次跑時從資料庫與 log 讀，之後照檔） ───────────────────────
def _local(date_str: str, hhmm: str) -> datetime:
    return datetime.fromisoformat(f"{date_str}T{hhmm}:00").replace(tzinfo=APP_TZ)


def scenario_start(sc: dict) -> datetime:
    """劇本第一則種子訊息的時刻：快照只收這之前的真實訊息。"""
    return _local(sc["simulated_date"], sc["seed_chat"][0]["time"])


def build_snapshot(sc: dict) -> dict:
    """劇本開始前，這個頻道最後一段真實訊息（群友的、bot 的插話與 /askai 回答）與成員名字。全部唯讀。"""
    cutoff = scenario_start(sc)
    channel_id = sc["channel_id"]
    conn = LLMServiceSettings().pgvector_connect()
    conn.set_session(readonly=True, autocommit=True)
    try:
        cur = conn.cursor()
        cur.execute(
            "SELECT message_id, author_id, content, stickers, tenor_gifs, has_attachment, has_embed, created_at,"
            " mentioned_users FROM discord_messages_raw WHERE channel_id = %s AND thread_id IS NULL AND NOT is_deleted"
            " AND created_at < %s ORDER BY created_at DESC LIMIT 120", (channel_id, cutoff))
        raw = [dict(zip(("message_id", "author_id", "content", "stickers", "tenor_gifs", "has_attachment",
                         "has_embed", "created_at", "mentioned_users"), row)) for row in cur.fetchall()]
        oldest = min(r["created_at"] for r in raw)
        cur.execute("SELECT metadata_->>'message_id', text FROM data_discord_messages_index"
                    " WHERE metadata_->>'message_id' = ANY(%s)", ([r["message_id"] for r in raw],))
        vector_text = dict(cur.fetchall())
        cur.execute("SELECT ts, reply_text, reply_message_id FROM ai_interactions WHERE channel_id = %s"
                    " AND ts >= %s AND ts < %s ORDER BY ts", (channel_id, oldest, cutoff))
        ambient = [{"ts": ts.isoformat(), "text": text, "message_id": mid} for ts, text, mid in cur.fetchall()]
        cur.execute("SELECT author_id, count(*) FROM discord_messages_raw WHERE guild_id = %s GROUP BY author_id",
                    (sc["guild_id"],))
        authors = {aid: n for aid, n in cur.fetchall()}
    finally:
        conn.close()
    askai = []
    path = os.path.join(PROD_LOGS, "askai_response_history.jsonl")
    usernames: dict[str, str] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            for line in fh:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                usernames[str(rec.get("user_id"))] = rec.get("username") or ""
                when = datetime.fromisoformat(rec["time"]) if rec.get("time") else None
                if (when and str(rec.get("channel_id")) == channel_id and oldest <= when < cutoff):
                    askai.append({"time": when.isoformat(), "user_id": str(rec["user_id"]), "question": rec["question"],
                                  "reply": rec.get("reply") or "", "error_kind": rec.get("error_kind")})
    return {
        "built_at": datetime.now(APP_TZ).isoformat(), "cutoff": cutoff.isoformat(), "channel_id": channel_id,
        "raw": [{**r, "created_at": r["created_at"].isoformat()} for r in raw],
        "vector_text": vector_text, "ambient": ambient, "askai": askai,
        "names": _names_from_logs(authors, usernames), "authors": authors,
    }


def _names_from_logs(authors: dict, usernames: dict) -> dict:
    """成員的 Discord 顯示名稱：bot 的成員快取讀不到，從近期 prompt log 的「名字#尾碼」對回作者 id（尾碼唯一才算），
    新的 log 蓋掉舊的；/askai 發問者另有 username。"""
    files = sorted(glob.glob(f"{PROD_LOGS}/ambient_prompt.txt*") + glob.glob(f"{PROD_LOGS}/askai_prompt.txt*")
                   + glob.glob(f"{PROD_LOGS}/diary_prompt.txt*"), key=os.path.getmtime)
    line_re = re.compile(r"\] (.+?)#(\d{4,})(?:\(你自己\))?: ")
    map_re = re.compile(r"^- (.+?)#(\d{4,}) 也叫：")
    names = {uid: name for uid, name in usernames.items() if uid in authors and name}
    for path in files:
        with open(path, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                hits = [m for m in (line_re.search(line), map_re.match(line)) if m]
                for m in hits:
                    name, digits = m.group(1), m.group(2)
                    if "]" in name or len(name) > 60:
                        continue
                    ids = [a for a in authors if a.endswith(digits)]
                    if len(ids) == 1:
                        names[ids[0]] = name
    return names


# ── 組頻道內容 ─────────────────────────────────────────────────────────────
_STICKER_RE = re.compile(r"\[貼圖：(.*?)\]")
#: 向量庫存的文字裡的預覽標記：標記開頭照 `preview_marker` 組；標題本身可能有「]」（PTT 的「[鳴潮]」），
#: 所以一段預覽要到下一個標記或結尾才算完
_PREVIEW_HEAD = re.escape(preview_marker([""])[:-1])
_PREVIEW_RE = re.compile(_PREVIEW_HEAD + r"(.*?)\](?= " + _PREVIEW_HEAD + r"|$)", re.S)


class World:
    def __init__(self, sc: dict, snap: dict):
        self.sc = sc
        self.snap = snap
        self.bot = FakeUser(BOT_ID, BOT_NAME, bot=True)
        members: dict[int, FakeUser] = {}
        for uid, name in snap["names"].items():
            members[int(uid)] = FakeUser(uid, name)
        self.cast: dict[str, FakeUser] = {}
        for key, info in sc["members"].items():
            user = members.get(int(info["id"])) or FakeUser(info["id"], info["display_name"])
            user.display_name = info["display_name"]
            user.name = info["display_name"]
            members[user.id] = user
            self.cast[key] = user
        self.cast["bot"] = self.bot
        self.unnamed = sorted(set(snap["authors"]) - set(snap["names"]))
        self.guild = FakeGuild(sc["guild_id"], GUILD_NAME, list(members.values()), self.bot)
        self.channel = FakeChannel(sc["channel_id"], KNOWN_CHANNEL_NAMES.get(sc["channel_id"], "聊天"), self.guild)
        self.client = FakeClient(self.bot)
        person_anchor.refresh([*snap["authors"], *(u.id for u in members.values()), BOT_ID])
        self.base = self._real_messages()

    def member(self, uid) -> FakeUser:
        user = self.guild.get_member(int(uid))
        if user is None:  # 沒有名字的舊成員：照錨點規則留尾碼，不在成員快取裡
            user = FakeUser(uid, f"成員{str(uid)[-4:]}")
        return user

    def _real_messages(self) -> list:
        out = []
        for r in self.snap["raw"]:
            text = self.snap["vector_text"].get(r["message_id"], "")
            stickers = []
            for i, st in enumerate(r.get("stickers") or []):
                found = _STICKER_RE.findall(text)
                label = found[i] if i < len(found) else (f"{st.get('name')}｜{st['description']}"
                                                          if st.get("description") else st.get("name"))
                sticker_cache._sticker_cache[int(st["id"])] = label   # 本伺服器的貼圖描述（bot 啟動時載入的那份）
                stickers.append(FakeSticker(st["id"], st.get("name") or ""))
            embeds = []
            tenor = {preview_text(g.get("title"), g.get("description")): g for g in (r.get("tenor_gifs") or [])}
            previews = _PREVIEW_RE.findall(text) if text else [k for k in tenor if k]
            for p in previews:
                gif = tenor.get(p)
                if gif is not None:
                    embeds.append(FakeEmbed(kind="gifv", title=p, url=gif.get("url"),
                                            thumbnail=FakeMedia(gif.get("url") or "https://tenor.com/x.gif")))
                else:
                    embeds.append(FakeEmbed(kind="rich", title=p))
            out.append(FakeMessage(
                mid=r["message_id"], content=r["content"] or "", author=self.member(r["author_id"]),
                created_at=datetime.fromisoformat(r["created_at"]).astimezone(timezone.utc), channel=self.channel,
                mentions=[self.member(u) for u in (r.get("mentioned_users") or [])], stickers=stickers,
                attachments=[FakeAttachment(r["message_id"])] if r.get("has_attachment") else [], embeds=embeds))
        for i, a in enumerate(self.snap["ambient"]):
            when = datetime.fromisoformat(a["ts"]).astimezone(timezone.utc)
            out.append(FakeMessage(mid=a.get("message_id") or snowflake(when, 9000 + i), content=a["text"],
                                   author=self.bot, created_at=when, channel=self.channel))
        for i, a in enumerate(self.snap["askai"]):
            when = datetime.fromisoformat(a["time"]).astimezone(timezone.utc)
            asker = self.member(a["user_id"])
            reply = a["reply"] if a.get("error_kind") else model_glyphs(a["reply"])
            out += self.answer_posts(asker, a["question"], reply, when, 9500 + i * 10,
                                     iid=snowflake(when - timedelta(seconds=30), 8000 + i))
        return out

    def answer_posts(self, asker, question: str, reply: str, when: datetime, seq: int, *, iid: int) -> list:
        """`_askai_send` 貼出去的樣子：@發問者、問題、回答；超過一則就切段，只有第一段 @。每一則都帶那次互動的資料
        （`iid` 是互動的 id，跟真的一樣早於回答）：正式流程靠它認這是回誰的 /askai、把切開的幾則湊回一題。"""
        public = strip_reply_anchors(reply, self.guild)
        text = "\n".join([asker.mention, f"{ASKAI_QUESTION_LINE} {question}", f"{ASKAI_ANSWER_LINE}：** {public}"])
        parts = [text] if len(text) <= DISCORD_MESSAGE_LIMIT else split_message(text, DISCORD_MESSAGE_LIMIT - 10)
        metadata = FakeInteractionMetadata(iid=iid, user=asker, original_response_message_id=iid + 1)
        return [FakeMessage(mid=snowflake(when + timedelta(milliseconds=k), seq + k), content=part, author=self.bot,
                            created_at=when + timedelta(milliseconds=k), channel=self.channel,
                            mentions=[asker] if k == 0 else [], interaction_metadata=metadata)
                for k, part in enumerate(parts)]

    def scenario_messages(self, upto_round: int) -> list:
        date = self.sc["simulated_date"]
        out = []
        items = [("seed", i, m) for i, m in enumerate(self.sc["seed_chat"])]
        for rnd in self.sc["rounds"]:
            if rnd["id"] <= upto_round:
                items += [(f"r{rnd['id']}", i, m) for i, m in enumerate(rnd.get("inject_before") or [])]
        for tag, i, m in items:
            when = _local(date, m["time"]).astimezone(timezone.utc)
            seq = (0 if tag == "seed" else int(tag[1:]) * 20) + i
            out.append(FakeMessage(mid=snowflake(when, seq), content=m["content"], author=self.cast[m["author"]],
                                   created_at=when, channel=self.channel))
        return out

    def timeline(self, rnd: dict, answers: dict[int, dict]) -> list:
        ask_at = _local(self.sc["simulated_date"], rnd["time"]).astimezone(timezone.utc)
        msgs = [*self.base, *self.scenario_messages(rnd["id"])]
        for rid, rec in sorted(answers.items()):
            if rid >= rnd["id"] or not rec.get("channel_post"):
                continue
            asker = self.cast[rec["asker"]]
            when = datetime.fromisoformat(rec["posted_at"]).astimezone(timezone.utc)
            # 互動 id 跟那一輪 run_round 給的一樣（提問時刻＋輪號）
            asked = datetime.fromisoformat(rec["simulated_at"]).astimezone(timezone.utc)
            msgs += self.answer_posts(asker, rec["question"], rec["reply_sent"], when, 1000 + rid * 10,
                                      iid=snowflake(asked, 7000 + rid))
        msgs = [m for m in msgs if m.created_at <= ask_at]
        return sorted(msgs, key=lambda m: (m.created_at, m.id), reverse=True)


# ── 用量（log_llm_usage 那一行） ──────────────────────────────────────────────
class UsageCapture(logging.Handler):
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record):
        msg = record.getMessage()
        if msg.startswith("llm_usage "):
            self.lines.append(msg)

    def take(self, trace: str) -> list[dict]:
        mine = [ln for ln in self.lines if f" trace={trace} " in ln]
        self.lines = [ln for ln in self.lines if ln not in mine]
        return [dict(kv.split("=", 1) for kv in ln.split()[1:] if "=" in kv) for ln in mine]


# ── 讀圖：只附已經讀好的字 ─────────────────────────────────────────────────────
async def stored_only_images(cog: LLMCommands, trace_id: str):
    """跟正式流程同一個 `ImageReadSession`（規則、工具照讀字模型在不在），但讀全文時只附資料庫裡存好的字：
    不下載、不叫讀字模型、不寫 image_texts，也不跑建表語句。讀字模型不在時正式流程會給主模型讀圖工具（會寫資料庫），這裡不給。"""
    if switches.current().askai_image_read_mode != "on":
        return None, {"mode": "off"}
    images = cog._image_reading()
    images._store._ready = True          # 表已在正式庫：不跑 CREATE／ALTER
    ocr = cog.llm_service.resolve_ocr_model()
    loaded = await cog.llm_service.model_loaded(ocr) if ocr else None
    session = ImageReadSession(images, ocr_model=ocr if loaded else None, settings=IMAGE_SETTINGS, trace=trace_id)
    note = {"mode": "stored_only", "ocr_model": ocr, "ocr_loaded": loaded}
    if session.tools is not None:
        note["dropped_tool"] = session.tools.name   # 讀圖工具會叫模型讀新圖、寫資料庫
        session.tools = None

    async def attach(doc):
        doc_id = str(doc.get("id") or "")
        if not doc_id or int(doc.get("page") or 1) != 1:
            return doc
        started = time.perf_counter()
        record = {"tool": "fetch", "id": doc_id, "stored_only": True}
        try:
            reading = await images.stored(doc_id)
            text, img_note = session._format(doc_id, reading, pending_note=None)
            record.update(_reading_record(reading))
            if text:
                doc["image_text"] = text
            if img_note:
                doc["image_note"] = img_note
        except Exception as exc:  # 邊界：跟正式流程一樣，讀圖出錯不影響讀全文
            record["error"] = f"{type(exc).__name__}: {exc}"[:200]
            doc["image_note"] = "這篇文章的圖這次沒讀到。"
        record["elapsed_ms"] = int((time.perf_counter() - started) * 1000)
        session.calls.append(record)
        return doc

    session.attach = attach
    return session, note


# ── 一輪 ─────────────────────────────────────────────────────────────────
def _screen(guild, ids):
    """網搜查詢字的名字檢查：`_member_name_screen` 那份（假 guild 的成員＋在場的人的暱稱），再加 bot 匯出給 search-mcp
    的全伺服器名字片段（假 guild 只有 log 裡找得到名字的成員）。"""
    parts = None

    async def screen(query):
        nonlocal parts
        if parts is None:
            parts = set(await name_parts_for(guild, ids)) | set(exported_name_parts() or [])
        return query_names_member(query, parts)

    return screen


def _tool_calls(messages: list) -> list[dict]:
    results = {m.get("tool_call_id"): m.get("content") for m in messages if m.get("role") == "tool"}
    calls = []
    for m in messages:
        for call in m.get("tool_calls") or []:
            fn = call.get("function") or {}
            out = results.get(call.get("id")) or ""
            calls.append({"name": fn.get("name"), "arguments": fn.get("arguments"),
                          "result_chars": len(out), "result_head": out[:600]})
    return calls


def _strip_images(messages: list) -> list:
    return [{k: (f"<{len(v)} images>" if k == "images" else v) for k, v in m.items()} for m in messages]


async def run_round(args, world: World, cog: LLMCommands, rnd: dict, answers: dict, usage: UsageCapture,
                    overrides: dict, stem: str) -> dict:
    asker = world.cast[rnd["asker"]]
    ask_local = _local(world.sc["simulated_date"], rnd["time"])
    ask_at = ask_local.astimezone(timezone.utc)
    world.channel.set_messages(world.timeline(rnd, answers))
    interaction = FakeInteraction(user=asker, guild=world.guild, channel=world.channel, client=world.client,
                                  created_at=ask_at, iid=snowflake(ask_at, 7000 + rnd["id"]))
    trace_id = f"ask-{str(asker.id)[-4:]}-eval-{stem}-r{rnd['id']}"
    question = rnd["question"]
    started = time.monotonic()
    record = {"id": rnd["id"], "label": stem, "category": rnd.get("category"), "question": question,
              "asker": rnd["asker"], "simulated_at": ask_local.isoformat(), "trace_id": trace_id,
              "variant": {k: v for k, v in overrides.items() if v}, "dry_run": bool(args.dry_run),
              "asks_about_picture": asks_about_a_picture(question), "asks_about_deleted": asks_about_deleted([question])}

    inputs = await cog._askai_gather(interaction, question, None, trace_id=trace_id, option=[],
                                     budget=_askai_budget(), model=None)
    if overrides.get("system_file"):
        inputs.system_prompt = overrides["system_text"]
    if overrides.get("extra_system"):
        inputs.system_prompt = f"{inputs.system_prompt}\n\n{overrides['extra_text']}"
    evidence = (overrides.get("evidence") or {}).get(str(rnd["id"]))
    if evidence:
        inputs.knowledge = [*(inputs.knowledge or []), *evidence]

    llm = cog.llm_service
    target_model = inputs.model
    target_think = llm.resolve_request_think()
    allowed = tool_access.allowed_tools("askai", _tool_audience(asker))
    intel_mode = switches.current().askai_intel_search_mode
    if not tool_access.local_names(allowed) & _INTEL_TOOLS:
        intel_mode = "off"
    intel_meta: dict = {"mode": intel_mode}
    web_tools = chat_tools = image_session = None
    image_note: dict = {}
    if not args.no_tools:
        if intel_mode == "on" and _READ_IMAGES in allowed:
            image_session, image_note = await stored_only_images(cog, trace_id)
        if switches.current().askai_web_search_mode == "tool" and INTERNET_SEARCH_TOOL in allowed:
            # 跟正式的 /askai 同一條路：請 search-mcp 查；不給記帳對象，SearXNG 壞了也不接 Claude 網搜備援
            web_tools = WebSearchTools(settings=WEB_SETTINGS, screen=_screen(world.guild, [asker.id]),
                                       search=remote_web_search())
        if switches.current().askai_chat_search_mode == "on" and _CHAT_SEARCH in allowed:
            chat_tools = ChatSearchTools(
                settings=CHAT_SEARCH_SETTINGS, member_names=member_names_from_guild(world.guild),
                channel_names=KNOWN_CHANNEL_NAMES, allowed_channel_ids=None, self_id=str(BOT_ID),
                pending_deleted=pending_deleted_ids)
    image_tools = image_session.tools if image_session is not None else None
    reply_kwargs = dict(
        prompt=inputs.llm_question, system=inputs.system_prompt, chat_context=inputs.chat_context,
        bot_history=inputs.bot_history, persona_context=inputs.persona_context, target_profiles=inputs.target_profiles,
        web_context=inputs.web_context, deleted_messages=inputs.deleted_messages, knowledge_context=inputs.knowledge,
        images=inputs.image_payload, image_note=inputs.image_note, model=target_model, think=target_think,
        asker_profile=inputs.asker_profile, asker_display_name=inputs.asker_display_name,
        bot_display_name=bot_anchor(world.guild, world.client), keep_alive="1h",
        today=today_label(ask_local, with_time=True), max_tokens=args.max_tokens or ASKAI_SETTINGS.answer_max_tokens,
        timeout=ASKAI_SETTINGS.answer_timeout_seconds)
    declared: list = []     # 給模型的工具宣告：messages 裡沒有，重放最後一步要照這份

    async def generate(tool_runner=None):
        offered = _offers(tool_runner, image_tools)
        declared[:] = list(tool_runner.tools) if tool_runner is not None else []
        if args.dry_run:
            use = tool_runner is not None and bool(tool_runner.tools)
            ctx = {k: v for k, v in reply_kwargs.items()
                   if k not in ("prompt", "system", "model", "think", "keep_alive", "max_tokens", "timeout")}
            bundle = llm.prompt_bundle(reply_kwargs["prompt"], reply_kwargs["system"],
                                       tool_instructions=getattr(tool_runner, "instructions", "") if use else "",
                                       has_tools=use, **ctx)
            return GenerateReplyResult(reply="(dry-run)", prompt_record_log=bundle.prompt_record_log,
                                       messages_sent=bundle.messages, error_kind="dry_run")
        return await llm.generate_reply(
            **reply_kwargs, trace_id=trace_id, tool_runner=tool_runner,
            max_tool_rounds=INTEL_SETTINGS.max_tool_rounds + (IMAGE_SETTINGS.extra_tool_rounds if offered else 0),
            separate_tools=frozenset(t["function"]["name"] for t in image_tools.tools) if offered else frozenset(),
            separate_rounds=IMAGE_SETTINGS.image_tool_rounds if offered else 0,
            after_limit_tools=frozenset({FETCH_TOOL}), after_limit_rounds=INTEL_SETTINGS.fetch_rounds_after_limit)

    with collect_reasoning() as thoughts:
        if args.no_tools:
            coro = generate(None)
        else:
            coro = run_with_intel(
                generate, question=inputs.resolved_question, enabled=intel_mode == "on", meta=intel_meta,
                allowed=allowed, settings=INTEL_SETTINGS,
                also=[t for t in (web_tools, chat_tools) if t is not None],
                with_intel=[image_tools] if image_tools is not None else [],
                after_fetch=image_session.attach if image_session is not None else None,
                after_fetch_rules=image_session.fetch_rules if image_session is not None else "")
        try:
            result = await asyncio.wait_for(coro, args.round_timeout)
        except asyncio.TimeoutError:
            result = GenerateReplyResult(reply="⚠️ （評估腳本）這輪超過時間上限，已中止。", prompt_record_log="",
                                         messages_sent=[], error_kind="harness_timeout")
    elapsed = time.monotonic() - started

    reply = result.reply if result.error_kind else model_glyphs(result.reply)
    reply_sent = strip_reply_anchors(reply, world.guild, mention_ids=inputs.mention_anchors.keys())
    posted_at = ask_local + timedelta(seconds=min(elapsed, POST_DELAY_CAP))
    discord_items = inputs.discord_context or []
    record.update({
        "reply": result.reply, "reply_sent": reply_sent, "error_kind": result.error_kind,
        "error_detail": result.error_detail, "elapsed_s": round(elapsed, 1), "model": target_model,
        "think": target_think, "generation": common.generation(llm, target_model),
        "reasoning": list(thoughts), "usage": usage.take(trace_id),
        "tool_calls": _tool_calls(result.messages_sent),
        "intel": {"connected": intel_meta.get("connected"), "calls": intel_meta.get("calls") or []},
        "web_calls": web_tools.calls if web_tools is not None else None,
        "chat_calls": chat_tools.calls if chat_tools is not None else None,
        "images": {**image_note, "calls": image_session.calls if image_session is not None else []},
        "discord_meta": {k: v for k, v in (inputs.discord_meta or {}).items() if k != "retrieval_debug"},
        "rerank_scores": [(row.get("score"), row.get("content", "")[:60])
                          for row in (inputs.discord_meta.get("retrieval_debug") or {}).get("reranked", [])][:30],
        "relevant_lines": [it["content"] for it in discord_items
                           if it.get("message") is not None and not it.get("latest_window")],
        "chat_lines": len(inputs.chat_context or []), "bot_history": inputs.bot_history,
        "rag_meta": inputs.rag_meta, "persona_lines": [ln[:80] for ln in inputs.persona_context or []],
        "knowledge": inputs.knowledge, "image_note_text": inputs.image_note,
        "llm_question": inputs.llm_question, "max_tokens": reply_kwargs["max_tokens"],
        "posted_at": posted_at.isoformat(),
        "channel_post": not args.dry_run and result.error_kind != "harness_timeout",
    })
    base = os.path.join(os.path.dirname(args.out), stem)
    with open(f"{base}-r{rnd['id']}-tools.json", "w", encoding="utf-8") as fh:
        json.dump(declared, fh, ensure_ascii=False, indent=1)
    with open(f"{base}-r{rnd['id']}-prompt.txt", "w", encoding="utf-8") as fh:
        fh.write(result.prompt_record_log or "")
    with open(f"{base}-r{rnd['id']}-messages.json", "w", encoding="utf-8") as fh:
        json.dump(_strip_images(result.messages_sent), fh, ensure_ascii=False, indent=1)
    return record


def _parse_rounds(text: str, total: list[int]) -> list[int]:
    if not text:
        return total
    out: list[int] = []
    for part in text.split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            out += list(range(int(a), int(b) + 1))
        elif part.strip():
            out.append(int(part))
    return [r for r in dict.fromkeys(out) if r in total]


def _load_snapshot(path: Path, sc: dict) -> dict:
    """照檔讀快照，沒有就從資料庫與正式 log 建一份存起來；快照跟劇本的頻道或開始時刻對不上就停。"""
    if not path.exists():
        snap = build_snapshot(sc)
        path.write_text(json.dumps(snap, ensure_ascii=False), encoding="utf-8")
        return snap
    snap = json.loads(path.read_text(encoding="utf-8"))
    start = scenario_start(sc).isoformat()
    if snap.get("cutoff") != start or snap.get("channel_id", sc["channel_id"]) != sc["channel_id"]:
        sys.exit(f"快照 {path} 是頻道 {snap.get('channel_id')} 在 {snap.get('cutoff')} 之前的，劇本是頻道 "
                 f"{sc['channel_id']} 從 {start} 開始：換一個 --snapshot 路徑讓它重建")
    return snap


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--scenario", required=True, help="劇本：private/<名字>.json，或絕對路徑")
    ap.add_argument("--label", required=True, help="輸出 reports/<標籤>.jsonl 與每輪的 prompt／messages／tools")
    ap.add_argument("--rounds", default="", help="例：1-5、3、1,4,7-9；輸出已有的輪跳過")
    ap.add_argument("--only", type=int, default=None, help="只跑這一輪")
    history = ap.add_mutually_exclusive_group()
    history.add_argument("--history-from", default=None,
                         help="前幾輪的回答從這份拿（標籤或 jsonl 的絕對路徑），這份輸出自己已有的優先")
    history.add_argument("--history-only-from", default=None,
                         help="每輪的前文都只從這份拿，這次跑出來的不接給後面幾輪（A/B 一輪一輪補跑用）")
    ap.add_argument("--drop-thinking", action="store_true",
                    help="工具輪要叫工具的 assistant 訊息不帶那一步的思考（對照組；正式的做法是帶）")
    ap.add_argument("--system-file", default=None, help="整份換掉系統提示詞（工具規則、安全規則、發問者資料照樣接在後面）")
    ap.add_argument("--extra-system", default=None, help="接在系統提示詞（人設那幾層）最後")
    ap.add_argument("--evidence-file", default=None, help='JSON {"輪號": ["行", ...]}：放進那一輪 user 段的 <knowledge>')
    ap.add_argument("--no-tools", action="store_true")
    ap.add_argument("--max-tokens", type=int, default=None, help="換掉 /askai 的輸出上限（思考＋回答）")
    ap.add_argument("--dry-run", action="store_true",
                    help="不叫主模型，也不算向量與重排（相關訊息只剩 BM25）：只檢查組出來的提示詞")
    ap.add_argument("--snapshot", default="snapshot", help="真實頻道快照（private/<名字>.json 或絕對路徑）；沒有就建一份")
    ap.add_argument("--round-timeout", type=float, default=600.0, help="一輪（含工具輪）的上限秒數")
    args = ap.parse_args()
    if not args.dry_run:
        common.refuse_maintenance()
    out = common.report_path(args.label)
    out.parent.mkdir(parents=True, exist_ok=True)
    args.out = str(out)
    stem = out.name.removesuffix(".jsonl")
    done = common.load_records(out)
    # 前文的來源不對就先停：開跑後才發現等於白跑一整批
    answers, pinned = common.starting_history(done, history_from=args.history_from,
                                              history_only_from=args.history_only_from)

    common.keep_backend_options()
    logging.getLogger("services.llm_service").setLevel(logging.INFO)
    usage = UsageCapture()
    logging.getLogger("services.llm_service").addHandler(usage)

    sc = json.loads(common.private_path(args.scenario).read_text(encoding="utf-8"))
    snap = _load_snapshot(common.private_path(args.snapshot), sc)
    world = World(sc, snap)
    print(f"快照：真實訊息 {len(snap['raw'])} 則（{snap['raw'][-1]['created_at'][11:16]}～{snap['raw'][0]['created_at'][11:16]}）、"
          f"bot 插話 {len(snap['ambient'])} 則、今天的 /askai {len(snap['askai'])} 則、有名字的成員 {len(snap['names'])}"
          f"／{len(snap['authors'])}", flush=True)

    overrides: dict = {"system_file": args.system_file, "extra_system": args.extra_system,
                       "evidence_file": args.evidence_file, "no_tools": args.no_tools, "max_tokens": args.max_tokens,
                       "carry_thinking": not args.drop_thinking, "history_from": args.history_from,
                       "history_only_from": args.history_only_from}
    if args.system_file:
        overrides["system_text"] = Path(args.system_file).read_text(encoding="utf-8")
    if args.extra_system:
        overrides["extra_text"] = Path(args.extra_system).read_text(encoding="utf-8").strip()
    if args.evidence_file:
        overrides["evidence"] = json.loads(Path(args.evidence_file).read_text(encoding="utf-8"))

    if args.dry_run:
        context_retriever._build_vector_rank = lambda **_: {}
        context_retriever._vector_profile_route = lambda *a, **k: []
        LC._askai_reranker = lambda: None

    cog = LLMCommands.__new__(LLMCommands)
    cog.bot = world.client
    cog.llm_service = LLMService()
    cog._document_images = None

    all_ids = [r["id"] for r in sc["rounds"]]
    todo = [args.only] if args.only is not None else _parse_rounds(args.rounds, all_ids)
    by_id = {r["id"]: r for r in sc["rounds"]}
    missing = [rid for rid in range(1, min(todo or [1])) if rid not in answers]
    if missing:
        print(f"注意：第 {missing} 輪沒有回答可以放進頻道歷史", flush=True)
    thinking = common.drop_thinking() if args.drop_thinking else contextlib.nullcontext()
    with open(out, "a", encoding="utf-8") as fh, thinking:
        for rid in todo:
            if rid in done:
                print(f"r{rid} 已有，跳過", flush=True)
                continue
            if not args.dry_run:
                await common.wait_out_maintenance(f"r{rid}")
            try:
                rec = await run_round(args, world, cog, by_id[rid], answers, usage, overrides, stem)
            except Exception as exc:  # 邊界：一輪出錯記在那一輪，其他輪照跑
                log.exception("r%s 出錯", rid)
                rec = {"id": rid, "label": stem, "question": by_id[rid]["question"], "asker": by_id[rid]["asker"],
                       "error_kind": f"harness_exception:{type(exc).__name__}", "error_detail": str(exc)[:500],
                       "channel_post": False, "dry_run": bool(args.dry_run)}
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            if common.remembers(rec, pinned=pinned):
                answers[rid] = rec
            tools = [c["name"] for c in rec.get("tool_calls") or []]
            print(f"r{rid} {rec.get('elapsed_s')}s err={rec.get('error_kind')} tools={tools} "
                  f"reply={(rec.get('reply_sent') or '')[:100]!r}", flush=True)


if __name__ == "__main__":
    asyncio.run(main())
