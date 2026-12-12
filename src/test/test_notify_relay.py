"""轉發的接線、送出鎖與抓外人網址（notify_server 的 _RELAY_SOURCES、services/relay 的監看器、活動封面）。

守的底線：
  - fb、article、it_article 登記在 _RELAY_SOURCES、各有可呼叫的 handler；巴哈不在表裡，用自己的 _process_bahamut
  - FB 與官網公告用同一個頻道設定（活動偵測靠這個），IT 發到硬體新聞頻道
  - 推送和保險輪詢同時找到同一篇公告只送一份：兩邊各建各的監看物件、已送紀錄送完才寫，靠跨物件的送出鎖
  - 文章的圖、PTT 內文的連結、巴哈的附圖、活動封面都走 utils.safe_fetch（假的連線借讀圖測試那一套）：
    內部網路位址不連、轉址照跟、邊讀邊算大小（網頁只讀開頭）、帶 User-Agent
  - 暫時的失敗（例如 5xx）才重試、404 不再試；一個網址壞了、活動封面抓到的不是圖，都只略過那一個
"""

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
import services.relay.base_monitor as base_monitor  # noqa: E402
from services.notify_server import NotifyServer, _RELAY_SOURCES  # noqa: E402
from services.relay.article_monitor import ArticleMonitor  # noqa: E402
from services.state_db import StateDB  # noqa: E402
from services.events import event_scheduler  # noqa: E402
from services.relay import bahamut_monitor, ptt_monitor  # noqa: E402
from test import test_vision_image as http_fakes  # noqa: E402


class _DummyBot:
    def get_channel(self, _cid):
        return None


class RelayRegistryTests(unittest.TestCase):
    """_RELAY_SOURCES 註冊表結構。"""

    def test_expected_sources_present(self):
        self.assertEqual(set(_RELAY_SOURCES), {"fb", "article", "it_article"})

    def test_bahamut_not_in_relay(self):
        # 巴哈是真特例（單篇/批次＋forum slot/edit），不可被併進泛用表
        self.assertNotIn("bahamut", _RELAY_SOURCES)

    def test_each_source_has_required_fields(self):
        for src, spec in _RELAY_SOURCES.items():
            for key in ("config_key", "module", "cls", "method"):
                self.assertIn(key, spec, f"{src} 缺欄位 {key}")

    def test_fb_article_share_channel_key(self):
        # FB 與 Article 都發進 article_monitor_channel_id（活動偵測閘門依賴此一致性）
        self.assertEqual(_RELAY_SOURCES["fb"]["config_key"], "article_monitor_channel_id")
        self.assertEqual(_RELAY_SOURCES["article"]["config_key"], "article_monitor_channel_id")

    def test_it_article_uses_hardware_channel(self):
        self.assertEqual(_RELAY_SOURCES["it_article"]["config_key"], "hardware_news_channel_id")


class HandlerWiringTests(unittest.TestCase):
    """dispatch table 接線：四個來源都在、巴哈仍指自有 handler。"""

    def setUp(self):
        self.server = NotifyServer(_DummyBot())

    def test_all_sources_registered(self):
        self.assertEqual(set(self.server._handlers), {"bahamut", "fb", "article", "it_article"})

    def test_bahamut_uses_own_handler(self):
        self.assertEqual(self.server._handlers["bahamut"], self.server._process_bahamut)

    def test_relay_sources_are_callable(self):
        for src in ("fb", "article", "it_article"):
            self.assertTrue(callable(self.server._handlers[src]))


