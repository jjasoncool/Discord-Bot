"""一篇文章圖上的字：先拿存下來的，沒讀過的在張數與時間的限制內下載、讀、存起來，沒讀完的下次接著讀。

架構定位：服務層（`llm.retrievers.images`），依賴同套件的 `reader`、`names`、`llm.storage.image_text_store`、
  `services.search.sources`（文章有哪些圖、哪些網址能下載）、`llm.preprocess.vision_image`（下載）、
  `llm.client.gpu_gate`（標記前景）、`llm.client.http_client`（分辨是不是後端的問題）；不 import discord。
  上層：/askai 讀全文時附上圖上的字、主模型的讀圖工具。下層：scraper 的資料庫、Postgres（存放）、讀字模型或主模型。

介面：
- `DocumentImages(reader, store, settings, names=)`：其餘參數給測試換掉下載、連線、列圖片網址、時鐘。
- `await images.read(doc_id, ocr_model=, trace=, budget=)` → `DocumentReading`：照文章裡的順序的每張圖（`positions` 是
  各張在這篇能下載的圖裡是第幾張：名單外的圖、重複貼的不算）、這次沒輪到的張數、暫時抓不到與不用再等的網址。
  `ocr_model` 是 None 時由主模型自己讀。回出去的字已經照官網校正名稱，存起來的不校正。`engines` 是這次每一張交給
  哪個引擎讀的，`ocr_dropped` 是這次讀到一半不再用讀字模型（它出錯停用了、被卸掉了），`wrote` 是這次真的寫進了存放。
- `images.can_read_more(budget)`：這一題的讀圖額度還有沒有剩（沒剩時不該再請模型叫讀圖工具）。
- `ReadBudget.for_question(settings, ocr=)`：一題的讀圖額度；同一題讀好幾篇時交同一份給 `read`／`organize`，
  沒給就是這次呼叫自己一份。
- `await images.organize(doc_id, ocr_model=, trace=, budget=)`：「看原圖分段」，請主模型對照縮圖把讀出來的字分段、存起來。
- `await images.stored(doc_id)` → `DocumentReading`：只拿存好的字、不下載也不讀（沒有讀字模型時，讀全文先附上讀過的），
  `pending` 是還沒讀過、現在可以去讀的張數。

規則：
- 呼叫端不要拿著顯示卡閘門叫這裡：每張圖讀的時候由 `LLMService` 自己排隊。
- 下載只走 `download_image`：每一跳都比對 `allowed_image_url`，連線用 `public_only_session`（主機解析到內部網路位址
  就不連）。圖片網址出自群友的貼文，等於讓任何人指定 bot 去連哪裡。
- 一張圖的問題只影響那一張：抓不到、不是圖、讀的時候模型回錯、這張讓模型讀不了（`ImageReadError`：讀字模型回 4xx、
  寫到長度上限卻沒字）、讀的時候出了意料外的例外，都記進那張的失敗紀錄，其他張照讀。後端本身出問題（連不上、逾時、5xx）才停手，剩下的算這次沒輪到；出事的是這筆請求（等回應等到逾時、
  不是裝置壞掉的 5xx）時，正在讀的那張也記一次暫時的失敗，下次先讀後面的，不會每次都卡在同一張。
  存放出錯照樣往外丟，由上層的工具決定怎麼回模型。
- 讀每一張之前標記前景活動：讀一篇可能要一兩分鐘，不標的話每一塊都排在插話後面。
- 用讀字模型讀每一張之前再問一次它還載入著（一題開頭問過，但讀一篇要一兩分鐘，途中可能被卸掉）；不在了就這一題
  剩下的照沒有讀字模型處理：讀字請求送到沒載入的模型，後端會自己去載入它，載入失敗會把所有模型卸掉。

例外與決策：
- 一題最多讀 `max_images_per_call` 張（主模型讀的最多 `vision_max_images_per_call` 張）、`max_seconds_per_call` 秒，
  同一題讀好幾篇也共用（`ReadBudget`）；沒讀完的算 `pending`、下次讀那篇時接著讀。不在背景讀、不設每天的上限：
  /askai 一次只處理一題，讀太久會擋到排隊的人；量下來攻略文首樓的圖 85% 在 12 張以內。時間到了不打斷正在讀的那一張
  （一張自己的上限在讀圖核心）。張數只算真的叫了模型的：動圖、太小、太大的不叫模型，不佔名額（巴哈文章常夾著
  表情小圖）；叫了模型、模型回錯的照算。
- 同一個檔案貼在別的網址（內容雜湊相同）直接沿用存好的字，不算進這次讀的張數；沿用的是沒字、小圖、動圖，而這張原本
  存著讀過的字時，照「重讀變差」不蓋（多半是兩個網址上的圖都被換成了同一張「已刪除」的圖）。
- 沒字、太小、太大、動圖也存起來（狀態不同），下次不必再下載。太小、太大的存著當時的尺寸或上限：門檻放寬了，
  下次讀到那篇時當成沒讀過、照新門檻重新判斷。
- 抓不到的記下來、隔一段時間才再試：不記的話，死掉的網址每題都要重試，卡住的主機每張吃掉一整個下載時限，排在後面的
  圖永遠輪不到，模型還一直聽到「之後再問會接著讀」。暫時的（429、5xx、逾時、沒下載完、讀的時候出錯）從
  `retry_first_seconds` 起每次加倍、最多 `retry_max_seconds`，連續 `retry_stuck_after` 次以上記成 `STUCK`：照樣照間隔
  再試，但跟模型說不用等（一直回 429 的圖床，「晚點再問可能就有」不會成真）。對方說沒有或不給（404、410、403）、
  轉到不准去的地方、下載到的不是圖，第一次等 `suspect_retry_seconds` 再確認，第二次起當成已經不在（`GONE`），
  `gone_recheck_seconds` 後才再看一次。只有一次就判定不在太快：錯誤頁、剛發的文 CDN 還沒同步，都可能只是一時的。
  只拿存好的字時，已經不在、一直抓不到的不算還沒讀：不引模型叫讀圖工具去讀一張多半還是抓不到的圖。
- 存好的字是舊讀法讀的（讀字模型換了、`READ_VERSION` 加了、當初讀字模型不在由主模型代讀），或當初沒讀完
  （`incomplete`：一張的時間到了、讀字模型讀到一半出錯），有讀字模型時當成沒讀過、算進這次的張數整張重讀（沒讀完的
  只重讀一次：再沒讀完就留字多的那份、不再重讀，不然每一題都卡在同一張讀不完的圖；存著的是讀完的字、這次重讀
  沒讀完而且字比較少，不蓋、記一次暫時失敗，下次再重讀）；沒有讀字模型時（含這一題讀到一半讀字模型停用了、被卸掉了，
  每張讀之前都看）照用，不讓主模型重讀讀字模型讀過的圖。
  重讀不成（抓不到、還在等再試、這次沒輪到）時先給舊的字：圖不見了，存好的字是唯一的一份。重讀的結果比原本差
  （原本至少 `reread_keep_chars` 個字，這次沒字、變成小圖或動圖：多半是網址上的圖被換成「已刪除」的圖）不蓋，
  記成 `REPLACED`、照已經不在的間隔再試。
- 名稱每次拿出來才校正：官網公告的名單會隨新角色、新武器變，存校正後的字會一直用舊名單。
- 看原圖分段只對內容和讀字時一樣的圖做（內容雜湊相同）：網址上的圖換了，對照的縮圖就不是讀字時那一張。
- 名單外主機上的圖不下載、不算進這篇的張數，只在列網址時記一行「名單外的主機」（哪台、幾張）：免費匿名圖床經營者小、
  網域容易易主，先看實際有多少題用到再一台一台決定加不加。
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from contextlib import closing
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Optional

from llm.client.gpu_gate import note_foreground_activity
from llm.client.http_client import (
    LlmAPIError, LlmConnectionError, LlmTimeoutError, backend_looks_broken, is_backend_fault,
)
from llm.preprocess.vision_image import Downloaded, download_image, public_only_session
from llm.retrievers.images.names import OfficialNames
from llm.retrievers.images.reader import NONE, NOT_IMAGE, OCR, VISION, ImageReader, ImageReadError, read_method
from llm.storage.image_text_store import FAILED, ImageText, ImageTextStore
from services.search.sources import allowed_image_url, open_scraper_db, split_doc_id
from sys_settings.llm_settings import AskAIImageReadSettings

logger = logging.getLogger(__name__)

#: 失敗紀錄的種類：暫時的、暫時的但連續好幾次（不用等）、對方說沒有（第一次）、已經不在、重讀變差（圖被換掉了）
RETRY, STUCK, SUSPECT, GONE, REPLACED = "retry", "stuck", "suspect", "gone", "replaced"
_MODEL_ERRORS = (LlmAPIError, LlmTimeoutError, LlmConnectionError)
#: 暫時的失敗加倍等待時，次方最多算到這裡（再大也會被 `retry_max_seconds` 夾住；不夾的話連續失敗上千次會溢位）
_MAX_DOUBLINGS = 30


@dataclass(frozen=True)
class DocumentReading:
    doc_id: str
    #: 照文章裡的順序，存好的與這次讀到的（沒字、太小、動圖也在，看 `status`）；`text` 已照官網校正名稱，
    #: 改了哪些在 `detail["name_fixes"]`。重讀不成時是舊讀法的那一筆
    images: tuple[ImageText, ...]
    #: 這篇能下載的圖總數（名單外的圖、重複貼的不算）
    total: int
    #: 這次沒輪到、下次讀這篇時接著讀的張數
    pending: int
    #: 這次抓不到、或剛抓不到還在等再試的網址（之後可能就好）
    failed: tuple[str, ...]
    #: 這次實際交給模型讀的張數
    read_now: int
    #: `images` 每一張是這篇能下載的圖裡的第幾張（從 1 算）；抓不到、沒輪到的那幾張不在 `images` 裡，編號照樣算
    positions: tuple[int, ...] = ()
    #: 不用再等的網址：對方連兩次說沒有、不是圖、不准去，或暫時的失敗連續好幾次（圖床一直擋著）
    gone: tuple[str, ...] = ()
    #: 讀到一半停手的原因（後端出問題）；沒停手是空字串
    interrupted: str = ""
    #: 這次交給模型讀的每一張是哪個引擎讀的（`ocr`／`vision`），照讀的順序
    engines: tuple[str, ...] = ()
    #: 這次讀到一半不再用讀字模型（它出錯停用了、被卸掉了），後面的由主模型讀
    ocr_dropped: bool = False
    #: 這次真的寫進了存放（存了讀到的字或失敗紀錄）：上層拿它判斷存放恢復了沒，只讀成功不算
    wrote: bool = False


@dataclass
class ReadBudget:
    """一題讀圖的額度：同一題讀好幾篇（讀全文好幾次、讀圖工具叫好幾次）共用一份，讀太久會擋到排隊的人。
    `images` 是還能交給模型讀幾張、`main_model_images` 是其中還能由主模型讀幾張；秒數從第一次開始讀圖算，
    時間到了不再開始讀新的一張（正在讀的那張讀完）。"""
    images: int
    main_model_images: int
    seconds: float
    deadline: Optional[float] = None

    @classmethod
    def for_question(cls, settings: AskAIImageReadSettings, *, ocr: bool) -> "ReadBudget":
        return cls(settings.max_images_per_call if ocr else settings.vision_max_images_per_call,
                   settings.vision_max_images_per_call, settings.max_seconds_per_call)

    def start(self, now: float) -> None:
        if self.deadline is None:
            self.deadline = now + self.seconds

    def used_up(self, now: float) -> bool:
        return self.images <= 0 or self.main_model_images <= 0 or (self.deadline is not None and now >= self.deadline)

    def spend(self, engine: str) -> None:
        """交給模型讀了一張（`engine` 是讀它的引擎）；沒叫模型的（`NONE`）不算。"""
        if engine == NONE:
            return
        self.images -= 1
        if engine == VISION:
            self.main_model_images -= 1


def image_urls_from_scraper(doc_id: str) -> list[str]:
    """這份文件裡能下載的圖片網址（照出現順序）；不認得的文件編號、找不到的文件回空清單。
    有圖在名單外的主機時記一行（哪台、幾張）：不下載它們，模型也不知道那裡有圖，不記就看不出哪台值得加。"""
    parsed = split_doc_id(doc_id)
    if parsed is None:
        return []
    source, native_key = parsed
    with closing(open_scraper_db()) as con:
        listed = source.image_urls(con, native_key)
    if listed.refused:
        hosts = sorted(listed.refused.items(), key=lambda item: (-item[1], item[0]))
        logger.info("讀圖：%s 有 %d 張圖在名單外的主機、沒有下載：%s", doc_id, sum(listed.refused.values()),
                    "、".join(f"{host} {count} 張" for host, count in hosts))
    return listed.urls


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


class DocumentImages:
    def __init__(self, reader: ImageReader, store: ImageTextStore, settings: Optional[AskAIImageReadSettings] = None, *,
                 names: Optional[OfficialNames] = None,
                 list_urls: Callable[[str], list[str]] = image_urls_from_scraper,
                 download: Callable[..., Awaitable[Downloaded]] = download_image,
                 open_http: Callable[[], Any] = public_only_session,
                 note_foreground: Callable[[], None] = note_foreground_activity,
                 clock: Callable[[], float] = time.monotonic,
                 now: Callable[[], datetime] = _utc_now) -> None:
        self._reader = reader
        self._store = store
        self._names = names
        self.settings = settings or AskAIImageReadSettings()
        self._list_urls = list_urls
        self._download = download
        self._open_http = open_http
        self._note_foreground = note_foreground
        self._clock = clock
        self._now = now

    @property
    def reader(self) -> ImageReader:
        """讀圖核心（上層用它問讀字模型在不在）。"""
        return self._reader

    def can_read_more(self, budget: ReadBudget) -> bool:
        """這一題的讀圖額度還有剩（張數、主模型的張數、時間都還沒用完）。"""
        return not budget.used_up(self._clock())

    async def stored(self, doc_id: str) -> DocumentReading:
        """只拿存好的字（不管當初用什麼讀法）、不下載也不讀；`pending` 是還沒讀過、現在可以去讀的張數。"""
        return await self._output(await self._gather(doc_id, ocr_model=None, trace="", read_new=False))

    async def read(self, doc_id: str, *, ocr_model: Optional[str], trace: str,
                   budget: Optional[ReadBudget] = None) -> DocumentReading:
        budget = budget or ReadBudget.for_question(self.settings, ocr=bool(ocr_model))
        return await self._output(await self._gather(doc_id, ocr_model=ocr_model, trace=trace, budget=budget))

    async def organize(self, doc_id: str, *, ocr_model: str, trace: str,
                       budget: Optional[ReadBudget] = None) -> DocumentReading:
        """「看原圖分段」：這篇讀字模型讀過、還沒分段的圖，請主模型對照縮圖分段、存起來（一次最多
        `view_max_images_per_call` 張、`max_seconds_per_call` 秒）；還沒讀過字的圖先照 `read` 讀（用 `budget`）。
        分好段的放在每張的 `organized`。原圖抓不到、或和讀字時不是同一張的不分段，照給沒分段的字。"""
        s = self.settings
        budget = budget or ReadBudget.for_question(s, ocr=True)
        gathered = await self._gather(doc_id, ocr_model=ocr_model, trace=trace, budget=budget)
        now = self._now()
        todo = [gathered.results[url] for url in gathered.urls
                if url in gathered.results and _organizable(gathered.results[url]) and not _waiting(gathered.results[url], now)]
        if todo:
            started = self._clock()
            organized_now = 0
            async with self._open_http() as session:
                for index, item in enumerate(todo):
                    if organized_now >= s.view_max_images_per_call or self._clock() - started >= s.max_seconds_per_call:
                        break
                    got = await self._fetch(session, item.image_url)
                    if got.data is None:
                        logger.info("讀圖：%s 分段時抓不到原圖（%s）：%s", doc_id, got.reason, item.image_url)
                        await self._fail(gathered, item.image_url, item, got.kind, got.reason)
                        continue
                    if hashlib.sha256(got.data).hexdigest() != item.content_hash:
                        logger.info("讀圖：%s 的圖和讀字時不是同一張了，不分段：%s", doc_id, item.image_url)
                        continue
                    organized_now += 1
                    self._note_foreground()
                    organized = await self._reader.organize(item.text, got.data, trace=f"{trace}-view{index}")
                    if organized:
                        await self._put(gathered, _cleared(replace(item, organized=organized)))
        return await self._output(gathered)

    async def _gather(self, doc_id: str, *, ocr_model: Optional[str], trace: str, read_new: bool = True,
                      budget: Optional[ReadBudget] = None) -> "_Gathered":
        """存好的拿出來，沒讀過（或讀法不同）的在限制內讀、存起來 → 這篇每張圖存著的那一筆（校正前）。
        `read_new=False`：只拿存好的，沒讀過的全部算 `pending`。"""
        s = self.settings
        urls = await asyncio.to_thread(self._list_urls, doc_id)
        gathered = _Gathered(doc_id, urls)
        if not urls:
            return gathered
        if ocr_model and self._reader.ocr_paused():
            ocr_model = None        # 這一題讀到一半讀字模型停用了：照沒有讀字模型處理，主模型讀過的不再讓主模型重讀
            gathered.ocr_dropped = True
        current = read_method(OCR, ocr_model) if ocr_model else None
        stored = await asyncio.to_thread(self._store.get_many, urls)
        now = self._now()
        todo: list[str] = []
        for url in urls:
            row = stored.get(url)
            if row is not None and _usable(row, current, s):
                gathered.results[url] = row
            elif row is not None and (_waiting(row, now) or (not read_new and row.fail_kind in (GONE, STUCK))):
                gathered.unavailable(url, row)
            else:
                todo.append(url)
        if todo and not read_new:
            for url in todo:
                gathered.not_this_time(url, stored.get(url))
        elif todo:
            started = self._clock()
            await self._read_missing(gathered, todo, stored, ocr_model, current, trace,
                                     budget or ReadBudget.for_question(s, ocr=bool(ocr_model)))
            if gathered.read_now or gathered.pending or gathered.failed or gathered.gone:
                logger.info("讀圖：%s 共 %d 張，這次讀 %d 張、沒輪到 %d 張、抓不到 %d 張、不用再等 %d 張，花 %.1f 秒",
                            doc_id, len(urls), gathered.read_now, gathered.pending, len(gathered.failed),
                            len(gathered.gone), self._clock() - started)
        return gathered

    async def _read_missing(self, gathered: "_Gathered", todo: list[str], stored: dict[str, ImageText],
                            ocr_model: Optional[str], current: Optional[str], trace: str, budget: ReadBudget) -> None:
        """照文章裡的順序下載、讀、存，直到額度用完；用完、或後端出問題停手時，剩下的算這次沒輪到。"""
        s = self.settings
        budget.start(self._clock())
        async with self._open_http() as session:
            for index, url in enumerate(todo):
                row = stored.get(url)
                if budget.used_up(self._clock()):
                    gathered.not_this_time_all(todo[index:], stored)
                    return
                got = await self._fetch(session, url)
                if got.data is None:
                    logger.info("讀圖：%s 的圖抓不到（%s）：%s", gathered.doc_id, got.reason, url)
                    if got.kind == "too_big" and not _has_reading(row):
                        await self._put(gathered, ImageText(url, gathered.doc_id, "", NONE, "", "skipped",
                                                            {"reason": "檔案太大", "limit": s.download_max_bytes}, "",
                                                            read_method(NONE, "")))
                    else:
                        await self._fail(gathered, url, row, got.kind, got.reason)
                    continue
                content_hash = hashlib.sha256(got.data).hexdigest()
                same = await asyncio.to_thread(self._store.get_by_hash, content_hash)
                if same is not None and _usable(same, current, s):
                    if _has_reading(row) and _worse(same.status, row, s.reread_keep_chars):
                        await self._fail(gathered, url, row, "replaced",
                                         f"重讀變成{same.detail.get('reason') or '沒有字'}（和 {same.image_url} 同一個檔案），"
                                         "原本的字留著")
                        continue
                    await self._put(gathered, _cleared(replace(same, image_url=url, doc_id=gathered.doc_id,
                                                               detail={**same.detail, "same_file_as": same.image_url})))
                    continue
                if ocr_model and (self._reader.ocr_paused() or not await self._reader.ocr_still_loaded(ocr_model)):
                    # 讀到一半讀字模型出錯停用了（前一張回 5xx、逾時）或被卸掉了：剩下的照沒有讀字模型處理（主模型讀的
                    # 張數照主模型的上限），存著讀字模型的字的圖照用，不讓主模型重讀、蓋掉
                    ocr_model, current = None, None
                    gathered.ocr_dropped = True
                    if budget.used_up(self._clock()):
                        gathered.not_this_time_all(todo[index:], stored)
                        return
                if ocr_model is None and _has_reading(row):
                    # 存好的是舊讀法或沒讀完、這次又沒有讀字模型可重讀：照用，不讓主模型重讀讀字模型讀過的圖
                    gathered.results[url] = row
                    continue
                self._note_foreground()
                try:
                    reading = await self._reader.read(got.data, ocr_model=ocr_model, trace=f"{trace}-img{index}")
                except ImageReadError as exc:
                    # 這張讓模型讀不了（讀字模型不收、寫到上限卻沒字）：算讀了一張，記在這張上，讀字模型沒壞
                    budget.spend(OCR if ocr_model else VISION)
                    gathered.read_now += 1
                    gathered.engines.append(OCR if ocr_model else VISION)
                    await self._fail(gathered, url, row, "retry", str(exc))
                    continue
                except _MODEL_ERRORS as exc:
                    if is_backend_fault(exc):
                        await self._stop_for_backend(gathered, todo, index, stored, exc)
                        return
                    # 讀字模型出錯在讀圖核心裡就改由主模型讀了：會往外丟的是主模型那一步，照樣算一張
                    budget.spend(VISION)
                    gathered.read_now += 1
                    gathered.engines.append(VISION)
                    await self._fail(gathered, url, row, "retry", f"讀的時候出錯（{type(exc).__name__}）")
                    continue
                except Exception as exc:  # 邊界：一張圖讀壞只影響那一張（下載來的檔案是任何人都能指定的輸入），記成暫時的失敗、其他張照讀
                    logger.error("讀圖：%s 讀這張時出了意料外的錯，記成暫時的失敗：%s", gathered.doc_id, url, exc_info=True)
                    await self._fail(gathered, url, row, "retry", f"讀的時候出錯（{type(exc).__name__}）")
                    continue
                budget.spend(reading.engine)
                if reading.engine != NONE:
                    gathered.read_now += 1
                    gathered.engines.append(reading.engine)
                if ocr_model and (reading.engine == VISION or self._reader.ocr_paused()):
                    gathered.ocr_dropped = True     # 讀字模型在這張出錯、停用了：後面幾張由主模型讀
                if reading.status == "unreadable":
                    reason = reading.detail.get("reason", "")
                    await self._fail(gathered, url, row, "not_image" if reason == NOT_IMAGE else "retry", reason)
                    continue
                if _has_reading(row) and _worse(reading.status, row, s.reread_keep_chars):
                    await self._fail(gathered, url, row, "replaced",
                                     f"重讀變成{reading.detail.get('reason') or '沒有字'}，原本的字留著")
                    continue
                text, detail = reading.text, reading.detail
                if detail.get("incomplete") and _has_reading(row):
                    if row.detail.get("incomplete"):
                        # 整張重讀還是沒讀完：留字多的那份，不再重讀（不然每一題都在重讀同一張讀不完的圖）
                        if len(row.text) > len(text):
                            text = row.text
                        detail = {**detail, "incomplete": False, "gave_up_rereading": True}
                    elif len(row.text) >= len(text):
                        # 存著的是讀完的字（舊讀法），這次重讀沒讀完、字還比較少：不蓋，原本的字留著，下次再重讀
                        await self._fail(gathered, url, row, "retry", "重讀沒讀完，原本的字留著")
                        continue
                await self._put(gathered, ImageText(url, gathered.doc_id, text, reading.engine, reading.model,
                                                    reading.status, detail, content_hash,
                                                    read_method(reading.engine, reading.model)))

    async def _stop_for_backend(self, gathered: "_Gathered", todo: list[str], index: int,
                                stored: dict[str, ImageText], exc: BaseException) -> None:
        """讀第 `index` 張時後端出問題：停手，剩下的算這次沒輪到；出事的是這筆請求時，這張記一次暫時的失敗。"""
        gathered.interrupted = f"{type(exc).__name__}: {exc}"[:200]
        logger.warning("讀圖：%s 讀到一半後端出問題，剩下的下次再讀（%s）", gathered.doc_id, gathered.interrupted)
        rest = todo[index:]
        if _blames_request(exc):
            url = todo[index]
            await self._fail(gathered, url, stored.get(url), "retry", f"讀的時候後端出錯（{type(exc).__name__}）")
            rest = todo[index + 1:]
        gathered.not_this_time_all(rest, stored)

    async def _fetch(self, session, url: str) -> Downloaded:
        s = self.settings
        return await self._download(session, url, allowed=allowed_image_url, max_bytes=s.download_max_bytes,
                                    timeout=s.download_timeout_seconds,
                                    connect_timeout=s.download_connect_timeout_seconds, max_redirects=s.max_redirects)

    async def _put(self, gathered: "_Gathered", item: ImageText) -> None:
        await asyncio.to_thread(self._store.put, item)
        gathered.wrote = True
        gathered.results[item.image_url] = item

    async def _fail(self, gathered: "_Gathered", url: str, row: Optional[ImageText], kind: str, reason: str) -> None:
        """記一次抓不到（字、狀態、讀法都不動），這張照失敗紀錄算進暫時抓不到或不用再等；存著讀過的字就先給那份。"""
        count, fail_kind, retry_at = _next_failure(row, kind, self._now(), self.settings)
        await asyncio.to_thread(self._store.record_failure, url, gathered.doc_id, fail_count=count,
                                fail_kind=fail_kind, fail_reason=reason[:200], retry_at=retry_at)
        gathered.wrote = True
        failure = dict(fail_count=count, fail_kind=fail_kind, fail_reason=reason[:200], retry_at=retry_at)
        updated = (replace(row, **failure) if row is not None
                   else ImageText(url, gathered.doc_id, "", NONE, "", FAILED, {}, **failure))
        gathered.unavailable(url, updated)

    async def _output(self, gathered: "_Gathered") -> DocumentReading:
        pairs = [(position, gathered.results[url]) for position, url in enumerate(gathered.urls, 1)
                 if url in gathered.results]
        images = tuple([await self._corrected(item) for _, item in pairs])
        return DocumentReading(gathered.doc_id, images, len(gathered.urls), gathered.pending, tuple(gathered.failed),
                               gathered.read_now, positions=tuple(position for position, _ in pairs),
                               gone=tuple(gathered.gone), interrupted=gathered.interrupted,
                               engines=tuple(gathered.engines), ocr_dropped=gathered.ocr_dropped, wrote=gathered.wrote)

    async def _corrected(self, item: ImageText) -> ImageText:
        """照官網公告校正名稱（回給模型的那一份，分段過的也一樣）；存起來的不動。"""
        if self._names is None or not (item.text or item.organized):
            return item
        text, fixes = await asyncio.to_thread(self._names.correct, item.text)
        organized, organized_fixes = await asyncio.to_thread(self._names.correct, item.organized)
        fixes = list(dict.fromkeys(tuple(pair) for pair in fixes + organized_fixes))
        if not fixes:
            return item
        return replace(item, text=text, organized=organized, detail={**item.detail, "name_fixes": [list(pair) for pair in fixes]})


@dataclass
class _Gathered:
    doc_id: str
    urls: list[str]
    #: 網址 → 要給模型的那一筆（校正前）；重讀不成時是舊讀法的那一筆
    results: dict[str, ImageText] = field(default_factory=dict)
    pending: int = 0
    failed: list[str] = field(default_factory=list)
    gone: list[str] = field(default_factory=list)
    read_now: int = 0
    interrupted: str = ""
    engines: list[str] = field(default_factory=list)
    ocr_dropped: bool = False
    wrote: bool = False

    def not_this_time(self, url: str, row: Optional[ImageText]) -> None:
        """這次沒輪到：存著讀過的字就先給那份，沒有的算 `pending`。"""
        if _has_reading(row):
            self.results[url] = row
        else:
            self.pending += 1

    def not_this_time_all(self, urls: list[str], stored: dict[str, ImageText]) -> None:
        for url in urls:
            self.not_this_time(url, stored.get(url))

    def unavailable(self, url: str, row: ImageText) -> None:
        """抓不到或還在等再試：存著讀過的字就先給那份；沒有的照失敗紀錄算進不用再等或暫時抓不到。"""
        if _has_reading(row):
            self.results[url] = row
        elif row.fail_kind in (GONE, STUCK):
            self.gone.append(url)
        else:
            self.failed.append(url)


def _usable(item: ImageText, current: Optional[str], s: AskAIImageReadSettings) -> bool:
    """存好的這筆能不能直接用：太小、太大、動圖跟讀法無關（門檻放寬了的除外）；只有失敗紀錄的不算；
    沒有讀字模型時讀過的都照用；否則讀法要和現在的一樣、而且當初有讀完（沒讀完的整張重讀）。"""
    if item.status == "skipped":
        return _skip_stands(item, s)
    if not _has_reading(item):
        return False
    if current is None:
        return True
    return item.method == current and not item.detail.get("incomplete")


def _skip_stands(item: ImageText, s: AskAIImageReadSettings) -> bool:
    """存成沒讀的那一筆照現在的門檻還算數：太小的照存著的尺寸重算、太大的看上限有沒有放寬；動圖一律算數。
    沒存尺寸或上限的照舊算數。"""
    reason, detail = item.detail.get("reason"), item.detail
    if reason == "太小":
        size = detail.get("size")
        if not (isinstance(size, (list, tuple)) and len(size) == 2 and all(isinstance(n, int) for n in size)):
            return True
        width, height = size
        return min(width, height) < s.min_side or width * height < s.min_pixels
    if reason in ("太大", "檔案太大"):
        limit = detail.get("limit")
        now_limit = s.max_image_pixels if reason == "太大" else s.download_max_bytes
        return not isinstance(limit, (int, float)) or now_limit <= limit
    return True


def _has_reading(item: Optional[ImageText]) -> bool:
    """這一列有沒有讀過的結果（有字或確定沒字）；只有失敗紀錄的、太小動圖這類沒讀的不算。"""
    return item is not None and item.status in ("ok", "empty")


def _waiting(item: ImageText, now: datetime) -> bool:
    """失敗紀錄說這個時間之前不再試。"""
    return item.retry_at is not None and item.retry_at > now


def _organizable(item: ImageText) -> bool:
    return item.status == "ok" and item.engine == OCR and bool(item.text) and not item.organized and bool(item.content_hash)


def _worse(new_status: str, old: ImageText, keep_chars: int) -> bool:
    """重讀的結果（狀態 `new_status`）比存著的差：原本讀到不少字，這次沒字、變成小圖或動圖（網址上的圖多半被換掉了）。
    原本的字很少就照新的：可能是當初把沒字的圖亂讀出一兩個詞。"""
    return old.status == "ok" and len(old.text.strip()) >= keep_chars and new_status in ("empty", "skipped")


def _blames_request(exc: BaseException) -> bool:
    """後端出的錯和正在讀的這張圖有關：等回應等到逾時（這張讀太久）、不是裝置壞掉的 5xx（可能是這筆請求讓後端出錯）。
    連不上、上游那顆模型卡死、裝置掉了不算。"""
    if isinstance(exc, LlmTimeoutError):
        return exc.waited_for_reply
    return (isinstance(exc, LlmAPIError) and exc.status is not None and exc.status >= 500
            and not backend_looks_broken(exc))


def _cleared(item: ImageText) -> ImageText:
    """讀到了、抓到了：失敗紀錄清掉。"""
    return replace(item, fail_count=0, fail_kind="", fail_reason="", retry_at=None)


def _next_failure(row: Optional[ImageText], kind: str, now: datetime,
                  s: AskAIImageReadSettings) -> tuple[int, str, datetime]:
    """這次抓不到之後的失敗紀錄 →（連續失敗次數, 種類, 下次再試的時間）。`kind` 是下載的 `gone`／`retry`／`refused`／
    `too_big`、讀圖的 `not_image`，或重讀變差的 `replaced`。"""
    count = (row.fail_count if row is not None else 0) + 1
    if kind == "retry":
        streak = count if row is not None and row.fail_kind in (RETRY, STUCK) else 1
        wait = min(s.retry_first_seconds * 2 ** min(streak - 1, _MAX_DOUBLINGS), s.retry_max_seconds)
        return streak, (STUCK if streak >= s.retry_stuck_after else RETRY), now + timedelta(seconds=wait)
    if kind == "replaced":
        return count, REPLACED, now + timedelta(seconds=s.gone_recheck_seconds)
    if row is not None and row.fail_kind in (SUSPECT, GONE):
        return count, GONE, now + timedelta(seconds=s.gone_recheck_seconds)
    return count, SUSPECT, now + timedelta(seconds=s.suspect_retry_seconds)
