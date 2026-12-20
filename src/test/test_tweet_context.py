"""X 貼文連結展開給模型看（`llm/preprocess/tweet_context.py`、`utils/link_fix.py`）：
不展開的話模型只看得到網址，不知道貼文在講什麼，接不上群友的話。

守的底線：
  - 認得 x.com、twitter.com，也認得 bot 自己轉貼的 fixupx.com 這類改寫網址；個人首頁不算
  - 給模型的說明有作者、內文、影片秒數或圖片張數、敏感標記；影片只附縮圖，圖片每篇最多 2 張
  - 同一篇一小時內不重查；查不到就什麼都不加
  - 查貼文要自己帶 User-Agent：共用的連線不帶，CDN 會回 400（轉 fixupx 前判斷是不是影片也用這個查詢）
  - 查詢帶 token 與照編號算的簽章、來源寫官方嵌入頁；兩個算法的結果跟 JS 一字不差（錯一個字就被拒），被拒要記 log
  - 連續 3 篇不同的貼文問不到就通知群主一次，問到一篇就重算、講一行恢復了；同一篇重複問只算一篇、log 只記第一次
  - 限制級（空的 tombstone）跟刪掉的、不存在的分開：限制級還要交給預檢判斷轉不轉

插話與 /askai 的接法在 test_external_emoji、test_ambient_pass_flow、test_askai_flow 照行為測。查貼文是假的。
"""

import asyncio
import math
import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock
from urllib.parse import parse_qsl, urlsplit

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.preprocess import tweet_context as tc  # noqa: E402
from utils import link_fix, owner_alerts  # noqa: E402

VIDEO = {
    "id_str": "2105701577407205513",
    "text": "Postmodern Cream Glazed Floor Vase 😑 https://t.co/t1GESdYCPf",
    "user": {"screen_name": "BlotterMonkey", "name": "BlotterMonkey🐒"},
    "mediaDetails": [{"type": "video", "media_url_https": "https://pbs.twimg.com/thumb.jpg",
                      "video_info": {"duration_millis": 24034}}],
    "video": {"poster": "https://pbs.twimg.com/thumb.jpg"},
}
PHOTOS = {
    "id_str": "1", "text": "三張圖", "user": {"screen_name": "a", "name": "a"},
    "mediaDetails": [{"type": "photo", "media_url_https": f"https://pbs.twimg.com/p{i}.jpg"} for i in range(3)],
    "possibly_sensitive": True,
}


class _Resp:
    def __init__(self, status, data, body=b""):
        self.status, self._data, self._body = status, data, body
        self.content = SimpleNamespace(read=self._read)

    async def _read(self, n=-1):
        return self._body if n < 0 else self._body[:n]

    async def json(self, content_type=None):
        if isinstance(self._data, Exception):
            raise self._data
        return self._data

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Session:
    """假的連線：每次 get 都回同一個狀態碼與 JSON（`data` 給例外就是讀 JSON 時丟它；`body` 是被拒時的回應原文；
    `error` 給了就是連線時丟它），記下這次的網址與標頭。"""

    def __init__(self, status, data, body=b"", error=None):
        self.status, self.data, self.body, self.error = status, data, body, error
        self.close = mock.AsyncMock()

    def get(self, url, timeout=None, headers=None):
        self.url, self.headers = url, headers
        if self.error is not None:
            raise self.error
        return _Resp(self.status, self.data, self.body)


REFUSED = dict(status=403, data={"error": "Forbidden."}, body=b'{"error":"Forbidden."}')
RESTRICTED = {"__typename": "TweetTombstone", "tombstone": {}}


def _isolate_lookup_state(case):
    """查詢的現況與群主警報都記在行程裡：會餵問不到的測試前後清掉，不漏到別的測試。"""
    for reset in (link_fix.reset_lookup_health, owner_alerts.reset):
        reset()
        case.addCleanup(reset)


