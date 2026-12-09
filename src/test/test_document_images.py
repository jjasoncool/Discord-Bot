"""一篇文章圖上的字（`llm.retrievers.images.document_images`）。讀圖、下載、存放、時鐘都換成假的。

守的底線：
  - 讀過的圖不再下載、不再讀；結果照文章裡的順序，編號是那張在能下載的圖裡是第幾張（抓不到的也佔號碼）
  - 一題最多讀設定的張數或秒數，同一題讀好幾篇也共用；沒讀到的算「下次再讀」，下次只讀剩下的。
    張數只算真的叫了模型的（模型回錯的也算）
  - 沒有讀字模型、改由主模型讀時，一題只讀幾張；讀字模型讀到一半出錯、改由主模型讀的也一樣；這一題讀到一半讀字模型
    停用了，主模型讀過的照用、不再重讀
  - 下載一律帶上圖床名單（每一跳都比對）、連線時限與轉址次數；預設的連線不連內部網路位址
  - 抓不到的記下來、隔一段時間才再試：暫時的間隔加倍、最多一天，連續好幾次後跟模型說不用等（照樣照間隔再試、
    再多次也不溢位）；對方說沒有的第一次先存疑、第二次才算已經不在
  - 下載到的不是圖（網頁）不存成讀過、照「對方說沒有」再確認；沒下載完的很快再試；檔案太大記成跳過、記下當時的上限
  - 同一個檔案貼在別的網址：沿用存好的字，不再讀、不算張數；沿用的是沒字或小圖、這張原本有字時不蓋
  - 每讀一張之前標記前景（插話讓路）；一張讀的時候模型回錯、出了意料外的例外都只影響那一張；後端本身出問題就停手、
    剩下的下次再讀，出事的是這筆請求（等回應逾時、5xx）時那張記一次暫時的失敗，連不上、卡死、裝置掉了不記
  - 沒有圖、不認得的文件不碰存放
  - 存好的字是舊讀法讀的：有讀字模型時重讀（算張數）；重讀不成（抓不到、沒輪到）時先給舊的字；
    重讀結果比原本差（原本不少字、這次沒字）不蓋；沒有讀字模型時照用；動圖不重讀，太小、太大的門檻放寬了才重讀
  - 名稱在拿出來時才照官網校正，存起來的是校正前的字
  - 看原圖分段：只整理讀字模型讀出字、還沒分段的圖，一次最多設定的張數；分好的存起來、下次不再整理；做不到的照用原文；
    原圖抓不到的記下失敗、不佔名額；網址上的圖和讀字時不是同一張的不分段
  - 只拿存好的字：不下載、不讀、不管當初的讀法；沒讀過的算「下次再讀」，還在等再試的照失敗種類算；
    已經不在、一直抓不到的過了再試的時間也不算還沒讀
  - 這張讓模型讀不了（讀字模型不收、寫到上限卻沒字）：記成這張的暫時失敗、算一張，其他張照讀
  - 用讀字模型讀每一張之前再問一次它還載入著；途中被卸掉，剩下的照沒有讀字模型處理（主模型的張數上限）
  - 當初沒讀完的（時間到、讀字模型讀到一半出錯）：有讀字模型時整張重讀一次；還是沒讀完就留字多的那份、不再重讀
  - 這次每一張是哪個引擎讀的、讀到一半不再用讀字模型，都交給上層記
  - 同一篇讀到一半讀字模型出錯停用了：後面存著讀字模型的字的圖照用，不讓主模型重讀、蓋掉，也不佔主模型的名額
  - 存著讀完的字（舊讀法），這次整張重讀沒讀完、字還比較少：不蓋，原本的字照給、記一次暫時失敗，下次再重讀
  - 這次有沒有真的寫進存放（存了字或失敗紀錄）交給上層；只讀存好的不算

執行：
    cd src && python -m unittest test.test_document_images -v
"""
import hashlib
import inspect
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.dirname(HERE)
if SRC_DIR not in sys.path:
    sys.path.insert(0, SRC_DIR)

import test  # noqa: E402,F401  先套上測試隔離（假資料庫、暫存檔、GPU 鎖），用什麼指令跑都一樣
from llm.client.http_client import LlmAPIError, LlmConnectionError, LlmTimeoutError  # noqa: E402
from utils.safe_fetch import Fetched, fetch, public_only_session  # noqa: E402
from llm.retrievers.images.document_images import (  # noqa: E402
    GONE, REPLACED, RETRY, STUCK, SUSPECT, DocumentImages, ReadBudget, _next_failure, image_urls_from_scraper,
)
from llm.retrievers.images.reader import BROKEN, NOT_IMAGE, ImageReading, read_method  # noqa: E402
from llm.storage.image_text_store import ImageText  # noqa: E402
from services.search.sources import ImageUrls, allowed_image_url  # noqa: E402
from sys_settings.llm_settings import AskAIImageReadSettings  # noqa: E402

DOC = "bahamut:149044"
FRESH = read_method("ocr", "讀字模型")
SETTINGS = AskAIImageReadSettings()
LONG_TEXT = "武器：安魂；聲骸：無常凶鷺；主詞條：暴擊、暴擊傷害、攻擊百分比；副詞條：共鳴效率、共鳴解放傷害加成"


def url(n: int) -> str:
    return f"https://truth.bahamut.com.tw/s01/{n:02d}.JPG"


class FakeReader:
    """讀到的字是「字＋內容」。`outcomes` 給特定內容指定別的結果：ImageReading 或例外。"""

    def __init__(self, clock=None, step=0.0, outcomes=None, organize_fails=False):
        self.calls: list[bytes] = []
        self.models: list = []
        self.organized: list[str] = []
        self._clock, self._step = clock, step
        self.outcomes = dict(outcomes or {})
        self._organize_fails = organize_fails
        self.paused = False
        #: 讀每一張之前問的「讀字模型還載入著」照順序回；用完了都回 True
        self.still_loaded: list[bool] = []
        self.load_checks = 0

    def ocr_paused(self):
        return self.paused

    async def ocr_still_loaded(self, model):
        self.load_checks += 1
        return self.still_loaded.pop(0) if self.still_loaded else True

    async def organize(self, raw, data, *, trace):
        self.organized.append(raw)
        return None if self._organize_fails else f"分段：{raw}"

    async def read(self, data, *, ocr_model, trace):
        self.calls.append(data)
        self.models.append(ocr_model)
        if self._clock is not None:
            self._clock.now += self._step
        outcome = self.outcomes.get(data)
        if isinstance(outcome, BaseException):
            raise outcome
        if callable(outcome):
            outcome = outcome()
        if outcome is not None:
            return outcome
        # 和真的讀圖核心一樣：讀字模型停用中，給了也由主模型讀
        engine = "ocr" if ocr_model and not self.paused else "vision"
        return ImageReading(f"字{data.decode()}", engine, ocr_model if engine == "ocr" else "主模型", "ok", {"pieces": 1})


