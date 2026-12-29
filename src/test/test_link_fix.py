"""圖片與影片轉貼（`utils/link_fix.py`、`services/relay/link_repost.py`）與給模型看的連結預覽（chat_line、插話）。

守的底線：
  - X 多圖按順序一起回覆，Discord 回的附件數量要齊才壓原預覽；含影片或動圖的貼文仍轉貼連結
  - 轉貼連結長出影片或圖片預覽才壓原預覽；等不到就收回，限制級貼文拿不到內容另回一句
  - 轉貼用回覆送出、不 @ 原貼者；原連結在暴雷裡轉貼也包 `||`，暴雷的連結不給模型看預覽
  - 給模型看的聊天行把預覽接成 `[預覽：…]`、群友打的字一字不改：只給網址，模型會回「連結打不開」
  - 插話：回覆 bot 的自動轉貼不算在叫它，內文真的打 @ 才算，不然群友回覆轉貼的影片，她每則都回

同檔另有挑網址（平台差異只寫在 `RULES`）、預檢、等預覽（`await_link_previews`）、預覽的圖、降溫閘幾組。
"""

import asyncio
import json
import os
import re
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from io import BytesIO
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qs, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import discord  # noqa: E402
from PIL import Image  # noqa: E402

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.ambient import ambient_reply  # noqa: E402
from llm.preprocess import chat_line  # noqa: E402
from llm.preprocess.chat_line import fetch_recent_lines, format_chat_line, name_with_anchor  # noqa: E402
from llm.preprocess import vision_image  # noqa: E402
from llm.preprocess.vision_image import VisionFetch  # noqa: E402
from llm.storage import store_chat  # noqa: E402
from services.relay import link_repost  # noqa: E402
from test import test_vision_image as http_fakes  # noqa: E402
from utils import link_fix  # noqa: E402
from utils.link_fix import FixedLink  # noqa: E402

TZ8 = timezone(timedelta(hours=8))
WHEN = datetime(2026, 11, 9, 4, 0, tzinfo=timezone.utc)
BOT_ID = 900000000000009999

VIDEO_PAGE = '<meta property="og:title" content="t"><meta property="og:video" content="https://media.example/v.mp4">'
VX_PAGE = '<meta name="og:title" content="t" /><meta name="twitter:player:stream" content="https://video.twimg.com/a.mp4" />'
TITLE_ONLY_PAGE = '<meta property="og:title" content="WuWa News (@WutheringNews)"/><meta property="twitter:card" content="player"/>'
# fixupx：頁面只有標題，影片在 activity+json 連結指的 Mastodon 相容 API
FX_PAGE = (TITLE_ONLY_PAGE + "<link href='https://fixupx.com/users/WutheringNews/statuses/6608666766' "
           "rel='alternate' type='application/activity+json'>")
FX_API = "https://fixupx.com/api/v1/statuses/6608666766"
# syndication 回的 X 貼文：只看媒體是影片還是圖片
VIDEO_TWEET = {"__typename": "Tweet", "id_str": "1", "mediaDetails": [{"type": "video"}]}
PHOTO_TWEET = {"__typename": "Tweet", "id_str": "1", "mediaDetails": [{"type": "photo"}]}
# 限制級：X 不給沒登入的人看，tombstone 是空的；作者刪掉的帶說明文字
RESTRICTED_TWEET = {"__typename": "TweetTombstone", "tombstone": {}}
DELETED_TWEET = {"__typename": "TweetTombstone",
                 "tombstone": {"text": {"text": "This post was deleted by the post author. Learn more", "entities": []}}}
PHOTO_PAGE = '<meta property="og:title" content="t"><meta property="og:image" content="https://pbs.example/a.jpg">'


# ── 假的 HTTP ──

class _Resp(http_fakes._Page):
    """預檢讀的是 `safe_fetch.fetch` 分段讀的內容；有 `data` 又沒給內文的（API）內文就是那份 JSON。"""

    def __init__(self, status=200, body="", data=None):
        raw = (body or (json.dumps(data) if data is not None else "")).encode("utf-8")
        super().__init__(status, raw, content_type="text/html; charset=utf-8")
        self._data = data

    async def json(self, content_type=None):
        return self._data


class _Session:
    """依網址回假頁面；syndication 回貼文 JSON（`tweets` 照 id 給，沒列的回 `tweet`）。記下打過哪些網址。"""

    def __init__(self, pages=None, tweet=None, tweets=None):
        self.pages = pages or {}
        self.tweet = tweet
        self.tweets = tweets or {}
        self.urls: list[str] = []
        self.agents: dict[str, str] = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()

    async def close(self):
        pass

    def get(self, url, headers=None, timeout=None, allow_redirects=True):
        self.urls.append(url)
        self.agents[url] = (headers or {}).get("User-Agent", "")
        if "syndication" in url:
            tweet_id = parse_qs(urlsplit(url).query)["id"][0]
            return _Resp(200, data=self.tweets.get(tweet_id, self.tweet))
        page = self.pages.get(url, (404, ""))
        if isinstance(page, http_fakes._Page):
            return page
        status, body, *data = page
        return _Resp(status, body, data[0] if data else None)


def _selection(content, session):
    return asyncio.run(link_fix.select_fixed_links(content, session=session))


def _select(content, session):
    return list(_selection(content, session).fixed)