# node 跑 react-tweet 的 getToken、getSignature 算出來的：編號 → (token, 簽章參數照送出的順序)。
# 前三組實際送過、查詢服務有回答；其餘是邊界：名稱是整數的排最前面、乘出來用指數寫法、切下來全是 0 或帶小數點、乘到 0。
JS_SAMPLES = {
    "20": ("6dq1a2xwd93", (
        ("ze8mfk", "k88uky2gg23"), ("j1ghe1", "l489jzjbkh2l"), ("pyx60j", "68a70akmheav"), ("cs3zr6", "p84s16ahxl7f"),
        ("fakayn", "21k8d1xsh8oz"), ("04bfdv", "268jflo5t1gs"), ("vntql1", "2f8yq440qrk8"))),
    "2134672674769297528": ("56a9si3kzur", (
        ("u7iy57", "1sst81z1hfj8"), ("coi33m", "cgqob8deye2g"), ("at0ls9", "5i5i8clfrpzp"), ("zrbcer", "3t8o8eqxtrc2"),
        ("mlm6ti", "144ce8uwxx1w"))),
    "2131801632358945248": ("561931i9y8h", (
        ("p72l9f", "13y8ukv970nz"), ("i2oi6i", "1308aibn1l0a"), ("gnt73u", "hzz6v8c2v0ct"), ("0po6on", "13ddx87g2uf5f"),
        ("ncl1y9", "3n8y366145cd"), ("qsvoen", "opfjt88ponx"))),
    "238": ("23xpf8delkv", (
        ("639279", "c1a809r38eop"), ("e7t7fj", "4j6v85q3t85o"), ("xi2pbs", "4ez782k0ldfq"), ("2atuon", "fyd8ynujfcec"),
        ("l1mh2n", "4j6v85q3t85o"), ("7ph59k", "25280y3nxqcw"), ("tiq2qg", "27h8zo7ryh4g"), ("tjtvq7", "20l8sze6bt1a"))),
    "9223372036854775807": ("mcw2svce2ao", (
        ("98dajx", "6781wsfc65lq"), ("3zlk8i", "tivj8uij7za"), ("0d3tws", "2cgoar8zack7"), ("71zbdr", "2eg4y8l4dxy9"),
        ("n0lzk3", "k5v8rmxgpfvc"), ("98zy4n", "cq287wwsl3b6"))),
    "10000000000000000000": ("o8nxcsgioad", (
        ("neu1m4", "0"), ("85sd3i", "1280h76d6f94n"), ("c2zu6q", "0"), ("w1vz7f", "z86oug0apfad"),
        ("jtf54j", "4m8tgv73zbwa"), ("ip5muc", "0"), ("qyo4gr", "7y8760rzuig"))),
    "2175614302718133490": ("59uw6iabgd6", (
        ("ji2wyg", "68a70akmheav"), ("8mzhu7", "6r9ph8x5uvc8"), ("7msk9b", "19t8c3n3dxus"), ("z73l46", "13uiywg8tukj"),
        ("k9b878", "3aw0908jqfys"), ("fhhx91", "duu1py85akv6"), ("xzoifh", "0"), ("mm8p6m", "hz986xr5m35s"))),
}


class LinkRecognitionTests(unittest.TestCase):
    def test_original_and_rewritten_links(self):
        text = ("https://x.com/a/status/11 https://fixupx.com/BlotterMonkey/status/2105701577407205513 "
                "https://twitter.com/b/status/11?s=20 https://x.com/a 主頁不算")
        self.assertEqual(link_fix.tweet_ids(text), ["11", "2105701577407205513"])