class PushAndPollTests(unittest.IsolatedAsyncioTestCase):
    """推送和輪詢同時找到同一篇，只送一份。"""

    async def asyncSetUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db = StateDB(Path(self._tmp.name) / "state.db")
        await self.db.connect()
        base_monitor._send_locks.clear()   # 送出鎖是模組層級的一份，別的測試留下的先清掉

    async def asyncTearDown(self):
        await self.db.close()
        self._tmp.cleanup()

    def _monitor(self, sent):
        monitor = ArticleMonitor(_DummyBot())
        monitor._state_db = self.db

        async def send(channel_id, article):
            # 送一篇要 20～30 秒（下載圖、貼主文、補圖），最後才寫已送紀錄
            for _ in range(3):
                await asyncio.sleep(0)
            sent.append(article["article_id"])
            await monitor.mark_content_as_sent("article", article["article_id"])
            return True

        monitor.fetch_recent_articles = mock.AsyncMock(return_value=[{"article_id": 5631}])
        monitor.send_article_to_channel = send
        return monitor

    async def test_push_and_poll_at_the_same_time_send_once(self):
        sent = []
        push, poll = self._monitor(sent), self._monitor(sent)
        await asyncio.gather(push.check_and_send_new_articles([1]), poll.check_and_send_new_articles([1]))
        self.assertEqual([5631], sent)


class _OpenedSite(http_fakes._Site):
    """`async with public_only_session() as session` 拿到的假連線。"""

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _page(status=200, body=b"", **kwargs):
    return http_fakes._Page(status, body, **kwargs)