class FindLinksTests(unittest.TestCase):
    def test_bilibili_variants_become_vxbilibili_keeping_part_and_time(self):
        cases = {
            "https://www.bilibili.com/video/BV1qq4p68EmR/?spm_id_from=333.1387&vd_source=15bf": "https://www.vxbilibili.com/video/BV1qq4p68EmR",
            "https://m.bilibili.com/video/BV1dxiYB3Ejh?share_source=copy_web&p=2": "https://www.vxbilibili.com/video/BV1dxiYB3Ejh?p=2",
            "https://www.bilibili.com/en/video/BV132q1BuEF9/?t=38&trackid=web": "https://www.vxbilibili.com/video/BV132q1BuEF9?t=38",
            "看這個 https://bilibili.com/video/BV1eF4e6sEra 好笑": "https://www.vxbilibili.com/video/BV1eF4e6sEra",
        }
        for content, want in cases.items():
            with self.subTest(content=content):
                links = link_fix.find_fixable_links(content)
                self.assertEqual([lk.candidates for lk in links], [(want,)])

    def test_short_links_and_already_fixed_links_are_left_alone(self):
        for content in ("【小朋友走散了-嗶哩嗶哩】 https://b23.tv/DnSLnYq",
                        "https://vxbilibili.com/video/BV1VSsd6CE5F?t=38",
                        "https://www.VXbilibili.com/video/BV1MexS6WEjR",
                        "https://fixupx.com/a/status/1",
                        "https://x.com/someone"):
            with self.subTest(content=content):
                self.assertEqual(link_fix.find_fixable_links(content), [])

    def test_x_candidates_are_fixupx_then_vxtwitter(self):
        links = link_fix.find_fixable_links("https://x.com/WutheringNews/status/2117883410727547031?a=b&s=20")
        self.assertEqual(links[0].candidates, (
            "https://fixupx.com/WutheringNews/status/2117883410727547031",
            "https://vxtwitter.com/WutheringNews/status/2117883410727547031",
        ))
        self.assertEqual(links[0].rule.name, "x")
        self.assertEqual(links[0].match.group("id"), "2117883410727547031")

    def test_spoilered_links_are_reposted_inside_spoilers(self):
        links = link_fix.find_fixable_links("||https://x.com/a/status/2?s=20|| 和 https://www.bilibili.com/video/BV1eF4e6sEra")
        self.assertEqual([lk.spoiler for lk in links], [True, False])
        text = link_fix.repost_text([FixedLink("https://fixupx.com/a/status/2", True),
                                     FixedLink("https://www.vxbilibili.com/video/BV1eF4e6sEra", False)])
        self.assertEqual(text, "||https://fixupx.com/a/status/2||\nhttps://www.vxbilibili.com/video/BV1eF4e6sEra")

    def test_every_replacement_host_is_recognised_as_a_repost(self):
        for rule in link_fix.RULES:
            for host in rule.hosts():
                with self.subTest(rule=rule.name, host=host):
                    self.assertTrue(link_fix.is_repost_text(f"https://{host}/a/1"))
                    self.assertTrue(link_fix.is_repost_text(f"https://www.{host}/a/1"))

    def test_x_replacements_are_still_read_as_x_posts(self):
        """群友回覆轉貼時，`tweet_context` 要認得出那是哪一篇 X 貼文。"""
        (x_rule,) = [r for r in link_fix.RULES if r.name == "x"]
        for url in x_rule.candidates(link_fix.TWITTER_STATUS_RE.search("https://x.com/a/status/2")):
            with self.subTest(url=url):
                self.assertEqual(link_fix.tweet_ids(url), ["2"])

    def test_a_new_platform_is_one_rule(self):
        demo = link_fix.LinkRule("demo", re.compile(r"https://demo\.example/v/(?P<vid>\d+)"),
                                 ("https://fixdemo.example/v/{vid}",))
        with mock.patch.object(link_fix, "RULES", link_fix.RULES + (demo,)):
            links = link_fix.find_fixable_links("看 https://demo.example/v/42")
            self.assertEqual([lk.candidates for lk in links], [("https://fixdemo.example/v/42",)])
            self.assertTrue(link_fix.is_repost_text("https://fixdemo.example/v/42"))
            session = _Session({"https://fixdemo.example/v/42": (200, VIDEO_PAGE)})
            self.assertEqual(_select("https://demo.example/v/42", session),
                             [FixedLink("https://fixdemo.example/v/42", False)])
        self.assertFalse(link_fix.is_repost_text("https://fixdemo.example/v/42"), "拿掉規則就不認")

    def test_repost_text_is_recognised_and_chat_is_not(self):
        self.assertTrue(link_fix.is_repost_text("||https://fixupx.com/a/status/2||\nhttps://www.vxbilibili.com/video/BV1"))
        self.assertTrue(link_fix.is_repost_text("https://vxtwitter.com/a/status/2"))
        self.assertFalse(link_fix.is_repost_text("https://fixupx.com/a/status/2 笑死"))
        self.assertFalse(link_fix.is_repost_text("https://www.bilibili.com/video/BV1eF4e6sEra"))
        self.assertFalse(link_fix.is_repost_text(""))


class ProbeTests(unittest.TestCase):
    """預檢：照 Discord 讀預覽的方式，看替代網址做不做得出影片或圖片預覽。"""

    def test_media_tags_in_either_attribute_style(self):
        self.assertTrue(link_fix.has_media_meta(VIDEO_PAGE))
        self.assertTrue(link_fix.has_media_meta(VX_PAGE), "vxtwitter 用 name= 與 twitter:player:stream")
        self.assertTrue(link_fix.has_media_meta('<meta content="https://i.example/a.jpg" property="og:image">'))

    def test_title_only_or_empty_media_is_not_a_preview(self):
        self.assertFalse(link_fix.has_media_meta(TITLE_ONLY_PAGE))
        self.assertFalse(link_fix.has_media_meta('<meta property="og:image" content="  ">'))

    def test_status_api_is_found_from_the_activity_link(self):
        self.assertEqual(link_fix.status_api_url(FX_PAGE), FX_API)
        self.assertIsNone(link_fix.status_api_url(TITLE_ONLY_PAGE))
        broken = FX_PAGE.replace("https://fixupx.com/users", "https://[bad/users")
        self.assertIsNone(link_fix.status_api_url(broken), "頁面是對方寫的：壞網址當成沒有")

    def test_odd_api_answers_mean_no_preview(self):
        for data in ({"media_attachments": 5}, {"media_attachments": "x"}, [1, 2], {"media_attachments": None}):
            with self.subTest(data=data):
                session = _Session({"https://ok": (200, FX_PAGE), FX_API: (200, json.dumps(data))})
                self.assertFalse(asyncio.run(link_fix.probe_preview(session, "https://ok")))

    def test_probe_sends_discordbot_ua_and_fails_on_non_200(self):
        seen = {}

        class S(_Session):
            def get(self, url, headers=None, timeout=None, allow_redirects=True):
                seen["ua"] = (headers or {}).get("User-Agent", "")
                seen["allow_redirects"] = allow_redirects
                return super().get(url, headers, timeout)

        session = S({"https://ok": (200, VIDEO_PAGE), "https://gone": (404, VIDEO_PAGE)})
        self.assertTrue(asyncio.run(link_fix.probe_preview(session, "https://ok")))
        self.assertIn("Discordbot", seen["ua"])
        self.assertFalse(seen["allow_redirects"])          # 轉址由 safe_fetch 每一跳檢查
        self.assertFalse(asyncio.run(link_fix.probe_preview(session, "https://gone")))

    def test_api_link_pointing_inside_is_never_connected(self):
        """頁面上的 activity+json 連結是對方給的：指到內部網路的不連。"""
        page = FX_PAGE.replace("https://fixupx.com/users", "http://127.0.0.1/users")
        session = _Session({"https://ok": (200, page)})
        self.assertFalse(asyncio.run(link_fix.probe_preview(session, "https://ok")))
        self.assertEqual(session.urls, ["https://ok"])

    def test_long_page_is_read_only_up_to_the_limit(self):
        page = VIDEO_PAGE + "x" * (link_fix._PROBE_MAX_BYTES * 2)
        self.assertTrue(asyncio.run(link_fix.probe_preview(_Session({"https://ok": (200, page)}), "https://ok")))