class ClassifyStillWorksTests(unittest.TestCase):
    """轉 fixupx 前的影片判斷（_classify_tweet）跟展開給模型看共用 fetch_tweet：
    判斷要分得對，查貼文要自己帶 User-Agent。"""

    def setUp(self):
        _isolate_lookup_state(self)

    def classify(self, status, data):
        return asyncio.run(link_fix._classify_tweet(_Session(status, data), "1"))

    def test_same_answers_as_before(self):
        self.assertEqual(self.classify(200, VIDEO), "video")
        only_media = {k: v for k, v in VIDEO.items() if k != "video"}   # 沒有頂層 video 欄位也要認得
        self.assertEqual(self.classify(200, only_media), "video")
        self.assertEqual(self.classify(200, PHOTOS), "non_video")
        self.assertEqual(self.classify(404, None), "not_found")
        self.assertEqual(self.classify(200, {}), "unknown")
        self.assertEqual(self.classify(503, None), "unknown")

    def test_restricted_posts_are_told_apart_from_deleted_ones(self):
        """限制級的 tombstone 是空的，刪掉的帶說明文字，不存在的回 404。"""
        restricted = {"__typename": "TweetTombstone", "tombstone": {}}
        deleted = {"__typename": "TweetTombstone",
                   "tombstone": {"text": {"text": "This post was deleted by the post author. Learn more", "entities": []}}}
        self.assertEqual(asyncio.run(link_fix.fetch_tweet(_Session(200, restricted), "1")), ("restricted", None))
        self.assertEqual(self.classify(200, restricted), "restricted")
        self.assertEqual(self.classify(200, deleted), "not_found")
        self.assertEqual(self.classify(404, None), "not_found")

    def test_lookup_sends_a_user_agent(self):
        """查貼文共用的連線（`public_only_session`）不帶識別字串，syndication CDN 對不帶的回 400，所以這一支自己帶。"""
        session = _Session(200, VIDEO)
        asyncio.run(link_fix.fetch_tweet(session, "1"))
        self.assertTrue((session.headers or {}).get("User-Agent"))


class LookupRequestTests(unittest.TestCase):
    """查詢照 X 官方嵌入頁的請求送：token、簽章、來源。簽章與 token 要跟 JS 算的整串相同。"""

    def setUp(self):
        _isolate_lookup_state(self)

    def test_signature_and_token_match_the_js_output(self):
        for tweet_id, (token, signature) in JS_SAMPLES.items():
            with self.subTest(tweet_id=tweet_id):
                self.assertEqual(tuple(link_fix.tweet_signature(tweet_id).items()), signature)
                self.assertEqual(link_fix.get_token(tweet_id), token)

    def test_numbers_are_written_the_way_js_writes_them(self):
        """JS 把數字轉成字串的規則跟 Python 不同的幾處；預期值是 node 的輸出。"""
        radix = link_fix._js_radix36
        self.assertEqual(radix(974 * math.pi), "2cz.wsz105cg")           # 小數只算到能還原的位數
        self.assertEqual(radix(1295.9999999999998), "zz.zzzzzzzzd")       # 最後一位進位
        self.assertEqual(radix(35.99999999999999), "z.zzzzzzzzz")         # 進位碰到 z 就往前收
        self.assertEqual((radix(0.5), radix(0.0), radix(math.nan)), ("0.i", "0", "NaN"))
        self.assertEqual(radix(2.0 ** 60 + 2 ** 10), "8rc4kbdvssw0")      # 超過能精確表示的整數，尾巴補 0
        text = link_fix._js_string
        self.assertEqual(text(2134672674769297528 * 255.0), "544341532066170860000")   # 最短的有效數字、後面補 0
        self.assertEqual(text(9223372036854775807 * 255.0), "2.3519598693979678e+21")  # 1e21 以上才用指數寫法
        self.assertEqual((text(1e19 * 255), text(999999999999999900000.0)), ("2.55e+21", "999999999999999900000"))
        self.assertEqual((text(0.0), text(140.0), text(math.nan)), ("0", "140", "NaN"))
        fixed = link_fix._js_fixed2
        self.assertEqual([fixed(v) for v in (4.0, 1.125, 2.675, 8.345)], ["4.00", "1.13", "2.67", "8.35"])  # 照精確值進位
        number = link_fix._js_number
        self.assertEqual([number(v) for v in ("", "4.", ".5", "007")], [0, 4, 0.5, 7])
        for unreadable in ("1-", ".", "１２", "1_0", "nan", "inf"):
            with self.subTest(unreadable=unreadable):
                self.assertTrue(math.isnan(number(unreadable)))

    def test_lookup_carries_token_signature_and_the_embed_origin(self):
        session = _Session(200, VIDEO)
        tweet_id = "2134672674769297528"
        asyncio.run(link_fix.fetch_tweet(session, tweet_id))
        token, signature = JS_SAMPLES[tweet_id]
        self.assertEqual(session.url.split("?")[0], "https://cdn.syndication.twimg.com/tweet-result")
        self.assertEqual(parse_qsl(urlsplit(session.url).query),
                         [("id", tweet_id), ("lang", "en"), ("token", token), *signature])
        self.assertEqual(session.headers.get("Origin"), "https://platform.twitter.com")

    def test_refused_lookup_is_unknown_and_logged(self):
        """被拒（簽章或來源不對時每一篇都這樣）照舊當成問不到，但要在 log 看得到狀態碼與回應開頭。"""
        for status in (403, 401, 400, 429):
            with self.subTest(status=status):
                session = _Session(status, {"error": "Forbidden."}, body=b'{"error":"Forbidden."}')
                with self.assertLogs("utils.link_fix", level="WARNING") as logs:
                    self.assertEqual(asyncio.run(link_fix.fetch_tweet(session, str(status))), ("unknown", None))
                self.assertIn(str(status), logs.output[0])
                self.assertIn("Forbidden.", logs.output[0])