class FakeStore:
    def __init__(self, rows=None):
        self.rows: dict[str, ImageText] = dict(rows or {})
        self.lookups = 0
        self.failures: list[tuple] = []

    def get_many(self, urls):
        self.lookups += 1
        return {u: self.rows[u] for u in urls if u in self.rows}

    def get_by_hash(self, content_hash):
        return next((row for row in self.rows.values() if row.content_hash == content_hash), None)

    def put(self, item):
        self.rows[item.image_url] = item

    def record_failure(self, url, doc_id, *, fail_count, fail_kind, fail_reason, retry_at):
        self.failures.append((url, fail_kind, fail_reason))
        failure = dict(fail_count=fail_count, fail_kind=fail_kind, fail_reason=fail_reason, retry_at=retry_at)
        old = self.rows.get(url)
        self.rows[url] = (ImageText(url, doc_id, "", "none", "", "failed", {}, **failure) if old is None
                          else ImageText(**{**old.__dict__, **failure}))


class Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now


class WallClock:
    def __init__(self):
        self.now = datetime(2026, 11, 23, 4, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now

    def advance(self, **delta):
        self.now += timedelta(**delta)


class Http:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Names:
    def correct(self, text):
        return text.replace("無常凶鷲", "無常凶鷺"), ([("無常凶鷲", "無常凶鷺")] if "無常凶鷲" in text else [])


def make(urls, *, store=None, reader=None, contents=None, settings=None, clock=None, names=None, wall=None):
    """`contents`：網址 → 內容（bytes）、None（回 404），或直接給一個 `Fetched`。沒列的網址回檔名那兩碼。"""
    downloads: list[str] = []
    foreground: list[int] = []
    options: list[dict] = []

    async def download(session, address, **kwargs):
        downloads.append(address)
        options.append(kwargs)
        body = (contents or {}).get(address, address[-6:-4].encode())
        if isinstance(body, Fetched):
            return body
        return Fetched(None, "HTTP 404", "gone") if body is None else Fetched(body)

    images = DocumentImages(reader or FakeReader(), store if store is not None else FakeStore(),
                            settings or SETTINGS, names=names, list_urls=lambda doc_id: list(urls),
                            download=download, open_http=Http, note_foreground=lambda: foreground.append(1),
                            clock=clock or Clock(), now=wall or WallClock())
    images.download_options = options
    return images, downloads, foreground


def stale(n, text="舊讀法的字", **over):
    """讀字模型換掉之前讀的那一筆（讀法不同，有讀字模型時要重讀）。"""
    return ImageText(url(n), DOC, text, "ocr", "舊的讀字模型", "ok", {}, f"{n:02d}" * 32, "ocr:舊的讀字模型:v1", **over)


class ReadingTest(unittest.IsolatedAsyncioTestCase):
    async def test_known_images_are_reused_and_the_rest_read_in_order(self):
        old = ImageText(url(2), DOC, "存過的字", "ocr", "讀字模型", "ok", {}, "x" * 64, FRESH)
        store = FakeStore({url(2): old})
        reader = FakeReader()
        images, downloads, foreground = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual([item.text for item in result.images], ["字01", "存過的字", "字03"])
        self.assertEqual(result.positions, (1, 2, 3))
        self.assertEqual(downloads, [url(1), url(3)])
        self.assertEqual((result.read_now, result.pending, result.total), (2, 0, 3))
        self.assertEqual(len(foreground), 2)
        self.assertEqual(store.rows[url(3)].doc_id, DOC)
        self.assertEqual(len(store.rows[url(3)].content_hash), 64)
        self.assertEqual(store.rows[url(3)].method, FRESH)

    async def test_downloads_check_every_hop_against_the_image_hosts(self):
        images, _, _ = make([url(1)])
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        (options,) = images.download_options
        self.assertIs(options["allowed"], allowed_image_url)
        self.assertEqual((options["max_bytes"], options["timeout"], options["connect_timeout"], options["max_redirects"]),
                         (SETTINGS.download_max_bytes, SETTINGS.download_timeout_seconds,
                          SETTINGS.download_connect_timeout_seconds, SETTINGS.max_redirects))
        defaults = inspect.signature(DocumentImages).parameters
        self.assertIs(defaults["open_http"].default, public_only_session)   # 正式的連線不連內部網路位址
        self.assertIs(defaults["download"].default, fetch)                  # 正式的下載每一跳都檢查

    async def test_per_call_limit_then_the_next_call_reads_the_rest(self):
        urls = [url(n) for n in range(1, 16)]
        store, reader = FakeStore(), FakeReader()
        images, _, _ = make(urls, store=store, reader=reader)
        first = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((first.read_now, first.pending, len(first.images)), (12, 3, 12))
        second = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((second.read_now, second.pending, len(second.images)), (3, 0, 15))
        self.assertEqual(len(reader.calls), 15)

    async def test_skipped_images_do_not_use_up_the_quota(self):
        """動圖、太小這類不叫模型的不佔名額：主模型一次 2 張，前面三張表情小圖之後照樣讀得到兩張。"""
        skipped = ImageReading("", "none", "", "skipped", {"reason": "太小"})
        reader = FakeReader(outcomes={b"01": skipped, b"02": skipped, b"03": skipped})
        images, _, _ = make([url(n) for n in range(1, 7)], reader=reader)
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual((result.read_now, result.pending), (2, 1))
        self.assertEqual([item.text for item in result.images if item.status == "ok"], ["字04", "字05"])

    async def test_main_model_reads_only_a_few_at_a_time(self):
        images, _, _ = make([url(n) for n in range(1, 6)])
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual((result.read_now, result.pending), (2, 3))
        self.assertEqual({item.engine for item in result.images}, {"vision"})

    async def test_ocr_model_failing_midway_leaves_only_a_few_for_the_main_model(self):
        """讀字模型在第 2 張出錯：那張與之後的改由主模型讀，主模型這次也只讀幾張，其餘下次再讀。"""
        reader = FakeReader()
        engines = iter(["ocr", "vision", "vision", "vision", "vision"])

        async def read(data, *, ocr_model, trace):
            reader.calls.append(data)
            engine = next(engines)
            return ImageReading(f"字{data.decode()}", engine, ocr_model if engine == "ocr" else "主模型", "ok", {})

        reader.read = read
        images, _, _ = make([url(n) for n in range(1, 6)], reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.read_now, result.pending), (3, 2))
        self.assertEqual([item.engine for item in result.images], ["ocr", "vision", "vision"])

    async def test_one_budget_covers_every_article_in_the_question(self):
        """同一題讀兩篇：張數共用一份，第一篇讀了 10 張，第二篇只剩 2 張可讀。"""
        budget = ReadBudget.for_question(SETTINGS, ocr=True)
        first, _, _ = make([url(n) for n in range(1, 11)])
        second, _, _ = make([url(n) for n in range(11, 16)])
        a = await first.read(DOC, ocr_model="讀字模型", trace="t", budget=budget)
        b = await second.read("bahamut:2", ocr_model="讀字模型", trace="t", budget=budget)
        self.assertEqual((a.read_now, a.pending), (10, 0))
        self.assertEqual((b.read_now, b.pending), (2, 3))

    async def test_one_time_budget_covers_every_article_in_the_question(self):
        """秒數從第一次開始讀算，第二篇不再重新計時：第一篇用掉 100 秒，第二篇只讀得到一張。"""
        clock = Clock()
        budget = ReadBudget.for_question(SETTINGS, ocr=True)
        first, _, _ = make([url(1), url(2)], reader=FakeReader(clock, step=50.0), clock=clock)
        second, _, _ = make([url(3), url(4), url(5)], reader=FakeReader(clock, step=50.0), clock=clock)
        await first.read(DOC, ocr_model="讀字模型", trace="t", budget=budget)
        b = await second.read("bahamut:2", ocr_model="讀字模型", trace="t", budget=budget)
        self.assertEqual((b.read_now, b.pending), (1, 2))

    async def test_ocr_model_paused_during_the_question_keeps_what_the_main_model_read(self):
        """這一題讀到一半讀字模型停用了：主模型讀過的照用、不再讓主模型重讀，沒讀過的交給主模型。"""
        main = ImageText(url(1), DOC, "主模型讀的字", "vision", "主模型", "ok", {}, "a" * 64, read_method("vision", "主模型"))
        reader = FakeReader()
        reader.paused = True
        images, downloads, _ = make([url(1), url(2)], store=FakeStore({url(1): main}), reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads, [url(2)])
        self.assertEqual(reader.models, [None])
        self.assertEqual([item.text for item in result.images], ["主模型讀的字", "字02"])

    async def test_time_budget_stops_before_the_next_image(self):
        clock = Clock()
        images, _, _ = make([url(n) for n in range(1, 8)], reader=FakeReader(clock, step=50.0), clock=clock)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.read_now, result.pending), (3, 4))       # 0、50、100 秒各開始一張，150 秒就停

    async def test_same_file_at_another_url_is_not_read_again(self):
        store, reader = FakeStore(), FakeReader()
        images, _, _ = make([url(1), url(2)], store=store, reader=reader, contents={url(1): b"same", url(2): b"same"})
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(result.read_now, 1)
        self.assertEqual(result.images[1].text, result.images[0].text)
        self.assertEqual(result.images[1].detail["same_file_as"], url(1))
        self.assertEqual(store.rows[url(2)].image_url, url(2))

    async def test_no_images_means_no_store_access(self):
        store = FakeStore()
        images, downloads, _ = make([], store=store)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.images, result.total, store.lookups, downloads), ((), 0, 0, []))

    async def test_names_are_corrected_on_the_way_out_and_stored_uncorrected(self):
        store = FakeStore()
        reader = FakeReader()
        images, _, _ = make([url(1)], store=store, reader=reader, contents={url(1): "無常凶鷲".encode()}, names=Names())
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(result.images[0].text, "字無常凶鷺")
        self.assertEqual(result.images[0].detail["name_fixes"], [["無常凶鷲", "無常凶鷺"]])
        self.assertEqual(store.rows[url(1)].text, "字無常凶鷲")
        again = await images.read(DOC, ocr_model="讀字模型", trace="t")        # 存好的那份拿出來也照樣校正
        self.assertEqual((again.read_now, again.images[0].text), (0, "字無常凶鷺"))