class SelectTests(unittest.TestCase):
    """每個連結照順序試替代網址，挑第一個預檢過的；都不過就不轉。"""

    URL = "https://x.com/WutheringNews/status/2117883410727547031"
    FIXUPX = "https://fixupx.com/WutheringNews/status/2117883410727547031"
    VX = "https://vxtwitter.com/WutheringNews/status/2117883410727547031"

    def setUp(self):
        # 查詢問不到會記在行程裡、累計到門檻通知群主：前後清掉，不漏到別的測試
        link_fix.reset_lookup_health()
        self.addCleanup(link_fix.reset_lookup_health)

    def test_fixupx_video_is_read_from_its_mastodon_api_like_discord_does(self):
        session = _Session({self.FIXUPX: (200, FX_PAGE),
                            FX_API: (200, "", {"media_attachments": [{"type": "video", "url": "https://v.mp4"}]})},
                           tweet=VIDEO_TWEET)
        self.assertEqual(_select(self.URL, session), [FixedLink(self.FIXUPX, False)])
        self.assertIn("Discordbot", session.agents[FX_API])      # 讀 API 也照 Discord 的身分，服務才回同一份

    def test_fixupx_api_without_attachments_falls_back(self):
        session = _Session({self.FIXUPX: (200, FX_PAGE), FX_API: (200, "", {"media_attachments": []}),
                            self.VX: (200, VX_PAGE)}, tweet=VIDEO_TWEET)
        self.assertEqual(_select(self.URL, session), [FixedLink(self.VX, False)])

    def test_falls_back_to_vxtwitter_when_fixupx_has_no_video(self):
        session = _Session({self.FIXUPX: (200, TITLE_ONLY_PAGE), self.VX: (200, VX_PAGE)}, tweet=VIDEO_TWEET)
        self.assertEqual(_select(self.URL, session), [FixedLink(self.VX, False)])

    def test_nothing_is_reposted_when_no_service_has_a_preview(self):
        session = _Session({self.FIXUPX: (200, TITLE_ONLY_PAGE), self.VX: (500, "")}, tweet=VIDEO_TWEET)
        self.assertEqual(_selection(self.URL, session), link_fix.LinkSelection(), "一般貼文轉不成不用跟群友講")

    def test_single_photo_is_not_probed_during_selection(self):
        session = _Session({self.FIXUPX: (200, VIDEO_PAGE)}, tweet=PHOTO_TWEET)
        self.assertEqual(_select(self.URL, session), [])
        self.assertFalse([u for u in session.urls if "syndication" not in u], "單圖貼文不必先抓替代網址")

    def test_restricted_post_is_probed_and_marked(self):
        """限制級查不到內容：照「判斷不出來」交給預檢，第一個做得出預覽的才用，轉貼標成限制級。"""
        session = _Session({self.FIXUPX: (200, TITLE_ONLY_PAGE), self.VX: (200, VX_PAGE)}, tweet=RESTRICTED_TWEET)
        got = _selection(self.URL, session)
        self.assertEqual(got.fixed, (FixedLink(self.VX, False, restricted=True),))
        self.assertEqual(got.restricted_unavailable, ())

    def test_restricted_photo_post_is_reposted_too(self):
        """限制級只有圖也轉：原生預覽只有一行「需要登入」，跟一般的圖片貼文不同。"""
        session = _Session({self.FIXUPX: (200, PHOTO_PAGE)}, tweet=RESTRICTED_TWEET)
        self.assertEqual(_select(self.URL, session), [FixedLink(self.FIXUPX, False, restricted=True)])

    def test_restricted_post_no_service_can_show_is_handed_back(self):
        session = _Session({self.FIXUPX: (200, TITLE_ONLY_PAGE), self.VX: (500, "")}, tweet=RESTRICTED_TWEET)
        got = _selection(self.URL + "?s=20", session)
        self.assertEqual(got.fixed, ())
        self.assertEqual(got.restricted_unavailable, (self.URL + "?s=20",))

    def test_deleted_post_is_neither_probed_nor_handed_back(self):
        session = _Session({self.FIXUPX: (200, VIDEO_PAGE)}, tweet=DELETED_TWEET)
        self.assertEqual(_selection(self.URL, session), link_fix.LinkSelection())
        self.assertFalse([u for u in session.urls if "syndication" not in u], "刪掉的貼文不該去抓替代網址")

    def test_ordinary_video_beside_an_unavailable_restricted_post(self):
        """同一則有一般影片與拿不到的限制級：影片照轉、不標限制級，限制級的原網址另外交回。"""
        other = "https://x.com/someone/status/42"
        session = _Session({self.FIXUPX: (200, VIDEO_PAGE)},
                           tweets={"2117883410727547031": VIDEO_TWEET, "42": RESTRICTED_TWEET})
        got = _selection(f"{self.URL} {other}", session)
        self.assertEqual(got.fixed, (FixedLink(self.FIXUPX, False),))
        self.assertEqual(got.restricted_unavailable, (other,))

    def test_bilibili_only_needs_the_probe(self):
        vx = "https://www.vxbilibili.com/video/BV1qq4p68EmR"
        session = _Session({vx: (200, VIDEO_PAGE)})
        self.assertEqual(_select("https://www.bilibili.com/video/BV1qq4p68EmR/?vd_source=x", session),
                         [FixedLink(vx, False)])
        self.assertEqual(session.urls, [vx])

    def test_plain_chat_never_opens_a_session(self):
        with mock.patch("aiohttp.ClientSession") as factory:
            self.assertEqual(asyncio.run(link_fix.select_fixed_links("今天抽卡又歪了")), link_fix.LinkSelection())
        factory.assert_not_called()


# ── 轉貼流程 ──

def _embed(*, video=None, image=None, thumbnail=None, title=None, description=None, url=None):
    def part(u):
        return SimpleNamespace(url=u, proxy_url=None) if u else SimpleNamespace(url=None, proxy_url=None)
    return SimpleNamespace(title=title, description=description, url=url,
                           video=part(video), image=part(image), thumbnail=part(thumbnail))


class _Repost:
    """替身：bot 送出的那則轉貼。`embeds` 是送出當下就有的預覽，`fetched_embeds` 是等不到更新事件時向 API 重讀到的。"""

    def __init__(self, embeds=(), fetched_embeds=()):
        self.id = 555
        self.embeds = list(embeds)
        self.channel = SimpleNamespace(fetch_message=mock.AsyncMock(
            return_value=SimpleNamespace(embeds=list(fetched_embeds))))
        self.delete = mock.AsyncMock()


BILI_FIXED = FixedLink("https://www.vxbilibili.com/video/BV1", False)
X_RESTRICTED = FixedLink("https://fixupx.com/a/status/2", False, restricted=True)
VIDEO_EVENT = SimpleNamespace(message_id=555, data={"embeds": [{"type": "video", "video": {"url": "https://v"}}]})