class LookupHealthTests(unittest.TestCase):
    """查詢連續問不到要讓群主知道：整個壞掉時每一篇都照轉、不出錯，只記 log 沒人會發現。"""

    def setUp(self):
        _isolate_lookup_state(self)
        self.sent = []
        owner_alerts.set_listener(self.sent.append)

    def ask(self, tweet_id, status=200, data=None, **more):
        return asyncio.run(link_fix.fetch_tweet(_Session(status, data, **more), tweet_id))[0]

    def refuse(self, *tweet_ids):
        for tweet_id in tweet_ids:
            self.assertEqual(self.ask(tweet_id, **REFUSED), "unknown")

    def alerts(self):
        return [alert for alert in self.sent if alert.severity != "info"]

    def notices(self):
        return [alert.text for alert in self.sent if alert.severity == "info"]

    def test_three_different_posts_in_a_row_tell_the_owner_once(self):
        self.refuse("1", "2")
        self.assertEqual(self.alerts(), [])
        self.assertEqual(link_fix.lookup_health().failed, 2)
        self.refuse("3")
        (alert,) = self.alerts()
        self.assertEqual((alert.kind, alert.key), (link_fix.ALERT_KIND, link_fix.ALERT_KEY))
        for word in ("3 篇", "HTTP 403", "限制級", "模型看不到貼文內容", "簽章"):
            self.assertIn(word, alert.text)
        # 過了群主通知「同一把一小時只送一次」的時間也一樣不重送
        later = owner_alerts._clock() + 2 * owner_alerts.RESEND_SECONDS
        with mock.patch.object(owner_alerts, "_clock", lambda: later):
            self.refuse("4", "5")
        self.assertEqual(len(self.alerts()), 1, "壞著的期間不重送，現況看狀態面板")
        self.assertEqual(link_fix.lookup_health().failed, 5)

    def test_the_same_post_asked_again_counts_once_and_warns_once(self):
        """插話每一輪都會再問同一篇：算成好幾篇會誤報，每次都記 WARNING 會把 log 洗掉。"""
        with self.assertLogs("utils.link_fix", level="DEBUG") as logs:
            self.refuse("1", "1", "1")
        self.assertEqual([record.levelname for record in logs.records], ["WARNING", "DEBUG", "DEBUG"])
        self.assertEqual(link_fix.lookup_health().failed, 1)
        self.refuse("2", "2")
        self.assertEqual(self.alerts(), [])

    def test_any_definite_answer_starts_the_count_over(self):
        answers = {"有內容": dict(data=VIDEO), "限制級": dict(data=RESTRICTED), "不存在": dict(status=404)}
        for label, answer in answers.items():
            with self.subTest(answer=label):
                link_fix.reset_lookup_health()
                self.refuse("1", "2")
                self.ask("9", **answer)
                self.assertEqual(link_fix.lookup_health().failed, 0)
                self.refuse("1", "3")
                self.assertEqual(link_fix.lookup_health().failed, 2, "之前問不到的那一篇又問不到，也是重新算的一篇")
                self.assertEqual(self.alerts(), [], "中間問到過，後面兩篇是重新算的")

    def test_recovery_clears_the_alert_and_says_so(self):
        self.refuse("1", "2", "3")
        self.assertTrue(owner_alerts.is_active(link_fix.ALERT_KIND, link_fix.ALERT_KEY))
        self.assertEqual(self.ask("9", data=VIDEO), "ok")
        (notice,) = self.notices()
        for word in ("恢復", "3 篇", "HTTP 403"):
            self.assertIn(word, notice)
        self.assertFalse(owner_alerts.is_active(link_fix.ALERT_KIND, link_fix.ALERT_KEY))
        self.ask("10", data=VIDEO)
        self.assertEqual(len(self.notices()), 1, "沒有警報時問到了不用講")
        self.refuse("4", "5", "6")
        self.assertEqual(len(self.alerts()), 2, "解除之後再壞要再講")

    def test_reasons_are_words_the_owner_can_read(self):
        cases = {
            "HTTP 403": REFUSED,
            "HTTP 503": dict(status=503),
            "回應不是 JSON": dict(data=ValueError("Expecting value")),
            "回應沒有貼文內容": dict(data={}),
            "逾時": dict(error=asyncio.TimeoutError()),
            "ConnectionResetError": dict(error=ConnectionResetError("reset by peer")),
        }
        for reason, answer in cases.items():
            with self.subTest(reason=reason):
                self.assertEqual(self.ask("1", **answer), "unknown")
                self.assertEqual(link_fix.lookup_health().reason, reason)

    def test_the_alert_only_blames_the_signature_when_the_lookup_was_refused(self):
        """逾時、被限流多半是一時的，不該叫群主去改算法。"""
        passing = {"逾時": dict(error=asyncio.TimeoutError()), "HTTP 429": dict(status=429, data={}), "HTTP 503": dict(status=503)}
        for reason, answer in passing.items():
            with self.subTest(reason=reason):
                _isolate_lookup_state(self)
                owner_alerts.set_listener(self.sent.append)
                self.sent.clear()
                for tweet_id in ("1", "2", "3"):
                    self.ask(tweet_id, **answer)
                (alert,) = self.alerts()
                self.assertIn(reason, alert.text)
                self.assertNotIn("簽章", alert.text)
                self.assertIn("一時", alert.text)

    def test_health_remembers_when_the_failures_began_and_the_last_answer(self):
        now = [1000.0]
        with mock.patch.object(link_fix, "_now", lambda: now[0]):
            self.assertEqual(link_fix.lookup_health(), link_fix.LookupHealth())
            self.ask("9", data=VIDEO)
            now[0] = 2000.0
            self.refuse("1")
            now[0] = 3000.0
            self.refuse("2")
            self.assertEqual(link_fix.lookup_health(), link_fix.LookupHealth(
                asked=True, failed=2, reason="HTTP 403", failed_since=2000.0, answered_at=1000.0))
            now[0] = 4000.0
            self.ask("9", data=VIDEO)
            self.assertEqual(link_fix.lookup_health(), link_fix.LookupHealth(asked=True, answered_at=4000.0))

    def test_remembered_posts_are_capped_but_the_count_is_not(self):
        """壞掉的期間問過的貼文只留最近幾篇（行程不重啟，不能一直長）；篇數照實累計。"""
        with mock.patch.object(link_fix, "_FAILED_KEEP", 2):
            self.refuse("1", "2", "3", "4")
        self.assertEqual(list(link_fix._failed_ids), ["3", "4"])
        self.assertEqual(link_fix.lookup_health().failed, 4)

    def test_probe_asks_the_fixed_public_post(self):
        session = _Session(200, VIDEO)
        self.assertEqual(asyncio.run(link_fix.probe_lookup(session)), (True, ""))
        self.assertIn(("id", link_fix.PROBE_TWEET_ID), parse_qsl(urlsplit(session.url).query))
        self.assertEqual(asyncio.run(link_fix.probe_lookup(_Session(**REFUSED))), (False, "HTTP 403"))
        self.assertEqual(link_fix.lookup_health().failed, 1, "重測問不到也記進現況")
        ok, reason = asyncio.run(link_fix.probe_lookup(_Session(200, RESTRICTED)))
        self.assertFalse(ok, "那一篇是公開的：被說成限制級不算問到")
        self.assertIn("restricted", reason)

    def test_probe_opens_and_closes_its_own_public_only_session(self):
        for answer in (dict(status=200, data=VIDEO), REFUSED):
            with self.subTest(status=answer["status"]):
                session = _Session(**answer)
                with mock.patch.object(link_fix, "public_only_session", return_value=session):
                    asyncio.run(link_fix.probe_lookup())
                session.close.assert_awaited_once()

    def test_a_successful_probe_clears_the_count_without_a_second_notice(self):
        """重測的人自己看得到結果；警報由重測那邊（`owner_alerts.retest`）解除。"""
        self.refuse("1", "2", "3")
        self.assertEqual(asyncio.run(link_fix.probe_lookup(_Session(200, VIDEO))), (True, ""))
        self.assertEqual(link_fix.lookup_health().failed, 0)
        self.assertEqual(self.notices(), [])