class OcrComesAndGoesTest(unittest.IsolatedAsyncioTestCase):
    async def test_ocr_model_unloaded_midway_hands_the_rest_to_the_main_model(self):
        reader = FakeReader()
        reader.still_loaded = [True, False]
        images, _, _ = make([url(n) for n in range(1, 6)], reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(reader.models, ["讀字模型", None, None])           # 第二張之前發現被卸掉：之後由主模型讀
        self.assertEqual(result.engines, ("ocr", "vision", "vision"))
        self.assertTrue(result.ocr_dropped)
        self.assertEqual((result.read_now, result.pending), (3, 2))       # 主模型只讀得到它的上限

    async def test_stale_reading_is_kept_when_the_ocr_model_goes_away_midway(self):
        """讀到一半讀字模型被卸掉：後面那張存著舊讀法的字，照用、不讓主模型重讀。"""
        reader = FakeReader()
        reader.still_loaded = [True, False]
        images, _, _ = make([url(1), url(2)], store=FakeStore({url(2): stale(2)}), reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(reader.models, ["讀字模型"])
        self.assertEqual([item.text for item in result.images], ["字01", "舊讀法的字"])

    async def test_ocr_paused_midway_keeps_what_the_ocr_model_stored(self):
        """讀第 1 張時讀字模型出錯停用了（主模型讀了第 1 張）：第 2 張存著讀字模型沒讀完的字，照用、不重讀；
        第 3 張沒讀過，由主模型讀（主模型一題 2 張，還剩 1 張）。"""
        reader = FakeReader()
        partial = ImageText(url(2), DOC, "讀字模型讀的前半", "ocr", "讀字模型", "ok", {"incomplete": True}, "b" * 64, FRESH)
        store = FakeStore({url(2): partial})

        def first_pauses():
            reader.paused = True                                          # 讀字模型在這張出錯、停用，這張改由主模型讀
            return ImageReading("主模型讀的第一張", "vision", "主模型", "ok", {"ocr_error": "LlmAPIError"})

        reader.outcomes[b"01"] = first_pauses
        images, _, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(len(reader.calls), 2)                            # 第 2 張沒交給模型
        self.assertEqual([item.text for item in result.images], ["主模型讀的第一張", "讀字模型讀的前半", "字03"])
        self.assertEqual(store.rows[url(2)].engine, "ocr")                # 讀字模型的字沒被主模型的蓋掉
        self.assertEqual(result.engines, ("vision", "vision"))
        self.assertTrue(result.ocr_dropped)

    async def test_an_incomplete_reread_does_not_replace_a_complete_old_reading(self):
        complete = ImageText(url(1), DOC, LONG_TEXT, "vision", "主模型", "ok", {}, "a" * 64, read_method("vision", "主模型"))
        store = FakeStore({url(1): complete})
        reader = FakeReader(outcomes={b"01": ImageReading("前面一塊", "ocr", "讀字模型", "ok", {"incomplete": True})})
        images, _, _ = make([url(1)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(result.images[0].text, LONG_TEXT)                # 這一題照給完整的舊字
        self.assertEqual((store.rows[url(1)].text, store.rows[url(1)].method), (LONG_TEXT, complete.method))
        self.assertEqual(store.rows[url(1)].fail_kind, RETRY)             # 記一次暫時失敗，過一陣子再重讀
        self.assertEqual(result.read_now, 1)

    async def test_an_incomplete_reread_longer_than_the_old_one_is_kept(self):
        short = ImageText(url(1), DOC, "短", "vision", "主模型", "ok", {}, "a" * 64, read_method("vision", "主模型"))
        store = FakeStore({url(1): short})
        reader = FakeReader(outcomes={b"01": ImageReading(LONG_TEXT, "ocr", "讀字模型", "ok", {"incomplete": True})})
        images, _, _ = make([url(1)], store=store, reader=reader)
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(store.rows[url(1)].text, LONG_TEXT)

    async def test_whether_the_store_was_written_is_reported(self):
        store = FakeStore()
        images, _, _ = make([url(1)], store=store)
        self.assertTrue((await images.read(DOC, ocr_model="讀字模型", trace="t")).wrote)
        self.assertFalse((await images.read(DOC, ocr_model="讀字模型", trace="t")).wrote)   # 都存好了：只讀
        self.assertFalse((await images.stored(DOC)).wrote)
        failing, _, _ = make([url(2)], store=FakeStore(), contents={url(2): None})
        self.assertTrue((await failing.read(DOC, ocr_model="讀字模型", trace="t")).wrote)   # 記失敗紀錄也是寫

    async def test_main_model_path_does_not_ask_about_the_ocr_model(self):
        reader = FakeReader()
        images, _, _ = make([url(1), url(2)], reader=reader)
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual(reader.load_checks, 0)
        self.assertEqual((result.engines, result.ocr_dropped), (("vision", "vision"), False))

    async def test_an_image_the_model_cannot_read_is_recorded_and_the_rest_read(self):
        from llm.retrievers.images.reader import ImageReadError
        reader = FakeReader(outcomes={b"02": ImageReadError("讀字模型不收這張圖（400）")})
        store = FakeStore()
        images, _, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual([item.text for item in result.images], ["字01", "字03"])
        self.assertEqual((result.read_now, result.failed), (3, (url(2),)))
        self.assertEqual(store.rows[url(2)].fail_kind, RETRY)
        self.assertIn("400", store.rows[url(2)].fail_reason)

    async def test_incomplete_reading_is_reread_once_with_the_ocr_model(self):
        partial = ImageText(url(1), DOC, "前半段很長的字" * 5, "ocr", "讀字模型", "ok", {"not_all_read": True, "incomplete": True},
                            "a" * 64, FRESH)
        store = FakeStore({url(1): partial})
        reader = FakeReader(outcomes={b"01": ImageReading("又只讀到一點", "ocr", "讀字模型", "ok",
                                                          {"not_all_read": True, "incomplete": True})})
        images, _, _ = make([url(1)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(len(reader.calls), 1)                            # 整張重讀了一次
        self.assertEqual(result.images[0].text, partial.text)             # 還是沒讀完：留字多的那份
        self.assertFalse(store.rows[url(1)].detail["incomplete"])
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(len(reader.calls), 1)                            # 不再重讀

    async def test_incomplete_reading_is_used_as_is_without_the_ocr_model(self):
        partial = ImageText(url(1), DOC, "前半段的字", "ocr", "讀字模型", "ok", {"not_all_read": True, "incomplete": True},
                            "a" * 64, FRESH)
        reader = FakeReader()
        images, _, _ = make([url(1)], store=FakeStore({url(1): partial}), reader=reader)
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual((len(reader.calls), result.images[0].text), (0, "前半段的字"))

    async def test_complete_rereading_replaces_the_partial_one(self):
        partial = ImageText(url(1), DOC, "前半段", "ocr", "讀字模型", "ok", {"not_all_read": True, "incomplete": True},
                            "a" * 64, FRESH)
        store = FakeStore({url(1): partial})
        images, _, _ = make([url(1)], store=store)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(result.images[0].text, "字01")
        self.assertNotIn("incomplete", store.rows[url(1)].detail)

    async def test_can_read_more_follows_the_question_budget(self):
        images, _, _ = make([url(n) for n in range(1, 4)])
        budget = ReadBudget.for_question(SETTINGS, ocr=False)
        self.assertTrue(images.can_read_more(budget))
        await images.read(DOC, ocr_model=None, trace="t", budget=budget)
        self.assertFalse(images.can_read_more(budget))                   # 主模型一題兩張讀完了


class ProblemsTest(unittest.IsolatedAsyncioTestCase):
    """抓不到、不是圖、讀的時候出錯：只影響那一張，記下來、隔一段時間才再試。"""

    async def test_missing_image_is_suspect_first_and_gone_the_second_time(self):
        store, wall = FakeStore(), WallClock()
        images, downloads, _ = make([url(1), url(2), url(3)], store=store, contents={url(2): None}, wall=wall)
        first = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((first.failed, first.gone, first.positions), ((url(2),), (), (1, 3)))   # 編號照文章裡的位置
        self.assertEqual((store.rows[url(2)].status, store.rows[url(2)].fail_kind), ("failed", SUSPECT))
        wall.advance(minutes=59)
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads.count(url(2)), 1)                      # 還沒到再試的時間，不下載
        wall.advance(minutes=2)
        second = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((second.failed, second.gone), ((), (url(2),)))
        self.assertEqual(store.rows[url(2)].fail_kind, GONE)
        wall.advance(days=29)
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads.count(url(2)), 2)                      # 已經不在的很久才再看一次
        wall.advance(days=2)
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads.count(url(2)), 3)

    async def test_temporary_failures_back_off_doubling_up_to_a_day(self):
        """暫時的失敗間隔加倍、最多一天；連續好幾次之後跟模型說不用等，但照樣照間隔再試。"""
        store, wall = FakeStore(), WallClock()
        busy = Fetched(None, "HTTP 429", "retry")
        images, downloads, _ = make([url(1)], store=store, contents={url(1): busy}, wall=wall)
        waits, kinds, reported = [], [], []
        for _ in range(10):
            result = await images.read(DOC, ocr_model="讀字模型", trace="t")
            reported.append("failed" if result.failed == (url(1),) else "gone" if result.gone == (url(1),) else "?")
            row = store.rows[url(1)]
            kinds.append(row.fail_kind)
            waits.append(row.retry_at - wall.now)
            wall.now = row.retry_at + timedelta(seconds=1)
        stuck_from = SETTINGS.retry_stuck_after - 1
        self.assertEqual(kinds, [RETRY] * stuck_from + [STUCK] * (10 - stuck_from))
        self.assertEqual(reported, ["failed"] * stuck_from + ["gone"] * (10 - stuck_from))
        self.assertEqual(waits[:3], [timedelta(minutes=10), timedelta(minutes=20), timedelta(minutes=40)])
        self.assertEqual(waits[-1], timedelta(days=1))
        self.assertEqual(len(downloads), 10)                              # 不用等的照樣照間隔再試

    async def test_one_success_ends_the_stuck_streak(self):
        store, wall = FakeStore(), WallClock()
        contents = {url(1): Fetched(None, "HTTP 429", "retry")}
        images, _, _ = make([url(1)], store=store, contents=contents, wall=wall)
        for _ in range(SETTINGS.retry_stuck_after):
            await images.read(DOC, ocr_model="讀字模型", trace="t")
            wall.now = store.rows[url(1)].retry_at + timedelta(seconds=1)
        self.assertEqual(store.rows[url(1)].fail_kind, STUCK)
        contents[url(1)] = b"01"
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.images[0].text, store.rows[url(1)].fail_kind, store.rows[url(1)].fail_count), ("字01", "", 0))

    def test_failure_streaks_far_beyond_the_cap_do_not_overflow(self):
        now = WallClock().now
        row = ImageText(url(1), DOC, "", "none", "", "failed", {}, fail_count=5000, fail_kind=STUCK, retry_at=now)
        count, kind, retry_at = _next_failure(row, "retry", now, SETTINGS)
        self.assertEqual((count, kind, retry_at - now), (5001, STUCK, timedelta(seconds=SETTINGS.retry_max_seconds)))

    async def test_web_page_instead_of_an_image_is_not_stored_as_read(self):
        """暫時的錯誤頁不能讓那張圖永遠不再讀：記成存疑、一段時間後再試，抓到真的圖就照常讀。"""
        page = ImageReading("", "none", "", "unreadable", {"reason": NOT_IMAGE})
        reader, store, wall = FakeReader(outcomes={b"01": page}), FakeStore(), WallClock()
        images, _, _ = make([url(1)], store=store, reader=reader, wall=wall)
        first = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((first.failed, store.rows[url(1)].status, store.rows[url(1)].fail_kind), ((url(1),), "failed", SUSPECT))
        self.assertEqual(first.read_now, 0)                               # 沒叫模型，不佔名額
        reader.outcomes.clear()
        wall.advance(hours=2)
        again = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((again.images[0].text, store.rows[url(1)].fail_kind), ("字01", ""))

    async def test_cut_off_file_is_retried_soon(self):
        broken = ImageReading("", "none", "", "unreadable", {"reason": BROKEN})
        store, wall = FakeStore(), WallClock()
        images, _, _ = make([url(1)], store=store, reader=FakeReader(outcomes={b"01": broken}), wall=wall)
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        row = store.rows[url(1)]
        self.assertEqual((row.fail_kind, row.retry_at - wall.now), (RETRY, timedelta(minutes=10)))

    async def test_too_big_file_is_stored_as_skipped(self):
        store = FakeStore()
        images, downloads, _ = make([url(1)], store=store, contents={url(1): Fetched(None, "太大", "too_big")})
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((store.rows[url(1)].status, store.rows[url(1)].detail["reason"]), ("skipped", "檔案太大"))
        self.assertEqual(store.rows[url(1)].detail["limit"], SETTINGS.download_max_bytes)
        self.assertEqual(downloads, [url(1)])

    async def test_one_image_the_model_cannot_read_does_not_hide_the_rest(self):
        reader = FakeReader(outcomes={b"02": LlmAPIError("HTTP 400", status=400, detail="bad image")})
        store = FakeStore()
        images, _, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual([item.text for item in result.images], ["字01", "字03"])
        self.assertEqual((result.failed, store.rows[url(2)].fail_kind), ((url(2),), RETRY))

    async def test_model_errors_use_up_the_quota_too(self):
        """模型回錯也算叫了一次模型：主模型一次 2 張，第 2 張回錯，第 3 張這次就輪不到。"""
        reader = FakeReader(outcomes={b"02": LlmAPIError("HTTP 400", status=400, detail="bad image")})
        images, _, _ = make([url(1), url(2), url(3)], reader=reader)
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual((result.read_now, result.pending, result.failed), (2, 1, (url(2),)))

    async def test_unexpected_error_on_one_image_only_affects_that_one(self):
        """解圖、切圖丟出意料外的例外（壞檔觸發解析器的怪錯）：那張記成暫時的失敗，其他張照讀、存好的照給。"""
        old = ImageText(url(1), DOC, "存過的字", "ocr", "讀字模型", "ok", {}, "x" * 64, FRESH)
        reader = FakeReader(outcomes={b"02": NotImplementedError("不支援的寫法")})
        store = FakeStore({url(1): old})
        images, _, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual([item.text for item in result.images], ["存過的字", "字03"])
        self.assertEqual((result.failed, store.rows[url(2)].fail_kind), ((url(2),), RETRY))

    async def test_backend_trouble_stops_and_keeps_what_was_read(self):
        store = FakeStore()
        reader = FakeReader(outcomes={b"02": LlmConnectionError("連不上")})
        images, _, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual(list(store.rows), [url(1)])                      # 已經讀好的先存了；不是這張圖的錯，不記失敗
        self.assertEqual((result.pending, result.failed, len(result.images)), (2, (), 1))
        self.assertIn("LlmConnectionError", result.interrupted)
        self.assertEqual(reader.calls, [b"01", b"02"])                   # 停手，不再試第 3 張

    async def test_backend_errors_not_caused_by_the_image_are_not_recorded_on_it(self):
        broken_device = LlmAPIError("HTTP 500", status=500, detail="vk::Queue::submit: ErrorDeviceLost")
        for error in (LlmConnectionError("連不上"), LlmTimeoutError("連線逾時"),
                      LlmConnectionError("上游卡死", wedged=True), broken_device):
            with self.subTest(error=str(error)):
                store = FakeStore()
                images, _, _ = make([url(1), url(2)], store=store, reader=FakeReader(outcomes={b"01": error}))
                result = await images.read(DOC, ocr_model="讀字模型", trace="t")
                self.assertEqual((store.failures, result.pending), ([], 2))

    async def test_reading_that_times_out_is_recorded_so_the_next_question_reads_past_it(self):
        """等回應等到逾時、5xx：和這張圖有關，停手並記在這張上；下一題先讀後面的，不會每次卡在同一張。"""
        for error in (LlmTimeoutError("讀太久", waited_for_reply=True), LlmAPIError("HTTP 500", status=500, detail="boom")):
            with self.subTest(error=str(error)):
                store, wall = FakeStore(), WallClock()
                reader = FakeReader(outcomes={b"01": error})
                images, downloads, _ = make([url(1), url(2), url(3)], store=store, reader=reader, wall=wall)
                first = await images.read(DOC, ocr_model="讀字模型", trace="t")
                self.assertEqual((first.failed, first.pending, store.rows[url(1)].fail_kind), ((url(1),), 2, RETRY))
                self.assertEqual(reader.calls, [b"01"])
                wall.advance(minutes=5)
                second = await images.read(DOC, ocr_model="讀字模型", trace="t")
                self.assertEqual([item.text for item in second.images], ["字02", "字03"])
                self.assertEqual(downloads.count(url(1)), 1)


class OldReadingTest(unittest.IsolatedAsyncioTestCase):
    """存好的字是舊讀法讀的：有讀字模型時重讀；重讀不成時先給舊的字，重讀變差不蓋。"""

    async def test_text_read_the_old_way_is_read_again_when_the_ocr_model_is_there(self):
        store = FakeStore({
            url(1): ImageText(url(1), DOC, "舊讀法的字", "ocr", "讀字模型", "ok", {}, "a" * 64, "ocr:讀字模型:v0"),
            url(2): ImageText(url(2), DOC, "主模型代讀的字", "vision", "主模型", "ok", {}, "b" * 64, read_method("vision", "主模型")),
            url(3): ImageText(url(3), DOC, "", "none", "", "skipped", {"reason": "動圖"}, "c" * 64, ""),
        })
        reader = FakeReader()
        images, downloads, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads, [url(1), url(2)])                   # 動圖跟讀法無關，不重讀
        self.assertEqual([item.text for item in result.images], ["字01", "字02", ""])
        self.assertEqual(result.read_now, 2)
        self.assertEqual({store.rows[url(n)].method for n in (1, 2)}, {FRESH})

    async def test_old_text_is_kept_when_the_original_is_gone(self):
        store = FakeStore({url(1): stale(1)})
        images, _, _ = make([url(1)], store=store, contents={url(1): None})
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual([item.text for item in result.images], ["舊讀法的字"])
        self.assertEqual((result.failed, result.gone), ((), ()))
        row = store.rows[url(1)]
        self.assertEqual((row.text, row.method, row.fail_kind), ("舊讀法的字", "ocr:舊的讀字模型:v1", SUSPECT))

    async def test_old_text_is_kept_while_waiting_and_when_the_quota_runs_out(self):
        rows = {url(n): stale(n, f"舊{n}") for n in range(1, 14)}
        store = FakeStore(rows)
        images, _, _ = make([url(n) for n in range(1, 14)], store=store)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.read_now, result.pending, len(result.images)), (12, 0, 13))
        self.assertEqual(result.images[-1].text, "舊13")                  # 沒輪到重讀的先給舊的字

    async def test_reread_that_comes_out_worse_does_not_overwrite(self):
        empty = ImageReading("", "ocr", "讀字模型", "empty", {})
        store, wall = FakeStore({url(1): stale(1, LONG_TEXT)}), WallClock()
        images, downloads, _ = make([url(1)], store=store, reader=FakeReader(outcomes={b"01": empty}), wall=wall)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(result.images[0].text, LONG_TEXT)
        row = store.rows[url(1)]
        self.assertEqual((row.text, row.status, row.fail_kind), (LONG_TEXT, "ok", REPLACED))
        self.assertEqual(row.retry_at - wall.now, timedelta(days=30))
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads, [url(1)])                             # 等待期間不再重讀

    async def test_short_old_text_gives_way_to_an_empty_reread(self):
        empty = ImageReading("", "ocr", "讀字模型", "empty", {})
        store = FakeStore({url(1): stale(1, "Dragon")})
        images, _, _ = make([url(1)], store=store, reader=FakeReader(outcomes={b"01": empty}))
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((store.rows[url(1)].status, store.rows[url(1)].method), ("empty", FRESH))

    async def test_without_the_ocr_model_any_stored_text_is_used(self):
        store = FakeStore({url(1): ImageText(url(1), DOC, "舊讀法的字", "ocr", "舊模型", "ok", {}, "a" * 64, "ocr:舊模型:v0")})
        images, downloads, _ = make([url(1)], store=store)
        result = await images.read(DOC, ocr_model=None, trace="t")
        self.assertEqual((downloads, result.images[0].text), ([], "舊讀法的字"))

    async def test_same_file_read_the_old_way_is_read_again(self):
        old = ImageText(url(1), DOC, "舊", "ocr", "讀字模型", "ok", {}, hashlib.sha256(b"same").hexdigest(), "ocr:讀字模型:v0")
        store, reader = FakeStore({url(1): old}), FakeReader()
        images, _, _ = make([url(2)], store=store, reader=reader, contents={url(2): b"same"})
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(len(reader.calls), 1)
        self.assertEqual(result.images[0].text, "字same")

    async def test_placeholder_seen_elsewhere_does_not_wipe_the_old_text(self):
        """網址上的圖被換成「已刪除」的小圖，而別的死網址早就把同一張小圖存成太小（或沒字）：沿用之前照樣
        先比「重讀變差」，原本的字留著、記成 REPLACED。"""
        placeholder = hashlib.sha256(b"removed").hexdigest()
        seen = {
            "太小": ImageText(url(9), DOC, "", "none", "", "skipped", {"reason": "太小", "size": [161, 81]}, placeholder,
                            read_method("none", "")),
            "沒字": ImageText(url(9), DOC, "", "ocr", "讀字模型", "empty", {}, placeholder, FRESH),
        }
        for label, other in seen.items():
            with self.subTest(label=label):
                store, reader, wall = FakeStore({url(1): stale(1, LONG_TEXT), url(9): other}), FakeReader(), WallClock()
                images, _, _ = make([url(1)], store=store, reader=reader, contents={url(1): b"removed"}, wall=wall)
                result = await images.read(DOC, ocr_model="讀字模型", trace="t")
                self.assertEqual(result.images[0].text, LONG_TEXT)
                row = store.rows[url(1)]
                self.assertEqual((row.text, row.status, row.fail_kind), (LONG_TEXT, "ok", REPLACED))
                self.assertEqual(row.retry_at - wall.now, timedelta(days=30))
                self.assertEqual(reader.calls, [])

    async def test_skipped_images_are_judged_again_when_the_limits_are_relaxed(self):
        """存成太小、太大的，門檻放寬後當成沒讀過、重新下載；門檻沒變的照舊不碰。"""
        rows = {
            url(1): ImageText(url(1), DOC, "", "none", "", "skipped", {"reason": "太小", "size": [150, 900]}, "a" * 64, ""),
            url(2): ImageText(url(2), DOC, "", "none", "", "skipped",
                              {"reason": "檔案太大", "limit": SETTINGS.download_max_bytes}, "", ""),
            url(3): ImageText(url(3), DOC, "", "none", "", "skipped",
                              {"reason": "太大", "limit": SETTINGS.max_image_pixels}, "c" * 64, ""),
            url(4): ImageText(url(4), DOC, "", "none", "", "skipped", {"reason": "動圖"}, "d" * 64, ""),
        }
        urls = [url(n) for n in range(1, 5)]
        images, downloads, _ = make(urls, store=FakeStore(dict(rows)))
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads, [])
        relaxed = SETTINGS.model_copy(update={"min_side": 100, "download_max_bytes": SETTINGS.download_max_bytes * 2,
                                              "max_image_pixels": SETTINGS.max_image_pixels * 2})
        images, downloads, _ = make(urls, store=FakeStore(dict(rows)), settings=relaxed)
        result = await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads, [url(1), url(2), url(3)])             # 動圖跟門檻無關
        self.assertEqual([item.text for item in result.images][:3], ["字01", "字02", "字03"])
        tighter = SETTINGS.model_copy(update={"min_side": 100, "min_pixels": 200_000})
        images, downloads, _ = make([url(1)], store=FakeStore(dict(rows)), settings=tighter)
        await images.read(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads, [])                                   # 150×900 照總像素還是太小