class RepostFlowTests(unittest.TestCase):
    def _run(self, repost, *, fixed=(BILI_FIXED,), unavailable=(), nsfw=False,
             event=None, suppress_error=None, reply_effect=None):
        """`nsfw` 是 None 時頻道沒有限制級設定（私訊這類）；`reply_effect` 給了就照它回每次 reply。"""
        channel = SimpleNamespace() if nsfw is None else SimpleNamespace(is_nsfw=lambda: nsfw)
        reply = mock.AsyncMock(side_effect=reply_effect) if reply_effect else mock.AsyncMock(return_value=repost)
        message = SimpleNamespace(content="https://www.bilibili.com/video/BV1", channel=channel, reply=reply,
                                  edit=mock.AsyncMock(side_effect=suppress_error))
        checks = []

        # 假的 bot.wait_for：給了 event 又符合條件就當預覽長出來了，否則當等到逾時
        async def wait_for(name, check=None, timeout=None):
            checks.append((name, check, timeout))
            if event is not None and check(event):
                return event
            raise asyncio.TimeoutError

        bot = SimpleNamespace(wait_for=wait_for)
        selection = link_fix.LinkSelection(tuple(fixed), tuple(unavailable))
        with mock.patch.object(link_repost, "select_fixed_links", mock.AsyncMock(return_value=selection)):
            asyncio.run(link_repost.repost_fixed_links(bot, message))
        return message, checks

    @staticmethod
    def _replies(message):
        """bot 回原訊息的每一則：(內文, 有沒有 @ 原貼者)。"""
        return [(call.args[0], call.kwargs.get("mention_author", True)) for call in message.reply.await_args_list]

    def test_reply_without_ping_and_suppress_after_the_preview_arrives(self):
        repost = _Repost()
        event = SimpleNamespace(message_id=555, data={"embeds": [{"type": "video", "video": {"url": "https://v"}}]})
        message, checks = self._run(repost, fixed=[FixedLink("https://fixupx.com/a/status/2", True)], event=event)
        message.reply.assert_awaited_once_with("||https://fixupx.com/a/status/2||", mention_author=False)
        message.edit.assert_awaited_once_with(suppress=True)
        repost.delete.assert_not_awaited()
        self.assertEqual(checks[0][0], "raw_message_edit")
        self.assertEqual(checks[0][2], link_repost.PREVIEW_WAIT_SECONDS)

    def test_updates_for_other_messages_or_text_only_previews_do_not_count(self):
        repost = _Repost()
        _, checks = self._run(repost)
        check = checks[0][1]
        self.assertFalse(check(SimpleNamespace(message_id=1, data={"embeds": [{"image": {"url": "https://i"}}]})))
        self.assertFalse(check(SimpleNamespace(message_id=555, data={"embeds": [{"title": "只有標題"}]})))
        self.assertTrue(check(SimpleNamespace(message_id=555, data={"embeds": [{"thumbnail": {"url": "https://t"}}]})))

    def test_missed_event_is_rechecked_through_the_api(self):
        repost = _Repost(fetched_embeds=[_embed(image="https://i")])
        message, _ = self._run(repost)
        message.edit.assert_awaited_once_with(suppress=True)
        repost.delete.assert_not_awaited()

    def test_no_preview_in_time_takes_the_repost_back_and_keeps_the_original(self):
        repost = _Repost(fetched_embeds=[_embed(title="WuWa News")])
        message, _ = self._run(repost)
        message.edit.assert_not_awaited()
        repost.delete.assert_awaited_once()
        message.reply.assert_awaited_once()      # 一般貼文的原預覽還在，收回時不另外講話

    def test_preview_already_there_skips_waiting(self):
        repost = _Repost(embeds=[_embed(video="https://v")])
        message, checks = self._run(repost)
        self.assertEqual(checks, [])
        message.edit.assert_awaited_once_with(suppress=True)

    def test_nothing_to_fix_sends_nothing(self):
        message, _ = self._run(_Repost(), fixed=())
        message.reply.assert_not_awaited()

    def test_restricted_reposts_are_spoilered_outside_nsfw_channels(self):
        """一般頻道、沒有限制級設定的頻道型別都只把限制級的包暴雷；預覽照樣長、照樣壓原預覽。"""
        for nsfw in (False, None):
            with self.subTest(nsfw=nsfw):
                message, _ = self._run(_Repost(), fixed=[BILI_FIXED, X_RESTRICTED], nsfw=nsfw, event=VIDEO_EVENT)
                self.assertEqual(self._replies(message),
                                 [("https://www.vxbilibili.com/video/BV1\n||https://fixupx.com/a/status/2||", False)])
                message.edit.assert_awaited_once_with(suppress=True)

    def test_restricted_reposts_are_plain_in_nsfw_channels(self):
        message, _ = self._run(_Repost(), fixed=[X_RESTRICTED], nsfw=True, event=VIDEO_EVENT)
        self.assertEqual(self._replies(message), [("https://fixupx.com/a/status/2", False)])
        # 原連結本來就在暴雷裡的照舊包
        message, _ = self._run(_Repost(), fixed=[replace(X_RESTRICTED, spoiler=True)], nsfw=True, event=VIDEO_EVENT)
        self.assertEqual(self._replies(message), [("||https://fixupx.com/a/status/2||", False)])

    def test_unavailable_restricted_links_get_one_line_without_ping(self):
        message, _ = self._run(_Repost(), fixed=(),
                               unavailable=("https://x.com/a/status/2", "https://x.com/b/status/3"))
        replies = self._replies(message)
        self.assertEqual(len(replies), 1, "幾個拿不到都只回一句")
        self.assertIn("限制級", replies[0][0])
        self.assertFalse(replies[0][1], "不 @ 原貼者")

    def test_restricted_repost_taken_back_says_so_once(self):
        """限制級的原預覽只有「需要登入」，轉貼收回就什麼都看不到，要講一句；同一則又有拿不到的也只講一句。"""
        for unavailable in ((), ("https://x.com/b/status/3",)):
            with self.subTest(unavailable=unavailable):
                repost = _Repost(fetched_embeds=[_embed(title="需要登入")])
                message, _ = self._run(repost, fixed=[X_RESTRICTED], unavailable=unavailable)
                repost.delete.assert_awaited_once()
                replies = self._replies(message)
                self.assertEqual(len(replies), 2, replies)
                self.assertEqual(replies[0], ("||https://fixupx.com/a/status/2||", False))
                self.assertIn("限制級", replies[1][0])
                self.assertFalse(replies[1][1])

    def test_video_repost_and_the_restricted_line_go_out_separately(self):
        """轉貼內文只能有替代網址（程式靠這個認出自動轉貼），拿不到的限制級那句另外回。"""
        message, _ = self._run(_Repost(), unavailable=("https://x.com/b/status/3",), event=VIDEO_EVENT)
        replies = self._replies(message)
        self.assertEqual(len(replies), 2, replies)
        self.assertTrue(link_fix.is_repost_text(replies[0][0]), replies[0][0])
        self.assertIn("限制級", replies[1][0])
        self.assertFalse(replies[1][1])
        message.edit.assert_awaited_once_with(suppress=True)

    def test_a_line_that_cannot_be_sent_is_only_logged(self):
        failed = discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "boom")
        with self.assertLogs(link_repost.logger, "WARNING"):
            message, _ = self._run(_Repost(), fixed=(), unavailable=("https://x.com/b/status/3",),
                                   reply_effect=failed)
        message.reply.assert_awaited_once()

    def test_missing_permission_to_suppress_is_only_logged(self):
        repost = _Repost(embeds=[_embed(video="https://v")])
        forbidden = discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")
        message, _ = self._run(repost, suppress_error=forbidden)
        repost.delete.assert_not_awaited()


# ── 聊天行 ──

def _author(name, uid, bot=False):
    return SimpleNamespace(display_name=name, name=name, id=uid, bot=bot)


def _msg(mid, content, author, *, embeds=(), ref=None, created=WHEN):
    return SimpleNamespace(id=mid, content=content, author=author, created_at=created, stickers=[], attachments=[],
                           embeds=list(embeds), reference=(SimpleNamespace(message_id=ref) if ref else None))


class _Channel:
    def __init__(self, newest_first):
        self._msgs = newest_first

    def history(self, **kwargs):
        msgs = self._msgs

        async def gen():
            for m in msgs:
                yield m
        return gen()


A = _author("群友A", 111100001234)
B = _author("群友B", 222200005678)
BOT = _author("Violette", BOT_ID, bot=True)
BILI = _embed(title="【鳴潮】小朋友走散了", description="因為看其他人做的二創人物都有糯糯的說話", thumbnail="https://i.hdslb/a.jpg",
              url="https://www.vxbilibili.com/video/BV1")