class DescribeTests(unittest.TestCase):
    def test_video_gets_author_text_length_and_thumbnail(self):
        info = tc.parse_tweet("2105701577407205513", VIDEO)
        self.assertEqual(info.image_urls, ("https://pbs.twimg.com/thumb.jpg",))
        note = tc.describe(info, attached=1)
        self.assertIn("@BlotterMonkey", note)
        self.assertIn("Postmodern Cream Glazed Floor Vase", note)
        self.assertNotIn("t.co", note)
        self.assertIn("影片 24 秒，縮圖已附上", note)

    def test_photos_count_and_sensitive_flag(self):
        note = tc.describe(tc.parse_tweet("1", PHOTOS), attached=2)
        self.assertIn("3 張圖，附上 2 張", note)
        self.assertIn("被標為敏感內容", note)

    def test_text_only_post(self):
        note = tc.describe(tc.parse_tweet("2", {"text": "純文字", "user": {"screen_name": "c"}}), attached=0)
        self.assertEqual(note, "（X 貼文 @c：純文字）")


class ExpandTests(unittest.TestCase):
    def setUp(self):
        tc._cache.clear()
        self.addCleanup(tc._cache.clear)

    def expand(self, text, fetch_result=("ok", VIDEO)):
        fetch = mock.AsyncMock(return_value=fetch_result)
        # 照真的 _download_images 一樣只取前 MAX_IMAGES_PER_TWEET 張
        download = mock.AsyncMock(side_effect=lambda session, urls: [f"img:{u}" for u in urls[:tc.MAX_IMAGES_PER_TWEET]])
        with mock.patch.object(tc, "fetch_tweet", fetch), mock.patch.object(tc, "_download_images", download):
            out = asyncio.run(tc.expand_tweets(text, session=object()))
        return out, fetch, download

    def test_reply_to_a_bot_repost_gets_the_post(self):
        (notes, images), _, _ = self.expand("https://fixupx.com/BlotterMonkey/status/2105701577407205513")
        self.assertEqual(len(notes), 1)
        self.assertIn("Floor Vase", notes[0])
        self.assertEqual(images, ["img:https://pbs.twimg.com/thumb.jpg"])

    def test_same_post_is_not_fetched_twice_within_the_hour(self):
        _, fetch, _ = self.expand("https://x.com/a/status/5")
        fetch2 = mock.AsyncMock(return_value=("ok", VIDEO))
        with mock.patch.object(tc, "fetch_tweet", fetch2):
            notes, _ = asyncio.run(tc.expand_tweets("https://x.com/a/status/5", session=object()))
        self.assertEqual(len(notes), 1)
        fetch2.assert_not_called()

    def test_failure_adds_nothing(self):
        (notes, images), _, _ = self.expand("https://x.com/a/status/6", fetch_result=("unknown", None))
        self.assertEqual((notes, images), ([], []))

    def test_no_link_never_touches_the_network(self):
        (notes, images), fetch, _ = self.expand("今天天氣不錯")
        self.assertEqual((notes, images), ([], []))
        fetch.assert_not_called()

    def test_photo_posts_attach_at_most_two(self):
        (_, images), _, _ = self.expand("https://x.com/a/status/7", fetch_result=("ok", PHOTOS))
        self.assertEqual(len(images), 2)


if __name__ == "__main__":
    unittest.main()