class OrganizeTest(unittest.IsolatedAsyncioTestCase):
    def ocr_row(self, n, text, **over):
        return ImageText(url(n), DOC, text, "ocr", "讀字模型", "ok", {}, hashlib.sha256(f"{n:02d}".encode()).hexdigest(),
                         FRESH, **over)

    async def test_organize_only_ocr_text_not_yet_organized_and_store_it(self):
        store = FakeStore({
            url(1): self.ocr_row(1, "字01"),
            url(2): ImageText(url(2), DOC, "", "ocr", "讀字模型", "empty", {}, "b" * 64, FRESH),
            url(3): self.ocr_row(3, "字03", organized="早就分好的"),
        })
        reader = FakeReader()
        images, _, _ = make([url(1), url(2), url(3)], store=store, reader=reader)
        result = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(reader.organized, ["字01"])                     # 沒字的、分好的都不再整理
        self.assertEqual([item.organized for item in result.images], ["分段：字01", "", "早就分好的"])
        self.assertEqual(store.rows[url(1)].organized, "分段：字01")
        again = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(len(reader.organized), 1)
        self.assertEqual(again.images[0].organized, "分段：字01")

    async def test_organize_reads_missing_images_first_and_respects_its_limit(self):
        reader = FakeReader()
        images, _, _ = make([url(n) for n in range(1, 7)], reader=reader)
        result = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(result.read_now, 6)
        self.assertEqual(len(reader.organized), SETTINGS.view_max_images_per_call)

    async def test_originals_that_cannot_be_fetched_are_recorded_and_skipped(self):
        """前幾張的原圖抓不到：記下失敗、不佔名額，後面的照樣分段；等待期間不再去抓。"""
        store = FakeStore({url(n): self.ocr_row(n, f"字{n:02d}") for n in range(1, 6)})
        reader = FakeReader()
        dead = {url(n): None for n in range(1, 4)}
        images, downloads, _ = make([url(n) for n in range(1, 6)], store=store, reader=reader, contents=dead)
        result = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(reader.organized, ["字04", "字05"])
        self.assertEqual([item.text for item in result.images], [f"字{n:02d}" for n in range(1, 6)])   # 字照給
        self.assertEqual({store.rows[url(n)].fail_kind for n in range(1, 4)}, {SUSPECT})
        await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual(downloads.count(url(1)), 1)

    async def test_picture_that_changed_since_it_was_read_is_not_organized(self):
        store = FakeStore({url(1): self.ocr_row(1, "字01")})
        reader = FakeReader()
        images, _, _ = make([url(1)], store=store, reader=reader, contents={url(1): b"another picture"})
        result = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((reader.organized, result.images[0].organized), ([], ""))

    async def test_organize_failure_keeps_the_plain_text(self):
        store = FakeStore({url(1): self.ocr_row(1, "字01")})
        images, _, _ = make([url(1)], store=store, reader=FakeReader(organize_fails=True))
        result = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.images[0].text, result.images[0].organized), ("字01", ""))
        self.assertEqual(store.rows[url(1)].organized, "")

    async def test_names_are_corrected_in_the_organized_text_too(self):
        store = FakeStore({url(1): self.ocr_row(1, "無常凶鷲")})
        images, _, _ = make([url(1)], store=store, names=Names())
        result = await images.organize(DOC, ocr_model="讀字模型", trace="t")
        self.assertEqual((result.images[0].text, result.images[0].organized), ("無常凶鷺", "分段：無常凶鷺"))
        self.assertEqual(store.rows[url(1)].organized, "分段：無常凶鷲")