class PhotoRepostTests(unittest.IsolatedAsyncioTestCase):
    """從 X 查詢跑到回覆群友。HTTP 與 Discord 用替身，傳給 reply 的附件比對實際檔案內容。"""

    URL = "https://x.com/a/status/1"
    FX = "https://fixupx.com/a/status/1"

    def setUp(self):
        link_fix.reset_lookup_health()
        self.addCleanup(link_fix.reset_lookup_health)
        self.media = []
        self.originals = {}
        for i in range(1, 6):
            url = f"https://pbs.twimg.com/media/p{i}.jpg"
            self.media.append({"type": "photo", "media_url_https": url})
            buf = BytesIO()
            Image.new("RGB", (8, 8), (40 * i, 0, 0)).save(buf, "JPEG")
            self.originals[url + "?name=orig"] = buf.getvalue()
        self.first = next(iter(self.originals))
        pages = {url: http_fakes._Page(body=data, content_type="image/jpeg") for url, data in self.originals.items()}
        self.site = _Session(pages, tweet={**PHOTO_TWEET, "mediaDetails": self.media})
        for module in (link_fix, link_repost):
            self.enterContext(mock.patch.object(module, "public_only_session", return_value=self.site))
        self.enterContext(mock.patch("aiohttp.ClientSession", side_effect=AssertionError("測試不可連外")))

        self.bot = SimpleNamespace(wait_for=mock.AsyncMock(side_effect=asyncio.TimeoutError))
        self.message = _msg(1, self.URL + "?s=20", A)
        self.message.guild = SimpleNamespace(filesize_limit=10 * 1024 * 1024)
        self.message.channel = SimpleNamespace(guild=self.message.guild)
        self.message.edit = mock.AsyncMock()
        self.message.reply = mock.AsyncMock(side_effect=self._reply)
        self.repost = _Repost()
        self.repost.author = BOT
        self.repost.reference = SimpleNamespace(message_id=1, resolved=self.message)
        self.received = len(self.media)

    async def _reply(self, content=None, *, files=(), **kwargs):
        self.message.edit.assert_not_awaited()
        self.repost.content = content
        self.upload = [f.fp.read() for f in files]
        self.repost.attachments = [SimpleNamespace(filename=f.filename) for f in files[:self.received]]
        return self.repost

    async def test_five_originals_in_one_reply_follow_post_order(self):
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once()
        self.assertIs(self.message.reply.await_args.kwargs["mention_author"], False)
        self.assertEqual(self.repost.content, f"<{self.URL}>")
        self.assertEqual(self.upload, list(self.originals.values()))
        self.assertEqual(len({a.filename for a in self.repost.attachments}), len(self.media))
        self.assertTrue(all(not a.filename.startswith("SPOILER_") for a in self.repost.attachments))
        self.assertEqual(sum("syndication" in u for u in self.site.urls), 1)
        self.assertCountEqual([u for u in self.site.urls if "syndication" not in u], self.originals)
        self.bot.wait_for.assert_not_awaited()
        self.message.edit.assert_awaited_once_with(suppress=True)
        self.assertIs(chat_line.repost_poster(self.repost), A)
        self.repost.content = f"看這篇 <{self.URL}>"
        self.assertFalse(chat_line.is_link_repost(self.repost))

    async def test_spoiler_applies_to_every_file_and_to_source(self):
        self.message.content = f"||{self.message.content}||"
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once()
        self.assertEqual(self.repost.content, f"||<{self.URL}>||")
        self.assertEqual(len(self.repost.attachments), len(self.media))
        self.assertTrue(all(a.filename.startswith("SPOILER_") for a in self.repost.attachments))
        self.assertTrue(chat_line.is_link_repost(self.repost))
        self.assertEqual(link_fix.tweet_ids(self.repost.content), [], "暴雷裡的來源也不能展開給模型看")

    async def test_video_or_gif_among_photos_keeps_link_repost(self):
        fx = "https://fixupx.com/a/status/1"
        self.site.pages[fx] = (200, VIDEO_PAGE)
        self.repost.embeds = [_embed(video="https://v")]
        for kind in ("video", "animated_gif"):
            with self.subTest(kind=kind):
                self.site.tweet["mediaDetails"] = [*self.media, {"type": kind}]
                self.message.reply.reset_mock()
                self.message.edit.reset_mock()
                await link_repost.repost_fixed_links(self.bot, self.message)
                self.message.reply.assert_awaited_once_with(fx, mention_author=False)
                self.message.edit.assert_awaited_once_with(suppress=True)
                self.assertFalse(any("pbs.twimg.com" in u for u in self.site.urls))

    async def _assert_no_upload(self):
        """替代網址預檢也失敗，應保留原預覽。"""
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_not_awaited()
        self.message.edit.assert_not_awaited()

    async def test_last_photo_missing_never_sends_partial_set(self):
        last = next(reversed(self.originals))
        del self.site.pages[last]
        await self._assert_no_upload()
        self.assertIn(last, self.site.urls)

    async def test_offsite_photo_rejected_before_request(self):
        self.media[0]["media_url_https"] = "https://pbs.twimg.com.example/media/p1.jpg"
        await self._assert_no_upload()
        self.assertFalse(any("pbs.twimg.com.example" in u for u in self.site.urls))

    async def test_offsite_redirect_rejected_before_request(self):
        target = "https://other.example/media/p1.jpg"
        self.site.pages[self.first] = http_fakes._Page(302, location=target)
        await self._assert_no_upload()
        self.assertIn(self.first, self.site.urls)
        self.assertNotIn(target, self.site.urls)

    async def test_oversized_photo_skipped_before_reading(self):
        page = self.site.pages[self.first]
        self.message.guild.filesize_limit = 1024 * 1024
        page.content_length = 2 * 1024 * 1024
        await self._assert_no_upload()
        self.assertIn(self.first, self.site.urls)
        self.assertEqual(page.content.read_bytes, 0)

    async def test_discord_rejects_upload_keeps_original(self):
        self.message.reply.side_effect = discord.HTTPException(SimpleNamespace(status=413, reason="Too Large"), "失敗")
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once()
        self.assertEqual(len(self.message.reply.await_args.kwargs["files"]), len(self.media))
        self.message.edit.assert_not_awaited()

    async def test_discord_returns_too_few_attachments_keeps_original(self):
        self.received -= 1
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once()
        self.message.edit.assert_not_awaited()
        self.repost.delete.assert_awaited_once()

    async def test_link_to_one_photo_and_single_photo_stay_native(self):
        self.message.content = self.URL + "/photo/2?s=20"
        await self._assert_no_upload()
        self.message.content = self.URL
        self.site.tweet["mediaDetails"] = self.media[:1]
        await self._assert_no_upload()
        self.assertTrue(all("syndication" in url for url in self.site.urls))

    async def test_selected_photo_stays_native_when_lookup_is_down(self):
        self.message.content = self.URL + "/photo/2?s=20"
        self.site.tweet = None
        self.site.pages[self.FX + "/photo/2"] = (200, PHOTO_PAGE)
        await self._assert_no_upload()
        self.assertTrue(all("syndication" in url for url in self.site.urls))

    async def test_two_photos_and_single_photo_keep_the_single_preview(self):
        self.site.tweet["mediaDetails"] = self.media[:2]
        self.site.tweets["2"] = PHOTO_TWEET
        self.message.content += " https://x.com/a/status/2"
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once()
        self.assertEqual(self.upload, list(self.originals.values())[:2])
        self.message.edit.assert_not_awaited()

    async def test_wrapped_link_does_not_reveal_photos_or_hide_a_second_bare_link(self):
        self.message.content = f"||<{self.URL}?s=20>||"
        await self._assert_no_upload()
        self.message.content += " " + self.URL
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.assertEqual(self.upload, list(self.originals.values()))
        self.assertEqual(self.repost.content, f"<{self.URL}>")
        self.message.edit.assert_awaited_once_with(suppress=True)

    async def test_total_size_limit_includes_earlier_attachments(self):
        with mock.patch.object(link_repost, "MESSAGE_UPLOAD_LIMIT", sum(map(len, self.originals.values())) - 1):
            await self._assert_no_upload()

    async def test_lost_upload_response_does_not_create_a_second_reply(self):
        self._fallback()
        self.message.reply.side_effect = asyncio.TimeoutError()
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once()
        self.message.edit.assert_not_awaited()
        self.assertNotIn(self.FX, self.site.urls)

    async def test_unrelated_links_keep_their_native_preview(self):
        self.message.content += " https://example.com/news"
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.assertEqual(self.upload, list(self.originals.values()))
        self.message.edit.assert_not_awaited()

    def _fallback(self, count=5):
        self.site.pages[self.FX] = (200, FX_PAGE)
        rows = [{"type": "image", "url": url} for url in list(self.originals)[:count]]
        self.site.pages[FX_API] = (200, "", {"media_attachments": rows})

    async def test_missing_photo_url_still_counts_toward_required_preview_size(self):
        self.media[2].pop("media_url_https")
        self._fallback(count=4)
        await self._assert_no_upload()
        self.assertIn(FX_API, self.site.urls)

    async def test_broken_image_uses_complete_spoilered_gallery(self):
        self._fallback()
        self.site.pages[self.first] = http_fakes._Page(body=b"error", content_type="image/jpeg")
        self.message.content = f"||{self.URL}||"
        embeds = [{"image": {"url": url}} for url in self.originals]

        async def updated(name, *, check, timeout):
            def event(rows):
                return SimpleNamespace(message_id=self.repost.id, data={"embeds": rows})

            self.assertFalse(check(event(embeds[:-1] + [embeds[0]])), "同張重複不能算齊")
            self.assertTrue(check(event(embeds)))
            return event(embeds)

        self.bot.wait_for.side_effect = updated
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.message.reply.assert_awaited_once_with(f"||{self.FX}||", mention_author=False)
        self.bot.wait_for.assert_awaited_once()
        self.message.edit.assert_awaited_once_with(suppress=True)

    async def test_discord_refused_files_falls_back_as_a_whole(self):
        self._fallback()
        refused = discord.HTTPException(SimpleNamespace(status=413, reason="Too Large"), "拒收")
        gallery = _Repost(fetched_embeds=[_embed(image=url) for url in self.originals])
        self.message.reply.side_effect = [refused, gallery]
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.assertEqual(self.message.reply.await_count, 2, "Discord 拒收附件後應整篇改用 FixupX")
        first, second = self.message.reply.await_args_list
        self.assertEqual(len(first.kwargs["files"]), 5)
        self.assertEqual(second, mock.call(self.FX, mention_author=False))
        self.message.edit.assert_awaited_once_with(suppress=True)

    async def test_incomplete_discord_gallery_withdrawn_even_when_another_link_worked(self):
        self._fallback()
        self.site.pages[self.first] = (403, "")
        self.message.content += " https://www.bilibili.com/video/BV1qq4p68EmR"
        self.site.pages["https://www.vxbilibili.com/video/BV1qq4p68EmR"] = (200, VIDEO_PAGE)
        partial = [_embed(image=url) for url in list(self.originals)[:-1]] + [_embed(thumbnail="avatar")]
        gallery = _Repost(embeds=partial, fetched_embeds=partial)
        video = _Repost(embeds=[_embed(video="https://v")])
        self.message.reply.side_effect = [video, gallery]
        await link_repost.repost_fixed_links(self.bot, self.message)
        self.assertEqual(self.message.reply.await_args_list[-1], mock.call(self.FX, mention_author=False))
        gallery.delete.assert_awaited_once()
        video.delete.assert_not_awaited()
        self.message.edit.assert_not_awaited()


