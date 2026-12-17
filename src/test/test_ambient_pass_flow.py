"""守的底線：插話的單次評估（`_run_one_ambient_pass`）從閘門到送出的行為不因拆段而改變。

斷言使用者看得到的事：哪些情況不勞動模型、模型回了什麼就送到哪裡（reply 還是裸送）、送出後
冷卻與額度怎麼算、接續怎麼武裝、互動紀錄記了什麼。模型與 Discord 都是假的，只有 ambient_reply
本身是真的。
被點名時回覆觸發那則送不出去，不論什麼錯都改發頻道；log 分得出是那則已刪還是別的送出錯誤。
另守：查詢工具有就交給模型（一輪、插話的提醒、不退回不帶工具的呼叫），沒有就跟原本一樣；今天的日期一起送；
被 @ 才有輸出上限；夾著工具呼叫原文的回答不送；回覆不 @ 任何人；
被點名的回覆超過 Discord 一則的上限就切成幾則（`_deliver`）：只有第一則掛回覆、其餘直接發在頻道，接話與插話紀錄照第一則、
講完話的時刻照最後一則（送到一半進來的 @ 下一輪補抓得到她後面幾則），程式碼框與暴雷跨段照樣完整，後面幾則送不出去時
已貼出的照樣算送出；放得進一則（含來源）就整則送、不切；自發的只送第一段，連來源整則放得進一則、暴雷照樣成對，
插話紀錄與掛錯人檢查只看那一段；
用到 Claude 網搜備援的回覆最後附一行來源（切成幾則時只在最後一則），插話紀錄留原句；SearXNG 查到的不附；
模型照抄的「名字#尾碼」送出前只留名字（認整個伺服器的成員加 bot 自己，不只這一輪講過話的），插話紀錄記的也是拿掉後的
（參考句與日記從紀錄裡挑，留著會被學回去）；不是任何人尾碼的編號照留；
最新這則 @ 的人要傳進人物卡檢索與回憶對象（給模型看的文字已把 @ 換成名字，從那裡抓不到）。
一輪最多給模型 3 張圖（動圖算一張、最多 1 張，那張照樣帶全部的幀），收滿或抓不到兩張就不再抓（手上已有的照收，沒去抓的照樣標沒抓到）：最新那則 → 被回覆那則 →
回覆鏈再往前（只追一小時內、最多 6 則，近的優先）→ 這則打了 @ 的人一小時內貼的圖（被點名或在問圖才收；@ 她、@ 自己、
回覆時自動加的 @ 不算；只收貼的圖、不收預覽；聊天紀錄裡、前面收到的（他回覆的那則、回覆鏈上的，沒抓到也算）都沒有
他貼的圖才往前讀一次頻道，幾個人沒圖也只讀一次、只找沒圖的人、連聊天紀錄最多到觸發那則之前第 tagged_history_limit 則、
剛好一小時前的也算，聊天紀錄裡的先收、收滿了不讀、讀不到照常回話，清單寫成更早的一則）→ 發話的人緊接在前面連著貼的圖
（沒人回覆也收；中間換人講話、超過一小時就不算；bot 替他轉的連結不算換人）→ 聊天紀錄裡被人回覆過的圖
（近的優先；沒人回覆的不收）→ 聊天紀錄裡的行回覆的、已經捲出聊天紀錄的圖（一小時內、發話的人有參與；
只看 Discord 跟著回覆附上的那則，不另外讀；bot 的自動轉貼不算有人回覆）。
被人回覆過的圖要發話的人有參與才收（他貼的、他回覆過、或回覆過別人對它的回覆）；被點名時，他這句話在問圖也算，
只是叫它、講別的事不算；他剛貼的、他 @ 的人貼的有圖（沒抓到也算）就不算，他這則、他回覆的那則的圖沒抓到照樣算。
自發插話的圖片清單：一張圖只拿來回貼它、回覆過它、沿著回覆接著講，或 @ 了貼它的人。
自己貼的圖沒抓到時，補上的舊圖要標明是更早的一則。
回覆鏈上是它自己的話：先附它當時對著講的那一則的圖（查互動紀錄；它的自動轉貼、別人的話不查）。
讀聊天紀錄前先等最新那則、與群友在同一個頻道它前面幾秒內剛貼的連結長出預覽：讀回來的聊天紀錄之後不會再變，
先貼連結再 @ 她的那則，聊天紀錄那行才有預覽、貼成網址的圖那行才有 (圖)、剛貼的那組才收得到；從最新那則貼出算起
最多等 3 秒，放了一陣子的不等。
貼成網址的圖（Discord 把貼上的網址直接顯示成那張圖）算那則貼的圖：各組照貼的圖收（被 @ 的人在聊天紀錄裡貼過就不往前讀、
往前讀到的也收、最新那則、被回覆那則的算「貼的」不算預覽、只抓一次），等完才長出來的照樣收（排在被回覆那則前面）、抓不到照樣標；
沒收到的照「這次沒附」講；同一個網址連貼幾則只抓一次、另外幾則不佔額度、不說成沒附；GIF 面板的圖照動圖算（一輪只收一張動圖）；抓不到兩張就不再抓；自發插話的內容閘照舊只認附件（只貼圖片網址的不叫醒她）。
推特 GIF 的轉檔網址（Discord 顯示成會動的 avif、模型看不懂）也算那則貼的動圖：只抓網址裡那支 mp4、拆成幾幀送給模型，清單寫成貼的動圖。
真的抓網址的那一層（`vision_image.fetch`）預設換成記下來、回抓不到的假函式：哪個測試忘了換也不會連外網；要抓得到的測試自己換 `self.network`。
被回覆那則、最新那則的圖（附件、連結預覽）抓不到時，在那則後面標「（這張圖沒抓到）」，模型才不會自己編看不到的理由；
被回覆那則不在聊天紀錄裡、它貼的圖被名額擋下時，在它後面講沒看到（在聊天紀錄裡的照清單講、沒抓到的照「沒抓到」講，都不重複）；
聊天紀錄外那幾則（回覆鏈再往前的、被 @ 的人更早貼的、聊天紀錄裡的行回覆的）抓不到時，在最新那則後面講是誰幾點貼的、
怎麼找到的、聊天紀錄裡哪幾行回覆它、那則寫什麼。
有附圖就給圖片清單：每張是誰、在哪一則貼的（發問的這則／聊天紀錄第幾行／更早的一則）、動圖是同一張的幾幀、
預覽與貼文的圖不說成群友貼的、聊天紀錄裡哪幾行的圖沒附；沒附圖就沒有清單。
被點名時才帶這個頻道最近被刪的訊息（查觸發那則所在的頻道；最新那句、被回覆那句、最近幾行聊天交去判斷有沒有人問），
自發插話不帶；近況交給改過訊息的附註。
生成連續失敗 3 輪通知群主一次（還在壞不重送、文字照最新的輪數、照失敗的種類講去哪裡看原因），成功一輪（含她選擇不開口）
就歸零、通知過的講一聲恢復；逾時與撞長度上限不算失敗、也不把前面的失敗清掉；面板看得到最近一次失敗是多久前。
重測照插話的模型與思考強度送一題（拿顯示卡等有上限、不自癒），成功就歸零；沒寫出字算壞；等不到顯示卡、太慢（逾時、
撞長度上限）、插話沒在運作都算沒測到、不歸零。
"""
import asyncio
import base64
import copy
import io
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import discord  # noqa: E402

import psycopg2  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.ambient import ambient_insult, ambient_reply, ambient_search, ambient_style_lines  # noqa: E402
from llm.storage import ai_interactions_store, deleted_and_edited  # noqa: E402
from llm.ambient.ambient_hooks import HookDecision  # noqa: E402
from llm.preprocess import chat_line, vision_image  # noqa: E402
from llm.preprocess.vision_image import VisionFetch  # noqa: E402
from llm.prompt.answer_line import has_redraft  # noqa: E402
from services import llm_service  # noqa: E402
from utils.safe_fetch import Fetched  # noqa: E402
from sys_settings import switches  # noqa: E402
from sys_settings.switches import Switches  # noqa: E402
from utils import owner_alerts  # noqa: E402

BOT_ID = 1385591938438135848
BOT_USER = SimpleNamespace(id=BOT_ID, bot=True, display_name="琇紫", name="琇紫")
SPEAKER = 430244604688990212
EARLIER_AUTHOR = 537251366008127489
BYSTANDER = 611111111111111111
MENTIONED = 622222222222222222      # 觸發那則打了 @ 的人
GUILD_ID = 1
CHANNEL_ID = 4242
NOW = datetime(2026, 10, 7, 12, 0, tzinfo=timezone.utc)
#: 真的 `fetch_for_vision`：推特 GIF 的轉檔網址走真的抓法（網路與拆幀在那個測試裡換成假的）
_REAL_FETCH_FOR_VISION = vision_image.fetch_for_vision
#: 真的貼進群裡過的一則：在回答裡更正用字，再附「（重寫）」與第二版
REDRAFTED = ("#21\n"
             "PTT 跟巴哈已經有人在寫簡評了，地圖、劇情、演出都在稱，被嫌最多的是戰鬥。注死還早，"
             "这款比較像吵得熱熱鬧鬧然後自己慢慢涼——嗯，繁體，这款改成這款。\n\n"
             "（重寫）\n"
             "PTT 跟巴哈已經有人在寫簡評了，地圖、劇情、演出都在稱，被嫌最多的是戰鬥。注死還早，"
             "這款比較像吵得熱熱鬧鬧，然後自己慢慢涼。")


def _http_error(text="Unknown message"):
    return discord.HTTPException(SimpleNamespace(status=400, reason="Bad"), text)


def _discord_error(status, code, message, errors=None):
    """Discord 回的錯誤（discord.py 照回應的 JSON 組 code 與 text）。"""
    return discord.HTTPException(SimpleNamespace(status=status, reason="x"),
                                 {"code": code, "message": message, **({"errors": errors} if errors else {})})


def _hook(passed=True, explore=False, veto=None, signals=None):
    return HookDecision(passed=passed, score=1.0, prob=0.9 if passed else 0.1,
                        features={}, veto=veto, explore=explore, signals=signals)


class _Message(SimpleNamespace):
    """像 discord.Message 的假物件：reply／channel.send／add_reaction 都是可檢查的 AsyncMock。"""


def _att(mid, index=0, name=None):
    """一張貼上去的圖；網址記著是哪一則的第幾張，假的抓圖照它找 `self.images`。"""
    return SimpleNamespace(filename=name or f"{mid}.png", size=10, url=f"att://{mid}/{index}")


def _preview(picture, *, title="影片標題", url="https://example.com/v/1"):
    """Discord 幫連結抓到的預覽，帶一張縮圖。"""
    return SimpleNamespace(url=url, title=title, description=None, image=None,
                           thumbnail=SimpleNamespace(url=picture, proxy_url=None, width=None, height=None))


GIF_URL = "https://cdn.discordapp.com/attachments/1/2/cat.gif"
GIF_THUMB = "https://media.discordapp.net/attachments/1/2/cat.gif?ex=1&is=2&hm=3&"
SHOT_URL = "https://cdn.discordapp.com/attachments/1/2/shot.png"
SHOT_THUMB = "https://media.discordapp.net/attachments/1/2/shot.png?ex=1&is=2&hm=3&"


def _linked(picture=GIF_THUMB, *, url=GIF_URL, kind="image", title=None):
    """貼成網址的圖：Discord 把貼上的網址（`url`）直接顯示成那張圖的嵌入，縮圖網址是 `picture`（假的抓圖照它找
    `self.preview_frames`）；.gif 的標成會動。GIF 面板的（gifv）跟 Discord 給的一樣：縮圖是 .webp、沒標會動、沒標格式。"""
    moving = picture.split("?")[0].endswith(".gif")
    return SimpleNamespace(type=kind, url=url, title=title, description=None, image=None,
                           thumbnail=SimpleNamespace(url=picture, proxy_url=None, width=None, height=None,
                                                     content_type=(None if kind == "gifv" else
                                                                   "image/gif" if moving else "image/png"),
                                                     flags=SimpleNamespace(animated=moving)))


def _message(content="今天抽卡又歪了啦", *, author_id=SPEAKER, mid=7001, attachments=(), reference=None,
             created_at=NOW, embeds=()):
    attachments = [att if getattr(att, "url", None) else _att(mid, index, att.filename)
                   for index, att in enumerate(attachments)]
    guild = SimpleNamespace(id=GUILD_ID, me=SimpleNamespace(id=BOT_ID, display_name="琇紫", name="琇紫"),
                            emojis=[])
    return _Message(
        content=content, id=mid, reference=reference, mentions=[], stickers=[], attachments=list(attachments),
        embeds=list(embeds),
        author=SimpleNamespace(id=author_id, bot=False, display_name="某人", name="某人"),
        guild=guild,
        channel=SimpleNamespace(id=CHANNEL_ID, send=mock.AsyncMock(return_value=SimpleNamespace(id=9001))),
        created_at=created_at,
        reply=mock.AsyncMock(return_value=SimpleNamespace(id=9002)),
        add_reaction=mock.AsyncMock(),
    )