class StoredOnlyTest(unittest.IsolatedAsyncioTestCase):
    async def test_stored_gives_what_was_read_without_downloading_or_reading(self):
        """沒有讀字模型時先附上存好的字：不下載、不讀；不管當初的讀法；沒讀過的算 pending。"""
        old = ImageText(url(2), DOC, "舊讀法的字", "ocr", "舊的讀字模型", "ok", {}, "x" * 64, "ocr:舊的讀字模型:v0")
        reader = FakeReader()
        images, downloads, _ = make([url(1), url(2), url(3)], store=FakeStore({url(2): old}), reader=reader)
        result = await images.stored(DOC)
        self.assertEqual(([item.text for item in result.images], result.pending, result.total, result.read_now),
                         (["舊讀法的字"], 2, 3, 0))
        self.assertEqual(result.positions, (2,))
        self.assertEqual((downloads, reader.calls), ([], []))

    async def test_waiting_failures_are_not_offered_as_unread(self):
        wall = WallClock()
        later = wall.now + timedelta(hours=1)
        store = FakeStore({
            url(1): ImageText(url(1), DOC, "", "none", "", "failed", {}, fail_count=1, fail_kind=SUSPECT, retry_at=later),
            url(2): ImageText(url(2), DOC, "", "none", "", "failed", {}, fail_count=2, fail_kind=GONE, retry_at=later),
            url(3): ImageText(url(3), DOC, "", "none", "", "failed", {}, fail_count=1, fail_kind=RETRY,
                              retry_at=wall.now - timedelta(minutes=1)),
        })
        images, _, _ = make([url(1), url(2), url(3)], store=store, wall=wall)
        result = await images.stored(DOC)
        self.assertEqual((result.failed, result.gone, result.pending), ((url(1),), (url(2),), 1))   # 3 已經可以再試

    async def test_hopeless_images_are_not_offered_as_unread_even_after_their_wait(self):
        """只拿存好的字時，已經不在、一直抓不到的就算過了再試的時間也不算「還沒讀」：不引模型叫工具去讀。"""
        wall = WallClock()
        earlier = wall.now - timedelta(minutes=1)
        store = FakeStore({
            url(1): ImageText(url(1), DOC, "", "none", "", "failed", {}, fail_count=6, fail_kind=STUCK, retry_at=earlier),
            url(2): ImageText(url(2), DOC, "", "none", "", "failed", {}, fail_count=2, fail_kind=GONE, retry_at=earlier),
        })
        images, _, _ = make([url(1), url(2)], store=store, wall=wall)
        result = await images.stored(DOC)
        self.assertEqual((result.gone, result.pending), ((url(1), url(2)), 0))
        again = await images.read(DOC, ocr_model="讀字模型", trace="t")    # 讀的時候照間隔再試
        self.assertEqual(again.read_now, 2)

    async def test_stored_without_images_does_not_touch_the_store(self):
        store = FakeStore()
        images, _, _ = make([], store=store)
        result = await images.stored(DOC)
        self.assertEqual((result.total, result.pending, store.lookups), (0, 0, 0))

    def test_unknown_document_id_lists_no_images(self):
        self.assertEqual(image_urls_from_scraper("nosuch:1"), [])
        self.assertEqual(image_urls_from_scraper(""), [])

    def test_images_on_hosts_outside_the_list_are_logged_with_host_and_count(self):
        # 名單外的圖不下載、模型也看不到，只有這行紀錄能看出哪台主機常被用到、值不值得加進名單
        class Source:
            def image_urls(self, con, native_key):
                return ImageUrls(["https://i.imgur.com/ok.png"], {"s2.loli.net": 1, "iili.io": 3})

        class Con:
            def close(self):
                pass

        name = "llm.retrievers.images.document_images"
        with mock.patch(f"{name}.split_doc_id", return_value=(Source(), "149044")), \
                mock.patch(f"{name}.open_scraper_db", return_value=Con()), \
                self.assertLogs(name, "INFO") as logs:
            self.assertEqual(image_urls_from_scraper(DOC), ["https://i.imgur.com/ok.png"])
        self.assertEqual(len(logs.records), 1)
        line = logs.records[0].getMessage()
        for part in (DOC, "4 張", "名單外", "iili.io 3 張", "s2.loli.net 1 張"):
            self.assertIn(part, line)
        self.assertLess(line.index("iili.io"), line.index("s2.loli.net"))    # 多的排前面

    def test_nothing_is_logged_when_every_image_is_on_the_list(self):
        class Source:
            def image_urls(self, con, native_key):
                return ImageUrls(["https://i.imgur.com/ok.png"], {})

        class Con:
            def close(self):
                pass

        name = "llm.retrievers.images.document_images"
        with mock.patch(f"{name}.split_doc_id", return_value=(Source(), "149044")), \
                mock.patch(f"{name}.open_scraper_db", return_value=Con()), \
                self.assertNoLogs(name, "INFO"):
            self.assertEqual(image_urls_from_scraper(DOC), ["https://i.imgur.com/ok.png"])


if __name__ == "__main__":
    unittest.main()