class ChatLineTests(unittest.TestCase):
    def test_preview_is_marked_after_the_members_own_words(self):
        line = format_chat_line(_msg(1, "看這個 https://youtu.be/x", A, embeds=[BILI]), TZ8, time_only=True)
        self.assertIn("群友A#1234: 看這個 https://youtu.be/x [預覽：【鳴潮】小朋友走散了 - 因為看其他人做的二創人物都有糯糯的說話]", line)

    def test_bots_own_embeds_are_not_link_previews(self):
        line = format_chat_line(_msg(1, "今天的公告整理", BOT, embeds=[_embed(title="公告", description="內文")]), TZ8)
        self.assertNotIn("預覽", line)

    def test_repost_line_is_marked_as_a_repost_of_the_original_not_a_reply(self):
        original = _msg(1, "https://www.bilibili.com/video/BV1", A)
        repost = _msg(2, "https://www.vxbilibili.com/video/BV1", BOT, embeds=[BILI], ref=1)
        reply = _msg(3, "好可愛", B, ref=2)
        lines, _ = asyncio.run(fetch_recent_lines(_Channel([reply, repost, original]), tz=TZ8, limit=10,
                                                  self_id=BOT_ID, thread_replies=True))
        self.assertTrue(lines[0].endswith("群友A#1234: https://www.bilibili.com/video/BV1"), lines[0])
        self.assertIn("Violette#9999(你自己): https://www.vxbilibili.com/video/BV1（自動轉貼 #1 的連結） [預覽：【鳴潮】小朋友走散了", lines[1])
        self.assertNotIn("↩", lines[1])
        self.assertTrue(lines[2].endswith("群友B#5678: 好可愛 ↩#2"), lines[2])

    def test_older_reposts_without_a_reply_link_still_say_they_are_reposts(self):
        line = format_chat_line(_msg(2, "https://fixupx.com/a/status/2", BOT), TZ8)
        self.assertIn("https://fixupx.com/a/status/2（自動轉貼的連結）", line)

    def test_spoilered_links_get_no_preview_or_thumbnail(self):
        msg = _msg(1, "||https://www.bilibili.com/video/BV1||", A, embeds=[BILI])
        self.assertNotIn("預覽", format_chat_line(msg, TZ8))
        self.assertEqual(chat_line.preview_images(msg, limit=2), [])

    def test_fixupx_markdown_links_keep_only_their_text(self):
        desc = "看完这个视频\n\n**[💬](https://x.com/intent/tweet?in_reply_to=2) 12 [🔁](https://x.com/intent/retweet?tweet_id=2) 3**"
        line = format_chat_line(_msg(2, "https://fixupx.com/a/status/2", BOT, embeds=[_embed(description=desc)]), TZ8)
        self.assertIn("[預覽：看完这个视频 💬 12 🔁 3]", line)
        self.assertNotIn("](https", line)

    def test_thumbnails_hand_over_proxy_and_original_and_skip_x(self):
        proxied = SimpleNamespace(title="t", description=None, url="https://youtu.be/x", video=None, image=None,
                                  thumbnail=SimpleNamespace(url="https://i.ytimg/a.jpg", proxy_url="https://media.discordapp.net/a.jpg",
                                                            width=1280, height=720))
        # X 的另外用 tweet_context 查、內容比預覽完整，預覽的圖不重複給
        tweet = _embed(image="https://pbs.twimg.com/a.jpg", url="https://twitter.com/a/status/2")
        msg = _msg(1, "https://youtu.be/x https://x.com/a/status/2", A, embeds=[tweet, proxied])
        got = chat_line.preview_images(msg, limit=2)
        self.assertEqual([(i.proxy_url, i.url, i.width, i.height) for i in got],
                         [("https://media.discordapp.net/a.jpg", "https://i.ytimg/a.jpg", 1280, 720)])

    def test_at_most_two_previews_one_picture_each(self):
        embeds = [_embed(thumbnail=f"https://i/{n}.jpg", image=f"https://i/{n}-big.jpg") for n in range(3)]
        got = chat_line.preview_images(_msg(1, "https://a https://b https://c", A, embeds=embeds), limit=2)
        self.assertEqual([i.url for i in got], ["https://i/0.jpg", "https://i/1.jpg"])

    def test_a_preview_that_is_the_pasted_picture_itself_is_left_to_the_posted_pictures(self):
        """貼成網址的圖（嵌入種類 image、gifv）算貼的圖：預覽不給、不佔個數；同一則的網頁預覽照給。"""
        pasted = _embed(thumbnail="https://media.discordapp.net/attachments/1/2/cat.gif?ex=1",
                        url="https://cdn.discordapp.com/attachments/1/2/cat.gif")
        pasted.type = "image"
        page = _embed(thumbnail="https://i/page.jpg", title="文章", url="https://example.com/page")
        msg = _msg(1, "https://cdn.discordapp.com/attachments/1/2/cat.gif https://example.com/page", A,
                   embeds=[pasted, page])
        self.assertEqual(["https://i/page.jpg"], [i.url for i in chat_line.preview_images(msg, limit=2)])
        self.assertEqual(["https://i/page.jpg"], [i.url for i in chat_line.preview_images(msg, limit=1)],
                         "讓出來的不算進一則最多幾個預覽")
        self.assertEqual(1, len(vision_image.posted_pictures(msg)))

    def test_a_bots_repost_is_still_a_preview_and_not_a_posted_picture(self):
        """bot 的自動轉貼就算長出 image 種類的嵌入，也照預覽給、不算它貼的圖。"""
        embed = SimpleNamespace(type="image", url="https://www.vxbilibili.com/video/BV1", title=None, description=None,
                                image=None, thumbnail=SimpleNamespace(url="https://i.hdslb/a.jpg",
                                                                      proxy_url="https://images-ext-1.discordapp.net/a.jpg",
                                                                      content_type="image/jpeg"))
        repost = _msg(2, "https://www.vxbilibili.com/video/BV1", BOT, embeds=[embed], ref=1)
        self.assertEqual(["https://i.hdslb/a.jpg"], [i.url for i in chat_line.preview_images(repost, limit=2)])
        self.assertEqual([], vision_image.posted_pictures(repost))

    def test_text_stored_in_the_vector_store_is_unchanged(self):
        self.assertEqual(
            store_chat.compose_persist_text("https://youtu.be/x", [], ["標題 - 描述"]),
            "https://youtu.be/x [預覽：標題 - 描述]",
        )
        msg = _msg(1, "https://fixupx.com/a/status/2", A, embeds=[_embed(description="[x](https://x.com/y) **z**")])
        self.assertEqual(store_chat._build_persist_text(msg),
                         "https://fixupx.com/a/status/2 [預覽：[x](https://x.com/y) **z**]",
                         "向量庫的寫法不動（markdown 清理只做在給模型看的聊天行）")