class RelayDownloadTests(unittest.IsolatedAsyncioTestCase):
    """轉發與活動排程抓外人寫的網址。"""

    IMG = "https://img.example/a"

    def _site(self, pages):
        site = _OpenedSite(pages)
        site.sent_headers = []
        original_get = site.get

        def get(url, **kwargs):
            site.sent_headers.append(kwargs.get("headers"))
            return original_get(url, **kwargs)

        site.get = get
        return site

    async def test_image_download_retries_only_temporary_failures(self):
        monitor = ArticleMonitor(_DummyBot())
        busy = self._site({self.IMG: _page(503)})
        self.assertIsNone(await monitor._download_image_as_file(self.IMG, busy, max_retries=2, retry_delay=0))
        self.assertEqual(len(busy.asked), 3, "5xx 等一下再試，最多重試 max_retries 次")
        gone = self._site({self.IMG: _page(404)})
        self.assertIsNone(await monitor._download_image_as_file(self.IMG, gone, max_retries=2, retry_delay=0))
        self.assertEqual(len(gone.asked), 1, "對方說沒有的不再試")

    async def test_image_download_keeps_headers_type_and_refuses_inside(self):
        monitor = ArticleMonitor(_DummyBot())
        site = self._site({self.IMG: _page(body=b"png", content_type="image/png")})
        data, ext = await monitor._download_image_as_file(self.IMG, site, retry_delay=0)
        self.assertEqual((data.read(), ext), (b"png", ".png"))
        self.assertIn("User-Agent", site.sent_headers[0])
        inside = self._site({})
        self.assertIsNone(await monitor._download_image_as_file("http://172.18.0.6/a.png", inside, retry_delay=0))
        self.assertEqual(inside.asked, [], "內部網路位址一次都不連")

    async def test_image_download_counts_size_while_reading(self):
        monitor = ArticleMonitor(_DummyBot())
        page = _page(body=b"x" * 5000)
        with mock.patch.object(base_monitor, "DISCORD_IMAGE_MAX_BYTES", 1000):
            got = await monitor._download_image_as_file(self.IMG, self._site({self.IMG: page}), retry_delay=0)
        self.assertIsNone(got)
        self.assertLess(page.content.read_bytes, 5000, "超過上限就停，不讀完")

    def test_image_ext_follows_content_type(self):
        for content_type, ext in (("image/PNG", ".png"), ("image/gif", ".gif"), ("image/webp", ".webp"),
                                  ("image/bmp", ".bmp"), ("image/jpeg", ".jpg"), ("", ".jpg")):
            with self.subTest(content_type=content_type):
                self.assertEqual(base_monitor.image_ext(content_type), ext)

    async def test_ptt_links_are_resolved_through_checked_hops(self):
        page = b'<html><head><meta property="og:image" content="https://i.imgur.com/og.jpg"></head>' + b"x" * 900_000
        pages = {
            "https://imgur.com/abc": _page(body=page, content_type="text/html; charset=utf-8"),
            "https://short.example/p": _page(302, location="https://img.example/real"),
            "https://img.example/real": _page(body=b"img", content_type="image/jpeg"),
        }
        site = self._site(pages)
        with mock.patch.object(ptt_monitor.PTTMonitor, "_load_article_runtime_config", return_value={}), \
                mock.patch.object(ptt_monitor, "public_only_session", lambda: site):
            monitor = ptt_monitor.PTTMonitor(_DummyBot())
            got = await monitor._resolve_ptt_image_targets(
                "圖 https://imgur.com/abc 短網址 https://short.example/p 內網 http://10.0.0.5/x 直連 https://i.imgur.com/d.png")
        self.assertEqual(got, ["https://i.imgur.com/og.jpg", "https://img.example/real", "https://i.imgur.com/d.png"])
        self.assertNotIn("http://10.0.0.5/x", site.asked)
        self.assertLess(pages["https://imgur.com/abc"].content.read_bytes, len(page), "網頁只讀開頭一段")

    async def test_ptt_bad_links_skip_only_themselves(self):
        """內文或對方網頁裡的網址壞掉（`[` 沒關）：只略過那一個，其他照常，不讓整篇轉不出去。"""
        pages = {"https://bad.example/p": _page(body=b'<meta property="og:image" content="http://[broken/x.png">',
                                                content_type="text/html")}
        site = self._site(pages)
        with mock.patch.object(ptt_monitor.PTTMonitor, "_load_article_runtime_config", return_value={}), \
                mock.patch.object(ptt_monitor, "public_only_session", lambda: site):
            monitor = ptt_monitor.PTTMonitor(_DummyBot())
            got = await monitor._resolve_ptt_image_targets(
                "壞的 http://[2001:db8::1/a 網頁 https://bad.example/p 圖 https://i.imgur.com/d.png")
        self.assertEqual(got, ["https://i.imgur.com/d.png"])

    async def test_bahamut_images_without_declared_size_are_sent_and_failures_skipped(self):
        """沒宣告大小的圖（`_page` 沒給 content_length）照樣送；沒列的網址假連線回 404，跟內網的一樣只略過那一張。"""
        sent = []
        thread = SimpleNamespace(send=mock.AsyncMock(side_effect=lambda **kw: sent.append(kw)))
        site = self._site({"https://b.example/2.gif": _page(body=b"gif", content_type="image/gif"),
                           "https://b.example/3.png": _page(404)})
        monitor = bahamut_monitor.BahamutMonitor(_DummyBot())
        with mock.patch.object(bahamut_monitor, "public_only_session", lambda: site), \
                mock.patch.object(bahamut_monitor, "SEND_DELAY", 0):
            await monitor._send_post_images(thread, {"content_images": [
                "https://b.example/1.jpg", "https://b.example/2.gif", "https://b.example/3.png", "http://127.0.0.1/4.png"]})
        (call,) = sent
        self.assertEqual([f.filename for f in call["files"]], ["image_2.gif"])
        self.assertNotIn("http://127.0.0.1/4.png", site.asked)

    async def test_event_cover_goes_through_the_checked_fetch(self):
        site = self._site({self.IMG: _page(body=b"cover", content_type="image/png"),
                           "https://img.example/gone": _page(body=b"<html>removed</html>", content_type="text/html")})
        with mock.patch.object(event_scheduler, "public_only_session", lambda: site):
            self.assertEqual(await event_scheduler._download_image_bytes(self.IMG), b"cover")
            self.assertIsNone(await event_scheduler._download_image_bytes("http://192.168.3.2/c.png"))
            self.assertIsNone(await event_scheduler._download_image_bytes(None))
            with self.assertLogs(event_scheduler.logger, "WARNING"):
                self.assertIsNone(await event_scheduler._download_image_bytes("https://img.example/gone"),
                                  "回的不是圖：沒封面照樣建活動，交給 Discord 會整個建不起來")
        self.assertEqual(site.asked, [self.IMG, "https://img.example/gone"])
        self.assertIn("User-Agent", site.sent_headers[0])


if __name__ == "__main__":
    unittest.main()