class PassFlowTests(unittest.TestCase):
    """單次評估：閘門 → 脈絡 → 模型 → 送出 → 記帳。"""

    def setUp(self):
        ambient_reply._PROC_STATE.clear()
        self.addCleanup(ambient_reply._PROC_STATE.clear)
        self._reset_failures()
        self.addCleanup(self._reset_failures)
        self.bot = SimpleNamespace(user=BOT_USER, ambient_tracker={})
        self.tracker = {"last_ts": 0.0, "hour_start": time.monotonic(), "hour_count": 0}
        self.bot.ambient_tracker[CHANNEL_ID] = self.tracker
        self.llm = SimpleNamespace(generate_reply=mock.AsyncMock(
            return_value=SimpleNamespace(reply="#1\n好喔", error_kind=None, prompt_record_log="PROMPT")))
        self.record_interaction = mock.AsyncMock()
        self.debug_writes = []
        self.skips = []
        self.stream_busy = False
        self.foreground_active = False
        self.hook = _hook()
        self.replied = None
        self.chain = {}            # id → 那則用回覆功能回的訊息（被回覆那則再往前）
        self.looked_up = []        # 往回讀過哪些訊息的回覆對象
        self.earlier = None
        self.window = []           # 聊天紀錄視窗裡的訊息，照順序是 #1、#2…（給了就不看 earlier）
        self.chat_lines = ["#1 [12:00] 某人: 前一句"]   # 聊天紀錄那幾行的文字
        self.media = {}            # id → (notes, imgs)
        self.media_grow = {}       # id → 查 X 貼文那時才長出來的預覽（等預覽等完之後才到的）
        self.images = {}           # id → 那則每張附件抓到的圖（一張是字串，動圖是幾幀的清單）；沒列的就是沒抓到
        self.fetched = []          # 真的去抓了哪些網址
        self.preview_frames = {}   # 預覽縮圖的網址 → 抓到的圖
        self.said_about = {}       # 它的某句話（訊息 id）→ 當時觸發它的那則的 id（互動紀錄）
        self.asked_about = []      # 查過哪幾句話的互動紀錄
        self.by_id = {}            # 用 id 還讀得到的訊息
        self.older = []            # 聊天紀錄視窗之前的訊息，照時間舊到新（往前找被 @ 的人的圖時讀）
        self.history_calls = []    # 往前讀頻道紀錄時給的參數
        self.history_error = None  # 往前讀時丟的錯
        self.rest_window = None    # 給了就照真的讀聊天紀錄：讀回來的是讀的那一刻的複本，跟 REST 一樣之後長出的預覽不在上面
        self.sleeps = []           # 等預覽時睡了幾次
        self.network = self._no_network     # 真的抓網址的那一層（`vision_image.fetch`）；要抓得到的測試自己換
        self.network_asked = []    # 預設的那一層被問過哪些網址
        self.grow = {}             # 等預覽時第幾次睡完，哪幾則長出什麼預覽：[(訊息, 預覽們)]
        self.now = NOW             # 現在的時刻：觸發那則多半是 NOW 貼的，等於剛貼
        self.grudges = {}
        self.persona_cards = None
        self.memory_lines = None
        self.tag_lines = None
        self.style_refs = mock.AsyncMock(return_value=None)
        self.style_lines = mock.AsyncMock(return_value=None)
        self.style_lines_on = False
        self.search_tools = None
        self.deleted = ["[11/11 20:57] 某人#0001【已刪，發出後 2 秒刪掉】: 打錯了"]
        self.deleted_calls = []
        self.aliases = {}          # user_id 字串 → 自介、印象登記的暱稱
        self.alias_lookups = []    # 查過哪些人的暱稱（伺服器, 哪些人）
        self.paused = False        # 開關 ambient_reply_mode 是 off（不換的話會讀正式的開關檔）

    @staticmethod
    def _reset_failures():
        """生成連續失敗的計數與群主警報是模組層級的：每個測試前後清乾淨。"""
        ambient_reply._failure_streak, ambient_reply._last_failure = 0, None
        owner_alerts.reset()

    async def _no_network(self, session, url, **_kwargs):
        self.network_asked.append(url)
        return Fetched(None, "測試不連外網", "gone", 404)

    def _lookup_aliases(self, guild_id, user_ids):
        self.alias_lookups.append((guild_id, sorted(user_ids)))
        return {str(u): list(self.aliases[str(u)]) for u in user_ids if str(u) in self.aliases}

    def _model_says(self, reply, error_kind=None):
        self.llm.generate_reply.return_value = SimpleNamespace(
            reply=reply, error_kind=error_kind, prompt_record_log="PROMPT")

    def _run(self, message, *, directed=False, followup=False, burst=None):
        async def _fetch(msg, thread_map=None):
            if thread_map is not None:
                window = self.window or ([self.earlier] if self.earlier is not None else [])
                thread_map.update({number: earlier for number, earlier in enumerate(window, start=1)})
            return (list(self.chat_lines), [msg.author.id])

        async def _media(msg):
            if msg.id in self.media_grow:
                msg.embeds = list(self.media_grow.pop(msg.id))
            return self.media.get(msg.id, ([], []))

        async def _fetch_picture(session, image, *, max_frames=4, **_kwargs):
            if image.video is not None:
                return await _REAL_FETCH_FOR_VISION(session, image, max_frames=max_frames)
            self.fetched.append(image.url)
            if not image.url.startswith("att://"):
                return VisionFetch(list(self.preview_frames.get(image.url) or [])[:max_frames])
            mid, index = image.url.removeprefix("att://").split("/")
            got = self.images.get(int(mid)) or []
            frames = got[int(index)] if int(index) < len(got) else []
            frames = [frames] if isinstance(frames, str) else list(frames)
            return VisionFetch(frames[:max_frames])

        async def _referenced(bot, msg):
            self.looked_up.append(msg.id)
            return self.replied if msg is message else self.chain.get(msg.id)

        def _trigger_of(reply_id):
            self.asked_about.append(int(reply_id))
            return self.said_about.get(int(reply_id))

        async def _grudges(guild_id):
            return dict(self.grudges)

        def _history(**kwargs):
            if self.rest_window is not None and kwargs.get("before") is message:
                async def window():
                    for msg in list(reversed(self.rest_window))[: kwargs.get("limit")]:
                        yield copy.copy(msg)
                return window()
            self.history_calls.append(kwargs)
            # 跟 discord.py 一樣：要舊到新又只給 before 時，從頻道最早的那則開始給；新到舊時從 before 往前
            oldest_first = kwargs.get("oldest_first", "after" in kwargs)
            order = list(self.older) if oldest_first else list(reversed(self.older))

            async def gen():
                if self.history_error is not None:
                    raise self.history_error
                for msg in order[: kwargs.get("limit")]:
                    yield msg
            return gen()

        message.channel.history = _history

        async def _sleep(seconds):
            self.sleeps.append(seconds)
            for msg, embeds in self.grow.pop(len(self.sleeps), ()):
                msg.embeds = list(embeds)   # Discord 的更新事件就地改了快取裡那個訊息物件

        async def _no_edits(_msgs):
            return {}

        async def _deleted(guild, channel, *, tz, asked):
            self.deleted_calls.append(channel)
            self.deleted_asked = list(asked)
            return self.deleted

        stubs = dict(
            stream_busy=lambda: self.stream_busy,
            foreground_recently_active=lambda *_a: self.foreground_active,
            _fetch_recent=mock.AsyncMock(side_effect=_fetch),
            _fetch_after=mock.AsyncMock(side_effect=lambda msg, thread_map, directed: list(getattr(self, "later_lines", []))),
            evaluate_hook=mock.AsyncMock(return_value=self.hook),
            _load_ambient_prompt=lambda model: setattr(self, "prompt_model", model) or "SYS",
            _utcnow=lambda: self.now,
            _referenced_message=mock.AsyncMock(side_effect=_referenced),
            _media_context=mock.AsyncMock(side_effect=_media),
            trigger_message_id=_trigger_of,
            _message_by_id=mock.AsyncMock(side_effect=lambda bot, channel, mid: self.by_id.get(mid)),
            _build_persona_context=mock.AsyncMock(return_value=self.persona_cards),
            recall_lines=mock.AsyncMock(return_value=self.memory_lines),
            recall_signature_tags=mock.AsyncMock(return_value=self.tag_lines),
            _build_chat_callback_context=mock.AsyncMock(return_value=None),
            # 夜間資料庫的條目：不換的話照正式開關檔決定要不要讀資料庫，開著時測試會去碰正式的表
            _knowledge_for=mock.AsyncMock(return_value=None),
            _build_style_refs=self.style_refs,
            _build_style_lines=self.style_lines,
            _prepare_search_tools=mock.AsyncMock(side_effect=lambda *a, **k: self.search_tools),
            _write_ambient_debug=lambda **k: self.debug_writes.append(k),
            _log_skip=lambda cid, reason: self.skips.append(reason),
            _record_ambient_interaction=self.record_interaction,
            _get_llm=lambda: self.llm,
            _aliases_of=self._lookup_aliases,
            _paused=lambda: self.paused,
        )
        if self.rest_window is not None:
            del stubs["_fetch_recent"]
        self.evaluate_hook = stubs["evaluate_hook"]
        self.persona_builder = stubs["_build_persona_context"]
        self.prepare_search = stubs["_prepare_search_tools"]
        self.recall = stubs["recall_lines"]
        self.fetch_after = stubs["_fetch_after"]
        # 抓圖換在收圖那一層（`gather_pictures` 叫的時候才去找 `vision_image.fetch_for_vision`）
        with mock.patch.multiple(ambient_reply, **stubs), \
                mock.patch.object(vision_image, "fetch_for_vision", _fetch_picture), \
                mock.patch.object(vision_image, "fetch", self.network), \
                mock.patch.object(chat_line, "_async_sleep", _sleep), \
                mock.patch.object(deleted_and_edited, "edit_notes", _no_edits), \
                mock.patch.object(ambient_style_lines, "enabled", lambda: self.style_lines_on), \
                mock.patch.object(ambient_insult, "grudges", _grudges), \
                mock.patch.object(ambient_insult, "enabled", lambda: True), \
                mock.patch.object(deleted_and_edited, "deleted_context", _deleted):
            asyncio.run(ambient_reply._run_one_ambient_pass(
                self.bot, message, "m", directed, burst or [message], followup=followup))

    def _generate_kwargs(self):
        self.llm.generate_reply.assert_awaited_once()
        return self.llm.generate_reply.await_args.kwargs

    def _state(self):
        return ambient_reply._get_proc_state(CHANNEL_ID)

    # ── 被刪的訊息：被點名才帶 ──
    def test_directed_replies_get_this_channels_deleted_messages(self):
        message = _message("剛剛誰刪了什麼")
        self._run(message, directed=True)
        self.assertEqual(self.deleted, self._generate_kwargs()["deleted_messages"])
        self.assertEqual([message.channel], self.deleted_calls)

    def test_whether_someone_asked_is_judged_from_the_trigger_the_replied_message_and_the_last_lines(self):
        # 問的人常常沒有 @ 她，是下一個人才叫她：最新那句、它回覆的那句、最近幾行聊天都要交去判斷
        self.replied = _message("他是不是偷刪了", author_id=EARLIER_AUTHOR, mid=6000)
        self._run(_message("你有看到嗎"), directed=True)
        self.assertEqual(["你有看到嗎", "他是不是偷刪了", "#1 [12:00] 某人: 前一句"], self.deleted_asked)

        self.chat_lines = [f"#{n} [12:0{n}] 某人: 第 {n} 行" for n in range(1, 8)]
        self._run(_message("你有看到嗎"), directed=True)
        self.assertEqual(self.chat_lines[-5:], self.deleted_asked[2:], "只看最近幾行，更早的話題不算")

    def test_spontaneous_replies_never_look_at_deleted_messages(self):
        self._run(_message("這波真的很誇張"))
        self.assertIsNone(self._generate_kwargs()["deleted_messages"])
        self.assertEqual([], self.deleted_calls, "沒人問就不翻")

    # ── 語氣參考：開關決定句子從哪來，說明跟著句子走 ──
    def test_style_lines_off_keeps_the_old_refs_and_their_note(self):
        self.style_refs.return_value = ["舊句"]
        self._run(_message("這波真的很誇張"))
        kwargs = self._generate_kwargs()
        self.assertEqual(["舊句"], kwargs["style_refs"])
        self.assertIsNone(kwargs["style_refs_note"])
        self.style_lines.assert_not_awaited()

    def test_style_lines_on_sends_the_lines_with_their_own_note(self):
        self.style_lines_on = True
        self.style_lines.return_value = ["・（情境）一句"]
        self._run(_message("這波真的很誇張"))
        kwargs = self._generate_kwargs()
        self.assertEqual(["・（情境）一句"], kwargs["style_refs"])
        self.assertEqual(ambient_style_lines.NOTE, kwargs["style_refs_note"])
        self.style_refs.assert_not_awaited()

    # ── 思考強度：只有插話照開關走 ──
    def _effort_sent_with(self, value):
        with mock.patch.object(switches, "current", lambda: Switches(ambient_reasoning_effort=value)):
            self._run(_message("這波真的很誇張"))
        return self._generate_kwargs()["reasoning_effort"]

    def test_the_default_effort_sends_nothing(self):
        self.assertIsNone(self._effort_sent_with("default"))

    def test_a_chosen_effort_is_sent(self):
        self.assertEqual("medium", self._effort_sent_with("medium"))

    # ── 生成連續失敗：只記 log 的話她一直不開口也沒人知道，到門檻要通知群主 ──
    def _fail(self, kind="http_error", detail="500"):
        self.llm.generate_reply.return_value = SimpleNamespace(
            reply="", error_kind=kind, error_detail=detail, prompt_record_log="PROMPT")
        self._run(_message("這波真的很誇張"), directed=True)

    def _ambient_alerts(self):
        return [a for a in owner_alerts.active() if a.kind == ambient_reply.ALERT_KIND]

    def test_three_failed_rounds_in_a_row_alert_the_owner_once(self):
        sent = []
        owner_alerts.set_listener(sent.append)
        self._fail()
        self._fail()
        self.assertEqual([], self._ambient_alerts(), "一兩次不吵：可能只是後端剛好在重載")
        self.assertEqual(2, ambient_reply.failure_status()[0])
        self._fail()
        (alert,) = self._ambient_alerts()
        self.assertEqual("error", alert.severity)
        for word in ("3", "http_error 500", "模型 m", "LLM 回應失敗"):
            self.assertIn(word, alert.text)
        self._fail()
        self.assertEqual(1, len(sent), "還在壞不重送")
        self.assertIn("4", self._ambient_alerts()[0].text, "文字照最新的輪數")

    def test_one_good_round_resets_the_count_and_clears_the_alert(self):
        sent = []
        owner_alerts.set_listener(sent.append)
        for _ in range(3):
            self._fail()
        self._model_says("#1\n好喔")
        self._run(_message("這波真的很誇張"), directed=True)
        self.assertEqual([], self._ambient_alerts())
        self.assertEqual((0, None, None), ambient_reply.failure_status())
        self.assertEqual(["error", "info"], [a.severity for a in sent], "恢復時講一聲")
        self._fail()
        self._fail()
        self.assertEqual([], self._ambient_alerts(), "歸零之後重新數")

    def test_a_good_round_before_the_threshold_says_nothing(self):
        sent = []
        owner_alerts.set_listener(sent.append)
        self._fail()
        self._model_says("[PASS]")
        self._run(_message("這波真的很誇張"), directed=True)
        self.assertEqual([], sent, "沒通知過就不用講恢復；她選擇不開口也算生成成功")
        self.assertEqual(0, ambient_reply.failure_status()[0])

    def test_the_alert_points_where_to_look_for_that_kind_of_failure(self):
        for kind, says, not_says in (("connection", "模型後端", "LLM 回應失敗"), ("empty_content", "ambient 生成失敗", "LLM 回應失敗"),
                                     ("http_error", "LLM 回應失敗", "ambient 生成失敗")):
            with self.subTest(kind=kind):
                self._reset_failures()
                for _ in range(3):
                    self._fail(kind=kind, detail=None)
                (alert,) = self._ambient_alerts()
                self.assertIn(says, alert.text)
                self.assertNotIn(not_says, alert.text, "只講這種失敗看得到原因的地方")
                self.assertNotIn("例：思考強度", alert.text, "強度對不上已經會自己往下換，不再是常見原因")

    def test_the_status_tells_how_long_ago_the_last_failure_was(self):
        now = [1000.0]
        with mock.patch.object(ambient_reply, "_clock", lambda: now[0]):
            self._fail()
            now[0] += 125
            self.assertEqual((1, "http_error 500", 125.0), ambient_reply.failure_status())

    def test_slow_rounds_neither_count_nor_reset(self):
        self._fail()
        self._fail()
        for slow in ("timeout", "length"):
            self._fail(kind=slow, detail=None)
        self.assertEqual(2, ambient_reply.failure_status()[0], "逾時、撞長度上限是太慢，不是送不成")
        self.assertEqual([], self._ambient_alerts())
        self._fail(kind="connection", detail=None)
        self.assertEqual(1, len(self._ambient_alerts()), "中間夾著逾時不會把前面的失敗清掉")
        self.assertIn("connection", self._ambient_alerts()[0].text)

    # ── 閘門：不勞動模型 ──
    def test_burst_without_substance_is_skipped(self):
        msg = _message("笑死")
        self._run(msg, burst=[_message("XD"), msg])
        self.llm.generate_reply.assert_not_awaited()
        self.prepare_search.assert_not_awaited()          # 閘門擋下的不去準備查詢工具（不連 search-mcp）
        self.assertTrue(any("burst" in s for s in self.skips))

    def test_one_substantive_message_in_the_burst_lets_it_through(self):
        msg = _message("笑死")
        self._run(msg, burst=[_message("這版的新角色輸出真的高嗎"), msg])
        self.llm.generate_reply.assert_awaited_once()

    def test_cooldown_blocks_spontaneous_only(self):
        self.tracker["last_ts"] = time.monotonic()
        self._run(_message())
        self.llm.generate_reply.assert_not_awaited()
        self.assertTrue(any("冷卻" in s for s in self.skips))
        self._run(_message(), directed=True)
        self.llm.generate_reply.assert_awaited_once()

    def test_followup_ignores_cooldown_but_not_the_hourly_cap(self):
        self.tracker["last_ts"] = time.monotonic()
        self._run(_message(), directed=True, followup=True)
        self.llm.generate_reply.assert_awaited_once()
        self.tracker["hour_count"] = ambient_reply._SETTINGS.hourly_cap
        self._run(_message(), directed=True, followup=True)
        self.llm.generate_reply.assert_awaited_once()     # 第二次沒再叫模型

    def test_hourly_window_resets_after_an_hour(self):
        self.tracker.update(hour_start=time.monotonic() - 3700, hour_count=ambient_reply._SETTINGS.hourly_cap)
        self._run(_message())
        self.llm.generate_reply.assert_awaited_once()
        self.assertEqual(1, self.tracker["hour_count"])

    def test_foreground_activity_yields_for_spontaneous_and_followup_but_not_directed(self):
        self.foreground_active = True
        self._run(_message())
        self._run(_message(), directed=True, followup=True)
        self.llm.generate_reply.assert_not_awaited()
        self._run(_message(), directed=True)
        self.llm.generate_reply.assert_awaited_once()

    def test_backoff_words_in_the_window_silence_spontaneous_and_followup(self):
        self._run(_message("你很煩欸"))
        self._run(_message("對啊"), directed=True, followup=True)   # 觸發訊息沒有字眼，脈絡也沒有 → 通
        self.assertEqual(1, self.llm.generate_reply.await_count)
        self.assertTrue(any("降溫" in s for s in self.skips))

    def test_hook_veto_stops_spontaneous_and_hook_is_skipped_when_directed(self):
        self.hook = _hook(passed=False, veto="nobody")
        self._run(_message())
        self.llm.generate_reply.assert_not_awaited()
        self.prepare_search.assert_not_awaited()          # 鉤子閘擋下的也不去準備查詢工具
        self.evaluate_hook.assert_awaited_once()
        self.assertTrue(any("鉤子" in s and "nobody" in s for s in self.skips))
        self._run(_message(), directed=True)
        self.evaluate_hook.assert_not_awaited()           # 被點名不評鉤子
        self.llm.generate_reply.assert_awaited_once()

    def test_hook_sees_the_trigger_message_too(self):
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        msg = _message()
        self._run(msg)
        seen = self.evaluate_hook.await_args.args[0]
        self.assertEqual([6000, 7001], [m.id for m in seen])

    def test_image_only_message_with_failed_download_has_nothing_to_say(self):
        msg = _message("", attachments=[SimpleNamespace(filename="a.png", size=10)])
        self._run(msg)
        self.llm.generate_reply.assert_not_awaited()
        self._run(msg, directed=True)                       # 被點名還是要回
        self.llm.generate_reply.assert_awaited_once()
        self.assertEqual("(對方只 @ 了我，沒有文字)\n（這張圖沒抓到）", self._generate_kwargs()["prompt"])

    # ── 脈絡怎麼包 ──
    def test_directed_prompt_is_the_text_with_the_speaker_named(self):
        self._run(_message("琇紫你覺得呢"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual("琇紫你覺得呢", kw["prompt"])
        self.assertTrue(kw["asker_display_name"].startswith("某人#"))
        self.assertTrue(kw["bot_display_name"].startswith("琇紫#"))
        self.assertIsNone(kw["situation_signals"])
        self.assertEqual(["#1 [12:00] 某人: 前一句"], kw["chat_context"])

    def test_spontaneous_prompt_appends_the_trigger_as_a_numbered_line(self):
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        self.hook = _hook(signals=["甲問了沒人回"])
        self._run(_message("這版的新角色輸出真的高嗎"))
        kw = self._generate_kwargs()
        self.assertIsNone(kw["asker_display_name"])
        self.assertIn("[PASS]", kw["prompt"])
        self.assertEqual(2, len(kw["chat_context"]))
        self.assertTrue(kw["chat_context"][1].startswith("#2 "))
        self.assertIn("這版的新角色輸出真的高嗎", kw["chat_context"][1])
        self.assertEqual(["甲問了沒人回"], kw["situation_signals"])

    def test_spontaneous_image_message_becomes_a_placeholder_line(self):
        msg = _message("", attachments=[SimpleNamespace(filename="a.png", size=10)])
        self.images[msg.id] = ["IMG1"]
        self._run(msg)
        kw = self._generate_kwargs()
        self.assertTrue(kw["chat_context"][-1].endswith(": (圖)"), "跟聊天紀錄其他行同一個標記")
        self.assertEqual(["IMG1"], kw["images"])

    def test_a_bare_mention_is_not_said_to_carry_a_picture_that_someone_else_posted(self):
        picture = self._said("", 6000, 3, image=True)
        self.replied = picture
        self.images[6000] = ["THEIRS"]
        self._run(_message("", reference=SimpleNamespace(message_id=6000, resolved=None)), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["THEIRS"], kw["images"])
        self.assertEqual("(對方只 @ 了我，沒有文字)", kw["prompt"], "圖是被回覆那則的，不是發問的人貼的")

        self.llm.generate_reply.reset_mock()
        own = _message("", attachments=[_att(7001)])
        self.images[7001] = ["MINE"]
        self._run(own, directed=True)
        self.assertEqual("(對方貼了一張圖)", self._generate_kwargs()["prompt"])

    def test_replied_to_message_is_quoted_truncated_and_its_images_added(self):
        replied = _message("甲" * 300, author_id=EARLIER_AUTHOR, mid=6000,
                           attachments=[SimpleNamespace(filename="b.jpg", size=10)])
        self.replied = replied
        self.images[6000] = ["REF"]
        self.media[6000] = (["（X 貼文：內容）"], ["TW"])
        self.media[7001] = (["（表情 :x: 是一隻貓）"], [])
        self._run(_message("這個怎麼說"), directed=True)
        kw = self._generate_kwargs()
        self.assertTrue(kw["replied_to_from"].startswith("某人#"))
        self.assertTrue(kw["replied_to_text"].startswith("甲" * 200 + "…"))
        self.assertIn("（X 貼文：內容）", kw["replied_to_text"])
        self.assertEqual(["REF", "TW"], kw["images"])
        self.assertEqual("這個怎麼說\n（表情 :x: 是一隻貓）", kw["prompt"])

    def test_at_most_three_pictures_go_to_the_model(self):
        msg = _message("看這些", attachments=[_att(7001, i) for i in range(5)])
        self.images[msg.id] = [f"I{i}" for i in range(5)]
        self.media[msg.id] = ([], ["EXTRA"])
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["I0", "I1", "I2"], kw["images"])
        self.assertEqual(["att://7001/0", "att://7001/1", "att://7001/2"], self.fetched, "收滿就不再抓")
        self.assertTrue(kw["image_note"].splitlines()[3].endswith("（那則貼了 5 張，這次只附 3 張）"), kw["image_note"])

    def test_what_the_latest_message_brought_comes_before_the_replied_messages_pictures(self):
        self.replied = self._said("", 6000, 3, image=True)
        self.images[6000] = ["REPLIED"]
        msg = _message("那這篇呢 https://example.com/v/1", embeds=[_preview("https://i.example/a.jpg")])
        self.media[msg.id] = (["（X 貼文：內容）"], ["TWEET"])
        self.preview_frames["https://i.example/a.jpg"] = ["THUMB"]
        self._run(msg, directed=True)
        self.assertEqual(["TWEET", "THUMB", "REPLIED"], self._generate_kwargs()["images"])

    def test_only_one_moving_picture_is_taken_and_it_keeps_its_frames(self):
        msg = _message("看這些", attachments=[_att(7001, 0, "a.gif"), _att(7001, 1, "b.gif"), _att(7001, 2, "c.png")])
        self.images[msg.id] = [["A1", "A2", "A3", "A4"], ["B1", "B2", "B3", "B4"], "STILL"]
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["A1", "A2", "A3", "A4", "STILL"], kw["images"])
        self.assertNotIn("att://7001/1", self.fetched, "第二張動圖不收，也不去抓")
        self.assertIn("那則貼了 3 張，這次只附 2 張", kw["image_note"])

    def test_a_picture_that_turns_out_to_move_gives_one_frame_once_the_moving_slot_is_used(self):
        # 沒標成動圖、抓回來才知道會動的：動圖的名額用掉之後只拿一幀
        msg = _message("看這些", attachments=[_att(7001, 0, "a.gif"), _att(7001, 1, "b.png")])
        self.images[msg.id] = [["A1", "A2", "A3", "A4"], ["B1", "B2", "B3", "B4"]]
        self._run(msg, directed=True)
        self.assertEqual(["A1", "A2", "A3", "A4", "B1"], self._generate_kwargs()["images"])

    # ── 圖片清單：每張圖是誰、在哪一則貼的 ──
    def _list(self):
        return self._generate_kwargs()["image_note"].splitlines()

    def test_no_pictures_means_no_picture_list(self):
        self._run(_message("今天抽卡又歪了啦"), directed=True)
        self.assertIsNone(self._generate_kwargs()["image_note"])

    def test_the_askers_own_picture_is_listed_as_theirs(self):
        msg = _message("看這張", attachments=[_att(7001)])
        self.images[7001] = ["MINE"]
        self._run(msg, directed=True)
        lines = self._list()
        self.assertEqual("這次附了 1 張圖，照順序：", lines[0])
        self.assertTrue(lines[1].startswith("・第 1 張：發問的這則，某人#"), lines[1])
        self.assertTrue(lines[1].endswith("20:00 貼的"), lines[1])
        self.assertTrue(lines[-1].startswith("講圖裡的東西之前，先對一下那張是誰貼的、誰回覆過它"), lines[-1])
        self.assertIn("發問的人問的是哪一張就講哪一張", lines[-1], "圖是為發問的人收的，不能叫模型避開他")
        self.assertNotIn("只拿來回貼它的人", lines[-1])

    def test_a_picture_people_replied_to_comes_along_with_the_latest_one(self):
        # 實例：甲貼梗圖、乙回覆它「我沒哭」、甲再貼一張哭臉。只給最新那張時，模型把哭臉當成乙回覆的那張、拿去虧乙
        meme = self._said("", 6000, 3, image=True)
        self.window = [meme, _message("我沒哭", mid=6001, reference=SimpleNamespace(message_id=6000, resolved=None))]
        self.images[6000] = ["MEME"]
        msg = _message("", author_id=EARLIER_AUTHOR, attachments=[_att(7001)])
        self.images[7001] = ["CRYING"]
        self._run(msg)
        kw = self._generate_kwargs()
        self.assertEqual(["CRYING", "MEME"], kw["images"], "最新那則的先，再來是被人回覆過的那張")
        lines = self._list()
        self.assertTrue(lines[1].startswith("・第 1 張：聊天紀錄 #3，某人#"), lines[1])
        self.assertTrue(lines[2].startswith("・第 2 張：聊天紀錄 #1，某人#"), lines[2])
        self.assertTrue(lines[2].endswith("19:57 貼的（#2 回覆的就是這張）"), lines[2])
        self.assertIn("一張圖只拿來回貼它的人、回覆過它、沿著回覆接著講的人，或 @ 了貼它的人；接別人的話就不講那張圖",
                      lines[-1], "自發插話：接別人的話就不講那張圖")
        self.assertNotIn("沒附", kw["image_note"])

    def test_window_pictures_nobody_replied_to_are_left_out_and_named(self):
        self.window = [self._said("", 6000, 5, image=True), self._said("今天好冷", 6001, 4)]
        self.images[6000] = ["IGNORED"]
        msg = _message("", attachments=[_att(7001)])
        self.images[7001] = ["LATEST"]
        self._run(msg)
        kw = self._generate_kwargs()
        self.assertEqual(["LATEST"], kw["images"])
        self.assertNotIn("att://6000/0", self.fetched)
        lines = self._list()
        self.assertTrue(lines[1].startswith("・第 1 張：聊天紀錄 #3，某人#"), lines[1])
        self.assertEqual("聊天紀錄裡其他標 (圖) 的行（#1）這次沒附，那些圖你沒看到。", lines[2])

    def test_window_pictures_are_taken_nearest_first_until_full(self):
        for n in range(4):   # 四張圖，各有人回覆
            picture = self._said("", 6000 + 2 * n, 20 - 2 * n, image=True)
            self.images[picture.id] = [f"P{n}"]
            self.window += [picture, _message("笑死", mid=6001 + 2 * n,
                                              reference=SimpleNamespace(message_id=picture.id, resolved=None))]
        self._run(_message("你們在笑什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["P3", "P2", "P1"], kw["images"])
        self.assertIn("其他標 (圖) 的行（#1）這次沒附", kw["image_note"])

    # ── 聊天紀錄裡的圖：只收跟發話的人有關的 ──
    def _reply_to(self, target, text="笑死", *, mid, author_id=SPEAKER):
        return _message(text, mid=mid, author_id=author_id, reference=SimpleNamespace(message_id=target.id, resolved=None))

    def test_a_picture_the_speaker_posted_just_before_comes_without_anyone_replying(self):
        # 先貼圖、下一則才打字：他沒用回覆功能，圖也要在手上
        mine = _message("", mid=6000, attachments=[_att(6000)], created_at=NOW - timedelta(minutes=1))
        self.window = [mine, _message("哈哈 這也太快", mid=6001)]
        self.images[6000] = ["MINE"]
        self._run(_message("還限制級"))
        kw = self._generate_kwargs()
        self.assertEqual(["MINE"], kw["images"])
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1 張：聊天紀錄 #1，某人#"), line)
        self.assertIn("貼的人接著講的那幾則就在它後面", line)

    def test_a_picture_others_are_discussing_is_left_out_when_the_speaker_took_no_part(self):
        # 實例：甲貼圖、乙回覆它；之後丙自己貼一張再講兩句。只收到甲那張時，回丙的話講的是甲那張圖的內容
        theirs = self._said("", 6000, 5, image=True)
        mine = _message("", mid=6002, attachments=[_att(6002)], created_at=NOW - timedelta(minutes=1))
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER), mine, _message("哈哈 這也太快", mid=6003)]
        self.images.update({6000: ["THEIRS"], 6002: ["MINE"]})
        self._run(_message("還限制級"))
        kw = self._generate_kwargs()
        self.assertEqual(["MINE"], kw["images"], "他沒參與的那張不給")
        self.assertNotIn("att://6000/0", self.fetched)
        self.assertIn("其他標 (圖) 的行（#1）這次沒附", kw["image_note"])

    def test_without_a_picture_of_his_own_the_speaker_still_does_not_get_other_peoples(self):
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images[6000] = ["THEIRS"]
        self._run(_message("今天好冷"))
        self.assertIsNone(self._generate_kwargs()["images"])

    def test_a_picture_the_speaker_replied_to_earlier_comes_along(self):
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001), self._said("換個話題", 6002, 2)]
        self.images[6000] = ["THEIRS"]
        self._run(_message("剛剛那張真的好笑"))
        self.assertEqual(["THEIRS"], self._generate_kwargs()["images"])

    def test_replying_to_a_reply_about_the_picture_counts_as_taking_part(self):
        theirs = self._said("", 6000, 5, image=True)
        first = self._reply_to(theirs, mid=6001, author_id=BYSTANDER)
        self.window = [theirs, first, self._reply_to(first, "真的", mid=6002), self._said("換個話題", 6003, 2)]
        self.images[6000] = ["THEIRS"]
        self._run(_message("我還在笑"))
        self.assertEqual(["THEIRS"], self._generate_kwargs()["images"])

    def test_the_speakers_run_stops_where_someone_else_spoke(self):
        mine = _message("", mid=6000, attachments=[_att(6000)], created_at=NOW - timedelta(minutes=3))
        self.window = [mine, self._said("今天好冷", 6001, 2), _message("對啊", mid=6002)]
        self.images[6000] = ["MINE"]
        self._run(_message("想喝熱的"))
        self.assertIsNone(self._generate_kwargs()["images"], "中間換人講過話，那張圖不算他剛貼的")

    def test_the_speakers_picture_from_hours_ago_is_not_brought_back(self):
        mine = _message("", mid=6000, attachments=[_att(6000)], created_at=NOW - timedelta(hours=2))
        self.window = [mine]
        self.images[6000] = ["MINE"]
        self._run(_message("我回來了"))
        self.assertIsNone(self._generate_kwargs()["images"])

    def test_mentioning_a_picture_without_calling_it_does_not_bring_other_peoples_picture(self):
        # 自發插話時他那句不是對它講的：提到圖不代表在問它，照樣只看他有沒有參與
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images[6000] = ["THEIRS"]
        self._run(_message("我昨天畫的那張圖被退件了"))
        self.assertIsNone(self._generate_kwargs()["images"])

    def test_calling_it_about_something_else_does_not_bring_other_peoples_picture(self):
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images[6000] = ["THEIRS"]
        self._run(_message("<@1385591938438135848> 今天維護到幾點"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"], "他沒參與那張圖，問的也不是圖")
        self._run(_message("<:看圖說故事:123> 今天維護到幾點"), directed=True)
        self.assertNotIn("att://6000/0", self.fetched, "表情名字裡的字不算他在問圖")

    def test_asking_about_his_own_picture_does_not_bring_other_peoples(self):
        # 圖貼在同一則再問「這張是什麼」：他問的是自己那張，別人在講的圖不要混進來
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images.update({6000: ["THEIRS"], 7001: ["MINE"]})
        self._run(_message("這張是什麼", attachments=[_att(7001)]), directed=True)
        self.assertEqual(["MINE"], self._generate_kwargs()["images"])

    def test_a_picture_he_just_posted_keeps_others_pictures_out_even_when_it_failed_to_download(self):
        # 被點名、在問圖：他剛貼的那幾則有圖，問的就是那張；抓不到也一樣，別人在講、他沒參與的那張不補進來
        theirs = self._said("", 6000, 5, image=True)
        mine = _message("", mid=6002, attachments=[_att(6002)], created_at=NOW - timedelta(minutes=1))
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER), mine]
        self.images[6000] = ["THEIRS"]          # 他那張沒列：抓不到
        self._run(_message("上面那張在笑什麼"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertIn("att://6002/0", self.fetched)
        self.assertNotIn("att://6000/0", self.fetched)

    def test_the_picture_he_just_posted_comes_before_one_he_replied_to_earlier(self):
        theirs = self._said("", 6000, 5, image=True)
        mine = _message("", mid=6002, attachments=[_att(6002)], created_at=NOW - timedelta(minutes=1))
        self.window = [theirs, self._reply_to(theirs, mid=6001), mine]
        self.images.update({6000: ["THEIRS"], 6002: ["MINE"]})
        self._run(_message("還限制級"))
        self.assertEqual(["MINE", "THEIRS"], self._generate_kwargs()["images"])

    def test_the_bots_repost_of_his_link_does_not_cut_off_the_picture_he_posted_before_it(self):
        # 他貼圖、再貼 X 連結，bot 自動轉貼成能播的網址，他才開口：轉貼是替他轉的，不算有人插話
        mine = _message("", mid=6000, attachments=[_att(6000)], created_at=NOW - timedelta(minutes=3))
        link = _message("https://x.com/a/status/1", mid=6001, created_at=NOW - timedelta(minutes=2))
        repost = _message("https://fixupx.com/a/status/1", author_id=BOT_ID, mid=6002,
                          created_at=NOW - timedelta(minutes=2),
                          reference=SimpleNamespace(message_id=6001, resolved=link))
        repost.author.bot = True
        self.window = [mine, link, repost]
        self.images[6000] = ["MINE"]
        self._run(_message("這也太扯"))
        self.assertEqual(["MINE"], self._generate_kwargs()["images"])
        self.assertIn("貼的人接著講的那幾則就在它後面", self._list()[1])

    def test_words_that_only_contain_the_character_do_not_count_as_asking_about_a_picture(self):
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images[6000] = ["THEIRS"]
        for text in ("新地圖什麼時候開", "圖鑑要怎麼解", "這張卡池值得抽嗎", "地圖上那個點是什麼"):
            with self.subTest(text=text):
                self.llm.generate_reply.reset_mock()
                self._run(_message(text), directed=True)
                self.assertIsNone(self._generate_kwargs()["images"])

    def _others_are_discussing_a_picture(self):
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images[6000] = ["THEIRS"]

    def test_with_no_picture_in_hand_the_model_is_told_it_saw_none_of_them(self):
        # 圖片清單只在有附圖時才給；沒附的時候它照樣看得到「回覆那張圖」的對話，要講明那張沒看到
        self._others_are_discussing_a_picture()
        self._run(_message("今天好冷"))
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("標 (圖) 的行（#1）這次都沒附，那些圖你沒看到", kw["chat_context"][-1])

    def test_someone_calling_it_is_told_too_that_it_saw_none_of_the_pictures(self):
        self._others_are_discussing_a_picture()
        self._run(_message("今天維護到幾點"), directed=True)
        self.assertIn("標 (圖) 的行（#1）這次都沒附", self._generate_kwargs()["prompt"])

    def test_nothing_is_said_about_pictures_when_the_chat_has_none(self):
        self.window = [self._said("今天好冷", 6000, 5)]
        self._run(_message("今天抽卡又歪了啦"))
        self.assertNotIn("沒附", self._generate_kwargs()["chat_context"][-1])

    def test_when_called_by_name_asking_about_a_picture_brings_the_discussed_one(self):
        # 專程問它的人常常沒用回覆功能就在問上面那張圖
        theirs = self._said("", 6000, 5, image=True)
        self.window = [theirs, self._reply_to(theirs, mid=6001, author_id=BYSTANDER)]
        self.images[6000] = ["THEIRS"]
        self._run(_message("上面那張在笑什麼"), directed=True)
        self.assertEqual(["THEIRS"], self._generate_kwargs()["images"])

    def test_a_replied_picture_that_failed_to_download_still_lets_the_discussed_one_come(self):
        # 他這則、他回覆的那則、回覆鏈上的圖照「抓到沒」算：他回覆的那張沒抓到時，照樣去收別人在講的那張
        self._others_are_discussing_a_picture()
        self.replied = self._said("", 6002, 3, image=True)          # 沒列在 images：抓不到
        self._run(_message("這張在笑什麼"), directed=True)
        self.assertEqual(["THEIRS"], self._generate_kwargs()["images"])
        self.assertIn("att://6002/0", self.fetched)

    # ── 聊天紀錄裡的行回覆的、已經捲出聊天紀錄的圖 ──
    def _scrolled_out(self, mid, minutes_ago, *, author_id=SPEAKER, text=""):
        return _message(text, author_id=author_id, mid=mid, attachments=[_att(mid)],
                        created_at=NOW - timedelta(minutes=minutes_ago))

    def _replying(self, target, text, *, mid, minutes_ago, author_id=BYSTANDER, resolved=True):
        """聊天紀錄裡回覆 `target` 的一行；`resolved` 是 Discord 跟著回覆附上的那份（False＝沒附上）。"""
        attached = target if resolved is True else (resolved or None)
        return _message(text, mid=mid, author_id=author_id, created_at=NOW - timedelta(minutes=minutes_ago),
                        reference=SimpleNamespace(message_id=target.id, resolved=attached))

    def test_his_scrolled_out_picture_comes_along_with_the_one_he_replied_to(self):
        # 實例：甲貼統計卡、乙回覆它「我很常語音啊」；乙自己那張已經捲出聊天紀錄，聊天紀錄裡另有兩行回覆它。
        # 手上只有甲那張時，模型把甲卡上的數字講成乙的
        his = self._scrolled_out(5990, 12)
        theirs = self._said("", 6000, 4, image=True)
        self.window = [self._replying(his, "你這也太多", mid=5995, minutes_ago=10),
                       self._replying(his, "前 2%", mid=5996, minutes_ago=8), theirs]
        self.images.update({5990: ["HIS"], 6000: ["THEIRS"]})
        self.replied = theirs
        self._run(_message("我很常語音啊", reference=SimpleNamespace(message_id=6000, resolved=theirs)))
        self.assertEqual(["THEIRS", "HIS"], self._generate_kwargs()["images"], "他回覆的那張先，再來是捲出去的那張")
        line = self._list()[2]
        self.assertTrue(line.startswith("・第 2 張：更早的一則（不在上面的聊天紀錄裡），某人#"), line)
        self.assertIn("#1、#2 回覆的就是這張", line)
        self.assertEqual([], self.history_calls, "不讀頻道")

    def test_scrolled_out_pictures_are_taken_nearest_first(self):
        older, newer = self._scrolled_out(5980, 30), self._scrolled_out(5990, 20)
        self.window = [self._replying(older, "第一張", mid=5995, minutes_ago=10),
                       self._replying(newer, "第二張", mid=5996, minutes_ago=9)]
        self.images.update({5980: ["OLDER"], 5990: ["NEWER"]})
        self._run(_message("我很常語音啊"))
        self.assertEqual(["NEWER", "OLDER"], self._generate_kwargs()["images"])

    def test_a_scrolled_out_picture_he_replied_to_in_the_chat_comes_along(self):
        old = self._scrolled_out(5990, 12, author_id=EARLIER_AUTHOR)
        self.window = [self._replying(old, "這張好扯", mid=5995, minutes_ago=10, author_id=SPEAKER),
                       self._said("換個話題", 5996, 5)]
        self.images[5990] = ["OLD"]
        self._run(_message("我還在想剛剛那張"))
        self.assertEqual(["OLD"], self._generate_kwargs()["images"])

    def test_scrolled_out_pictures_that_do_not_count_are_left_out(self):
        # 他沒參與的、超過時限的、Discord 沒附上或已刪的都不收，也不另外讀
        limit = ambient_reply._SETTINGS.reply_chain_image_max_age_seconds / 60
        others = self._scrolled_out(5990, 12, author_id=EARLIER_AUTHOR)
        too_old = self._scrolled_out(5990, limit + 1)
        unattached = self._scrolled_out(5990, 12)
        deleted = discord.DeletedReferencedMessage(discord.MessageReference(message_id=5990, channel_id=CHANNEL_ID))
        cases = {"他沒參與": (others, True), "超過時限": (too_old, True), "沒附上": (unattached, False),
                 "已刪": (unattached, deleted)}
        for name, (target, resolved) in cases.items():
            with self.subTest(name):
                self.llm.generate_reply.reset_mock()
                self.tracker.update(last_ts=0.0, hour_count=0)     # 自發插話的冷卻
                self.fetched.clear()
                self.looked_up.clear()
                self.by_id[5990] = target
                self.window = [self._replying(target, "你這也太多", mid=5995, minutes_ago=10, resolved=resolved)]
                self.images[5990] = ["OLD"]
                self._run(_message("我很常語音啊"))
                self.assertIsNone(self._generate_kwargs()["images"])
                self.assertNotIn("att://5990/0", self.fetched)
                self.assertEqual([7001], self.looked_up, "只查觸發那則回覆的")
                self.assertEqual([], self.history_calls)

    def test_the_bots_link_repost_does_not_count_as_someone_replying_to_a_scrolled_out_picture(self):
        # 他貼連結＋圖、bot 自動轉貼（用回覆送），原訊息已經捲出聊天紀錄：沒人在講它，不收
        his = self._scrolled_out(5990, 12, text="https://x.com/a/status/1")
        repost = _message("https://fixupx.com/a/status/1", author_id=BOT_ID, mid=5991,
                          created_at=NOW - timedelta(minutes=12), reference=SimpleNamespace(message_id=5990, resolved=his))
        repost.author.bot = True
        self.window = [repost, self._said("晚餐吃什麼", 5996, 5)]
        self.images[5990] = ["HIS"]
        self._run(_message("我回來了"))
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertNotIn("att://5990/0", self.fetched)

    def test_scrolled_out_pictures_come_after_the_ones_in_the_chat_and_share_the_limit(self):
        his = self._scrolled_out(5980, 30)
        self.window = [self._replying(his, "你這也太多", mid=5985, minutes_ago=25)]
        for n in range(3):   # 聊天紀錄裡三張他回覆過的圖
            picture = self._said("", 6000 + 2 * n, 20 - 2 * n, image=True)
            self.images[picture.id] = [f"P{n}"]
            self.window += [picture, self._replying(picture, "笑死", mid=6001 + 2 * n, minutes_ago=19 - 2 * n,
                                                    author_id=SPEAKER)]
        self.images[5980] = ["HIS"]
        self._run(_message("你們在笑什麼"))
        self.assertEqual(["P2", "P1", "P0"], self._generate_kwargs()["images"])
        self.assertNotIn("att://5980/0", self.fetched)

    def test_a_scrolled_out_picture_that_failed_to_download_is_named_after_the_latest_message(self):
        his = self._scrolled_out(5990, 12, text="我的年度統計")      # 沒列在 images：抓不到
        self.window = [self._replying(his, "你這也太多", mid=5995, minutes_ago=10)]
        self._run(_message("我很常語音啊"))
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("att://5990/0", self.fetched)
        self.assertIn("（更早的一則（不在上面的聊天紀錄裡），某人#", kw["chat_context"][-1])
        self.assertIn("貼的圖沒抓到，你沒看到：聊天紀錄 #1 回覆的就是這張；那則寫「我的年度統計」）", kw["chat_context"][-1])

    # ── 這則 @ 了人：被點名或在問圖時收那些人一小時內貼的圖 ──
    def _posted_by_mentioned(self, *, mid=6100, minutes_ago=10):
        return _message("", author_id=MENTIONED, mid=mid, attachments=[_att(mid)],
                        created_at=NOW - timedelta(minutes=minutes_ago))

    def test_the_mentioned_persons_picture_comes_after_the_chain_and_before_his_own(self):
        self._chain(self._said("回你", 6001, 6), self._said("", 6000, 9, image=True))
        mine = _message("", mid=6102, attachments=[_att(6102)], created_at=NOW - timedelta(minutes=1))
        self.window = [self._posted_by_mentioned(), mine]
        self.images.update({6000: ["CHAIN"], 6100: ["TAGGED"], 6102: ["MINE"]})
        self._run(_message(f"<@{MENTIONED}> 你覺得呢"), directed=True)
        self.assertEqual(["CHAIN", "TAGGED", "MINE"], self._generate_kwargs()["images"], "被點名時不看有沒有在問圖")
        line = self._list()[2]
        self.assertTrue(line.startswith("・第 2 張：聊天紀錄 #1，某人#"), line)
        self.assertIn("發問的這則 @ 了貼的人", line)

    def test_a_spontaneous_mention_that_is_not_about_a_picture_brings_nothing(self):
        # 自發插話、沒在問圖：@ 人只是在叫他
        self.window = [self._posted_by_mentioned()]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 你也來了喔"))
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertNotIn("att://6100/0", self.fetched)

    def test_a_spontaneous_mention_asking_about_a_picture_brings_his_and_the_rule_allows_it(self):
        self.window = [self._posted_by_mentioned()]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 這張哪裡拍的"))
        self.assertEqual(["TAGGED"], self._generate_kwargs()["images"])
        lines = self._list()
        self.assertIn("最新那則 @ 了貼的人", lines[1])
        self.assertIn("或 @ 了貼它的人", lines[-1], "規則句不能叫模型避開正是為他收的那張")

    def test_the_automatic_mention_of_a_reply_is_not_a_mention(self):
        # 用回覆功能回人時 Discord 自動 @ 他，原文沒有 <@…>：那只表示回的是他那則
        self.replied = _message("我剛到", author_id=MENTIONED, mid=6101, created_at=NOW - timedelta(minutes=2))
        self.window = [self._posted_by_mentioned(), self.replied]
        self.images[6100] = ["TAGGED"]
        trigger = _message("這張哪裡拍的", reference=SimpleNamespace(message_id=6101, resolved=None))
        trigger.mentions = [SimpleNamespace(id=MENTIONED)]
        self._run(trigger, directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertNotIn("att://6100/0", self.fetched)

    def test_mentioning_the_bot_or_himself_is_not_mentioning_someone(self):
        # @ 她是在叫她、@ 自己不是指著誰的圖：她貼過的圖、他自己較早的圖都不當成被 @ 的人貼的收進來
        hers = _message("", author_id=BOT_ID, mid=6100, attachments=[_att(6100)], created_at=NOW - timedelta(minutes=10))
        hers.author.bot = True
        my_earlier = _message("", mid=6101, attachments=[_att(6101)], created_at=NOW - timedelta(minutes=8))
        self.window = [hers, my_earlier, self._said("今天好冷", 6102, 5)]
        self.images.update({6100: ["HERS"], 6101: ["MINE"]})
        for text in (f"<@{BOT_ID}> 這張哪裡拍的", f"<@{SPEAKER}> 這張哪裡拍的"):
            with self.subTest(text=text):
                self.llm.generate_reply.reset_mock()
                self.fetched.clear()
                self._run(_message(text), directed=True)
                self.assertIsNone(self._generate_kwargs()["images"])
                self.assertEqual([], self.fetched)

    def test_a_mentioned_persons_picture_over_an_hour_old_or_his_link_preview_is_not_taken(self):
        link = _message("https://example.com/v/1", author_id=MENTIONED, mid=6101,
                        created_at=NOW - timedelta(minutes=3), embeds=[_preview("https://i.example/a.jpg")])
        self.window = [self._posted_by_mentioned(minutes_ago=61), link]
        self.images[6100] = ["OLD"]
        self.preview_frames["https://i.example/a.jpg"] = ["THUMB"]
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertEqual([], self.fetched, "只收一小時內貼的圖，預覽跟聊天紀錄其他圖一樣不收")

    def test_a_mentioned_persons_picture_keeps_others_pictures_out_even_when_it_failed_to_download(self):
        # @ 了人又在問圖，問的多半是那個人的圖：他那張抓不到也一樣，別人在講、他沒參與的那張不補進來
        self._others_are_discussing_a_picture()
        self.window.append(self._posted_by_mentioned(minutes_ago=3))   # 沒列在 images：抓不到
        self._run(_message(f"<@{MENTIONED}> 上面那張在笑什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("att://6100/0", self.fetched)
        self.assertNotIn("att://6000/0", self.fetched)
        self.assertNotIn("更早的一則", kw["prompt"], "聊天紀錄裡的照「這次都沒附」講，不再講一次")

    def test_without_a_picture_from_the_mentioned_person_the_discussed_one_still_comes(self):
        self._others_are_discussing_a_picture()
        self.window.append(_message("我也不知道", author_id=MENTIONED, mid=6100, created_at=NOW - timedelta(minutes=3)))
        self._run(_message(f"<@{MENTIONED}> 上面那張在笑什麼"), directed=True)
        self.assertEqual(["THEIRS"], self._generate_kwargs()["images"])

    # ── 被 @ 的人的圖不在聊天紀錄裡：再往前讀一次（一小時內、最多到觸發那則之前第 tagged_history_limit 則）──
    def _chatter(self, count, *, minutes_ago=2, first_mid=6200):
        """沒有圖的幾則（舊到新），別人講的。"""
        return [_message(f"閒聊 {n}", author_id=BYSTANDER, mid=first_mid + n,
                         created_at=NOW - timedelta(minutes=minutes_ago)) for n in range(count)]

    def _earlier_by_mentioned(self, mid, minutes_ago, text=""):
        return _message(text, author_id=MENTIONED, mid=mid, attachments=[_att(mid)],
                        created_at=NOW - timedelta(minutes=minutes_ago))

    def _read_back_logs(self, message, **kwargs):
        """跑一次，回「往前找被 @ 的人貼的圖」那幾行 log。"""
        with self.assertLogs(ambient_reply.logger, "INFO") as logs:
            ambient_reply.logger.info("（起點）")      # 一行都沒有時 assertLogs 會算失敗
            self._run(message, **kwargs)
        return [line for line in logs.output if line.startswith("INFO:") and "往前找被 @ 的人貼的圖" in line]

    def test_a_mentioned_persons_picture_before_the_chat_window_is_read_once_and_listed_as_earlier(self):
        # 他四十九分鐘前貼的圖，中間聊了一大段：聊天紀錄裡他只講了話、沒有圖
        self.window = [*self._chatter(2), _message("我剛到", author_id=MENTIONED, mid=6210,
                                                   created_at=NOW - timedelta(minutes=1))]
        self.older = [self._earlier_by_mentioned(6100, 49, "我的新角色"),
                      _message("好看", author_id=BYSTANDER, mid=6101, created_at=NOW - timedelta(minutes=40))]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertEqual(["TAGGED"], self._generate_kwargs()["images"])
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1 張：更早的一則（不在上面的聊天紀錄裡），某人#"), line)
        self.assertIn("發問的這則 @ 了貼的人", line)
        self.assertIn("那則寫「我的新角色」", line)
        self.assertEqual(1, len(self.history_calls), "只讀一次")
        call = self.history_calls[0]
        self.assertIs(self.window[0], call["before"], "從聊天紀錄最舊那則再往前讀")
        self.assertEqual(ambient_reply._SETTINGS.tagged_history_limit - 3, call["limit"], "連聊天紀錄算進去的上限")

    def test_with_an_empty_chat_window_reading_back_starts_at_the_trigger(self):
        self.older = [self._earlier_by_mentioned(6100, 30)]
        self.images[6100] = ["TAGGED"]
        trigger = _message(f"<@{MENTIONED}> 你那張是哪裡")
        self._run(trigger, directed=True)
        self.assertEqual(["TAGGED"], self._generate_kwargs()["images"])
        self.assertIs(trigger, self.history_calls[0]["before"])
        self.assertEqual(ambient_reply._SETTINGS.tagged_history_limit, self.history_calls[0]["limit"])

    def test_the_mentioned_persons_earlier_pictures_come_newest_first_and_only_his(self):
        # @ 了兩個人：甲的圖在聊天紀錄裡，只替沒圖的乙往前找；往前讀到的甲的圖不收
        other = 633333333333333333
        others = _message("", author_id=other, mid=6300, attachments=[_att(6300)], created_at=NOW - timedelta(minutes=3))
        self.window = [*self._chatter(1, minutes_ago=5), others]
        older_of_other = _message("", author_id=other, mid=6301, attachments=[_att(6301)],
                                  created_at=NOW - timedelta(minutes=20))
        self.older = [self._earlier_by_mentioned(6100, 50), older_of_other, self._earlier_by_mentioned(6101, 30)]
        self.images.update({6300: ["OTHER"], 6301: ["OTHER_OLD"], 6100: ["FIRST"], 6101: ["SECOND"]})
        self._run(_message(f"<@{other}> <@{MENTIONED}> 你們那兩張是哪裡"), directed=True)
        self.assertEqual(["OTHER", "SECOND", "FIRST"], self._generate_kwargs()["images"], "近的在前")
        self.assertNotIn("att://6301/0", self.fetched)

    def test_a_mentioned_person_with_a_picture_in_the_chat_window_is_not_searched_further(self):
        self.window = [self._posted_by_mentioned(minutes_ago=5)]
        self.older = [self._earlier_by_mentioned(6101, 30)]
        self.images.update({6100: ["NEW"], 6101: ["OLD"]})
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertEqual(["NEW"], self._generate_kwargs()["images"])
        self.assertEqual([], self.history_calls)

    def test_reading_back_stops_at_an_hour(self):
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 61)]
        self.images[6100] = ["OLD"]
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertEqual(1, len(self.history_calls))

    def test_no_reading_back_when_the_chat_window_already_reaches_past_an_hour(self):
        self.window = [*self._chatter(1, minutes_ago=70), *self._chatter(1, first_mid=6201)]
        self.older = [self._earlier_by_mentioned(6100, 75)]
        self.images[6100] = ["OLD"]
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertEqual([], self.history_calls, "再往前都比一小時舊")

    def test_no_reading_back_when_the_chat_window_already_reaches_the_limit(self):
        limit = ambient_reply._SETTINGS.tagged_history_limit
        self.older = [self._earlier_by_mentioned(6100, 30)]
        self.images[6100] = ["TAGGED"]
        for count, reads in ((limit, 0), (limit - 1, 1)):
            with self.subTest(count=count):
                self.llm.generate_reply.reset_mock()
                self.history_calls.clear()
                self.window = self._chatter(count)
                logged = self._read_back_logs(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
                self.assertEqual(reads, len(self.history_calls))
                self.assertEqual(reads, len(logged), "沒讀就不記")
                if reads:
                    self.assertEqual(1, self.history_calls[0]["limit"])

    def test_a_spontaneous_mention_not_about_a_picture_reads_nothing_back(self):
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 30)]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 你也來了喔"))
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertEqual([], self.history_calls)

    def test_a_spontaneous_mention_asking_about_a_picture_reads_back(self):
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 30)]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 這張哪裡拍的"))
        self.assertEqual(["TAGGED"], self._generate_kwargs()["images"])
        self.assertEqual(1, len(self.history_calls))
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1 張：更早的一則（不在上面的聊天紀錄裡），某人#"), line)
        self.assertIn("最新那則 @ 了貼的人", line)

    def test_two_mentioned_people_without_pictures_are_looked_for_in_one_read(self):
        other = 633333333333333333
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 50),
                      _message("", author_id=other, mid=6101, attachments=[_att(6101)],
                               created_at=NOW - timedelta(minutes=40)),
                      self._earlier_by_mentioned(6102, 20)]
        self.images.update({6100: ["FIRST"], 6101: ["OTHER"], 6102: ["SECOND"]})
        self._run(_message(f"<@{other}> <@{MENTIONED}> 你們那兩張是哪裡"), directed=True)
        self.assertEqual(["SECOND", "OTHER", "FIRST"], self._generate_kwargs()["images"], "兩個人的照時間排、近的在前")
        self.assertEqual(1, len(self.history_calls), "幾個人沒圖也只讀一次")

    def test_reading_back_counts_a_message_exactly_an_hour_old(self):
        # 聊天紀錄最舊那則、往前讀到的那則都剛好一小時前：跟聊天紀錄裡的一樣算在時限內
        self.window = self._chatter(1, minutes_ago=60)
        self.older = [self._earlier_by_mentioned(6100, 60)]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertEqual(["TAGGED"], self._generate_kwargs()["images"])
        self.assertEqual(1, len(self.history_calls))

    def test_no_reading_back_when_the_chat_window_pictures_fill_up_first(self):
        # @ 了兩個人：一個在聊天紀錄裡的圖就收滿了，替另一個往前讀也用不到
        other = 633333333333333333
        self.window = [_message("", author_id=other, mid=6300 + n, attachments=[_att(6300 + n)],
                                created_at=NOW - timedelta(minutes=5 - n)) for n in range(3)]
        self.older = [self._earlier_by_mentioned(6100, 30)]
        self.images.update({6100: ["TAGGED"], 6300: ["O3"], 6301: ["O2"], 6302: ["O1"]})
        self._run(_message(f"<@{other}> <@{MENTIONED}> 你們那幾張是哪裡"), directed=True)
        self.assertEqual(["O1", "O2", "O3"], self._generate_kwargs()["images"])
        self.assertEqual([], self.history_calls, "聊天紀錄裡的先收，收滿了就不讀")

    def test_a_mentioned_persons_picture_already_in_hand_is_not_searched_further(self):
        # 回覆他聊天紀錄外那張又 @ 他：問的就是那張，往前找只會收進他別張不相干的圖；那張沒抓到也一樣
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6101, 45, "另一張")]
        for fetched in (True, False):
            with self.subTest(fetched=fetched):
                self.llm.generate_reply.reset_mock()
                self.history_calls.clear()
                self.images = {6101: ["ANOTHER"], **({6100: ["REPLIED"]} if fetched else {})}
                self.replied = self._earlier_by_mentioned(6100, 40)
                self._run(_message(f"<@{MENTIONED}> 你這張哪裡拍的",
                                   reference=SimpleNamespace(message_id=6100, resolved=None)), directed=True)
                kw = self._generate_kwargs()
                self.assertEqual(["REPLIED"] if fetched else None, kw["images"])
                self.assertEqual([], self.history_calls)
                if not fetched:
                    self.assertIn("（這張圖沒抓到）", kw["replied_to_text"])
                    self.assertNotIn("更早的一則", kw["prompt"], "被回覆那則的沒抓到標在它後面，不再講一次")

    def test_a_mentioned_persons_picture_up_the_reply_chain_is_not_searched_further(self):
        self._chain(self._said("回你", 6001, 6), self._earlier_by_mentioned(6100, 9))
        self.older = [self._earlier_by_mentioned(6101, 30)]
        self.images.update({6100: ["CHAIN"], 6101: ["ANOTHER"]})
        self._run(_message(f"<@{MENTIONED}> 這張哪裡拍的"), directed=True)
        self.assertEqual(["CHAIN"], self._generate_kwargs()["images"])
        self.assertEqual([], self.history_calls)

    def test_an_earlier_picture_that_failed_to_download_is_named_after_the_latest_message(self):
        # 不在聊天紀錄裡的那則抓不到：不講的話模型不知道有這張
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 30, "我的新角色")]       # 沒列在 images：抓不到
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("（更早的一則（不在上面的聊天紀錄裡），某人#", kw["prompt"])
        self.assertIn("貼的圖沒抓到，你沒看到：發問的這則 @ 了貼的人；那則寫「我的新角色」）", kw["prompt"])

        self.llm.generate_reply.reset_mock()
        self._run(_message(f"<@{MENTIONED}> 這張哪裡拍的"))
        last = self._generate_kwargs()["chat_context"][-1]
        self.assertIn("貼的圖沒抓到，你沒看到：最新那則 @ 了貼的人", last, "自發插話接在最新那行後面")

    def test_a_chain_picture_that_failed_to_download_is_named_after_the_latest_message(self):
        self._chain(self._said("回你", 6001, 6), self._said("阿怎麼沒有聲優本人", 6000, 9, image=True))
        self._run(_message("那背景機體的聲優是誰"), directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("19:51 貼的圖沒抓到，你沒看到：沿著這串回覆往前找到的；那則寫「阿怎麼沒有聲優本人」）", kw["prompt"])

    def test_no_reading_back_once_the_pictures_are_full(self):
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 30)]
        self.images.update({6100: ["TAGGED"], 7001: ["A", "B", "C"]})
        self._run(_message(f"<@{MENTIONED}> 你看我這三張", attachments=[_att(7001, n) for n in range(3)]), directed=True)
        self.assertEqual(["A", "B", "C"], self._generate_kwargs()["images"])
        self.assertEqual([], self.history_calls, "收滿了就不讀")

    def test_a_failed_read_back_brings_nothing_and_the_reply_still_goes_out(self):
        self.window = self._chatter(2)
        for error, said in ((_http_error("Service Unavailable"), "Service Unavailable"),
                            (asyncio.TimeoutError(), "TimeoutError")):     # 逾時的訊息是空字串，記例外名稱
            with self.subTest(error=said):
                self.llm.generate_reply.reset_mock()
                self.history_error = error
                trigger = _message(f"<@{MENTIONED}> 你那張是哪裡")
                with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                    self._run(trigger, directed=True)
                self.assertIsNone(self._generate_kwargs()["images"])
                trigger.reply.assert_awaited_once()
                warned = [line for line in logs.output if line.startswith("WARNING:") and "讀不到" in line]
                self.assertEqual(1, len(warned), logs.output)
                self.assertIn("trace=amb-", warned[0], "對得上是哪一輪")
                self.assertTrue(warned[0].endswith(said), warned[0])
                self.assertFalse(any(line.startswith("INFO:") and "往前找" in line for line in logs.output),
                                 "讀不到就不記讀了幾則")

    def test_reading_back_is_logged_with_how_much_was_read(self):
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 30), *self._chatter(2, minutes_ago=20, first_mid=6400)]
        self.images[6100] = ["TAGGED"]
        [line] = self._read_back_logs(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertIn("trace=amb-", line)
        self.assertIn("讀了 3 則，1 則是他們貼的圖", line)

    def test_a_mentioned_persons_earlier_picture_and_the_discussed_one_both_come(self):
        # 「@乙 上面那張」而上面那張是別人的、乙一小時內在聊天紀錄外貼過圖：「上面那張」通常指看得到的那張，往前找到的
        # 只是推測。名額內兩張都附，清單分別寫是誰的、怎麼找到的
        self._others_are_discussing_a_picture()
        self.older = [self._earlier_by_mentioned(6100, 45)]
        self.images[6100] = ["HIS"]
        self._run(_message(f"<@{MENTIONED}> 上面那張在笑什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["HIS", "THEIRS"], kw["images"], "被 @ 的人那組排在聊天紀錄裡被回覆過的前面")
        his, theirs = self._list()[1:3]
        self.assertTrue(his.startswith("・第 1 張：更早的一則（不在上面的聊天紀錄裡），某人#"), his)
        self.assertIn("發問的這則 @ 了貼的人", his)
        self.assertTrue(theirs.startswith("・第 2 張：聊天紀錄 #1，"), theirs)
        self.assertIn("#2 回覆的就是這張", theirs)
        self.assertNotIn("這次沒附", kw["image_note"])

    def test_a_mentioned_persons_earlier_picture_that_failed_to_download_leaves_the_discussed_one_in(self):
        # 往前找到的不擋聊天紀錄裡別人在講的那張，抓不到也一樣；他更早那張沒抓到照樣講
        self._others_are_discussing_a_picture()
        self.older = [self._earlier_by_mentioned(6100, 30)]       # 沒列在 images：抓不到
        self._run(_message(f"<@{MENTIONED}> 上面那張在笑什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["THEIRS"], kw["images"])
        self.assertIn("att://6100/0", self.fetched)
        self.assertIn("貼的圖沒抓到，你沒看到：發問的這則 @ 了貼的人", kw["prompt"], "要講他更早那張沒抓到")

    def test_a_mentioned_persons_picture_in_the_chat_window_keeps_others_out_beside_one_read_back(self):
        # @ 了兩個人：甲的圖在聊天紀錄裡、乙的要往前讀。甲那張照舊擋別人在講的那張（抓到沒有都一樣），
        # 不因為另外還有往前讀到的就放行
        other = 633333333333333333
        for fetched in (True, False):
            with self.subTest(fetched=fetched):
                self.llm.generate_reply.reset_mock()
                self.fetched.clear()
                self._others_are_discussing_a_picture()
                self.window.append(_message("", author_id=other, mid=6300, attachments=[_att(6300)],
                                            created_at=NOW - timedelta(minutes=3)))
                self.older = [self._earlier_by_mentioned(6100, 45)]
                self.images[6100] = ["HIS"]
                if fetched:
                    self.images[6300] = ["OTHER"]
                else:
                    self.images.pop(6300, None)
                self._run(_message(f"<@{other}> <@{MENTIONED}> 上面那張在笑什麼"), directed=True)
                self.assertEqual(["OTHER", "HIS"] if fetched else ["HIS"], self._generate_kwargs()["images"])
                self.assertIn("att://6100/0", self.fetched)
                self.assertNotIn("att://6000/0", self.fetched)

    def test_reading_back_takes_only_what_the_mentioned_person_posted(self):
        # bot 替他轉的連結照原貼者認，但轉貼沒有貼的圖、預覽這組不收；bot 自己貼的圖不是他的
        link = _message("https://x.com/a/status/1", author_id=MENTIONED, mid=6101,
                        created_at=NOW - timedelta(minutes=35), embeds=[_preview("https://i.example/a.jpg")])
        repost = _message("https://fixupx.com/a/status/1", author_id=BOT_ID, mid=6102,
                          created_at=NOW - timedelta(minutes=35), embeds=[_preview("https://i.example/r.jpg")],
                          reference=SimpleNamespace(message_id=6101, resolved=link))
        repost.author.bot = True
        hers = _message("", author_id=BOT_ID, mid=6103, attachments=[_att(6103)], created_at=NOW - timedelta(minutes=32))
        hers.author.bot = True
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 40), link, repost, hers]
        self.images.update({6100: ["TAGGED"], 6103: ["HERS"]})
        self.preview_frames.update({"https://i.example/a.jpg": ["THUMB"], "https://i.example/r.jpg": ["THUMB2"]})
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertEqual(["TAGGED"], self._generate_kwargs()["images"])
        self.assertEqual(["att://6100/0"], self.fetched)

    def test_the_replied_picture_says_who_posted_it_and_who_replied_to_it(self):
        picture = self._said("", 6000, 9, image=True)
        self.window = [picture]
        self.replied = picture
        self.images[6000] = ["PIC"]
        self._run(_message("這張是什麼", reference=SimpleNamespace(message_id=6000, resolved=None)), directed=True)
        self.assertEqual(["PIC"], self._generate_kwargs()["images"], "被回覆那則也在聊天紀錄裡，不重複收")
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1 張：聊天紀錄 #1，某人#"), line)
        self.assertIn("19:51 貼的", line)
        self.assertIn("發問的這則 回覆的就是這張", line)

    def test_a_moving_picture_is_listed_as_one_picture_in_several_frames(self):
        msg = _message("看這兩張", attachments=[_att(7001, 0, "a.gif"), _att(7001, 1, "b.png")])
        self.images[7001] = [["F1", "F2", "F3", "F4"], "STILL"]
        self._run(msg, directed=True)
        lines = self._list()
        self.assertEqual("這次附了 5 張圖，照順序：", lines[0])
        self.assertTrue(lines[1].startswith("・第 1～4 張：發問的這則"), lines[1])
        self.assertTrue(lines[1].endswith("貼的動圖，同一張圖照時間順序的 4 幀"), lines[1])
        self.assertTrue(lines[2].startswith("・第 5 張：發問的這則"), lines[2])

    def test_preview_and_post_pictures_are_not_listed_as_something_a_member_posted(self):
        msg = _message("你們看這個 https://example.com/v/1", embeds=[_preview("https://i.example/a.jpg")])
        self.preview_frames["https://i.example/a.jpg"] = ["THUMB"]
        self.media[7001] = (["（X 貼文：內容）"], ["TW"])
        self._run(msg, directed=True)
        lines = self._list()
        self.assertIn("那則裡 X 貼文或表情貼圖的圖", lines[1])
        self.assertIn("那則的連結預覽縮圖", lines[2])
        self.assertNotIn("貼的", lines[1] + lines[2])

    def test_a_message_with_more_pictures_than_were_attached_says_so(self):
        msg = _message("看這兩張", attachments=[_att(7001, 0), _att(7001, 1)])
        self.images[7001] = ["ONE"]          # 第二張沒抓到
        self._run(msg, directed=True)
        self.assertTrue(self._list()[1].endswith("（那則貼了 2 張，這次只附 1 張）"), self._list()[1])

    def test_pictures_stop_being_fetched_after_two_fail(self):
        """抓不到兩張就不再抓（圖床卡住時一張要等好幾十秒）：被回覆那則的圖不去抓、照樣標沒抓到（不標的話模型會把
        手上那張 X 貼文的圖當成他回覆的那張），手上已經有的（X 貼文的圖）照收。"""
        self.replied = self._said("", 6000, 3, image=True)
        self.images[6000] = ["REPLIED"]
        self.media[6000] = ([], ["TWEET"])
        self._run(_message("看這些", attachments=[_att(7001, 0), _att(7001, 1)]), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["att://7001/0", "att://7001/1"], self.fetched)
        self.assertEqual(["TWEET"], kw["images"])
        self.assertIn("（有 2 張圖沒抓到）", kw["prompt"])
        self.assertEqual("(一張圖)（這張圖沒抓到）", kw["replied_to_text"])

    def test_after_two_misses_a_mentioned_persons_earlier_picture_is_still_named(self):
        """抓不到兩張之後照樣往前讀被 @ 的人的圖（讀 Discord 不會卡在圖床），不去抓、照樣講那則有圖沒看到。"""
        self.window = self._chatter(2)
        self.older = [self._earlier_by_mentioned(6100, 30, "我的新角色")]
        self.images[6100] = ["TAGGED"]
        self._run(_message(f"<@{MENTIONED}> 你那張是哪裡", attachments=[_att(7001, 0), _att(7001, 1)]), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["att://7001/0", "att://7001/1"], self.fetched)
        self.assertIsNone(kw["images"])
        self.assertEqual(1, len(self.history_calls))
        self.assertIn("貼的圖沒抓到，你沒看到：發問的這則 @ 了貼的人；那則寫「我的新角色」", kw["prompt"])

    # ── 連結預覽上的圖 ──
    def test_a_moving_preview_brings_all_its_frames(self):
        msg = _message("你們看這個 https://example.com/v/1", embeds=[_preview("https://i.example/a.gif")])
        self.preview_frames["https://i.example/a.gif"] = ["F1", "F2", "F3", "F4"]
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["F1", "F2", "F3", "F4"], kw["images"], "預覽的額度算個數，不把動圖的幀砍掉")
        self.assertIn("[預覽：影片標題]", kw["prompt"])

    def test_a_preview_picture_that_could_not_be_fetched_is_marked(self):
        msg = _message("你們看這個 https://example.com/v/1", embeds=[_preview("https://i.example/a.jpg")])
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertTrue(kw["prompt"].endswith("[預覽：影片標題]（這張圖沒抓到）"), kw["prompt"])

    def test_the_replied_messages_preview_picture_is_marked_too(self):
        self.replied = _message("https://example.com/v/1", author_id=EARLIER_AUTHOR, mid=6001,
                                embeds=[_preview("https://i.example/a.jpg")])
        self._run(_message("這在講什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertTrue(kw["replied_to_text"].endswith("[預覽：影片標題]（這張圖沒抓到）"), kw["replied_to_text"])
        self.preview_frames["https://i.example/a.jpg"] = ["THUMB"]
        self.llm.generate_reply.reset_mock()
        self._run(_message("這在講什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["THUMB"], kw["images"])
        self.assertNotIn("沒抓到", kw["replied_to_text"])

    # ── 剛貼的連結：讀聊天紀錄前先等它長出預覽（從 Discord 讀回來的那份之後不會再變）──
    def test_a_link_posted_just_before_the_mention_has_its_preview_in_the_chat(self):
        """先貼連結、一秒內再 @ 她：讀聊天紀錄前先等快取裡那則長出預覽，聊天紀錄那行才有 [預覽：…]；先貼的 GIF 網址那行
        才有 (圖)，他剛貼的那組才收得到。"""
        gif = _message(GIF_URL, mid=6000, created_at=NOW - timedelta(seconds=2))
        link = _message("https://example.com/v/1", mid=6001, created_at=NOW - timedelta(seconds=1))
        trigger = _message(f"<@{BOT_ID}> 你看")
        self.bot.cached_messages = [gif, link, trigger]
        self.rest_window = [gif, link]
        self.grow = {1: [(gif, [_linked()])], 2: [(link, [_preview("https://i.example/a.jpg", title="貓咪跳舞")])]}
        self.preview_frames[GIF_THUMB] = ["F1", "F2", "F3", "F4"]
        self._run(trigger, directed=True)
        kw = self._generate_kwargs()
        context = kw["chat_context"]
        self.assertEqual(2, len(context), context)
        self.assertTrue(context[0].endswith(f"{GIF_URL} (圖)"), context)
        self.assertTrue(context[1].endswith("https://example.com/v/1 [預覽：貓咪跳舞]"), context)
        self.assertEqual(2, len(self.sleeps))
        self.assertEqual(["F1", "F2", "F3", "F4"], kw["images"])
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1～4 張：聊天紀錄 #1，某人#"), line)
        self.assertIn("貼的動圖，同一張圖照時間順序的 4 幀（貼的人接著講的那幾則就在它後面）", line)

    def test_the_mentioning_message_waits_for_its_own_link_preview(self):
        msg = _message("這啥 https://example.com/v/1")
        self.grow = {1: [(msg, [_preview("https://i.example/a.jpg", title="貓咪跳舞")])]}
        self._run(msg, directed=True)
        self.assertTrue(self._generate_kwargs()["prompt"].endswith("[預覽：貓咪跳舞]（這張圖沒抓到）"))
        self.assertEqual(1, len(self.sleeps))

    def test_the_wait_counts_from_when_the_trigger_was_posted(self):
        """從觸發那則貼出算起最多等 3 秒：放了一陣子還沒長的就不會長了（排隊等著回的 @、自發插話等過靜默期），
        從現在起再等只會拖住同頻道排在後面的 @。"""
        self.now = NOW + timedelta(seconds=1)
        self._run(_message("這啥 https://example.com/v/1"), directed=True)
        self.assertEqual(4, len(self.sleeps), "貼出一秒後才輪到：只剩兩秒")
        posted = _message("這啥 https://example.com/v/1")
        for ago, left in ((10, 0.0), (-1, 3.0)):
            with mock.patch.object(ambient_reply, "_utcnow", lambda ago=ago: NOW + timedelta(seconds=ago)):
                self.assertEqual(left, ambient_reply._preview_wait_left(posted),
                                 "主機時鐘比 Discord 慢（那則看起來在未來）照設定的秒數算" if ago < 0 else "放太久不等")

    def test_only_links_members_just_posted_here_are_waited_for(self):
        trigger = _message(f"<@{BOT_ID}> 你看")
        fresh = _message("https://example.com/v/1", author_id=EARLIER_AUTHOR, mid=6001,
                         created_at=NOW - timedelta(seconds=3))
        stale = _message("https://example.com/v/2", mid=6002, created_at=NOW - timedelta(seconds=4))
        elsewhere = _message("https://example.com/v/3", mid=6003, created_at=NOW - timedelta(seconds=1))
        elsewhere.channel = SimpleNamespace(id=CHANNEL_ID + 1)
        by_bot = _message("https://example.com/v/4", author_id=BOT_ID, mid=6004, created_at=NOW - timedelta(seconds=1))
        by_bot.author.bot = True
        later = _message("https://example.com/v/5", mid=7002, created_at=NOW + timedelta(seconds=1))
        self.bot.cached_messages = [stale, fresh, elsewhere, by_bot, trigger, later]
        self.assertEqual([fresh], ambient_reply._just_posted(self.bot, trigger))
        self.assertEqual([], ambient_reply._just_posted(SimpleNamespace(user=BOT_USER), trigger), "沒有訊息快取")

    # ── 貼成網址的圖：算那則貼的圖 ──
    def _pasted(self, mid, minutes_ago, *, author_id=EARLIER_AUTHOR, picture=GIF_THUMB, url=GIF_URL):
        return _message(url, author_id=author_id, mid=mid, created_at=NOW - timedelta(minutes=minutes_ago),
                        embeds=[_linked(picture, url=url)])

    def test_asking_what_a_mentioned_person_pasted_brings_the_pasted_gif(self):
        """實例：「@琇紫 @乙 貼了什麼」，乙連貼三則同一個 Discord 附件網址、後兩則刪了。聊天紀錄裡留下的那則是貼成網址的
        動圖：算乙貼的圖收進來，清單寫成他貼的動圖，不再往前讀。"""
        self.window = [self._pasted(6100, 2, author_id=MENTIONED), *self._chatter(1, minutes_ago=1)]
        self.preview_frames[GIF_THUMB] = ["F1", "F2", "F3", "F4"]
        self._run(_message(f"<@{BOT_ID}> <@{MENTIONED}> 貼了什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["F1", "F2", "F3", "F4"], kw["images"])
        self.assertEqual([GIF_THUMB], self.fetched)
        self.assertEqual([], self.history_calls, "聊天紀錄裡就有他貼的圖，不往前讀")
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1～4 張：聊天紀錄 #1，某人#"), line)
        self.assertTrue(line.endswith("貼的動圖，同一張圖照時間順序的 4 幀（發問的這則 @ 了貼的人）"), line)

    def test_the_same_link_pasted_three_times_is_fetched_once(self):
        """乙把同一個網址連貼三則（最新那則帶簽章參數；縮圖網址每則都不同）：只抓一次，另外兩則不佔額度、不說成沒附，
        剩下的額度給他別張圖。幾乎不動、拆成一幀的 GIF 與會動的都一樣。"""
        attached = _message("", author_id=MENTIONED, mid=6100, attachments=[_att(6100)],
                            created_at=NOW - timedelta(minutes=5))
        thumbs = [f"https://media.discordapp.net/attachments/1/2/cat.gif?ex={n}" for n in (1, 2, 3)]
        urls = [GIF_URL, GIF_URL, f"{GIF_URL}?ex=69&is=68&hm=ab"]
        self.window = [attached, *(_message(url, author_id=MENTIONED, mid=6101 + n, embeds=[_linked(thumb, url=url)],
                                            created_at=NOW - timedelta(minutes=3 - n))
                                   for n, (url, thumb) in enumerate(zip(urls, thumbs)))]
        self.images[6100] = ["ATT"]
        for frames in (["G"], ["F1", "F2", "F3", "F4"]):
            with self.subTest(frames=frames):
                self.llm.generate_reply.reset_mock()
                self.fetched.clear()
                self.preview_frames = {thumb: frames for thumb in thumbs}
                self._run(_message(f"<@{BOT_ID}> <@{MENTIONED}> 貼了什麼"), directed=True)
                kw = self._generate_kwargs()
                self.assertEqual([*frames, "ATT"], kw["images"])
                self.assertEqual([thumbs[2], "att://6100/0"], self.fetched)
                self.assertNotIn("沒附", kw["image_note"])

    def test_a_second_gif_picker_picture_is_left_out_once_one_moves(self):
        """觸發那則貼了 GIF 面板的圖、又回覆另一張：GIF 面板的圖會動卻沒標，照動圖算，一輪只收一張，被回覆那張不抓、
        在它後面講沒看到。"""
        thumbs = {name: f"https://images-ext-1.discordapp.net/klipy/{name}.webp" for name in "ab"}
        self.replied = _message("https://klipy.com/gifs/b", author_id=EARLIER_AUTHOR, mid=6000,
                                created_at=NOW - timedelta(minutes=2),
                                embeds=[_linked(thumbs["b"], url="https://klipy.com/gifs/b", kind="gifv", title="乙")])
        trigger = _message("https://klipy.com/gifs/a", reference=SimpleNamespace(message_id=6000, resolved=None),
                           embeds=[_linked(thumbs["a"], url="https://klipy.com/gifs/a", kind="gifv", title="甲")])
        self.preview_frames = {thumbs["a"]: ["A1", "A2", "A3", "A4"], thumbs["b"]: ["B1", "B2", "B3", "B4"]}
        self._run(trigger, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual((["A1", "A2", "A3", "A4"], [thumbs["a"]]), (kw["images"], self.fetched))
        self.assertEqual("https://klipy.com/gifs/b [預覽：乙]（這則貼的圖這次沒附，你沒看到）", kw["replied_to_text"])

    def test_a_mentioned_persons_pasted_picture_before_the_chat_window_is_read_back(self):
        self.window = self._chatter(2)
        self.older = [self._pasted(6100, 30, author_id=MENTIONED)]
        self.preview_frames[GIF_THUMB] = ["F1", "F2"]
        logs = self._read_back_logs(_message(f"<@{MENTIONED}> 你那張是哪裡"), directed=True)
        self.assertEqual(["F1", "F2"], self._generate_kwargs()["images"])
        self.assertTrue(self._list()[1].startswith("・第 1～2 張：更早的一則（不在上面的聊天紀錄裡），某人#"))
        self.assertEqual(1, len(logs))
        self.assertIn("讀了 1 則，1 則是他們貼的圖", logs[0])

    def test_a_picture_pasted_in_the_mentioning_message_is_what_it_posted(self):
        """「@琇紫 這啥 <圖片網址>」：等它長出嵌入，收成發問的這則貼的圖（不是連結預覽），只抓一次。"""
        msg = _message(f"<@{BOT_ID}> 這啥 {SHOT_URL}")
        self.grow = {2: [(msg, [_linked(SHOT_THUMB, url=SHOT_URL)])]}
        self.preview_frames[SHOT_THUMB] = ["SHOT"]
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual((["SHOT"], [SHOT_THUMB], 2), (kw["images"], self.fetched, len(self.sleeps)))
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1 張：發問的這則，某人#"), line)
        self.assertTrue(line.endswith("20:00 貼的"), line)

    def test_a_pasted_picture_whose_embed_comes_after_the_wait_is_still_taken(self):
        """等完了還沒長出嵌入、查 X 那段才長出來：照樣收成發問的這則貼的圖；抓不到照樣在那則後面標。"""
        msg = _message(f"這啥 {SHOT_URL}")
        self.media_grow[msg.id] = [_linked(SHOT_THUMB, url=SHOT_URL)]
        self.preview_frames[SHOT_THUMB] = ["SHOT"]
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual((["SHOT"], [SHOT_THUMB], 6), (kw["images"], self.fetched, len(self.sleeps)))
        self.assertTrue(self._list()[1].startswith("・第 1 張：發問的這則，某人#"))

        self.llm.generate_reply.reset_mock()
        msg = _message(f"這啥 {SHOT_URL}")
        self.media_grow[msg.id] = [_linked(SHOT_THUMB, url=SHOT_URL)]
        self.preview_frames.clear()
        self._run(msg, directed=True)
        self.assertEqual(f"這啥 {SHOT_URL}\n（這張圖沒抓到）", self._generate_kwargs()["prompt"])

    def test_a_late_pasted_gif_gets_the_moving_slot_before_the_replied_one(self):
        """等完才長出嵌入的網址動圖排在被回覆那則前面：又回覆另一張動圖時，一輪一張的動圖名額給發問的這則。"""
        self.replied = _message("", author_id=EARLIER_AUTHOR, mid=6000, attachments=[_att(6000, 0, "b.gif")],
                                created_at=NOW - timedelta(minutes=2))
        self.images[6000] = [["B1", "B2", "B3", "B4"]]
        msg = _message(f"這啥 {GIF_URL}", reference=SimpleNamespace(message_id=6000, resolved=None))
        self.media_grow[msg.id] = [_linked()]
        self.preview_frames[GIF_THUMB] = ["F1", "F2", "F3", "F4"]
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual((["F1", "F2", "F3", "F4"], [GIF_THUMB]), (kw["images"], self.fetched))
        self.assertTrue(self._list()[1].startswith("・第 1～4 張：發問的這則，某人#"), self._list()[1])

    def test_a_replied_pasted_picture_is_what_that_message_posted(self):
        replied = self._pasted(6000, 3, picture=SHOT_THUMB, url=SHOT_URL)
        self.window = [replied]
        self.replied = replied
        self.preview_frames[SHOT_THUMB] = ["SHOT"]
        self._run(_message("這張是什麼", reference=SimpleNamespace(message_id=6000, resolved=None)), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual((["SHOT"], [SHOT_THUMB]), (kw["images"], self.fetched), "只收一次，算被回覆那則貼的")
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1 張：聊天紀錄 #1，某人#"), line)
        self.assertTrue(line.endswith("貼的（發問的這則 回覆的就是這張）"), line)

    def test_a_pasted_picture_that_was_not_taken_is_named_as_unseen(self):
        self.window = [self._pasted(6000, 5)]
        self._run(_message("今天好冷"))
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("標 (圖) 的行（#1）這次都沒附，那些圖你沒看到", kw["chat_context"][-1])

    def test_a_spontaneous_turn_ending_on_a_pasted_gif_lists_it_as_posted(self):
        talk = _message("這也太好笑", mid=7000, created_at=NOW - timedelta(seconds=5))
        gif = _message(GIF_URL, embeds=[_linked()])
        self.preview_frames[GIF_THUMB] = ["F1", "F2", "F3", "F4"]
        self._run(gif, burst=[talk, gif])
        kw = self._generate_kwargs()
        self.assertEqual((["F1", "F2", "F3", "F4"], [GIF_THUMB]), (kw["images"], self.fetched))
        self.assertTrue(kw["chat_context"][-1].endswith(f"{GIF_URL} (圖)"), kw["chat_context"][-1])
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1～4 張：聊天紀錄 #1，某人#"), line)
        self.assertIn("貼的動圖", line)
        self.assertNotIn("連結預覽", kw["image_note"])

    def test_a_tweet_gif_conversion_link_is_seen_as_the_moving_picture_he_posted(self):
        """實例：群友貼了 vxtwitter 把推特 GIF 轉成 avif 的網址（Discord 顯示成一張會動的圖，模型看不懂 avif、Discord 代理
        也不給抓），有人回覆它問她。收成那則貼的動圖：只抓網址裡那支 mp4、拆成幾幀送給模型，清單寫成貼的動圖。"""
        from PIL import Image

        mp4 = "https://video.twimg.com/tweet_video/HYDt6_EXUAEBwby.mp4"
        convert = f"https://gifconvert.vxtwitter.com/convert.avif?url={mp4}"
        embed = SimpleNamespace(type="image", url=convert, title=None, description=None, image=None,
                                thumbnail=SimpleNamespace(url=convert, proxy_url="https://images-ext-1.discordapp.net/x",
                                                          width=476, height=480, content_type="image/avif",
                                                          flags=SimpleNamespace(animated=True)))
        gif = _message(convert, author_id=EARLIER_AUTHOR, mid=6000, created_at=NOW - timedelta(minutes=1),
                       embeds=[embed])
        self.window = [gif]
        self.replied = gif
        colours = [(200, 30, 30), (30, 200, 30), (30, 30, 200)]

        def png(colour):
            buf = io.BytesIO()
            Image.new("RGB", (476, 480), colour).save(buf, format="PNG")
            return buf.getvalue()

        async def network(session, url, **kwargs):
            self.fetched.append(url)
            return Fetched(b"MP4", status=200) if url == mp4 else Fetched(None, "HTTP 403", "gone", 403)

        async def key_frames(path, max_frames, **kwargs):
            return [png(colour) for colour in colours][:max_frames]

        self.network = network
        with mock.patch.object(vision_image, "video_key_frames", key_frames):
            self._run(_message(f"<@{BOT_ID}> 這隻貓在幹嘛", reference=SimpleNamespace(message_id=6000, resolved=None)),
                      directed=True)
        kw = self._generate_kwargs()
        self.assertEqual([mp4], self.fetched, "只抓那支 mp4，不抓代理與轉檔網址")
        sent = [Image.open(io.BytesIO(base64.b64decode(frame))).convert("RGB").getpixel((5, 5)) for frame in kw["images"]]
        self.assertEqual(colours, sent)
        line = self._list()[1]
        self.assertTrue(line.startswith("・第 1～3 張：聊天紀錄 #1，某人#"), line)
        self.assertTrue(line.endswith("貼的動圖，同一張圖照時間順序的 3 幀（發問的這則 回覆的就是這張）"), line)
        self.assertNotIn("沒抓到", kw["prompt"])

    def test_only_pasted_gifs_still_do_not_wake_her_up(self):
        """自發插話的內容閘只認附件的圖：只貼 GIF 網址的一段跟純貼圖一樣，不讓她自己插話。"""
        gif = _message(GIF_URL, embeds=[_linked()])
        self._run(gif, burst=[gif])
        self.llm.generate_reply.assert_not_awaited()
        self.assertEqual(["整段 burst（1 則）都沒有可聊的內容"], self.skips)

    def test_pasted_pictures_stop_being_fetched_after_two_fail(self):
        pictures = [(f"https://a.example/{n}.png", f"https://images-ext-1.discordapp.net/{n}.png") for n in range(3)]
        msg = _message("看這些 " + " ".join(url for url, _thumb in pictures),
                       embeds=[_linked(thumb, url=url) for url, thumb in pictures])
        self._run(msg, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual([thumb for _url, thumb in pictures[:2]], self.fetched)
        self.assertTrue(kw["prompt"].endswith("（有 3 張圖沒抓到）"), kw["prompt"])

    # ── 回覆鏈再往前的圖：有名額就收，近的優先 ──
    def _said(self, text, mid, minutes_ago, *, image=False):
        attachments = [SimpleNamespace(filename=f"{mid}.png", size=10)] if image else []
        return _message(text, author_id=EARLIER_AUTHOR, mid=mid, attachments=attachments,
                        created_at=NOW - timedelta(minutes=minutes_ago))

    def _chain(self, *older):
        """觸發那則回 older[0]，older[0] 回 older[1]，依此類推。"""
        self.replied = older[0]
        for newer, earlier in zip(older, older[1:]):
            self.chain[newer.id] = earlier

    def test_a_followup_two_replies_from_the_picture_gets_it_again(self):
        self._chain(self._said("背景那台我看不太清楚", 6001, 6),
                    self._said("阿怎麼沒有聲優本人", 6000, 9, image=True))
        self.images[6000] = ["PIC"]
        self._run(_message("那背景機體的聲優是誰"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["PIC"], kw["images"])
        self.assertEqual("背景那台我看不太清楚", kw["replied_to_text"], "圖的說明在圖片清單，不接在被回覆那則後面")
        line = kw["image_note"].splitlines()[1]
        self.assertTrue(line.startswith("・第 1 張：更早的一則（不在上面的聊天紀錄裡）"), line)
        self.assertIn("19:51 貼的", line, "要講圖是幾點貼的（本機時區）")
        self.assertIn("某人#", line)
        self.assertIn("沿著這串回覆往前找到的", line)
        self.assertIn("那則寫「阿怎麼沒有聲優本人」", line)

    def test_spontaneous_followups_get_the_picture_too(self):
        self._chain(self._said("背景那台我看不太清楚", 6001, 6),
                    self._said("", 6000, 9, image=True))
        self.images[6000] = ["PIC"]
        self._run(_message("我也看不到背景"))
        self.assertEqual(["PIC"], self._generate_kwargs()["images"])

    def test_the_picture_can_be_six_messages_back_but_not_seven(self):
        older = [self._said(f"第{n}則", 6000 + n, n) for n in range(1, 8)]
        older[5].attachments = [_att(6006)]
        self.images[6006] = ["SIX"]
        self._chain(*older)
        self._run(_message("所以呢"), directed=True)
        self.assertEqual(["SIX"], self._generate_kwargs()["images"])

        self.llm.generate_reply.reset_mock()
        older[5].attachments = []
        older[6].attachments = [_att(6007)]
        self.images[6007] = ["SEVEN"]
        self.looked_up.clear()
        self._run(_message("所以呢"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertNotIn(6006, self.looked_up, "第 6 則就停，不再往前讀")

    def test_a_picture_from_over_an_hour_ago_is_not_brought_back(self):
        self._chain(self._said("後來呢", 6002, 5), self._said("早就換話題了", 6001, 61),
                    self._said("", 6000, 62, image=True))
        self.images[6000] = ["OLD"]
        self._run(_message("然後咧"), directed=True)
        self.assertIsNone(self._generate_kwargs()["images"])
        self.assertNotIn(6001, self.looked_up, "碰到太舊的一則就停：再往前只會更舊")

    def test_a_picture_from_within_the_hour_is_brought_back(self):
        self._chain(self._said("後來呢", 6002, 5), self._said("", 6000, 59, image=True))
        self.images[6000] = ["PIC"]
        self._run(_message("然後咧"), directed=True)
        self.assertEqual(["PIC"], self._generate_kwargs()["images"])

    def test_chain_pictures_are_taken_nearest_first_until_full(self):
        self._chain(self._said("回你", 6005, 2), self._said("第一張", 6004, 3, image=True),
                    self._said("第二張", 6003, 4, image=True), self._said("第三張", 6002, 5, image=True),
                    self._said("第四張", 6001, 6, image=True))
        for mid, name in ((6004, "P1"), (6003, "P2"), (6002, "P3"), (6001, "P4")):
            self.images[mid] = [name]
        self._run(_message("哪張"), directed=True)
        self.assertEqual(["P1", "P2", "P3"], self._generate_kwargs()["images"])
        self.assertNotIn(6002, self.looked_up, "收滿就不再往回讀")

    def test_the_chain_is_followed_even_when_the_trigger_or_the_replied_message_has_a_picture(self):
        picture = self._said("", 6000, 9, image=True)
        self.images[6000] = ["CHAIN"]
        trigger = _message("那這張呢", attachments=[_att(7001)])
        self.images[trigger.id] = ["NEW"]
        self._chain(self._said("回你", 6001, 6), picture)
        self._run(trigger, directed=True)
        self.assertEqual(["NEW", "CHAIN"], self._generate_kwargs()["images"])
        lines = self._list()
        self.assertTrue(lines[1].startswith("・第 1 張：發問的這則，"), lines[1])
        self.assertIn("沿著這串回覆往前找到的", lines[2])

        self.llm.generate_reply.reset_mock()
        self._chain(self._said("", 6001, 6, image=True), picture)
        self.images[6001] = ["REPLIED"]
        self._run(_message("那這張呢"), directed=True)
        self.assertEqual(["REPLIED", "CHAIN"], self._generate_kwargs()["images"])

    def test_an_older_picture_is_not_passed_off_as_the_one_that_failed_to_download(self):
        self._chain(self._said("回你", 6001, 6), self._said("", 6000, 9, image=True))
        self.images[6000] = ["CHAIN"]
        self._run(_message("那這張呢", attachments=[_att(7001)]), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["CHAIN"], kw["images"])
        self.assertIn("（這張圖沒抓到）", kw["prompt"], "自己貼的那張沒抓到要講")
        self.assertNotIn("沒抓到，你沒看到", kw["prompt"], "自己這則不是更早的一則")
        self.assertTrue(self._list()[1].startswith("・第 1 張：更早的一則"), "補上的舊圖要標明是更早的一則")
        self.assertNotIn("發問的這則，", kw["image_note"])

    def test_chain_pictures_come_after_what_the_replied_message_brought(self):
        self._chain(self._said("https://x.com/a/status/1", 6001, 6), self._said("", 6000, 9, image=True))
        self.images[6000] = ["CHAIN"]
        self.media[6001] = (["（X 貼文：內容）"], ["TW"])
        self._run(_message("這篇在講啥"), directed=True)
        self.assertEqual(["TW", "CHAIN"], self._generate_kwargs()["images"])

    def test_the_chain_picture_comes_even_when_the_replied_message_has_no_text(self):
        self._chain(self._said("", 6001, 6), self._said("", 6000, 9, image=True))
        self.images[6000] = ["CHAIN"]
        self._run(_message("然後咧"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["CHAIN"], kw["images"])
        self.assertIsNone(kw["replied_to_text"])
        self.assertIn("沿著這串回覆往前找到的", kw["image_note"], "圖是哪來的由圖片清單講")

    # ── 追問它的話：先附它當時對著講的那一則的圖 ──
    def _it_said(self, text, mid, minutes_ago, *, about=None):
        """它的一句插話；about 是當時觸發它的那則（互動紀錄記的），給了就讀得到。"""
        said = _message(text, author_id=BOT_ID, mid=mid, created_at=NOW - timedelta(minutes=minutes_ago))
        if about is not None:
            self.said_about[mid] = str(about.id)
            self.by_id[about.id] = about
        return said

    def test_asking_about_what_it_said_brings_back_the_picture_it_was_looking_at(self):
        # 實例：它看了甲後來貼的哭臉，用回覆指向的卻是乙那句「我沒哭」（那句回的是更早的梗圖）。乙回它
        # 「你看一下圖是誰發的」：只順著回覆走會附到梗圖，它手上就不是當初看的那張
        meme = self._said("", 6000, 9, image=True)
        crying = self._said("", 6002, 6, image=True)
        self._chain(self._it_said("淚都噴到麥克風上了欸，沒哭。", 6003, 4, about=crying),
                    self._said("我沒哭", 6001, 7), meme)
        self.images[6000], self.images[6002] = ["MEME"], ["CRYING"]
        self._run(_message("你看一下圖是誰發的好嗎"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["CRYING", "MEME"], kw["images"], "它當時看的那張排前面")
        lines = self._list()
        self.assertTrue(lines[1].endswith("19:54 貼的（你 19:56 那句就是看了這張講的）"), lines[1])
        self.assertIn("沿著這串回覆往前找到的", lines[2])

    def test_the_picture_it_looked_at_is_taken_once_when_it_also_replied_to_it(self):
        picture = self._said("這張好笑", 6000, 6, image=True)
        self._chain(self._it_said("確實", 6001, 4, about=picture), picture)
        self.images[6000] = ["PIC"]
        self._run(_message("哪裡好笑"), directed=True)
        self.assertEqual(["PIC"], self._generate_kwargs()["images"])
        self.assertIn("那句就是看了這張講的", self._list()[1])

    def test_only_its_own_talk_is_looked_up_in_the_interaction_records(self):
        repost = _message("https://fixupx.com/a/status/1", author_id=BOT_ID, mid=6002,
                          created_at=NOW - timedelta(minutes=3))
        repost.author.bot = True                                # 它的自動轉貼不是插話
        self._chain(self._said("回你", 6003, 2), repost, self._said("更早", 6001, 5))
        self._run(_message("所以呢"), directed=True)
        self.assertEqual([], self.asked_about)

    def test_what_it_looked_at_is_skipped_when_that_message_is_gone(self):
        gone = self._said("", 6000, 6, image=True)
        self._chain(self._it_said("確實", 6001, 4, about=gone))
        self.by_id.clear()                                      # 那則已刪，讀不到
        self._run(_message("哪裡好笑"), directed=True)
        self.assertEqual([6001], self.asked_about)
        self.assertIsNone(self._generate_kwargs()["images"])

    def test_a_failed_download_of_the_chain_picture_adds_nothing(self):
        self._chain(self._said("回你", 6001, 6), self._said("", 6000, 9, image=True))
        self._run(_message("那背景呢"), directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIsNone(kw["image_note"], "沒附到圖就沒有圖片清單")
        self.assertEqual("回你", kw["replied_to_text"])

    def test_a_replied_picture_that_could_not_be_fetched_is_marked(self):
        self.replied = self._said("", 6001, 3, image=True)
        self._run(_message("這張圖是什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertEqual("(一張圖)（這張圖沒抓到）", kw["replied_to_text"])

    def test_the_latest_picture_that_could_not_be_fetched_is_marked(self):
        self._run(_message("看這兩張", attachments=[SimpleNamespace(filename="a.png", size=10),
                                                  SimpleNamespace(filename="b.png", size=10)]), directed=True)
        kw = self._generate_kwargs()
        self.assertIsNone(kw["images"])
        self.assertIn("看這兩張", kw["prompt"])
        self.assertIn("（有 2 張圖沒抓到）", kw["prompt"])

    def test_pictures_that_arrived_are_not_marked(self):
        self.replied = self._said("", 6001, 3, image=True)
        self.images[6001] = ["PIC"]
        self._run(_message("這張圖是什麼"), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual(["PIC"], kw["images"])
        self.assertEqual("(一張圖)", kw["replied_to_text"])

    def test_a_replied_picture_left_out_is_named_unseen(self):
        """被回覆那則不在聊天紀錄裡、它的圖被名額擋下（動圖名額用完、張數滿了）：在它後面講明沒看到，那則的字在
        <reply_to> 裡，不講的話模型以為看過。"""
        moving = _message("你看", attachments=[_att(7001, 0, "a.gif")])
        cases = {"動圖名額用完": (moving, [["A1", "A2", "A3", "A4"]], "b.gif"),
                 "張數滿了": (_message("你看", attachments=[_att(7001, n) for n in range(3)]), ["S0", "S1", "S2"], "b.png")}
        for name, (trigger, mine, theirs) in cases.items():
            with self.subTest(name):
                self.llm.generate_reply.reset_mock()
                self.fetched.clear()
                self.replied = _message("", author_id=EARLIER_AUTHOR, mid=6000, attachments=[_att(6000, 0, theirs)],
                                        created_at=NOW - timedelta(minutes=2))
                self.images = {7001: mine, 6000: [["B1", "B2", "B3", "B4"]]}
                self._run(trigger, directed=True)
                kw = self._generate_kwargs()
                self.assertNotIn("att://6000/0", self.fetched)
                self.assertEqual("(一張圖)（這則貼的圖這次沒附，你沒看到）", kw["replied_to_text"])

        # 在聊天紀錄裡的照圖片清單講「這次沒附」，不重複
        self.llm.generate_reply.reset_mock()
        self.replied = _message("", author_id=EARLIER_AUTHOR, mid=6000, attachments=[_att(6000, 0, "b.gif")],
                                created_at=NOW - timedelta(minutes=2))
        self.window = [self.replied]
        self.images = {7001: [["A1", "A2", "A3", "A4"]], 6000: [["B1", "B2", "B3", "B4"]]}
        self._run(moving, directed=True)
        kw = self._generate_kwargs()
        self.assertEqual("(一張圖)", kw["replied_to_text"])
        self.assertIn("（#1）這次沒附", kw["image_note"])

    def test_a_replied_picture_seen_in_the_latest_message_is_not_named_unseen(self):
        """被回覆那則貼的是發問的這則也貼了的同一張（同一個網址）：她看過那張，不講沒看到。"""
        self.replied = _message(GIF_URL, author_id=EARLIER_AUTHOR, mid=6000, created_at=NOW - timedelta(minutes=2),
                                embeds=[_linked("https://media.discordapp.net/attachments/1/2/cat.gif?ex=9")])
        self.preview_frames[GIF_THUMB] = ["F1", "F2", "F3", "F4"]
        self._run(_message(GIF_URL, embeds=[_linked()]), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual((["F1", "F2", "F3", "F4"], [GIF_THUMB]), (kw["images"], self.fetched))
        self.assertEqual(GIF_URL, kw["replied_to_text"])

    def test_persona_memory_and_tags_are_one_persona_context(self):
        self.persona_cards, self.memory_lines, self.tag_lines = ["卡"], ["偏好"], ["招牌"]
        self._run(_message(), directed=True)
        self.assertEqual(["卡", "偏好", "招牌"], self._generate_kwargs()["persona_context"])

    def test_grudge_adds_the_mood_only_when_that_person_mentions_it(self):
        self.grudges = {SPEAKER: ambient_insult.Grudge(last_at=NOW, times=2)}
        self._run(_message(), directed=True)
        self.assertIn("【你的心情】", self._generate_kwargs()["system"])
        self.llm.generate_reply.reset_mock()
        self.grudges = {}
        self._run(_message(), directed=True)
        self.assertEqual("SYS", self._generate_kwargs()["system"])

    def test_generation_uses_the_ambient_model_and_timeout(self):
        self._run(_message(), directed=True)
        kw = self._generate_kwargs()
        self.assertEqual("m", kw["model"])
        self.assertEqual(kw["model"], self.prompt_model, "組 system 時挑補丁的模型，就是送請求的那一顆")
        self.assertEqual(int(ambient_reply._SETTINGS.pass_timeout_seconds), kw["timeout"])
        self.assertTrue(kw["trace_id"].startswith(f"amb-{CHANNEL_ID}-"))

    # ── 模型說了什麼 → 送到哪 ──
    def test_pass_sends_nothing_but_is_logged_for_debug(self):
        for reply in ("[PASS]", "[Pass]", "pass", ""):
            with self.subTest(reply=reply):
                self.debug_writes.clear()
                self._model_says(reply)
                msg = _message()
                self._run(msg, directed=True)
                msg.reply.assert_not_awaited()
                self.assertEqual("pass", self.debug_writes[-1]["outcome"])
        self.record_interaction.assert_not_awaited()

    def test_error_sends_nothing_and_records_the_kind(self):
        self._model_says("", error_kind="timeout")
        msg = _message()
        self._run(msg, directed=True)
        msg.reply.assert_not_awaited()
        self.assertEqual("error:timeout", self.debug_writes[-1]["outcome"])
        self.assertEqual(0.0, self.tracker["last_ts"])

    def test_directed_answer_replies_to_the_trigger_without_pinging(self):
        self._model_says("上個版本的。")
        msg = _message()
        self._run(msg, directed=True)
        args, kwargs = msg.reply.await_args
        self.assertEqual(("上個版本的。",), args)
        self.assertFalse(kwargs["mention_author"])
        self.assertFalse(kwargs["allowed_mentions"].everyone or kwargs["allowed_mentions"].users, "回覆不 @ 任何人")
        msg.channel.send.assert_not_awaited()
        self.assertEqual("reply", self.debug_writes[-1]["outcome"])
        self.assertEqual("上個版本的。", self.debug_writes[-1]["reply"])

    def test_directed_reply_falls_back_to_the_channel_when_the_trigger_is_gone(self):
        self._model_says("在。")
        msg = _message()
        msg.reply.side_effect = _http_error()
        with self.assertNoLogs("llm.ambient.ambient_reply", level="WARNING"):
            self._run(msg, directed=True)
        msg.channel.send.assert_awaited_once()
        self.assertEqual("在。", msg.channel.send.await_args.args[0])
        self.assertEqual("9001", self._state()["last_reply_message_id"])

    def test_the_fallback_log_tells_a_deleted_trigger_from_other_send_errors(self):
        reference_gone = {"message_reference": {"_errors": [
            {"code": "MESSAGE_REFERENCE_UNKNOWN_MESSAGE", "message": "Unknown message"}]}}
        other_field = {"content": {"_errors": [{"code": "BASE_TYPE_MAX_LENGTH", "message": "Too long"}]}}
        cases = {
            "回覆對象不在（表單錯誤落在 message_reference）": (
                _discord_error(400, 50035, "Invalid Form Body", reference_gone), True),
            "Unknown Message": (_discord_error(404, 10008, "Unknown Message"), True),
            "別的欄位的表單錯誤": (_discord_error(400, 50035, "Invalid Form Body", other_field), False),
            "伺服器錯誤": (_discord_error(500, 0, "Internal Server Error"), False),
        }
        for label, (error, gone) in cases.items():
            with self.subTest(label):
                ambient_reply._PROC_STATE.clear()
                self.tracker.update(last_ts=0.0, hour_count=0)
                self._model_says("在。")
                msg = _message()
                msg.reply.side_effect = error
                with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                    self._run(msg, directed=True)
                msg.channel.send.assert_awaited_once()   # 不論哪種錯都改發頻道
                fallback = [line for line in logs.output if "改直接發頻道" in line]
                self.assertEqual(1, len(fallback))
                self.assertEqual(gone, "原訊息已刪" in fallback[0])
                self.assertEqual(not gone, "送出失敗" in fallback[0])

    def test_spontaneous_answer_replies_to_the_line_the_model_chose(self):
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        self._model_says("#1\n我也覺得")
        msg = _message()
        self._run(msg)
        args, kwargs = self.earlier.reply.await_args
        self.assertEqual(("我也覺得",), args)
        self.assertFalse(kwargs["mention_author"])
        self.assertFalse(kwargs["allowed_mentions"].everyone or kwargs["allowed_mentions"].users)
        msg.channel.send.assert_not_awaited()
        self.assertEqual("#1\n我也覺得", self.debug_writes[-1]["reply"])   # debug 留原樣，看得出選了哪條
        self.assertEqual(EARLIER_AUTHOR, self._state()["last_anchor_author_id"])

    def test_spontaneous_answer_can_anchor_on_the_trigger_itself(self):
        # 觸發訊息也有編號（接在脈絡最大號之後）；模型選它就 reply 它
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        self._model_says("#2\n我也覺得")
        msg = _message()
        self._run(msg)
        args, kwargs = msg.reply.await_args
        self.assertEqual((("我也覺得",), False), (args, kwargs["mention_author"]))
        msg.channel.send.assert_not_awaited()

    def test_spontaneous_answer_without_a_number_is_sent_bare(self):
        self._model_says("我也覺得")
        msg = _message()
        self._run(msg)
        msg.reply.assert_not_awaited()
        msg.channel.send.assert_awaited_once()
        self.assertEqual("我也覺得", msg.channel.send.await_args.args[0])
        self.assertEqual(SPEAKER, self._state()["last_anchor_author_id"])

    def test_spontaneous_anchor_failure_falls_back_to_bare_send(self):
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        self.earlier.reply.side_effect = _http_error()
        self._model_says("#1\n我也覺得")
        msg = _message()
        self._run(msg)
        msg.channel.send.assert_awaited_once()

    def test_send_failure_counts_nothing(self):
        self._model_says("我也覺得")
        msg = _message()
        msg.channel.send.side_effect = _http_error("boom")
        with self.assertLogs("llm.ambient.ambient_reply", level="WARNING"):
            self._run(msg)
        self.assertEqual(0, self.tracker["hour_count"])
        self.assertFalse(self._state().get("followup_armed"))
        self.record_interaction.assert_not_awaited()

    def test_reply_aimed_at_a_recent_insulter_is_dropped_before_sending(self):
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        self.grudges = {EARLIER_AUTHOR: ambient_insult.Grudge(last_at=NOW, times=1)}
        self._model_says("#1\n我也覺得")
        msg = _message()
        self._run(msg)
        self.earlier.reply.assert_not_awaited()
        msg.channel.send.assert_not_awaited()
        self.record_interaction.assert_not_awaited()

    # ── 送出後的記帳 ──
    def test_only_spontaneous_replies_consume_cooldown_and_quota(self):
        self._model_says("嗯")
        self._run(_message(), directed=True)
        self.assertEqual((0.0, 0), (self.tracker["last_ts"], self.tracker["hour_count"]))
        self._run(_message(), directed=True, followup=True)
        self.assertEqual((0.0, 1), (self.tracker["last_ts"], self.tracker["hour_count"]))
        self.tracker["hour_count"] = 0
        self._run(_message())
        self.assertGreater(self.tracker["last_ts"], 0.0)
        self.assertEqual(1, self.tracker["hour_count"])

    def test_sending_arms_the_followup_and_resets_the_chain_unless_following_up(self):
        self._model_says("嗯")
        self._state()["followup_chain"] = 3
        self._run(_message(), directed=True, followup=True)
        state = self._state()
        self.assertTrue(state["followup_armed"])
        self.assertEqual("9002", state["last_reply_message_id"])
        self.assertIsNotNone(state.get("last_reply_at"), "下一輪要比對她是不是在觸發那則之後講過話")
        self.assertEqual(3, state["followup_chain"])
        self._run(_message(), directed=True)
        self.assertEqual(0, self._state()["followup_chain"])

    def test_interaction_record_carries_kind_text_and_explore_flag(self):
        self.hook = _hook(explore=True)
        self._model_says("好喔")
        msg = _message("這版的新角色輸出真的高嗎")
        self._run(msg)
        kw = self.record_interaction.await_args.kwargs
        self.assertEqual((False, False, True), (kw["directed"], kw["followup"], kw["explore_sample"]))
        self.assertEqual("好喔", kw["reply"])
        self.assertEqual("這版的新角色輸出真的高嗎", kw["stripped"])
        self.assertEqual(9001, kw["sent_msg"].id)   # 沒給編號→裸送到頻道
        self.assertTrue(kw["trace_id"].startswith("amb-"))

    def test_followup_record_is_marked_as_followup(self):
        self._model_says("嗯")
        self._run(_message(), directed=True, followup=True)
        kw = self.record_interaction.await_args.kwargs
        self.assertEqual((True, True), (kw["directed"], kw["followup"]))

    # ── 查詢工具、日期、長度上限 ──
    def test_without_search_tools_the_model_gets_no_tool_runner(self):
        self._run(_message())
        self.assertIsNone(self._generate_kwargs()["tool_runner"])

    def test_search_tools_are_handed_over_with_one_round_the_ambient_nudge_and_no_plain_fallback(self):
        self.search_tools = SimpleNamespace(mode="dry_run", tools=[{"function": {"name": "web_search"}}], instructions="規則")
        self._run(_message(), directed=True)
        kw = self._generate_kwargs()
        self.assertIs(self.search_tools, kw["tool_runner"])
        self.assertEqual(1, kw["max_tool_rounds"])
        self.assertEqual(ambient_search.NUDGE, kw["tool_nudge"])
        self.assertIs(False, kw["tools_plain_fallback"])

    def test_today_is_sent_with_the_prompt(self):
        self._run(_message(), directed=True)
        self.assertRegex(self._generate_kwargs()["today"], r"^\d{4}-\d{2}-\d{2}（星期.）$")

    def _cap_sent(self, **how):
        self.llm.generate_reply.reset_mock()
        self._fresh_round()
        self._run(_message(), **how)
        kwargs = self._generate_kwargs()
        return kwargs["max_tokens"], kwargs["retry_without_thinking"]

    def test_called_replies_retry_without_thinking_and_spontaneous_ones_do_not(self):
        settings = ambient_reply._SETTINGS
        self.assertEqual((settings.directed_max_tokens, True), self._cap_sent(directed=True))
        self.assertEqual((settings.directed_max_tokens, True), self._cap_sent(directed=True, followup=True))
        self.assertEqual((settings.spontaneous_max_tokens, False), self._cap_sent())
        self.assertGreater(settings.spontaneous_max_tokens, settings.directed_max_tokens)

    def _budget_sent(self, value, **how):
        self.llm.generate_reply.reset_mock()
        self._fresh_round()
        with mock.patch.object(switches, "current", lambda: Switches(ambient_reasoning_budget=value)):
            self._run(_message(), **how)
        return self._generate_kwargs()["reasoning_budget"]

    def test_the_thinking_budget_goes_only_to_spontaneous_rounds(self):
        self.assertEqual(4000, self._budget_sent(4000))
        self.assertIsNone(self._budget_sent(4000, directed=True))
        self.assertIsNone(self._budget_sent(4000, directed=True, followup=True))
        self.assertIsNone(self._budget_sent("off"))

    def test_a_spontaneous_round_that_hits_the_cap_is_slow_and_keeps_its_thinking(self):
        sent = []
        owner_alerts.set_listener(sent.append)
        thought = "Let me weigh #3 again. " * 50 + "Still undecided about the tone"

        async def think_until_the_cap(**_kwargs):
            llm_service._REASONING_SINK.get().append(thought)
            return SimpleNamespace(reply=llm_service.THOUGHT_TOO_LONG_REPLY, error_kind="length",
                                   error_detail="#2\n喔 你這個", prompt_record_log="PROMPT")

        self.llm.generate_reply = mock.AsyncMock(side_effect=think_until_the_cap)
        for _ in range(ambient_reply._SETTINGS.failure_alert_after + 1):
            self._fresh_round()
            msg = _message()
            with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                self._run(msg)
            self.assertEqual(0, self._sent(msg))
        self.assertEqual("error:length", self.debug_writes[-1]["outcome"])
        self.assertEqual([thought], self.debug_writes[-1]["reasoning"], "撞到上限那次的思考寫進紀錄檔")
        self.assertIn("#2\n喔 你這個", self.debug_writes[-1]["reply"], "寫到一半的回答也記")
        self.assertTrue(any("撞到輸出上限" in line for line in logs.output))
        self.assertEqual(0, ambient_reply.failure_status()[0], "太慢不算失敗")
        self.assertEqual([], sent, "不通知群主")

    # ── 暫停：開關 ambient_reply_mode 是 off ──
    def test_a_paused_round_never_calls_the_model(self):
        self.paused = True
        for how in ({}, {"directed": True}, {"directed": True, "followup": True}):
            with self.subTest(**how):
                msg = _message()
                self._run(msg, **how)
                self.llm.generate_reply.assert_not_awaited()
                self.assertEqual(0, self._sent(msg))
        self.assertEqual(0, ambient_reply.failure_status()[0], "暫停不算失敗")

    def test_a_leaked_tool_call_is_never_sent(self):
        self._model_says('<tool_call>{"name": "web_search"}</tool_call>')
        msg = _message()
        self._run(msg, directed=True)
        msg.reply.assert_not_awaited()
        msg.channel.send.assert_not_awaited()
        self.assertEqual("pass", self.debug_writes[-1]["outcome"])

    @staticmethod
    def _number_sends(msg, first_id=9101):
        """頻道每送一則回一個新的 id，才分得出記帳記的是哪一則。"""
        ids = iter(range(first_id, first_id + 50))
        msg.channel.send.side_effect = lambda *_a, **_k: SimpleNamespace(id=next(ids))

    def _sent_calls(self, replied, msg):
        """送出的幾則（照順序）：掛回覆的那則在前，其餘是直接發在頻道的。"""
        return [*replied.reply.await_args_list, *msg.channel.send.await_args_list]

    def _assert_parts_fit_and_ping_nobody(self, calls):
        for call in calls:
            part = call.args[0]
            self.assertLessEqual(len(part), 2000, "切段補的暴雷標記、程式碼框也不能超過上限")
            self.assertEqual(0, part.count("||") % 2, "暴雷標記每則都成對")
            mentions = call.kwargs["allowed_mentions"]
            self.assertFalse(mentions.everyone or mentions.users or mentions.roles or mentions.replied_user,
                             "每一則都不 @ 任何人")

    def test_an_overlong_directed_reply_goes_out_in_several_messages_only_the_first_as_a_reply(self):
        cases = (("純文字", "好長一句。" * 500), ("暴雷跨切點", "字" * 1980 + "||" + "暴雷" * 10 + "||" + "字" * 50))
        for label, text in cases:
            with self.subTest(label):
                ambient_reply._PROC_STATE.clear()
                self._model_says(text)
                msg = _message()
                self._number_sends(msg)
                self._run(msg, directed=True)
                msg.reply.assert_awaited_once()
                self.assertFalse(msg.reply.await_args.kwargs["mention_author"])
                calls = self._sent_calls(msg, msg)
                self.assertGreater(len(calls), 1, "超過一則的上限要切成幾則，不是只送第一段")
                self._assert_parts_fit_and_ping_nobody(calls)
                self.assertEqual(text.replace("||", ""), "".join(c.args[0] for c in calls).replace("||", ""),
                                 "內容一個字都不少")
                self.assertEqual(9002, self.record_interaction.await_args.kwargs["sent_msg"].id, "插話紀錄記第一則")
                self.assertEqual(text, self.record_interaction.await_args.kwargs["reply"])
                self.assertEqual("9002", self._state()["last_reply_message_id"], "接話照第一則算")

    def test_an_overlong_spontaneous_reply_sends_only_its_first_part_on_the_chosen_line(self):
        """沒人問卻寫到超過一則多半是在打轉：只送第一段，不連發洗版。"""
        self.earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000)
        text = "我也覺得。" * 500
        self._model_says("#1\n" + text)
        msg = _message()
        self._number_sends(msg)
        with self.assertLogs("llm.ambient.ambient_reply", level="WARNING") as logs:
            self._run(msg)
        self.assertTrue(any("自發" in line and "只送第一段" in line for line in logs.output), logs.output)
        self.earlier.reply.assert_awaited_once()
        msg.reply.assert_not_awaited()
        msg.channel.send.assert_not_awaited()
        calls = self._sent_calls(self.earlier, msg)
        self._assert_parts_fit_and_ping_nobody(calls)
        sent = calls[0].args[0]
        self.assertTrue(text.startswith(sent) and len(sent) > 1900, f"送的是開頭的一整段：{len(sent)} 字")
        self.assertEqual(sent, self.record_interaction.await_args.kwargs["reply"], "插話紀錄記貼出去的那段")
        self.assertEqual(9002, self.record_interaction.await_args.kwargs["sent_msg"].id)
        self.assertEqual(("9002", EARLIER_AUTHOR),
                         (self._state()["last_reply_message_id"], self._state()["last_anchor_author_id"]))

    def test_an_overlong_spontaneous_reply_keeps_its_sources_in_its_only_message(self):
        """自發的截成一段時先截話、留住來源；回覆本身放得進、加上來源才超過的也要截，剛好放得進的整則送。"""
        footer = "\n-# 來源：<https://a.example/1>"
        cases = (("回覆本身就太長", "好長一句。" * 500, False),
                 ("加上來源才超過", "好" * (2001 - len(footer)), False),
                 ("加上來源剛好 2000 字", "好" * (2000 - len(footer)), True))
        for label, text, whole in cases:
            with self.subTest(label):
                ambient_reply._PROC_STATE.clear()
                self.tracker.update(last_ts=0.0, hour_count=0)   # 自發的會吃冷卻，下一個子測試才不被擋
                self.search_tools = SimpleNamespace(mode="on", tools=[], web_calls=[
                    {"fallback_source": "claude", "fallback_urls": ["https://a.example/1"]}])
                self._model_says(text)
                msg = _message()
                self._run(msg)
                msg.channel.send.assert_awaited_once()
                sent = msg.channel.send.await_args.args[0]
                self.assertLessEqual(len(sent), 2000)
                self.assertTrue(sent.endswith(footer), sent[-40:])
                self.assertEqual(sent[:-len(footer)], self.record_interaction.await_args.kwargs["reply"],
                                 "插話紀錄記貼出去的那段（不帶來源）")
                if whole:
                    self.assertEqual(text + footer, sent)
                else:
                    self.assertTrue(text.startswith(sent[:-len(footer)]), "來源前面是回覆的開頭一段")

    def test_a_spoiler_across_the_cut_of_a_spontaneous_reply_stays_paired_in_one_message(self):
        footer = "\n-# 來源：<https://a.example/1>"
        spoiler = "||" + "暴雷" * 10 + "||"
        claude = [{"fallback_source": "claude", "fallback_urls": ["https://a.example/1"]}]
        cases = (("沒有來源", "字" * 1980 + spoiler + "字" * 50, None),
                 ("有來源", "字" * (1980 - len(footer)) + spoiler + "字" * 50, claude))
        for label, text, web_calls in cases:
            with self.subTest(label):
                ambient_reply._PROC_STATE.clear()
                self.tracker.update(last_ts=0.0, hour_count=0)
                self.search_tools = SimpleNamespace(mode="on", tools=[], web_calls=web_calls) if web_calls else None
                self._model_says(text)
                msg = _message()
                self._run(msg)
                msg.channel.send.assert_awaited_once()
                self._assert_parts_fit_and_ping_nobody(msg.channel.send.await_args_list)
                sent = msg.channel.send.await_args.args[0]
                self.assertIn("||暴雷", sent, "切點落在暴雷裡")
                if web_calls:
                    self.assertTrue(sent.endswith(footer), sent[-40:])
                    sent = sent[:-len(footer)]
                self.assertEqual(sent, self.record_interaction.await_args.kwargs["reply"])

    def test_a_code_block_split_across_messages_stays_a_code_block_in_each(self):
        text = "照這樣寫：\n```python\n" + "print('哈囉')\n" * 200 + "```\n就這樣"
        self._model_says(text)
        msg = _message()
        self._number_sends(msg)
        self._run(msg, directed=True)
        parts = [c.args[0] for c in self._sent_calls(msg, msg)]
        self.assertGreater(len(parts), 1)
        for part in parts:
            fences = [line for line in part.splitlines() if line.startswith("```")]
            self.assertEqual(0, len(fences) % 2, f"每則的程式碼框都有開有關：{part[:30]}…{part[-30:]}")
            self.assertLessEqual(len(part), 2000)
        self.assertTrue(parts[1].startswith("```python\n"), "下一則用同一種語言重開")
        self.assertEqual(200, sum(part.count("print('哈囉')") for part in parts), "程式一行都不少")

    def test_when_the_trigger_is_gone_every_part_goes_to_the_channel_and_the_first_is_recorded(self):
        self._model_says("好長一句。" * 500)
        msg = _message()
        msg.reply.side_effect = _http_error()
        self._number_sends(msg)
        self._run(msg, directed=True)
        msg.reply.assert_awaited_once()   # 後面幾則不再試著回覆
        self.assertGreater(msg.channel.send.await_count, 1)
        self.assertEqual(9101, self.record_interaction.await_args.kwargs["sent_msg"].id)

    def test_a_later_part_that_fails_still_counts_what_was_already_posted(self):
        for label, error in (("Discord 回錯", _http_error("boom")), ("連線逾時", asyncio.TimeoutError())):
            with self.subTest(label):
                ambient_reply._PROC_STATE.clear()
                self.tracker["hour_count"] = 0
                self._model_says("好長一句。" * 500)
                msg = _message()
                msg.channel.send.side_effect = error
                with self.assertLogs("llm.ambient.ambient_reply", level="WARNING"):
                    self._run(msg, directed=True, followup=True)
                msg.reply.assert_awaited_once()
                self.assertEqual(9002, self.record_interaction.await_args.kwargs["sent_msg"].id, "第一則已經貼出去了")
                self.assertEqual(1, self.tracker["hour_count"])
                self.assertTrue(self._state()["followup_armed"])

    def test_she_finished_speaking_at_the_last_part_so_a_mention_in_between_catches_up_her_later_parts(self):
        """切成幾則時送到一半有人 @ 她：下一輪拿那則當觸發那則，她後面幾則在它之後，要補抓回來她才知道自己講過什麼。"""
        now = datetime.now(timezone.utc)
        self._model_says("好長一句。" * 500)
        msg = _message()
        msg.reply.return_value = SimpleNamespace(id=9002, created_at=now - timedelta(seconds=5))
        ids = iter(range(9101, 9150))
        msg.channel.send.side_effect = lambda *_a, **_k: SimpleNamespace(id=next(ids), created_at=now - timedelta(seconds=1))
        self._run(msg, directed=True)
        msg.channel.send.assert_awaited_once()
        state = self._state()
        self.assertEqual("9002", state["last_reply_message_id"], "接話照第一則")
        self.assertEqual(now - timedelta(seconds=1), state["last_reply_at"], "講完話的時刻照最後一則")

        mention = _message(f"<@{BOT_ID}> 你剛剛說什麼", author_id=BYSTANDER, mid=9050, created_at=now - timedelta(seconds=3))
        mine = _message("好長一句。", mid=9101, created_at=now - timedelta(seconds=1))
        mine.author = SimpleNamespace(id=BOT_ID, bot=True, display_name="琇紫", name="琇紫")

        async def history(**_kwargs):
            yield mine
        mention.channel = SimpleNamespace(id=CHANNEL_ID, history=history)
        lines = asyncio.run(ambient_reply._fetch_after(mention, {1: mention}, True))
        self.assertTrue(lines and "(你自己)" in lines[-1], f"那則才 3 秒前，也要補抓她在那之後送出的：{lines}")

    def test_a_reply_that_fits_in_one_message_goes_out_whole(self):
        """放得進一則（含來源小字）就整則送：切段的預設上限留了補暴雷標記的餘裕，照它切 1991～2000 字會多出一則碎尾。"""
        claude = [{"fallback_source": "claude", "fallback_urls": ["https://a.example/1"]}]
        footer = "\n-# 來源：<https://a.example/1>"
        for label, text, web_calls in (("剛好 2000 字", "好長一句。" * 400, None),
                                       ("加上來源剛好 2000 字", "好" * (2000 - len(footer)), claude)):
            with self.subTest(label):
                ambient_reply._PROC_STATE.clear()
                self.search_tools = SimpleNamespace(mode="on", tools=[], web_calls=web_calls) if web_calls else None
                self._model_says(text)
                msg = _message()
                self._run(msg, directed=True)
                msg.channel.send.assert_not_awaited()
                (sent,), _kwargs = msg.reply.await_args
                self.assertEqual(text + (footer if web_calls else ""), sent)
                self.assertEqual(2000, len(sent))

    def test_a_reply_that_used_the_claude_web_search_carries_its_sources(self):
        claude = {"fallback_source": "claude", "fallback_urls": ["https://a.example/1", "https://b.example/2"]}
        self.search_tools = SimpleNamespace(mode="on", tools=[], web_calls=[{"result_urls": ["https://s.example"]}, claude])
        self._model_says("今天會下雨喔")
        msg = _message()
        self._run(msg, directed=True)
        (sent,), _kwargs = msg.reply.await_args
        self.assertEqual("今天會下雨喔\n-# 來源：<https://a.example/1> <https://b.example/2>", sent)
        self.assertEqual("今天會下雨喔", self.record_interaction.await_args.kwargs["reply"], "插話紀錄留原句（參考句從那裡挑）")

    def test_copied_anchors_are_stripped_from_what_is_sent_and_what_is_recorded(self):
        self.enterContext(mock.patch.object(ambient_reply.person_anchor, "_extended", {}))
        self._model_says("@琇紫#5848 在這；阿明#7777 沒講話也認得，工單 #1111 不動")
        msg = _message()
        msg.guild.members = [SimpleNamespace(id=123456789012347777, display_name="阿明", name="ming")]
        self._run(msg, directed=True)
        (sent,), _kwargs = msg.reply.await_args
        self.assertEqual("琇紫 在這；阿明 沒講話也認得，工單 #1111 不動", sent)
        self.assertEqual(sent, self.record_interaction.await_args.kwargs["reply"], "插話紀錄記的是拿掉錨點後的")

    def test_anchors_are_taken_out_after_the_glyphs_are_fixed(self):
        # 模型把繁體名字寫成簡體再照抄尾碼：先換字形，才對得上名單裡的原名
        self.enterContext(mock.patch.object(ambient_reply.person_anchor, "_extended", {}))
        self.enterContext(mock.patch.object(ambient_reply, "model_text", lambda text, *, feature: text.replace("这", "這")))
        self._model_says("这位#3333 說得對")
        msg = _message()
        msg.guild.members = [SimpleNamespace(id=123456789012343333, display_name="這位", name="zw")]
        self._run(msg, directed=True)
        (sent,), _kwargs = msg.reply.await_args
        self.assertEqual("這位 說得對", sent)

    def test_a_reply_from_searxng_results_has_no_source_line(self):
        self.search_tools = SimpleNamespace(mode="on", tools=[], web_calls=[{"result_urls": ["https://s.example"]}])
        self._model_says("今天會下雨喔")
        msg = _message()
        self._run(msg, directed=True)
        (sent,), _kwargs = msg.reply.await_args
        self.assertEqual("今天會下雨喔", sent)

    def test_an_overlong_reply_puts_its_sources_only_in_the_last_message(self):
        self.search_tools = SimpleNamespace(mode="on", tools=[], web_calls=[
            {"fallback_source": "claude", "fallback_urls": ["https://a.example/1"]}])
        self._model_says("好長一句。" * 500)
        msg = _message()
        self._number_sends(msg)
        self._run(msg, directed=True)
        parts = [c.args[0] for c in self._sent_calls(msg, msg)]
        self.assertGreater(len(parts), 1)
        self.assertTrue(parts[-1].endswith("\n-# 來源：<https://a.example/1>"), parts[-1][-40:])
        self.assertEqual("好長一句。" * 500 + "\n-# 來源：<https://a.example/1>", "".join(parts))
        self.assertTrue(all("來源" not in part for part in parts[:-1]), "前面幾則不帶來源")
        self.assertEqual("好長一句。" * 500, self.record_interaction.await_args.kwargs["reply"], "插話紀錄留原句")

    def test_a_reply_cut_by_the_length_cap_is_not_sent(self):
        self._model_says("半句話\n" + ambient_reply.TRUNCATED_NOTE)
        msg = _message()
        self._run(msg, directed=True)
        msg.reply.assert_not_awaited()
        msg.channel.send.assert_not_awaited()
        self.assertEqual("pass", self.debug_writes[-1]["outcome"])

    # ── 回答連改稿過程寫了兩版：整則不送 ──
    def test_a_reply_written_twice_is_not_sent(self):
        for how in ({}, {"directed": True}):
            with self.subTest(**how):
                self._fresh_round()
                self._model_says(REDRAFTED)
                msg = _message()
                with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                    self._run(msg, **how)
                self.assertEqual(0, self._sent(msg))
                self.assertEqual("pass", self.debug_writes[-1]["outcome"])
                self.assertTrue(any("寫了兩版" in line and "trace=amb-" in line for line in logs.output))
        self.record_interaction.assert_not_awaited()

    def test_two_different_lines_or_an_action_line_are_sent(self):
        for reply in ("#1\n這版本地圖做得很漂亮，跑圖很舒服\n但戰鬥手感還要再調一下比較好",
                      "#1\n（輕笑）\n你們這樣吵下去版本都要結束了啦"):
            with self.subTest(reply=reply[3:15]):
                self._fresh_round()
                self._model_says(reply)
                msg = _message()
                self._run(msg)
                self.assertEqual(1, self._sent(msg))
                self.assertEqual("reply", self.debug_writes[-1]["outcome"])

    # ── 回答只是一個括號標記：不送 ──
    def test_a_bracketed_pass_with_more_words_is_keeping_quiet(self):
        for reply in ("[PASS]", "[I PASS]", "[pass this round]", "#1\n[I PASS]"):
            for how in ({}, {"directed": True}):
                with self.subTest(reply=reply, **how):
                    self._fresh_round()
                    self._model_says(reply)
                    msg = _message()
                    with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                        self._run(msg, **how)
                    self.assertEqual(0, self._sent(msg))
                    self.assertEqual("pass", self.debug_writes[-1]["outcome"])
                    self.assertFalse(any("整則不送" in line for line in logs.output), "她自己不開口，不記不送的原因")
        self.record_interaction.assert_not_awaited()

    def test_a_reply_that_is_only_a_bracketed_note_is_not_sent(self):
        for reply in ("[System: Empty message content sanitised to satisfy protocol]",
                      "[I'll follow these instructions.]", "#1\n［系統提示］"):
            for how in ({}, {"directed": True}):
                with self.subTest(reply=reply[:20], **how):
                    self._fresh_round()
                    self._model_says(reply)
                    msg = _message()
                    with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                        self._run(msg, **how)
                    self.assertEqual(0, self._sent(msg))
                    self.assertEqual("pass", self.debug_writes[-1]["outcome"])
                    self.assertTrue(any("只是一個括號標記" in line and "trace=amb-" in line for line in logs.output))
        self.record_interaction.assert_not_awaited()

    def test_the_insult_marker_is_still_an_insult(self):
        react = mock.AsyncMock()
        self._model_says("[INSULT]")
        msg = _message()
        with mock.patch.object(ambient_reply, "_react_to_insult", react):
            self._run(msg, directed=True)
        react.assert_awaited_once()
        self.assertEqual("insult", self.debug_writes[-1]["outcome"])
        self.assertEqual(0, self._sent(msg))

    def test_brackets_with_something_to_say_are_sent(self):
        for reply in ("[#1]\n這關我直接 pass 掉，打不過", "這關我直接 pass 掉", "（輕笑）", "這招可以 (bypass) 判定",
                      "[笑] 好啦我認輸 [攤手]", "[小聲]\n其實我也想抽"):
            with self.subTest(reply=reply):
                self._fresh_round()
                self._model_says(reply)
                msg = _message()
                self._run(msg)
                self.assertEqual(1, self._sent(msg))
                self.assertEqual("reply", self.debug_writes[-1]["outcome"])

    def test_people_mentioned_are_on_the_name_check_list(self):
        msg = _message(f"<@{EARLIER_AUTHOR}> 生日幾號")
        with mock.patch.object(ambient_search, "prepare", mock.AsyncMock(return_value=None)) as prepare:
            asyncio.run(ambient_reply._prepare_search_tools(msg, "某人 生日幾號", [SPEAKER], "t"))
        names = prepare.await_args.kwargs["names"]          # functools.partial(name_parts_for, guild, people)
        self.assertEqual([SPEAKER, str(EARLIER_AUTHOR)], names.args[1], "近期發言的人加上被 @ 的人")

    def test_mentioned_people_are_looked_up_even_though_the_text_names_them(self):
        msg = _message(f"<@{EARLIER_AUTHOR}> <@{BOT_ID}> 你覺得呢")
        msg.mentions = [SimpleNamespace(id=EARLIER_AUTHOR, display_name="克羅", name="克羅"), BOT_USER]
        self._run(msg, directed=True)
        self.assertEqual([str(EARLIER_AUTHOR)], self.persona_builder.await_args.args[3], "被 @ 的人（去掉 bot）要傳進人物卡檢索")


    # ── 排隊時補抓觸發那則之後的訊息、觸發那行的回覆標記、回覆說明 ──

    def test_lines_after_the_trigger_reach_the_model_after_it(self):
        self.later_lines = ["（說明）", "#2 [12:02] 琇紫#5848(你自己): 剛說的"]
        self._run(_message("今天抽卡又歪了啦"))
        chat = self._generate_kwargs()["chat_context"]
        self.assertIn("今天抽卡又歪了啦", chat[-3], "觸發那則排在補抓的前面")
        self.assertEqual(["（說明）", "#2 [12:02] 琇紫#5848(你自己): 剛說的"], chat[-2:])

    def test_spontaneous_lines_after_the_trigger_say_which_line_triggered(self):
        self.later_lines = ["（說明）", "#2 [12:02] 琇紫#5848(你自己): 剛說的"]
        self._run(_message("今天抽卡又歪了啦"))
        self.assertIn("觸發這一輪的是 #1 那則", self._generate_kwargs()["prompt"])

    def test_lines_after_the_trigger_stay_out_of_the_record_and_the_deleted_question(self):
        """互動紀錄的情境、被刪訊息的「有沒有人問」看的是觸發那則和它前面，不是補抓的尾巴。"""
        self.later_lines = ["（說明）", "#2 [12:02] 某人: 刪了什麼"]
        self._run(_message(), directed=True)
        self.assertNotIn("#2 [12:02] 某人: 刪了什麼", self.record_interaction.await_args.kwargs["chat_context"])
        self.assertNotIn("#2 [12:02] 某人: 刪了什麼", self.deleted_asked)

    def test_the_fetch_is_told_whether_she_was_called(self):
        self._run(_message(), directed=True)
        self.assertTrue(self.fetch_after.await_args.args[2])

    def test_the_trigger_line_says_which_line_it_replies_to(self):
        self.earlier = _message("這是誰的圖", author_id=EARLIER_AUTHOR, mid=6000)
        msg = _message("這是你的嗎", reference=SimpleNamespace(message_id=6000, resolved=self.earlier))
        self._run(msg)
        self.assertTrue(self._generate_kwargs()["chat_context"][-1].endswith(" ↩#1"))

    def test_a_spontaneous_reply_to_gets_the_neutral_note(self):
        self.replied = _message("我的圖", author_id=EARLIER_AUTHOR, mid=6000)
        self._run(_message("這是你的嗎", reference=SimpleNamespace(message_id=6000, resolved=self.replied)))
        self.assertIn("不是對你說的", self._generate_kwargs()["reply_to_note"])

    def test_a_directed_reply_to_keeps_the_shared_note(self):
        self.replied = _message("我的圖", author_id=EARLIER_AUTHOR, mid=6000)
        self._run(_message("這是你的嗎", reference=SimpleNamespace(message_id=6000, resolved=self.replied)),
                  directed=True)
        self.assertIsNone(self._generate_kwargs()["reply_to_note"])

    def test_a_reply_to_her_own_message_is_marked_as_hers(self):
        self.replied = _message("我剛說的", mid=6000)
        self.replied.author = SimpleNamespace(id=BOT_ID, bot=True, display_name="琇紫", name="琇紫")
        self._run(_message("你說什麼", reference=SimpleNamespace(message_id=6000, resolved=self.replied)),
                  directed=True)
        self.assertTrue(self._generate_kwargs()["replied_to_from"].endswith("(你自己)"))

    # ── 掛錯人被誤會：群友回她那句、他正是那句掛的人，那句叫的卻是別人 ──

    def _misread(self, her_text, *, anchored_id=SPEAKER, aliases=None):
        speaker = SimpleNamespace(id=SPEAKER, bot=False, display_name="小乙", name="小乙", global_name=None)
        other = self._named(6000, "愛睡覺的甲甲", EARLIER_AUTHOR)
        self.window = [other]
        anchored = _message("你怎麼有這個", author_id=anchored_id, mid=5999)
        anchored.author = speaker if anchored_id == SPEAKER else other.author
        self.replied = _message(her_text, mid=6001, reference=SimpleNamespace(message_id=5999, resolved=anchored))
        self.replied.author = SimpleNamespace(id=BOT_ID, bot=True, display_name="琇紫", name="琇紫")
        msg = _message("我哪有認領", reference=SimpleNamespace(message_id=6001, resolved=self.replied))
        msg.author = speaker
        self.aliases = aliases if aliases is not None else {str(EARLIER_AUTHOR): ["小甲, 阿甲"]}
        self._run(msg, directed=True)
        return self._generate_kwargs()["replied_to_text"]

    def test_a_reply_to_her_misplaced_line_says_who_she_was_calling(self):
        text = self._misread("你自己問、自己貼、自己認領，比抽卡還順喔阿甲")
        self.assertIn("你這句叫的是 愛睡覺的甲甲#", text)
        self.assertIn("掛在 小乙#", text)

    def test_no_note_when_her_line_called_the_one_who_replies(self):
        self.assertNotIn("你這句叫的是", self._misread("小乙你自己問、自己貼的"))

    def test_no_note_when_her_line_was_not_on_the_replier(self):
        self.assertNotIn("你這句叫的是", self._misread("比抽卡還順喔阿甲", anchored_id=EARLIER_AUTHOR))

    def test_a_reply_to_her_link_repost_gets_no_note(self):
        """自動轉貼不是她叫人的話：轉貼的回覆掛在原貼者那則上，不是掛錯人。"""
        with mock.patch.object(ambient_reply, "is_link_repost", lambda msg: msg is self.replied):
            self.assertNotIn("你這句叫的是", self._misread("比抽卡還順喔阿甲"))

    def test_memory_lines_are_asked_for_under_the_current_name(self):
        self._run(_message(), directed=True)
        self.assertEqual("某人#0212", self.recall.await_args.kwargs["name"])

    def test_the_thinking_goes_into_the_debug_log(self):
        async def think_then_answer(**_kwargs):
            llm_service._REASONING_SINK.get().append("她在想甲還是乙")
            return SimpleNamespace(reply="[PASS]", error_kind=None, prompt_record_log="PROMPT")

        self.llm.generate_reply = mock.AsyncMock(side_effect=think_then_answer)
        self._run(_message())
        self.assertEqual(["她在想甲還是乙"], self.debug_writes[-1]["reasoning"])

    def test_a_round_without_thinking_is_marked_in_the_debug_log(self):
        written = []
        with mock.patch.object(ambient_reply, "_SETTINGS", ambient_reply._SETTINGS.model_copy(update={"debug_log": True})), \
                mock.patch.object(ambient_reply, "get_or_create_file_logger",
                                  lambda **_kw: SimpleNamespace(info=written.append)):
            for reasoning in (["先想甲", ""], [""]):
                ambient_reply._write_ambient_debug(trace_id="amb-1", prompt_record_log="P", outcome="reply",
                                                   reply="好", reasoning=reasoning)
        self.assertIn("先想甲\n---- (下一輪) ----\n(這一輪沒有思考)", written[0])
        self.assertIn("---- thinking ----\n(無)\n", written[1])

    # ── 思考想好不開口、輸出卻寫了話：照思考不送 ──
    def _model_thinks(self, *thoughts, reply="我也覺得"):
        """每次回應的思考依序收進 `collect_reasoning`（跟真的一樣，沒有思考的那次收空字串），最後回 `reply`。"""
        async def think_then_answer(**_kwargs):
            llm_service._REASONING_SINK.get().extend(thoughts)
            return SimpleNamespace(reply=reply, error_kind=None, prompt_record_log="PROMPT")

        self.llm.generate_reply = mock.AsyncMock(side_effect=think_then_answer)

    def _fresh_round(self):
        ambient_reply._PROC_STATE.clear()                  # 同一個測試跑好幾輪：每輪從沒插過話開始
        self.tracker.update(last_ts=0.0, hour_count=0)

    @staticmethod
    def _sent(msg):
        return msg.channel.send.await_count + msg.reply.await_count

    def test_a_thought_that_settles_on_pass_keeps_her_quiet(self):
        for thought in ("I already spoke and they moved on to their own topic.\n\nOutput: [PASS]",
                        "No concrete hook, not my business → [PASS].",
                        "照規則「對不上就別接」— [PASS]",
                        "Final answer: [PASS]\n\nIt's between the two of them and I have nothing specific to add."):
            with self.subTest(thought=thought[:30]):
                self._fresh_round()
                self._model_thinks(thought, reply="[I'll follow these instructions.]")
                msg = _message()
                with self.assertLogs(ambient_reply.logger, "INFO") as logs:
                    self._run(msg)
                self.assertEqual(0, self._sent(msg))
                self.assertEqual("pass", self.debug_writes[-1]["outcome"])
                self.assertTrue(any("思考的結論是不開口" in line and "trace=amb-" in line for line in logs.output))
        self.record_interaction.assert_not_awaited()

    def test_a_thought_that_hedged_or_changed_its_mind_still_speaks(self):
        # 想過不開口，後面接著打草稿、檢查用字才定稿：記號離結尾太遠
        drafting = ("Rule 4 says hold back → [PASS].\n"
                    + "Still, there is a hook in #1, drafting the line and checking each word for tone. " * 5
                    + "\n\nOutput the line.")
        for thought in (drafting,
                        "It's a question to the whole room, so I should respond, not [PASS].",
                        "I'll reply instead of [PASS].",
                        "這題大家都在問，不要 [PASS]。",
                        "Should I just [PASS]?",
                        "Final answer: [PASS]. Wait, actually he asked everyone. I'll answer.",
                        "He asked me directly, so I answer him (not pass)."):
            with self.subTest(thought=thought[:30]):
                self._fresh_round()
                self._model_thinks(thought)
                msg = _message()
                self._run(msg)
                self.assertEqual(1, self._sent(msg))
                self.assertEqual("reply", self.debug_writes[-1]["outcome"])

    def test_only_the_thought_behind_the_answer_counts(self):
        # 工具輪那次想著不開口、查完寫回答的那次決定要講：照講
        self._model_thinks("Output: [PASS]", "Found it. Reply to the latest line.")
        msg = _message()
        self._run(msg)
        self.assertEqual(1, self._sent(msg))
        # 反過來：查之前想講、查完想好不開口
        self._fresh_round()
        self._model_thinks("Let me search first, then reply.", "Nothing relevant came back.\n\nFinal answer: [PASS]")
        msg = _message()
        self._run(msg)
        self.assertEqual(0, self._sent(msg))

    def test_a_thought_cut_by_the_budget_is_not_read_as_a_decision(self):
        # 預算把思考切在半路，切點前剛好列過 [PASS] 這個選項：不是想好的結論，她照收尾那句寫出來的話照送
        thought = "Options: 1) tease #3 about the build 2) [PASS]"
        self._model_thinks(thought + llm_service.LLM_SERVICE_SETTINGS.reasoning_budget_message)
        msg = _message()
        with self.assertLogs(ambient_reply.logger, "INFO") as logs:
            self._run(msg)
        self.assertEqual(1, self._sent(msg))
        self.assertTrue(any("思考被預算切掉" in line for line in logs.output))
        # 同一段思考沒被切就照思考不送：放行的是預算那句
        self._fresh_round()
        self._model_thinks(thought)
        msg = _message()
        self._run(msg)
        self.assertEqual(0, self._sent(msg))

    def test_an_answer_rewritten_without_thinking_is_sent(self):
        # 想到上限被切、關掉思考重答：重答那次沒有思考，被切的那段沒想完，不拿來擋
        self._model_thinks("He went back to his own topic.\n\nFinal answer: [PASS]", "")
        msg = _message()
        self._run(msg, directed=True, followup=True)
        self.assertEqual(1, self._sent(msg))

    def test_being_called_is_answered_even_if_she_thought_of_passing(self):
        self._model_thinks("He is only teasing.\n\nFinal answer: [PASS]", reply="在啦。")
        msg = _message()
        self._run(msg, directed=True)
        msg.reply.assert_awaited_once()
        # 接續是她自己起的頭，不開口本來就可以：照思考不送
        self._fresh_round()
        msg = _message()
        self._run(msg, directed=True, followup=True)
        self.assertEqual(0, self._sent(msg))

    # ── 掛錯人檢查：她叫的人跟要掛的那則的發話者不同 ──

    def _named(self, mid, name, author_id):
        msg = _message("話", author_id=author_id, mid=mid)
        msg.author = SimpleNamespace(id=author_id, bot=False, display_name=name, name=name, global_name=None)
        return msg

    def _check(self, mode, reply):
        ambient_reply._PROC_STATE.clear()                  # 同一個測試跑好幾輪：每輪從沒插過話開始
        self.tracker.update(last_ts=0.0, hour_count=0)
        self.first = self._named(6000, "阿明", EARLIER_AUTHOR)
        self.second = self._named(6001, "小華", BYSTANDER)
        self.window = [self.first, self.second]
        self._model_says(reply)
        msg = _message()
        with mock.patch.object(switches, "current", lambda: Switches(ambient_target_check_mode=mode)), \
                self.assertLogs(ambient_reply.logger, "INFO") as logs:
            self._run(msg)
        return [line for line in logs.output if "掛錯人檢查" in line]

    def test_dry_run_only_logs_where_it_would_move_the_reply(self):
        checked = self._check("dry_run", "#2\n阿明你這張圖哪來的")
        self.second.reply.assert_awaited_once()
        self.first.reply.assert_not_awaited()
        self.assertEqual(1, len(checked))
        self.assertIn("改掛 #1", checked[0])

    def test_on_moves_the_reply_to_the_person_she_names(self):
        checked = self._check("on", "#2\n這張圖是你的吧，阿明")
        self.first.reply.assert_awaited_once()
        self.second.reply.assert_not_awaited()
        self.assertEqual(1, len(checked))

    def test_an_overlong_spontaneous_reply_is_checked_on_the_part_that_goes_out(self):
        """只送第一段時，句尾叫的人在沒送出的後半段：群友看不到那個名字，不照它改掛。"""
        checked = self._check("on", "#2\n" + "好長一句。" * 500 + "對吧阿明")
        self.second.reply.assert_awaited_once()
        self.first.reply.assert_not_awaited()
        self.assertEqual([], checked)

    def test_naming_the_person_she_replies_to_changes_nothing(self):
        checked = self._check("on", "#1\n阿明你這張圖哪來的")
        self.first.reply.assert_awaited_once()
        self.assertEqual([], checked)

    def test_a_short_english_name_inside_a_longer_word_is_not_a_call(self):
        """「li」不算在叫「lisa」；中文名字後面直接接著講（「阿明你…」）照算。"""
        people = {1: ["li"], 2: ["阿明"]}
        self.assertIsNone(ambient_reply._addressed("lisa 好強", people))
        self.assertEqual(1, ambient_reply._addressed("li 你來", people))
        self.assertEqual(2, ambient_reply._addressed("阿明你這張哪來的", people))

    def test_naming_two_people_or_nobody_changes_nothing(self):
        for reply in ("#2\n這張圖好看", "#2\n阿明的圖借給小華"):   # 沒叫人；句首阿明、句尾小華＝兩個人都叫到
            with self.subTest(reply):
                checked = self._check("on", reply)
                self.second.reply.assert_awaited_once()
                self.assertEqual([], checked)

    def test_off_does_not_look(self):
        checked = self._check("off", "#2\n阿明你這張圖哪來的")
        self.second.reply.assert_awaited_once()
        self.assertEqual([], checked)
        self.assertEqual([], self.alias_lookups)          # 關著連暱稱都不查

    def test_a_nickname_from_the_intro_counts_as_naming_him(self):
        """群友多半用暱稱叫人：自介、印象登記的暱稱也算她在叫那個人。"""
        self.aliases = {str(EARLIER_AUTHOR): ["明哥"]}
        checked = self._check("dry_run", "#2\n明哥你這張圖哪來的")
        self.assertEqual(1, len(checked))
        self.assertIn("改掛 #1", checked[0])
        self.assertEqual(1, len(self.alias_lookups))
        guild_id, looked_up = self.alias_lookups[0]
        self.assertEqual(GUILD_ID, guild_id)
        self.assertIn(EARLIER_AUTHOR, looked_up)

    def test_a_name_written_the_way_the_chat_lines_show_it_still_counts(self):
        """她照聊天紀錄的寫法叫人：「名字#尾碼」放句尾、全形的「＠名字#尾碼」放句首都算。"""
        tail = str(EARLIER_AUTHOR)[-4:]
        for reply in (f"#2\n這張圖是你的吧，阿明#{tail}", f"#2\n＠阿明#{tail} 這張圖哪來的"):
            with self.subTest(reply):
                checked = self._check("on", reply)
                self.first.reply.assert_awaited_once()
                self.second.reply.assert_not_awaited()
                self.assertEqual(1, len(checked))

    def test_a_nickname_two_people_share_changes_nothing(self):
        self.aliases = {str(EARLIER_AUTHOR): ["老大"], str(BYSTANDER): ["老大"]}
        checked = self._check("on", "#2\n老大你這張圖哪來的")
        self.second.reply.assert_awaited_once()
        self.assertEqual([], checked)


class PauseTests(unittest.TestCase):
    """開關 ambient_reply_mode 是 off：入口不排任何一輪、記憶不抽取、狀態面板與重測講暫停中；log 一段暫停只記一次。"""

    def setUp(self):
        ambient_reply._PROC_STATE.clear()
        self.addCleanup(ambient_reply._PROC_STATE.clear)
        self.mode = "off"
        self.enterContext(mock.patch.object(switches, "current", lambda: Switches(ambient_reply_mode=self.mode)))
        self.enterContext(mock.patch.object(ambient_reply, "_pause_noted", False))
        self.remembered = []
        self.passes = mock.AsyncMock()
        llm = SimpleNamespace(resolve_ambient_model=lambda: "m", probe_reply=mock.AsyncMock())
        self.llm = llm
        for name, value in (("_get_llm", lambda: llm), ("_resolve_target_channel_id", lambda: CHANNEL_ID),
                            ("enqueue_for_memory", self.remembered.append), ("_wait_for_quiet", mock.AsyncMock()),
                            ("_run_one_ambient_pass", self.passes)):
            self.enterContext(mock.patch.object(ambient_reply, name, value))
        self.bot = SimpleNamespace(user=BOT_USER, ambient_tracker={})

    def _send(self, message):
        asyncio.run(ambient_reply.maybe_ambient_reply(self.bot, message))

    def test_nothing_is_queued_but_the_message_is_still_remembered(self):
        msg = _message("琇紫 你覺得呢")
        msg.mentions = [BOT_USER]
        self._send(msg)
        self.passes.assert_not_awaited()
        self.assertEqual([msg], self.remembered, "記憶緩衝照收")
        self.mode = "on"
        self._send(_message("恢復之後"))
        self.passes.assert_awaited_once()

    def test_the_pause_is_logged_once_and_so_is_the_resume(self):
        with self.assertLogs(ambient_reply.logger, "INFO") as logs:
            for mid in (1, 2, 3):
                self._send(_message("聊天", mid=mid))
            self.mode = "on"
            self._send(_message("恢復", mid=4))
            self._send(_message("又一則", mid=5))
        lines = [line for line in logs.output if "插話暫停中" in line or "插話恢復" in line]
        self.assertEqual(2, len(lines), lines)
        self.assertIn("插話暫停中", lines[0])
        self.assertIn("插話恢復", lines[1])

    def test_the_status_and_the_retest_say_it_is_paused(self):
        self.assertEqual(ambient_reply.PAUSED, ambient_reply.not_running(), "狀態面板認這句標黃")
        result = asyncio.run(ambient_reply.probe_generation())
        self.assertEqual((False, True), (result.ok, result.untested))
        self.assertIn("暫停", result.text)
        self.llm.probe_reply.assert_not_awaited()

    def test_memory_is_not_extracted_while_paused(self):
        from llm.ambient import ambient_memory
        observe = mock.AsyncMock(return_value={})
        with mock.patch.object(ambient_memory, "_BUFFER", [{"guild_id": 1, "author_id": 2, "alias": "a", "text": "我喜歡貓"}] * 50), \
                mock.patch.object(ambient_memory, "stream_busy", lambda: False), \
                mock.patch.object(ambient_memory, "foreground_recently_active", lambda *_a: False), \
                mock.patch.object(ambient_memory, "_get_llm", lambda: self.llm), \
                mock.patch.object(ambient_memory, "get_memory_service", lambda: SimpleNamespace(observe=observe)):
            self.assertEqual("paused", asyncio.run(ambient_memory.maybe_flush())["reason"])
            observe.assert_not_awaited()
            self.mode = "on"
            self.assertEqual(50, asyncio.run(ambient_memory.maybe_flush())["flushed"])
        observe.assert_awaited()


class GenerationProbeTests(unittest.IsolatedAsyncioTestCase):
    """狀態面板「AI 插話」的重測：照插話實際的模型與思考強度送一題短的，才測得出「設定這顆模型不收」這種壞法。
    拿顯示卡等有上限（交給 `LLMService.probe_reply`）；判成敗的標準跟真的插話輪一樣：太慢不算壞。"""

    def setUp(self):
        ambient_reply._failure_streak, ambient_reply._last_failure = 4, ("http_error 500", time.monotonic())
        self.addCleanup(setattr, ambient_reply, "_failure_streak", 0)
        self.addCleanup(setattr, ambient_reply, "_last_failure", None)
        self.llm = SimpleNamespace(resolve_ambient_model=lambda: "ambient-m",
                                   probe_reply=mock.AsyncMock(return_value=self._result(True)))
        self.enterContext(mock.patch.object(ambient_reply, "_get_llm", lambda: self.llm))
        self.enterContext(mock.patch.object(ambient_reply, "_resolve_target_channel_id", lambda: CHANNEL_ID))
        self.enterContext(mock.patch.object(switches, "current", lambda: Switches()))   # 不讀正式的開關檔（可能暫停中）

    @staticmethod
    def _result(ok, *, kind="", busy=False, detail=""):
        return llm_service.ProbeResult(ok, "ambient-m", 1.5, detail, busy=busy, kind=kind)

    def _switch(self, effort):
        return mock.patch.object(switches, "current", lambda: Switches(ambient_reasoning_effort=effort))

    async def test_it_sends_one_short_question_with_the_interjection_settings(self):
        with self._switch("low"):
            result = await ambient_reply.probe_generation()
        self.assertTrue(result.ok)
        self.assertIn("ambient-m", result.text)
        self.assertIn("只驗了模型與強度", result.text, "成功只代表這組設定收得下，真的插話要看下一輪")
        (model,), kwargs = self.llm.probe_reply.await_args
        settings = ambient_reply._SETTINGS
        self.assertEqual(("ambient-m", "low", settings.directed_max_tokens, settings.probe_timeout_seconds),
                         (model, kwargs["reasoning_effort"], kwargs["max_tokens"], kwargs["timeout"]))
        self.assertEqual((0, None, None), ambient_reply.failure_status(), "測成功就不再標連續失敗")

    async def test_the_default_switch_sends_no_effort(self):
        with self._switch("default"):
            await ambient_reply.probe_generation()
        self.assertIsNone(self.llm.probe_reply.await_args.kwargs["reasoning_effort"])

    async def test_a_backend_error_or_an_empty_answer_is_reported_and_the_count_stays(self):
        for kind in ("http_error", "empty_content", "connection"):
            self.llm.probe_reply.return_value = self._result(False, kind=kind, detail=f"{kind} 原因")
            with self.subTest(kind=kind), self._switch("default"):
                result = await ambient_reply.probe_generation()
                self.assertEqual((False, False), (result.ok, result.untested), "沒寫出字跟後端回錯一樣是壞")
                self.assertIn("ambient-m", result.text)
                self.assertIn(f"{kind} 原因", result.text)
                self.assertEqual(4, ambient_reply.failure_status()[0])

    async def test_too_slow_or_a_busy_gpu_is_untested_not_broken(self):
        for result in (self._result(False, kind="timeout"), self._result(False, kind="length"),
                       self._result(False, busy=True, detail="顯示卡被別的工作佔著")):
            self.llm.probe_reply.return_value = result
            with self.subTest(kind=result.kind, busy=result.busy), self._switch("default"):
                outcome = await ambient_reply.probe_generation()
                self.assertEqual((False, True), (outcome.ok, outcome.untested), "跟真的插話一樣：太慢、沒排到不算壞")
                self.assertEqual(4, ambient_reply.failure_status()[0], "沒測到不能把連續失敗清掉")

    async def test_nothing_is_sent_when_interjections_are_not_running(self):
        cases = (("_SETTINGS", ambient_reply._SETTINGS.model_copy(update={"enabled": False}), "關著"),
                 ("_get_llm", lambda: SimpleNamespace(resolve_ambient_model=lambda: None,
                                                      probe_reply=self.llm.probe_reply), "ambient_model"),
                 ("_resolve_target_channel_id", lambda: None, "頻道"))
        for name, replacement, says in cases:
            with self.subTest(off=says), mock.patch.object(ambient_reply, name, replacement):
                result = await ambient_reply.probe_generation()
                self.assertEqual((False, True), (result.ok, result.untested))
                self.assertIn(says, result.text)
                self.assertIn(says, ambient_reply.not_running())
        self.llm.probe_reply.assert_not_awaited()
        self.assertIsNone(ambient_reply.not_running())


class FetchAfterTests(unittest.TestCase):
    """排隊等太久的那一輪：再抓觸發那則之後的訊息，前面加一行說明，編號接在聊天紀錄後面。
    被點名時全接（回觸發那則的指向 <latest_user_message>）；自發時只接她自己的話（群友後來的訊息有自己的一輪）。"""

    def setUp(self):
        ambient_reply._PROC_STATE.clear()
        self.addCleanup(ambient_reply._PROC_STATE.clear)

    def _channel(self, newest_first, error=None):
        calls = []

        def history(**kwargs):
            calls.append(kwargs)
            # 跟 discord.py 一樣：給了 after 又沒說 oldest_first 時從最舊的開始給
            oldest_first = kwargs.get("oldest_first", "after" in kwargs)
            order = list(reversed(newest_first)) if oldest_first else list(newest_first)

            async def gen():
                if error is not None:
                    raise error
                for msg in order[: kwargs.get("limit")]:
                    yield msg
            return gen()
        return SimpleNamespace(id=CHANNEL_ID, history=history), calls

    def _old(self, seconds):
        return datetime.now(timezone.utc) - timedelta(seconds=seconds)

    def _mine(self, text, mid, seconds, reference=None):
        msg = _message(text, mid=mid, created_at=self._old(seconds), reference=reference)
        msg.author = SimpleNamespace(id=BOT_ID, bot=True, display_name="琇紫", name="琇紫")
        return msg

    def _fetch(self, trigger, thread_map, directed):
        return asyncio.run(ambient_reply._fetch_after(trigger, thread_map, directed))

    def test_a_fresh_trigger_is_not_fetched_again(self):
        ambient_reply._get_proc_state(CHANNEL_ID)["last_reply_at"] = self._old(60)   # 她上次講話在那則之前
        trigger = _message(created_at=self._old(1))
        trigger.channel, calls = self._channel([])
        self.assertEqual([], self._fetch(trigger, {}, True))
        self.assertEqual([], calls)

    def test_a_fresh_trigger_is_fetched_again_when_she_spoke_after_it(self):
        """觸發那則才幾秒前，但她上一輪的話剛好在這幾秒內送出：光看時間抓不到她自己的話。"""
        trigger = _message(created_at=self._old(4))
        ambient_reply._get_proc_state(CHANNEL_ID)["last_reply_at"] = self._old(1)
        trigger.channel, calls = self._channel([self._mine("我剛說的", 6002, 1)])
        lines = self._fetch(trigger, {1: trigger}, True)
        self.assertEqual(1, len(calls))
        self.assertIn("(你自己)", lines[-1])

    def test_an_old_trigger_gets_a_note_and_her_line_numbered_after_the_window(self):
        earlier = _message("前一句", author_id=EARLIER_AUTHOR, mid=6000, created_at=self._old(120))
        trigger = _message("問一句", mid=6001, created_at=self._old(90))
        mine = self._mine("我剛說的", 6002, 30, reference=SimpleNamespace(message_id=6000, resolved=earlier))
        trigger.channel, calls = self._channel([mine])
        thread_map = {1: earlier, 2: trigger}
        lines = self._fetch(trigger, thread_map, False)
        self.assertEqual(2, len(lines))
        self.assertIn("觸發這一輪的那則之後你自己講的話", lines[0])
        self.assertTrue(lines[1].startswith("#3 "), lines[1])
        self.assertTrue(lines[1].endswith(" ↩#1"), lines[1])
        self.assertIs(mine, thread_map[3])
        self.assertIs(trigger, calls[0]["after"])

    def test_spontaneous_keeps_only_her_own_lines(self):
        """自發時群友後來的訊息不接：她可能掛在排隊中的 @ 上，下一輪又回一次。"""
        trigger = _message(mid=6001, created_at=self._old(90))
        someone = _message(f"<@{BOT_ID}> 在嗎", author_id=BYSTANDER, mid=6003, created_at=self._old(20))
        trigger.channel, _calls = self._channel([someone, self._mine("我剛說的", 6002, 30)])
        thread_map = {1: trigger}
        lines = self._fetch(trigger, thread_map, False)
        self.assertEqual(2, len(lines))
        self.assertNotIn(someone, thread_map.values())

    def test_directed_keeps_everyone_and_points_replies_at_the_trigger(self):
        trigger = _message("問一句", mid=6001, created_at=self._old(90))
        answer = _message("我來回", author_id=BYSTANDER, mid=6003, created_at=self._old(20),
                          reference=SimpleNamespace(message_id=6001, resolved=trigger))
        trigger.channel, _calls = self._channel([answer])
        lines = self._fetch(trigger, {}, True)
        self.assertIn("你要回的仍是 <latest_user_message> 那則", lines[0])
        self.assertTrue(lines[1].endswith(" ↩(<latest_user_message> 那則)"), lines[1])

    def test_only_more_than_the_limit_says_lines_are_left_out(self):
        limit = ambient_reply._SETTINGS.catchup_limit
        for extra, expected in ((0, False), (1, True)):
            with self.subTest(extra=extra):
                trigger = _message(mid=6001, created_at=self._old(300))
                later = [_message(f"第 {i} 句", mid=7000 + i, created_at=self._old(200 - i))
                         for i in range(limit + extra)]
                trigger.channel, _calls = self._channel(list(reversed(later)))
                lines = self._fetch(trigger, {1: trigger}, True)
                self.assertEqual(expected, "（…中間還有幾則沒列出…）" in lines)
                self.assertIn(f"第 {extra} 句", lines[-limit], "列的是最新的那幾則，照時間由舊到新")

    def test_pictures_in_the_later_lines_are_said_to_be_unseen(self):
        trigger = _message(mid=6001, created_at=self._old(90))
        picture = _message("", author_id=BYSTANDER, mid=6003, attachments=[_att(6003)], created_at=self._old(20))
        trigger.channel, _calls = self._channel([picture])
        self.assertIn("圖這次沒附", self._fetch(trigger, {}, True)[0])

    def test_a_history_error_means_no_later_lines(self):
        trigger = _message(created_at=self._old(90))
        trigger.channel, _calls = self._channel([], error=_http_error())
        self.assertEqual([], self._fetch(trigger, {}, True))


class ChatSearchHereTests(unittest.TestCase):
    """插話的聊天紀錄搜尋只查它所在的那個頻道：全庫搜回來的東西會把別的頻道的名稱與原文帶到公開頻道。"""

    def _message(self):
        msg = _message("之前誰說過好了啦")
        msg.channel.name = "祕密花園"
        return msg

    def test_the_tool_is_locked_to_the_channel_the_message_is_in(self):
        from llm.retrievers import chat_search
        msg = self._message()
        with mock.patch("llm.persona.member_names.member_names_from_guild", lambda guild: {"1": ["小明"]}):
            tools = ambient_reply._chat_search_here(msg)
        self.assertEqual(str(CHANNEL_ID), tools.fixed_channel_id)
        self.assertEqual([chat_search.ONE_CHANNEL_TOOL], tools.tools)
        self.assertEqual({str(CHANNEL_ID): "祕密花園"}, tools.channel_names)
        self.assertEqual(str(BOT_ID), tools.self_id, "她自己的話不算進統計")
        self.assertEqual({"1": ["小明"]}, tools.member_names)
        self.assertEqual("", tools.instructions, "規則由插話查詢那一層給，不接 /askai 那份")
        self.assertEqual(3, tools.settings.phrase_min_chars, "兩個字以下要掃整張表，插話等不起")
        from llm.storage.raw_message_store import pending_deleted_ids
        self.assertIs(pending_deleted_ids, tools._pending_deleted, "剛刪、還沒寫進資料庫的也不給模型看")

    def test_preparing_the_search_tools_hands_over_a_builder_for_this_channel(self):
        msg = self._message()
        prepare = mock.AsyncMock(return_value=None)
        with mock.patch.object(ambient_reply.ambient_search, "prepare", prepare), \
                mock.patch("llm.persona.member_names.member_names_from_guild", lambda guild: {}):
            asyncio.run(ambient_reply._prepare_search_tools(msg, "之前誰說過好了啦", [SPEAKER], "t"))
            built = prepare.await_args.kwargs["chat"]()
        self.assertEqual(str(CHANNEL_ID), built.fixed_channel_id)


class MentionLookupTests(unittest.TestCase):
    """被 @ 的人：人物卡檢索收到的是 id 清單，回憶對象也認得 @。"""

    def setUp(self):
        ambient_reply._PERSONA_CACHE.clear()
        self.addCleanup(ambient_reply._PERSONA_CACHE.clear)

    def test_persona_retrieval_is_told_who_was_mentioned(self):
        msg = _message(f"<@{EARLIER_AUTHOR}> 你覺得呢")
        seen = {}

        def fake_retrieve(question, guild_id, requester, participants, logger, top_k, **kwargs):
            seen.update(kwargs)
            return [], {}

        with mock.patch("llm.retrievers.context_retriever.retrieve_rag_context_sync", fake_retrieve), \
                mock.patch("llm.persona.member_names.member_names_from_guild", return_value={}), \
                mock.patch("llm.persona.member_names.name_map_lines", return_value=[]):
            asyncio.run(ambient_reply._build_persona_context(msg, "某人 你覺得呢", [SPEAKER], [str(EARLIER_AUTHOR)]))
        self.assertEqual([str(EARLIER_AUTHOR)], seen["mentioned_user_ids"])

    def test_recall_target_comes_from_the_original_message_not_the_renamed_text(self):
        msg = _message(f"<@{EARLIER_AUTHOR}> 上次說的那個")
        target = asyncio.run(ambient_reply._resolve_callback_target(msg, "某人#7489 上次說的那個"))
        self.assertEqual(str(EARLIER_AUTHOR), target)

    def test_the_automatic_mention_of_a_reply_is_not_a_recall_target(self):
        """用回覆功能回某人時 Discord 自動 @ 他：人物卡照收，回憶對象不算（只表示回的是他那則，不表示在講他）。"""
        msg = _message("你怎麼有這個")
        msg.mentions = [SimpleNamespace(id=EARLIER_AUTHOR, display_name="甲", name="甲", bot=False)]
        with mock.patch("llm.persona.persona_card_builder.expand_alias_candidates", return_value=[]):
            target = asyncio.run(ambient_reply._resolve_callback_target(msg, "你怎麼有這個"))
        self.assertIsNone(target)
        self.assertEqual([str(EARLIER_AUTHOR)], ambient_reply._mentioned_user_ids(msg))

    def test_mentions_in_recalled_lines_are_written_as_names(self):
        msg = _message("上次那個梗")
        member = SimpleNamespace(id=EARLIER_AUTHOR, display_name="甲", name="甲")
        msg.guild.get_member = lambda uid: member if uid == EARLIER_AUTHOR else None
        found = [{"text": f"<@{EARLIER_AUTHOR}> 你又來了這個梗", "distance": 0.1, "message_id": "1",
                  "author_id": str(SPEAKER), "timestamp": "2026-10-01T00:00:00+00:00"}]
        with mock.patch("llm.retrievers.context_retriever.search_chat", return_value=found), \
                mock.patch("llm.storage.raw_message_store.get_reaction_salience", return_value={}), \
                mock.patch.object(ambient_reply, "_resolve_callback_target", mock.AsyncMock(return_value=None)):
            lines = asyncio.run(ambient_reply._build_chat_callback_context(msg, "上次那個梗"))
        self.assertIn("@甲#", lines[0])
        self.assertNotIn("<@", lines[0])

    def test_the_bot_itself_is_not_a_mention(self):
        msg = _message(f"<@{BOT_ID}> 在嗎")
        self.assertEqual([], ambient_reply._mentioned_user_ids(msg))


class _Fetched(discord.Message):
    """讓 isinstance(…, discord.Message) 成立的假訊息（不呼叫 discord 的建構子）。"""

    def __init__(self, mid, ref=None, resolved=None):  # noqa: D107
        self.id = mid
        self.reference = SimpleNamespace(message_id=ref, resolved=resolved) if ref else None
        self.channel = SimpleNamespace(fetch_message=mock.AsyncMock(side_effect=lambda i: _Fetched(i)))


class ReferencedMessageTests(unittest.TestCase):
    """讀「這則回了哪一則」：Discord 一起送來的那份、bot 的訊息快取都沒有，才問 API；Discord 說那則已刪就不問。"""

    def _lookup(self, msg, *cached):
        return asyncio.run(ambient_reply._referenced_message(SimpleNamespace(cached_messages=list(cached)), msg))

    def test_the_copy_sent_with_the_message_is_used_first(self):
        earlier = _Fetched(1)
        msg = _Fetched(2, ref=1, resolved=earlier)
        self.assertIs(earlier, self._lookup(msg, _Fetched(1)))
        msg.channel.fetch_message.assert_not_awaited()

    def test_the_bot_cache_is_used_before_the_api(self):
        cached = _Fetched(1)
        msg = _Fetched(2, ref=1)
        self.assertIs(cached, self._lookup(msg, _Fetched(5), cached))
        msg.channel.fetch_message.assert_not_awaited()

    def test_the_api_is_asked_last_and_a_failure_is_none(self):
        msg = _Fetched(2, ref=1)
        self.assertEqual(1, self._lookup(msg).id)
        msg.channel.fetch_message.side_effect = discord.NotFound(SimpleNamespace(status=404, reason="x"), "gone")
        self.assertIsNone(self._lookup(msg))

    def test_a_message_that_replies_to_nothing_is_none(self):
        msg = _Fetched(2)
        self.assertIsNone(self._lookup(msg))
        msg.channel.fetch_message.assert_not_awaited()

    def test_a_deleted_message_is_not_read_again(self):
        """Discord 附上的是「那則已刪」的記號：讀了也是找不到，不打 API。"""
        msg = _Fetched(2, ref=1, resolved=discord.DeletedReferencedMessage(
            discord.MessageReference(message_id=1, channel_id=9)))
        self.assertIsNone(self._lookup(msg))
        msg.channel.fetch_message.assert_not_awaited()


class TriggerOfItsReplyTests(unittest.TestCase):
    """互動紀錄：它的某句話當時是被哪一則觸發的。查不到、資料庫出錯都回 None（照舊沿回覆鏈找圖）。"""

    def _conn(self, row):
        self.cur = mock.MagicMock()
        self.cur.__enter__.return_value = self.cur
        self.cur.fetchone.return_value = row
        conn = mock.MagicMock()
        conn.__enter__.return_value = conn
        conn.cursor.return_value = self.cur
        return conn

    def test_the_trigger_is_looked_up_by_the_id_of_what_it_said(self):
        with mock.patch.object(ai_interactions_store, "_get_conn", return_value=self._conn(("6002",))):
            self.assertEqual("6002", ai_interactions_store.trigger_message_id(6003))
        sql, params = self.cur.execute.call_args.args
        self.assertIn("WHERE reply_message_id = %s", sql)
        self.assertEqual(("6003",), params, "資料庫裡的 id 是字串")

    def test_not_one_of_its_interjections_is_none(self):
        for row in (None, (None,)):
            with mock.patch.object(ai_interactions_store, "_get_conn", return_value=self._conn(row)):
                self.assertIsNone(ai_interactions_store.trigger_message_id("6003"))

    def test_a_database_error_is_none_and_logged(self):
        with mock.patch.object(ai_interactions_store, "_get_conn", side_effect=psycopg2.OperationalError("連不上")), \
                self.assertLogs(ai_interactions_store.logger, "WARNING"):
            self.assertIsNone(ai_interactions_store.trigger_message_id("6003"))


class RedraftTests(unittest.TestCase):
    """`llm.prompt.answer_line.has_redraft`：改稿標記行與開頭相同的兩行算寫了兩版，動作描述與短句不算。"""

    def test_a_redraft_is_caught(self):
        for text in (REDRAFTED,
                     "（重寫）", "【修正版】", "[改寫]：", "( 第二版 )", "**（修正後）**",
                     "今天的卡池真的很難抽到想要的角色\n今天的卡池真的很難抽到想要的角色啦，我先撤",
                     # 第二版改了標點與空白：只比字詞
                     "注死還早，這款比較像吵得熱熱鬧鬧\n注死還早 這款比較像吵得熱熱鬧鬧，然後自己慢慢涼",
                     "一二三四五六七八九十一二\n一二三四五六七八九十一二！"):
            with self.subTest(text=text[:20]):
                self.assertTrue(has_redraft(text))

    def test_ordinary_replies_are_not(self):
        for text in ("這版本地圖做得很漂亮",
                     "這版本地圖做得很漂亮，跑圖很舒服\n但戰鬥手感還要再調一下比較好",
                     "（輕笑）\n你們這樣吵下去版本都要結束了啦",
                     "（歪頭）",
                     "（重寫這段劇情的人應該被扣薪水）",
                     "",
                     # 開頭相同但不到 12 個字：短句撞到的機會大，不比
                     "一二三四五六七八九十一\n一二三四五六七八九十一！",
                     "笑死我了真的\n笑死我了真的是"):
            with self.subTest(text=text[:20]):
                self.assertFalse(has_redraft(text))


if __name__ == "__main__":
    unittest.main()