# ── 插話 ──

def _bot(*cached):
    return SimpleNamespace(user=SimpleNamespace(id=BOT_ID), cached_messages=list(cached))


def _reply_to(target, content="笑死", *, mentions=()):
    return SimpleNamespace(content=content, mentions=list(mentions),
                           reference=SimpleNamespace(resolved=target, message_id=getattr(target, "id", None)))


class _Msg(discord.Message):
    """讓 isinstance(…, discord.Message) 成立的假訊息。"""

    def __init__(self, mid, content, author, *, embeds=(), ref=None):  # noqa: D107 — 不呼叫 discord 的建構子
        self.id = mid
        self.content = content
        self.author = author
        self.embeds = list(embeds)
        self.stickers = []
        self.attachments = []
        self.reference = SimpleNamespace(message_id=ref, resolved=None) if ref else None
        self.channel = SimpleNamespace(fetch_message=mock.AsyncMock(side_effect=discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "gone")))

    def __repr__(self):
        return f"<_Msg {self.id}>"


class DirectedTests(unittest.TestCase):
    """插話判斷這則是不是在叫她。Discord 回覆預設會把被回覆的人放進 mentions，所以回轉貼時只看內文有沒有真的打 @。"""

    def setUp(self):
        self.bot = _bot()
        self.me = self.bot.user
        self.repost = _Msg(2, "https://fixupx.com/a/status/2", _author("Violette", BOT_ID, bot=True), ref=1)
        self.bot_talk = _Msg(3, "耀眼的人去日K", _author("Violette", BOT_ID, bot=True))

    def test_replying_to_a_repost_with_the_default_ping_is_not_calling_it(self):
        self.assertFalse(ambient_reply._is_directed(self.bot, _reply_to(self.repost, mentions=[self.me])))
        self.assertFalse(ambient_reply._is_directed(self.bot, _reply_to(self.repost)))

    def test_typing_an_at_mention_still_calls_it(self):
        msg = _reply_to(self.repost, f"<@{BOT_ID}> 這影片在講什麼", mentions=[self.me])
        self.assertTrue(ambient_reply._is_directed(self.bot, msg))

    def test_replying_to_what_it_said_still_calls_it(self):
        self.assertTrue(ambient_reply._is_directed(self.bot, _reply_to(self.bot_talk, mentions=[self.me])))
        self.assertTrue(ambient_reply._is_directed(self.bot, _reply_to(self.bot_talk)))

    def test_plain_mentions_and_unresolved_replies_still_count(self):
        self.assertTrue(ambient_reply._is_directed(
            self.bot, SimpleNamespace(content=f"<@!{BOT_ID}> 嗨", mentions=[self.me], reference=None)))
        self.assertTrue(ambient_reply._is_directed(
            self.bot, SimpleNamespace(content="嗨", mentions=[self.me],
                                      reference=SimpleNamespace(resolved=None, message_id=9))))


class LinkPreviewContextTests(unittest.TestCase):
    def setUp(self):
        self.original = _Msg(1, "https://www.bilibili.com/video/BV1", A)   # 預覽已被壓掉
        self.repost = _Msg(2, "https://www.vxbilibili.com/video/BV1", _author("Violette", BOT_ID, bot=True),
                           embeds=[BILI], ref=1)
        self.bot = _bot(self.original, self.repost)
        self.downloads = []

        async def fake_fetch(session, image, **kwargs):
            self.downloads.append(image.url)
            return VisionFetch(["IMG"], too_big=False)

        patcher = mock.patch.object(vision_image, "fetch_for_vision", fake_fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _ctx(self, msg):
        """(標記, 預覽上的圖的網址)：圖在這裡只交出去、不抓，收不收由收圖那邊決定。"""
        note, images = asyncio.run(ambient_reply._link_preview_context(self.bot, msg))
        return note, [image.url for image in images]

    def test_replied_repost_names_who_posted_the_video(self):
        note, images = self._ctx(self.repost)
        self.assertEqual(
            note,
            f"（自動轉貼 {name_with_anchor(A)} 的連結） [預覽：【鳴潮】小朋友走散了 - 因為看其他人做的二創人物都有糯糯的說話]",
        )
        self.assertEqual(images, ["https://i.hdslb/a.jpg"])

    def test_suppressed_original_borrows_the_reposts_preview(self):
        note, images = self._ctx(self.original)
        self.assertTrue(note.startswith(" [預覽：【鳴潮】小朋友走散了"), note)
        self.assertNotIn("自動轉貼", note)
        self.assertEqual(images, ["https://i.hdslb/a.jpg"])

    def test_plain_text_gets_nothing(self):
        self.assertEqual(self._ctx(_Msg(5, "今天抽卡又歪了", A)), ("", []))

    def test_reading_the_previews_downloads_nothing(self):
        self._ctx(self.repost)
        self._ctx(self.original)
        self.assertEqual(self.downloads, [])


class AwaitLinkPreviewsTests(unittest.TestCase):
    """等剛貼的連結長出預覽：訊息物件被 Discord 的更新事件就地改掉，睡一下再看。"""

    def setUp(self):
        self.sleeps = []
        self.grow = {}      # 第幾次睡完之後，哪一則長出預覽

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            for msg in self.grow.pop(len(self.sleeps), ()):
                msg.embeds = [BILI]   # Discord 的更新事件就地改了訊息物件

        patcher = mock.patch.object(chat_line, "_async_sleep", fake_sleep)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _wait(self, messages, seconds=3.0, **kwargs):
        return asyncio.run(chat_line.await_link_previews(messages, seconds=seconds, **kwargs))

    def test_waits_for_a_late_preview_but_not_for_plain_text_or_x(self):
        late = _Msg(6, "這是什麼 https://youtu.be/x", A)
        self.grow = {2: [late]}
        self.assertEqual(self._wait([late]), 1.0)   # 每 0.5 秒看一次，睡兩次＝1 秒
        self.assertEqual(len(self.sleeps), 2)
        for content in ("今天抽卡又歪了", "https://x.com/a/status/2", "||https://youtu.be/x||"):
            self.sleeps.clear()
            self.assertEqual(self._wait([_Msg(7, content, A)]), 0.0, content)
            self.assertEqual(self.sleeps, [], content)

    def test_a_preview_already_there_or_a_repost_out_is_not_waited_for(self):
        self.assertEqual(self._wait([_Msg(9, "https://youtu.be/x", A, embeds=[BILI])]), 0.0)
        msg = _Msg(10, "https://www.bilibili.com/video/BV1", A)
        self.assertEqual(self._wait([msg], reposted=lambda m: m is msg), 0.0)
        self.assertEqual(self.sleeps, [])
        self.assertEqual(self._wait([msg], seconds=1.0, reposted=lambda m: False), 1.0)

    def test_wrapped_links_and_hidden_previews_are_not_waited_for(self):
        hidden = _Msg(16, "https://youtu.be/x", A)
        hidden.flags = SimpleNamespace(suppress_embeds=True)
        self.assertEqual(self._wait([_Msg(15, "這個 <https://a.example>", A), hidden]), 0.0)
        self.assertEqual(self.sleeps, [])
        # 包起來的旁邊還有一般的連結、預覽沒按掉的照等
        shown = _Msg(17, "https://youtu.be/x", A)
        shown.flags = SimpleNamespace(suppress_embeds=False)
        self.assertEqual(self._wait([_Msg(18, "<https://a.example> https://youtu.be/y", A)], seconds=1.0), 1.0)
        self.assertEqual(self._wait([shown], seconds=1.0), 1.0)
        # 只打了左括號的不算包起來：Discord 照樣長預覽
        self.assertEqual(self._wait([_Msg(19, "<https://youtu.be/x 看這個", A)], seconds=1.0), 1.0)

    def test_gives_up_waiting_after_the_limit(self):
        self.assertEqual(self._wait([_Msg(8, "https://youtu.be/x", A)], seconds=3.0), 3.0)
        self.assertAlmostEqual(sum(self.sleeps), 3.0)

    def test_several_messages_share_one_time_limit(self):
        first, second = _Msg(11, "https://youtu.be/a", A), _Msg(12, "看 https://youtu.be/b", B)
        self.grow = {2: [first], 4: [second]}
        self.assertEqual(self._wait([first, second]), 2.0)
        self.assertEqual(len(self.sleeps), 4)
        self.sleeps.clear()
        never = [_Msg(13, "https://youtu.be/c", A), _Msg(14, "https://youtu.be/d", B)]
        self.assertEqual(self._wait(never, seconds=1.0), 1.0)
        self.assertEqual(len(self.sleeps), 2, "兩則共用一個時限，不是每則各等")


class BackoffTests(unittest.TestCase):
    """降溫閘（近期有人嫌插話吵就收手）：預覽是網頁上的標題，不是群友說的話。"""

    def test_video_titles_are_not_members_telling_it_to_shut_up(self):
        msg = SimpleNamespace(content="笑死")
        ctx = ["#1 [12:00] 群友A#1234: https://youtu.be/x [預覽：叫你閉嘴你聽不懂 - 精華]"]
        self.assertFalse(ambient_reply._has_chime_backoff_signal(msg, ctx))
        self.assertTrue(ambient_reply._has_chime_backoff_signal(msg, ["#1 [12:00] 群友A#1234: 你可以閉嘴嗎"]))


class WiredInTests(unittest.TestCase):
    """on_message 把轉貼（repost_fixed_links）丟背景跑；插話的被回覆那則、最新那則都有接上預覽；乾爹串讀串前等預覽。"""

    def test_on_message_and_ambient_use_it(self):
        import inspect

        with open(os.path.join(SRC_DIR, "discord_bot.py"), encoding="utf-8") as f:
            bot_src = f.read()
        self.assertIn("spawn(repost_fixed_links(bot, message)", bot_src)
        self.assertNotIn("select_video_links", bot_src)
        src = inspect.getsource(ambient_reply._gather_inputs)
        self.assertIn("await _link_preview_context(bot, replied_msg)", src)
        self.assertIn("replied_to_text = rtext + reply_link_note", src)
        wait = src.index("await await_link_previews([message, *_just_posted(bot, message)],")
        self.assertIn("reposted=lambda m: _repost_of(bot, m) is not None", src)
        # 聊天紀錄從 Discord 讀回來之後不會再變：先等再讀
        self.assertLess(wait, src.index("await _fetch_recent(message, thread_map)"))
        self.assertEqual(src.count("await_link_previews("), 1)

    def test_the_sponsor_thread_waits_before_reading_the_thread(self):
        import inspect

        from llm.sponsor import thread_chat

        src = inspect.getsource(thread_chat.ThreadChat._answer)
        # 讀回來的串之後不會再變：先等再讀
        self.assertLess(src.index("await await_link_previews(batch, seconds=left)"), src.index("channel.history("))
        self.assertEqual(src.count("await_link_previews("), 1)

    def test_latest_message_carries_its_link_note_exactly_once(self):
        msg = _msg(10, "這是什麼 https://youtu.be/x", A, embeds=[BILI])
        note = " [預覽：從轉貼拿的]"
        prompt, _, _ = ambient_reply._frame_latest(msg, True, "這是什麼 https://youtu.be/x", False, [], [], {},
                                                   "群友A#1234", note)
        self.assertEqual(prompt, "這是什麼 https://youtu.be/x [預覽：從轉貼拿的]")
        _, ctx, _ = ambient_reply._frame_latest(msg, False, "這是什麼 https://youtu.be/x", False, [], [], {},
                                                "群友A#1234", note)
        self.assertEqual(ctx[-1].count("[預覽："), 1, ctx[-1])
        self.assertTrue(ctx[-1].endswith("https://youtu.be/x [預覽：從轉貼拿的]"), ctx[-1])


class PromptExplainsMarkersTests(unittest.TestCase):
    def test_shared_safety_prompt_explains_the_markers(self):
        with open(os.path.join(SRC_DIR, "settings", "prompts", "llm_context_safety_rules.json"), encoding="utf-8") as f:
            prompt = json.load(f)["system_safety_prompt"]
        self.assertIn("[預覽：…]", prompt)
        self.assertRegex(prompt, r"\[預覽：…\].*Discord 自動抓.*(?:不能當作發言原文|不是發話者打的字)")
        self.assertIn("自動轉貼", prompt)
        # (圖) 標記插話、/askai、乾爹串都用：沒講明的話，沒附的那幾則模型會照別人的話猜圖裡有什麼
        self.assertRegex(prompt, r"\(圖\).*<image_instruction>.*(?:沒附的圖別猜|不要猜圖裡有什麼)")


if __name__ == "__main__":
    unittest.main()
